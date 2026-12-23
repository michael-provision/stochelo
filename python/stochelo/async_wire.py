import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
from typing import Any

from django.db import connections
from django.db.models.base import ModelState
from django.db.models.query import (
    MAX_GET_RESULTS,
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)

from stochelo._native import (
    async_wire_close_pools,
    async_wire_exec_count,
    async_wire_exec_exists,
    async_wire_exec_models,
    async_wire_exec_models_with_relations,
    async_wire_exec_values,
    async_wire_exec_values_list,
)
from stochelo.bridge import attach_default_ordering_joins
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query
from stochelo.schema import JoinEdge, ModelNativeSchema, can_hydrate_model_natively
from stochelo.telemetry import record_native_execution
from stochelo.wire import (
    _get_model_wire_meta,
    _resolve_wire_items_coercions,
    _resolve_wire_params,
    is_direct_driver_enabled,
    record_external_wire_execution,
    resolve_pg_dsn,
    resolve_pg_prepare_threshold,
)

_ASYNC_MAX_WORKERS = 16
_EXECUTOR_LOCK = threading.Lock()
_ASYNC_EXECUTOR: ThreadPoolExecutor | None = None


@dataclass
class AsyncWireTelemetrySnapshot:
    async_wire_executions: int
    async_wire_fallbacks: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)


class _AsyncWireTelemetryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executions = 0
        self._fallbacks = 0
        self._reasons: Counter[str] = Counter()

    def record_execution(self) -> None:
        with self._lock:
            self._executions += 1

    def record_fallback(self, reason: str) -> None:
        with self._lock:
            self._fallbacks += 1
            self._reasons[reason] += 1

    def snapshot(self) -> AsyncWireTelemetrySnapshot:
        with self._lock:
            return AsyncWireTelemetrySnapshot(
                async_wire_executions=self._executions,
                async_wire_fallbacks=self._fallbacks,
                fallback_reasons=dict(self._reasons),
            )

    def reset(self) -> None:
        with self._lock:
            self._executions = 0
            self._fallbacks = 0
            self._reasons.clear()


_ASYNC_WIRE_TELEMETRY = _AsyncWireTelemetryStore()


def get_async_wire_telemetry() -> AsyncWireTelemetrySnapshot:
    return _ASYNC_WIRE_TELEMETRY.snapshot()


def reset_async_wire_telemetry() -> None:
    _ASYNC_WIRE_TELEMETRY.reset()


def close_async_wire_pools() -> None:
    async_wire_close_pools()


def evaluate_async_pg_route(
    *,
    direct_driver_enabled: bool,
    is_postgres: bool,
    not_in_atomic_block: bool,
    autocommit_enabled: bool,
    not_debug_cursor: bool,
    not_queries_logged: bool,
    no_execute_wrappers: bool,
    primitive_columns_only: bool,
    no_custom_converters: bool,
    supported_params_only: bool,
) -> bool:
    return (
        direct_driver_enabled
        and is_postgres
        and not_in_atomic_block
        and autocommit_enabled
        and not_debug_cursor
        and not_queries_logged
        and no_execute_wrappers
        and primitive_columns_only
        and no_custom_converters
        and supported_params_only
    )


def _get_async_executor() -> ThreadPoolExecutor:
    global _ASYNC_EXECUTOR
    if _ASYNC_EXECUTOR is None:
        with _EXECUTOR_LOCK:
            if _ASYNC_EXECUTOR is None:
                _ASYNC_EXECUTOR = ThreadPoolExecutor(
                    max_workers=_ASYNC_MAX_WORKERS,
                    thread_name_prefix="stochelo-async-pg",
                )
    return _ASYNC_EXECUTOR


