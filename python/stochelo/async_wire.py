import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import os
import threading
from typing import Any

from asgiref.sync import AsyncToSync
from django.db import IntegrityError, connections, models, router
from django.db.models.base import ModelState
from django.db.models.constants import OnConflict
from django.db.models.query import (
    MAX_GET_RESULTS,
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.signals import post_save, pre_save
from django.db.models.utils import resolve_callables

from stochelo import shadow as _shadow
from stochelo._native import (
    apply_refresh_row,
    async_wire_close_pools,
    async_wire_exec_aggregate,
    async_wire_exec_count,
    async_wire_exec_exists,
    async_wire_exec_models,
    async_wire_exec_models_with_relations,
    async_wire_exec_select_for_update_and_write,
    async_wire_exec_values,
    async_wire_exec_values_list,
    async_wire_exec_write,
    async_wire_exec_write_batch,
    async_wire_exec_write_returning,
    compile_bulk_update,
    compile_insert,
    compile_pg_unnest_insert,
    compile_pg_unnest_upsert,
    compile_upsert,
    configure_async_pool as _native_configure_async_pool,
    extract_bulk_insert_columnar,
    extract_bulk_insert_params,
    extract_bulk_update_batches,
    finalize_bulk_insert_objs,
    get_async_pool_stats as _native_get_async_pool_stats,
    hydrate_single_model,
    reset_async_pool_stats as _native_reset_async_pool_stats,
)
from stochelo.bridge import (
    _prep_write_scalar,
    apply_row_converters,
    attach_default_ordering_joins,
    kwargs_has_uncommitted_file,
    prepare_bulk_create_rich_params,
    prepare_create_payload,
    prepare_related_fields_for_bulk,
    prepare_update_assignments,
)
from stochelo.cascade import _pk_is_supported_scalar, _prep_pk_param
from stochelo.combinators import check_not_supported_on_combinator
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query
from stochelo.schema import (
    FieldSpec,
    JoinEdge,
    ModelNativeSchema,
    can_fast_direct_create,
    can_hydrate_model_natively,
    can_native_bulk_create,
    can_native_create,
    can_native_delete,
    compute_auto_now_value,
    get_native_schema,
    has_standard_save_internals,
    is_standard_base_manager,
    is_standard_insert_base_manager,
)
from stochelo.telemetry import record_native_execution
from stochelo.upserts import (
    _apply_known_related_objects,
    _build_exact_lookup_plan,
    _build_upsert_lookup_plan,
    _compile_bulk_update_where,
    _extract_bulk_update_batches_rich,
    _extract_instance_params_any,
    _get_exact_lookup_sql,
    _get_pk_update_sql,
    _get_write_meta,
    _has_non_defer_ops,
    _has_standard_qs_methods,
    _pg_cast_types,
    _prep_upsert_write_scalar,
    _prepare_bulk_create_extended_params,
    _prepare_exact_lookup_kwargs,
    _raise_multiple_objects,
    _resolve_upsert_deferred_specs,
    has_now_db_default_in_objs,
    try_fast_create_instance_and_params,
)
from stochelo.wire import (
    _get_model_wire_meta,
    _get_returning_wire_coercions,
    _map_agg_coercion,
    _resolve_wire_items_coercions,
    _resolve_wire_params,
    _wire_tz_cache_key,
    is_direct_driver_enabled,
    record_external_wire_execution,
    resolve_pg_dsn,
    resolve_pg_prepare_threshold,
)

_ASYNC_MAX_WORKERS = 16
_EXECUTOR_LOCK = threading.Lock()
_ASYNC_EXECUTOR: ThreadPoolExecutor | None = None
_ASYNC_EXECUTOR_PID: int = os.getpid()


@dataclass
class AsyncPoolStats:
    max_size: int
    idle_connections: int
    in_use_connections: int
    total_connects: int
    total_checkouts: int
    total_idle_evictions: int
    total_lifetime_evictions: int
    total_acquire_timeouts: int


def _validate_pool_timeout(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number or None, got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a positive finite number or None, got {value!r}.")
    return fval


def configure_async_pool(
    max_size: int = 16,
    idle_timeout_secs: float | None = 300.0,
    max_lifetime_secs: float | None = 3600.0,
    acquire_timeout_secs: float | None = 30.0,
) -> None:
    global _ASYNC_MAX_WORKERS, _ASYNC_EXECUTOR, _ASYNC_EXECUTOR_PID
    if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1:
        raise ValueError(f"max_size must be an integer >= 1, got {max_size!r}.")
    idle_t = _validate_pool_timeout("idle_timeout_secs", idle_timeout_secs)
    life_t = _validate_pool_timeout("max_lifetime_secs", max_lifetime_secs)
    acq_t = _validate_pool_timeout("acquire_timeout_secs", acquire_timeout_secs)
    _native_configure_async_pool(
        max_size=max_size,
        idle_timeout_secs=idle_t,
        max_lifetime_secs=life_t,
        acquire_timeout_secs=acq_t,
    )
    desired_workers = max(16, max_size)
    if desired_workers > _ASYNC_MAX_WORKERS:
        with _EXECUTOR_LOCK:
            _ASYNC_MAX_WORKERS = desired_workers
            if _ASYNC_EXECUTOR is not None and _ASYNC_EXECUTOR_PID == os.getpid():
                _ASYNC_EXECUTOR.shutdown(wait=False)
                _ASYNC_EXECUTOR = None


def get_pool_stats() -> AsyncPoolStats:
    raw = _native_get_async_pool_stats()
    return AsyncPoolStats(
        max_size=int(raw["max_size"]),
        idle_connections=int(raw["idle_connections"]),
        in_use_connections=int(raw["in_use_connections"]),
        total_connects=int(raw["total_connects"]),
        total_checkouts=int(raw["total_checkouts"]),
        total_idle_evictions=int(raw["total_idle_evictions"]),
        total_lifetime_evictions=int(raw["total_lifetime_evictions"]),
        total_acquire_timeouts=int(raw["total_acquire_timeouts"]),
    )


def reset_pool_stats() -> None:
    _native_reset_async_pool_stats()


def _reset_after_fork_python() -> None:
    global _ASYNC_EXECUTOR, _ASYNC_EXECUTOR_PID, _EXECUTOR_LOCK
    _EXECUTOR_LOCK = threading.Lock()
    _ASYNC_EXECUTOR = None
    _ASYNC_EXECUTOR_PID = os.getpid()
    _ASYNC_WIRE_TELEMETRY._lock = threading.Lock()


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


def evaluate_async_orm_write_route(
    *,
    direct_driver_enabled: bool,
    is_postgres: bool,
    autocommit_enabled: bool,
    in_atomic_block: bool,
    has_signals: bool,
    custom_override: bool,
    debug_logged: bool,
    has_execute_wrappers: bool,
    requires_cascade: bool,
    supported_params_and_types: bool,
) -> bool:
    return (
        direct_driver_enabled
        and is_postgres
        and autocommit_enabled
        and not in_atomic_block
        and not has_signals
        and not custom_override
        and not debug_logged
        and not has_execute_wrappers
        and not requires_cascade
        and supported_params_and_types
    )


def _get_async_executor() -> ThreadPoolExecutor:
    global _ASYNC_EXECUTOR, _ASYNC_EXECUTOR_PID
    pid = os.getpid()
    if _ASYNC_EXECUTOR is None or _ASYNC_EXECUTOR_PID != pid:
        with _EXECUTOR_LOCK:
            if _ASYNC_EXECUTOR is None or _ASYNC_EXECUTOR_PID != pid:
                _ASYNC_EXECUTOR = ThreadPoolExecutor(
                    max_workers=_ASYNC_MAX_WORKERS,
                    thread_name_prefix="stochelo-async-pg",
                )
                _ASYNC_EXECUTOR_PID = pid
    return _ASYNC_EXECUTOR


def _check_conn_async_pool_blockers(conn: Any) -> str | None:
    if conn.in_atomic_block:
        return "in_atomic_block"

    if conn.connection is not None:
        autocommit = bool(conn.autocommit)
    else:
        autocommit = bool(conn.settings_dict.get("AUTOCOMMIT", True))
    if not autocommit:
        return "autocommit_disabled"

    if getattr(conn, "needs_rollback", False):
        return "needs_rollback"

    if conn.force_debug_cursor or conn.queries_logged:
        return "debug_cursor_or_queries_logged"

    if getattr(conn, "execute_wrappers", None):
        return "execute_wrappers_active"

    return None


def _inspect_sync_connection_state(db_alias: str) -> str | None:
    sync_storage = getattr(connections._connections, "_storage", None)
    if sync_storage is None:
        return None
    sync_conn = getattr(sync_storage, db_alias, None)
    if sync_conn is None:
        return None
    return _check_conn_async_pool_blockers(sync_conn)


def _get_active_current_thread_executor() -> Any | None:
    cur_exec = getattr(AsyncToSync.executors, "current", None)
    if cur_exec is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        cur_exec = AsyncToSync.loop_thread_executors.get(loop)
    if cur_exec is None:
        return None
    if getattr(cur_exec, "_work_thread", None) is threading.current_thread():
        return None
    if getattr(cur_exec, "_broken", False) and getattr(cur_exec, "_old_executor", None) is None:
        return None
    return cur_exec


async def _resolve_async_pg_target_for_db(
    db_alias: str,
    sub_dbs: Any = (),
) -> tuple[str | None, Any, int | None, str | None]:
    if not is_direct_driver_enabled():
        return None, None, 0, "direct_driver_disabled"

    if _shadow._SHADOW_ENABLED:
        return None, None, 0, "shadow_mode_enabled"

    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return None, None, 0, "cross_db_subquery"

    conn = connections[db_alias]
    if conn.vendor != "postgresql":
        return None, conn, 0, "non_postgres_vendor"

    blocker = _check_conn_async_pool_blockers(conn)
    if blocker is not None:
        return None, conn, 0, blocker

    # Check the calling thread's sync connection storage (e.g. asyncio.run()
    # invoked inside a sync transaction.atomic() or execute_wrapper()).
    same_thread_blocker = _inspect_sync_connection_state(db_alias)
    if same_thread_blocker is not None:
        return None, conn, 0, same_thread_blocker

    # When bridged via async_to_sync (including Django TestCase async tests),
    # inspect the parent sync thread's DatabaseWrapper without creating one.
    cur_exec = _get_active_current_thread_executor()
    if cur_exec is not None:
        loop = asyncio.get_running_loop()
        try:
            parent_blocker = await loop.run_in_executor(
                cur_exec, _inspect_sync_connection_state, db_alias
            )
        except RuntimeError:
            return None, conn, 0, "sync_executor_unavailable"
        if parent_blocker is not None:
            return None, conn, 0, parent_blocker

    dsn, err = resolve_pg_dsn(conn.settings_dict)
    if err is not None or dsn is None:
        return None, conn, 0, err or "dsn_unavailable"

    prepare_threshold, pt_err = resolve_pg_prepare_threshold(conn.settings_dict)
    if pt_err is not None:
        return None, conn, 0, pt_err

    return dsn, conn, prepare_threshold, None


async def _resolve_async_pg_target(
    qs: QuerySet,
) -> tuple[str | None, Any, int | None, str | None]:
    return await _resolve_async_pg_target_for_db(qs.db, getattr(qs, "_native_subquery_dbs", ()))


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

    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target(qs)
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

    if iterable_cls is ModelIterable and qs._known_related_objects and result:
        _apply_known_related_objects(qs, result)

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

    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target(qs)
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

    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target(qs)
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


def patched_aiter_impl(self: QuerySet, orig_aiter: Any):
    async def generator():
        if self._result_cache is not None:
            for item in self._result_cache:
                yield item
            return
        if is_direct_driver_enabled() and _has_standard_qs_methods(self, ("_fetch_all",)):
            ok, rows = await try_async_wire_select(self)
            if ok and rows is not None:
                self._result_cache = rows
                for item in self._result_cache:
                    yield item
                return
        async for item in orig_aiter(self):
            yield item

    return generator()


async def patched_aiterator_impl(
    self: QuerySet,
    orig_aiterator: Any,
    chunk_size: int = 2000,
):
    if chunk_size is None:
        async for item in orig_aiterator(self, chunk_size=chunk_size):
            yield item
        return
    if chunk_size <= 0:
        raise ValueError("Chunk size must be strictly positive.")
    if is_direct_driver_enabled():
        ok, rows = await try_async_wire_select(self)
        if ok and rows is not None:
            for item in rows:
                yield item
            return
    async for item in orig_aiterator(self, chunk_size=chunk_size):
        yield item


async def patched_ain_bulk_impl(
    self: QuerySet,
    orig_ain_bulk: Any,
    id_list: Any = None,
    *,
    field_name: str = "pk",
) -> dict[Any, Any]:
    if not is_direct_driver_enabled() or not _has_standard_qs_methods(self, ("in_bulk",)):
        return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    if connections[self.db].vendor != "postgresql":
        return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    if plan.is_sliced():
        raise TypeError("Cannot use 'limit' or 'offset' with in_bulk().")
    if not issubclass(self._iterable_class, ModelIterable):
        raise TypeError("in_bulk() cannot be used with values() or values_list().")

    opts = self.model._meta
    if field_name != "pk":
        unique_fields = [
            constraint.fields[0]
            for constraint in opts.total_unique_constraints
            if len(constraint.fields) == 1
        ]
        distinct_fields = getattr(self, "_native_distinct_fields", ())
        if (
            not opts.get_field(field_name).unique
            and field_name not in unique_fields
            and distinct_fields != (field_name,)
        ):
            raise ValueError(
                "in_bulk()'s field_name must be a unique field but %r isn't." % field_name
            )

    id_tuple: tuple[Any, ...] | None
    if id_list is not None:
        if isinstance(id_list, (list, tuple, set, frozenset)):
            if not id_list:
                return {}
            id_tuple = id_list if type(id_list) is tuple else tuple(id_list)
        else:
            id_tuple = tuple(id_list)
            if not id_tuple:
                return {}
    else:
        id_tuple = None

    field_spec = schema.fields_by_lookup_name.get(field_name)
    if (
        field_name != "pk"
        and field_spec is not None
        and field_spec.is_foreign_key
        and field_name != field_spec.attname
        and field_name not in getattr(self, "_native_select_related", ())
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("fk_object_in_bulk_key")
        return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)

    if id_tuple is not None:
        batch_size = connections[self.db].ops.bulk_batch_size([opts.pk], id_tuple)
        if batch_size and batch_size < len(id_tuple):
            objs_acc: list[Any] = []
            for offset in range(0, len(id_tuple), batch_size):
                batch = id_tuple[offset : offset + batch_size]
                batch_qs = self.filter(**{f"{field_name}__in": batch})
                ok, rows = await try_async_wire_select(batch_qs)
                if not ok or rows is None:
                    return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
                objs_acc.extend(rows)
            return {getattr(obj, field_name): obj for obj in objs_acc}
        target_qs = self.filter(**{f"{field_name}__in": id_tuple})
    else:
        target_qs = self._chain()

    ok, rows = await try_async_wire_select(target_qs)
    if ok and rows is not None:
        return {getattr(obj, field_name): obj for obj in rows}
    return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)


async def _patched_aearliest_or_alatest_impl(
    self: QuerySet,
    orig_fn: Any,
    method_name: str,
    reverse: bool,
    *fields: Any,
) -> Any:
    _flush_async_deferred_filter(self)
    if (
        is_direct_driver_enabled()
        and _has_standard_qs_methods(self, (method_name, "_earliest", "get"))
        and getattr(self, "_native_plan", None) is not None
    ):
        plan = self._native_plan
        if plan.is_sliced():
            raise TypeError("Cannot change a query once a slice has been taken.")
        if fields:
            order_by: Any = fields
        else:
            order_by = getattr(self.model._meta, "get_latest_by")
            if order_by and not isinstance(order_by, (tuple, list)):
                order_by = (order_by,)
        if order_by is None:
            raise ValueError(
                "earliest() and latest() require either fields as positional "
                "arguments or 'get_latest_by' in the model's Meta."
            )
        ordered = self.order_by(*order_by)
        if getattr(ordered, "_native_plan", None) is not None:
            if reverse:
                ordered = ordered.reverse()
            if getattr(ordered, "_native_plan", None) is not None:
                ok, rows = await try_async_wire_select(ordered[:1])
                if ok and rows is not None:
                    if rows:
                        return rows[0]
                    raise self.model.DoesNotExist(
                        f"{self.model._meta.object_name} matching query does not exist."
                    )
    return await orig_fn(self, *fields)


async def patched_aearliest_impl(
    self: QuerySet, orig_aearliest: Any, *fields: Any
) -> Any:
    return await _patched_aearliest_or_alatest_impl(
        self, orig_aearliest, "earliest", False, *fields
    )


async def patched_alatest_impl(
    self: QuerySet, orig_alatest: Any, *fields: Any
) -> Any:
    return await _patched_aearliest_or_alatest_impl(
        self, orig_alatest, "latest", True, *fields
    )


async def patched_acontains_impl(
    self: QuerySet, orig_acontains: Any, obj: Any
) -> bool:
    if not is_direct_driver_enabled() or not _has_standard_qs_methods(
        self, ("contains", "exists")
    ):
        return await orig_acontains(self, obj)
    self._not_support_combined_queries("contains")
    if self._fields is not None:
        raise TypeError(
            "Cannot call QuerySet.contains() after .values() or .values_list()."
        )
    try:
        if obj._meta.concrete_model != self.model._meta.concrete_model:
            return False
    except AttributeError:
        raise TypeError("'obj' must be a model instance.")
    if not obj._is_pk_set():
        raise ValueError("QuerySet.contains() cannot be used on unsaved objects.")
    if self._result_cache is not None:
        return obj in self._result_cache
    _flush_async_deferred_filter(self)
    if getattr(self, "_native_plan", None) is not None:
        if self._native_plan.is_sliced():
            raise TypeError("Cannot filter a query once a slice has been taken.")
        filtered = self.filter(pk=obj.pk)
        ok, exists_val = await try_async_wire_exists(filtered)
        if ok:
            return exists_val
    return await orig_acontains(self, obj)


def _has_post_save_listeners(cls: type[models.Model]) -> bool:
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    if concrete_cls._meta.auto_created:
        return False
    return bool(post_save.receivers and post_save.has_listeners(cls))


def _has_any_save_signals(cls: type[models.Model]) -> bool:
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    if concrete_cls._meta.auto_created:
        return False
    return bool(
        (pre_save.receivers and pre_save.has_listeners(cls))
        or (post_save.receivers and post_save.has_listeners(cls))
    )


async def _async_create_on_pool(
    dsn: str,
    conn: Any,
    db_alias: str,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    prepare_threshold: int | None = 0,
) -> tuple[bool, Any, str | None]:
    cls = schema.model
    reverse_o2o_fields = frozenset(kwargs).intersection(
        cls._meta._reverse_one_to_one_field_names
    )
    if reverse_o2o_fields:
        raise ValueError(
            "The following fields do not exist in this model: %s"
            % ", ".join(reverse_o2o_fields)
        )

    loop = asyncio.get_running_loop()
    executor = _get_async_executor()

    fast_res = try_fast_create_instance_and_params(
        schema, kwargs, db_alias, conn, extract_params=True, adding=False
    )
    if fast_res is not None:
        instance, db_params, include_pk, reverse_o2o = fast_res
        assert db_params is not None
        returning_pk = (not include_pk) and schema.pk_is_auto
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        resolved_params = _resolve_wire_params(db_params, conn)
        if resolved_params is None:
            return False, None, "non_primitive_or_converter"
        with conn.wrap_database_errors:
            wire_res = await loop.run_in_executor(
                executor,
                async_wire_exec_write,
                dsn,
                sql_str,
                resolved_params,
                returning_pk,
                prepare_threshold,
            )
        if wire_res is None:
            return False, None, "async_wire_exec_fallback"
        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                raise RuntimeError("INSERT RETURNING did not return generated primary key")
            instance.__dict__[schema.pk_spec.attname] = ret_val
        if reverse_o2o:
            for rel_obj, rev_name in reverse_o2o:
                rel_obj._state.fields_cache[rev_name] = instance
        return True, instance, None

    (
        ok_payload,
        db_params,
        all_values,
        fields_cache,
        include_pk,
        omitted_now_entries,
        payload_reason,
    ) = prepare_create_payload(schema, kwargs)
    if not ok_payload or db_params is None or all_values is None:
        return False, None, payload_reason or "unsupported_filter_or_value"

    returning_pk = (not include_pk) and schema.pk_is_auto

    if omitted_now_entries:
        base_specs = (
            schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        )
        omitted_attnames = {s.attname for _, s in omitted_now_entries}
        active_specs = tuple(s for s in base_specs if s.attname not in omitted_attnames)
        omitted_specs = tuple(s for _, s in omitted_now_entries)
        ret_specs: list[FieldSpec] = []
        if returning_pk:
            ret_specs.append(schema.pk_spec)
        ret_specs.extend(omitted_specs)
        ret_meta = _get_returning_wire_coercions(schema, ret_specs, conn)
        if ret_meta is None:
            return False, None, "non_primitive_or_converter"
        ret_coercions_b, ret_converters = ret_meta
        qn = conn.ops.quote_name
        table_q = qn(schema.table)
        if active_specs:
            cols_sql = ", ".join(qn(s.column) for s in active_specs)
            ph_sql = ", ".join(["%s"] * len(active_specs))
            sql_str = f"INSERT INTO {table_q} ({cols_sql}) VALUES ({ph_sql})"
            resolved_params = _resolve_wire_params(db_params, conn)
            if resolved_params is None:
                return False, None, "non_primitive_or_converter"
        else:
            sql_str = f"INSERT INTO {table_q} DEFAULT VALUES"
            resolved_params = ()
        ret_sql = ", ".join(qn(s.column) for s in ret_specs)
        sql_str = f"{sql_str} RETURNING {ret_sql}"
        with conn.wrap_database_errors:
            wire_rows = await loop.run_in_executor(
                executor,
                async_wire_exec_write_returning,
                dsn,
                sql_str,
                resolved_params,
                ret_coercions_b,
                prepare_threshold,
            )
        if wire_rows is None:
            return False, None, "async_wire_exec_fallback"
        if not wire_rows:
            raise RuntimeError("INSERT RETURNING did not return expected columns")
        if ret_converters:
            wire_rows = apply_row_converters(wire_rows, list(ret_converters), conn)
        values_list = list(all_values)
        idx_by_attname = {spec.attname: idx for idx, spec in omitted_now_entries}
        if returning_pk:
            idx_by_attname[schema.pk_spec.attname] = schema.pk_index
        for rspec, rval in zip(ret_specs, wire_rows[0]):
            values_list[idx_by_attname[rspec.attname]] = rval
        final_values = tuple(values_list)
    else:
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        resolved_params = _resolve_wire_params(db_params, conn)
        if resolved_params is None:
            return False, None, "non_primitive_or_converter"
        with conn.wrap_database_errors:
            wire_res = await loop.run_in_executor(
                executor,
                async_wire_exec_write,
                dsn,
                sql_str,
                resolved_params,
                returning_pk,
                prepare_threshold,
            )
        if wire_res is None:
            return False, None, "async_wire_exec_fallback"
        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                raise RuntimeError("INSERT RETURNING did not return generated primary key")
            values_list = list(all_values)
            values_list[schema.pk_index] = ret_val
            final_values = tuple(values_list)
        else:
            final_values = all_values

    instance = hydrate_single_model(
        schema.model,
        ModelState,
        db_alias,
        schema.attnames,
        final_values,
        fields_cache if fields_cache else None,
    )
    if fields_cache:
        for fk_name, rel_obj in fields_cache.items():
            if rel_obj is not None:
                fk_spec = schema.forward_fks_by_name.get(fk_name)
                if fk_spec is not None and fk_spec.reverse_cache_name is not None:
                    rel_obj._state.fields_cache[fk_spec.reverse_cache_name] = instance
    return True, instance, None


async def patched_aaggregate_impl(
    self: QuerySet,
    orig_aaggregate: Any,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    if not is_direct_driver_enabled():
        return await orig_aaggregate(self, *args, **kwargs)
    if not _has_standard_qs_methods(self, ("aggregate",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_aaggregate(self, *args, **kwargs)

    _flush_async_deferred_filter(self)
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target(self)
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_aaggregate(self, *args, **kwargs)

    from stochelo.patch import prepare_aggregate_for_async

    spec = prepare_aggregate_for_async(self, args, kwargs, self.db)
    if spec is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_aggregate")
        return await orig_aaggregate(self, *args, **kwargs)

    (
        kind,
        exec_plan,
        rust_items,
        aliases,
        coerce_value_pairs,
        empty_defaults,
        elide_empty,
    ) = spec
    if kind == "empty":
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(aliases, empty_defaults))

    if elide_empty and exec_plan.is_known_empty():
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(aliases, empty_defaults))

    is_empty, sql_str, params = exec_plan.compile_aggregate_items(
        "postgresql", rust_items, elide_empty
    )
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(aliases, empty_defaults))

    tz_key: tuple[Any, ...] | None = None
    coercions_ba = bytearray(len(aliases))
    for idx, (ck, vk) in enumerate(coerce_value_pairs):
        if ck == "datetime" and tz_key is None:
            tz_key = _wire_tz_cache_key(conn)
        tag = _map_agg_coercion(ck, vk, conn, tz_key)
        if tag is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return await orig_aaggregate(self, *args, **kwargs)
        coercions_ba[idx] = tag
    coercions_b = bytes(coercions_ba)

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_aaggregate(self, *args, **kwargs)

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        _get_async_executor(),
        async_wire_exec_aggregate,
        dsn,
        sql_str,
        resolved_params,
        aliases,
        coercions_b,
        empty_defaults,
        prepare_threshold,
    )
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_aaggregate(self, *args, **kwargs)

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return result