def _resolve_async_pg_target(
    qs: QuerySet,
) -> tuple[str | None, Any, int | None, str | None]:
    if not is_direct_driver_enabled():
        return None, None, 0, "direct_driver_disabled"

    db_alias = qs.db
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return None, None, 0, "cross_db_subquery"

    conn = connections[db_alias]
    if conn.vendor != "postgresql":
        return None, conn, 0, "non_postgres_vendor"

    if conn.in_atomic_block:
        return None, conn, 0, "in_atomic_block"

    if conn.connection is not None:
        autocommit = bool(conn.autocommit)
    else:
        autocommit = bool(conn.settings_dict.get("AUTOCOMMIT", True))
    if not autocommit:
        return None, conn, 0, "autocommit_disabled"

    if conn.force_debug_cursor or conn.queries_logged:
        return None, conn, 0, "debug_cursor_or_queries_logged"

    if getattr(conn, "execute_wrappers", None):
        return None, conn, 0, "execute_wrappers_active"

    dsn, err = resolve_pg_dsn(conn.settings_dict)
    if err is not None or dsn is None:
        return None, conn, 0, err or "dsn_unavailable"

    prepare_threshold, pt_err = resolve_pg_prepare_threshold(conn.settings_dict)
    if pt_err is not None:
        return None, conn, 0, pt_err

    return dsn, conn, prepare_threshold, None


def _to_rust_select_items(items: tuple[tuple[str, Any], ...]) -> list[tuple[str, Any]]:
    rust_items: list[tuple[str, Any]] = []
    for kind, payload in items:
        if kind == "col":
            rust_items.append(("col", payload))
        elif kind == "expr":
            alias, scalar_meta = payload
            rust_items.append(("expr", (alias, scalar_meta.native_expr)))
        elif kind == "agg":
            rust_items.append(("agg", payload.native_agg))
        else:
            raise ValueError(f"unsupported select item kind: {kind}")
    return rust_items


def _flush_async_deferred_filter(qs: QuerySet) -> None:
    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)
    elif getattr(qs, "_query", None) is not None:
        has_non_shadow_query(qs)