async def patched_acreate_impl(
    self: QuerySet,
    orig_acreate: Any,
    **kwargs: Any,
) -> Any:
    if not is_direct_driver_enabled():
        return await orig_acreate(self, **kwargs)
    if not _has_standard_qs_methods(self, ("create",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_acreate(self, **kwargs)

    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None or schema.is_mti:
        _ASYNC_WIRE_TELEMETRY.record_fallback("model_inheritance_or_proxy")
        return await orig_acreate(self, **kwargs)

    ok_create, create_reason = can_native_create(schema)
    if not ok_create:
        _ASYNC_WIRE_TELEMETRY.record_fallback(create_reason or "custom_save_or_init")
        return await orig_acreate(self, **kwargs)

    cls = self.model
    if cls.save is not models.Model.save:
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_save_or_init")
        return await orig_acreate(self, **kwargs)

    if _has_any_save_signals(cls):
        _ASYNC_WIRE_TELEMETRY.record_fallback("has_signals")
        return await orig_acreate(self, **kwargs)

    if not can_fast_direct_create(schema):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_save_or_init")
        return await orig_acreate(self, **kwargs)

    if schema.file_fields and kwargs_has_uncommitted_file(schema, kwargs):
        _ASYNC_WIRE_TELEMETRY.record_fallback("uncommitted_file")
        return await orig_acreate(self, **kwargs)

    self._for_write = True
    db_alias = self.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_acreate(self, **kwargs)

    ok, instance, err_reason = await _async_create_on_pool(
        dsn, conn, db_alias, schema, kwargs, prepare_threshold
    )
    if not ok:
        _ASYNC_WIRE_TELEMETRY.record_fallback(err_reason or "async_wire_exec_fallback")
        return await orig_acreate(self, **kwargs)

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return instance


async def patched_aupdate_impl(
    self: QuerySet,
    orig_aupdate: Any,
    **kwargs: Any,
) -> int:
    if getattr(self, "_native_combinator_op", None) is not None:
        check_not_supported_on_combinator(self, "update")
    if not is_direct_driver_enabled():
        return await orig_aupdate(self, **kwargs)
    if not _has_standard_qs_methods(self, ("update",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_aupdate(self, **kwargs)

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None or has_non_shadow_query(self):
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return await orig_aupdate(self, **kwargs)

    if plan.is_sliced():
        raise TypeError("Cannot update a query once a slice has been taken.")

    update_annotations = getattr(self, "_native_annotations", {})
    has_blocking_annotations = bool(
        update_annotations
        and any(
            ann.is_agg
            or ann.uses_joins
            or ann.scalar is None
            or ann.scalar.contains_agg
            or ann.scalar.contains_window
            for ann in update_annotations.values()
        )
    )
    if (
        schema.is_mti
        or plan.is_distinct()
        or plan.has_distinct_on()
        or plan.has_group_by()
        or has_blocking_annotations
        or getattr(self, "_native_has_outer_ref", False)
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_update_plan")
        return await orig_aupdate(self, **kwargs)

    if not kwargs:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    assign_subquery_dbs: set[str] = set()
    assignments, assign_reason = prepare_update_assignments(
        schema,
        kwargs,
        subquery_dbs=assign_subquery_dbs,
        annotations=update_annotations,
    )
    if assign_reason is not None or assignments is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(assign_reason or "unsupported_filter_or_value")
        return await orig_aupdate(self, **kwargs)

    self._for_write = True
    db_alias = self.db
    all_sub_dbs = getattr(self, "_native_subquery_dbs", frozenset()) | assign_subquery_dbs
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(
        db_alias, all_sub_dbs
    )
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_aupdate(self, **kwargs)

    is_empty, sql_str, params = plan.compile_update("postgresql", assignments)
    if is_empty:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_aupdate(self, **kwargs)

    loop = asyncio.get_running_loop()
    with conn.wrap_database_errors:
        wire_res = await loop.run_in_executor(
            _get_async_executor(),
            async_wire_exec_write,
            dsn,
            sql_str,
            resolved_params,
            False,
            prepare_threshold,
        )
    if wire_res is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_aupdate(self, **kwargs)

    self._result_cache = None
    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return int(wire_res[0])


async def patched_adelete_impl(
    self: QuerySet,
    orig_adelete: Any,
) -> tuple[int, dict[str, int]]:
    if getattr(self, "_native_combinator_op", None) is not None:
        check_not_supported_on_combinator(self, "delete")
    if not is_direct_driver_enabled():
        return await orig_adelete(self)
    if not _has_standard_qs_methods(self, ("delete",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_adelete(self)

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None or has_non_shadow_query(self):
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return await orig_adelete(self)

    if plan.is_sliced():
        raise TypeError("Cannot use 'limit' or 'offset' with delete().")
    if getattr(self, "_native_distinct_fields", ()):
        raise TypeError("Cannot call delete() after .distinct(*fields).")
    if plan.is_distinct():
        raise TypeError("Cannot call delete() after .distinct().")
    if self._fields is not None:
        raise TypeError("Cannot call delete() after .values() or .values_list()")

    if (
        schema.is_mti
        or plan.has_group_by()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_has_outer_ref", False)
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_delete_plan")
        return await orig_adelete(self)

    ok_del, del_reason = can_native_delete(schema)
    if not ok_del:
        _ASYNC_WIRE_TELEMETRY.record_fallback(del_reason or "has_cascade_or_private_relations")
        return await orig_adelete(self)

    del_qs = self._chain()
    del_qs._for_write = True
    db_alias = del_qs.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or dsn is None or conn is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_adelete(self)

    if plan.has_joins():
        pk_plan = plan.with_order_by([]).with_select_columns([(None, schema.pk_column)])
        is_empty, pk_sql, params = pk_plan.compile_select("postgresql")
        if is_empty:
            self._result_cache = None
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return 0, {}
        qn = conn.ops.quote_name
        sql_str = f"DELETE FROM {qn(schema.table)} WHERE {qn(schema.pk_column)} IN ({pk_sql})"
    else:
        is_empty, sql_str, params = plan.compile_delete("postgresql")
        if is_empty:
            self._result_cache = None
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return 0, {}

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_adelete(self)

    loop = asyncio.get_running_loop()
    with conn.wrap_database_errors:
        wire_res = await loop.run_in_executor(
            _get_async_executor(),
            async_wire_exec_write,
            dsn,
            sql_str,
            resolved_params,
            False,
            prepare_threshold,
        )
    if wire_res is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_adelete(self)

    self._result_cache = None
    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    deleted_int = int(wire_res[0]) if wire_res[0] and wire_res[0] > 0 else 0
    return deleted_int, ({self.model._meta.label: deleted_int} if deleted_int else {})


async def patched_abulk_create_impl(
    self: QuerySet,
    orig_abulk_create: Any,
    objs: Any,
    batch_size: int | None = None,
    ignore_conflicts: bool = False,
    update_conflicts: bool = False,
    update_fields: Any = None,
    unique_fields: Any = None,
) -> list[Any]:
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")
    for parent in self.model._meta.all_parents:
        if parent._meta.concrete_model is not self.model._meta.concrete_model:
            raise ValueError("Can't bulk create a multi-table inherited model")
    if not objs:
        return objs
    if not is_direct_driver_enabled():
        return await orig_abulk_create(
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
    if not _has_standard_qs_methods(self, ("bulk_create",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_abulk_create(
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    objs_list = list(objs)
    if not objs_list:
        return objs_list

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_abulk_create(
            self,
            objs_list,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")

    ok_bulk, bulk_reason = can_native_bulk_create(schema)
    if not ok_bulk:
        return await _fb(bulk_reason or "custom_field_presave_or_default")

    if schema.file_fields:
        return await _fb("file_fields")

    opts = self.model._meta
    resolved_unique_fields = (
        [opts.get_field(opts.pk.name if name == "pk" else name) for name in unique_fields]
        if unique_fields
        else None
    )
    resolved_update_fields = (
        [opts.get_field(name) for name in update_fields]
        if update_fields
        else None
    )
    on_conflict = self._check_bulk_create_options(
        ignore_conflicts,
        update_conflicts,
        resolved_update_fields,
        resolved_unique_fields,
    )

    self._for_write = True
    db_alias = self.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    if not conn.features.can_return_rows_from_bulk_insert:
        return await _fb("unsupported_vendor")

    model_cls = self.model
    pk_attname = schema.pk_spec.attname
    for obj in objs_list:
        if type(obj) is not model_cls:
            return await _fb("unsupported_filter_or_value")

    if has_now_db_default_in_objs(objs_list, schema):
        return await _fb("now_db_default")

    prepare_related_fields_for_bulk(objs_list, schema, "bulk_create", db_alias)

    objs_with_pk: list[Any] = []
    objs_without_pk: list[Any] = []
    auto_fields = schema.auto_now_or_add_fields
    for obj in objs_list:
        if (
            not schema.pk_is_auto
            and obj.__dict__.get(pk_attname) is None
            and schema.pk_spec.field.has_default()
        ):
            obj.__dict__[pk_attname] = schema.pk_spec.field.get_default()
        if auto_fields:
            for spec in auto_fields:
                setattr(obj, spec.attname, compute_auto_now_value(spec))
        if schema.pk_is_auto and obj.__dict__.get(pk_attname) is None:
            objs_without_pk.append(obj)
        else:
            objs_with_pk.append(obj)

    if objs_without_pk and not schema.insert_columns_without_pk:
        return await _fb("unsupported_write_option")

    has_non_unnest_field = any(
        s.is_json or s.is_binary or s.is_pg_array or s.is_custom_presave_ok
        for s in schema.concrete_fields
    )
    use_pg_unnest = not has_non_unnest_field

    want_returning_without_pk = on_conflict is None or on_conflict == OnConflict.UPDATE
    apply_const_defaults_after = on_conflict is None or on_conflict == OnConflict.UPDATE
    conflict_mode = (
        "ignore"
        if on_conflict == OnConflict.IGNORE
        else ("update" if on_conflict == OnConflict.UPDATE else "")
    )
    unique_cols = [f.column for f in resolved_unique_fields] if resolved_unique_fields else []
    update_cols = [f.column for f in resolved_update_fields] if resolved_update_fields else []

    pending_const_defaults_with: list[tuple[Any, str, Any]] = []
    pending_const_defaults_without: list[tuple[Any, str, Any]] = []

    params_with_pk = None
    if objs_with_pk:
        want_columnar = use_pg_unnest and len(objs_with_pk) > 1
        if schema.all_fields_with_pk_fast:
            extractor = extract_bulk_insert_columnar if want_columnar else extract_bulk_insert_params
            params_with_pk = extractor(
                objs_with_pk,
                schema.insert_attnames_with_pk,
                list(schema.insert_type_tags_with_pk),
                False,
            )
        if params_with_pk is None and schema.all_fields_with_pk_rich_ok:
            pending_const_defaults_with.clear()
            params_with_pk = prepare_bulk_create_rich_params(
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                columnar=want_columnar,
                check_empty_fields_cache=False,
                pending_defaults=pending_const_defaults_with,
            )
        if params_with_pk is None and schema.all_fields_with_pk_rich_ok:
            pending_const_defaults_with.clear()
            params_with_pk = _prepare_bulk_create_extended_params(
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                columnar=want_columnar,
                pending_defaults=pending_const_defaults_with,
            )
        if params_with_pk is None:
            return await _fb("unsupported_filter_or_value")

    params_without_pk = None
    if objs_without_pk:
        want_columnar = use_pg_unnest and len(objs_without_pk) > 1
        if schema.all_fields_without_pk_fast:
            extractor = extract_bulk_insert_columnar if want_columnar else extract_bulk_insert_params
            params_without_pk = extractor(
                objs_without_pk,
                schema.insert_attnames_without_pk,
                list(schema.insert_type_tags_without_pk),
                False,
            )
        if params_without_pk is None and schema.all_fields_without_pk_rich_ok:
            pending_const_defaults_without.clear()
            params_without_pk = prepare_bulk_create_rich_params(
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                columnar=want_columnar,
                check_empty_fields_cache=False,
                pending_defaults=pending_const_defaults_without,
            )
        if params_without_pk is None and schema.all_fields_without_pk_rich_ok:
            pending_const_defaults_without.clear()
            params_without_pk = _prepare_bulk_create_extended_params(
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                columnar=want_columnar,
                pending_defaults=pending_const_defaults_without,
            )
        if params_without_pk is None:
            return await _fb("unsupported_filter_or_value")

    ret_pk_coercions: list[int] | None = None
    ret_pk_converters: tuple[Any, ...] = ()
    if objs_without_pk and want_returning_without_pk:
        ret_meta = _get_returning_wire_coercions(schema, (schema.pk_spec,), conn)
        if ret_meta is None:
            return await _fb("non_primitive_or_converter")
        ret_pk_coercions = list(ret_meta[0])
        ret_pk_converters = ret_meta[1]

    statements: list[tuple[str, tuple[Any, ...], list[int] | None]] = []
    returning_stmt_indices: list[int] = []

    if objs_with_pk and params_with_pk is not None:
        max_batch_with = conn.ops.bulk_batch_size(
            [s.field for s in schema.insert_fields_with_pk], objs_with_pk
        )
        step_with_pk = max(min(batch_size, max_batch_with) if batch_size else max_batch_with, 1)
        cols = list(schema.insert_columns_with_pk)
        col_count = len(cols)
        columnar_with = use_pg_unnest and len(objs_with_pk) > 1
        if columnar_with:
            unnest_sql = (
                compile_pg_unnest_upsert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_with_pk, conn),
                    conflict_mode,
                    unique_cols,
                    update_cols,
                    None,
                )
                if conflict_mode
                else compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_with_pk, conn),
                    None,
                    ignore_conflicts,
                )
            )
        else:
            unnest_sql = None
        for start in range(0, len(objs_with_pk), step_with_pk):
            end = min(start + step_with_pk, len(objs_with_pk))
            chunk_len = end - start
            if columnar_with and unnest_sql is not None:
                exec_sql = unnest_sql
                chunk_params = (
                    params_with_pk
                    if (start == 0 and end == len(objs_with_pk))
                    else tuple(col_arr[start:end] for col_arr in params_with_pk)
                )
            else:
                exec_sql = (
                    compile_upsert(
                        schema.table,
                        cols,
                        chunk_len,
                        conflict_mode,
                        unique_cols,
                        update_cols,
                        None,
                    )
                    if conflict_mode
                    else compile_insert(schema.table, cols, chunk_len, None, ignore_conflicts)
                )
                chunk_params = params_with_pk[start * col_count : end * col_count]
            resolved_chunk = _resolve_wire_params(chunk_params, conn)
            if resolved_chunk is None:
                return await _fb("non_primitive_or_converter")
            statements.append((exec_sql, resolved_chunk, None))

    if objs_without_pk and params_without_pk is not None:
        max_batch_without = conn.ops.bulk_batch_size(
            [s.field for s in schema.insert_fields_without_pk], objs_without_pk
        )
        step_without_pk = max(
            min(batch_size, max_batch_without) if batch_size else max_batch_without, 1
        )
        cols = list(schema.insert_columns_without_pk)
        col_count = len(cols)
        ret_col = schema.pk_column if want_returning_without_pk else None
        columnar_without = use_pg_unnest and len(objs_without_pk) > 1
        if columnar_without:
            unnest_sql = (
                compile_pg_unnest_upsert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk, conn),
                    conflict_mode,
                    unique_cols,
                    update_cols,
                    ret_col,
                )
                if conflict_mode
                else compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk, conn),
                    ret_col,
                    ignore_conflicts,
                )
            )
        else:
            unnest_sql = None
        for start in range(0, len(objs_without_pk), step_without_pk):
            end = min(start + step_without_pk, len(objs_without_pk))
            chunk_len = end - start
            if columnar_without and unnest_sql is not None:
                exec_sql = unnest_sql
                chunk_params = (
                    params_without_pk
                    if (start == 0 and end == len(objs_without_pk))
                    else tuple(col_arr[start:end] for col_arr in params_without_pk)
                )
            else:
                exec_sql = (
                    compile_upsert(
                        schema.table,
                        cols,
                        chunk_len,
                        conflict_mode,
                        unique_cols,
                        update_cols,
                        ret_col,
                    )
                    if conflict_mode
                    else compile_insert(schema.table, cols, chunk_len, ret_col, ignore_conflicts)
                )
                chunk_params = params_without_pk[start * col_count : end * col_count]
            resolved_chunk = _resolve_wire_params(chunk_params, conn)
            if resolved_chunk is None:
                return await _fb("non_primitive_or_converter")
            if want_returning_without_pk:
                returning_stmt_indices.append(len(statements))
                statements.append((exec_sql, resolved_chunk, ret_pk_coercions))
            else:
                statements.append((exec_sql, resolved_chunk, None))

    loop = asyncio.get_running_loop()
    with conn.wrap_database_errors:
        batch_results = await loop.run_in_executor(
            _get_async_executor(),
            async_wire_exec_write_batch,
            dsn,
            statements,
            len(statements) > 1,
            prepare_threshold,
        )
    if batch_results is None:
        return await _fb("async_wire_exec_fallback")

    if objs_with_pk:
        finalize_bulk_insert_objs(objs_with_pk, pk_attname, db_alias, None)
    if objs_without_pk and want_returning_without_pk:
        returned_rows: list[Any] = []
        for sidx in returning_stmt_indices:
            rows_part = batch_results[sidx][1]
            if rows_part:
                if ret_pk_converters:
                    rows_part = apply_row_converters(rows_part, list(ret_pk_converters), conn)
                returned_rows.extend(rows_part)
        finalize_bulk_insert_objs(objs_without_pk, pk_attname, db_alias, returned_rows)
    if apply_const_defaults_after:
        for obj, att, val in pending_const_defaults_with:
            obj.__dict__[att] = val
        for obj, att, val in pending_const_defaults_without:
            obj.__dict__[att] = val

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return objs_list


async def patched_abulk_update_impl(
    self: QuerySet,
    orig_abulk_update: Any,
    objs: Any,
    fields: Any,
    batch_size: int | None = None,
) -> int:
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")
    if not fields:
        raise ValueError("Field names must be given to bulk_update().")
    objs_tuple = tuple(objs)
    if not all(obj._is_pk_set() for obj in objs_tuple):
        raise ValueError("All bulk_update() objects must have a primary key set.")

    opts = self.model._meta
    field_objs = [opts.get_field(name) for name in fields]
    if any(not f.concrete for f in field_objs):
        raise ValueError("bulk_update() can only be used with concrete fields.")
    all_pk_fields = set(opts.pk_fields)
    for parent in opts.all_parents:
        all_pk_fields.update(parent._meta.pk_fields)
    if any(f in all_pk_fields for f in field_objs):
        raise ValueError("bulk_update() cannot be used with primary key fields.")

    if not objs_tuple:
        record_native_execution(empty_short_circuit=True)
        if is_direct_driver_enabled():
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
        return 0

    if not is_direct_driver_enabled():
        return await orig_abulk_update(
            self, objs_tuple, [f.name for f in field_objs], batch_size=batch_size
        )

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_abulk_update(
            self, objs_tuple, [f.name for f in field_objs], batch_size=batch_size
        )

    if not _has_standard_qs_methods(self, ("bulk_update", "filter", "update")):
        return await _fb("custom_queryset_method")

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")

    if (
        plan is None
        or has_non_shadow_query(self)
        or getattr(self, "_native_combinator_plan", None) is not None
        or getattr(self, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_filtered_relations", None)
        or getattr(self, "_native_has_outer_ref", False)
    ):
        return await _fb("direct_query_access")

    if (
        schema.pk_spec.fast_type_tag == 0
        and not schema.pk_spec.is_rich
        and not schema.pk_spec.is_custom_presave_ok
    ):
        return await _fb("unsupported_filter_or_value")

    field_specs: list[FieldSpec] = []
    seen_attnames: set[str] = set()
    for f in field_objs:
        if getattr(f, "generated", False):
            return await _fb("custom_field_presave_or_default")
        spec = schema.fields_by_lookup_name.get(f.attname)
        if spec is None or (
            spec.fast_type_tag == 0 and not spec.is_rich and not spec.is_custom_presave_ok
        ):
            return await _fb("unsupported_filter_or_value")
        if spec.attname not in seen_attnames:
            seen_attnames.add(spec.attname)
            field_specs.append(spec)

    model_cls = self.model
    objs_list = list(objs_tuple)
    for obj in objs_list:
        if type(obj) is not model_cls:
            return await _fb("unsupported_filter_or_value")

    self._for_write = True
    db_alias = self.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    ok_where, where_is_empty, extra_where_sql, extra_where_params, where_reason = (
        _compile_bulk_update_where(self, plan, schema, conn, db_alias)
    )
    if not ok_where:
        return await _fb(where_reason or "direct_query_access")

    prepare_related_fields_for_bulk(
        objs_list,
        schema,
        "bulk_update",
        db_alias,
        field_specs=field_specs,
        field_objs=field_objs,
    )

    if where_is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    max_batch_size = conn.ops.bulk_batch_size([opts.pk, opts.pk, *field_objs], objs_tuple)
    effective_batch = max(min(batch_size, max_batch_size) if batch_size else max_batch_size, 1)
    max_query_params = conn.features.max_query_params
    if extra_where_params and max_query_params is not None:
        params_per_row = 2 * len(field_specs) + 1
        avail = max_query_params - len(extra_where_params)
        if avail < params_per_row:
            return await _fb("unsupported_filter_or_value")
        effective_batch = min(effective_batch, avail // params_per_row)

    field_attnames = tuple(spec.attname for spec in field_specs)
    field_type_tags = [spec.fast_type_tag for spec in field_specs]
    batches_params = None
    if schema.pk_spec.fast_type_tag != 0 and all(t != 0 for t in field_type_tags):
        batches_params = extract_bulk_update_batches(
            objs_list,
            schema.pk_spec.attname,
            schema.pk_spec.fast_type_tag,
            field_attnames,
            field_type_tags,
            effective_batch,
        )
    if batches_params is None:
        batches_params = _extract_bulk_update_batches_rich(
            objs_list, schema.pk_spec, field_specs, effective_batch, conn
        )
    if batches_params is None:
        return await _fb("unsupported_filter_or_value")

    field_columns = [spec.column for spec in field_specs]
    pg_cast = _pg_cast_types(field_specs, conn)
    if any(not t for t in pg_cast):
        return await _fb("unsupported_filter_or_value")

    sql_by_chunk_len: dict[int, str] = {}
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]] = []
    start = 0
    total = len(objs_list)
    for batch_params in batches_params:
        end = min(start + effective_batch, total)
        chunk_len = end - start
        sql_str = sql_by_chunk_len.get(chunk_len)
        if sql_str is None:
            sql_str = compile_bulk_update(
                schema.table,
                schema.pk_column,
                field_columns,
                chunk_len,
                pg_cast,
            )
            if extra_where_sql:
                sql_str = f"{sql_str}{extra_where_sql}"
            sql_by_chunk_len[chunk_len] = sql_str
        exec_params = (
            batch_params + extra_where_params if extra_where_params else batch_params
        )
        resolved_chunk = _resolve_wire_params(exec_params, conn)
        if resolved_chunk is None:
            return await _fb("non_primitive_or_converter")
        statements.append((sql_str, resolved_chunk, None))
        start = end

    loop = asyncio.get_running_loop()
    with conn.wrap_database_errors:
        batch_results = await loop.run_in_executor(
            _get_async_executor(),
            async_wire_exec_write_batch,
            dsn,
            statements,
            len(statements) > 1,
            prepare_threshold,
        )
    if batch_results is None:
        return await _fb("async_wire_exec_fallback")

    rows_updated = sum(int(res[0]) for res in batch_results if res[0] and res[0] > 0)
    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    return rows_updated


def _prepare_async_upsert_lookup(
    qs: QuerySet,
    plan: Any,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    conn: Any,
    db_alias: str,
    *,
    is_deferred_active: bool,
    selected_specs: tuple[FieldSpec, ...],
    for_update: bool,
) -> tuple[
    bool,
    bool,
    str,
    tuple[Any, ...],
    tuple[str, ...],
    bytes,
    bool,
    str | None,
]:
    select_cols = tuple(s.column for s in selected_specs) if is_deferred_active else schema.columns
    select_refs = (
        tuple((s.parent_join_key, s.column) for s in selected_specs)
        if is_deferred_active
        else schema.select_refs
    )
    if is_deferred_active:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        coercions = _resolve_wire_items_coercions(schema, exec_items, {}, conn)
        if coercions is None:
            return False, False, "", (), (), b"", False, "non_primitive_or_converter"
        coercions_b = bytes(coercions)
        attnames = tuple(s.attname for s in selected_specs)
        use_inline = not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )
    else:
        eligible, coercions_b, use_inline = _get_model_wire_meta(schema, conn)
        if not eligible:
            return False, False, "", (), (), b"", False, "non_primitive_or_converter"
        attnames = schema.attnames

    has_qs_ops = _has_non_defer_ops(qs, plan)
    if not has_qs_ops and getattr(qs, "_native_for_update", None) is None:
        ok_lookup, filter_terms, filter_params = _prepare_exact_lookup_kwargs(schema, kwargs)
        if ok_lookup and filter_terms is not None and filter_params is not None:
            sql_sel = _get_exact_lookup_sql(
                schema.table, select_cols, filter_terms, MAX_GET_RESULTS, for_update
            )
            resolved_params = _resolve_wire_params(filter_params, conn)
            if resolved_params is None:
                return False, False, "", (), (), b"", False, "non_primitive_or_converter"
            return True, False, sql_sel, resolved_params, attnames, coercions_b, use_inline, None

    ok_plan, lookup_is_empty, lookup_plan, lookup_reason = _build_upsert_lookup_plan(
        qs,
        plan,
        schema,
        kwargs,
        conn,
        db_alias,
        force_for_update=for_update,
        select_refs=select_refs,
    )
    if not ok_plan:
        return (
            False,
            False,
            "",
            (),
            (),
            b"",
            False,
            lookup_reason or "unsupported_filter_or_value",
        )
    if lookup_is_empty:
        return True, True, "", (), attnames, coercions_b, use_inline, None
    is_empty, sql_sel, raw_params = lookup_plan.compile_select("postgresql")
    if is_empty:
        return True, True, "", (), attnames, coercions_b, use_inline, None
    resolved_params = _resolve_wire_params(raw_params, conn)
    if resolved_params is None:
        return False, False, "", (), (), b"", False, "non_primitive_or_converter"
    return True, False, sql_sel, resolved_params, attnames, coercions_b, use_inline, None


async def patched_aget_or_create_impl(
    self: QuerySet,
    orig_aget_or_create: Any,
    defaults: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[Any, bool]:
    if not is_direct_driver_enabled():
        return await orig_aget_or_create(self, defaults=defaults, **kwargs)

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_aget_or_create(self, defaults=defaults, **kwargs)

    if not _has_standard_qs_methods(self, ("get_or_create", "get", "create")):
        return await _fb("custom_queryset_method")

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if (
        plan is None
        or schema is None
        or schema.is_mti
        or has_non_shadow_query(self)
        or getattr(self, "_native_combinator_plan", None) is not None
        or getattr(self, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_filtered_relations", None)
        or getattr(self, "_native_has_outer_ref", False)
        or getattr(self, "_native_select_related", ())
        or getattr(self, "_prefetch_related_lookups", ())
        or getattr(self, "_native_for_update", None) is not None
        or self._iterable_class is not ModelIterable
        or self._fields is not None
    ):
        return await _fb("unsupported_upsert_plan")

    ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
        schema, getattr(self, "_native_deferred", None)
    )
    if not ok_def:
        return await _fb("deferred_fields")

    ok_create, create_reason = can_native_create(schema)
    if not ok_create:
        return await _fb(create_reason or "custom_save_or_init")

    cls = self.model
    if cls.save is not models.Model.save:
        return await _fb("custom_save_or_init")
    if _has_any_save_signals(cls):
        return await _fb("has_signals")
    if not can_fast_direct_create(schema) or not can_hydrate_model_natively(schema):
        return await _fb("custom_save_or_init")

    self._for_write = True
    db_alias = self.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    (
        ok_sel,
        lookup_is_empty,
        sql_sel,
        sel_params,
        attnames,
        coercions_b,
        use_inline,
        sel_reason,
    ) = _prepare_async_upsert_lookup(
        self,
        plan,
        schema,
        kwargs,
        conn,
        db_alias,
        is_deferred_active=is_deferred_active,
        selected_specs=selected_specs,
        for_update=False,
    )
    if not ok_sel:
        return await _fb(sel_reason or "unsupported_filter_or_value")

    loop = asyncio.get_running_loop()
    executor = _get_async_executor()
    if lookup_is_empty:
        hydrated: list[Any] = []
    else:
        rows = await loop.run_in_executor(
            executor,
            async_wire_exec_models,
            dsn,
            sql_sel,
            sel_params,
            cls,
            ModelState,
            db_alias,
            attnames,
            coercions_b,
            use_inline,
            prepare_threshold,
        )
        if rows is None:
            return await _fb("async_wire_exec_fallback")
        hydrated = rows

    if len(hydrated) == 1:
        _apply_known_related_objects(self, hydrated)
        record_native_execution(empty_short_circuit=False)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return hydrated[0], False
    if len(hydrated) > 1:
        _raise_multiple_objects(cls, len(hydrated))

    params = self._extract_model_params(defaults, **kwargs)
    resolved = dict(resolve_callables(params))
    if schema.file_fields and kwargs_has_uncommitted_file(schema, resolved):
        return await _fb("uncommitted_file")

    try:
        ok_ins, instance, ins_reason = await _async_create_on_pool(
            dsn, conn, db_alias, schema, resolved, prepare_threshold
        )
        if not ok_ins:
            return await _fb(ins_reason or "async_wire_exec_fallback")
        record_native_execution(empty_short_circuit=False)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return instance, True
    except IntegrityError:
        if lookup_is_empty:
            raise
        retry_rows = await loop.run_in_executor(
            executor,
            async_wire_exec_models,
            dsn,
            sql_sel,
            sel_params,
            cls,
            ModelState,
            db_alias,
            attnames,
            coercions_b,
            use_inline,
            prepare_threshold,
        )
        if retry_rows is None:
            raise
        if len(retry_rows) == 1:
            _apply_known_related_objects(self, retry_rows)
            record_native_execution(empty_short_circuit=False)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return retry_rows[0], False
        if len(retry_rows) > 1:
            _raise_multiple_objects(cls, len(retry_rows))
        raise


def _prepare_async_uoc_update(
    schema: ModelNativeSchema,
    write_meta: Any,
    resolved_update_defaults: dict[str, Any],
    conn: Any,
) -> tuple[
    bool,
    str | None,
    tuple[Any, ...] | None,
    list[tuple[str, Any]],
    list[tuple[str, Any, bool]],
]:
    if not resolved_update_defaults and not write_meta.extra_uoc_specs:
        return True, None, None, [], []

    for extra_spec in write_meta.extra_uoc_specs:
        if (
            extra_spec.auto_now
            or extra_spec.name in resolved_update_defaults
            or extra_spec.attname in resolved_update_defaults
        ):
            continue
        # Standard Date/DateTime/Time fields with auto_now=False have a no-op
        # pre_save(add=False) that leaves the stored value unchanged. Any other
        # custom pre_save field must fall back to Django's full save().
        if type(extra_spec.field) not in (
            models.DateField,
            models.DateTimeField,
            models.TimeField,
        ):
            return False, None, None, [], []

    uoc_names = set(resolved_update_defaults)
    update_specs: list[FieldSpec] = [
        s
        for s in write_meta.non_pk_fields
        if s.auto_now or s.name in uoc_names or s.attname in uoc_names
    ]
    if not update_specs:
        return True, None, None, [], []

    upd_params: list[Any] = []
    attr_updates: list[tuple[str, Any]] = []
    fk_cache_updates: list[tuple[str, Any, bool]] = []

    for spec in update_specs:
        if spec.auto_now:
            raw_val = compute_auto_now_value(spec)
            ok, db_param = _prep_upsert_write_scalar(spec, raw_val, conn)
            if not ok:
                return False, None, None, [], []
            upd_params.append(db_param)
            attr_updates.append((spec.attname, raw_val))
            continue

        if spec.attname in resolved_update_defaults:
            raw_val = resolved_update_defaults[spec.attname]
            if spec.is_foreign_key:
                fk_cache_updates.append((spec.name, None, True))
        elif spec.name in resolved_update_defaults:
            raw_val = resolved_update_defaults[spec.name]
            if spec.is_foreign_key:
                if raw_val is None:
                    fk_cache_updates.append((spec.name, None, False))
                elif isinstance(raw_val, spec.field.related_model):
                    if not raw_val._is_pk_set():
                        raise ValueError(
                            f"save() prohibited to prevent data loss due to unsaved "
                            f"related object '{spec.name}'."
                        )
                    rel_obj = raw_val
                    raw_val = getattr(rel_obj, spec.field.target_field.attname)
                    fk_cache_updates.append((spec.name, rel_obj, False))
                else:
                    return False, None, None, [], []
        else:
            return False, None, None, [], []

        ok, db_param = _prep_upsert_write_scalar(spec, raw_val, conn)
        if not ok:
            return False, None, None, [], []
        upd_params.append(db_param)
        attr_updates.append((spec.attname, raw_val))

    resolved_prefix = _resolve_wire_params(tuple(upd_params), conn)
    if resolved_prefix is None:
        return False, None, None, [], []
    upd_cols = tuple(s.column for s in update_specs)
    sql_upd = _get_pk_update_sql(schema.table, schema.pk_column, upd_cols)
    return True, sql_upd, resolved_prefix, attr_updates, fk_cache_updates


def _apply_uoc_obj_updates(
    obj: Any,
    attr_updates: list[tuple[str, Any]],
    fk_cache_updates: list[tuple[str, Any, bool]],
    db_alias: str,
) -> None:
    obj_dict = obj.__dict__
    for att, val in attr_updates:
        obj_dict[att] = val
    if fk_cache_updates:
        fc = obj._state.fields_cache
        for fk_name, rel_obj, should_pop in fk_cache_updates:
            if should_pop:
                fc.pop(fk_name, None)
            else:
                fc[fk_name] = rel_obj
    obj._state.db = db_alias
    obj._state.adding = False


async def patched_aupdate_or_create_impl(
    self: QuerySet,
    orig_aupdate_or_create: Any,
    defaults: dict[str, Any] | None = None,
    create_defaults: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[Any, bool]:
    if not is_direct_driver_enabled():
        return await orig_aupdate_or_create(
            self, defaults=defaults, create_defaults=create_defaults, **kwargs
        )

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_aupdate_or_create(
            self, defaults=defaults, create_defaults=create_defaults, **kwargs
        )

    if not _has_standard_qs_methods(
        self, ("update_or_create", "get_or_create", "get", "create", "select_for_update")
    ):
        return await _fb("custom_queryset_method")

    update_defaults = defaults or {}
    effective_create_defaults = update_defaults if create_defaults is None else create_defaults

    _flush_async_deferred_filter(self)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if (
        plan is None
        or schema is None
        or schema.is_mti
        or has_non_shadow_query(self)
        or getattr(self, "_native_combinator_plan", None) is not None
        or getattr(self, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_filtered_relations", None)
        or getattr(self, "_native_has_outer_ref", False)
        or getattr(self, "_native_select_related", ())
        or getattr(self, "_prefetch_related_lookups", ())
        or self._iterable_class is not ModelIterable
        or self._fields is not None
    ):
        return await _fb("unsupported_upsert_plan")

    ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
        schema, getattr(self, "_native_deferred", None)
    )
    if not ok_def:
        return await _fb("deferred_fields")

    ok_create, create_reason = can_native_create(schema)
    if not ok_create:
        return await _fb(create_reason or "custom_save_or_init")

    cls = self.model
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    if cls.save is not models.Model.save:
        return await _fb("custom_save_or_init")
    if _has_any_save_signals(cls):
        return await _fb("has_signals")
    if not can_fast_direct_create(schema) or not can_hydrate_model_natively(schema):
        return await _fb("custom_save_or_init")

    write_meta = _get_write_meta(schema)
    if (
        not has_standard_save_internals(cls)
        or not is_standard_base_manager(concrete_cls)
        or cls._meta.select_on_save
        or concrete_cls._meta.select_on_save
        or not write_meta.standard_returning_fields
        or schema.file_fields
    ):
        return await _fb("custom_save_or_init")

    concrete_non_pk_names = cls._meta._non_pk_concrete_field_names
    if update_defaults and not concrete_non_pk_names.issuperset(update_defaults):
        return await _fb("unsupported_write_option")

    self._for_write = True
    db_alias = self.db
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    (
        ok_sel,
        lookup_is_empty,
        sql_sel_fu,
        sel_params,
        attnames,
        coercions_b,
        use_inline,
        sel_reason,
    ) = _prepare_async_upsert_lookup(
        self,
        plan,
        schema,
        kwargs,
        conn,
        db_alias,
        is_deferred_active=is_deferred_active,
        selected_specs=selected_specs,
        for_update=True,
    )
    if not ok_sel:
        return await _fb(sel_reason or "unsupported_filter_or_value")

    pk_col_idx = attnames.index(schema.pk_spec.attname)
    has_update_callables = any(callable(v) for v in update_defaults.values())
    loop = asyncio.get_running_loop()
    executor = _get_async_executor()

    async def _run_locked_update(
        resolved_upd: dict[str, Any],
    ) -> tuple[str, Any]:
        ok_u, sql_upd, upd_prefix, attr_updates, fk_cache_updates = _prepare_async_uoc_update(
            schema, write_meta, resolved_upd, conn
        )
        if not ok_u:
            return "fallback", None
        with conn.wrap_database_errors:
            res = await loop.run_in_executor(
                executor,
                async_wire_exec_select_for_update_and_write,
                dsn,
                sql_sel_fu,
                sel_params,
                pk_col_idx,
                sql_upd,
                upd_prefix,
                cls,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
                prepare_threshold,
            )
        if res is None:
            return "fallback", None
        rows, affected = res
        if len(rows) > 1:
            _raise_multiple_objects(cls, len(rows))
        if len(rows) == 0:
            return "missing", None
        obj = rows[0]
        if sql_upd is not None and affected <= 0:
            raise obj.NotUpdated("Save with update_fields did not affect any rows.")
        _apply_known_related_objects(self, [obj])
        _apply_uoc_obj_updates(obj, attr_updates, fk_cache_updates, db_alias)
        return "updated", obj

    if not lookup_is_empty and not has_update_callables:
        status, updated_obj = await _run_locked_update(update_defaults)
        if status == "fallback":
            return await _fb("async_wire_exec_fallback")
        if status == "updated":
            record_native_execution(empty_short_circuit=False)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return updated_obj, False
    elif not lookup_is_empty and has_update_callables:
        probe_sql = sql_sel_fu[:-11] if sql_sel_fu.endswith(" FOR UPDATE") else sql_sel_fu
        probe_rows = await loop.run_in_executor(
            executor,
            async_wire_exec_models,
            dsn,
            probe_sql,
            sel_params,
            cls,
            ModelState,
            db_alias,
            attnames,
            coercions_b,
            use_inline,
            prepare_threshold,
        )
        if probe_rows is None:
            return await _fb("async_wire_exec_fallback")
        if len(probe_rows) > 1:
            _raise_multiple_objects(cls, len(probe_rows))
        if len(probe_rows) == 1:
            resolved_upd = dict(resolve_callables(update_defaults))
            status, updated_obj = await _run_locked_update(resolved_upd)
            if status == "fallback":
                return await _fb("async_wire_exec_fallback")
            if status == "updated":
                record_native_execution(empty_short_circuit=False)
                _ASYNC_WIRE_TELEMETRY.record_execution()
                record_external_wire_execution()
                return updated_obj, False

    params = self._extract_model_params(effective_create_defaults, **kwargs)
    resolved_create = dict(resolve_callables(params))
    try:
        ok_ins, instance, ins_reason = await _async_create_on_pool(
            dsn, conn, db_alias, schema, resolved_create, prepare_threshold
        )
        if not ok_ins:
            return await _fb(ins_reason or "async_wire_exec_fallback")
        record_native_execution(empty_short_circuit=False)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return instance, True
    except IntegrityError:
        if lookup_is_empty:
            raise
        resolved_upd = (
            dict(resolve_callables(update_defaults)) if has_update_callables else update_defaults
        )
        status, updated_obj = await _run_locked_update(resolved_upd)
        if status == "updated":
            record_native_execution(empty_short_circuit=False)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return updated_obj, False
        raise


async def patched_model_asave_impl(
    self: models.Model,
    orig_asave: Any,
    *,
    force_insert: Any = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Any = None,
) -> None:
    if not is_direct_driver_enabled():
        return await orig_asave(
            self,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_asave(
            self,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    origin = self.__class__
    concrete_cls = origin._meta.concrete_model if origin._meta.proxy else origin

    if origin.save is not models.Model.save:
        return await _fb("custom_save_or_init")

    schema = get_native_schema(origin)
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")

    if not schema.standard_insert_fields:
        return await _fb("custom_field_presave_or_default")

    write_meta = _get_write_meta(schema)
    if (
        not has_standard_save_internals(origin)
        or not write_meta.standard_returning_fields
        or not is_standard_insert_base_manager(concrete_cls)
        or origin._meta.select_on_save
        or concrete_cls._meta.select_on_save
        or type(force_insert) is not bool
        or schema.file_fields
    ):
        return await _fb("custom_save_or_init")

    if _has_any_save_signals(origin):
        return await _fb("has_signals")

    if force_insert and (force_update or update_fields):
        raise ValueError("Cannot force both insert and updating in model saving.")

    db_alias = using or router.db_for_write(origin, instance=self)
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    if (schema.has_foreign_keys or write_meta.has_private_relations) and self._state.fields_cache:
        self._prepare_related_fields_for_save(operation_name="save")

    pk_attname = schema.pk_spec.attname
    update_fields_set: frozenset[str] | None = None
    if update_fields is not None:
        if not update_fields:
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return
        update_fields_set = frozenset(update_fields)
        not_updatable = update_fields_set.difference(origin._meta._non_pk_concrete_field_names)
        if not_updatable:
            raise ValueError(
                "The following fields do not exist in this model, are m2m "
                "fields, primary keys, or are non-concrete fields: %s"
                % ", ".join(not_updatable)
            )
    else:
        inst_dict = self.__dict__
        if (
            not force_insert
            and db_alias == self._state.db
            and inst_dict.get(pk_attname) is not None
        ):
            deferred_fields = [s.attname for s in schema.concrete_fields if s.attname not in inst_dict]
            if deferred_fields:
                deferred_set = set(deferred_fields)
                loaded_fields = [
                    s.attname for s in write_meta.non_pk_fields if s.attname not in deferred_set
                ]
                if loaded_fields:
                    update_fields_set = frozenset(loaded_fields)

    std_update_base_mgr = is_standard_base_manager(concrete_cls)
    pk_val = self.__dict__.get(pk_attname)
    pk_set = pk_val is not None
    if not pk_set:
        auto_pk = concrete_cls._meta.pk.get_pk_value_on_save(self)
        if auto_pk is not None:
            setattr(self, pk_attname, auto_pk)
            pk_val = self.__dict__.get(pk_attname)
            pk_set = pk_val is not None

    if not pk_set and (force_update or update_fields_set):
        raise ValueError("Cannot force an update in save() with no primary key.")

    effective_force_insert = force_insert
    if (
        not effective_force_insert
        and not force_update
        and self._state.adding
        and write_meta.pk_has_default
    ):
        effective_force_insert = True

    loop = asyncio.get_running_loop()
    executor = _get_async_executor()
    updated = False

    if pk_set and not effective_force_insert:
        if not std_update_base_mgr:
            return await _fb("custom_save_or_init")
        if update_fields_set is not None:
            plan_cache = write_meta.update_fields_plan_cache
            cached_plan = plan_cache.get(update_fields_set)
            if cached_plan is not None:
                upd_specs, upd_attnames, upd_tags, sql_upd, upd_all_fast = cached_plan
            else:
                target_specs = [
                    s
                    for s in write_meta.non_pk_fields
                    if s.name in update_fields_set or s.attname in update_fields_set
                ]
                if not target_specs:
                    return await _fb("unsupported_write_option")
                upd_specs = tuple(target_specs) + (schema.pk_spec,)
                upd_attnames = tuple(s.attname for s in upd_specs)
                upd_tags = [s.fast_type_tag for s in upd_specs]
                upd_all_fast = all(t != 0 for t in upd_tags)
                sql_upd = _get_pk_update_sql(
                    schema.table, schema.pk_column, tuple(s.column for s in target_specs)
                )
                if len(plan_cache) < 256:
                    plan_cache[update_fields_set] = (
                        upd_specs,
                        upd_attnames,
                        upd_tags,
                        sql_upd,
                        upd_all_fast,
                    )
            if schema.auto_now_fields:
                for spec in schema.auto_now_fields:
                    if spec.name in update_fields_set or spec.attname in update_fields_set:
                        setattr(self, spec.attname, compute_auto_now_value(spec))
        else:
            if not write_meta.non_pk_fields:
                return await _fb("unsupported_write_option")
            if schema.auto_now_fields:
                for spec in schema.auto_now_fields:
                    setattr(self, spec.attname, compute_auto_now_value(spec))
            upd_specs = write_meta.full_update_specs
            upd_attnames = write_meta.full_update_attnames
            upd_tags = list(write_meta.full_update_type_tags)
            upd_all_fast = write_meta.all_fields_fast
            sql_upd = write_meta.full_update_sql

        pending_upd_defaults: list[tuple[str, Any]] = []
        upd_params = _extract_instance_params_any(
            self,
            upd_specs,
            upd_attnames,
            upd_tags,
            conn,
            all_fast=upd_all_fast,
            load_deferred=True,
            pending_defaults=pending_upd_defaults,
        )
        if upd_params is None or upd_params[-1] is None:
            return await _fb("unsupported_filter_or_value")

        resolved_upd = _resolve_wire_params(upd_params, conn)
        if resolved_upd is None:
            return await _fb("non_primitive_or_converter")

        with conn.wrap_database_errors:
            wire_res = await loop.run_in_executor(
                executor,
                async_wire_exec_write,
                dsn,
                sql_upd,
                resolved_upd,
                False,
                prepare_threshold,
            )
        if wire_res is None:
            return await _fb("async_wire_exec_fallback")

        updated = bool(wire_res[0] and wire_res[0] > 0)
        if updated:
            for att, val in pending_upd_defaults:
                self.__dict__[att] = val
            self._state.db = db_alias
            self._state.adding = False
            record_native_execution(empty_short_circuit=False)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return
        if force_update:
            raise self.NotUpdated("Forced update did not affect any rows.")
        if update_fields_set:
            raise self.NotUpdated("Save with update_fields did not affect any rows.")

    if not updated:
        if schema.auto_now_or_add_fields:
            for spec in schema.auto_now_or_add_fields:
                setattr(self, spec.attname, compute_auto_now_value(spec))

        include_pk = pk_set or (not schema.pk_is_auto)
        insert_specs = (
            schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        )
        returning_pk = (not include_pk) and schema.pk_is_auto

        if schema.now_db_default_fields and has_now_db_default_in_objs([self], schema):
            return await _fb("now_db_default")

        insert_attnames = (
            schema.insert_attnames_with_pk if include_pk else schema.insert_attnames_without_pk
        )
        insert_tags = (
            list(schema.insert_type_tags_with_pk)
            if include_pk
            else list(schema.insert_type_tags_without_pk)
        )
        ins_all_fast = (
            schema.all_fields_with_pk_fast if include_pk else schema.all_fields_without_pk_fast
        )
        pending_ins_defaults: list[tuple[str, Any]] = []
        ins_params = _extract_instance_params_any(
            self,
            insert_specs,
            insert_attnames,
            insert_tags,
            conn,
            all_fast=ins_all_fast,
            load_deferred=True,
            pending_defaults=pending_ins_defaults,
        )
        if ins_params is None:
            return await _fb("unsupported_filter_or_value")

        resolved_ins = _resolve_wire_params(ins_params, conn)
        if resolved_ins is None:
            return await _fb("non_primitive_or_converter")

        sql_ins = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        with conn.wrap_database_errors:
            wire_res = await loop.run_in_executor(
                executor,
                async_wire_exec_write,
                dsn,
                sql_ins,
                resolved_ins,
                returning_pk,
                prepare_threshold,
            )
        if wire_res is None:
            return await _fb("async_wire_exec_fallback")

        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                raise RuntimeError("INSERT RETURNING did not return generated primary key")
            self.__dict__[pk_attname] = ret_val
        elif schema.pk_is_auto and type(self.__dict__.get(pk_attname)) is str:
            self.__dict__[pk_attname] = ins_params[schema.pk_index]
        for att, val in pending_ins_defaults:
            self.__dict__[att] = val
        self._state.db = db_alias
        self._state.adding = False
        record_native_execution(empty_short_circuit=False)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()


async def patched_model_adelete_impl(
    self: models.Model,
    orig_adelete: Any,
    using: str | None = None,
    keep_parents: bool = False,
) -> tuple[int, dict[str, int]]:
    if not self._is_pk_set():
        raise ValueError(
            "%s object can't be deleted because its %s attribute is set "
            "to None." % (self._meta.object_name, self._meta.pk.attname)
        )
    if not is_direct_driver_enabled():
        return await orig_adelete(self, using=using, keep_parents=keep_parents)

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_adelete(self, using=using, keep_parents=keep_parents)

    model = self.__class__
    if model.delete is not models.Model.delete:
        return await _fb("custom_delete")

    schema = get_native_schema(model)
    if schema is None or schema.is_mti or model._meta.proxy:
        return await _fb("model_inheritance_or_proxy")
    if not _pk_is_supported_scalar(schema):
        return await _fb("has_cascade_or_private_relations")

    ok_del, del_reason = can_native_delete(schema)
    if not ok_del:
        return await _fb(del_reason or "has_cascade_or_private_relations")

    db_alias = using or router.db_for_write(model, instance=self)
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    raw_pk = getattr(self, schema.pk_spec.attname)
    pk_param = _prep_pk_param(schema.pk_spec, raw_pk, conn)
    resolved_params = _resolve_wire_params((pk_param,), conn)
    if resolved_params is None:
        return await _fb("non_primitive_or_converter")

    qn = conn.ops.quote_name
    sql_str = f"DELETE FROM {qn(schema.table)} WHERE {qn(schema.pk_column)} IN (%s)"
    loop = asyncio.get_running_loop()
    with conn.wrap_database_errors:
        wire_res = await loop.run_in_executor(
            _get_async_executor(),
            async_wire_exec_write,
            dsn,
            sql_str,
            resolved_params,
            False,
            prepare_threshold,
        )
    if wire_res is None:
        return await _fb("async_wire_exec_fallback")

    setattr(self, model._meta.pk.attname, None)
    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
    count = int(wire_res[0]) if wire_res[0] and wire_res[0] > 0 else 0
    return count, {model._meta.label: count}


async def patched_model_arefresh_from_db_impl(
    self: models.Model,
    orig_arefresh: Any,
    using: str | None = None,
    fields: Any = None,
    from_queryset: Any = None,
) -> None:
    if not is_direct_driver_enabled():
        return await orig_arefresh(
            self, using=using, fields=fields, from_queryset=from_queryset
        )

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_arefresh(self, using=using, fields=fields, from_queryset=from_queryset)

    cls = self.__class__
    if cls.refresh_from_db is not models.Model.refresh_from_db:
        return await _fb("custom_refresh")
    if from_queryset is not None:
        return await _fb("unsupported_write_option")

    schema = get_native_schema(cls)
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")
    if not is_standard_base_manager(cls):
        return await _fb("custom_save_or_init")
    if not can_hydrate_model_natively(schema):
        return await _fb("custom_model_hydration")

    pk_val = self.__dict__.get(schema.pk_spec.attname)
    if pk_val is None:
        return await _fb("unsupported_filter_or_value")
    ok_pk, prepped_pk, _ = _prep_write_scalar(schema.pk_spec, pk_val)
    if not ok_pk:
        return await _fb("unsupported_filter_or_value")

    db_alias = using or router.db_for_read(cls, instance=self)
    dsn, conn, prepare_threshold, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or dsn is None or conn is None:
        return await _fb(reason or "guard_rejected")

    inst_dict = self.__dict__
    deferred_fields = [s.attname for s in schema.concrete_fields if s.attname not in inst_dict]
    if fields is None:
        if deferred_fields:
            deferred_set = set(deferred_fields)
            target_specs = tuple(
                s for s in schema.concrete_fields if s.attname not in deferred_set
            )
            if not target_specs:
                return await _fb("unsupported_write_option")
        else:
            target_specs = schema.concrete_fields
        fields_set: set[str] | None = None
    else:
        fields_list = list(fields)
        fields_set = set(fields_list)
        prefetched_cache = getattr(self, "_prefetched_objects_cache", None)
        prefetched_hits: list[str] = []
        if prefetched_cache:
            for fld in list(fields_set):
                if fld in prefetched_cache:
                    prefetched_hits.append(fld)
                    fields_set.remove(fld)
        if not fields_set:
            if prefetched_cache:
                for fld in prefetched_hits:
                    prefetched_cache.pop(fld, None)
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return
        if any("__" in f for f in fields_set):
            if prefetched_cache:
                for fld in prefetched_hits:
                    prefetched_cache.pop(fld, None)
            raise ValueError(
                'Found "__" in fields argument. Relations and transforms '
                "are not allowed in fields."
            )
        wanted_attnames: set[str] = set()
        for fname in fields_set:
            spec = schema.fields_by_lookup_name.get(fname)
            if spec is None:
                return await _fb("unsupported_write_option")
            wanted_attnames.add(spec.attname)
        if prefetched_cache:
            for fld in prefetched_hits:
                prefetched_cache.pop(fld, None)
        target_specs = tuple(s for s in schema.concrete_fields if s.attname in wanted_attnames)

    is_full_refresh = fields is None and not deferred_fields
    target_attnames = (
        schema.attnames if is_full_refresh else tuple(s.attname for s in target_specs)
    )
    if is_full_refresh:
        eligible, coercions_b, _ = _get_model_wire_meta(schema, conn)
        if not eligible:
            return await _fb("non_primitive_or_converter")
        write_meta = _get_write_meta(schema)
        sql_str = write_meta.full_refresh_sql
    else:
        exec_items = tuple(("col", (None, s.column)) for s in target_specs)
        coercions = _resolve_wire_items_coercions(schema, exec_items, {}, conn)
        if coercions is None:
            return await _fb("non_primitive_or_converter")
        coercions_b = bytes(coercions)
        target_cols = tuple(s.column for s in target_specs)
        sql_str = _get_exact_lookup_sql(
            schema.table, target_cols, ((schema.pk_column, False),), 2, False
        )

    resolved_params = _resolve_wire_params((prepped_pk,), conn)
    if resolved_params is None:
        return await _fb("non_primitive_or_converter")

    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(
        _get_async_executor(),
        async_wire_exec_values_list,
        dsn,
        sql_str,
        resolved_params,
        coercions_b,
        False,
        prepare_threshold,
    )
    if rows is None:
        return await _fb("async_wire_exec_fallback")

    if not rows:
        raise cls.DoesNotExist(f"{cls._meta.object_name} matching query does not exist.")
    if len(rows) > 1:
        _raise_multiple_objects(cls, len(rows))

    apply_refresh_row(self, target_attnames, [False] * len(target_attnames), rows[0], db_alias)

    if fields is None:
        self._prefetched_objects_cache = {}
        fields_cache = self._state.fields_cache
        if fields_cache:
            if not deferred_fields:
                fields_cache.clear()
            else:
                refreshed_att = set(target_attnames)
                for spec in schema.concrete_fields:
                    if spec.is_foreign_key and spec.attname in refreshed_att:
                        fields_cache.pop(spec.name, None)
                for rel in cls._meta.related_objects:
                    if rel.is_cached(self):
                        rel.delete_cached_value(self)
                for fld in cls._meta.private_fields:
                    if fld.is_relation and fld.is_cached(self):
                        fld.delete_cached_value(self)
    else:
        fields_cache = self._state.fields_cache
        if fields_cache:
            for spec in target_specs:
                if spec.is_foreign_key:
                    fields_cache.pop(spec.name, None)
            if fields_set:
                for rel in cls._meta.related_objects:
                    if rel.name in fields_set and rel.is_cached(self):
                        rel.delete_cached_value(self)
                for fld in cls._meta.private_fields:
                    if fld.name in fields_set and fld.is_relation and fld.is_cached(self):
                        fld.delete_cached_value(self)

    record_native_execution(empty_short_circuit=False)
    _ASYNC_WIRE_TELEMETRY.record_execution()
    record_external_wire_execution()