async def try_async_wire_select(qs: QuerySet) -> tuple[bool, list[Any] | None]:
    if not is_direct_driver_enabled():
        return False, None

    if getattr(qs, "_native_combinator_plan", None) is not None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("combinator_plan")
        return False, None

    _flush_async_deferred_filter(qs)
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, None

    if schema.is_mti:
        _ASYNC_WIRE_TELEMETRY.record_fallback("mti_model")
        return False, None

    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    if schema.has_unsupported_default_ordering and not order_explicit and not plan.has_group_by():
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, None

    if qs._prefetch_related_lookups:
        _ASYNC_WIRE_TELEMETRY.record_fallback("prefetch_related")
        return False, None

    if getattr(qs, "_native_for_update", None) is not None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("select_for_update")
        return False, None

    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    if deferred and deferred[0]:
        _ASYNC_WIRE_TELEMETRY.record_fallback("deferred_fields")
        return False, None

    iterable_cls = qs._iterable_class
    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        FlatValuesListIterable,
        ValuesListIterable,
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_iterable")
        return False, None

    dsn, conn, prepare_threshold, reason = _resolve_async_pg_target(qs)
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, None

    joins_by_key: dict[str, JoinEdge] = getattr(qs, "_native_joins", {})
    select_related_keys: tuple[str, ...] = getattr(qs, "_native_select_related", ())
    annotations = getattr(qs, "_native_annotations", {})
    selected_annotations = {k: v for k, v in annotations.items() if v.selected}

    rel_offsets: list[tuple[str, JoinEdge, int, int | None]] = []
    ann_aliases: tuple[str, ...] = ()

    if iterable_cls is ModelIterable:
        if not can_hydrate_model_natively(schema):
            _ASYNC_WIRE_TELEMETRY.record_fallback("custom_model_hydration")
            return False, None
        for jk in select_related_keys:
            t_schema = joins_by_key[jk].target_schema
            if t_schema.is_mti or not can_hydrate_model_natively(t_schema):
                _ASYNC_WIRE_TELEMETRY.record_fallback("custom_model_hydration")
                return False, None
        if selected_annotations or select_related_keys:
            model_items: list[tuple[str, Any]] = [
                ("col", (None, spec.column)) for spec in schema.concrete_fields
            ]
            ann_names_list: list[str] = []
            for alias, ann in selected_annotations.items():
                ann_names_list.append(alias)
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            ann_aliases = tuple(ann_names_list)

            key_to_rel_idx: dict[str, int] = {}
            extra_group_cols: list[tuple[str | None, str]] = []
            for idx, join_key in enumerate(select_related_keys):
                edge = joins_by_key[join_key]
                key_to_rel_idx[join_key] = idx
                parent_rel_idx = (
                    None
                    if edge.parent_join_key is None
                    else key_to_rel_idx.get(edge.parent_join_key)
                )
                col_start = len(model_items)
                rel_offsets.append((join_key, edge, col_start, parent_rel_idx))
                for t_spec in edge.target_schema.concrete_fields:
                    model_items.append(("col", (join_key, t_spec.column)))
                    if plan.has_group_by():
                        extra_group_cols.append((join_key, t_spec.column))
            exec_items = tuple(model_items)
            exec_plan = plan.with_select_items(_to_rust_select_items(exec_items))
            if extra_group_cols:
                full_group = [(None, spec.column) for spec in schema.concrete_fields] + extra_group_cols
                exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_items = ()
            exec_plan = plan
    else:
        exec_items = qs._native_select_items
        exec_plan = plan

    exec_plan, joins_by_key = attach_default_ordering_joins(
        exec_plan,
        schema,
        joins_by_key,
        order_explicit,
        getattr(qs, "_native_order_joins", None),
    )
    is_empty, sql_str, params = exec_plan.compile_select("postgresql")
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, []

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None
    params = resolved_params

    loop = asyncio.get_running_loop()
    executor = _get_async_executor()

    if iterable_cls is ModelIterable and not ann_aliases and not rel_offsets:
        eligible, coercions_b, use_inline = _get_model_wire_meta(schema, conn)
        if not eligible:
            _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        result = await loop.run_in_executor(
            executor,
            async_wire_exec_models,
            dsn,
            sql_str,
            params,
            qs.model,
            ModelState,
            qs.db,
            schema.attnames,
            coercions_b,
            use_inline,
            prepare_threshold,
        )
    else:
        coercions = _resolve_wire_items_coercions(schema, exec_items, joins_by_key, conn)
        if coercions is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        coercions_b = bytes(coercions)
        if iterable_cls is ModelIterable:
            base_attnames = schema.attnames + ann_aliases if ann_aliases else schema.attnames
            _, _, base_model_inline = _get_model_wire_meta(schema, conn)
            base_use_inline = base_model_inline and not any(
                hasattr(getattr(qs.model, a, None), "__set__") for a in ann_aliases
            )
            if rel_offsets:
                base_len = len(base_attnames)
                base_coercions_b = coercions_b[:base_len]
                rel_payload = []
                for _join_key, edge, col_start, parent_rel_idx in rel_offsets:
                    target_schema = edge.target_schema
                    t_len = len(target_schema.columns)
                    t_coercions_b = coercions_b[col_start : col_start + t_len]
                    _, _, t_use_inline = _get_model_wire_meta(target_schema, conn)
                    rel_payload.append(
                        (
                            edge.cache_name,
                            target_schema.model,
                            target_schema.attnames,
                            t_coercions_b,
                            col_start,
                            col_start + target_schema.pk_index,
                            edge.reverse_cache_name,
                            parent_rel_idx,
                            t_use_inline,
                        )
                    )
                result = await loop.run_in_executor(
                    executor,
                    async_wire_exec_models_with_relations,
                    dsn,
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                    prepare_threshold,
                )
            else:
                result = await loop.run_in_executor(
                    executor,
                    async_wire_exec_models,
                    dsn,
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    coercions_b,
                    base_use_inline,
                    prepare_threshold,
                )
        elif iterable_cls is ValuesIterable:
            result = await loop.run_in_executor(
                executor,
                async_wire_exec_values,
                dsn,
                sql_str,
                params,
                qs._native_select_keys,
                coercions_b,
                prepare_threshold,
            )
        elif iterable_cls is FlatValuesListIterable:
            result = await loop.run_in_executor(
                executor,
                async_wire_exec_values_list,
                dsn,
                sql_str,
                params,
                coercions_b,
                True,
                prepare_threshold,
            )
        else:
            result = await loop.run_in_executor(
                executor,
                async_wire_exec_values_list,
                dsn,
                sql_str,
                params,
                coercions_b,
                False,
                prepare_threshold,
            )

    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, None

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return True, result


async def try_async_wire_count(qs: QuerySet) -> tuple[bool, int]:
    if not is_direct_driver_enabled():
        return False, 0

    if getattr(qs, "_native_combinator_plan", None) is not None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("combinator_plan")
        return False, 0

    _flush_async_deferred_filter(qs)
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, 0

    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    if (
        (plan.is_sliced() or plan.has_distinct_on())
        and schema.has_unsupported_default_ordering
        and not order_explicit
        and not plan.has_group_by()
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, 0

    if plan.has_distinct_on() and (
        plan.has_group_by() or getattr(qs, "_native_has_agg_annotations", False)
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("distinct_on_fields")
        return False, 0

    dsn, conn, prepare_threshold, reason = _resolve_async_pg_target(qs)
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, 0

    exec_plan = plan
    if plan.is_distinct() and not plan.has_distinct_on() and qs._fields is None:
        selected_anns_cnt = {
            k: v for k, v in getattr(qs, "_native_annotations", {}).items() if v.selected
        }
        if selected_anns_cnt and not plan.has_group_by():
            model_items_cnt: list[tuple[str, Any]] = [
                ("col", ref) for ref in schema.select_refs
            ]
            for alias, ann in selected_anns_cnt.items():
                if ann.is_agg and ann.agg is not None:
                    model_items_cnt.append(("agg", ann.agg))
                elif ann.scalar is not None:
                    model_items_cnt.append(("expr", (alias, ann.scalar)))
            exec_plan = exec_plan.with_select_items(_to_rust_select_items(tuple(model_items_cnt)))
    if plan.is_sliced() or plan.has_distinct_on():
        exec_plan, _ = attach_default_ordering_joins(
            exec_plan,
            schema,
            getattr(qs, "_native_joins", {}),
            order_explicit,
            getattr(qs, "_native_order_joins", None),
        )

    is_empty, sql_str, params = exec_plan.compile_count("postgresql")
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, 0

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, 0
    params = resolved_params

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        _get_async_executor(),
        async_wire_exec_count,
        dsn,
        sql_str,
        params,
        prepare_threshold,
    )
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, 0

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return True, int(result)


async def try_async_wire_exists(qs: QuerySet) -> tuple[bool, bool]:
    if not is_direct_driver_enabled():
        return False, False

    if getattr(qs, "_native_combinator_plan", None) is not None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("combinator_plan")
        return False, False

    _flush_async_deferred_filter(qs)
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, False

    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    if (
        plan.is_sliced()
        and schema.has_unsupported_default_ordering
        and not order_explicit
        and not plan.has_group_by()
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, False

    if getattr(qs, "_native_for_update", None) is not None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("select_for_update")
        return False, False

    if plan.has_distinct_on() and (
        plan.has_group_by() or getattr(qs, "_native_has_agg_annotations", False)
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("distinct_on_fields")
        return False, False

    dsn, conn, prepare_threshold, reason = _resolve_async_pg_target(qs)
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, False

    exec_plan = plan
    if (
        plan.is_distinct()
        and not plan.has_distinct_on()
        and plan.is_sliced()
        and qs._fields is None
    ):
        selected_anns_ex = {
            k: v for k, v in getattr(qs, "_native_annotations", {}).items() if v.selected
        }
        if selected_anns_ex and not plan.has_group_by():
            model_items_ex: list[tuple[str, Any]] = [
                ("col", ref) for ref in schema.select_refs
            ]
            for alias, ann in selected_anns_ex.items():
                if ann.is_agg and ann.agg is not None:
                    model_items_ex.append(("agg", ann.agg))
                elif ann.scalar is not None:
                    model_items_ex.append(("expr", (alias, ann.scalar)))
            exec_plan = exec_plan.with_select_items(_to_rust_select_items(tuple(model_items_ex)))
    order_joins_ex = (
        getattr(qs, "_native_order_joins", None) if plan.has_distinct_on() else None
    )
    if plan.is_sliced() or plan.has_distinct_on():
        exec_plan, _ = attach_default_ordering_joins(
            exec_plan,
            schema,
            getattr(qs, "_native_joins", {}),
            order_explicit,
            order_joins_ex,
        )

    is_empty, sql_str, params = exec_plan.compile_exists("postgresql")
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, False

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, False
    params = resolved_params

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        _get_async_executor(),
        async_wire_exec_exists,
        dsn,
        sql_str,
        params,
        prepare_threshold,
    )
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, False

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return True, bool(result)


async def patched_aget_impl(self: QuerySet, orig_aget: Any, *args: Any, **kwargs: Any) -> Any:
    _flush_async_deferred_filter(self)
    if is_direct_driver_enabled() and getattr(self, "_native_plan", None) is not None:
        clone = self.filter(*args, **kwargs)
        if getattr(clone, "_native_plan", None) is not None:
            if not clone._native_plan.is_sliced():
                clone = clone.order_by()
                clone = clone[:MAX_GET_RESULTS]
                limit: int | None = MAX_GET_RESULTS
            else:
                limit = None
            ok, rows = await try_async_wire_select(clone)
            if ok and rows is not None:
                num = len(rows)
                if num == 1:
                    return rows[0]
                if not num:
                    raise self.model.DoesNotExist(
                        f"{self.model._meta.object_name} matching query does not exist."
                    )
                returned_desc = num if not limit or num < limit else f"more than {limit - 1}"
                raise self.model.MultipleObjectsReturned(
                    f"get() returned more than one {self.model._meta.object_name} -- "
                    f"it returned {returned_desc}!"
                )
    return await orig_aget(self, *args, **kwargs)


async def patched_acount_impl(self: QuerySet, orig_acount: Any) -> int:
    if self._result_cache is not None:
        return len(self._result_cache)
    if is_direct_driver_enabled():
        ok, count_val = await try_async_wire_count(self)
        if ok:
            return count_val
    return await orig_acount(self)


async def patched_aexists_impl(self: QuerySet, orig_aexists: Any) -> bool:
    if self._result_cache is not None:
        return bool(self._result_cache)
    if is_direct_driver_enabled():
        ok, exists_val = await try_async_wire_exists(self)
        if ok:
            return exists_val
    return await orig_aexists(self)


async def patched_afirst_impl(self: QuerySet, orig_afirst: Any) -> Any:
    _flush_async_deferred_filter(self)
    if is_direct_driver_enabled() and getattr(self, "_native_plan", None) is not None:
        plan = self._native_plan
        if not (plan.has_group_by() and not self.ordered):
            qs = self if self.ordered else self.order_by("pk")
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
    return await orig_afirst(self)


async def patched_alast_impl(self: QuerySet, orig_alast: Any) -> Any:
    _flush_async_deferred_filter(self)
    if is_direct_driver_enabled() and getattr(self, "_native_plan", None) is not None:
        plan = self._native_plan
        if not (plan.has_group_by() and not self.ordered):
            qs = self.reverse() if self.ordered else self.order_by("-pk")
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
    return await orig_alast(self)


async def alist(qs: QuerySet) -> list[Any]:
    if qs._result_cache is not None:
        return list(qs._result_cache)
    if is_direct_driver_enabled():
        ok, rows = await try_async_wire_select(qs)
        if ok and rows is not None:
            qs._result_cache = rows
            return list(rows)
    return [obj async for obj in qs]
