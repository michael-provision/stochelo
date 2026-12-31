from _thread import LockType
import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, aclosing, asynccontextmanager, nullcontext
import contextvars
from copy import copy
from dataclasses import dataclass, field
from datetime import date, datetime, time as datetime_time, timedelta
from decimal import Decimal
import functools
from inspect import CO_ASYNC_GENERATOR
import itertools
import logging
import math
import operator
import os
import struct
import sys
import threading
import time
from typing import Any, Callable
from uuid import UUID
import weakref

from asgiref.sync import AsyncToSync, SyncToAsync, sync_to_async
import django
from django.conf import settings
from django.core.exceptions import EmptyResultSet, FieldDoesNotExist, FieldError, ValidationError
from django.db import (
    DEFAULT_DB_ALIAS, DataError, IntegrityError, NotSupportedError, ProgrammingError, connections, models, router,
)
from django.db.models import Case, Model, Value, When, sql
from django.db.models.base import ModelState
from django.db.models.constants import OnConflict
from django.db.models.expressions import (
    BaseExpression, Col, ColPairs, DatabaseDefault, NegatedExpression,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.db.models.functions import Cast, Extract, JSONArray, JSONObject, TruncDate, TruncTime
from django.db.models.lookups import Exact, In, Lookup
from django.db.models.manager import BaseManager
from django.db.models.query import (
    MAX_GET_RESULTS,
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    Prefetch,
    QuerySet,
    RawQuerySet,
    ValuesIterable,
    ValuesListIterable,
    aprefetch_related_objects,
    get_related_populators,
)
from django.db.models.signals import post_save, pre_save
from django.db.models.sql.subqueries import InsertQuery, UpdateQuery
from django.db.models.utils import create_namedtuple_class, resolve_callables
from django.db.transaction import Atomic as _DjangoAtomic, TransactionManagementError

from stochelo import shadow as _shadow
from stochelo._native import (
    async_wire_exec_cursor,
    FUNCTION_ANY_VALUE,
    FUNCTION_RAW_SQL,
    FUNCTION_VOLATILE,
    NativeCombinatorPlan,
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    RustAsyncPgTx,
    apply_refresh_row,
    async_wire_close_pools,
    async_wire_exec_aggregate,
    async_wire_exec_count,
    async_wire_exec_exists,
    async_wire_exec_models,
    async_wire_exec_models_with_key,
    async_wire_exec_models_with_relations,
    async_wire_exec_select_for_update_and_write,
    async_wire_exec_values,
    async_wire_exec_values_list,
    async_wire_exec_write,
    async_wire_exec_write_batch,
    async_wire_exec_write_returning,
    attach_prefetch_forward_fk,
    attach_prefetch_m2m,
    attach_prefetch_reverse_fk,
    attach_prefetch_reverse_o2o,
    compile_bulk_update,
    compile_insert,
    compile_multi_pk_update,
    compile_pg_unnest_insert,
    compile_pg_unnest_upsert,
    compile_upsert,
    configure_async_pool as _native_configure_async_pool,
    ensure_prefetched_caches,
    extract_bulk_insert_columnar,
    extract_bulk_insert_params,
    finalize_bulk_insert_objs,
    get_async_pool_stats as _native_get_async_pool_stats,
    hydrate_models,
    hydrate_models_with_relations,
    hydrate_named_values_list,
    hydrate_single_model,
    reset_async_pool_stats as _native_reset_async_pool_stats,
)
from stochelo.bridge import (
    DeferredDbPrep,
    PgArrayAgg,
    PgJSONBAgg,
    PrepareWriteValue,
    SUPPORTED_AGG_TYPES,
    _group_by_items_to_rust,
    _validate_group_ordering,
    _is_scalar_subclass,
    _prep_write_scalar,
    apply_row_converters,
    attach_default_ordering_joins,
    attach_select_related_joins,
    can_clear_get_ordering,
    can_clear_native_get_ordering,
    model_membership_query,
    needs_membership_subquery,
    count_function_flags,
    has_typed_literal,
    prepare_count_plan,
    prepare_distinct_model_projection,
    prepare_exists_plan,
    validate_distinct_projection,
    coerce_output_value,
    kwargs_has_uncommitted_file,
    prepare_bulk_create_rich_params,
    prepare_create_payload,
    prepare_pg_update_binding,
    prepare_related_fields_for_bulk,
    prepare_update_assignments,
    validate_bit_agg_features,
    validate_function_features,
    validate_pg_write_bindings,
    validate_update_fields,
)
from stochelo.cascade import (
    CascadeGraphPlan,
    _convert_pk_values,
    _field_is_supported_scalar,
    _is_supported_delete_key,
    _model_has_delete_signals,
    _prep_pk_param,
    _topological_delete_order,
    build_cascade_graph,
    compile_instance_delete,
    compile_joined_delete,
    supports_native_delete_pk,
)
from stochelo.combinators import (
    CombinedProjectionQuery,
    _can_extend_combined_ordering,
    _combined_model_attnames,
    _combined_related_columns,
    _combinator_exists_plan,
    _compile_combinator_count,
    _compile_combinator_exists,
    _has_combinator_order_error,
    _native_first_last_preserves_ordering,
    _order_by_model_key,
    _needs_django_combined_count,
    _needs_django_combined_functions,
    _needs_django_combined_projection,
    _pack_projection_rows,
    _raise_combinator_compile_error,
    _selected_model_ann_items,
    _union_exists_projection,
    build_combinator_django_query,
    check_not_supported_on_combinator,
    get_exists_query,
    has_set_returning_default,
    has_set_returning_rows,
)
from stochelo.coverage_ext import make_initial_plan
from stochelo.oplog import _OPS_EMPTY
from stochelo.prefetch import (
    _ORIG_QUERY_ADD_Q,
    _augment_deferred_for_required_attname,
    _build_prefetch_qs_template_dict,
    _copy_prefetch_lookups,
    _extract_and_prep_keys,
    _get_instance_attr_val,
    _has_conflicting_or_duplicate_lookups,
    _is_compatible_custom_qs,
    _is_plain_manager,
    _is_supported_pk_spec,
    _m2m_cache_edge,
    _maybe_recover_prefetch_qs,
    _partition_model_prefetch,
    _partition_uncached,
    _qs_needs_rich_exec,
    _set_m2m_cache_filter,
)
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query, is_tracked_query
from stochelo.query_recovery import (
    groups_by_model_key,
    has_native_join_filter,
    with_native_join_guards,
    with_write_subquery,
)
from stochelo.related_defer import resolve_deferred_projection, validate_deferred_fields
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    FieldSpec,
    ForwardFkSpec,
    HAS_FETCH_MODES,
    JoinEdge,
    M2MRelSpec,
    ModelNativeSchema,
    ReverseRelSpec,
    _has_standard_model_methods,
    _is_standard_field_class,
    _is_standard_pg_array_field,
    _is_standard_pg_hstore_field,
    _is_standard_pg_range_field,
    apply_fetch_mode_to_models,
    can_fast_direct_create,
    can_hydrate_model_natively,
    can_native_bulk_create,
    can_native_create,
    can_native_delete,
    compute_auto_now_value,
    get_m2m_rels_by_accessor,
    get_native_schema,
    get_reverse_rels_by_accessor,
    get_write_schema,
    has_custom_save_preparation,
    has_standard_save_internals,
    hydrate_models_from_db,
    is_standard_base_manager,
    is_standard_insert_base_manager,
    logical_parent_join_key,
    query_uses_custom_json_decoder,
    resolve_const_db_default,
    resolve_mti_join_key,
)
from stochelo.telemetry import record_native_execution
from stochelo.upserts import (
    _BULK_UPDATE_METHODS,
    _GET_OR_CREATE_METHODS,
    _PG_MAX_BIND_PARAMS,
    _UPDATE_OR_CREATE_METHODS,
    _BulkCreatePlan,
    _apply_known_related_objects,
    _build_exact_lookup_plan,
    _build_upsert_lookup_plan,
    _bulk_update_row_width,
    _compile_bulk_update_where,
    _defer_bulk_update_value,
    _InsertReturning,
    _extract_instance_params_any,
    _get_exact_lookup_sql,
    _get_pk_update_sql,
    _get_write_meta,
    _has_non_defer_ops,
    _has_standard_qs_methods,
    _has_standard_read_methods,
    _pg_cast_types,
    _prep_upsert_write_scalar,
    _prepare_bulk_create_extended_params,
    _prepare_bulk_update_batches,
    _prepare_exact_lookup_kwargs,
    _raise_multiple_objects,
    _resolve_upsert_deferred_specs,
    _save_pk_needs_compiler,
    _upsert_returns_supplied_pk,
    apply_bulk_create_results,
    build_insert_returning_sql,
    bulk_create_returning_specs,
    clear_refresh_caches,
    get_window_bulk_queries,
    iter_bulk_create_statements,
    iter_window_bulk_batches,
    mark_write_error,
    needs_bulk_returning_plan,
    prepare_bulk_create_groups,
    prepare_bulk_create_returning_group,
    prepare_bulk_expressions,
    prepare_bulk_identity,
    prepare_save_insert,
    requires_model_init,
    try_fast_create_instance_and_params,
)
from stochelo._transaction_guard import _ACTIVE_ASYNC_TX, _SYNC_WORKER_TRANSACTIONS
from stochelo.wire import (
    COERCE_JSON,
    COERCE_JSON_KEY,
    DirectWireCursorDebugWrapper,
    DirectWireCursorWrapper,
    DirectWirePgCursorDebugWrapper,
    _DB_BACKENDS_LOGGER,
    _DirectWireCursorShim,
    _DirectWireSpanCursor,
    _DjangoCursorDebugWrapper,
    _DjangoCursorWrapper,
    _LOGGING_DEBUG,
    _PG_CURSOR_COLUMN,
    _PgClientParams,
    _PgCursorParams,
    _STOCK_CURSOR_WRAPPER__EXECUTE,
    _STOCK_CURSOR_WRAPPER_EXECUTE,
    _apply_flat_converters_fast,
    _apply_model_and_rel_attr_converters_fast,
    _apply_model_attr_converters_fast,
    _apply_row_converters_fast,
    _apply_values_dict_converters_fast,
    _build_rel_attr_converter_plan,
    _format_debug_sql,
    _get_items_wire_coercions_hybrid,
    _get_model_wire_meta_hybrid,
    _get_returning_wire_coercions,
    _has_cursor_override,
    _has_database_transaction,
    _is_cursor_wrapper_instrumented,
    _is_debug_cursor_wrapper_instrumented,
    _is_make_debug_cursor_overridden,
    _map_agg_coercion,
    _pg_datetime_result_coercion,
    _resolve_wire_col_coercion_hybrid,
    _resolve_wire_params as _resolve_params,
    _unwrap_conn,
    _wire_tz_cache_key,
    is_debug_or_logged,
    is_direct_driver_enabled,
    is_supported_native_vendor,
    pg_requires_cursor,
    record_external_wire_execution,
    resolve_pg_pool_dsn,
    resolve_pg_prepare_threshold,
)

_resolve_wire_params = functools.partial(_resolve_params, allow_client_binding=True)

_SYNC_AATOMIC_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[tuple[str, int], asyncio.Lock]
] = weakref.WeakKeyDictionary()
_SYNC_AATOMIC_LOCKS_GUARD = threading.Lock()

_ASYNC_MAX_WORKERS = 16
_EXECUTOR_LOCK = threading.Lock()
_ASYNC_EXECUTOR: ThreadPoolExecutor | None = None
_ASYNC_EXECUTOR_PID: int = os.getpid()
_ASYNC_PG_VERSION_CACHE: dict[str, int] = {}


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
    global _ASYNC_EXECUTOR, _ASYNC_EXECUTOR_PID, _EXECUTOR_LOCK, _SYNC_AATOMIC_LOCKS_GUARD
    _EXECUTOR_LOCK = threading.Lock()
    _SYNC_AATOMIC_LOCKS_GUARD = threading.Lock()
    _SYNC_AATOMIC_LOCKS.clear()
    _SYNC_WORKER_TRANSACTIONS.clear()
    _ASYNC_EXECUTOR = None
    _ASYNC_EXECUTOR_PID = os.getpid()
    _ASYNC_PG_VERSION_CACHE.clear()
    _ASYNC_WIRE_TELEMETRY._lock = threading.Lock()


@dataclass
class AsyncWireTelemetrySnapshot:
    async_wire_executions: int
    async_wire_fallbacks: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)
    async_prefetch_queries: int = 0
    async_prefetch_concurrent_batches: int = 0


class _AsyncWireTelemetryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executions = 0
        self._fallbacks = 0
        self._reasons: Counter[str] = Counter()
        self._prefetch_queries = 0
        self._prefetch_concurrent_batches = 0

    def record_execution(self) -> None:
        with self._lock:
            self._executions += 1

    def record_prefetch_query(self, count: int = 1) -> None:
        with self._lock:
            self._prefetch_queries += count

    def record_prefetch_concurrent_batch(self) -> None:
        with self._lock:
            self._prefetch_concurrent_batches += 1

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
                async_prefetch_queries=self._prefetch_queries,
                async_prefetch_concurrent_batches=self._prefetch_concurrent_batches,
            )

    def reset(self) -> None:
        with self._lock:
            self._executions = 0
            self._fallbacks = 0
            self._reasons.clear()
            self._prefetch_queries = 0
            self._prefetch_concurrent_batches = 0


_ASYNC_WIRE_TELEMETRY = _AsyncWireTelemetryStore()


def get_async_wire_telemetry() -> AsyncWireTelemetrySnapshot:
    return _ASYNC_WIRE_TELEMETRY.snapshot()


def reset_async_wire_telemetry() -> None:
    _ASYNC_WIRE_TELEMETRY.reset()


def close_async_wire_pools() -> None:
    _ASYNC_PG_VERSION_CACHE.clear()
    async_wire_close_pools()


_UPSERT_SP_COUNTER = itertools.count(1)
_LOCK_CURSOR_COUNTER = itertools.count(1)


def _resolve_future_ok(fut: asyncio.Future[Any], val: Any) -> None:
    if not fut.done():
        fut.set_result(val)


def _resolve_future_err(fut: asyncio.Future[Any], exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


def _resolve_begin_ok(fut: asyncio.Future[Any], tx: Any) -> None:
    if fut.done():
        tx.discard_sync()
    else:
        fut.set_result(tx)


async def _tx_begin(
    dsn: str,
    isolation_level: str | None,
    prepare_threshold: int | None,
) -> Any:
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()
    abort_handle = RustAsyncPgTx.begin_async(
        loop,
        fut,
        _resolve_begin_ok,
        _resolve_future_err,
        dsn,
        isolation_level,
        prepare_threshold,
    )

    def _on_done(f: asyncio.Future[Any]) -> None:
        if f.cancelled():
            abort_handle.abort()

    fut.add_done_callback(_on_done)
    return await fut


class _TxFuture(asyncio.Future[Any]):
    __slots__ = ("cancel_op",)

    cancel_op: Callable[[], None]

    def cancel(self, msg: Any = None) -> bool:
        if not super().cancel(msg):
            return False
        self.cancel_op()
        return True

    def copy_result(self, source: asyncio.Future[Any]) -> None:
        if source.cancelled():
            self.cancel()
        elif (error := source.exception()) is not None:
            _resolve_future_err(self, error)
        else:
            _resolve_future_ok(self, source.result())


def _await_tx_op(tx: Any, method_name: str, *args: Any) -> asyncio.Future[Any]:
    loop = asyncio.get_running_loop()
    fut = _TxFuture(loop=loop)
    op_id = getattr(tx, method_name)(
        loop, fut, _resolve_future_ok, _resolve_future_err, *args
    )
    fut.cancel_op = functools.partial(tx.cancel_op, op_id)
    return fut


def _resolve_pg_isolation_level_sql(settings_dict: dict[str, Any]) -> str | None:
    options = settings_dict.get("OPTIONS") or {}
    if "isolation_level" not in options:
        return None
    val = options["isolation_level"]
    if val is None:
        return None
    if isinstance(val, str):
        norm = val.strip().upper()
        if norm in (
            "READ UNCOMMITTED",
            "READ COMMITTED",
            "REPEATABLE READ",
            "SERIALIZABLE",
        ):
            return norm
        raise ValueError(f"Invalid transaction isolation level {val!r}.")
    try:
        import psycopg

        iso = psycopg.IsolationLevel(val)
        return {
            psycopg.IsolationLevel.READ_UNCOMMITTED: "READ UNCOMMITTED",
            psycopg.IsolationLevel.READ_COMMITTED: "READ COMMITTED",
            psycopg.IsolationLevel.REPEATABLE_READ: "REPEATABLE READ",
            psycopg.IsolationLevel.SERIALIZABLE: "SERIALIZABLE",
        }.get(iso)
    except Exception as err:
        raise ValueError(f"Invalid transaction isolation level {val!r}.") from err


@dataclass(slots=True)
class _AsyncObsContext:
    obs_conn: Any
    pg_adapters: Any
    log_conns: tuple[Any, ...]
    wrappers: tuple[Any, ...]
    queries_logged: bool
    cursor_instrumented: bool
    debug_instrumented: bool

    @property
    def is_plain_fast_path(self) -> bool:
        return (
            not self.queries_logged
            and not self.wrappers
            and not self.cursor_instrumented
            and not self.debug_instrumented
        )

    @property
    def has_wrappers(self) -> bool:
        return bool(self.wrappers) or self.cursor_instrumented or self.debug_instrumented


def _get_same_thread_sync_conn(db_alias: str) -> Any | None:
    sync_storage = getattr(connections._connections, "_storage", None)
    if sync_storage is None:
        return None
    return getattr(sync_storage, db_alias, None)


def _build_async_obs_context(
    primary_conn: Any,
    extra_conns: tuple[Any, ...] = (),
    *,
    prefer_sync_outer: bool = False,
) -> tuple[_AsyncObsContext | None, str | None]:
    ordered: list[Any] = []
    seen_ids: set[int] = set()
    for raw in (primary_conn, *extra_conns):
        if raw is None:
            continue
        c = _unwrap_conn(raw)
        cid = id(c)
        if cid not in seen_ids:
            seen_ids.add(cid)
            ordered.append(c)

    if not ordered:
        return None, "missing_connection"

    pg_adapters = None
    log_conns_list: list[Any] = []
    for c in ordered:
        if pg_adapters is None and c.connection is not None:
            pg_adapters = getattr(c.connection, "adapters", None)
        if _has_cursor_override(c, getattr(c, "__dict__", {})):
            return None, "cursor_method_overridden"
        if is_debug_or_logged(c):
            if _is_make_debug_cursor_overridden(c):
                return None, "debug_cursor_overridden"
            log_conns_list.append(c)

    wrapper_conns: list[Any] = []
    if prefer_sync_outer and len(ordered) > 1:
        wrap_order = ordered
    else:
        wrap_order = list(reversed(ordered)) if len(ordered) > 1 else ordered
    wrappers_list: list[Any] = []
    for c in wrap_order:
        ew = getattr(c, "execute_wrappers", None)
        if ew:
            wrapper_conns.append(c)
            wrappers_list.extend(ew)

    if wrapper_conns:
        obs_conn = wrapper_conns[0]
    elif log_conns_list:
        obs_conn = log_conns_list[0]
    else:
        obs_conn = ordered[0]

    cursor_instrumented = (
        _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
        or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
    ) and _is_cursor_wrapper_instrumented(many=False)
    queries_logged = bool(log_conns_list)
    debug_instrumented = (
        _is_debug_cursor_wrapper_instrumented(obs_conn, many=False)
        if queries_logged
        else False
    )
    return (
        _AsyncObsContext(
            obs_conn=obs_conn,
            pg_adapters=pg_adapters,
            log_conns=tuple(log_conns_list),
            wrappers=tuple(wrappers_list),
            queries_logged=queries_logged,
            cursor_instrumented=cursor_instrumented,
            debug_instrumented=debug_instrumented,
        ),
        None,
    )


def _record_async_debug_query(
    obs_conn: Any,
    log_conns: tuple[Any, ...],
    sql_str: str,
    params: Any,
    duration: float,
    *,
    formatted_sql: str | None = None,
) -> None:
    if not log_conns:
        return
    if formatted_sql is None:
        formatted_sql = _format_debug_sql(obs_conn, sql_str, params)
    time_str = "%.3f" % duration
    if len(log_conns) == 1:
        log_conns[0].queries_log.append({"sql": formatted_sql, "time": time_str})
    else:
        for conn in log_conns:
            conn.queries_log.append({"sql": formatted_sql, "time": time_str})
    if _DB_BACKENDS_LOGGER.isEnabledFor(_LOGGING_DEBUG):
        _DB_BACKENDS_LOGGER.debug(
            "(%.3f) %s; args=%s; alias=%s",
            duration,
            formatted_sql,
            params,
            obs_conn.alias,
            extra={
                "duration": duration,
                "sql": formatted_sql,
                "params": params,
                "alias": obs_conn.alias,
            },
        )


def _sync_bridge_resolve_ok(bridge: "_SyncTxBridge", val: Any) -> None:
    bridge.set_ok(val)


def _sync_bridge_resolve_err(bridge: "_SyncTxBridge", exc: BaseException) -> None:
    bridge.set_err(exc)


class _SyncTxBridge:
    __slots__ = ("_ev", "_lock", "_done", "_cancelled", "_val", "_exc", "_op_id", "_tx")

    def __init__(self, tx: Any) -> None:
        self._ev = threading.Event()
        self._lock = threading.Lock()
        self._done = False
        self._cancelled = False
        self._val: Any = None
        self._exc: BaseException | None = None
        self._op_id: int = 0
        self._tx = tx

    def done(self) -> bool:
        return self._done

    def call_soon_threadsafe(self, cb: Any, fut: Any, arg: Any) -> None:
        cb(fut, arg)

    def set_ok(self, val: Any) -> None:
        with self._lock:
            if self._done:
                return
            self._val = val
            self._done = True
            self._ev.set()

    def set_err(self, exc: BaseException) -> None:
        with self._lock:
            if self._done:
                return
            self._exc = exc
            self._done = True
            self._ev.set()

    def attach_op(self, op_id: int) -> None:
        cancel_now = False
        with self._lock:
            self._op_id = op_id
            if self._cancelled and op_id:
                cancel_now = True
        if cancel_now:
            self._tx.cancel_op(op_id)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            op_id = self._op_id
            if not self._done:
                self._exc = asyncio.CancelledError()
                self._done = True
                self._ev.set()
        if op_id:
            self._tx.cancel_op(op_id)

    def wait_result(self) -> Any:
        self._ev.wait()
        if self._exc is not None:
            raise self._exc
        return self._val


class _MirrorQueriesLog:
    __slots__ = ("_primary", "_mirror_conns")

    def __init__(self, primary: Any, mirror_conns: tuple[Any, ...]) -> None:
        self._primary = primary
        self._mirror_conns = mirror_conns

    def append(self, entry: dict[str, str]) -> None:
        self._primary.append(entry)
        for mc in self._mirror_conns:
            if mc.force_debug_cursor or is_debug_or_logged(mc):
                mc.queries_log.append(dict(entry))

    def extend(self, entries: Any) -> None:
        for entry in entries:
            self.append(entry)

    def clear(self) -> None:
        self._primary.clear()

    def __len__(self) -> int:
        return len(self._primary)

    def __iter__(self) -> Any:
        return iter(self._primary)

    def __getitem__(self, idx: Any) -> Any:
        return self._primary[idx]

    def __bool__(self) -> bool:
        return bool(self._primary)


def _get_sync_aatomic_lock(loop: asyncio.AbstractEventLoop, db_alias: str, owner: Any) -> asyncio.Lock:
    key = (db_alias, id(owner))
    with _SYNC_AATOMIC_LOCKS_GUARD:
        per_loop = _SYNC_AATOMIC_LOCKS.get(loop)
        if per_loop is None:
            per_loop = weakref.WeakValueDictionary()
            _SYNC_AATOMIC_LOCKS[loop] = per_loop
        lock = per_loop.get(key)
        if lock is None:
            lock = asyncio.Lock()
            per_loop[key] = lock
        return lock


async def _await_shielded(coro: Any) -> Any:
    task = asyncio.ensure_future(coro)
    pending_cancel: asyncio.CancelledError | None = None
    while True:
        try:
            res = await asyncio.shield(task)
            break
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            pending_cancel = exc
    if pending_cancel is not None:
        raise pending_cancel
    return res


def _attach_sync_obs_mirrors(
    worker_conn: Any, candidate_conns: tuple[Any, ...]
) -> tuple[Any, bool, list[Any] | None] | None:
    mirrors: list[Any] = []
    seen_ids: set[int] = {id(worker_conn)}
    for raw in candidate_conns:
        if raw is None:
            continue
        c = _unwrap_conn(raw)
        cid = id(c)
        if cid not in seen_ids:
            seen_ids.add(cid)
            mirrors.append(c)
    if not mirrors:
        return None
    orig_log = worker_conn.queries_log
    orig_fdc = bool(worker_conn.force_debug_cursor)
    orig_wrappers: list[Any] | None = None
    extra_wrappers: list[Any] = []
    for mc in mirrors:
        if mc.force_debug_cursor:
            worker_conn.force_debug_cursor = True
        ew = getattr(mc, "execute_wrappers", None)
        if ew:
            extra_wrappers.extend(ew)
    if extra_wrappers:
        orig_wrappers = list(worker_conn.execute_wrappers)
        worker_conn.execute_wrappers = extra_wrappers + orig_wrappers
    worker_conn.queries_log = _MirrorQueriesLog(orig_log, tuple(mirrors))
    return (orig_log, orig_fdc, orig_wrappers)


def _detach_sync_obs_mirrors(
    worker_conn: Any, restore: tuple[Any, bool, list[Any] | None] | None
) -> None:
    if restore is None:
        return
    orig_log, orig_fdc, orig_wrappers = restore
    worker_conn.queries_log = orig_log
    worker_conn.force_debug_cursor = orig_fdc
    if orig_wrappers is not None:
        worker_conn.execute_wrappers = orig_wrappers


class _WorkerAtomic(_DjangoAtomic):
    scope: object | None = None
    pending_writes = 0
    cancelled_write = False
    registrations: list[Future[None]] | None = None

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: Any
    ) -> bool | None:
        if exc_type is None and self.registrations:
            try:
                for registration in self.registrations:
                    registration.result(timeout=0)
            except BaseException as error:
                super().__exit__(type(error), error, error.__traceback__)
                raise
        return super().__exit__(exc_type, exc_value, traceback)


@dataclass
class _AsyncTxState:
    db_alias: str
    dsn: str
    conn: Any
    prepare_threshold: int | None
    tx: Any
    vendor: str = "postgresql"
    depth: int = 1
    savepoint_seq: int = 0
    pending_savepoint_release: str | None = None
    needs_rollback: bool = False
    rollback_exc: Exception | None = None
    active_scope: object | None = None
    local_scope: contextvars.ContextVar[object | None] = field(
        default_factory=lambda: contextvars.ContextVar("stochelo_savepoint", default=None)
    )
    sync_obs_conn: Any = None
    pg_adapters: Any = None
    has_parent_exec: bool = False
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    related_writer: asyncio.Task[Any] | None = None
    sync_lock: asyncio.Lock | None = None
    worker_released: Future[None] | None = None
    sync_worker: threading.Thread | None = None
    sync_connection: Any = None
    sync_executor: Any = None
    sync_atomic_stack: list[_WorkerAtomic] = field(default_factory=list)
    sync_mirror_restore: Any = None
    patch_token: object | None = None
    commit_hooks: list[tuple[Callable, bool]] = field(default_factory=list)
    savepoint_hook_counts: list[int] = field(default_factory=list)

    async def acquire_worker(self) -> None:
        assert self.sync_lock is not None
        key = (self.db_alias, id(self.sync_executor))
        self.worker_released = Future()
        await self.sync_lock.acquire()
        try:
            while (owner := _SYNC_WORKER_TRANSACTIONS.setdefault(key, self)) is not self:
                assert owner.worker_released is not None
                await asyncio.shield(asyncio.wrap_future(owner.worker_released))
        except BaseException:
            self.sync_lock.release()
            raise

    def release_worker(self) -> None:
        assert self.sync_lock is not None and self.worker_released is not None
        _SYNC_WORKER_TRANSACTIONS.pop((self.db_alias, id(self.sync_executor)), None)
        self.sync_lock.release()
        self.worker_released.set_result(None)

    @property
    def requires_rollback(self) -> bool:
        return self.needs_rollback or (self.tx is not None and self.tx.tx_aborted)

    @property
    def query_tx(self) -> Any:
        if self.needs_rollback:
            raise TransactionManagementError(
                "An error occurred in the current transaction. You can't "
                "execute queries until the end of the 'atomic' block."
            ) from self.rollback_exc
        return self.tx

    def restore_scope(self, token: contextvars.Token) -> None:
        self.local_scope.reset(token)
        self.active_scope = self.local_scope.get()


_COMMIT_WORKER: contextvars.ContextVar[tuple[threading.Thread, object] | None] = contextvars.ContextVar(
    "stochelo_commit_worker", default=None
)


def _worker_identity() -> Any:
    executor = _get_active_current_thread_executor()
    context = SyncToAsync.thread_sensitive_context.get(None)
    if context is not None and (
        executor is None or executor is SyncToAsync.context_to_thread_executor.get(context)
    ):
        return context
    if executor is not None:
        worker = getattr(executor, "_work_thread", executor)
        committed = _COMMIT_WORKER.get()
        if committed is not None and worker is committed[0]:
            return committed[1]
        return worker
    return SyncToAsync.single_thread_executor


def _uses_sync_worker(state: _AsyncTxState) -> bool:
    if state.tx is not None:
        return True
    worker = _worker_identity()
    committed = _COMMIT_WORKER.get()
    if committed is not None and state.sync_worker is committed[0] and worker is committed[1]:
        return bool(state.sync_atomic_stack)
    return (
        worker is state.sync_executor
        or worker is state.sync_worker
        or state.sync_executor is SyncToAsync.thread_sensitive_context.get(None)
    )


def _get_active_async_tx(db_alias: str) -> _AsyncTxState | None:
    active = _ACTIVE_ASYNC_TX.get()
    state = active.get(db_alias) if active else None
    if state is None and _SYNC_WORKER_TRANSACTIONS and any(
        owner.db_alias == db_alias and _uses_sync_worker(owner)
        for owner in tuple(_SYNC_WORKER_TRANSACTIONS.values())
    ):
        raise TransactionManagementError(
            "Cannot use a worker connection owned by another aatomic() block."
        )
    if state is not None and (
        state.local_scope.get() is not state.active_scope
        or (state.tx is None and not state.sync_atomic_stack)
    ):
        raise TransactionManagementError(
            "Cannot use this transaction from outside its current aatomic() block."
        )
    if state is not None and not _uses_sync_worker(state):
        raise TransactionManagementError(
            "Cannot use this transaction on a different worker from its aatomic() block."
        )
    return state


def guard_on_commit(method: Any) -> Any:
    @functools.wraps(method)
    def on_commit(conn: Any, func: Any, robust: bool = False) -> None:
        active = _ACTIVE_ASYNC_TX.get()
        state = active.get(conn.alias) if active else None
        if _SYNC_WORKER_TRANSACTIONS and any(
            owner is not state and owner.sync_connection is conn and owner.sync_atomic_stack
            for owner in tuple(_SYNC_WORKER_TRANSACTIONS.values())
        ):
            raise TransactionManagementError(
                "Cannot register on_commit() on a worker owned by another aatomic() block."
            )
        if (
            state is not None and state.tx is None
            and state.conn is conn and state.sync_connection is not conn
        ):
            _get_active_async_tx(conn.alias)
            if not callable(func):
                raise TypeError("on_commit()'s callback must be a callable.")
            executor = _get_active_current_thread_executor()
            if executor is None:
                raise TransactionManagementError("The aatomic() worker is no longer available.")
            block = state.sync_atomic_stack[-1]

            def register() -> None:
                if (
                    threading.current_thread() is not state.sync_worker
                    or not state.sync_atomic_stack
                    or state.sync_atomic_stack[-1] is not block
                    or not state.sync_connection.in_atomic_block
                ):
                    raise TransactionManagementError("The aatomic() worker transaction is no longer active.")
                method(state.sync_connection, func, robust=robust)

            if block.registrations is None:
                block.registrations = []
            block.registrations.append(executor.submit(contextvars.copy_context().run, register))
            return
        if state is not None and state.tx is None and (
            state.sync_connection is not conn
            or state.local_scope.get() is not state.active_scope
            or not state.sync_atomic_stack
        ):
            raise TransactionManagementError(
                "Register on_commit() on the current aatomic() worker with sync_to_async()."
            )
        if state is None or state.tx is None or conn.in_atomic_block:
            return method(conn, func, robust=robust)
        if not callable(func):
            raise TypeError("on_commit()'s callback must be a callable.")
        _get_active_async_tx(conn.alias)
        if state.tx.is_closed:
            raise TransactionManagementError("Cannot register a callback on a closed transaction.")
        state.commit_hooks.append((func, robust))

    return on_commit


async def _await_worker_cleanup(
    func: Callable[[asyncio.CancelledError | None], None], lock: asyncio.Lock | None = None
) -> None:
    finished = False
    cancelled = None

    def run_once() -> None:
        nonlocal finished
        if finished:
            return
        try:
            func(cancelled)
        finally:
            finished = True

    while not finished:
        try:
            async with lock if lock is not None else nullcontext():
                await _await_shielded(sync_to_async(run_once, thread_sensitive=True)())
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled


def _run_commit_hooks(hooks: list[tuple[Callable, bool]]) -> None:
    for func, robust in hooks:
        try:
            func()
        except Exception as exc:
            if not robust:
                raise
            logging.getLogger("django.db.backends.base").exception(
                "Error calling %s in on_commit() during transaction (%s).",
                getattr(func, "__qualname__", func), exc,
            )


def _has_sync_transaction(conn: Any) -> bool:
    return conn is not None and (
        conn.in_atomic_block
        or (conn.connection is not None and not conn.autocommit)
        or _has_database_transaction(conn)
    )


_SQLITE_SYNC_OWNER: contextvars.ContextVar[tuple[str, object] | None] = contextvars.ContextVar(
    "stochelo_sqlite_sync_owner", default=None
)


def _bind_sqlite_worker(conn: Any, name: str) -> bool:
    if (
        conn.vendor != "sqlite" or name not in ("__aiter__", "aget_or_create")
        or not conn.atomic_blocks or conn.connection is None or conn.closed_in_transaction
        or router.routers or _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS
        or not is_direct_driver_enabled()
        or any(
            alias != conn.alias and _has_sync_transaction(_get_same_thread_sync_conn(alias))
            for alias in connections
        )
    ):
        return False
    from stochelo.patch import _install_sqlite_worker_guard

    _install_sqlite_worker_guard()
    marker = conn.__dict__.setdefault("_stochelo_sqlite_atomic", object())
    _SQLITE_SYNC_OWNER.set((conn.alias, marker))
    return True


def _guard_fallback_alias(alias: str, name: str) -> _AsyncTxState | None:
    active_state = _get_active_async_tx(alias)
    if active_state is not None and active_state.tx is not None:
        raise NotSupportedError(
            f"{name}() cannot fall back to a separate connection "
            f"inside stochelo.aatomic() on {alias!r}."
        )
    if active_state is None:
        conn = _get_same_thread_sync_conn(alias)
        if _has_sync_transaction(conn) and not _bind_sqlite_worker(conn, name):
            raise NotSupportedError(
                f"{name}() cannot fall back to a separate connection "
                f"inside a synchronous transaction on {alias!r}. Use async_to_sync() "
                "so Django can reuse this connection."
            )
    return active_state


_RELATED_CREATE_METHODS = ("create", "get_or_create", "update_or_create")


@asynccontextmanager
async def _related_write_scope(
    state: _AsyncTxState, create_target: Callable[[], Awaitable[Any]] | None = None
) -> AsyncIterator[Any]:
    async with state.write_lock:
        _get_active_async_tx(state.db_alias)
        state.related_writer = asyncio.current_task()
        try:
            result = await create_target() if create_target is not None else None
            try:
                yield result
            except BaseException:
                state.needs_rollback = True
                raise
        finally:
            state.related_writer = None


async def _async_m2m_write(
    manager: Any, state: _AsyncTxState, name: str, *items: Any, **options: Any
) -> Any:
    alias = state.db_alias
    if options.pop("through_defaults", None):
        _guard_fallback_alias(alias, "a" + name)
    create_target = None
    if name in _RELATED_CREATE_METHODS:
        create_target = functools.partial(getattr(manager.using(alias), "a" + name), **options)
    elif name == "set":
        objs = options["objs"]
        if isinstance(objs, QuerySet):
            objs = [obj async for obj in objs]
        items = tuple(objs)
    async with _related_write_scope(state, create_target) as result:
        if create_target is not None:
            obj, created = (result, True) if name == "create" else result
            if not created:
                return result
            name = "add"
            items = (obj,)
        manager._remove_prefetched_objects()
        if name == "remove" and not items:
            return
        rows = manager.through._default_manager.using(alias)
        field = manager.target_field
        if name == "clear" or (name == "set" and options.get("clear")):
            targets = manager.model._default_manager.using(alias)
            await rows.filter(manager._build_remove_filters(targets)).adelete()
        elif name == "remove":
            ids = {
                field.get_foreign_related_value(obj)[0] if isinstance(obj, manager.model) else obj
                for obj in items
            }
            await rows.filter(manager._build_remove_filters(ids)).adelete()
        elif name == "set":
            current = manager.using(alias).values_list(field.target_field.attname, flat=True)
            removed = {pk async for pk in current}
            added = []
            for obj in items:
                pk = (
                    field.get_foreign_related_value(obj)[0]
                    if isinstance(obj, manager.model)
                    else field.get_prep_value(obj)
                )
                if pk in removed:
                    removed.remove(pk)
                else:
                    added.append(obj)
            if removed:
                await rows.filter(manager._build_remove_filters(removed)).adelete()
            items = tuple(added)
        if name in ("add", "set") and items:
            target_ids = manager._get_target_ids(manager.target_field_name, items)

            async def insert_links(source: str, target: str) -> None:
                links = [
                    manager.through(**{source: manager.related_val[0], target: target_id})
                    for target_id in target_ids
                ]
                await rows.abulk_create(links, ignore_conflicts=True)

            await insert_links(manager.source_field.attname, field.attname)
            if manager.symmetrical:
                await insert_links(field.attname, manager.source_field.attname)
    return result


async def _async_fk_write(
    manager: Any, state: _AsyncTxState, name: str, *items: Any, **options: Any
) -> Any:
    if name == "remove" and not items:
        return
    alias = state.db_alias
    field = manager.field
    parent = manager.instance

    async def load_key(obj: Model, attname: str) -> None:
        if attname not in obj.__dict__ and obj._is_pk_set():
            if not await _fetch_deferred_fields(obj, [attname], None):
                _guard_fallback_alias(alias, "a" + name)

    await load_key(parent, field.target_field.attname)
    manager._check_fk_val()
    if name in _RELATED_CREATE_METHODS:
        if name == "create":
            manager._remove_prefetched_objects()
        options[field.name] = parent
        return await getattr(manager.using(alias), "a" + name)(**options)

    bulk = options["bulk"]
    if name == "set":
        objs = options["objs"]
        if isinstance(objs, QuerySet):
            objs = [obj async for obj in objs]
        items = tuple(objs)

    def require_child(obj: Any) -> None:
        if not isinstance(obj, manager.model):
            raise TypeError(f"'{manager.model._meta.object_name}' instance expected, got {obj!r}")

    async def save_child(child: Model, *, detach: bool = False) -> None:
        if type(child) is not manager.model or router.db_for_write(type(child), instance=child) != alias:
            _guard_fallback_alias(alias, "a" + name)
        fields = [field.name] if detach else None
        await child.asave(using=alias, update_fields=fields)

    async def attach(children: Sequence[Any]) -> None:
        manager._remove_prefetched_objects()
        keys = []
        for child in children:
            require_child(child)
            setattr(child, field.name, parent)
            if bulk:
                if child._state.adding or child._state.db != alias:
                    raise ValueError(
                        f"{child!r} instance isn't saved. Use bulk=False or save the object first."
                    )
                keys.append(child.pk)
            else:
                await save_child(child)
        if keys:
            children_qs = manager.model._base_manager.using(alias).filter(pk__in=keys)
            await children_qs.aupdate(**{field.name: parent})

    async def detach(keys: set[Any] | None) -> None:
        manager._remove_prefetched_objects()
        rows = manager.using(alias)
        if keys is not None:
            rows = rows.filter(pk__in=keys)
        if bulk:
            await rows.aupdate(**{field.name: None})
        else:
            async for child in rows:
                setattr(child, field.name, None)
                await save_child(child, detach=True)

    if name == "remove":
        value = field.get_foreign_related_value(parent)
        for child in items:
            require_child(child)
            await load_key(child, field.attname)
            if field.get_local_related_value(child) != value:
                raise field.remote_field.model.DoesNotExist(f"{child!r} is not related to {parent!r}.")
    if bulk and (name == "add" or (name == "set" and not field.null)):
        return await attach(items)
    async with _related_write_scope(state):
        if name == "remove":
            await detach({child.pk for child in items})
        elif name == "clear":
            await detach(None)
        elif name == "set" and field.null:
            if options.get("clear"):
                await detach(None)
                await attach(items)
            else:
                removed = {obj async for obj in manager.using(alias)}
                added = []
                for child in items:
                    if child in removed:
                        removed.remove(child)
                    else:
                        added.append(child)
                if removed:
                    await detach({child.pk for child in removed})
                await attach(added)
        else:
            await attach(items)


_ASYNC_ROW_METHODS = (
    "__aiter__", "aiterator", "aget", "afirst", "alast", "aearliest", "alatest",
    "ain_bulk", "aget_or_create", "aupdate_or_create",
)


def _fallback_alias(instance: Any, is_write: bool, kwargs: dict[str, Any]) -> str:
    if isinstance(instance, QuerySet):
        if is_write and not instance._db:
            return router.db_for_write(instance.model, **instance._hints)
        return instance.db
    alias = kwargs.get("using") or getattr(kwargs.get("from_queryset"), "_db", None)
    if alias:
        return alias
    route = router.db_for_write if is_write else router.db_for_read
    return route(type(instance), instance=instance)


class _WorkerValuesListIterable(ValuesListIterable):
    def __iter__(self):
        yield from super().__iter__()


def guard_iterable_fallback(method: Any) -> Any:
    @functools.wraps(method)
    def guarded(iterable: Any) -> Any:
        if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS or is_direct_driver_enabled():
            _guard_fallback_alias(iterable.queryset.db, "aiterator")
        if type(iterable) is ValuesListIterable:
            iterable = _WorkerValuesListIterable(
                iterable.queryset, chunked_fetch=iterable.chunked_fetch, chunk_size=iterable.chunk_size
            )
        return method(iterable)

    return guarded


def _worker_bridge(
    state: _AsyncTxState | None, bridge: Any, method: Any, *args: Any, **kwargs: Any
) -> Any:
    if state is None or not getattr(method, "alters_data", False):
        return bridge(method, *args, **kwargs)

    async def invoke(*values: Any, **options: Any) -> Any:
        started = cancelled = False

        def execute() -> Any:
            nonlocal started
            started = True
            if not cancelled:
                return method(*values, **options)

        def rollback() -> None:
            if state.sync_atomic_stack and state.sync_atomic_stack[-1] is block:
                state.sync_connection.set_rollback(True)
            else:
                block.cancelled_write = True

        block = state.sync_atomic_stack[-1]
        block.pending_writes += 1
        try:
            return await bridge(execute, *args, **kwargs)()
        except asyncio.CancelledError:
            cancelled = True
            if started:
                await _await_worker_cleanup(lambda _: rollback())
            raise
        finally:
            block.pending_writes -= 1

    return invoke


def guard_query_fallback(bridge: Any) -> Any:
    @functools.wraps(bridge)
    def guarded(method: Any = None, *args: Any, **kwargs: Any) -> Any:
        if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS or is_direct_driver_enabled():
            if method is models.prefetch_related_objects and (aliases := _blocked_prefetch_aliases()):
                prefetch = bridge(method, *args, **kwargs)
                return lambda *values, **options: _guard_routed_prefetch(prefetch(*values, **options), aliases)
            qs = getattr(method, "__self__", None)
            if isinstance(qs, RawQuerySet) and method.__name__ == "_fetch_all":
                if qs._result_cache is None:
                    _guard_fallback_alias(qs.query.using, "RawQuerySet.__aiter__")
                if qs._prefetch_related_lookups and not qs._prefetch_done:
                    _guard_fallback_alias(qs.db, "prefetch_related")
                    blocked = _guard_prefetch_fallback(qs)
                    if blocked:
                        fetch = bridge(method, *args, **kwargs)
                        return lambda: _guard_routed_prefetch(fetch(), blocked)
            elif isinstance(qs, QuerySet):
                state = None
                name = "__aiter__" if method.__name__ == "_fetch_all" else "a" + method.__name__
                if qs._result_cache is None or name not in (
                    "__aiter__", "acount", "aexists", "acontains",
                ):
                    alias = _fallback_alias(qs, getattr(method, "alters_data", False), {})
                    state = _guard_fallback_alias(alias, name)
                if (
                    name in _ASYNC_ROW_METHODS and qs._prefetch_related_lookups
                    and (name != "__aiter__" or not qs._prefetch_done)
                ):
                    if name == "__aiter__":
                        _guard_fallback_alias(qs.db, "prefetch_related")
                    if blocked := _guard_prefetch_fallback(qs):
                        fetch = _worker_bridge(state, bridge, method, *args, **kwargs)
                        return lambda *a, **kw: _guard_routed_prefetch(fetch(*a, **kw), blocked)
                return _worker_bridge(state, bridge, method, *args, **kwargs)
            elif isinstance(qs, models.Model):

                def call(*values: Any, **options: Any) -> Any:
                    alias = _fallback_alias(qs, method.__name__ != "refresh_from_db", options)
                    state = _guard_fallback_alias(alias, "a" + method.__name__)
                    return _worker_bridge(state, bridge, method, *args, **kwargs)(*values, **options)

                return call
        return bridge(method, *args, **kwargs)

    return guarded


def guard_related_manager_fallback(bridge: Any) -> Any:
    @functools.wraps(bridge)
    def guarded(method: Any = None, *args: Any, **kwargs: Any) -> Any:
        if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS or (
            is_direct_driver_enabled()
            and any(_has_sync_transaction(_get_same_thread_sync_conn(db)) for db in connections)
        ):
            manager = getattr(method, "__self__", None)
            if isinstance(manager, BaseManager) and hasattr(manager, "instance"):
                instance = manager.instance
                through = getattr(manager, "through", None)
                name = method.__name__
                alias = router.db_for_write(through or manager.model, instance=instance)
                if through is not None and name in _RELATED_CREATE_METHODS:
                    create_alias = router.db_for_write(type(instance), instance=instance)
                    if create_alias != alias:
                        _guard_fallback_alias(create_alias, "a" + name)
                        _guard_fallback_alias(alias, "a" + name)
                        return bridge(method, *args, **kwargs)
                state = _get_active_async_tx(alias)
                if (
                    state is not None
                    and state.tx is not None
                    and state.vendor == "postgresql"
                    and (name in _RELATED_CREATE_METHODS or name in ("add", "remove", "clear", "set"))
                    and type(manager).__bases__[0] is models.Manager
                ):
                    if (
                        through is not None
                        and through._meta.auto_created
                        and manager._get_add_plan(alias, manager.source_field_name)[2]
                    ):
                        return functools.partial(_async_m2m_write, manager, state, name)
                    if (
                        type(getattr(manager, "field", None)) is models.ForeignKey
                        and is_standard_base_manager(manager.model)
                        and manager.model.save is models.Model.save
                        and manager.model.asave is models.Model.asave
                        and not _has_any_save_signals(manager.model)
                    ):
                        return functools.partial(_async_fk_write, manager, state, name)
                _guard_fallback_alias(alias, "a" + name)
                return _worker_bridge(state, bridge, method, *args, **kwargs)
        return bridge(method, *args, **kwargs)

    return guarded


_PREFETCH_GUARD: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "stochelo_prefetch_guard", default=frozenset()
)


async def _guard_routed_prefetch(result: Any, aliases: frozenset[str]) -> Any:
    token = _PREFETCH_GUARD.set(aliases)
    try:
        return await result
    finally:
        _PREFETCH_GUARD.reset(token)


async def _guard_routed_batches(
    qs: QuerySet, chunk_size: int, aliases: frozenset[str]
) -> AsyncIterator[Model]:
    chunked = not connections[qs.db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
    rows = iter(ModelIterable(qs, chunked_fetch=chunked, chunk_size=chunk_size))

    @sync_to_async
    def fetch_batch():
        batch = list(itertools.islice(rows, chunk_size))
        if batch:
            models.prefetch_related_objects(batch, *qs._prefetch_related_lookups)
        return batch

    try:
        while batch := await _guard_routed_prefetch(fetch_batch(), aliases):
            for row in batch:
                yield row
            if len(batch) < chunk_size:
                break
    finally:
        await sync_to_async(rows.close)()


async def _guard_routed_iterator(rows: Any, aliases: frozenset[str]) -> AsyncIterator[Any]:
    try:
        while True:
            try:
                row = await _guard_routed_prefetch(anext(rows), aliases)
            except StopAsyncIteration:
                return
            yield row
    finally:
        await rows.aclose()


def _blocked_prefetch_aliases() -> frozenset[str]:
    active = _ACTIVE_ASYNC_TX.get() or {}
    aliases = {
        db for db, state in active.items()
        if state.tx is not None or not state.sync_atomic_stack or not _uses_sync_worker(state)
    }
    aliases.update(
        state.db_alias for state in tuple(_SYNC_WORKER_TRANSACTIONS.values())
        if state.db_alias not in active and _uses_sync_worker(state)
    )
    aliases.update(
        db for db in connections
        if db not in active and _has_sync_transaction(_get_same_thread_sync_conn(db))
    )
    return frozenset(aliases)


def _guard_prefetch_fallback(qs: QuerySet | RawQuerySet) -> frozenset[str]:
    aliases = _blocked_prefetch_aliases()
    if not aliases:
        return aliases
    pending = list(qs._prefetch_related_lookups)
    seen: set[int] = set()
    while pending:
        lookup = pending.pop()
        if not isinstance(lookup, Prefetch) or id(lookup) in seen:
            continue
        seen.add(id(lookup))
        for source in lookup.get_current_querysets(lookup.prefetch_through.count("__")) or ():
            if source is None:
                continue
            if source._db is not None:
                _guard_fallback_alias(source._db, "prefetch_related")
            pending.extend(source._prefetch_related_lookups)
    return aliases if router.routers else frozenset()


def guard_sqlite_atomic_enter(enter: Any) -> Any:
    """A reusable Atomic instance can open several independent transactions."""
    @functools.wraps(enter)
    def start(block: Any) -> Any:
        result = enter(block)
        conn = _get_same_thread_sync_conn(block.using or DEFAULT_DB_ALIAS)
        if conn is not None and len(conn.atomic_blocks) == 1:
            conn.__dict__.pop("_stochelo_sqlite_atomic", None)
        return result

    return start


def guard_sqlite_worker(call: Any) -> Any:
    """Keep thread-sensitive work in the SQLite transaction that supplied an ORM fallback."""
    @functools.wraps(call)
    async def dispatch(bridge: Any, /, *args: Any, **kwargs: Any) -> Any:
        binding = _SQLITE_SYNC_OWNER.get()
        if binding is None or not bridge._thread_sensitive or not is_direct_driver_enabled():
            return await call(bridge, *args, **kwargs)
        alias, marker = binding
        owner = _get_same_thread_sync_conn(alias)
        if (
            owner is None or not owner.atomic_blocks or owner.closed_in_transaction
            or getattr(owner, "_stochelo_sqlite_atomic", None) is not marker
        ):
            raise TransactionManagementError("The original SQLite transaction is no longer active.")
        if getattr(AsyncToSync.executors, "current", None) is not None:
            return await call(bridge, *args, **kwargs)
        started = cancelled = attached = False

        def execute(*values: Any, **options: Any) -> Any:
            nonlocal started, attached
            started = True
            if cancelled:
                return
            previous = _get_same_thread_sync_conn(alias)
            if _has_sync_transaction(previous):
                raise TransactionManagementError("The SQLite worker already owns a transaction.")
            owner.inc_thread_sharing()
            try:
                connections[alias] = owner
                attached = True
                return bridge.func(*values, **options)
            finally:
                if previous is None:
                    del connections[alias]
                else:
                    connections[alias] = previous
                owner.dec_thread_sharing()

        child = copy(bridge)
        child.func = execute
        async with _get_sync_aatomic_lock(asyncio.get_running_loop(), alias, owner):
            try:
                return await call(child, *args, **kwargs)
            except asyncio.CancelledError:
                cancelled = True
                if started:
                    token = _SQLITE_SYNC_OWNER.set(None)
                    try:
                        await _await_worker_cleanup(lambda _: owner.set_rollback(True))
                    finally:
                        _SQLITE_SYNC_OWNER.reset(token)
                raise
            except BaseException:
                if not attached:
                    _SQLITE_SYNC_OWNER.set(None)
                raise

    return dispatch


def guard_async_fallback(method: Any) -> Any:
    """Keep synchronous fallbacks on the connection that owns the transaction."""
    is_write = getattr(method, "alters_data", False)
    fetches_rows = method.__name__ in _ASYNC_ROW_METHODS

    @functools.wraps(method)
    def fallback(instance: Any, /, *args: Any, **kwargs: Any) -> Any:
        active = _ACTIVE_ASYNC_TX.get()
        if active or _SYNC_WORKER_TRANSACTIONS or is_direct_driver_enabled():
            alias = _fallback_alias(instance, is_write, kwargs)
            _guard_fallback_alias(alias, method.__name__)
            if fetches_rows and isinstance(instance, QuerySet) and instance._prefetch_related_lookups:
                blocked = _guard_prefetch_fallback(instance)
                if blocked:
                    if method.__name__ == "aiterator" and instance._iterable_class is ModelIterable:
                        chunk_size = kwargs.get("chunk_size", 2000)
                        if chunk_size is not None and chunk_size > 0:
                            return _guard_routed_batches(instance, chunk_size, blocked)
                    result = method(instance, *args, **kwargs)
                    if method.__name__ in ("__aiter__", "aiterator"):
                        return _guard_routed_iterator(result, blocked)
                    return _guard_routed_prefetch(result, blocked)
        return method(instance, *args, **kwargs)

    return fallback


def _is_async_wire_active() -> bool:
    if is_direct_driver_enabled():
        return True
    active = _ACTIVE_ASYNC_TX.get()
    return bool(active) and any(s.vendor == "postgresql" for s in active.values())


def _get_tx_obs_context(tx_state: _AsyncTxState) -> tuple[_AsyncObsContext | None, str | None]:
    if tx_state.has_parent_exec and tx_state.sync_obs_conn is not None:
        return _build_async_obs_context(
            tx_state.sync_obs_conn, (tx_state.conn,), prefer_sync_outer=True
        )
    same_conn = tx_state.sync_obs_conn or _get_same_thread_sync_conn(tx_state.db_alias)
    return _build_async_obs_context(
        tx_state.conn, (same_conn,) if same_conn is not None else (), prefer_sync_outer=False
    )


_AtomicOwner = tuple[asyncio.Task[Any], int | None]
_AtomicFrame = tuple[bool, str | None, _AsyncTxState, contextvars.Token | None]


def _atomic_owner() -> _AtomicOwner:
    """Keep a generator identifiable when a different task finalizes it."""
    caller = sys._getframe(2)
    return asyncio.current_task(), id(caller) if caller.f_code.co_flags & CO_ASYNC_GENERATOR else None


class AsyncAtomic:
    """Native async transaction context manager and decorator for PostgreSQL and SQLite."""

    def __init__(
        self,
        using: str | None = None,
        savepoint: bool = True,
        durable: bool = False,
    ) -> None:
        self.using = using
        self.savepoint = savepoint
        self.durable = durable
        self._task_frames: dict[_AtomicOwner, list[_AtomicFrame]] = {}

    def __call__(self, func: Any) -> Any:
        @functools.wraps(func)
        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            async with AsyncAtomic(
                using=self.using,
                savepoint=self.savepoint,
                durable=self.durable,
            ):
                return await func(*args, **kwargs)

        return _wrapped

    async def __aenter__(self) -> _AsyncTxState:
        db_alias = self.using or DEFAULT_DB_ALIAS
        task_key = _atomic_owner()
        active_map = _ACTIVE_ASYNC_TX.get()
        existing = _get_active_async_tx(db_alias) if active_map and db_alias in active_map else None

        if existing is not None:
            await _wait_for_transaction_write(existing.write_lock, db_alias)
            if self.durable:
                raise RuntimeError(
                    "A durable atomic block cannot be nested within another atomic block."
                )
            if existing.tx is None:
                inner_atomic = _WorkerAtomic(
                    using=db_alias, savepoint=self.savepoint, durable=False
                )
                existing.active_scope = inner_atomic.scope = object()
                token = existing.local_scope.set(existing.active_scope)

                def _enter_inner() -> None:
                    if not existing.sync_atomic_stack:
                        raise TransactionManagementError("The parent transaction has closed.")
                    inner_atomic.__enter__()
                    existing.sync_atomic_stack.append(inner_atomic)

                def _undo_inner(error: BaseException) -> None:
                    if existing.sync_atomic_stack and existing.sync_atomic_stack[-1] is inner_atomic:
                        existing.sync_atomic_stack.pop()
                        inner_atomic.__exit__(type(error), error, error.__traceback__)

                try:
                    await _await_shielded(sync_to_async(_enter_inner, thread_sensitive=True)())
                except BaseException as exc:
                    try:
                        await _await_worker_cleanup(lambda _, error=exc: _undo_inner(error))
                    finally:
                        existing.restore_scope(token)
                    raise
                existing.depth += 1
                self._task_frames.setdefault(task_key, []).append(
                    (False, db_alias, existing, token)
                )
                return existing

            if existing.tx.is_closed:
                raise TransactionManagementError(
                    "Cannot enter nested aatomic() on a closed transaction."
                )
            sid = None
            existing.active_scope = object()
            token = existing.local_scope.set(existing.active_scope)
            try:
                if self.savepoint and not existing.needs_rollback:
                    existing.savepoint_seq += 1
                    sid = f"stochelo_sp_{existing.savepoint_seq}"
                    obs, _ = _get_tx_obs_context(existing)
                    start = time.monotonic() if (obs is not None and obs.queries_logged) else 0.0
                    try:
                        with existing.conn.wrap_database_errors:
                            await _create_async_savepoint(existing, sid)
                    finally:
                        if obs is not None and obs.queries_logged:
                            _record_async_debug_query(
                                obs.obs_conn,
                                obs.log_conns,
                                existing.conn.ops.savepoint_create_sql(sid),
                                None,
                                time.monotonic() - start,
                            )
            except BaseException:
                existing.restore_scope(token)
                raise
            existing.depth += 1
            if sid is not None:
                existing.savepoint_hook_counts.append(len(existing.commit_hooks))
            self._task_frames.setdefault(task_key, []).append((False, sid, existing, token))
            return existing

        conn = connections[db_alias]
        if (
            not is_supported_native_vendor(conn, require_tuple_rows=False)
            or conn.vendor not in ("postgresql", "sqlite")
        ):
            raise NotSupportedError(
                "stochelo.aatomic() requires a PostgreSQL or SQLite database connection."
            )

        same_conn = _get_same_thread_sync_conn(db_alias)
        if _has_sync_transaction(same_conn):
            raise NotSupportedError(
                f"aatomic() cannot open a separate connection inside a synchronous "
                f"transaction on {db_alias!r}. Use async_to_sync() for the coroutine."
            )

        loop = asyncio.get_running_loop()
        sync_obs_conn = same_conn
        has_parent_exec = False
        from stochelo.patch import _should_bypass_for_write, is_installed

        if conn.vendor == "postgresql":
            if not is_installed():
                raise NotSupportedError("stochelo.aatomic() requires stochelo.install() before use.")

            cur_exec = _get_active_current_thread_executor()
            if cur_exec is not None:
                has_parent_exec = True
                sync_obs_conn = await loop.run_in_executor(
                    cur_exec, _get_same_thread_sync_conn, db_alias
                )

        parent_transaction = _has_sync_transaction(sync_obs_conn)
        if (
            conn.vendor == "sqlite"
            or parent_transaction
            or _shadow._SHADOW_ENABLED
            or _should_bypass_for_write()
            or pg_requires_cursor(conn)
            or (sync_obs_conn is not None and pg_requires_cursor(sync_obs_conn))
        ):
            from stochelo.patch import _refresh_async_guards

            candidate_conns = (
                (same_conn, conn) if same_conn is not None else (conn,)
            )
            executor = _worker_identity()
            lock = _get_sync_aatomic_lock(loop, db_alias, executor)
            outer_atomic = _WorkerAtomic(
                using=db_alias, savepoint=self.savepoint, durable=self.durable
            )
            entered = [False]
            restore_box: list[Any] = [None]
            tx_state = _AsyncTxState(
                db_alias=db_alias,
                dsn="",
                conn=conn,
                prepare_threshold=None,
                tx=None,
                vendor=conn.vendor,
                sync_obs_conn=sync_obs_conn,
                sync_lock=lock,
                sync_executor=executor,
                sync_atomic_stack=[outer_atomic],
            )
            await tx_state.acquire_worker()

            def _after_commit() -> None:
                _ACTIVE_ASYNC_TX.set(active_map)
                _COMMIT_WORKER.set((threading.current_thread(), object()))

            def _enter_outer_sync() -> None:
                tx_state.sync_worker = threading.current_thread()
                worker_conn = _unwrap_conn(connections[db_alias])
                if (
                    conn.vendor == "postgresql"
                    and parent_transaction
                    and worker_conn is not sync_obs_conn
                ):
                    raise TransactionManagementError("The parent transaction is no longer available.")
                restore_box[0] = _attach_sync_obs_mirrors(worker_conn, candidate_conns)
                try:
                    outer_atomic.__enter__()
                    entered[0] = True
                    if len(worker_conn.atomic_blocks) == 1 and worker_conn.commit_on_exit:
                        worker_conn.on_commit(_after_commit)
                except BaseException:
                    _detach_sync_obs_mirrors(worker_conn, restore_box[0])
                    restore_box[0] = None
                    raise
                tx_state.sync_connection = worker_conn

            def _cleanup_outer_sync(error: BaseException) -> None:
                tx_state.sync_atomic_stack.clear()
                worker_conn = _unwrap_conn(connections[db_alias])
                try:
                    if entered[0]:
                        outer_atomic.__exit__(type(error), error, error.__traceback__)
                finally:
                    _detach_sync_obs_mirrors(worker_conn, restore_box[0])
                    restore_box[0] = None

            try:
                _refresh_async_guards()
                await _await_shielded(sync_to_async(_enter_outer_sync, thread_sensitive=True)())
            except BaseException as exc:
                try:
                    if entered[0] or restore_box[0] is not None:
                        await _await_worker_cleanup(lambda _, error=exc: _cleanup_outer_sync(error))
                finally:
                    tx_state.release_worker()
                    _refresh_async_guards()
                raise

            tx_state.sync_mirror_restore = restore_box[0]
            new_map = dict(active_map) if active_map else {}
            new_map[db_alias] = tx_state
            cv_token = _ACTIVE_ASYNC_TX.set(new_map)
            self._task_frames.setdefault(task_key, []).append(
                (True, db_alias, tx_state, cv_token)
            )
            return tx_state

        dsn, dsn_err = resolve_pg_pool_dsn(conn)
        if dsn_err is not None or dsn is None:
            raise NotSupportedError(
                f"stochelo.aatomic() cannot resolve PostgreSQL DSN: {dsn_err or 'unavailable'}"
            )
        prepare_threshold, pt_err = resolve_pg_prepare_threshold(conn.settings_dict)
        if pt_err is not None:
            raise ValueError(f"Invalid prepare_threshold: {pt_err}")
        iso_sql = _resolve_pg_isolation_level_sql(conn.settings_dict)

        obs, _ = (
            _build_async_obs_context(sync_obs_conn, (conn,), prefer_sync_outer=True)
            if (has_parent_exec and sync_obs_conn is not None)
            else _build_async_obs_context(
                conn, (sync_obs_conn,) if sync_obs_conn is not None else (), prefer_sync_outer=False
            )
        )
        from stochelo.patch import _release_patch, _retain_patch

        begin_sql = f"BEGIN ISOLATION LEVEL {iso_sql}" if iso_sql else "BEGIN"
        start = time.monotonic() if (obs is not None and obs.queries_logged) else 0.0
        patch_token = _retain_patch()
        if patch_token is None:
            raise NotSupportedError("stochelo.aatomic() requires stochelo.install() before use.")
        tx = None
        try:
            try:
                with conn.wrap_database_errors:
                    tx = await _tx_begin(dsn, iso_sql, prepare_threshold)
            finally:
                if obs is not None and obs.queries_logged:
                    _record_async_debug_query(
                        obs.obs_conn,
                        obs.log_conns,
                        begin_sql,
                        None,
                        time.monotonic() - start,
                    )
        except BaseException as exc:
            _release_patch(patch_token, exc)
            if tx is not None and not tx.is_closed:
                tx.discard_sync()
            raise

        tx_state = _AsyncTxState(
            db_alias=db_alias,
            dsn=dsn,
            conn=conn,
            prepare_threshold=prepare_threshold,
            tx=tx,
            patch_token=patch_token,
            vendor="postgresql",
            sync_obs_conn=sync_obs_conn,
            has_parent_exec=has_parent_exec,
        )
        new_map = dict(active_map) if active_map else {}
        new_map[db_alias] = tx_state
        cv_token = _ACTIVE_ASYNC_TX.set(new_map)
        self._task_frames.setdefault(task_key, []).append((True, None, tx_state, cv_token))
        return tx_state

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: Any,
    ) -> bool:
        task_key = _atomic_owner()
        task, generator = task_key
        if task_key not in self._task_frames:
            if generator is not None:
                owners = [key for key in self._task_frames if key[1] == generator]
            else:
                active = (_ACTIVE_ASYNC_TX.get() or {}).get(self.using or DEFAULT_DB_ALIAS)
                owners = [
                    key for key, frames in self._task_frames.items()
                    if active is not None and frames[-1][2] is active
                    and key[0].get_context().get(active.local_scope) is active.local_scope.get()
                ]
                if not owners and exc_type is GeneratorExit and len(self._task_frames) == 1:
                    owners = list(self._task_frames)
            if len(owners) != 1:
                return False
            task_key = owners[0]
        owner = task_key[0]
        if task is owner or task.get_context() is owner.get_context():
            return await self._exit_frame(task_key, exc_type, exc_value, traceback)
        frame = self._task_frames[task_key][-1]
        cancelled = None
        while True:
            cleanup = asyncio.Task(
                self._exit_frame(task_key, exc_type, exc_value, traceback),
                context=owner.get_context(),
                eager_start=False,
            )
            try:
                if exc_type is None:
                    result = await cleanup
                else:
                    result = await _await_shielded(cleanup)
            except asyncio.CancelledError as exc:
                frames = self._task_frames.get(task_key)
                if not frames or frames[-1] is not frame:
                    raise
                cancelled = exc
                if exc_type is None:
                    exc_type, exc_value, traceback = type(exc), exc, exc.__traceback__
            else:
                if cancelled is not None:
                    raise cancelled
                return result

    async def _exit_frame(
        self,
        task_key: _AtomicOwner,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: Any,
    ) -> bool:
        frames = self._task_frames[task_key]
        frame = frames.pop()
        if not frames:
            self._task_frames.pop(task_key, None)

        state = frame[2]
        invalid = state.local_scope.get() is not state.active_scope
        unfinished = state.write_lock.locked() or (
            bool(state.sync_atomic_stack) and state.sync_atomic_stack[-1].pending_writes > 0
        )
        state.active_scope = object()
        if exc_type is None and not invalid and not unfinished:
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError as cancelled:
                await self._finish_frame(
                    frame, invalid, unfinished, type(cancelled), cancelled, cancelled.__traceback__
                )
                raise
        return await self._finish_frame(frame, invalid, unfinished, exc_type, exc_value, traceback)

    async def _finish_frame(
        self,
        frame: _AtomicFrame,
        invalid: bool,
        unfinished_write: bool,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: Any,
    ) -> bool:
        is_outer, sid, tx_state, cv_token = frame
        if tx_state.tx is None:
            invalid = invalid or not tx_state.sync_atomic_stack
            error = None
            if invalid:
                error = TransactionManagementError("Nested aatomic() blocks must exit in order.")
            elif unfinished_write and exc_type is None:
                error = TransactionManagementError("An aatomic() block exited while a write was still in progress.")

            conn = tx_state.sync_connection
            released = False

            def _exit_sync(cancelled: asyncio.CancelledError | None) -> None:
                nonlocal released
                token = tx_state.local_scope.set(tx_state.active_scope)
                try:
                    if invalid:
                        stack = ExitStack()
                        for block in tx_state.sync_atomic_stack:
                            stack.push(block)
                        tx_state.sync_atomic_stack.clear()
                        stack.__exit__(type(error), error, None)
                    else:
                        block = tx_state.sync_atomic_stack.pop()
                        if block.cancelled_write or cancelled is not None:
                            conn.set_rollback(True)
                        if error is not None:
                            block.__exit__(type(error), error, None)
                        else:
                            committing = exc_type is None and not conn.needs_rollback
                            block.__exit__(exc_type, exc_value, traceback)
                            released = committing and conn.in_atomic_block
                finally:
                    tx_state.local_scope.reset(token)
                    if is_outer:
                        worker_conn = _unwrap_conn(connections[tx_state.db_alias])
                        _detach_sync_obs_mirrors(worker_conn, tx_state.sync_mirror_restore)
                        tx_state.sync_mirror_restore = None
                        tx_state.sync_connection = None

            try:
                await _await_worker_cleanup(_exit_sync, tx_state.write_lock)
            except asyncio.CancelledError:
                if released:
                    await _await_worker_cleanup(lambda _: conn.set_rollback(True))
                raise
            finally:
                if is_outer:
                    if cv_token is not None:
                        _ACTIVE_ASYNC_TX.reset(cv_token)
                    from stochelo.patch import _refresh_async_guards

                    tx_state.release_worker()
                    _refresh_async_guards()
                else:
                    tx_state.depth -= 1
                    if cv_token is not None:
                        tx_state.restore_scope(cv_token)
            if error is not None and exc_type is None:
                raise error
            return False

        obs, _ = _get_tx_obs_context(tx_state)
        log_tx = obs is not None and obs.queries_logged

        if unfinished_write:
            tx_state.needs_rollback = True
        invalid_scope = unfinished_write or invalid or (not is_outer and tx_state.tx.is_closed)
        committed = False
        try:
            if not is_outer and not invalid_scope:
                return await self._exit_savepoint(tx_state, sid, exc_type, obs, log_tx)
            should_commit = (
                not invalid_scope
                and exc_type is None
                and not tx_state.requires_rollback
                and not tx_state.tx.is_broken
            )
            if should_commit:
                c_start = time.monotonic() if log_tx else 0.0
                try:
                    with tx_state.conn.wrap_database_errors:
                        if tx_state.commit_hooks:
                            commit = asyncio.ensure_future(_await_tx_op(tx_state.tx, "commit_async"))
                            try:
                                await _await_shielded(commit)
                            finally:
                                committed = _tx_op_succeeded(commit) and commit.result()
                        else:
                            await _await_tx_op(tx_state.tx, "commit_async")
                except BaseException:
                    if log_tx and obs is not None:
                        _record_async_debug_query(
                            obs.obs_conn,
                            obs.log_conns,
                            "COMMIT",
                            None,
                            time.monotonic() - c_start,
                        )
                    r_start = time.monotonic() if log_tx else 0.0
                    try:
                        if not tx_state.tx.is_closed:
                            await _await_tx_op(tx_state.tx, "rollback_async")
                            if log_tx and obs is not None:
                                _record_async_debug_query(
                                    obs.obs_conn,
                                    obs.log_conns,
                                    "ROLLBACK",
                                    None,
                                    time.monotonic() - r_start,
                                )
                    finally:
                        if not tx_state.tx.is_closed:
                            tx_state.tx.discard_sync()
                    raise
                else:
                    if log_tx and obs is not None:
                        _record_async_debug_query(
                            obs.obs_conn,
                            obs.log_conns,
                            "COMMIT",
                            None,
                            time.monotonic() - c_start,
                        )
            else:
                r_start = time.monotonic() if log_tx else 0.0
                ran_rb = False
                try:
                    if not tx_state.tx.is_closed:
                        ran_rb = True
                        await _await_tx_op(tx_state.tx, "rollback_async")
                except BaseException:
                    if not tx_state.tx.is_closed:
                        tx_state.tx.discard_sync()
                    if exc_type is None:
                        raise
                finally:
                    if ran_rb and log_tx and obs is not None:
                        _record_async_debug_query(
                            obs.obs_conn,
                            obs.log_conns,
                            "ROLLBACK",
                            None,
                            time.monotonic() - r_start,
                        )
                    if not tx_state.tx.is_closed:
                        tx_state.tx.discard_sync()
                if exc_type is None and unfinished_write:
                    raise TransactionManagementError(
                        "An aatomic() block exited while a write was still in progress."
                    )
                if exc_type is None and invalid_scope:
                    raise TransactionManagementError(
                        "An aatomic() block exited while a nested task was still active."
                    )
                if exc_type is None and tx_state.tx.is_broken:
                    raise TransactionManagementError(
                        "The aatomic() transaction was rolled back because its connection was lost."
                    )
        finally:
            if is_outer:
                from stochelo.patch import _release_patch

                tx_state.rollback_exc = None
                _ACTIVE_ASYNC_TX.reset(cv_token)
                try:
                    if committed and tx_state.commit_hooks:
                        await _await_worker_cleanup(lambda _: _run_commit_hooks(tx_state.commit_hooks))
                finally:
                    tx_state.commit_hooks.clear()
                    _release_patch(tx_state.patch_token, exc_value)
            else:
                tx_state.depth -= 1
                tx_state.restore_scope(cv_token)
        return False

    @staticmethod
    async def _exit_savepoint(
        tx_state: _AsyncTxState,
        sid: str | None,
        exc_type: type[BaseException] | None,
        obs: _AsyncObsContext | None = None,
        log_tx: bool = False,
    ) -> bool:
        if sid is not None:
            tx_state.pending_savepoint_release = None
            hook_count = tx_state.savepoint_hook_counts.pop()
        if exc_type is None and not tx_state.needs_rollback:
            if sid is not None:
                start = time.monotonic() if log_tx else 0.0
                try:
                    with tx_state.conn.wrap_database_errors:
                        await _await_tx_op(tx_state.tx, "release_savepoint_async", sid)
                except asyncio.CancelledError:
                    del tx_state.commit_hooks[hook_count:]
                    tx_state.needs_rollback = True
                    raise
                except Exception:
                    del tx_state.commit_hooks[hook_count:]
                    if log_tx and obs is not None:
                        _record_async_debug_query(
                            obs.obs_conn,
                            obs.log_conns,
                            tx_state.conn.ops.savepoint_commit_sql(sid),
                            None,
                            time.monotonic() - start,
                        )
                    await _rollback_async_savepoint(tx_state, sid, obs if log_tx else None, preserve_error=True)
                    raise
                else:
                    if log_tx and obs is not None:
                        _record_async_debug_query(
                            obs.obs_conn,
                            obs.log_conns,
                            tx_state.conn.ops.savepoint_commit_sql(sid),
                            None,
                            time.monotonic() - start,
                        )
        else:
            tx_state.needs_rollback = False
            if sid is not None:
                del tx_state.commit_hooks[hook_count:]
            if sid is None:
                tx_state.needs_rollback = True
            elif tx_state.tx.is_broken or tx_state.tx.is_closed:
                tx_state.needs_rollback = True
            else:
                await _rollback_async_savepoint(
                    tx_state, sid, obs if log_tx else None, preserve_error=exc_type is not None
                )
        return False


def _tx_op_succeeded(operation: asyncio.Future[Any]) -> bool:
    return operation.done() and not operation.cancelled() and operation.exception() is None


async def _rollback_async_savepoint(
    tx_state: _AsyncTxState, sid: str, obs: _AsyncObsContext | None, *, preserve_error: bool
) -> None:
    rb_start = time.monotonic() if obs is not None else 0.0
    rollback = None
    try:
        with tx_state.conn.wrap_database_errors:
            rollback = asyncio.ensure_future(
                _await_tx_op(tx_state.tx, "rollback_to_savepoint_async", sid, True)
            )
            await _await_shielded(rollback)
    except BaseException:
        if not preserve_error:
            raise
    finally:
        tx_state.needs_rollback = rollback is None or not _tx_op_succeeded(rollback)
        if not tx_state.needs_rollback:
            tx_state.rollback_exc = None
        if obs is not None:
            rb_dur = time.monotonic() - rb_start
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                tx_state.conn.ops.savepoint_rollback_sql(sid),
                None,
                rb_dur,
            )
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                tx_state.conn.ops.savepoint_commit_sql(sid),
                None,
                0.0,
            )


def aatomic(
    using: str | Any | None = None,
    savepoint: bool = True,
    durable: bool = False,
) -> Any:
    """Async PostgreSQL and SQLite transaction context manager or decorator."""
    if callable(using):
        return AsyncAtomic(DEFAULT_DB_ALIAS, savepoint=savepoint, durable=durable)(using)
    return AsyncAtomic(using, savepoint=savepoint, durable=durable)


@dataclass(slots=True)
class _AsyncExecTarget:
    kind: str
    dsn: str
    conn: Any
    prepare_threshold: int | None
    obs: _AsyncObsContext
    tx_state: _AsyncTxState | None = None
    rust_session: Any = None
    in_transaction: bool = False
    wire_execs: int = 0
    last_short_circuited: bool = False
    write_lock: asyncio.Lock | None = None
    writing: bool = False

    def resolve_write_params(
        self, params: tuple[Any, ...], *, mark_rollback: bool = True
    ) -> tuple[Any, ...] | None:
        if type(params) is _PgCursorParams:
            return params
        try:
            return _resolve_wire_params(params, self.conn)
        except Exception as exc:
            if mark_rollback:
                self.mark_for_rollback(exc)
            raise

    def prepare_write_value(self, spec: FieldSpec, value: Any) -> tuple[bool, Any]:
        try:
            return self.prepare_field_value(spec, value)
        except Exception as exc:
            self.mark_for_rollback(exc)
            raise

    def prepare_field_value(self, spec: FieldSpec, value: Any) -> tuple[bool, Any]:
        if spec.is_custom_presave_ok:
            return False, None
        if type(spec.field) is models.JSONField and not hasattr(value, "resolve_expression"):
            return True, spec.field.get_db_prep_save(value, connection=self.conn)
        if spec.is_duration:
            if type(value) not in (
                str, bytes, int, float, bool, Decimal, date, datetime, datetime_time, UUID, dict
            ):
                return False, None
            if type(value) is dict or (type(value) is str and "\x00" in value):
                from psycopg.adapt import PyFormat, Transformer

                server_binding = self.conn.settings_dict["OPTIONS"].get("server_side_binding")
                with self.conn.wrap_database_errors:
                    Transformer().dump_sequence([value], [PyFormat.AUTO if server_binding else PyFormat.TEXT])
        elif type(value) not in (
            str, bytes, int, float, bool, Decimal, date, datetime, datetime_time, list, tuple, dict
        ) or not (_field_is_supported_scalar(spec) or spec.is_boolean or spec.is_fast_float):
            return False, None
        prepared = spec.field.get_db_prep_save(value, connection=self.conn)
        if spec.is_fast_int and prepared is not None:
            prepared = int(prepared)
        return True, prepared

    def prepare_update_value(self, spec: FieldSpec, value: Any) -> tuple[bool, Any]:
        if spec.is_foreign_key and isinstance(value, models.Model):
            if (
                not isinstance(value, spec.field.related_model._meta.concrete_model)
                or type(value).prepare_database_save is not models.Model.prepare_database_save
            ):
                return False, None
            try:
                value = value.prepare_database_save(spec.field)
            except Exception as exc:
                self.mark_for_rollback(exc)
                raise
            ok, prepared, _ = _prep_write_scalar(spec, value, for_queryset_update=True)
            if ok:
                return True, prepared
        return self.prepare_write_value(spec, value)

    def validate_write_bindings(
        self, specs: Sequence[FieldSpec], values: Sequence[Any], *, mark_rollback: bool = True
    ) -> None:
        validate_pg_write_bindings(
            self.conn, specs, values, async_tx=self.tx_state, mark_rollback=mark_rollback
        )

    def mark_for_rollback(self, exc: Exception | None = None) -> None:
        mark_write_error(self.conn, exc, self.tx_state)


async def _wait_for_transaction_write(lock: asyncio.Lock, alias: str) -> None:
    if lock.locked():
        async with lock:
            _get_active_async_tx(alias)


@asynccontextmanager
async def _write_scope(target: _AsyncExecTarget) -> AsyncIterator[None]:
    if target.write_lock is None or target.writing:
        yield
        return
    async with target.write_lock:
        _get_active_async_tx(target.conn.alias)
        target.writing = True
        try:
            yield
        finally:
            target.writing = False


async def _run_session_write(
    target: _AsyncExecTarget, executor: ThreadPoolExecutor, method: Callable, *args: Any
) -> Any:
    job = executor.submit(method, *args)
    try:
        return await asyncio.wrap_future(job)
    except asyncio.CancelledError as cancelled:
        if not job.cancel():
            try:
                await _await_shielded(asyncio.wrap_future(job))
            except Exception as exc:
                raise cancelled from exc
            finally:
                target.mark_for_rollback()
        raise


def _serialize_transaction_write(operation: Any) -> Any:
    @functools.wraps(operation)
    async def write(target: _AsyncExecTarget, *args: Any, **kwargs: Any) -> Any:
        if target.tx_state is None and target.write_lock is None:
            return await operation(target, *args, **kwargs)
        async with _write_scope(target):
            try:
                return await operation(target, *args, **kwargs)
            except asyncio.CancelledError:
                if target.tx_state is not None and kwargs.get("mark_rollback", True):
                    target.mark_for_rollback()
                raise
            except Exception as exc:
                if kwargs.get("mark_rollback", True):
                    target.mark_for_rollback(exc)
                raise

    return write


def _record_target_wire_execution(target: _AsyncExecTarget) -> None:
    if target.wire_execs > 0 and not target.last_short_circuited:
        record_native_execution(empty_short_circuit=False)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()


def _has_hstore_value(value: Any) -> bool:
    return isinstance(value, dict) or (
        isinstance(value, (list, tuple)) and any(_has_hstore_value(v) for v in value)
    )


def _pg_extension_adapters(template: Any, execute: Any) -> Any:
    from django.apps import apps

    if not apps.is_installed("django.contrib.postgres"):
        return template

    from psycopg.adapt import AdaptersMap
    from psycopg.types import TypeInfo
    from psycopg.types.hstore import register_hstore

    data, _, _, _ = execute(
        "SELECT typname, oid, typarray FROM pg_catalog.pg_type WHERE typname IN ('hstore', 'citext')",
        (),
    )
    adapters = AdaptersMap(template)
    for name, oid, array_oid in data.rows(0, len(data), False, None, None):
        if name == b"hstore":
            register_hstore(TypeInfo("hstore", int(oid), int(array_oid)), adapters)
        else:
            TypeInfo("citext", 0, int(array_oid)).register(adapters)
    return adapters


def _execute_wrapper_cursor(
    target: _AsyncExecTarget,
    obs_conn: Any,
    sql: Any,
    params: Any,
    many: bool,
    fetch_mode: str,
    shim: Any,
    cancel_state: list[Any] | None,
    cancel_lock: LockType | None,
) -> Any:
    import psycopg
    from django.db.backends.postgresql.psycopg_any import get_adapters_template
    from psycopg._queries import PostgresClientQuery
    from psycopg.adapt import Transformer
    from psycopg.pq import Format
    from stochelo.backends.postgresql.base import (
        Column, _render_pg_composable, _resolve_pg_type_display, _resolve_session_zoneinfo,
        _resolve_wrapper_tz, _server_params, _text_transformer, _uses_server_side_binding,
    )

    if target.kind == "rust_session" or (target.kind == "pool" and many):
        with ExitStack() as stack:
            conn = target.conn
            if target.kind == "pool":
                conn = obs_conn.copy()
                stack.callback(conn.close)
                conn.ensure_connection()
            cur = stack.enter_context(conn.connection.cursor())
            if many:
                cur.executemany(sql, params)
            else:
                cur.execute(sql, params)
            shim.rowcount = cur.rowcount
            shim.description = cur.description
            shim.statusmessage = getattr(cur, "statusmessage", None)
            rows = cur.fetchall() if fetch_mode != "write_rowcount" and cur.description is not None else []
    else:
        state = target.tx_state
        adapters = target.obs.pg_adapters or (state.pg_adapters if state else None)
        template = adapters or get_adapters_template(settings.USE_TZ, obs_conn.timezone)
        if isinstance(sql, psycopg.sql.Composable):
            sql = _render_pg_composable(sql, template)
        elif isinstance(sql, bytes):
            sql = sql.decode()

        server_binding = _uses_server_side_binding(obs_conn)
        simple = not many and (not server_binding or target.prepare_threshold != 0)

        def execute(statement, values):
            if target.kind == "aatomic":
                return _run_aatomic_sync(
                    target.tx_state.query_tx, "exec_cursor_async", (statement, values, simple), cancel_state, cancel_lock
                )
            return async_wire_exec_cursor(target.dsn, statement, values, simple, target.prepare_threshold)

        def load_extensions():
            nonlocal template, adapters
            template = adapters = _pg_extension_adapters(template, execute)
            if state is not None:
                state.pg_adapters = template

        def execute_row(row):
            if adapters is None and _has_hstore_value(row):
                load_extensions()
            if row is None:
                statement, values = sql, ()
            elif server_binding:
                statement, ordered = _server_params(sql, row, template)
                values = tuple(ordered)
            else:
                query = PostgresClientQuery(Transformer(template))
                query.convert(sql, row)
                statement, values = query.query.decode(), ()
            return execute(statement, values)

        if many:
            shim.rowcount = sum(max(execute_row(row)[2], 0) for row in params)
            rows = []
        else:
            data, meta, shim.rowcount, formats = execute_row(params)
            if adapters is None and meta and any(template.types.get(col[1]) is None for col in meta):
                load_extensions()
            shim.description = None if meta is None else [
                Column(*col, None, _resolve_pg_type_display(template, col[1])) for col in meta
            ]
            rows = []
            if data and fetch_mode != "write_rowcount":
                tx = _text_transformer(template, formats, obs_conn)

                def load_text(oid, value):
                    return tx.get_loader(oid, Format.TEXT).load(value.encode())

                use_tz, tz = _resolve_wrapper_tz(obs_conn)
                if not use_tz:
                    tz = _resolve_session_zoneinfo(formats.parameter_status("TimeZone"))
                rows = data.rows(0, len(data), use_tz, tz, load_text)

    if fetch_mode != "write_rowcount" and shim.description is None:
        raise psycopg.ProgrammingError("the last operation didn't produce records")
    if fetch_mode == "one":
        return rows[0] if rows else None
    if fetch_mode == "write_rowcount":
        return (shim.rowcount, None)
    if fetch_mode == "write_returning_single":
        return (shim.rowcount, rows[0][0] if rows else None)
    return rows


async def _run_async_wrapped_exec(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    rust_sync_fn: Callable[[str, tuple[Any, ...]], Any] | None,
    *,
    fetch_mode: str,
    mark_rollback: bool = False,
    rowcount_fn: Callable[[Any], int] | None = None,
    cancel_state: list[Any] | None = None,
    cancel_lock: LockType | None = None,
) -> tuple[str, Any]:
    obs = target.obs
    obs_conn = obs.obs_conn
    log_conns = obs.log_conns
    wrappers = obs.wrappers
    queries_logged = obs.queries_logged
    cursor_instrumented = obs.cursor_instrumented
    debug_instrumented = obs.debug_instrumented

    if type(params) is _PgCursorParams:
        params = tuple(params)
        rust_sync_fn = None
    elif type(params) is _PgClientParams:
        params = tuple(params)
        if rust_sync_fn is not None:
            execute = rust_sync_fn
            rust_sync_fn = lambda s, p: execute(*_bind_async_pg_query(s, p))

    def _run_in_worker() -> tuple[str, Any]:
        def _execute(eff_sql, eff_params, eff_many, cursor):
            with obs_conn.wrap_database_errors:
                if rust_sync_fn is not None and not eff_many and eff_sql is sql_str and eff_params is params:
                    res = rust_sync_fn(eff_sql, params)
                    if res is not None:
                        if rowcount_fn is not None:
                            cursor.rowcount = rowcount_fn(res)
                        return "wire", res
                res = _execute_wrapper_cursor(
                    target, obs_conn, eff_sql, eff_params, eff_many, fetch_mode, cursor, cancel_state, cancel_lock
                )
                if eff_many and target.kind == "pool":
                    _ASYNC_WIRE_TELEMETRY.record_fallback("wrapper_mutated_fallback")
                else:
                    target.wire_execs += 1
                return "cursor", res

        if cursor_instrumented or debug_instrumented:
            state: list[Any] = [False, "short_circuit", None]

            def _exec_direct(eff_sql: Any, eff_params: Any, eff_many: bool) -> Any:
                state[0] = True
                if getattr(obs_conn, "needs_rollback", False):
                    obs_conn.validate_no_broken_transaction()
                span_cursor._record_executed(eff_sql, eff_params)
                state[1], state[2] = _execute(eff_sql, eff_params, eff_many, span_cursor)
                return None

            span_cursor = _DirectWireSpanCursor(
                obs_conn, sql_str, _exec_direct, debug_logged=queries_logged
            )
            obs_own_wrappers = tuple(getattr(obs_conn, "execute_wrappers", ()))
            extra_wrappers = (
                tuple(w for w in wrappers if w not in obs_own_wrappers)
                if obs_own_wrappers != wrappers
                else ()
            )

            def _invoke_wrapper_obj(wrapper_obj: Any, use_super: bool) -> Any:
                if extra_wrappers:
                    orig_ew = list(obs_conn.execute_wrappers)
                    obs_conn.execute_wrappers = list(wrappers)
                    try:
                        if use_super:
                            return super(_DjangoCursorDebugWrapper, wrapper_obj).execute(
                                sql_str, params
                            )
                        return wrapper_obj.execute(sql_str, params)
                    finally:
                        obs_conn.execute_wrappers = orig_ew
                if use_super:
                    return super(_DjangoCursorDebugWrapper, wrapper_obj).execute(sql_str, params)
                return wrapper_obj.execute(sql_str, params)

            if queries_logged:
                wrapper_cls: Any = (
                    DirectWirePgCursorDebugWrapper
                    if obs_conn.vendor == "postgresql"
                    else DirectWireCursorDebugWrapper
                )
                wrapper = wrapper_cls(span_cursor, obs_conn)
                if debug_instrumented:
                    before_len = len(obs_conn.queries_log)
                    try:
                        wrapper_ret = _invoke_wrapper_obj(wrapper, use_super=False)
                    finally:
                        if len(log_conns) > 1 and len(obs_conn.queries_log) > before_len:
                            latest = obs_conn.queries_log[-1]
                            for lc in log_conns:
                                if lc is not obs_conn:
                                    lc.queries_log.append(dict(latest))
                else:
                    start = time.monotonic()
                    try:
                        wrapper_ret = _invoke_wrapper_obj(wrapper, use_super=True)
                    finally:
                        if state[1] != "miss":
                            duration = time.monotonic() - start
                            if state[0] and obs_conn.vendor == "postgresql":
                                fmt_lq = span_cursor.last_query
                                _record_async_debug_query(
                                    obs_conn,
                                    log_conns,
                                    str(
                                        span_cursor._eff_sql
                                        if span_cursor._eff_sql is not None
                                        else sql_str
                                    ),
                                    (
                                        span_cursor._eff_params
                                        if span_cursor._eff_sql is not None
                                        else params
                                    ),
                                    duration,
                                    formatted_sql=fmt_lq if isinstance(fmt_lq, str) else None,
                                )
                            else:
                                _record_async_debug_query(
                                    obs_conn, log_conns, str(sql_str), params, duration
                                )
            else:
                wrapper = DirectWireCursorWrapper(span_cursor, obs_conn)
                wrapper_ret = _invoke_wrapper_obj(wrapper, use_super=False)
            if not state[0]:
                return "short_circuit", wrapper_ret
            return state[1], state[2]

        shim = _DirectWireCursorShim(obs_conn, sql_str, debug_logged=queries_logged)
        context: dict[str, Any] = {"connection": obs_conn, "cursor": shim}
        state = [False, "short_circuit", None]
        eff_info: list[Any] = [sql_str, params]

        def _base_exec(eff_sql: Any, eff_params: Any, eff_many: Any = None, eff_context: Any = None) -> Any:
            state[0] = True
            if getattr(obs_conn, "needs_rollback", False):
                obs_conn.validate_no_broken_transaction()
            eff_info[0] = eff_sql
            eff_info[1] = eff_params
            eff_cursor = eff_context.get("cursor", shim) if isinstance(eff_context, dict) else shim
            shim._record_executed(eff_sql, eff_params)
            if isinstance(eff_sql, str) and eff_cursor is not shim:
                try:
                    eff_cursor.query = eff_sql
                    eff_cursor.last_query = shim.last_query
                except Exception:
                    pass
            state[1], state[2] = _execute(eff_sql, eff_params, False, shim)
            if eff_cursor is not shim:
                try:
                    eff_cursor.rowcount = shim.rowcount
                except Exception:
                    pass
            return shim

        executor_fn: Any = _base_exec
        for w in reversed(wrappers):
            executor_fn = functools.partial(w, executor_fn)

        if queries_logged:
            start = time.monotonic()
            try:
                wrapper_ret = executor_fn(sql_str, params, False, context)
            finally:
                if state[1] != "miss":
                    duration = time.monotonic() - start
                    if state[0] and obs_conn.vendor == "postgresql":
                        fmt_sql = shim.last_query
                        _record_async_debug_query(
                            obs_conn,
                            log_conns,
                            str(eff_info[0]),
                            eff_info[1],
                            duration,
                            formatted_sql=fmt_sql if isinstance(fmt_sql, str) else None,
                        )
                    else:
                        _record_async_debug_query(
                            obs_conn, log_conns, str(sql_str), params, duration
                        )
        else:
            wrapper_ret = executor_fn(sql_str, params, False, context)
        if not state[0]:
            return "short_circuit", wrapper_ret
        return state[1], state[2]

    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    session_write = target.kind == "rust_session" and fetch_mode.startswith("write_")
    try:
        if session_write:
            return await _run_session_write(target, _get_async_executor(), ctx.run, _run_in_worker)
        job = loop.run_in_executor(_get_async_executor(), ctx.run, _run_in_worker)
        if cancel_state is None or cancel_lock is None:
            return await job

        def cancel_op() -> None:
            with cancel_lock:
                cancel_state[0] = True
                bridge = cancel_state[1]
            if bridge is not None:
                bridge.cancel()
            job.cancel()

        fut = _TxFuture(loop=loop)
        fut.cancel_op = cancel_op
        job.add_done_callback(fut.copy_result)
        return await fut
    except Exception as exc:
        if mark_rollback:
            target.mark_for_rollback(exc)
        raise


def _run_aatomic_sync(
    tx: Any, method_name: str, op_args: tuple[Any, ...], cancel_state: list[Any], cancel_lock: LockType
) -> Any:
    bridge = _SyncTxBridge(tx)
    with cancel_lock:
        if cancel_state[0]:
            raise asyncio.CancelledError()
        cancel_state[1] = bridge
    try:
        op_id = getattr(tx, method_name)(
            bridge,
            bridge,
            _sync_bridge_resolve_ok,
            _sync_bridge_resolve_err,
            *op_args,
        )
        if op_id:
            bridge.attach_op(op_id)
        return bridge.wait_result()
    finally:
        with cancel_lock:
            if cancel_state[1] is bridge:
                cancel_state[1] = None


def _make_aatomic_sync_runner(
    tx: Any,
    method_name: str,
    build_args: Callable[[str, tuple[Any, ...]], tuple[Any, ...]],
) -> tuple[Callable[[str, tuple[Any, ...]], Any], list[Any], LockType]:
    cancel_state: list[Any] = [False, None]
    cancel_lock = threading.Lock()

    def _run_sync(eff_sql: str, eff_params: tuple[Any, ...]) -> Any:
        return _run_aatomic_sync(
            tx, method_name, build_args(eff_sql, eff_params), cancel_state, cancel_lock
        )

    return _run_sync, cancel_state, cancel_lock


async def _run_async_debug_only(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    coro: Any,
) -> Any:
    obs = target.obs
    start = time.monotonic()
    should_log = True
    try:
        res = await coro
        if res is None:
            should_log = False
        return res
    finally:
        if should_log:
            _record_async_debug_query(
                obs.obs_conn, obs.log_conns, sql_str, params, time.monotonic() - start
            )


def _convert_cursor_json(rows, coercions, relations=()):
    if not rows:
        return
    columns = [i for i, tag in enumerate(coercions) if tag in (COERCE_JSON, COERCE_JSON_KEY)]
    for relation in relations:
        columns.extend(
            relation[4] + i for i, tag in enumerate(relation[3]) if tag in (COERCE_JSON, COERCE_JSON_KEY)
        )
    if columns:
        for index, row in enumerate(rows):
            values = list(row)
            for col in columns:
                if col < len(values):
                    values[col] = coerce_output_value(values[col], "json", False)
            rows[index] = tuple(values)


async def _target_exec_models(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    model_cls: Any,
    db_alias: str,
    attnames: tuple[str, ...],
    coercions_b: bytes,
    use_inline: bool,
) -> list[Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    use_cursor = _PG_CURSOR_COLUMN in coercions_b
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_models_async",
                lambda s, p: (s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_models(
                s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline
            )
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_models(
                target.dsn, s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="all",
            rowcount_fn=len,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return []
        if status == "cursor":
            _convert_cursor_json(res, coercions_b)
            return hydrate_models(
                model_cls, ModelState, db_alias, attnames, [False] * len(attnames), res
            )
        return None

    async def _raw() -> list[Any] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_models_async",
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_models,
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_models,
                target.dsn,
                sql_str,
                params,
                model_cls,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_models_with_relations(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    model_cls: Any,
    db_alias: str,
    base_attnames: tuple[str, ...],
    base_coercions_b: bytes,
    base_use_inline: bool,
    rel_payload: list[Any],
) -> list[Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    use_cursor = _PG_CURSOR_COLUMN in base_coercions_b or any(
        _PG_CURSOR_COLUMN in rp[3] for rp in rel_payload
    )
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_models_with_relations_async",
                lambda s, p: (
                    s,
                    p,
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                ),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_models_with_relations(
                s,
                p,
                model_cls,
                ModelState,
                db_alias,
                base_attnames,
                base_coercions_b,
                base_use_inline,
                rel_payload,
            )
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_models_with_relations(
                target.dsn,
                s,
                p,
                model_cls,
                ModelState,
                db_alias,
                base_attnames,
                base_coercions_b,
                base_use_inline,
                rel_payload,
                target.prepare_threshold,
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="all",
            rowcount_fn=len,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return []
        if status == "cursor":
            _convert_cursor_json(res, base_coercions_b, rel_payload)
            rel_hydrate = [
                (rp[0], rp[1], rp[2], [False] * len(rp[2]), rp[4], rp[5], rp[6], rp[7])
                for rp in rel_payload
            ]
            return hydrate_models_with_relations(
                model_cls,
                ModelState,
                db_alias,
                base_attnames,
                [False] * len(base_attnames),
                rel_hydrate,
                res,
            )
        return None

    async def _raw() -> list[Any] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_models_with_relations_async",
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_models_with_relations,
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_models_with_relations,
                target.dsn,
                sql_str,
                params,
                model_cls,
                ModelState,
                db_alias,
                base_attnames,
                base_coercions_b,
                base_use_inline,
                rel_payload,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_models_with_key(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    model_cls: Any,
    db_alias: str,
    attnames: tuple[str, ...],
    coercions_b: bytes,
    use_inline: bool,
) -> tuple[list[Any], list[Any]] | None:
    target.last_short_circuited = False
    obs = target.obs
    use_cursor = _PG_CURSOR_COLUMN in coercions_b
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_models_with_key_async",
                lambda s, p: (s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_models_with_key(
                s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline
            )
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_models_with_key(
                target.dsn, s, p, model_cls, ModelState, db_alias, attnames, coercions_b, use_inline, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="all",
            rowcount_fn=lambda r: len(r[0]),
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return ([], [])
        if status == "cursor":
            _convert_cursor_json(res, coercions_b)
            key_idx = len(attnames)
            base_rows = [r[:key_idx] for r in res]
            keys = [r[key_idx] for r in res]
            objs = hydrate_models(
                model_cls, ModelState, db_alias, attnames, [False] * key_idx, base_rows
            )
            return (objs, keys)
        return None

    async def _raw() -> tuple[list[Any], list[Any]] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_models_with_key_async",
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_models_with_key,
                    sql_str,
                    params,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_models_with_key,
                target.dsn,
                sql_str,
                params,
                model_cls,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_values(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    field_names: tuple[str, ...],
    coercions_b: bytes,
) -> list[dict[str, Any]] | None:
    target.last_short_circuited = False
    obs = target.obs
    use_cursor = _PG_CURSOR_COLUMN in coercions_b
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_values_async",
                lambda s, p: (s, p, field_names, coercions_b),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_values(s, p, field_names, coercions_b)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_values(
                target.dsn, s, p, field_names, coercions_b, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="all",
            rowcount_fn=len,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return []
        if status == "cursor":
            _convert_cursor_json(res, coercions_b)
            return [dict(zip(field_names, r)) for r in res]
        return None

    async def _raw() -> list[dict[str, Any]] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_values_async",
                    sql_str,
                    params,
                    field_names,
                    coercions_b,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_values,
                    sql_str,
                    params,
                    field_names,
                    coercions_b,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_values,
                target.dsn,
                sql_str,
                params,
                field_names,
                coercions_b,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_values_list(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    coercions_b: bytes,
    flat: bool,
) -> list[Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    use_cursor = _PG_CURSOR_COLUMN in coercions_b
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_values_list_async",
                lambda s, p: (s, p, coercions_b, flat),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_values_list(s, p, coercions_b, flat)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_values_list(
                target.dsn, s, p, coercions_b, flat, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="all",
            rowcount_fn=len,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return []
        if status == "cursor":
            _convert_cursor_json(res, coercions_b)
            return [r[0] for r in res] if flat else list(res)
        return None

    async def _raw() -> list[Any] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_values_list_async",
                    sql_str,
                    params,
                    coercions_b,
                    flat,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_values_list,
                    sql_str,
                    params,
                    coercions_b,
                    flat,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_values_list,
                target.dsn,
                sql_str,
                params,
                coercions_b,
                flat,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_count_raw(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
) -> int | None:
    if target.kind == "aatomic":
        assert target.tx_state is not None
        with target.conn.wrap_database_errors:
            return await _await_tx_op(
                target.tx_state.query_tx,
                "exec_count_async",
                sql_str,
                params,
            )
    loop = asyncio.get_running_loop()
    executor = _get_async_executor()
    if target.kind == "rust_session":
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                target.rust_session.exec_count,
                sql_str,
                params,
            )
    with target.conn.wrap_database_errors:
        return await loop.run_in_executor(
            executor,
            async_wire_exec_count,
            target.dsn,
            sql_str,
            params,
            target.prepare_threshold,
        )


async def _target_exec_count(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
) -> int | None:
    target.last_short_circuited = False
    obs = target.obs
    if type(params) is _PgClientParams and not obs.has_wrappers:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_count_async",
                lambda s, p: (s, p),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_count(s, p)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_count(
                target.dsn, s, p, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            rust_fn,
            fetch_mode="one",
            rowcount_fn=lambda _r: 1,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return 0
        if status == "cursor":
            return int(res[0]) if res else 0
        return None

    res = (
        await _run_async_debug_only(
            target, sql_str, params, _target_exec_count_raw(target, sql_str, params)
        )
        if obs.queries_logged
        else await _target_exec_count_raw(target, sql_str, params)
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_exists(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
) -> bool | None:
    target.last_short_circuited = False
    obs = target.obs
    if type(params) is _PgClientParams and not obs.has_wrappers:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_exists_async",
                lambda s, p: (s, p),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_exists(s, p)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_exists(
                target.dsn, s, p, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            rust_fn,
            fetch_mode="one",
            rowcount_fn=lambda r: 1 if r else 0,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return False
        if status == "cursor":
            return res is not None
        return None

    async def _raw() -> bool | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_exists_async",
                    sql_str,
                    params,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_exists,
                    sql_str,
                    params,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_exists,
                target.dsn,
                sql_str,
                params,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_aggregate(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    aliases: tuple[str, ...],
    coercions_b: bytes,
    empty_defaults: tuple[Any, ...],
    coerce_kinds: tuple[str, ...] | None = None,
    use_cursor: bool = False,
) -> dict[str, Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    if type(params) is _PgClientParams and not obs.has_wrappers and not use_cursor:
        sql_str, params = _bind_async_pg_query(sql_str, params)
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_aggregate_async",
                lambda s, p: (s, p, aliases, coercions_b, empty_defaults),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_aggregate(
                s, p, aliases, coercions_b, empty_defaults
            )
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_aggregate(
                target.dsn, s, p, aliases, coercions_b, empty_defaults, target.prepare_threshold
            )
            c_state, c_lock = None, None
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="one",
            rowcount_fn=lambda _r: 1,
            cancel_state=c_state,
            cancel_lock=c_lock,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return dict(zip(aliases, empty_defaults))
        if status == "cursor":
            if res is None:
                return dict(zip(aliases, empty_defaults))
            if coerce_kinds is not None:
                return {
                    aliases[idx]: (
                        empty_defaults[idx]
                        if res[idx] is None
                        else coerce_output_value(
                            res[idx], coerce_kinds[idx], False, conn=target.conn
                        )
                    )
                    for idx in range(len(aliases))
                }
            return {
                aliases[idx]: (empty_defaults[idx] if res[idx] is None else res[idx])
                for idx in range(len(aliases))
            }
        return None

    async def _raw() -> dict[str, Any] | None:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_aggregate_async",
                    sql_str,
                    params,
                    aliases,
                    coercions_b,
                    empty_defaults,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await loop.run_in_executor(
                    executor,
                    target.rust_session.exec_aggregate,
                    sql_str,
                    params,
                    aliases,
                    coercions_b,
                    empty_defaults,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_aggregate,
                target.dsn,
                sql_str,
                params,
                aliases,
                coercions_b,
                empty_defaults,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw())
        if obs.queries_logged
        else await _raw()
    )
    if res is not None:
        target.wire_execs += 1
    return res


def _bind_async_pg_query(sql_str: str, params: tuple[Any, ...]) -> tuple[str, tuple[()]]:
    from psycopg._queries import PostgresClientQuery
    from psycopg.adapt import Transformer

    query = PostgresClientQuery(Transformer())
    query.convert(sql_str, params)
    return query.query.decode().replace("%", "%%"), ()


@_serialize_transaction_write
async def _target_exec_write(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    returning_single: bool = False,
    *,
    client_binding: bool = False,
    mark_rollback: bool = True,
) -> tuple[int, Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    if type(params) is _PgClientParams:
        params = tuple(params)
        client_binding = True
    if obs.has_wrappers or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_write_async",
                lambda s, p: (s, p, returning_single),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_write(s, p, returning_single)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_write(
                target.dsn, s, p, returning_single, target.prepare_threshold
            )
            c_state, c_lock = None, None
        if client_binding:
            execute = rust_fn
            rust_fn = lambda s, p: execute(*_bind_async_pg_query(s, p))
        fetch_mode = "write_returning_single" if returning_single else "write_rowcount"
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            rust_fn,
            fetch_mode=fetch_mode,
            rowcount_fn=lambda r: int(r[0]) if r else -1,
            cancel_state=c_state,
            cancel_lock=c_lock,
            mark_rollback=mark_rollback,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return (0, None)
        if status == "cursor":
            return res
        return None

    async def _raw(sql_str: str, params: tuple[Any, ...]) -> tuple[int, Any] | None:
        if client_binding:
            sql_str, params = _bind_async_pg_query(sql_str, params)
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_write_async",
                    sql_str,
                    params,
                    returning_single,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await _run_session_write(
                    target, executor,
                    target.rust_session.exec_write,
                    sql_str,
                    params,
                    returning_single,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_write,
                target.dsn,
                sql_str,
                params,
                returning_single,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw(sql_str, params))
        if obs.queries_logged
        else await _raw(sql_str, params)
    )
    if res is not None:
        target.wire_execs += 1
    return res


@_serialize_transaction_write
async def _target_exec_write_returning(
    target: _AsyncExecTarget,
    sql_str: str,
    params: tuple[Any, ...],
    coercions_b: bytes,
    *,
    client_binding: bool = False,
    use_cursor: bool = False,
    mark_rollback: bool = True,
) -> list[Any] | None:
    target.last_short_circuited = False
    obs = target.obs
    if type(params) is _PgClientParams:
        params = tuple(params)
        client_binding = True
    if obs.has_wrappers or use_cursor or type(params) is _PgCursorParams:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            rust_fn, c_state, c_lock = _make_aatomic_sync_runner(
                target.tx_state.query_tx,
                "exec_write_returning_async",
                lambda s, p: (s, p, coercions_b),
            )
        elif target.kind == "rust_session":
            rust_fn = lambda s, p: target.rust_session.exec_write_returning(s, p, coercions_b)
            c_state, c_lock = None, None
        else:
            rust_fn = lambda s, p: async_wire_exec_write_returning(
                target.dsn, s, p, coercions_b, target.prepare_threshold
            )
            c_state, c_lock = None, None
        if client_binding:
            execute = rust_fn
            rust_fn = lambda s, p: execute(*_bind_async_pg_query(s, p))
        status, res = await _run_async_wrapped_exec(
            target,
            sql_str,
            params,
            None if use_cursor else rust_fn,
            fetch_mode="write_returning_all",
            rowcount_fn=len,
            cancel_state=c_state,
            cancel_lock=c_lock,
            mark_rollback=mark_rollback,
        )
        if status == "wire":
            target.wire_execs += 1
            return res
        if status == "short_circuit":
            target.last_short_circuited = True
            return []
        if status == "cursor":
            _convert_cursor_json(res, coercions_b)
            return res
        return None

    async def _raw(sql_str: str, params: tuple[Any, ...]) -> list[Any] | None:
        if client_binding:
            sql_str, params = _bind_async_pg_query(sql_str, params)
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                return await _await_tx_op(
                    target.tx_state.query_tx,
                    "exec_write_returning_async",
                    sql_str,
                    params,
                    coercions_b,
                )
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                return await _run_session_write(
                    target, executor,
                    target.rust_session.exec_write_returning,
                    sql_str,
                    params,
                    coercions_b,
                )
        with target.conn.wrap_database_errors:
            return await loop.run_in_executor(
                executor,
                async_wire_exec_write_returning,
                target.dsn,
                sql_str,
                params,
                coercions_b,
                target.prepare_threshold,
            )

    res = (
        await _run_async_debug_only(target, sql_str, params, _raw(sql_str, params))
        if obs.queries_logged
        else await _raw(sql_str, params)
    )
    if res is not None:
        target.wire_execs += 1
    return res


_ApplyInsertGroup = Callable[[bool, list[tuple[int, Any]]], None]
_InsertGroups = tuple[int, _ApplyInsertGroup]


async def _exec_write_batch_sequential(
    exec_target: _AsyncExecTarget,
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]],
    insert_groups: _InsertGroups | None,
    *,
    client_binding: bool = False,
) -> list[tuple[int, Any]] | None:
    if insert_groups is not None:
        end, apply_group = insert_groups
        results = []
        for with_pk, batch in ((True, statements[:end]), (False, statements[end:])):
            part = await _target_exec_write_batch(
                exec_target, batch, False, client_binding=client_binding, mark_rollback=False
            )
            if part is None:
                return None
            apply_group(with_pk, part)
            results.extend(part)
        return results

    out: list[tuple[int, Any]] = []
    for stmt_sql, stmt_params, coercions_list in statements:
        if coercions_list is None:
            w_res = await _target_exec_write(
                exec_target, stmt_sql, stmt_params,
                client_binding=client_binding, mark_rollback=False,
            )
            if w_res is None:
                return None
            out.append(w_res)
        else:
            r_rows = await _target_exec_write_returning(
                exec_target, stmt_sql, stmt_params, bytes(coercions_list),
                client_binding=client_binding, mark_rollback=False,
            )
            if r_rows is None:
                return None
            out.append((len(r_rows), r_rows))
    return out


@_serialize_transaction_write
async def _target_exec_write_batch(
    target: _AsyncExecTarget,
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]],
    atomic: bool,
    *,
    insert_groups: _InsertGroups | None = None,
    client_binding: bool = False,
    mark_rollback: bool = True,
) -> list[tuple[int, Any]] | None:
    target.last_short_circuited = False
    if client_binding:
        assert target.in_transaction
        return await _exec_write_batch_sequential(target, statements, insert_groups, client_binding=True)
    obs = target.obs
    if not obs.has_wrappers and any(type(p) is _PgClientParams for _, p, _ in statements):
        statements = [
            (*_bind_async_pg_query(sql, p), cols) if type(p) is _PgClientParams else (sql, p, cols)
            for sql, p, cols in statements
        ]
    needs_cursor = any(type(p) is _PgCursorParams for _, p, _ in statements)
    if insert_groups is not None or not obs.is_plain_fast_path or needs_cursor:
        if not obs.has_wrappers and not needs_cursor and len(statements) == 1:
            stmt_sql, stmt_params, _ = statements[0]

            async def _raw_single() -> list[tuple[int, Any]] | None:
                if target.kind == "aatomic":
                    assert target.tx_state is not None
                    with target.conn.wrap_database_errors:
                        return await _await_tx_op(
                            target.tx_state.query_tx, "exec_write_batch_async", statements
                        )
                loop = asyncio.get_running_loop()
                executor = _get_async_executor()
                if target.kind == "rust_session":
                    with target.conn.wrap_database_errors:
                        return await _run_session_write(
                            target, executor, target.rust_session.exec_write_batch, statements
                        )
                with target.conn.wrap_database_errors:
                    return await loop.run_in_executor(
                        executor,
                        async_wire_exec_write_batch,
                        target.dsn,
                        statements,
                        atomic,
                        target.prepare_threshold,
                    )

            res = await _run_async_debug_only(target, stmt_sql, stmt_params, _raw_single())
            if res is not None:
                target.wire_execs += 1
            return res

        if atomic and target.kind == "pool":
            iso_sql = _resolve_pg_isolation_level_sql(target.conn.settings_dict)
            begin_sql = f"BEGIN ISOLATION LEVEL {iso_sql}" if iso_sql else "BEGIN"
            b_start = time.monotonic() if obs.queries_logged else 0.0
            try:
                with target.conn.wrap_database_errors:
                    tx = await _tx_begin(target.dsn, iso_sql, target.prepare_threshold)
            finally:
                if obs.queries_logged:
                    _record_async_debug_query(
                        obs.obs_conn, obs.log_conns, begin_sql, None, time.monotonic() - b_start
                    )
            tx_state = _AsyncTxState(
                db_alias=target.conn.alias,
                dsn=target.dsn,
                conn=target.conn,
                prepare_threshold=target.prepare_threshold,
                tx=tx,
                vendor="postgresql",
            )
            tx_target = _AsyncExecTarget(
                kind="aatomic",
                dsn=target.dsn,
                conn=target.conn,
                prepare_threshold=target.prepare_threshold,
                obs=obs,
                tx_state=tx_state,
                in_transaction=True,
            )
            try:
                out = await _exec_write_batch_sequential(tx_target, statements, insert_groups)
            except BaseException:
                r_start = time.monotonic() if obs.queries_logged else 0.0
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                        if obs.queries_logged:
                            _record_async_debug_query(
                                obs.obs_conn,
                                obs.log_conns,
                                "ROLLBACK",
                                None,
                                time.monotonic() - r_start,
                            )
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                raise
            if out is None:
                r_start = time.monotonic() if obs.queries_logged else 0.0
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                        if obs.queries_logged:
                            _record_async_debug_query(
                                obs.obs_conn,
                                obs.log_conns,
                                "ROLLBACK",
                                None,
                                time.monotonic() - r_start,
                            )
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                return None
            c_start = time.monotonic() if obs.queries_logged else 0.0
            try:
                with target.conn.wrap_database_errors:
                    await _await_tx_op(tx, "commit_async")
                if obs.queries_logged:
                    _record_async_debug_query(
                        obs.obs_conn, obs.log_conns, "COMMIT", None, time.monotonic() - c_start
                    )
            except BaseException:
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                raise
            target.wire_execs += tx_target.wire_execs
            target.last_short_circuited = tx_target.last_short_circuited
            return out

        return await _exec_write_batch_sequential(target, statements, insert_groups)

    if target.kind == "aatomic":
        assert target.tx_state is not None
        with target.conn.wrap_database_errors:
            res = await _await_tx_op(
                target.tx_state.query_tx,
                "exec_write_batch_async",
                statements,
            )
    else:
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                res = await _run_session_write(
                    target, executor,
                    target.rust_session.exec_write_batch,
                    statements,
                )
        else:
            with target.conn.wrap_database_errors:
                res = await loop.run_in_executor(
                    executor,
                    async_wire_exec_write_batch,
                    target.dsn,
                    statements,
                    atomic,
                    target.prepare_threshold,
                )
    if res is not None:
        target.wire_execs += 1
    return res


async def _target_exec_select_for_update_and_write(
    target: _AsyncExecTarget,
    select_sql: str,
    select_params: tuple[Any, ...],
    pk_col_idx: int | tuple[int, ...],
    update_sql: str | None,
    update_params_prefix: tuple[Any, ...] | None,
    model_cls: Any,
    db_alias: str,
    attnames: tuple[str, ...],
    coercions_b: bytes,
    use_inline: bool,
    returning_coercions: bytes | None,
    locked_rows: list[Any] | None = None,
) -> tuple[list[Any], int, list[Any] | None] | None:
    target.last_short_circuited = False
    obs = target.obs
    if (
        locked_rows is not None
        or returning_coercions is not None
        or not obs.is_plain_fast_path
        or _PG_CURSOR_COLUMN in coercions_b
        or type(select_params) in (_PgClientParams, _PgCursorParams)
        or type(update_params_prefix) is _PgCursorParams
    ):

        async def _run_on_tx(exec_target: _AsyncExecTarget) -> tuple[list[Any], int, list[Any] | None] | None:
            rows = locked_rows
            if rows is None:
                rows = await _target_exec_models(
                    exec_target,
                    select_sql,
                    select_params,
                    model_cls,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
                if rows is None:
                    return None
            affected = 0
            returned = None
            if len(rows) == 1 and update_sql is not None and update_params_prefix is not None:
                data = rows[0].__dict__
                key_values = (
                    (data[attnames[pk_col_idx]],)
                    if isinstance(pk_col_idx, int)
                    else tuple(data[attnames[idx]] for idx in pk_col_idx)
                )
                resolved_pk = _resolve_wire_params(key_values, exec_target.conn)
                if resolved_pk is None:
                    return None
                params = update_params_prefix + resolved_pk
                if type(update_params_prefix) is _PgCursorParams:
                    params = _PgCursorParams(params)
                if returning_coercions is not None:
                    returned = await _target_exec_write_returning(
                        exec_target, update_sql, params, returning_coercions
                    )
                    if returned is None:
                        return None
                    affected = len(returned)
                else:
                    upd_res = await _target_exec_write(exec_target, update_sql, params, False)
                    if upd_res is None:
                        return None
                    affected = max(int(upd_res[0] or 0), 0)
            return rows, affected, returned

        if target.kind == "pool":
            iso_sql = _resolve_pg_isolation_level_sql(target.conn.settings_dict)
            begin_sql = f"BEGIN ISOLATION LEVEL {iso_sql}" if iso_sql else "BEGIN"
            b_start = time.monotonic() if obs.queries_logged else 0.0
            try:
                with target.conn.wrap_database_errors:
                    tx = await _tx_begin(target.dsn, iso_sql, target.prepare_threshold)
            finally:
                if obs.queries_logged:
                    _record_async_debug_query(
                        obs.obs_conn, obs.log_conns, begin_sql, None, time.monotonic() - b_start
                    )
            tx_state = _AsyncTxState(
                db_alias=db_alias,
                dsn=target.dsn,
                conn=target.conn,
                prepare_threshold=target.prepare_threshold,
                tx=tx,
                vendor="postgresql",
            )
            tx_target = _AsyncExecTarget(
                kind="aatomic",
                dsn=target.dsn,
                conn=target.conn,
                prepare_threshold=target.prepare_threshold,
                obs=obs,
                tx_state=tx_state,
                in_transaction=True,
            )
            try:
                res = await _run_on_tx(tx_target)
            except BaseException:
                r_start = time.monotonic() if obs.queries_logged else 0.0
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                        if obs.queries_logged:
                            _record_async_debug_query(
                                obs.obs_conn,
                                obs.log_conns,
                                "ROLLBACK",
                                None,
                                time.monotonic() - r_start,
                            )
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                raise
            if res is None:
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                return None
            c_start = time.monotonic() if obs.queries_logged else 0.0
            try:
                with target.conn.wrap_database_errors:
                    await _await_tx_op(tx, "commit_async")
                if obs.queries_logged:
                    _record_async_debug_query(
                        obs.obs_conn, obs.log_conns, "COMMIT", None, time.monotonic() - c_start
                    )
            except BaseException:
                try:
                    if not tx.is_closed:
                        await _await_tx_op(tx, "rollback_async")
                finally:
                    if not tx.is_closed:
                        tx.discard_sync()
                raise
            target.wire_execs += tx_target.wire_execs
            target.last_short_circuited = tx_target.last_short_circuited
            return res

        return await _run_on_tx(target)

    if target.kind == "aatomic":
        assert target.tx_state is not None
        with target.conn.wrap_database_errors:
            res = await _await_tx_op(
                target.tx_state.query_tx,
                "exec_select_for_update_and_write_async",
                select_sql,
                select_params,
                pk_col_idx,
                update_sql,
                update_params_prefix,
                model_cls,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
            )
    else:
        loop = asyncio.get_running_loop()
        executor = _get_async_executor()
        if target.kind == "rust_session":
            with target.conn.wrap_database_errors:
                res = await _run_session_write(
                    target, executor,
                    target.rust_session.exec_select_for_update_and_write,
                    select_sql,
                    select_params,
                    pk_col_idx,
                    update_sql,
                    update_params_prefix,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        else:
            with target.conn.wrap_database_errors:
                res = await loop.run_in_executor(
                    executor,
                    async_wire_exec_select_for_update_and_write,
                    target.dsn,
                    select_sql,
                    select_params,
                    pk_col_idx,
                    update_sql,
                    update_params_prefix,
                    model_cls,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                    target.prepare_threshold,
                )
    if res is not None:
        target.wire_execs += 1
        return res[0], res[1], None
    return None


async def _create_async_savepoint(state: _AsyncTxState, sid: str) -> None:
    opening = asyncio.ensure_future(
        _await_tx_op(state.query_tx, "savepoint_async", sid, state.pending_savepoint_release)
    )
    try:
        await _await_shielded(opening)
    except asyncio.CancelledError:
        if _tx_op_succeeded(opening):
            state.pending_savepoint_release = sid
        raise
    state.pending_savepoint_release = None


async def _target_savepoint(target: _AsyncExecTarget, sid: str) -> None:
    obs = target.obs
    start = time.monotonic() if obs.queries_logged else 0.0
    try:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                await _create_async_savepoint(target.tx_state, sid)
        elif target.kind == "rust_session":
            loop = asyncio.get_running_loop()
            with target.conn.wrap_database_errors:
                await loop.run_in_executor(
                    _get_async_executor(), target.rust_session.queue_savepoint, sid
                )
    finally:
        if obs.queries_logged and target.kind in ("aatomic", "rust_session"):
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                target.conn.ops.savepoint_create_sql(sid),
                None,
                time.monotonic() - start,
            )


async def _target_release_savepoint(target: _AsyncExecTarget, sid: str) -> None:
    obs = target.obs
    start = time.monotonic() if obs.queries_logged else 0.0
    try:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                if obs.is_plain_fast_path:
                    target.tx_state.pending_savepoint_release = sid
                else:
                    await _await_tx_op(target.tx_state.tx, "release_savepoint_async", sid)
        elif target.kind == "rust_session":
            loop = asyncio.get_running_loop()
            with target.conn.wrap_database_errors:
                await loop.run_in_executor(
                    _get_async_executor(), target.rust_session.queue_savepoint_commit, sid
                )
    finally:
        if obs.queries_logged and target.kind in ("aatomic", "rust_session"):
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                target.conn.ops.savepoint_commit_sql(sid),
                None,
                time.monotonic() - start,
            )


async def _target_rollback_and_release_savepoint(target: _AsyncExecTarget, sid: str) -> None:
    obs = target.obs
    start = time.monotonic() if obs.queries_logged else 0.0
    try:
        if target.kind == "aatomic":
            assert target.tx_state is not None
            with target.conn.wrap_database_errors:
                await _await_tx_op(target.tx_state.tx, "rollback_to_savepoint_async", sid, True)
        elif target.kind == "rust_session":
            loop = asyncio.get_running_loop()
            executor = _get_async_executor()
            with target.conn.wrap_database_errors:
                await loop.run_in_executor(
                    executor, target.rust_session.exec_savepoint_rollback, sid
                )
                await loop.run_in_executor(
                    executor, target.rust_session.queue_savepoint_commit, sid
                )
    finally:
        if obs.queries_logged and target.kind in ("aatomic", "rust_session"):
            dur = time.monotonic() - start
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                target.conn.ops.savepoint_rollback_sql(sid),
                None,
                dur,
            )
            _record_async_debug_query(
                obs.obs_conn,
                obs.log_conns,
                target.conn.ops.savepoint_commit_sql(sid),
                None,
                0.0,
            )


def _resolve_async_for_update(
    for_update: tuple[bool, bool, tuple[str, ...], bool] | None,
    target: _AsyncExecTarget,
    iterable_cls: Any,
    plan: Any,
    select_related_keys: tuple[str, ...],
    *,
    schema: ModelNativeSchema | None = None,
    select_items: tuple[tuple[str, Any], ...] = (),
    for_exists: bool = False,
) -> tuple[bool, tuple[bool, bool, bool, list[str | None]] | None, str | None]:
    if for_update is None:
        return True, None, None
    conn = target.conn
    if not conn.features.has_select_for_update:
        return True, None, None
    if not target.in_transaction:
        return False, None, "select_for_update"
    if conn.features.for_update_after_from:
        return False, None, "select_for_update"
    if (plan.is_sliced() or for_exists) and not conn.features.supports_select_for_update_with_limit:
        raise NotSupportedError(
            "LIMIT/OFFSET is not supported with select_for_update on this database backend."
        )
    if plan.has_group_by() or plan.is_distinct() or plan.has_distinct_on():
        return False, None, "select_for_update"
    nowait, skip_locked, of, no_key = for_update
    if nowait and not conn.features.has_select_for_update_nowait:
        raise NotSupportedError("NOWAIT is not supported on this database backend.")
    if skip_locked and not conn.features.has_select_for_update_skip_locked:
        raise NotSupportedError("SKIP LOCKED is not supported on this database backend.")
    if of and not conn.features.has_select_for_update_of:
        raise NotSupportedError("FOR UPDATE OF is not supported on this database backend.")
    if no_key and not conn.features.has_select_for_no_key_update:
        raise NotSupportedError("FOR NO KEY UPDATE is not supported on this database backend.")
    of_join_keys: list[str | None] = []
    if of:
        if for_exists:
            return True, (nowait, skip_locked, no_key, of_join_keys), None
        if iterable_cls is ModelIterable:
            sr_set = set(select_related_keys)
            for name in of:
                if name == "self":
                    of_join_keys.append(None)
                elif name in sr_set:
                    of_join_keys.append(name)
                else:
                    return False, None, "select_for_update"
        elif iterable_cls in (
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            if schema is None or schema.is_mti:
                return False, None, "select_for_update"
            has_any_col = any(kind == "col" for kind, _ in select_items)
            if has_any_col:
                invalid_names = [name for name in of if name != "self"]
                if invalid_names:
                    raise FieldError(
                        "Invalid field name(s) given in select_for_update(of=(...)): %s. "
                        "Only relational fields followed in the query are allowed. "
                        "Choices are: self."
                        % ", ".join(invalid_names)
                    )
                has_self_col = any(
                    kind == "col" and payload[0] is None for kind, payload in select_items
                )
                if has_self_col:
                    of_join_keys.extend(None for _ in of)
        else:
            return False, None, "select_for_update"
    return True, (nowait, skip_locked, no_key, of_join_keys), None


async def _ensure_async_pg_version(
    target: _AsyncExecTarget, *, compiler_connection: Any = None
) -> None:
    conn = target.conn if compiler_connection is None else compiler_connection
    if conn.vendor != "postgresql":
        return
    if "pg_version" in conn.__dict__:
        return
    feats_dict = getattr(conn.features, "__dict__", {})
    if (
        compiler_connection is None
        and "is_postgresql_18" in feats_dict
        and "supports_uuid7_function" in feats_dict
        and "supports_uuid7_function_shift" in feats_dict
    ):
        return
    if target.kind == "rust_session" and target.rust_session is not None:
        ver_int = int(target.rust_session.server_version)
        conn.__dict__["pg_version"] = ver_int
        return
    if target.dsn:
        cached = _ASYNC_PG_VERSION_CACHE.get(target.dsn)
        if cached is not None:
            conn.__dict__["pg_version"] = cached
            return
    ver = await _target_exec_count_raw(
        target,
        "SELECT current_setting('server_version_num')::bigint",
        (),
    )
    if ver is not None:
        ver_int = int(ver)
        if target.dsn:
            _ASYNC_PG_VERSION_CACHE[target.dsn] = ver_int
        conn.__dict__["pg_version"] = ver_int


_VERSION_INDEPENDENT_FUNCTIONS = FUNCTION_RAW_SQL | FUNCTION_VOLATILE


async def _validate_async_function_features(flags: int, target: _AsyncExecTarget) -> bool:
    if not flags & ~_VERSION_INDEPENDENT_FUNCTIONS:
        return False
    await _ensure_async_pg_version(target)
    return validate_function_features(flags, target.conn)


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


def _inspect_conn_for_async_route(conn: Any) -> tuple[str | None, Any | None, Any | None]:
    if getattr(conn, "needs_rollback", False):
        return "needs_rollback", None, None

    if getattr(conn, "closed_in_transaction", False):
        return "closed_in_transaction", None, None

    if _has_cursor_override(conn, getattr(conn, "__dict__", {})):
        return "cursor_method_overridden", None, None

    if conn.vendor == "postgresql" and pg_requires_cursor(conn):
        return "pg_custom_factory", None, None

    if is_debug_or_logged(conn) and _is_make_debug_cursor_overridden(conn):
        return "debug_cursor_overridden", None, None

    if conn.connection is not None:
        autocommit = bool(conn.autocommit)
    else:
        autocommit = bool(conn.settings_dict.get("AUTOCOMMIT", True))

    if conn.in_atomic_block or not autocommit or _has_database_transaction(conn):
        session = getattr(conn, "_stochelo_rust_session", None)
        if session is not None and not session.is_closed():
            return None, conn, session
        if conn.in_atomic_block:
            return "in_atomic_block", None, None
        if not autocommit:
            return "autocommit_disabled", None, None
        return "active_transaction", None, None

    return None, conn, None


def _inspect_sync_connection_detail(db_alias: str) -> tuple[str | None, Any | None, Any | None]:
    sync_storage = getattr(connections._connections, "_storage", None)
    if sync_storage is None:
        return None, None, None
    sync_conn = getattr(sync_storage, db_alias, None)
    if sync_conn is None:
        return None, None, None
    return _inspect_conn_for_async_route(sync_conn)


def _active_sync_worker(worker: Any) -> Any | None:
    if isinstance(worker, ThreadPoolExecutor):
        threads = worker._threads
        if threading.current_thread() in threads or not any(t.is_alive() for t in threads):
            return None
    return worker


def _get_active_current_thread_executor() -> Any | None:
    cur_exec = getattr(AsyncToSync.executors, "current", None)
    if cur_exec is None:
        context = SyncToAsync.thread_sensitive_context.get(None)
        if context is not None:
            if getattr(context, "_exited", False):
                raise RuntimeError(
                    "ThreadSensitiveContext has exited. Tasks created inside a context "
                    "with an executor must finish before it exits."
                )
            return _active_sync_worker(SyncToAsync.context_to_thread_executor.get(context))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        cur_exec = AsyncToSync.loop_thread_executors.get(loop)
    if cur_exec is None:
        if SyncToAsync.deadlock_context.get(False):
            return None
        return _active_sync_worker(SyncToAsync.single_thread_executor)
    if getattr(cur_exec, "_work_thread", None) is threading.current_thread():
        return None
    if getattr(cur_exec, "_broken", False) and getattr(cur_exec, "_old_executor", None) is None:
        return None
    return cur_exec


async def _resolve_async_pg_target_for_db(
    db_alias: str,
    sub_dbs: Any = (),
) -> tuple[_AsyncExecTarget | None, str | None]:
    active_tx = _get_active_async_tx(db_alias)
    if active_tx is not None and active_tx.vendor != "postgresql":
        return None, "non_postgres_vendor"
    if active_tx is not None and active_tx.tx is not None:
        if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
            return None, "cross_db_subquery"
        related_write = active_tx.related_writer is asyncio.current_task()
        if not related_write:
            await _wait_for_transaction_write(active_tx.write_lock, db_alias)
        if active_tx.tx.is_closed:
            raise TransactionManagementError("Cannot execute queries on a closed async transaction.")
        obs, obs_err = _get_tx_obs_context(active_tx)
        if obs_err is not None or obs is None:
            return None, obs_err or "guard_rejected"
        return (
            _AsyncExecTarget(
                kind="aatomic",
                dsn=active_tx.dsn,
                conn=active_tx.conn,
                prepare_threshold=active_tx.prepare_threshold,
                obs=obs,
                tx_state=active_tx,
                write_lock=None if related_write else active_tx.write_lock,
                in_transaction=True,
            ),
            None,
        )

    if not is_direct_driver_enabled():
        return None, "direct_driver_disabled"

    if _shadow._SHADOW_ENABLED:
        return None, "shadow_mode_enabled"

    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return None, "cross_db_subquery"

    conn = connections[db_alias]
    if not is_supported_native_vendor(conn) or conn.vendor != "postgresql":
        return None, "non_postgres_vendor"

    blocker, tx_conn, rust_session = _inspect_conn_for_async_route(conn)
    if blocker is not None:
        return None, blocker

    same_conn: Any = None
    parent_conn: Any = None
    if rust_session is None:
        same_blocker, same_conn, same_session = _inspect_sync_connection_detail(db_alias)
        if same_blocker is not None:
            return None, same_blocker
        if same_session is not None:
            tx_conn, rust_session = same_conn, same_session

    cur_exec = _get_active_current_thread_executor()
    if rust_session is None and cur_exec is not None:
        loop = asyncio.get_running_loop()
        try:
            parent_blocker, parent_conn, parent_session = await loop.run_in_executor(
                cur_exec, _inspect_sync_connection_detail, db_alias
            )
        except RuntimeError:
            return None, "sync_executor_unavailable"
        if parent_blocker is not None:
            return None, parent_blocker
        if parent_session is not None:
            tx_conn, rust_session = parent_conn, parent_session

    if active_tx is not None and (rust_session is None or tx_conn is not active_tx.sync_connection):
        return None, "in_atomic_block"

    if rust_session is not None and tx_conn is not None:
        write_lock = (
            active_tx.write_lock
            if active_tx is not None
            else _get_sync_aatomic_lock(
                asyncio.get_running_loop(), db_alias, _worker_identity() if tx_conn is parent_conn else tx_conn
            )
        )
        await _wait_for_transaction_write(write_lock, db_alias)
        if active_tx is not None:
            _get_active_async_tx(db_alias)
        obs, obs_err = _build_async_obs_context(
            tx_conn, (conn,), prefer_sync_outer=True
        )
        if obs_err is not None or obs is None:
            return None, obs_err or "guard_rejected"
        if (
            obs.queries_logged
            and not getattr(tx_conn, "needs_rollback", False)
            and getattr(rust_session, "pending_savepoint_count", 0)
        ):
            loop = asyncio.get_running_loop()
            with tx_conn.wrap_database_errors:
                await loop.run_in_executor(
                    _get_async_executor(), rust_session.flush_pending_control
                )
        return (
            _AsyncExecTarget(
                kind="rust_session",
                dsn="",
                conn=tx_conn,
                prepare_threshold=None,
                obs=obs,
                rust_session=rust_session,
                write_lock=write_lock,
                in_transaction=True,
            ),
            None,
        )

    if parent_conn is not None:
        obs, obs_err = _build_async_obs_context(
            parent_conn, (conn,), prefer_sync_outer=True
        )
    else:
        obs, obs_err = _build_async_obs_context(
            conn, (same_conn,) if same_conn is not None else (), prefer_sync_outer=False
        )
    if obs_err is not None or obs is None:
        return None, obs_err or "guard_rejected"

    dsn, err = resolve_pg_pool_dsn(conn)
    if err is not None or dsn is None:
        return None, err or "dsn_unavailable"

    prepare_threshold, pt_err = resolve_pg_prepare_threshold(conn.settings_dict)
    if pt_err is not None:
        return None, pt_err

    return (
        _AsyncExecTarget(
            kind="pool",
            dsn=dsn,
            conn=conn,
            prepare_threshold=prepare_threshold,
            obs=obs,
            in_transaction=False,
        ),
        None,
    )


async def _resolve_async_pg_target(
    qs: QuerySet,
) -> tuple[_AsyncExecTarget | None, str | None]:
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


def _has_sync_pg_session(alias: str) -> bool:
    _, conn, session = _inspect_sync_connection_detail(alias)
    return session is not None and conn.vendor == "postgresql"


def _prepare_async_queryset(
    qs: QuerySet, method: str, *, for_write: bool = False
) -> QuerySet:
    _flush_async_deferred_filter(qs)
    plan = getattr(qs, "_native_plan", None)
    if plan is not None:
        reason = None
        if (
            not for_write and not qs._native_order_explicit and qs._native_schema is not None
            and qs._native_schema.has_unsupported_default_ordering
        ):
            if plan.has_group_by() or plan.has_qualify():
                reason = "grouped_default_ordering"
            elif has_set_returning_default(qs):
                reason = "has_annotations_or_expressions"
        if qs._native_raw_sqls or qs._native_order_raw_sqls:
            from stochelo.patch import _references_joined_table

            if _references_joined_table(qs):
                reason = "has_joins_or_relations"
        lock = qs._native_for_update
        if not for_write and lock is not None and (
            _ACTIVE_ASYNC_TX.get() or _has_sync_pg_session(qs.db)
        ):
            from stochelo.patch import _needs_inherited_lock_compiler

            if (
                plan.has_group_by()
                or plan.is_distinct()
                or any(name != "self" and name not in qs._native_select_related for name in lock[2])
                or _needs_inherited_lock_compiler(qs, for_exists=method in ("exists", "contains"))
            ):
                reason = "select_for_update"
        if reason is not None:
            from stochelo.patch import _materialize_django_query

            clone = qs._clone()
            if for_write:
                clone._for_write = True
            _materialize_django_query(clone, reason)
            return clone
        return qs
    if (
        getattr(qs, "_query", None) is None
        or not _is_async_wire_active()
        or not _has_standard_qs_methods(qs, (method, "_clone"))
    ):
        return qs
    alias = qs._db or (router.db_for_write(qs.model, **qs._hints) if for_write else qs.db)
    tx = _get_active_async_tx(alias)
    if tx is None:
        if not _has_sync_pg_session(alias):
            return qs
    elif tx.vendor != "postgresql":
        return qs

    from stochelo.patch import (
        _should_bypass_for_write,
        _should_bypass_unprobed_read,
        _try_recover_clean_clone,
        is_installed,
    )

    bypass = _should_bypass_for_write if for_write else _should_bypass_unprobed_read
    if not is_installed() or bypass():
        return qs
    recovered = _try_recover_clean_clone(qs, allow_cached=True)
    if recovered is None:
        return qs
    if for_write:
        recovered._db = alias
        recovered._for_write = True
    return recovered


async def _prepare_async_model_select_spec(
    *,
    model: type[models.Model],
    db_alias: str,
    plan: Any,
    schema: ModelNativeSchema,
    joins_by_key: dict[str, JoinEdge],
    select_related_keys: tuple[str, ...],
    selected_annotations: dict[str, Any],
    deferred: tuple[frozenset[str], bool],
    order_explicit: bool,
    order_joins: dict[str, JoinEdge] | None,
    group_by_items: tuple[tuple[str, Any], ...],
    select_related_restricted: bool,
    filtered_relations: dict[str, Any] | None,
    target: _AsyncExecTarget,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None = None,
    fetch_mode: Any = None,
    known_related_objects: dict[Any, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    conn = target.conn
    if schema.is_mti and not schema.parent_joins:
        return False, None, "mti_model"

    if not can_hydrate_model_natively(schema):
        return False, None, "custom_model_hydration"

    for jk in select_related_keys:
        edge = joins_by_key.get(jk)
        if edge is None:
            return False, None, "custom_model_hydration"
        t_schema = edge.target_schema
        if (t_schema.is_mti and not t_schema.parent_joins) or not can_hydrate_model_natively(
            t_schema
        ):
            return False, None, "custom_model_hydration"

    is_deferred_active = bool(deferred and deferred[0])
    ok_def, base_specs, rel_specs_by_key = resolve_deferred_projection(
        schema,
        deferred,
        select_related_keys,
        joins_by_key,
        select_related_restricted=select_related_restricted,
        filtered_relations=filtered_relations,
    )
    if not ok_def or base_specs is None or rel_specs_by_key is None:
        return False, None, "deferred_fields"
    if is_deferred_active and known_related_objects and not HAS_FETCH_MODES:
        fields = {spec.field for spec in base_specs}
        for relation in known_related_objects:
            fields.update(relation.local_related_fields)
        base_specs = tuple(spec for spec in schema.concrete_fields if spec.field in fields)

    rel_offsets: list[tuple[str, JoinEdge, int, int | None, tuple[FieldSpec, ...]]] = []
    ann_aliases: tuple[str, ...] = ()

    if selected_annotations or select_related_keys or is_deferred_active:
        model_items: list[tuple[str, Any]] = [
            ("col", (spec.parent_join_key, spec.column)) for spec in base_specs
        ]
        ann_names_list: list[str] = []
        for alias, ann in selected_annotations.items():
            if ann.agg is not None and ann.agg.bit_agg_name is not None:
                validate_bit_agg_features(
                    ann.agg.bit_agg_name, ann.agg.bit_agg_has_default, conn
                )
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
            logical_pjk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
            parent_rel_idx = None if logical_pjk is None else key_to_rel_idx.get(logical_pjk)
            col_start = len(model_items)
            t_specs = rel_specs_by_key[join_key]
            rel_offsets.append((join_key, edge, col_start, parent_rel_idx, t_specs))
            for t_spec in t_specs:
                eff_col_jk = resolve_mti_join_key(join_key, t_spec.parent_join_key)
                model_items.append(("col", (eff_col_jk, t_spec.column)))
                if plan.has_group_by():
                    extra_group_cols.append((eff_col_jk, t_spec.column))
        exec_items = tuple(model_items)
        exec_plan = plan.with_select_items(_to_rust_select_items(exec_items))
        if plan.has_group_by() and (extra_group_cols or is_deferred_active):
            has_expr_gb = any(k == "expr" for k, _ in group_by_items)
            selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
            if is_deferred_active:
                mti_keys = frozenset(s.parent_join_key for s in schema.concrete_fields)
                rel_key_set = (
                    frozenset(
                        jk
                        for jk in joins_by_key
                        if jk in rel_specs_by_key
                        or (
                            joins_by_key[jk].is_mti_parent
                            and logical_parent_join_key(jk, joins_by_key) in rel_specs_by_key
                        )
                    )
                    if rel_specs_by_key
                    else frozenset()
                )
            else:
                mti_keys = frozenset()
                rel_key_set = frozenset()
            if extra_group_cols or has_expr_gb:
                if is_deferred_active:
                    full_group_items: list[tuple[str, Any]] = [
                        ("col", ref) for ref in selected_base
                    ]
                    seen_g_cols = set(selected_base)
                    for k, p in group_by_items:
                        if k == "expr":
                            full_group_items.append((k, p))
                        elif (
                            k == "col"
                            and p[0] not in mti_keys
                            and p[0] not in rel_key_set
                            and p not in seen_g_cols
                        ):
                            seen_g_cols.add(p)
                            full_group_items.append(("col", p))
                else:
                    full_group_items = list(group_by_items)
                    seen_g_cols = {p for k, p in group_by_items if k == "col"}
                for g_col in extra_group_cols:
                    if g_col not in seen_g_cols:
                        seen_g_cols.add(g_col)
                        full_group_items.append(("col", g_col))
                exec_plan = exec_plan.with_group_by_items(
                    _group_by_items_to_rust(full_group_items, joins_by_key)
                )
            else:
                if is_deferred_active:
                    full_group = list(selected_base)
                    for k, p in group_by_items:
                        if (
                            k == "col"
                            and p[0] not in mti_keys
                            and p[0] not in rel_key_set
                            and p not in full_group
                        ):
                            full_group.append(p)
                else:
                    full_group = [
                        p for k, p in group_by_items if k == "col"
                    ] or list(selected_base)
                for g_col in extra_group_cols:
                    if g_col not in full_group:
                        full_group.append(g_col)
                exec_plan = exec_plan.with_group_by(full_group)
    else:
        exec_items = schema.default_select_items if schema.is_mti else ()
        exec_plan = plan

    exec_plan, joins_by_key = attach_default_ordering_joins(
        exec_plan,
        schema,
        joins_by_key,
        order_explicit,
        order_joins,
    )
    if for_update_args is not None:
        fu_nowait, fu_skip, fu_nokey, fu_of = for_update_args
        exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)
    function_flags = exec_plan.function_flags()
    if function_flags and await _validate_async_function_features(function_flags, target):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
    is_empty, sql_str, params = exec_plan.compile_select("postgresql")
    if is_empty:
        return True, {"is_empty": True}, None

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None, "non_primitive_or_converter"

    if not exec_items and not ann_aliases and not rel_offsets and not is_deferred_active:
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, allow_cursor=True
        )
        if not eligible:
            return False, None, "non_primitive_or_converter"
        return (
            True,
            {
                "is_empty": False,
                "mode": "models",
                "sql": sql_str,
                "params": resolved_params,
                "model": model,
                "db_alias": db_alias,
                "base_attnames": schema.attnames,
                "coercions_b": coercions_b,
                "use_inline": use_inline,
                "converters": custom_converters,
                "conn": conn if custom_converters else None,
                "fetch_mode": fetch_mode,
            },
            None,
        )

    base_field_attnames = (
        tuple(s.attname for s in base_specs) if is_deferred_active else schema.attnames
    )
    return _projected_model_select_spec(
        model, db_alias, schema, conn, sql_str, resolved_params, exec_items, joins_by_key,
        base_field_attnames + ann_aliases, rel_offsets, fetch_mode,
    )


def _projected_model_select_spec(
    model: type[Model],
    db_alias: str,
    schema: ModelNativeSchema,
    conn: Any,
    sql_str: str,
    resolved_params: tuple[Any, ...],
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    base_attnames: tuple[str, ...],
    rel_offsets: list[tuple[str, JoinEdge, int, int | None, tuple[Any, ...]]],
    fetch_mode: Any,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
        schema, exec_items, joins_by_key, conn, allow_cursor=True
    )
    if not v_eligible:
        return False, None, "non_primitive_or_converter"

    base_use_inline = not any(
        hasattr(getattr(model, att, None), "__set__") for att in base_attnames
    )

    if rel_offsets:
        base_len = len(base_attnames)
        base_coercions_b = coercions_b[:base_len]
        rel_payload = []
        rel_conv_specs: list[tuple[str, tuple[str, ...], int, int, int | None]] = []
        rel_payload_hydrate: list[Any] = []
        for _join_key, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
            target_schema = edge.target_schema
            if t_specs is target_schema.concrete_fields:
                t_attnames = target_schema.attnames
                t_len = len(target_schema.columns)
                t_pk_idx = target_schema.pk_index
            else:
                t_attnames = tuple(s.attname for s in t_specs)
                t_len = len(t_specs)
                t_pk_idx = next(
                    i
                    for i, s in enumerate(t_specs)
                    if s.attname == target_schema.pk_spec.attname
                )
            t_coercions_b = coercions_b[col_start : col_start + t_len]
            t_use_inline = not any(
                hasattr(getattr(target_schema.model, att, None), "__set__")
                for att in t_attnames
            )
            rel_payload.append(
                (
                    edge.cache_name,
                    target_schema.model,
                    t_attnames,
                    t_coercions_b,
                    col_start,
                    col_start + t_pk_idx,
                    edge.reverse_cache_name,
                    parent_rel_idx,
                    t_use_inline,
                )
            )
            if custom_converters:
                rel_conv_specs.append(
                    (edge.cache_name, t_attnames, col_start, col_start + t_pk_idx, parent_rel_idx)
                )
                rel_payload_hydrate.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        t_attnames,
                        [False] * t_len,
                        col_start,
                        col_start + t_pk_idx,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
        rel_chain = tuple((edge.cache_name, parent_rel_idx) for _jk, edge, _cs, parent_rel_idx, _ts in rel_offsets)
        if custom_converters:
            ok_inplace, base_mapped, rel_mapped = _build_rel_attr_converter_plan(
                base_attnames, rel_conv_specs, custom_converters
            )
            if not ok_inplace:
                return (
                    True,
                    {
                        "is_empty": False,
                        "mode": "rows_with_relations",
                        "sql": sql_str,
                        "params": resolved_params,
                        "model": model,
                        "db_alias": db_alias,
                        "base_attnames": base_attnames,
                        "all_coercions_b": coercions_b,
                        "rel_payload_hydrate": rel_payload_hydrate,
                        "converters": custom_converters,
                        "conn": conn,
                        "fetch_mode": fetch_mode,
                        "rel_chain": rel_chain,
                    },
                    None,
                )
        else:
            base_mapped = ()
            rel_mapped = ()
        return (
            True,
            {
                "is_empty": False,
                "mode": "models_with_relations",
                "sql": sql_str,
                "params": resolved_params,
                "model": model,
                "db_alias": db_alias,
                "base_attnames": base_attnames,
                "base_coercions_b": base_coercions_b,
                "base_use_inline": base_use_inline,
                "rel_payload": rel_payload,
                "base_attr_convs": base_mapped,
                "rel_attr_convs": rel_mapped,
                "conn": conn if custom_converters else None,
                "fetch_mode": fetch_mode,
                "rel_chain": rel_chain,
            },
            None,
        )

    return (
        True,
        {
            "is_empty": False,
            "mode": "models",
            "sql": sql_str,
            "params": resolved_params,
            "model": model,
            "db_alias": db_alias,
            "base_attnames": base_attnames,
            "coercions_b": coercions_b,
            "use_inline": base_use_inline,
            "converters": custom_converters,
            "conn": conn if custom_converters else None,
            "fetch_mode": fetch_mode,
        },
        None,
    )


async def _exec_async_model_select_spec(
    spec: dict[str, Any],
    target: _AsyncExecTarget,
) -> list[Any] | None:
    if spec["is_empty"]:
        return []
    mode = spec["mode"]
    if mode == "compiled_prefetch":
        ok, rows = await _execute_compiled_projection(
            spec["qs"], target, spec["query"], record_execution=False
        )
        return rows if ok else None
    if mode == "models_with_relations":
        result = await _target_exec_models_with_relations(
            target,
            spec["sql"],
            spec["params"],
            spec["model"],
            spec["db_alias"],
            spec["base_attnames"],
            spec["base_coercions_b"],
            spec["base_use_inline"],
            spec["rel_payload"],
        )
        if result is not None and (spec.get("base_attr_convs") or spec.get("rel_attr_convs")):
            _apply_model_and_rel_attr_converters_fast(
                result, spec["base_attr_convs"], spec["rel_attr_convs"], spec["conn"]
            )
        if result:
            apply_fetch_mode_to_models(result, spec.get("fetch_mode"), spec.get("rel_chain"))
        return result
    if mode == "rows_with_relations":
        rows = await _target_exec_values_list(
            target,
            spec["sql"],
            spec["params"],
            spec["all_coercions_b"],
            False,
        )
        if rows is None:
            return None
        if rows and spec.get("converters"):
            rows = _apply_row_converters_fast(rows, spec["converters"], spec["conn"])
        hydrated = hydrate_models_with_relations(
            spec["model"],
            ModelState,
            spec["db_alias"],
            spec["base_attnames"],
            [False] * len(spec["base_attnames"]),
            spec["rel_payload_hydrate"],
            rows,
        )
        if hydrated:
            apply_fetch_mode_to_models(hydrated, spec.get("fetch_mode"), spec.get("rel_chain"))
        return hydrated
    result = await _target_exec_models(
        target,
        spec["sql"],
        spec["params"],
        spec["model"],
        spec["db_alias"],
        spec["base_attnames"],
        spec["coercions_b"],
        spec["use_inline"],
    )
    if result is not None and spec.get("converters"):
        _apply_model_attr_converters_fast(
            result, spec["base_attnames"], spec["converters"], spec["conn"]
        )
    if result:
        apply_fetch_mode_to_models(result, spec.get("fetch_mode"))
    return result


def _inherited_forward_schema(model: type[models.Model], attr: str) -> ModelNativeSchema | None:
    if len(model._meta.parents) < 2:
        return None
    descriptor = getattr(model, attr, None)
    if not isinstance(descriptor, ForwardManyToOneDescriptor):
        return None
    owner = descriptor.field.model
    if owner not in model._meta.all_parents:
        return None
    schema = get_native_schema(owner)
    return schema if schema is not None and attr in schema.forward_fks_by_name else None


def _preflight_async_prefetch_lookups(
    root_model: type[models.Model],
    root_schema: ModelNativeSchema | None,
    lookups: tuple[Any, ...],
    target: _AsyncExecTarget,
) -> tuple[bool, str | None]:
    if sql.Query.add_q is not _ORIG_QUERY_ADD_Q:
        return False, "prefetch_monkeypatched_query"
    if not target.in_transaction and _has_conflicting_or_duplicate_lookups(lookups):
        return False, "prefetch_conflicting_lookups"

    declared_to_attrs: dict[tuple[type[models.Model], str], type[models.Model]] = {}

    for lookup in lookups:
        if isinstance(lookup, Prefetch):
            through = lookup.prefetch_through
            custom_qs = (
                _maybe_recover_prefetch_qs(lookup.queryset)
                if lookup.queryset is not None
                else None
            )
            leaf_to_attr = lookup.to_attr
        elif isinstance(lookup, str):
            through = lookup
            custom_qs = None
            leaf_to_attr = None
        else:
            return False, "prefetch_unsupported_lookup"

        parts = through.split("__")
        cur_model: type[models.Model] = root_model
        cur_schema: ModelNativeSchema | None = root_schema
        for idx, attr_name in enumerate(parts):
            if cur_schema is None:
                cur_schema = _inherited_forward_schema(cur_model, attr_name)
                if cur_schema is None:
                    return False, "prefetch_unsupported_model"
            is_leaf = idx == len(parts) - 1
            cur_to_attr = leaf_to_attr if is_leaf else None
            if cur_to_attr is not None and not target.in_transaction:
                try:
                    cur_model._meta.get_field(cur_to_attr)
                    return False, "prefetch_to_attr_conflict"
                except Exception:
                    pass

            next_model: type[models.Model] | None = None
            fk = cur_schema.forward_fks_by_name.get(attr_name)
            if fk is not None:
                desc = getattr(cur_model, fk.fk_name, None)
                if (
                    not isinstance(desc, ForwardManyToOneDescriptor)
                    or type(desc).get_queryset is not ForwardManyToOneDescriptor.get_queryset
                    or type(desc).get_prefetch_querysets
                    is not ForwardManyToOneDescriptor.get_prefetch_querysets
                ):
                    return False, "prefetch_custom_descriptor"
                next_model = fk.target_model
            else:
                rev = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
                if rev is not None:
                    desc = getattr(cur_model, rev.accessor_name, None)
                    if rev.is_one_to_one:
                        if (
                            not isinstance(desc, ReverseOneToOneDescriptor)
                            or type(desc).get_queryset is not ReverseOneToOneDescriptor.get_queryset
                            or type(desc).get_prefetch_querysets
                            is not ReverseOneToOneDescriptor.get_prefetch_querysets
                        ):
                            return False, "prefetch_custom_descriptor"
                    elif type(desc) is not ReverseManyToOneDescriptor:
                        return False, "prefetch_custom_descriptor"
                    next_model = rev.target_model
                else:
                    m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
                    if m2m is not None:
                        if cur_to_attr is None and m2m.reverse_query_name is None:
                            return False, "prefetch_unsupported_m2m"
                        desc = getattr(cur_model, m2m.accessor_name, None)
                        if type(desc) is not ManyToManyDescriptor:
                            return False, "prefetch_custom_descriptor"
                        through_schema = get_native_schema(m2m.through_model)
                        if through_schema is None or through_schema.is_mti:
                            return False, "prefetch_unsupported_m2m"
                        next_model = m2m.target_model
                    elif not is_leaf and (cur_model, attr_name) in declared_to_attrs:
                        next_model = declared_to_attrs[(cur_model, attr_name)]
                    elif target.in_transaction:
                        break
                    else:
                        return False, "prefetch_unsupported_relation"

            next_schema = get_native_schema(next_model)
            if next_schema is None or (next_schema.is_mti and not next_schema.parent_joins):
                return False, "prefetch_unsupported_model"

            if is_leaf:
                if custom_qs is not None:
                    if (
                        not isinstance(custom_qs, QuerySet)
                        or custom_qs.model is not next_model
                        or custom_qs._iterable_class is not ModelIterable
                        or custom_qs._fields is not None
                        or getattr(custom_qs, "_native_combinator_plan", None) is not None
                    ):
                        return False, "prefetch_unsupported_queryset"
                    c_plan = getattr(custom_qs, "_native_plan", None)
                    if c_plan is None or (
                        (c_plan.is_sliced() or c_plan.has_distinct_on() or c_plan.has_qualify())
                        and not target.in_transaction
                        and not _ACTIVE_ASYNC_TX.get()
                        and not any(_has_sync_transaction(_get_same_thread_sync_conn(db)) for db in connections)
                    ):
                        return False, "prefetch_unsupported_queryset"
                if cur_to_attr is not None:
                    declared_to_attrs[(cur_model, cur_to_attr)] = next_model

            cur_model = next_model
            cur_schema = next_schema

    return True, None


@dataclass
class _AsyncPrefetchCursor:
    through_parts: tuple[str, ...]
    to_parts: tuple[str, ...]
    level: int
    instances: list[Model]
    custom_qs: QuerySet | None
    leaf_to_attr: str | None
    done_prefix: str
    followed_auto: frozenset[tuple[type[Model], str]]
    followed_explicit_qs: tuple[Any, ...] = ()


def _compiled_prefetch_query(
    qs: QuerySet,
    db_alias: str,
    schema: ModelNativeSchema,
    rev: ReverseRelSpec | None,
    required_attname: str,
    instances: list[Model],
    keys: Any,
    clear_ordering: bool,
) -> sql.Query:
    from django.db.models.fields.related_descriptors import _filter_prefetch_queryset
    from stochelo.patch import _build_django_query_from_native

    query = _build_django_query_from_native(qs).chain()
    query.deferred_loading = _augment_deferred_for_required_attname(
        schema, query.deferred_loading, required_attname
    )
    if clear_ordering:
        if query.is_sliced:
            raise TypeError("Cannot filter a query once a slice has been taken.")
        query.add_q(models.Q(**{f"{required_attname}__in": keys}))
        query.clear_ordering()
        return query
    assert rev is not None
    source = QuerySet(model=qs.model, using=db_alias, query=query)
    return _filter_prefetch_queryset(source, rev.target_fk_name, instances).query


def _resolve_async_prefetch_source_qs(
    *,
    kind: str,
    instances: list[Model],
    desc: Any,
    target_schema: ModelNativeSchema,
    db_alias: str,
    custom_qs: QuerySet | None,
    required_attname: str | None,
    allow_compiled: bool,
    for_m2m: bool = False,
    m2m_source_attname: str | None = None,
) -> tuple[bool, QuerySet | None, type[QuerySet], Any, Any, dict[str, JoinEdge], tuple[Any, ...], bool]:
    base_joins: dict[str, JoinEdge] = {}
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=required_attname,
            hints_instance=instances[0],
            for_m2m=for_m2m,
            allow_compiled=allow_compiled,
        ):
            return False, None, QuerySet, None, _OPS_EMPTY, {}, (), False
        return (
            True,
            custom_qs,
            custom_qs.__class__,
            custom_qs._native_plan,
            custom_qs._native_ops,
            dict(getattr(custom_qs, "_native_joins", {})),
            _copy_prefetch_lookups(custom_qs),
            bool(getattr(custom_qs, "_native_order_explicit", False)),
        )

    if kind in ("forward_fk", "reverse_o2o"):
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            base_plan, base_joins = make_initial_plan(target_schema)
            base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
            return True, None, base_qs_cls, base_plan, _OPS_EMPTY, base_joins, (), False
        default_qs = _maybe_recover_prefetch_qs(
            mgr.db_manager(hints={"instance": instances[0]}).all()
        )
        if not _is_compatible_custom_qs(
            default_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=required_attname,
            hints_instance=instances[0],
            for_m2m=False,
        ):
            return False, None, QuerySet, None, _OPS_EMPTY, {}, (), False
        return (
            True,
            default_qs,
            default_qs.__class__,
            default_qs._native_plan,
            default_qs._native_ops,
            dict(getattr(default_qs, "_native_joins", {})),
            _copy_prefetch_lookups(default_qs),
            bool(getattr(default_qs, "_native_order_explicit", False)),
        )

    mgr = target_schema.model._default_manager
    if _is_plain_manager(mgr):
        base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
        base_plan, base_joins = make_initial_plan(target_schema)
        return True, None, base_qs_cls, base_plan, _OPS_EMPTY, base_joins, (), False

    if for_m2m and m2m_source_attname is not None:
        if (
            not instances[0]._is_pk_set()
            or m2m_source_attname not in instances[0].__dict__
            or _get_instance_attr_val(instances[0], m2m_source_attname) is None
        ):
            return False, None, QuerySet, None, _OPS_EMPTY, {}, (), False
    rel_mgr_cls = desc.related_manager_cls
    rel_mgr = rel_mgr_cls(instances[0])
    default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
    default_qs._add_hints(instance=instances[0])
    default_qs = _maybe_recover_prefetch_qs(default_qs)
    if not _is_compatible_custom_qs(
        default_qs,
        target_schema,
        db_alias,
        allow_joins=True,
        allow_select_related=True,
        allow_deferred=True,
        required_attname=required_attname,
        hints_instance=instances[0],
        for_m2m=for_m2m,
    ):
        return False, None, QuerySet, None, _OPS_EMPTY, {}, (), False
    return (
        True,
        default_qs,
        default_qs.__class__,
        default_qs._native_plan,
        default_qs._native_ops,
        dict(getattr(default_qs, "_native_joins", {})),
        _copy_prefetch_lookups(default_qs),
        bool(getattr(default_qs, "_native_order_explicit", False)),
    )


async def _resolve_async_prefetch_target(
    model: type[Model],
    instance: Model,
    custom_qs: QuerySet | None,
    targets: dict[str, _AsyncExecTarget],
) -> _AsyncExecTarget | None:
    alias = (custom_qs._db if custom_qs is not None else None) or router.db_for_read(
        model, instance=instance
    )
    if alias not in targets:
        related, _ = await _resolve_async_pg_target_for_db(alias)
        if related is None:
            _guard_fallback_alias(alias, "prefetch_related")
            return None
        targets[alias] = related
    return targets[alias]


async def _load_async_prefetch_key(
    instances: list[Model], name: str, targets: dict[str, _AsyncExecTarget]
) -> bool:
    pending = [obj for obj in instances if name not in obj.__dict__]
    if not pending:
        return True
    cls = type(pending[0])
    db_alias = pending[0]._state.db
    target = targets.get(db_alias)
    if (
        target is None
        or not any(t.in_transaction for t in targets.values())
        or not is_standard_base_manager(cls)
        or cls.refresh_from_db is not models.Model.refresh_from_db
        or cls.arefresh_from_db is not models.Model.arefresh_from_db
        or not all(obj._is_pk_set() for obj in pending)
    ):
        return False
    if HAS_FETCH_MODES and pending[0]._state.fetch_mode is models.FETCH_RAISE:
        getattr(pending[0], name)
    lookup = (
        cls._base_manager.using(db_alias)
        .filter(pk__in={obj.pk for obj in pending})
        .order_by()
        .values_list("pk", name)
    )
    ok, rows = await _execute_compiled_projection(lookup, target, lookup.query)
    if not ok or rows is None:
        return False
    keys = dict(rows)
    for obj in pending:
        if obj.pk not in keys:
            raise cls.DoesNotExist(f"{cls._meta.object_name} matching query does not exist.")
        setattr(obj, name, keys[obj.pk])
    return True


def _is_supported_model_prefetch_key(spec: FieldSpec) -> bool:
    return (
        _is_supported_pk_spec(spec)
        or (spec.is_boolean and spec.fast_type_tag == 3)
        or spec.is_fast_float
        or spec.is_binary
        or spec.is_duration
        or spec.is_ip
    )


async def _prepare_async_prefetch_model_task(
    *,
    kind: str,
    instances: list[Model],
    cur_model: type[Model],
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    targets: dict[str, _AsyncExecTarget],
    custom_qs: QuerySet | None,
    to_attr: str | None,
    fk: ForwardFkSpec | None = None,
    rev: ReverseRelSpec | None = None,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    if target_schema.is_mti and not target_schema.parent_joins:
        return False, None, "prefetch_mti_target"

    if kind == "forward_fk":
        assert fk is not None
        desc = getattr(cur_model, fk.fk_name, None)
        if (
            not isinstance(desc, ForwardManyToOneDescriptor)
            or type(desc).get_queryset is not ForwardManyToOneDescriptor.get_queryset
            or type(desc).get_prefetch_querysets
            is not ForwardManyToOneDescriptor.get_prefetch_querysets
        ):
            return False, None, "prefetch_custom_descriptor"
        required_attname = fk.target_attname
        cache_name = fk.fk_name
        is_multi = False
        parent_attr = fk.fk_attname
        target_key_col = fk.target_join_col
        target_key_spec = target_schema.fields_by_column.get(fk.target_join_col)
        src_key_ok = target_key_spec is not None and _is_supported_model_prefetch_key(target_key_spec)
        clear_ordering = True
    elif kind == "reverse_o2o":
        assert rev is not None
        desc = getattr(cur_model, rev.accessor_name, None)
        if (
            not isinstance(desc, ReverseOneToOneDescriptor)
            or type(desc).get_queryset is not ReverseOneToOneDescriptor.get_queryset
            or type(desc).get_prefetch_querysets
            is not ReverseOneToOneDescriptor.get_prefetch_querysets
        ):
            return False, None, "prefetch_custom_descriptor"
        required_attname = rev.target_fk_attname
        cache_name = rev.cache_name
        is_multi = False
        parent_attr = rev.source_attname
        target_key_col = rev.target_fk_col
        src_spec = cur_schema.fields_by_column.get(rev.source_col)
        target_key_spec = target_schema.fields_by_column.get(rev.target_fk_col)
        src_key_ok = (
            src_spec is not None
            and _is_supported_model_prefetch_key(src_spec)
            and target_key_spec is not None
            and _is_supported_model_prefetch_key(target_key_spec)
        )
        clear_ordering = True
    else:
        assert rev is not None
        desc = getattr(cur_model, rev.accessor_name, None)
        if type(desc) is not ReverseManyToOneDescriptor:
            return False, None, "prefetch_custom_descriptor"
        required_attname = rev.target_fk_attname
        cache_name = rev.cache_name
        is_multi = True
        parent_attr = rev.source_attname
        target_key_col = rev.target_fk_col
        src_spec = cur_schema.fields_by_column.get(rev.source_col)
        target_key_spec = target_schema.fields_by_column.get(rev.target_fk_col)
        src_key_ok = (
            src_spec is not None
            and _is_supported_model_prefetch_key(src_spec)
            and target_key_spec is not None
            and _is_supported_model_prefetch_key(target_key_spec)
        )
        clear_ordering = False

    if not src_key_ok or target_key_spec is None:
        return False, None, "prefetch_unsupported_key"

    uncached, already_objs, to_attr, custom_qs = _partition_model_prefetch(
        instances, cur_model, cache_name, to_attr, custom_qs, is_multi=is_multi
    )
    if not uncached:
        return (
            True,
            {
                "kind": kind,
                "needs_db": False,
                "no_attach": True,
                "already_objs": already_objs,
                "extra_lookups": (),
            },
            None,
        )

    target = await _resolve_async_prefetch_target(
        target_schema.model, instances[0], custom_qs, targets
    )
    if target is None:
        return False, None, "prefetch_unsupported_database"
    db_alias = target.conn.alias
    allow_compiled = any(t.in_transaction for t in targets.values())
    (
        ok_src,
        source_qs,
        base_qs_cls,
        base_plan,
        base_ops,
        base_joins,
        extra_lookups,
        order_explicit,
    ) = _resolve_async_prefetch_source_qs(
        kind=kind,
        instances=instances,
        desc=desc,
        target_schema=target_schema,
        db_alias=db_alias,
        allow_compiled=allow_compiled,
        custom_qs=custom_qs,
        required_attname=required_attname,
    )
    if not ok_src or base_plan is None:
        return False, None, "prefetch_unsupported_queryset"

    if kind == "reverse_fk" and target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, None, "unsupported_default_ordering"

    if not await _load_async_prefetch_key(uncached, parent_attr, targets):
        return False, None, "prefetch_deferred_source_attr"

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, parent_attr, target_key_spec, need_exact_map=(kind == "reverse_fk" and to_attr is None)
    )
    if not ok_keys:
        return False, None, "prefetch_unsupported_key"

    back_link_name: str | None = None
    if kind == "reverse_fk":
        assert rev is not None
        skip_back_link = any(
            (lkp.prefetch_to if isinstance(lkp, Prefetch) else lkp).split("__", 1)[0]
            == rev.target_fk_name
            for lkp in extra_lookups
            if isinstance(lkp, (str, Prefetch))
        )
        back_link_name = None if skip_back_link else rev.target_fk_name

    needs_rich_exec = _qs_needs_rich_exec(source_qs, base_plan)
    select_spec: dict[str, Any] | None = None
    if custom_qs is not None and (
        base_plan.is_sliced()
        or base_plan.has_distinct_on()
        or base_plan.has_qualify()
        or custom_qs._native_for_update is not None
    ):
        if not can_hydrate_model_natively(target_schema):
            return False, None, "prefetch_unsupported_queryset"
        if base_plan.is_sliced() and to_attr is None:
            raise TypeError("Cannot filter a query once a slice has been taken.")
        query = _compiled_prefetch_query(
            custom_qs, db_alias, target_schema, rev, required_attname,
            uncached, unique_keys, clear_ordering,
        )
        select_spec = {
            "is_empty": False,
            "mode": "compiled_prefetch",
            "qs": custom_qs.using(db_alias),
            "query": query,
        }
    elif unique_keys:
        in_filter = NativeFilter.atom(
            target_key_col, "in", prepped_keys, target_key_spec.parent_join_key
        )
        exec_plan = (
            base_plan.with_order_by([]).with_filter(in_filter, False)
            if clear_ordering
            else base_plan.with_filter(in_filter, False)
        )
        if source_qs is not None:
            raw_deferred = getattr(source_qs, "_native_deferred", (frozenset(), True))
            eff_deferred = (
                _augment_deferred_for_required_attname(target_schema, raw_deferred, required_attname)
                if raw_deferred and raw_deferred[0]
                else raw_deferred
            )
            annotations = getattr(source_qs, "_native_annotations", None) or {}
            selected_annotations = {k: v for k, v in annotations.items() if v.selected}
            sr_keys = getattr(source_qs, "_native_select_related", ())
            if sr_keys:
                exec_plan, base_joins = attach_select_related_joins(source_qs, exec_plan, base_joins)
            gb_items = getattr(source_qs, "_native_group_by", ())
            ord_joins = None if clear_ordering else getattr(source_qs, "_native_order_joins", None)
            sr_restricted = bool(getattr(source_qs, "_native_select_related_restricted", True))
            filtered_rels = getattr(source_qs, "_native_filtered_relations", None)
        else:
            eff_deferred = (frozenset(), True)
            selected_annotations = {}
            sr_keys = ()
            gb_items = ()
            ord_joins = None
            sr_restricted = True
            filtered_rels = None

        ok_sel, select_spec, sel_reason = await _prepare_async_model_select_spec(
            model=target_schema.model,
            db_alias=db_alias,
            plan=exec_plan,
            schema=target_schema,
            joins_by_key=base_joins,
            select_related_keys=sr_keys,
            selected_annotations=selected_annotations,
            deferred=eff_deferred,
            order_explicit=True if clear_ordering else order_explicit,
            order_joins=ord_joins,
            group_by_items=gb_items,
            select_related_restricted=sr_restricted,
            filtered_relations=filtered_rels,
            target=target,
        )
        if not ok_sel or select_spec is None:
            return False, None, sel_reason or "prefetch_unsupported_queryset"

    needs_db = bool(select_spec is not None and not select_spec["is_empty"])
    return (
        True,
        {
            "kind": kind,
            "needs_db": needs_db,
            "no_attach": False,
            "select_spec": select_spec,
            "db_alias": db_alias,
            "target_schema": target_schema,
            "fk": fk,
            "rev": rev,
            "to_attr": to_attr,
            "uncached": uncached,
            "extra_lookups": extra_lookups,
            "base_qs_cls": base_qs_cls,
            "source_qs": source_qs,
            "base_plan": base_plan,
            "base_ops": base_ops,
            "order_explicit": order_explicit,
            "needs_rich_exec": needs_rich_exec,
            "prepped_exact_by_key": prepped_exact_by_key,
            "back_link_name": back_link_name,
        },
        None,
    )


async def _prepare_async_prefetch_m2m_task(
    *,
    instances: list[Model],
    cur_model: type[Model],
    cur_schema: ModelNativeSchema,
    m2m: M2MRelSpec,
    target_schema: ModelNativeSchema,
    targets: dict[str, _AsyncExecTarget],
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    cache_edge = _m2m_cache_edge(target_schema, m2m) if to_attr is None else None
    if to_attr is None and cache_edge is None:
        return False, None, "prefetch_unsupported_m2m"
    if target_schema.is_mti and not target_schema.parent_joins:
        return False, None, "prefetch_mti_target"

    desc = getattr(cur_model, m2m.accessor_name, None)
    if type(desc) is not ManyToManyDescriptor:
        return False, None, "prefetch_custom_descriptor"

    target = await _resolve_async_prefetch_target(
        target_schema.model, instances[0], custom_qs, targets
    )
    if target is None:
        return False, None, "prefetch_unsupported_database"
    db_alias = target.conn.alias
    allow_compiled = any(t.in_transaction for t in targets.values())
    (
        ok_src,
        source_qs,
        base_qs_cls,
        base_plan,
        base_ops,
        base_joins,
        extra_lookups,
        order_explicit,
    ) = _resolve_async_prefetch_source_qs(
        kind="m2m",
        instances=instances,
        desc=desc,
        target_schema=target_schema,
        db_alias=db_alias,
        allow_compiled=allow_compiled,
        custom_qs=custom_qs,
        required_attname=None,
        for_m2m=True,
        m2m_source_attname=m2m.source_attname,
    )
    if not ok_src or base_plan is None:
        return False, None, "prefetch_unsupported_queryset"

    if (
        target_schema.has_unsupported_default_ordering
        and not order_explicit
        and not base_plan.has_group_by()
    ):
        return False, None, "unsupported_default_ordering"

    src_spec = cur_schema.fields_by_column.get(m2m.source_col)
    if src_spec is None or not _is_supported_model_prefetch_key(src_spec):
        return False, None, "prefetch_unsupported_key"
    target_pk_spec = target_schema.fields_by_column.get(m2m.target_pk_col)
    if target_pk_spec is None:
        return False, None, "prefetch_unsupported_key"

    if not can_hydrate_model_natively(target_schema):
        return False, None, "custom_model_hydration"

    uncached, already_objs = _partition_uncached(
        instances, cur_model, m2m.cache_name, to_attr, is_multi=True
    )
    if not uncached:
        return (
            True,
            {
                "kind": "m2m",
                "needs_db": False,
                "no_attach": True,
                "already_objs": already_objs,
                "extra_lookups": (),
            },
            None,
        )

    if not await _load_async_prefetch_key(uncached, m2m.source_attname, targets):
        return False, None, "prefetch_deferred_source_attr"

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, m2m.source_attname, src_spec, need_exact_map=(to_attr is None)
    )
    if not ok_keys:
        return False, None, "prefetch_unsupported_key"

    joins_by_key = dict(base_joins)
    from stochelo.patch import _MASK_HAS_WINDOW, _build_django_query_from_native

    through_join = any(
        edge.target_schema.table == m2m.through_table for edge in joins_by_key.values()
    )
    conn = target.conn
    compiled = custom_qs is not None and allow_compiled and (
        base_plan.is_sliced()
        or base_plan.is_distinct()
        or base_plan.has_qualify()
        or base_plan.has_group_by()
        or custom_qs._native_state_mask & _MASK_HAS_WINDOW
        or custom_qs._native_for_update is not None
        or through_join
    )
    if source_qs is not None and not compiled:
        if through_join:
            return False, None, "prefetch_m2m_through_conflict"
        if base_plan.has_group_by() and not m2m.through_model._meta.auto_created:
            return False, None, "prefetch_m2m_explicit_groupby"

    through_join_key = cache_edge.join_key if cache_edge is not None else "__m2m__"
    joined_plan = base_plan.with_join(
        through_join_key,
        m2m.target_pk_col,
        m2m.through_table,
        m2m.through_to_col,
        False,
        [(m2m.through_from_col, False), (m2m.through_to_col, False)],
        target_pk_spec.parent_join_key,
    )

    m2m_deferred = (
        getattr(source_qs, "_native_deferred", (frozenset(), True))
        if source_qs is not None
        else (frozenset(), True)
    )
    has_m2m_deferred = bool(m2m_deferred and m2m_deferred[0])
    select_related_keys = (
        getattr(source_qs, "_native_select_related", ()) if source_qs is not None else ()
    )
    if select_related_keys:
        joined_plan, joins_by_key = attach_select_related_joins(source_qs, joined_plan, joins_by_key)
    for jk in select_related_keys:
        edge = joins_by_key.get(jk)
        if edge is None:
            return False, None, "custom_model_hydration"
        ts = edge.target_schema
        if (ts.is_mti and not ts.parent_joins) or not can_hydrate_model_natively(ts):
            return False, None, "custom_model_hydration"

    annotations = (
        getattr(source_qs, "_native_annotations", None) if source_qs is not None else None
    ) or {}
    selected_annotations = {k: v for k, v in annotations.items() if v.selected} if annotations else {}
    needs_m2m_rich = bool(
        select_related_keys
        or selected_annotations
        or base_plan.has_group_by()
        or base_plan.has_joins()
        or base_plan.is_distinct()
        or (source_qs is not None and getattr(source_qs, "_native_has_expr_order", False))
    )

    ok_def, target_specs, rel_specs_by_key = resolve_deferred_projection(
        target_schema,
        m2m_deferred,
        select_related_keys,
        joins_by_key,
        select_related_restricted=bool(
            getattr(source_qs, "_native_select_related_restricted", True)
            if source_qs is not None
            else True
        ),
        filtered_relations=(
            getattr(source_qs, "_native_filtered_relations", None)
            if source_qs is not None
            else None
        ),
    )
    if not ok_def or target_specs is None or rel_specs_by_key is None:
        return False, None, "deferred_fields"

    m2m_exec_spec: dict[str, Any] | None = None
    if compiled and unique_keys:
        if base_plan.is_sliced() and to_attr is None:
            raise TypeError("Cannot filter a query once a slice has been taken.")
        query = _build_django_query_from_native(custom_qs).chain()
        source = QuerySet(model=custom_qs.model, using=db_alias, query=query)
        manager = getattr(uncached[0], m2m.accessor_name)
        related, get_key, get_parent_key, *_ = manager.get_prefetch_querysets(uncached, [source])
        m2m_exec_spec = {
            "mode": "compiled_prefetch",
            "qs": custom_qs.using(db_alias),
            "query": related.query,
            "get_key": get_key,
            "get_parent_key": get_parent_key,
            "binary_key": src_spec.is_binary,
        }
    elif unique_keys:
        in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, through_join_key)
        model_items: list[tuple[str, Any]] = [
            ("col", (spec.parent_join_key, spec.column)) for spec in target_specs
        ]
        ann_names_list: list[str] = []
        for alias, ann in selected_annotations.items():
            if ann.agg is not None and ann.agg.bit_agg_name is not None:
                validate_bit_agg_features(
                    ann.agg.bit_agg_name, ann.agg.bit_agg_has_default, conn
                )
            ann_names_list.append(alias)
            if ann.is_agg and ann.agg is not None:
                model_items.append(("agg", ann.agg))
            else:
                model_items.append(("expr", (alias, ann.scalar)))
        ann_aliases = tuple(ann_names_list)

        rel_offsets: list[tuple[str, JoinEdge, int, int | None, tuple[FieldSpec, ...]]] = []
        key_to_rel_idx: dict[str, int] = {}
        extra_group_cols: list[tuple[str | None, str]] = []
        for idx, join_key in enumerate(select_related_keys):
            edge = joins_by_key[join_key]
            key_to_rel_idx[join_key] = idx
            logical_pjk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
            parent_rel_idx = None if logical_pjk is None else key_to_rel_idx.get(logical_pjk)
            col_start = len(model_items)
            t_specs = rel_specs_by_key[join_key]
            rel_offsets.append((join_key, edge, col_start, parent_rel_idx, t_specs))
            for t_spec in t_specs:
                eff_col_jk = resolve_mti_join_key(join_key, t_spec.parent_join_key)
                model_items.append(("col", (eff_col_jk, t_spec.column)))
                if base_plan.has_group_by():
                    extra_group_cols.append((eff_col_jk, t_spec.column))

        key_col_idx = len(model_items)
        model_items.append(("col", (through_join_key, m2m.through_from_col)))
        exec_items = tuple(model_items)
        if not needs_m2m_rich:
            select_cols = [payload for _, payload in exec_items]
            exec_plan = joined_plan.with_select_columns(select_cols).with_filter(in_filter, False)
        else:
            exec_plan = joined_plan.with_select_items(_to_rust_select_items(exec_items)).with_filter(
                in_filter, False
            )

        if base_plan.has_group_by():
            assert source_qs is not None
            base_group = [p for k, p in getattr(source_qs, "_native_group_by", ()) if k == "col"]
            seen_grp = set(base_group)
            for ref in extra_group_cols:
                if ref not in seen_grp:
                    seen_grp.add(ref)
                    base_group.append(ref)
            m2m_key_ref = (through_join_key, m2m.through_from_col)
            if m2m_key_ref not in seen_grp:
                base_group.append(m2m_key_ref)
            exec_plan = exec_plan.with_group_by(base_group)
            src_ord_joins = getattr(source_qs, "_native_order_joins", None)
            if order_explicit and src_ord_joins:
                exec_plan, joins_by_key = attach_default_ordering_joins(
                    exec_plan, target_schema, joins_by_key, True, src_ord_joins
                )
        else:
            exec_plan, joins_by_key = attach_default_ordering_joins(
                exec_plan,
                target_schema,
                joins_by_key,
                bool(order_explicit),
                getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
            )

        function_flags = exec_plan.function_flags()
        if function_flags and await _validate_async_function_features(function_flags, target):
            exec_plan = exec_plan.with_pg_legacy_uuid4()
        is_empty, sql_str, params = exec_plan.compile_select("postgresql")
        if not is_empty:
            resolved_params = _resolve_wire_params(params, conn)
            if resolved_params is None:
                return False, None, "non_primitive_or_converter"

            base_eligible, base_coercions_b, base_converters = _get_items_wire_coercions_hybrid(
                target_schema, exec_items[:-1], joins_by_key, conn, allow_cursor=True
            )
            if not base_eligible:
                return False, None, "non_primitive_or_converter"
            cur_parent_joins = {e.join_key: e for e in cur_schema.parent_joins}
            key_res = _resolve_wire_col_coercion_hybrid(
                cur_schema, src_spec.parent_join_key, m2m.source_col, cur_parent_joins, conn
            )
            if key_res is None:
                return False, None, "non_primitive_or_converter"
            key_tag, key_conv_entry = key_res
            full_coercions_b = base_coercions_b + bytes((key_tag,))

            base_field_attnames = (
                tuple(s.attname for s in target_specs)
                if has_m2m_deferred
                else target_schema.attnames
            )
            base_attnames = (
                base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
            )
            base_use_inline = not any(
                hasattr(getattr(target_schema.model, att, None), "__set__")
                for att in base_attnames
            )

            if not rel_offsets:
                m2m_exec_spec = {
                    "mode": "models_with_key",
                    "sql": sql_str,
                    "params": resolved_params,
                    "model": target_schema.model,
                    "db_alias": db_alias,
                    "base_attnames": base_attnames,
                    "full_coercions_b": full_coercions_b,
                    "base_use_inline": base_use_inline,
                    "base_converters": base_converters,
                    "key_conv": key_conv_entry,
                    "conn": conn if (base_converters or key_conv_entry is not None) else None,
                }
            else:
                rel_payload_hydrate: list[Any] = []
                for _, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
                    t_schema = edge.target_schema
                    t_len = len(t_specs)
                    t_attnames = tuple(s.attname for s in t_specs)
                    t_pk_idx = next(
                        i for i, s in enumerate(t_specs) if s.attname == t_schema.pk_spec.attname
                    )
                    rel_payload_hydrate.append(
                        (
                            edge.cache_name,
                            t_schema.model,
                            t_attnames,
                            [False] * t_len,
                            col_start,
                            col_start + t_pk_idx,
                            edge.reverse_cache_name,
                            parent_rel_idx,
                        )
                    )
                row_convs = list(base_converters)
                if key_conv_entry is not None:
                    row_convs.append((key_col_idx, key_conv_entry[0], key_conv_entry[1]))
                m2m_exec_spec = {
                    "mode": "rows_with_relations",
                    "sql": sql_str,
                    "params": resolved_params,
                    "model": target_schema.model,
                    "db_alias": db_alias,
                    "base_attnames": base_attnames,
                    "full_coercions_b": full_coercions_b,
                    "rel_payload_hydrate": rel_payload_hydrate,
                    "key_col_idx": key_col_idx,
                    "row_converters": tuple(row_convs),
                    "conn": conn if row_convs else None,
                }

    preserve_m2m_state = has_m2m_deferred or needs_m2m_rich
    return (
        True,
        {
            "kind": "m2m",
            "needs_db": m2m_exec_spec is not None,
            "no_attach": False,
            "m2m_exec_spec": m2m_exec_spec,
            "db_alias": db_alias,
            "target_schema": target_schema,
            "m2m": m2m,
            "to_attr": to_attr,
            "uncached": uncached,
            "extra_lookups": extra_lookups,
            "base_qs_cls": base_qs_cls,
            "source_qs": source_qs,
            "cache_edge": cache_edge,
            "joined_plan": joined_plan,
            "base_ops": base_ops,
            "order_explicit": order_explicit,
            "preserve_m2m_state": preserve_m2m_state,
            "prepped_exact_by_key": prepped_exact_by_key,
        },
        None,
    )


async def _exec_async_prefetch_db_task(
    task: dict[str, Any],
    target: _AsyncExecTarget,
) -> Any:
    if task["kind"] == "m2m":
        spec = task["m2m_exec_spec"]
        if spec["mode"] == "compiled_prefetch":
            ok, rows = await _execute_compiled_projection(
                spec["qs"], target, spec["query"], record_execution=False
            )
            if not ok or rows is None:
                return None
            if spec["binary_key"]:
                return rows, [bytes(spec["get_key"](obj)[0].obj) for obj in rows]
            parent_keys = {
                spec["get_parent_key"](parent): getattr(parent, task["m2m"].source_attname)
                for parent in task["uncached"]
            }
            return rows, [parent_keys.get(spec["get_key"](obj)) for obj in rows]
        if spec["mode"] == "models_with_key":
            raw_m2m = await _target_exec_models_with_key(
                target,
                spec["sql"],
                spec["params"],
                spec["model"],
                spec["db_alias"],
                spec["base_attnames"],
                spec["full_coercions_b"],
                spec["base_use_inline"],
            )
            if raw_m2m is None:
                return None
            base_convs = spec.get("base_converters")
            key_conv = spec.get("key_conv")
            if base_convs or key_conv is not None:
                models_out, keys_out = raw_m2m
                if base_convs and models_out:
                    _apply_model_attr_converters_fast(
                        models_out, spec["base_attnames"], base_convs, spec["conn"]
                    )
                if key_conv is not None and keys_out:
                    keys_out = _apply_flat_converters_fast(
                        keys_out, (0, key_conv[0], key_conv[1]), spec["conn"]
                    )
                return (models_out, keys_out)
            return raw_m2m
        rows = await _target_exec_values_list(
            target,
            spec["sql"],
            spec["params"],
            spec["full_coercions_b"],
            False,
        )
        if rows is None:
            return None
        row_convs = spec.get("row_converters")
        if row_convs and rows:
            rows = _apply_row_converters_fast(rows, row_convs, spec["conn"])
        models_out = hydrate_models_with_relations(
            spec["model"],
            ModelState,
            spec["db_alias"],
            spec["base_attnames"],
            [False] * len(spec["base_attnames"]),
            spec["rel_payload_hydrate"],
            rows,
        )
        return (models_out, rows, spec["key_col_idx"])

    return await _exec_async_model_select_spec(task["select_spec"], target)


def _attach_async_prefetch_task(task: dict[str, Any], raw_result: Any) -> list[Model]:
    if task["no_attach"]:
        return list(task["already_objs"])

    kind = task["kind"]
    to_attr = task["to_attr"]
    uncached: list[Model] = task["uncached"]

    if kind == "forward_fk":
        fk: ForwardFkSpec = task["fk"]
        hydrated_objs: list[Model] = [] if raw_result is None else raw_result
        attach_prefetch_forward_fk(
            uncached,
            hydrated_objs,
            fk.fk_attname,
            fk.target_attname,
            fk.fk_name,
            to_attr,
            reverse_cache_name=fk.reverse_cache_name,
        )
        return hydrated_objs

    if kind == "reverse_o2o":
        rev: ReverseRelSpec = task["rev"]
        hydrated_objs = [] if raw_result is None else raw_result
        attach_prefetch_reverse_o2o(
            uncached,
            hydrated_objs,
            rev.source_attname,
            rev.target_fk_attname,
            rev.cache_name,
            to_attr,
            child_back_link_name=rev.target_fk_name,
        )
        return hydrated_objs

    if kind == "reverse_fk":
        rev = task["rev"]
        all_children: list[Model] = [] if raw_result is None else raw_result
        if to_attr is not None:
            attach_prefetch_reverse_fk(
                uncached,
                all_children,
                rev.source_attname,
                rev.target_fk_attname,
                rev.cache_name,
                to_attr,
                None,
                back_link_name=task["back_link_name"],
            )
        else:
            target_schema: ModelNativeSchema = task["target_schema"]
            tmpl_dict, copy_mut = _build_prefetch_qs_template_dict(
                task["source_qs"],
                target_schema,
                task["db_alias"],
                task["order_explicit"],
                task["needs_rich_exec"],
            )
            fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
            fk_parent_jk = fk_spec.parent_join_key if fk_spec is not None else None
            attach_prefetch_reverse_fk(
                uncached,
                all_children,
                rev.source_attname,
                rev.target_fk_attname,
                rev.cache_name,
                None,
                None,
                back_link_name=task["back_link_name"],
                qs_cls=task["base_qs_cls"],
                template_dict=tmpl_dict,
                base_plan=task["base_plan"],
                base_ops=task["base_ops"],
                filter_col=rev.target_fk_col,
                filter_join_key=fk_parent_jk,
                op_filter_key=rev.target_fk_attname,
                known_related_field=rev.target_fk_field,
                prepped_exact_by_key=task["prepped_exact_by_key"],
                copy_mutable_dicts=copy_mut,
            )
        return all_children

    m2m: M2MRelSpec = task["m2m"]
    if raw_result is None:
        all_targets: list[Model] = []
        m2m_pair_src: list[Any] = []
        m2m_key_col: int | None = None
    elif len(raw_result) == 2:
        all_targets, m2m_pair_src = raw_result
        m2m_key_col = None
    else:
        all_targets, m2m_pair_src, m2m_key_col = raw_result

    if all_targets and HAS_FETCH_MODES:
        m2m_spec = task.get("m2m_exec_spec")
        rel_h = m2m_spec.get("rel_payload_hydrate") if isinstance(m2m_spec, dict) else None
        apply_fetch_mode_to_models(
            all_targets,
            task.get("fetch_mode"),
            tuple((rp[0], rp[7]) for rp in rel_h) if rel_h else None,
        )

    if to_attr is not None:
        attach_prefetch_m2m(
            uncached,
            all_targets,
            m2m_pair_src,
            m2m.source_attname,
            None,
            m2m.cache_name,
            to_attr,
            None,
            None,
            key_col_idx=m2m_key_col,
        )
    else:
        tmpl_dict, _ = _build_prefetch_qs_template_dict(
            task["source_qs"],
            task["target_schema"],
            task["db_alias"],
            task["order_explicit"],
            task["preserve_m2m_state"],
        )
        _set_m2m_cache_filter(tmpl_dict, task["cache_edge"])
        attach_prefetch_m2m(
            uncached,
            all_targets,
            m2m_pair_src,
            m2m.source_attname,
            None,
            m2m.cache_name,
            None,
            task["base_qs_cls"],
            tmpl_dict,
            key_col_idx=m2m_key_col,
            base_plan=task["joined_plan"],
            base_ops=task["base_ops"],
            filter_col=m2m.through_from_col,
            filter_join_key=task["cache_edge"].join_key,
            op_filter_key=f"{m2m.reverse_query_name}__{m2m.source_attname}",
            prepped_exact_by_key=task["prepped_exact_by_key"],
            copy_mutable_dicts=True,
        )
    return all_targets


def _build_async_prefetch_cursors(
    instances: list[Model],
    lookups: tuple[Any, ...],
    done_prefix: str,
    followed_auto: frozenset[tuple[type[Model], str]],
    followed_explicit_qs: tuple[Any, ...] = (),
) -> list[_AsyncPrefetchCursor] | None:
    cursors: list[_AsyncPrefetchCursor] = []
    for lookup in lookups:
        if isinstance(lookup, Prefetch):
            through = lookup.prefetch_through
            prefetch_to = lookup.prefetch_to
            custom_qs = (
                _maybe_recover_prefetch_qs(lookup.queryset)
                if lookup.queryset is not None
                else None
            )
            leaf_to_attr = lookup.to_attr
        elif isinstance(lookup, str):
            through = lookup
            prefetch_to = lookup
            custom_qs = None
            leaf_to_attr = None
        else:
            return None
        if not through or not prefetch_to:
            return None
        through_parts = tuple(through.split("__"))
        to_parts = tuple(prefetch_to.split("__"))
        if len(through_parts) != len(to_parts):
            return None
        cursors.append(
            _AsyncPrefetchCursor(
                through_parts=through_parts,
                to_parts=to_parts,
                level=0,
                instances=instances,
                custom_qs=custom_qs,
                leaf_to_attr=leaf_to_attr,
                done_prefix=done_prefix,
                followed_auto=followed_auto,
                followed_explicit_qs=followed_explicit_qs,
            )
        )
    return cursors


async def _is_scalar_prefetch_path(
    cursor: _AsyncPrefetchCursor,
    schema: ModelNativeSchema,
    targets: dict[str, _AsyncExecTarget],
) -> bool:
    obj = cursor.instances[0]
    name = cursor.through_parts[cursor.level]
    through = "__".join(cursor.through_parts)
    if not hasattr(type(obj), name) and not hasattr(obj, name):
        raise AttributeError(
            f"Cannot find '{name}' on {type(obj).__name__} object, "
            f"'{through}' is an invalid parameter to prefetch_related()"
        )
    field = schema.fields_by_lookup_name.get(name)
    if field is not None and field.attname == name:
        if not await _load_async_prefetch_key(cursor.instances, name, targets):
            return False
    if name != "pk" and (
        name not in obj.__dict__ or hasattr(obj.__dict__[name], "get_prefetch_querysets")
    ):
        return False
    if cursor.level == len(cursor.through_parts) - 1:
        raise ValueError(
            f"'{through}' does not resolve to an item that supports "
            "prefetching - this is an invalid parameter to prefetch_related()."
        )
    return all(not isinstance(o.__dict__.get(name), (Model, list)) for o in cursor.instances)


async def _run_async_prefetch_related(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    target: _AsyncExecTarget,
) -> tuple[bool, str | None]:
    if not instances or not lookups:
        return True, None

    if sql.Query.add_q is not _ORIG_QUERY_ADD_Q:
        return False, "prefetch_monkeypatched_query"

    if not target.in_transaction and _has_conflicting_or_duplicate_lookups(lookups):
        return False, "prefetch_conflicting_lookups"

    ensure_prefetched_caches(instances)
    done_queries: dict[str, list[Model]] = {}
    targets = {db_alias: target}

    active_cursors = _build_async_prefetch_cursors(instances, lookups, "", frozenset())
    if active_cursors is None:
        return False, "prefetch_unsupported_lookup"

    while active_cursors:
        progressed_cursors: list[_AsyncPrefetchCursor] = []
        for cursor in active_cursors:
            while cursor.level < len(cursor.through_parts) and cursor.instances:
                cur_rel_to = "__".join(cursor.to_parts[: cursor.level + 1])
                cur_full_to = (
                    f"{cursor.done_prefix}__{cur_rel_to}" if cursor.done_prefix else cur_rel_to
                )
                is_leaf = cursor.level == len(cursor.through_parts) - 1
                if cur_full_to in done_queries:
                    if is_leaf and cursor.custom_qs is not None:
                        if target.in_transaction:
                            raise ValueError(
                                f"'{cur_full_to}' lookup was already seen with a different queryset. "
                                "You may need to adjust the ordering of your lookups."
                            )
                        return False, "prefetch_conflicting_lookups"
                    cursor.instances = done_queries[cur_full_to]
                    cursor.level += 1
                    continue

                attr_name = cursor.through_parts[cursor.level]
                if not is_leaf and all(attr_name in o.__dict__ for o in cursor.instances):
                    next_objs: list[Model] = []
                    all_models = True
                    for o in cursor.instances:
                        val = o.__dict__[attr_name]
                        if val is None:
                            continue
                        if isinstance(val, list):
                            for item in val:
                                if not isinstance(item, Model):
                                    all_models = False
                                    break
                                next_objs.append(item)
                        elif isinstance(val, Model):
                            next_objs.append(val)
                        else:
                            all_models = False
                        if not all_models:
                            break
                    if all_models:
                        ensure_prefetched_caches(next_objs)
                        cursor.instances = next_objs
                        cursor.level += 1
                        continue
                break

            if cursor.level < len(cursor.through_parts) and cursor.instances:
                progressed_cursors.append(cursor)

        if not progressed_cursors:
            break

        scheduled: list[tuple[_AsyncPrefetchCursor, dict[str, Any], str, tuple[type[Model], str]]] = []
        deferred_for_next_wave: list[_AsyncPrefetchCursor] = []
        wave_scheduled_full_to: set[str] = set()
        wave_write_slots: set[tuple[int, str, str]] = set()
        wave_producing_to_attrs: dict[int, set[str]] = {}

        for cursor in progressed_cursors:
            attr_name = cursor.through_parts[cursor.level]
            cur_rel_to = "__".join(cursor.to_parts[: cursor.level + 1])
            cur_full_to = (
                f"{cursor.done_prefix}__{cur_rel_to}" if cursor.done_prefix else cur_rel_to
            )
            is_leaf = cursor.level == len(cursor.through_parts) - 1
            cur_to_attr = cursor.leaf_to_attr if is_leaf else None
            cur_custom_qs = cursor.custom_qs if is_leaf else None

            if cur_full_to in wave_scheduled_full_to:
                if is_leaf and cur_custom_qs is not None and not target.in_transaction:
                    return False, "prefetch_conflicting_lookups"
                deferred_for_next_wave.append(cursor)
                continue

            inst_key = id(cursor.instances)
            if not is_leaf and attr_name in wave_producing_to_attrs.get(inst_key, ()):
                deferred_for_next_wave.append(cursor)
                continue

            cur_model = type(cursor.instances[0])
            if not issubclass(cur_model, Model) or any(
                type(o) is not cur_model for o in cursor.instances
            ):
                return False, "prefetch_heterogeneous_instances"
            cur_schema = get_native_schema(cur_model) or _inherited_forward_schema(cur_model, attr_name)
            if cur_schema is None:
                return False, "prefetch_unsupported_model"

            if cur_to_attr is not None and hasattr(cur_model, attr_name):
                try:
                    field = cur_model._meta.get_field(cur_to_attr)
                except FieldDoesNotExist:
                    pass
                else:
                    if not target.in_transaction:
                        return False, "prefetch_to_attr_conflict"
                    if cur_to_attr == attr_name:
                        if field.is_relation and all(field.is_cached(o) for o in cursor.instances):
                            cursor.instances = []
                            continue
                        if getattr(field, "attname", None) != attr_name and field.concrete:
                            if not await _load_async_prefetch_key(
                                cursor.instances, field.attname, targets
                            ):
                                return False, "prefetch_deferred_source_attr"
                        raise ValueError(
                            f"to_attr={cur_to_attr} conflicts with a field on the {cur_model.__name__} model."
                        )
                    if not field.concrete or field.attname != cur_to_attr:
                        return False, "prefetch_to_attr_conflict"
                    if not await _load_async_prefetch_key(
                        cursor.instances, cur_to_attr, targets
                    ):
                        return False, "prefetch_deferred_source_attr"
                    reverse = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
                    if (reverse and not reverse.is_one_to_one) or (
                        attr_name in get_m2m_rels_by_accessor(cur_schema)
                    ):
                        cursor.instances = []
                        continue
                    if HAS_FETCH_MODES and cursor.instances[0]._state.fetch_mode is models.FETCH_RAISE:
                        for obj in cursor.instances:
                            getattr(obj, attr_name)
                    cur_to_attr = None
                    cur_custom_qs = None

            edge_key = (cur_model, attr_name)
            task: dict[str, Any] | None = None
            task_reason: str | None = None
            write_slot: tuple[int, str, str] | None = None

            fk = cur_schema.forward_fks_by_name.get(attr_name)
            if fk is not None:
                target_schema = get_native_schema(fk.target_model)
                if target_schema is None:
                    return False, "prefetch_unsupported_model"
                write_slot = (
                    (inst_key, "to_attr", cur_to_attr)
                    if cur_to_attr is not None
                    else (inst_key, "fields_cache", fk.fk_name)
                )
                if write_slot in wave_write_slots:
                    if cur_to_attr is not None:
                        return False, "prefetch_conflicting_lookups"
                    deferred_for_next_wave.append(cursor)
                    continue
                ok_t, task, task_reason = await _prepare_async_prefetch_model_task(
                    kind="forward_fk",
                    instances=cursor.instances,
                    cur_model=cur_model,
                    cur_schema=cur_schema,
                    target_schema=target_schema,
                    targets=targets,
                    custom_qs=cur_custom_qs,
                    to_attr=cur_to_attr,
                    fk=fk,
                )
                if not ok_t or task is None:
                    return False, task_reason or "prefetch_unsupported_relation"
            else:
                rev = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
                if rev is not None:
                    target_schema = get_native_schema(rev.target_model)
                    if target_schema is None:
                        return False, "prefetch_unsupported_model"
                    slot_space = (
                        "to_attr"
                        if cur_to_attr is not None
                        else ("fields_cache" if rev.is_one_to_one else "prefetched_cache")
                    )
                    slot_key = cur_to_attr if cur_to_attr is not None else rev.cache_name
                    write_slot = (inst_key, slot_space, slot_key)
                    if write_slot in wave_write_slots:
                        if cur_to_attr is not None:
                            return False, "prefetch_conflicting_lookups"
                        deferred_for_next_wave.append(cursor)
                        continue
                    ok_t, task, task_reason = await _prepare_async_prefetch_model_task(
                        kind="reverse_o2o" if rev.is_one_to_one else "reverse_fk",
                        instances=cursor.instances,
                        cur_model=cur_model,
                        cur_schema=cur_schema,
                        target_schema=target_schema,
                        targets=targets,
                        custom_qs=cur_custom_qs,
                        to_attr=cur_to_attr,
                        rev=rev,
                    )
                    if not ok_t or task is None:
                        return False, task_reason or "prefetch_unsupported_relation"
                else:
                    m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
                    if m2m is None:
                        if target.in_transaction and await _is_scalar_prefetch_path(
                            cursor, cur_schema, targets
                        ):
                            cursor.instances = []
                            continue
                        return False, "prefetch_unsupported_relation"
                    through_schema = get_native_schema(m2m.through_model)
                    target_schema = get_native_schema(m2m.target_model)
                    if through_schema is None or through_schema.is_mti or target_schema is None:
                        return False, "prefetch_unsupported_m2m"
                    write_slot = (
                        (inst_key, "to_attr", cur_to_attr)
                        if cur_to_attr is not None
                        else (inst_key, "prefetched_cache", m2m.cache_name)
                    )
                    if write_slot in wave_write_slots:
                        if cur_to_attr is not None:
                            return False, "prefetch_conflicting_lookups"
                        deferred_for_next_wave.append(cursor)
                        continue
                    ok_t, task, task_reason = await _prepare_async_prefetch_m2m_task(
                        instances=cursor.instances,
                        cur_model=cur_model,
                        cur_schema=cur_schema,
                        m2m=m2m,
                        target_schema=target_schema,
                        targets=targets,
                        custom_qs=cur_custom_qs,
                        to_attr=cur_to_attr,
                    )
                    if not ok_t or task is None:
                        return False, task_reason or "prefetch_unsupported_m2m"

            wave_scheduled_full_to.add(cur_full_to)
            assert write_slot is not None
            wave_write_slots.add(write_slot)
            if cur_to_attr is not None:
                wave_producing_to_attrs.setdefault(inst_key, set()).add(cur_to_attr)
            task["explicit_qs"] = cur_custom_qs
            if HAS_FETCH_MODES:
                if task["kind"] in ("forward_fk", "reverse_o2o"):
                    eff_fm = (
                        getattr(cur_custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                        if cur_custom_qs is not None
                        else getattr(cursor.instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
                    )
                else:
                    eff_fm = (
                        getattr(cur_custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                        if cur_custom_qs is not None
                        else DEFAULT_FETCH_MODE
                    )
                task["fetch_mode"] = eff_fm
                if task.get("select_spec") is not None:
                    task["select_spec"]["fetch_mode"] = eff_fm
            scheduled.append((cursor, task, cur_full_to, edge_key))

        if not scheduled:
            if not any(c.instances for c in progressed_cursors):
                break
            return False, "prefetch_stalled"

        db_indices = [idx for idx, (_, t, _, _) in enumerate(scheduled) if t["needs_db"]]
        raw_results: dict[int, Any] = {}
        pre_wire_execs = sum(t.wire_execs for t in targets.values())
        if len(db_indices) >= 2 and not any(
            t.in_transaction or t.obs.has_wrappers for t in targets.values()
        ):
            batch_out = await asyncio.gather(
                *(
                    _exec_async_prefetch_db_task(task, targets[task["db_alias"]])
                    for _, task, _, _ in scheduled if task["needs_db"]
                )
            )
            for idx, res in zip(db_indices, batch_out):
                if res is None:
                    return False, "async_wire_exec_fallback"
                raw_results[idx] = res
            wire_delta = sum(t.wire_execs for t in targets.values()) - pre_wire_execs
            if wire_delta > 0:
                _ASYNC_WIRE_TELEMETRY.record_prefetch_concurrent_batch()
                _ASYNC_WIRE_TELEMETRY.record_prefetch_query(wire_delta)
                for _ in range(wire_delta):
                    record_native_execution(empty_short_circuit=False)
                    _ASYNC_WIRE_TELEMETRY.record_execution()
                    record_external_wire_execution()
        elif db_indices:
            for idx in db_indices:
                task = scheduled[idx][1]
                res_i = await _exec_async_prefetch_db_task(task, targets[task["db_alias"]])
                if res_i is None:
                    return False, "async_wire_exec_fallback"
                raw_results[idx] = res_i
            wire_delta = sum(t.wire_execs for t in targets.values()) - pre_wire_execs
            if wire_delta > 0:
                _ASYNC_WIRE_TELEMETRY.record_prefetch_query(wire_delta)
                for _ in range(wire_delta):
                    record_native_execution(empty_short_circuit=False)
                    _ASYNC_WIRE_TELEMETRY.record_execution()
                    record_external_wire_execution()

        next_wave_cursors: list[_AsyncPrefetchCursor] = []
        for idx, (cursor, task, cur_full_to, edge_key) in enumerate(scheduled):
            next_objs = _attach_async_prefetch_task(task, raw_results.get(idx))
            if not target.in_transaction or not task["no_attach"]:
                done_queries[cur_full_to] = next_objs
            extra_lookups = task["extra_lookups"]
            exp_qs = task.get("explicit_qs")
            can_follow_extra = (
                (not any(prev is exp_qs for prev in cursor.followed_explicit_qs))
                if exp_qs is not None
                else (edge_key not in cursor.followed_auto)
            )
            if extra_lookups and next_objs and can_follow_extra:
                if _has_conflicting_or_duplicate_lookups(extra_lookups):
                    return False, "prefetch_conflicting_lookups"
                ensure_prefetched_caches(next_objs)
                next_auto = (
                    cursor.followed_auto
                    if exp_qs is not None
                    else (cursor.followed_auto | {edge_key})
                )
                next_exp = (
                    (*cursor.followed_explicit_qs, exp_qs)
                    if exp_qs is not None
                    else cursor.followed_explicit_qs
                )
                spawned = _build_async_prefetch_cursors(
                    next_objs,
                    extra_lookups,
                    cur_full_to,
                    next_auto,
                    next_exp,
                )
                if spawned is None:
                    return False, "prefetch_unsupported_lookup"
                next_wave_cursors.extend(spawned)
            if cursor.level + 1 < len(cursor.through_parts) and next_objs:
                ensure_prefetched_caches(next_objs)
                cursor.level += 1
                cursor.instances = next_objs
                next_wave_cursors.append(cursor)

        next_wave_cursors.extend(deferred_for_next_wave)
        active_cursors = next_wave_cursors

    return True, None


async def _needs_async_combined_compiler(plan: Any, target: _AsyncExecTarget) -> bool:
    flags = plan.function_flags()
    if not flags & ~_VERSION_INDEPENDENT_FUNCTIONS:
        return False
    await _ensure_async_pg_version(target)
    return _needs_django_combined_functions(flags, target.conn)


@dataclass(slots=True)
class _AsyncIteratorPeers:
    fetch_mode: Any
    rel_chain: tuple[tuple[str, int | None], ...] = ()
    base: list[Any] = field(default_factory=list)
    related: list[list[Any]] = field(default_factory=list)

    def include(self, batch: list[Model]) -> None:
        if self.rel_chain and not self.related:
            self.related = [[] for _ in self.rel_chain]
        apply_fetch_mode_to_models(
            batch, self.fetch_mode, self.rel_chain, base_peers=self.base, rel_peers=self.related
        )


def _compile_async_combined_read(
    qs: QuerySet, plan: Any, conn: Any, *, use_compiler: bool, count: bool
) -> tuple[bool, str, tuple[Any, ...] | None]:
    if use_compiler:
        query = build_combinator_django_query(qs)
        compiler = query.get_compiler(connection=conn)
        try:
            statement, params = compiler.as_sql()
        except EmptyResultSet:
            return True, "", ()
        if count:
            statement = f"SELECT COUNT(*) FROM ({statement}) subquery"
        elif qs._native_select_related and any(
            branch.annotation_select for branch in query.combined_queries
        ):
            return False, "", None
        return False, statement, _PgCursorParams(params)

    if count:
        error, empty, statement, params = _compile_combinator_count(qs, plan, "postgresql")
    else:
        error, empty, statement, params = plan.compile_select("postgresql")
    if error is not None:
        _raise_combinator_compile_error(error)
    return empty, statement, () if empty else _resolve_wire_params(params, conn)


async def _prefetch_first_async_batch(
    qs: QuerySet,
    result: list[Model],
    target: _AsyncExecTarget,
    chunk_size: int | None,
    peers: _AsyncIteratorPeers | None,
    *,
    cursor_open: bool = False,
) -> bool:
    batch = result
    if chunk_size is not None and len(result) > chunk_size:
        batch = result[:chunk_size]
    if peers is not None:
        peers.include(batch)
    ok, reason = await _run_async_prefetch_related(
        batch, qs._prefetch_related_lookups, qs.db, target
    )
    if ok:
        return True
    _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "prefetch_related")
    if not cursor_open:
        return False
    await _prefetch_iterator_batch_with_django(qs, batch)
    return True


def _is_custom_field_lookup(lookup: Lookup) -> bool:
    if not isinstance(lookup.lhs, Col) or not lookup.rhs_is_direct_value():
        return False
    field = lookup.lhs.target
    if isinstance(field, models.ForeignKey):
        field = field.target_field
    return not _is_standard_field_class(field) and (
        type(lookup).__module__ == "django.db.models.lookups"
        or (field.unique and isinstance(lookup, (Exact, In)))
    )


def _is_compilable_pg_expression(expr: Any) -> bool:
    while type(expr) in (KeyTransform, KeyTextTransform) or (
        isinstance(expr, models.Transform)
        and type(expr).__module__.startswith("django.contrib.postgres.fields.")
    ):
        expr = expr.lhs
    if type(expr) in (JSONArray, JSONObject) or (
        type(expr) is models.Case and type(expr._output_field_or_none) is models.JSONField
    ):
        return True
    if type(expr) is not Col:
        return False
    field = expr.target
    return (
        type(field) in (models.JSONField, models.BinaryField, models.GenericIPAddressField, models.TimeField)
        or _is_standard_pg_array_field(field)
        or _is_standard_pg_range_field(field)
        or _is_standard_pg_hstore_field(field)
    )


def _is_compilable_field_lookup(lookup: Any) -> bool:
    if not isinstance(lookup, Lookup):
        return False
    if _is_custom_field_lookup(lookup):
        return True
    if isinstance(lookup, In) and type(lookup.rhs) is models.ExpressionList:
        return True
    if type(lookup.lhs) in (Col, ColPairs) and isinstance(lookup.rhs, BaseExpression):
        if any(type(node) is sql.Query and not node.extra for node in lookup.rhs.flatten()):
            return True
    if type(lookup) is Exact and lookup.rhs is True:
        lhs = lookup.lhs.expression if type(lookup.lhs) is NegatedExpression else lookup.lhs
        if type(lhs) is models.Exists:
            query = lhs.query
            return getattr(query, "_stochelo_fallback_reason", None) in (
                "has_joins_or_relations", "grouped_projection",
            ) or any(_is_compilable_field_lookup(child) for child in query.where.leaves())
    if isinstance(lookup.lhs, (Extract, TruncDate, TruncTime)):
        return (
            type(lookup.lhs).__module__ == "django.db.models.functions.datetime"
            and lookup.rhs_is_direct_value()
        )
    if not _is_compilable_pg_expression(lookup.lhs):
        return False
    rhs = lookup.rhs
    return (
        lookup.rhs_is_direct_value()
        or type(rhs) in (Value, Col, Cast, models.ExpressionList, models.Subquery, sql.Query)
        or (type(rhs) is models.Func and rhs.extra.get("function") == "ARRAY")
        or _is_compilable_pg_expression(rhs)
    )


def _has_compilable_filter(query: sql.Query) -> bool:
    reason = getattr(query, "_stochelo_fallback_reason", None)
    if query.combinator:
        return False
    if reason in ("distinct_on_fields", "custom_integer_conversion", "numeric_literal_ordering"):
        return True
    if reason not in ("has_unsupported_lookup", "has_annotations_or_expressions"):
        return False
    if any(
        has_typed_literal(expr, include_strings=True)
        for expr in (*query.annotations.values(), *query.order_by, *query.where.leaves())
    ):
        return True
    if reason == "has_annotations_or_expressions" and (
        query.where.contains_over_clause or query.where.contains_aggregate
    ):
        return True
    return any(_is_compilable_field_lookup(lookup) for lookup in query.where.leaves())


def _is_compilable_set_branch(query: sql.Query) -> bool:
    if type(query) not in (sql.Query, CombinedProjectionQuery) and not is_tracked_query(query):
        return False
    if query.extra or query.select_for_update:
        return False
    if query.combinator:
        return all(_is_compilable_set_branch(branch) for branch in query.combined_queries)
    reason = getattr(query, "_stochelo_fallback_reason", None)
    return reason in (None, "has_joins_or_relations") or _has_compilable_filter(query)


def _is_compiled_aggregate_projection(qs: QuerySet, *, collection_aggregate: bool = False) -> bool:
    query = qs._query
    if type(qs) is not QuerySet or type(query) not in (sql.Query, CombinedProjectionQuery) or query.extra:
        return False
    reason = getattr(query, "_stochelo_fallback_reason", None)
    multiple_parents = (
        len(qs.model._meta.parents) > 1
        and not qs.model._meta.proxy
        and not query.combinator
        and getattr(qs, "_native_fallback_reason", None) == "model_inheritance_or_proxy"
        and not query.select_for_update
    )
    joined = multiple_parents or (
        reason in ("has_joins_or_relations", "model_inheritance_or_proxy")
        and not query.combinator
        and not qs.model._meta.parents
        and not qs.model._meta.proxy
    )
    locked = (
        query.select_for_update
        and not query.combinator
        and (
            reason == "select_for_update"
            or (
                reason == "has_annotations_or_expressions"
                and any(expr.contains_over_clause for expr in query.annotations.values())
            )
        )
    )
    compiled_filter = _has_compilable_filter(query)
    combined = (
        query.combinator
        and reason in ("has_joins_or_relations", "has_unsupported_lookup", "has_annotations_or_expressions")
        and _is_compilable_set_branch(query)
    )
    projected_aggregate = (
        reason == "has_annotations_or_expressions"
        and not query.combinator
        and qs._fields is not None
        and any(expr.contains_aggregate for expr in query.annotation_select.values())
    )
    if (query.distinct_fields or query.select_for_update) and not (
        joined or locked or compiled_filter or combined or projected_aggregate
    ):
        return False
    grouped = (
        reason == "grouped_default_ordering"
        and (query.group_by is not None or query.where.contains_over_clause)
    ) or (
        reason == "has_annotations_or_expressions"
        and not query.combinator
        and (
            (collection_aggregate and bool(query.annotations))
            or has_set_returning_rows(query)
            or (
                query.group_by is True
                and bool(query.order_by)
                and any(type(expr) in SUPPORTED_AGG_TYPES for expr in query.annotation_select.values())
            )
            or any(
                type(node) in (PgArrayAgg, PgJSONBAgg, JSONArray)
                or (type(node) in SUPPORTED_AGG_TYPES and node.filter is not None)
                for expr in query.annotation_select.values()
                for node in expr.flatten()
            )
            or (
                bool(query.group_by)
                and any(expr.contains_over_clause for expr in query.annotations.values())
            )
            or any(
                type(node) is sql.Query and (node.group_by or node.where.contains_aggregate)
                for expr in (*query.annotation_select.values(), *query.where.leaves())
                if isinstance(expr, BaseExpression)
                for node in expr.flatten()
            )
        )
    )
    if qs._iterable_class is ModelIterable:
        if multiple_parents:
            return (
                _has_standard_model_methods(qs.model)
                and not models.signals.pre_init.has_listeners(qs.model)
                and not models.signals.post_init.has_listeners(qs.model)
            )
        if not (grouped or joined or locked or compiled_filter or combined):
            return False
        schema = get_native_schema(qs.model)
        return schema is not None and can_hydrate_model_natively(schema)
    if qs._iterable_class not in (
        ValuesIterable, ValuesListIterable, FlatValuesListIterable, NamedValuesListIterable
    ):
        return False
    if query.combinator:
        return reason == "combined_projection" or combined
    if grouped or joined or locked or compiled_filter or projected_aggregate:
        return True
    if reason == "composite_bulk_projection":
        return qs._iterable_class is ValuesListIterable
    if (
        reason == "has_annotations_or_expressions"
        and qs._iterable_class in (ValuesListIterable, NamedValuesListIterable)
        and query.annotation_select
        and any(isinstance(expr, ColPairs) for expr in query.select)
        and all(isinstance(expr, (Col, ColPairs)) for expr in query.annotation_select.values())
    ):
        return True
    if reason in (
        "masked_subquery_ordering", "grouped_expression_ordering", "grouped_projection"
    ):
        return isinstance(query.group_by, tuple) and bool(query.group_by)
    return (
        reason == "ungrouped_aggregate"
        and query.group_by == ()
        and bool(query.select or query.annotation_select)
    )


async def _compiled_aggregate_target(
    qs: QuerySet, *, collection_aggregate: bool = False
) -> _AsyncExecTarget | None:
    if not _is_compiled_aggregate_projection(qs, collection_aggregate=collection_aggregate):
        return None
    target, _ = await _resolve_async_pg_target(qs)
    return target if target is not None and target.in_transaction else None


def _async_compiler_connection(query: sql.Query, target: _AsyncExecTarget) -> Any:
    if not query.select_for_update:
        return target.conn
    from copy import copy

    conn = copy(target.conn)
    conn.get_autocommit = lambda: not target.in_transaction
    return conn


async def _execute_compiled_projection(
    qs: QuerySet,
    target: _AsyncExecTarget,
    query: sql.Query,
    iterator_cursor: "_AsyncLockingCursor | None" = None,
    *,
    record_execution: bool = True,
) -> tuple[bool, list[Any] | None]:
    await _ensure_async_pg_version(target, compiler_connection=target.conn)
    compiler = query.get_compiler(connection=_async_compiler_connection(query, target))
    try:
        statement, params = compiler.as_sql()
    except EmptyResultSet:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, []

    if iterator_cursor is not None and query.select_for_update:
        statement, params = await iterator_cursor.fetch_sql(
            target, statement, _PgCursorParams(params)
        )
    result = await _target_exec_values_list(
        target, statement, tuple(params), bytes([_PG_CURSOR_COLUMN]) * compiler.col_count, flat=False
    )
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, None
    if record_execution:
        _record_target_wire_execution(target)
    names = qs._native_select_keys
    if not query.combinator or qs._native_combinator_plan is None:
        if compiler.has_extra_select:
            result = [row[:compiler.col_count] for row in result]
        names = tuple(query.selected or (*query.values_select, *query.annotation_select))
        if qs._iterable_class is NamedValuesListIterable and qs._fields:
            names = qs._fields
    rows = compiler.results_iter(results=(result,), tuple_expected=True)
    if qs._iterable_class is ModelIterable:
        fields = compiler.klass_info["select_fields"]
        attnames = tuple(compiler.select[i][0].target.attname for i in fields)
        converted = list(rows)
        model_rows = converted
        annotations = compiler.annotation_col_map or {}
        if query.extra_select or "pk" in query.annotation_select:
            positions = (*fields, *annotations.values())
            model_rows = [tuple(row[i] for i in positions) for row in converted]
        mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        objects = hydrate_models_from_db(
            qs.model, qs.db, attnames, [False] * compiler.col_count, model_rows,
            ann_aliases=tuple(annotations),
            fetch_mode=mode,
        )
        if query.select_related:
            args = (mode,) if HAS_FETCH_MODES else ()
            populators = get_related_populators(compiler.klass_info, compiler.select, qs.db, *args)
            for row, obj in zip(converted, objects, strict=True):
                for populator in populators:
                    populator.populate(row, obj)
        if objects and qs._known_related_objects:
            _apply_known_related_objects(qs, objects)
        return True, objects
    if qs._iterable_class is FlatValuesListIterable:
        return True, [row[0] for row in rows]
    if qs._iterable_class is ValuesIterable:
        return True, [{name: row[i] for i, name in enumerate(names)} for row in rows]
    if qs._iterable_class is NamedValuesListIterable:
        row_type = create_namedtuple_class(*names)
        return True, [tuple.__new__(row_type, row) for row in rows]
    return True, list(rows)


async def _try_async_wire_combinator_select(
    qs: QuerySet,
    comb_plan: Any,
    *,
    prefetch_chunk_size: int | None,
    iterator_peers: _AsyncIteratorPeers | None,
) -> tuple[bool, list[Any] | None]:
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if schema is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, None

    iterable_cls = ValuesListIterable if qs._native_tuple_packs else qs._iterable_class
    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        FlatValuesListIterable,
        ValuesListIterable,
        NamedValuesListIterable,
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_iterable")
        return False, None

    if iterable_cls is ModelIterable and not can_hydrate_model_natively(schema):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_model_hydration")
        return False, None

    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, None
    conn = target.conn

    if iterable_cls is ModelIterable and qs._prefetch_related_lookups:
        ok, reason = _preflight_async_prefetch_lookups(
            qs.model, schema, qs._prefetch_related_lookups, target
        )
        if not ok:
            _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "prefetch_related")
            return False, None

    extend_ordering = _can_extend_combined_ordering(qs)
    use_compiler = await _needs_async_combined_compiler(comb_plan, target) or extend_ordering
    if not use_compiler and _has_combinator_order_error(qs, "postgresql"):
        if qs._fields is not None and not schema.has_unsupported_default_ordering:
            from django.db import DatabaseError

            raise DatabaseError(
                "ORDER BY term does not match any column in the result set."
            )
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, None

    if _needs_django_combined_projection(qs):
        return await _execute_compiled_projection(qs, target, build_combinator_django_query(qs))

    is_empty, sql_str, resolved_params = _compile_async_combined_read(
        qs, comb_plan, conn, use_compiler=use_compiler, count=False
    )

    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, []

    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

    joins_by_key = getattr(qs, "_native_joins", {})

    if iterable_cls is ModelIterable:
        ann_aliases, _ = _selected_model_ann_items(qs)
        fetch_mode = None if iterator_peers is not None else getattr(qs, "_fetch_mode", None)
        if ann_aliases or qs._native_deferred[0] or qs._native_select_related:
            exec_items = qs._native_select_items
            rel_offsets = []
            if qs._native_select_related:
                columns, rel_offsets = _combined_related_columns(qs, joins_by_key)
                if any(
                    not can_hydrate_model_natively(edge.target_schema)
                    for _, edge, *_ in rel_offsets
                ):
                    _ASYNC_WIRE_TELEMETRY.record_fallback("custom_model_hydration")
                    return False, None
                exec_items = tuple(("col", ref) for ref in columns)
            ok, spec, reason = _projected_model_select_spec(
                qs.model, qs.db, schema, conn, sql_str, resolved_params, exec_items, joins_by_key,
                _combined_model_attnames(qs) + ann_aliases, rel_offsets, fetch_mode,
            )
            if not ok or spec is None:
                _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "non_primitive_or_converter")
                return False, None
            if iterator_peers is not None:
                iterator_peers.rel_chain = spec.get("rel_chain", ())
            result = await _exec_async_model_select_spec(spec, target)
        else:
            eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
                schema, conn, allow_cursor=True
            )
            if not eligible:
                _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return False, None
            result = await _target_exec_models(
                target, sql_str, resolved_params, qs.model, qs.db, schema.attnames,
                coercions_b, use_inline,
            )
            if result is not None and custom_converters:
                _apply_model_attr_converters_fast(result, schema.attnames, custom_converters, conn)
            if result and fetch_mode is not None:
                apply_fetch_mode_to_models(result, fetch_mode)
        if result and qs._known_related_objects:
            _apply_known_related_objects(qs, result)
        if result and qs._prefetch_related_lookups:
            if not await _prefetch_first_async_batch(
                qs, result, target, prefetch_chunk_size, iterator_peers
            ):
                return False, None
    else:
        exec_items = qs._native_select_items
        visible_cols = qs._native_combinator_visible_cols
        v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items[:visible_cols], joins_by_key, conn, allow_cursor=True
        )
        if visible_cols is not None:
            coercions_b += bytes(len(exec_items) - visible_cols)
        expanded_tuple = (
            iterable_cls in (ValuesListIterable, NamedValuesListIterable)
            and comb_plan.has_distinct_order_columns()
        )
        if expanded_tuple:
            coercions_b += bytes([_PG_CURSOR_COLUMN])
        if not v_eligible:
            _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        if iterable_cls is ValuesIterable:
            result = await _target_exec_values(
                target,
                sql_str,
                resolved_params,
                qs._native_select_keys,
                coercions_b,
            )
            if result is not None and custom_converters:
                _apply_values_dict_converters_fast(
                    result, qs._native_select_keys, custom_converters, conn
                )
        elif iterable_cls is FlatValuesListIterable:
            result = await _target_exec_values_list(
                target,
                sql_str,
                resolved_params,
                coercions_b,
                True,
            )
            if result is not None and custom_converters:
                result = _apply_flat_converters_fast(result, custom_converters[0], conn)
        else:
            result = await _target_exec_values_list(
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
            )
            width = visible_cols or len(exec_items)
            if result and len(result[0]) > width:
                result = [row[:width] for row in result]
            if result is not None and custom_converters:
                result = _apply_row_converters_fast(result, custom_converters, conn)
            if result is not None and iterable_cls is NamedValuesListIterable:
                tuple_cls = create_namedtuple_class(*qs._native_select_keys)
                result = hydrate_named_values_list(tuple_cls, [False] * width, result)

    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, None

    if qs._native_tuple_packs:
        result = _pack_projection_rows(qs, result)
    _record_target_wire_execution(target)
    return True, result


async def _try_async_wire_combinator_count(
    qs: QuerySet,
    comb_plan: Any,
) -> tuple[bool, int]:
    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, 0
    conn = target.conn

    use_compiler = await _needs_async_combined_compiler(comb_plan, target)
    is_empty, sql_str, resolved_params = _compile_async_combined_read(
        qs, comb_plan, conn,
        use_compiler=use_compiler or _needs_django_combined_count(qs, comb_plan),
        count=True,
    )

    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, 0

    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, 0

    result = await _target_exec_count(target, sql_str, resolved_params)
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, 0

    _record_target_wire_execution(target)
    return True, int(result)


def _compile_async_combined_exists(
    qs: QuerySet, plan: Any, conn: Any
) -> tuple[bool, str, tuple[Any, ...] | None]:
    projection = _union_exists_projection(qs, plan) if plan is not None else None
    if projection is None:
        query = get_exists_query(build_combinator_django_query(qs))
        try:
            sql, params = query.get_compiler(connection=conn).as_sql()
        except EmptyResultSet:
            return True, "", ()
        return False, sql, _PgCursorParams(params)
    error, empty, sql, params = _compile_combinator_exists(qs, plan, "postgresql", projection)
    if error is not None:
        _raise_combinator_compile_error(error)
    return empty, sql, () if empty else _resolve_wire_params(params, conn)


async def _try_async_wire_combinator_exists(
    qs: QuerySet,
    comb_plan: Any,
) -> tuple[bool, bool]:
    plan = _combinator_exists_plan(qs, comb_plan)

    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, False
    conn = target.conn

    if await _needs_async_combined_compiler(plan if plan is not None else comb_plan, target):
        plan = None

    is_empty, sql_str, resolved_params = _compile_async_combined_exists(qs, plan, conn)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return True, False

    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, False

    result = await _target_exec_exists(target, sql_str, resolved_params)
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, False

    _record_target_wire_execution(target)
    return True, bool(result)


@dataclass(slots=True)
class _AsyncLockingCursor:
    chunk_size: int
    name: str = field(default_factory=lambda: f"stochelo_lock_{next(_LOCK_CURSOR_COUNTER)}")
    target: _AsyncExecTarget | None = None

    async def fetch_sql(
        self, target: _AsyncExecTarget, sql: str, params: tuple[Any, ...]
    ) -> tuple[str, tuple[Any, ...]]:
        if self.target is None:
            self.target = target
            result = await _target_exec_write(
                target, f"DECLARE {self.name} NO SCROLL CURSOR FOR {sql}", params, mark_rollback=False
            )
            if result is None or target.last_short_circuited:
                raise NotSupportedError("Could not open the select_for_update() cursor.")
        elif (
            target.tx_state is not self.target.tx_state
            or target.rust_session is not self.target.rust_session
        ):
            raise TransactionManagementError("Cannot move a locking iterator between transactions.")
        return f"FETCH FORWARD {self.chunk_size} FROM {self.name}", ()

    async def close(self, *, exhausted: bool = False) -> None:
        target = self.target
        if target is None:
            return
        self.target = None
        state = target.tx_state
        if state is not None:
            if state.tx is None or state.tx.is_closed or state.requires_rollback:
                return
        elif target.conn.needs_rollback or target.rust_session.transaction_state != (True, False):
            return
        if exhausted or await _target_exec_exists(
            target, "SELECT 1 FROM pg_catalog.pg_cursors WHERE name = %s", (self.name,)
        ):
            await _target_exec_write(target, f"CLOSE {self.name}", (), mark_rollback=False)


async def try_async_wire_select(
    qs: QuerySet,
    *,
    prefetch_chunk_size: int | None = None,
    iterator_peers: _AsyncIteratorPeers | None = None,
    iterator_cursor: _AsyncLockingCursor | None = None,
) -> tuple[bool, list[Any] | None]:
    from stochelo.patch import _should_bypass_unprobed_read

    if not _is_async_wire_active() or _should_bypass_unprobed_read():
        return False, None

    comb_plan = getattr(qs, "_native_combinator_plan", None)
    if comb_plan is not None:
        return await _try_async_wire_combinator_select(
            qs, comb_plan, prefetch_chunk_size=prefetch_chunk_size, iterator_peers=iterator_peers
        )

    qs = _prepare_async_queryset(qs, "_fetch_all")
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        target = await _compiled_aggregate_target(qs)
        if target is not None:
            prefetch = qs._iterable_class is ModelIterable and qs._prefetch_related_lookups
            if prefetch:
                supported, reason = _preflight_async_prefetch_lookups(
                    qs.model, get_native_schema(qs.model), qs._prefetch_related_lookups, target
                )
                if not supported:
                    _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "prefetch_related")
                    return False, None
            ok, rows = await _execute_compiled_projection(
                qs, target, qs._query.clone(), iterator_cursor
            )
            if ok and rows and prefetch:
                if not await _prefetch_first_async_batch(
                    qs, rows, target, prefetch_chunk_size, iterator_peers,
                    cursor_open=iterator_cursor is not None and iterator_cursor.target is not None,
                ):
                    return False, None
            return ok, rows
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, None

    if schema.is_mti and not schema.parent_joins:
        _ASYNC_WIRE_TELEMETRY.record_fallback("mti_model")
        return False, None

    if getattr(qs, "_native_has_outer_ref", False):
        _ASYNC_WIRE_TELEMETRY.record_fallback("has_outer_ref")
        return False, None

    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    if schema.has_unsupported_default_ordering and not order_explicit:
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, None

    iterable_cls = ValuesListIterable if qs._native_tuple_packs else qs._iterable_class
    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        FlatValuesListIterable,
        ValuesListIterable,
        NamedValuesListIterable,
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_iterable")
        return False, None

    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, None
    conn = target.conn

    prefetch_lookups = tuple(qs._prefetch_related_lookups) if iterable_cls is ModelIterable else ()
    if prefetch_lookups:
        ok_pre, pre_reason = _preflight_async_prefetch_lookups(qs.model, schema, prefetch_lookups, target)
        if not ok_pre:
            _ASYNC_WIRE_TELEMETRY.record_fallback(pre_reason or "prefetch_related")
            return False, None

    joins_by_key: dict[str, JoinEdge] = getattr(qs, "_native_joins", {})
    select_related_keys: tuple[str, ...] = getattr(qs, "_native_select_related", ())
    if select_related_keys:
        plan, joins_by_key = attach_select_related_joins(qs, plan, joins_by_key)
    annotations = getattr(qs, "_native_annotations", {})
    selected_annotations = {k: v for k, v in annotations.items() if v.selected}
    deferred = getattr(qs, "_native_deferred", (frozenset(), True))

    for_update = getattr(qs, "_native_for_update", None)
    ok_fu, for_update_args, fu_reason = _resolve_async_for_update(
        for_update,
        target,
        iterable_cls,
        plan,
        select_related_keys,
        schema=schema,
        select_items=getattr(qs, "_native_select_items", ()),
    )
    if not ok_fu:
        _ASYNC_WIRE_TELEMETRY.record_fallback(fu_reason or "select_for_update")
        return False, None

    if (qs._fields is not None or selected_annotations) and query_uses_custom_json_decoder(schema, joins_by_key):
        from stochelo.patch import _build_django_query_from_native

        ok, rows = await _execute_compiled_projection(
            qs, target, _build_django_query_from_native(qs), iterator_cursor
        )
        if ok and rows and prefetch_lookups:
            if not await _prefetch_first_async_batch(
                qs, rows, target, prefetch_chunk_size, iterator_peers,
                cursor_open=iterator_cursor is not None and iterator_cursor.target is not None,
            ):
                return False, None
        return ok, rows

    if plan.has_distinct_on():
        validate_distinct_projection(qs)
        if plan.is_known_empty():
            validate_deferred_fields(qs, include_related=True)
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return True, []
        if not conn.features.can_distinct_on_fields:
            raise NotSupportedError(
                "DISTINCT ON fields is not supported by this database backend"
            )
        if plan.has_group_by() or getattr(qs, "_native_has_agg_annotations", False):
            raise NotImplementedError("annotate() + distinct(fields) is not implemented.")

    if iterable_cls is ModelIterable:
        qs_fetch_mode = getattr(qs, "_fetch_mode", None) if HAS_FETCH_MODES else None
        ok_spec, model_spec, spec_reason = await _prepare_async_model_select_spec(
            model=qs.model,
            db_alias=qs.db,
            plan=plan,
            schema=schema,
            joins_by_key=joins_by_key,
            select_related_keys=select_related_keys,
            selected_annotations=selected_annotations,
            deferred=deferred,
            order_explicit=order_explicit,
            order_joins=getattr(qs, "_native_order_joins", None),
            group_by_items=getattr(qs, "_native_group_by", ()),
            select_related_restricted=bool(
                getattr(qs, "_native_select_related_restricted", True)
            ),
            filtered_relations=getattr(qs, "_native_filtered_relations", None),
            target=target,
            for_update_args=for_update_args,
            fetch_mode=None if iterator_peers is not None else qs_fetch_mode,
            known_related_objects=qs._known_related_objects,
        )
        if not ok_spec or model_spec is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback(spec_reason or "async_wire_exec_fallback")
            return False, None

        if model_spec["is_empty"]:
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return True, []

        if iterator_peers is not None:
            iterator_peers.rel_chain = model_spec.get("rel_chain", ())
        if iterator_cursor is not None and for_update_args is not None:
            model_spec["sql"], model_spec["params"] = await iterator_cursor.fetch_sql(
                target, model_spec["sql"], model_spec["params"]
            )
        result = await _exec_async_model_select_spec(model_spec, target)
        if result is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
            return False, None

        if qs._known_related_objects and result:
            _apply_known_related_objects(qs, result)

        if prefetch_lookups and result:
            if not await _prefetch_first_async_batch(
                qs, result, target, prefetch_chunk_size, iterator_peers,
                cursor_open=iterator_cursor is not None and iterator_cursor.target is not None,
            ):
                return False, None

        _record_target_wire_execution(target)
        return True, result

    for ann in annotations.values():
        if ann.agg is not None and ann.agg.bit_agg_name is not None:
            validate_bit_agg_features(
                ann.agg.bit_agg_name, ann.agg.bit_agg_has_default, conn
            )
    exec_items = qs._native_select_items
    exec_plan, joins_by_key = attach_default_ordering_joins(
        plan,
        schema,
        joins_by_key,
        order_explicit,
        getattr(qs, "_native_order_joins", None),
    )
    if for_update_args is not None:
        fu_nowait, fu_skip, fu_nokey, fu_of = for_update_args
        exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)
    function_flags = exec_plan.function_flags()
    if function_flags and await _validate_async_function_features(function_flags, target):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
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

    v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
        schema, exec_items, joins_by_key, conn, allow_cursor=True
    )
    if not v_eligible:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

    if iterator_cursor is not None and for_update_args is not None:
        sql_str, resolved_params = await iterator_cursor.fetch_sql(target, sql_str, resolved_params)
    if iterable_cls is ValuesIterable:
        result = await _target_exec_values(
            target,
            sql_str,
            resolved_params,
            qs._native_select_keys,
            coercions_b,
        )
        if result is not None and custom_converters:
            _apply_values_dict_converters_fast(
                result, qs._native_select_keys, custom_converters, conn
            )
    elif iterable_cls is FlatValuesListIterable:
        result = await _target_exec_values_list(
            target,
            sql_str,
            resolved_params,
            coercions_b,
            True,
        )
        if result is not None and custom_converters:
            result = _apply_flat_converters_fast(result, custom_converters[0], conn)
    elif iterable_cls is NamedValuesListIterable:
        raw_rows = await _target_exec_values_list(
            target,
            sql_str,
            resolved_params,
            coercions_b,
            False,
        )
        if raw_rows is None:
            result = None
        else:
            if custom_converters and raw_rows:
                raw_rows = _apply_row_converters_fast(raw_rows, custom_converters, conn)
            tuple_cls = create_namedtuple_class(*qs._native_select_keys)
            result = hydrate_named_values_list(
                tuple_cls, [False] * len(qs._native_select_keys), raw_rows
            )
    else:
        result = await _target_exec_values_list(
            target,
            sql_str,
            resolved_params,
            coercions_b,
            False,
        )
        if result and len(result[0]) > len(exec_items):
            result = [row[:len(exec_items)] for row in result]
        if result is not None and custom_converters:
            result = _apply_row_converters_fast(result, custom_converters, conn)

    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, None

    if qs._native_tuple_packs:
        result = _pack_projection_rows(qs, result)
    _record_target_wire_execution(target)
    return True, result


async def try_async_wire_count(qs: QuerySet) -> tuple[bool, int]:
    if not _is_async_wire_active():
        return False, 0

    comb_plan = getattr(qs, "_native_combinator_plan", None)
    if comb_plan is not None:
        return await _try_async_wire_combinator_count(qs, comb_plan)

    qs = _prepare_async_queryset(qs, "count")
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        target = await _compiled_aggregate_target(qs)
        if target is not None:
            from stochelo.patch import _aggregate_query

            query = _aggregate_query(qs._query.clone(), {"__count": models.Count("*")}, target.conn.alias)
            result = await _execute_compiled_aggregate(target, query)
            return True, result["__count"]
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, 0

    validate_deferred_fields(qs)
    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    unsupported_order = schema.has_unsupported_default_ordering and not order_explicit
    if (
        unsupported_order
        and (plan.is_sliced() or plan.has_distinct_on() or has_set_returning_default(qs))
        and (not plan.has_group_by() or plan.is_distinct())
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, 0

    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, 0
    if unsupported_order and not plan.has_group_by() and not plan.is_distinct():
        from stochelo.patch import _django_aggregate_query

        query = _django_aggregate_query(qs, {"__count": models.Count("*")})
        result = await _execute_compiled_aggregate(target, query)
        return True, result["__count"]
    conn = target.conn

    if plan.has_distinct_on():
        validate_distinct_projection(qs)
        if plan.is_known_empty():
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return True, 0
        if not conn.features.can_distinct_on_fields:
            raise NotSupportedError(
                "DISTINCT ON fields is not supported by this database backend"
            )
        if plan.has_group_by() or getattr(qs, "_native_has_agg_annotations", False):
            raise NotImplementedError("annotate() + distinct(fields) is not implemented.")

    exec_plan = plan
    distinct_aliases = exec_plan.distinct_on_aliases()
    if distinct_aliases and qs._fields is None:
        ann_select_items_cnt: list[tuple[str, Any]] = []
        annotations_cnt = getattr(qs, "_native_annotations", {})
        for alias in distinct_aliases:
            ann = annotations_cnt.get(alias)
            if ann is not None and ann.scalar is not None:
                ann_select_items_cnt.append(("expr", (alias, ann.scalar)))
        if ann_select_items_cnt:
            exec_plan = exec_plan.with_select_items(
                _to_rust_select_items(tuple(ann_select_items_cnt))
            )
    elif plan.is_distinct() and not plan.has_distinct_on() and qs._fields is None:
        projected = prepare_distinct_model_projection(qs, exec_plan, exists=False)
        if projected is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("has_unsupported_lookup")
            return False, 0
        exec_plan = projected
    exec_plan = prepare_count_plan(qs, exec_plan)

    function_flags = count_function_flags(qs, exec_plan)
    if function_flags & FUNCTION_ANY_VALUE:
        retained = exec_plan.function_flags(
            plan.is_distinct(), plan.is_sliced() or django.VERSION >= (6, 1)
        )
        if not retained & FUNCTION_ANY_VALUE:
            function_flags &= ~FUNCTION_ANY_VALUE
    try:
        if function_flags and await _validate_async_function_features(function_flags, target):
            exec_plan = exec_plan.with_pg_legacy_uuid4()
    except NotSupportedError:
        from stochelo.patch import _django_aggregate_query

        query = _django_aggregate_query(qs, {"__count": models.Count("*")})
        result = await _execute_compiled_aggregate(target, query)
        return True, result["__count"]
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

    result = await _target_exec_count(target, sql_str, params)
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, 0

    _record_target_wire_execution(target)
    return True, int(result)


async def try_async_wire_exists(qs: QuerySet) -> tuple[bool, bool]:
    if not _is_async_wire_active():
        return False, False

    comb_plan = getattr(qs, "_native_combinator_plan", None)
    if comb_plan is not None:
        return await _try_async_wire_combinator_exists(qs, comb_plan)

    qs = _prepare_async_queryset(qs, "exists")
    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        target = await _compiled_aggregate_target(qs)
        if target is not None:
            query = get_exists_query(qs._query)
            await _ensure_async_pg_version(target, compiler_connection=target.conn)
            try:
                conn = _async_compiler_connection(query, target)
                statement, params = query.get_compiler(connection=conn).as_sql()
            except EmptyResultSet:
                record_native_execution(empty_short_circuit=True)
                _ASYNC_WIRE_TELEMETRY.record_execution()
                record_external_wire_execution()
                return True, False
            result = await _target_exec_exists(target, statement, _PgCursorParams(params))
            if result is not None:
                _record_target_wire_execution(target)
                return True, bool(result)
        _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
        return False, False

    validate_deferred_fields(qs)
    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    if (
        schema.has_unsupported_default_ordering
        and not order_explicit
        and (plan.is_sliced() or plan.has_distinct_on() or has_set_returning_default(qs))
        and not plan.has_group_by()
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_default_ordering")
        return False, False

    target, reason = await _resolve_async_pg_target(qs)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return False, False
    conn = target.conn

    for_update = getattr(qs, "_native_for_update", None)
    ok_fu, for_update_args, fu_reason = _resolve_async_for_update(
        for_update,
        target,
        qs._iterable_class,
        plan,
        getattr(qs, "_native_select_related", ()),
        schema=schema,
        select_items=getattr(qs, "_native_select_items", ()),
        for_exists=True,
    )
    if not ok_fu:
        _ASYNC_WIRE_TELEMETRY.record_fallback(fu_reason or "select_for_update")
        return False, False

    if plan.has_distinct_on():
        validate_distinct_projection(qs)
        if plan.is_known_empty():
            if plan.is_sliced():
                validate_deferred_fields(qs, include_related=True)
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return True, False
        if not conn.features.can_distinct_on_fields:
            raise NotSupportedError(
                "DISTINCT ON fields is not supported by this database backend"
            )
        if plan.has_group_by() or getattr(qs, "_native_has_agg_annotations", False):
            raise NotImplementedError("annotate() + distinct(fields) is not implemented.")

    exec_plan = prepare_exists_plan(qs, plan)
    if exec_plan is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("has_unsupported_lookup")
        return False, False

    if for_update_args is not None:
        fu_nowait, fu_skip, fu_nokey, fu_of = for_update_args
        exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)
    function_flags = exec_plan.exists_function_flags()
    if function_flags and await _validate_async_function_features(function_flags, target):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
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

    result = await _target_exec_exists(target, sql_str, params)
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return False, False

    _record_target_wire_execution(target)
    return True, bool(result)


async def patched_aget_impl(self: QuerySet, orig_aget: Any, *args: Any, **kwargs: Any) -> Any:
    if not _has_standard_read_methods(self, "get"):
        return await orig_aget(self, *args, **kwargs)
    self = _prepare_async_queryset(self, "get")
    if _is_async_wire_active():
        comb_plan = getattr(self, "_native_combinator_plan", None)
        if comb_plan is not None or (
            type(self._query) is sql.Query
            and self._query.combinator
            and _is_compiled_aggregate_projection(self)
        ):
            if args or kwargs:
                operation = self._native_combinator_op if comb_plan is not None else self._query.combinator
                raise NotSupportedError(
                    "Calling QuerySet.get(...) with filters after %s() is not supported." % operation
                )
            clone = self._chain()
            sliced = comb_plan.is_sliced() if comb_plan is not None else self._query.is_sliced
            if not sliced and (comb_plan is not None or not self._query.distinct_fields):
                clone = clone.order_by()
            clone = clone[:MAX_GET_RESULTS]
            ok, rows = await try_async_wire_select(clone)
            if ok and rows is not None:
                num = len(rows)
                if num == 1:
                    return rows[0]
                if not num:
                    raise self.model.DoesNotExist(
                        f"{self.model._meta.object_name} matching query does not exist."
                    )
                returned_desc = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
                raise self.model.MultipleObjectsReturned(
                    f"get() returned more than one {self.model._meta.object_name} -- "
                    f"it returned {returned_desc}!"
                )
        elif (
            getattr(self, "_native_plan", None) is not None
            or _is_compiled_aggregate_projection(self)
        ):
            clone = self.filter(*args, **kwargs)
            plan = getattr(clone, "_native_plan", None)
            if plan is not None or _is_compiled_aggregate_projection(clone):
                if plan is None:
                    if can_clear_get_ordering(clone._query):
                        clone = clone.order_by()
                    clone._query.set_limits(high=MAX_GET_RESULTS)
                else:
                    if can_clear_native_get_ordering(plan):
                        clone = clone.order_by()
                    clone = clone[:MAX_GET_RESULTS]
                ok, rows = await try_async_wire_select(clone)
                if ok and rows is not None:
                    num = len(rows)
                    if num == 1:
                        return rows[0]
                    if not num:
                        raise self.model.DoesNotExist(
                            f"{self.model._meta.object_name} matching query does not exist."
                        )
                    returned_desc = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
                    raise self.model.MultipleObjectsReturned(
                        f"get() returned more than one {self.model._meta.object_name} -- "
                        f"it returned {returned_desc}!"
                    )
    return await orig_aget(self, *args, **kwargs)


async def patched_acount_impl(self: QuerySet, orig_acount: Any) -> int:
    if not _has_standard_qs_methods(self, ("count",)):
        return await orig_acount(self)
    if self._result_cache is not None:
        return len(self._result_cache)
    if _is_async_wire_active():
        ok, count_val = await try_async_wire_count(self)
        if ok:
            return count_val
    return await orig_acount(self)


async def patched_aexists_impl(self: QuerySet, orig_aexists: Any) -> bool:
    if not _has_standard_qs_methods(self, ("exists",)):
        return await orig_aexists(self)
    if self._result_cache is not None:
        return bool(self._result_cache)
    if _is_async_wire_active():
        ok, exists_val = await try_async_wire_exists(self)
        if ok:
            return exists_val
    return await orig_aexists(self)


def _ungrouped_first_last_preserves_ordering(qs: QuerySet, method: str) -> bool:
    if qs.ordered or (django.VERSION >= (6, 1) and not qs._query.default_ordering):
        return True
    qs._check_ordering_first_last_queryset_aggregation(method=method)
    return False


async def patched_afirst_impl(self: QuerySet, orig_afirst: Any) -> Any:
    if not _has_standard_read_methods(self, "first"):
        return await orig_afirst(self)
    cache = self._result_cache
    if cache is not None:
        from stochelo.patch import _first_last_preserves_ordering

        if _first_last_preserves_ordering(self, self.ordered):
            return cache[0] if cache else None
    self = _prepare_async_queryset(self, "first")
    if _is_async_wire_active():
        preserves_order = _native_first_last_preserves_ordering(self, "first")
        if getattr(self, "_native_combinator_plan", None) is not None:
            qs = self if preserves_order else _order_by_model_key(self)
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
        elif (
            getattr(self, "_native_plan", None) is not None
            or _is_compiled_aggregate_projection(self)
        ):
            if self._native_plan is None:
                preserves_order = _ungrouped_first_last_preserves_ordering(self, "first")
            elif not preserves_order and self._native_plan.has_group_by():
                _validate_group_ordering(self, "first")
            qs = self if preserves_order else _order_by_model_key(self)
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
    return await orig_afirst(self)


async def patched_alast_impl(self: QuerySet, orig_alast: Any) -> Any:
    if not _has_standard_read_methods(self, "last"):
        return await orig_alast(self)
    self = _prepare_async_queryset(self, "last")
    if _is_async_wire_active():
        preserves_order = _native_first_last_preserves_ordering(self, "last")
        if getattr(self, "_native_combinator_plan", None) is not None:
            qs = self.reverse() if preserves_order else _order_by_model_key(self, descending=True)
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
        elif (
            getattr(self, "_native_plan", None) is not None
            or _is_compiled_aggregate_projection(self)
        ):
            if self._native_plan is None:
                preserves_order = _ungrouped_first_last_preserves_ordering(self, "last")
            elif self._native_plan.is_force_empty() and not self._native_plan.is_sliced():
                validate_distinct_projection(self)
                return None
            elif not preserves_order and self._native_plan.has_group_by():
                _validate_group_ordering(self, "last")
            qs = self.reverse() if preserves_order else _order_by_model_key(self, descending=True)
            ok, rows = await try_async_wire_select(qs[:1])
            if ok and rows is not None:
                return rows[0] if rows else None
    return await orig_alast(self)


async def alist(qs: QuerySet) -> list[Any]:
    from stochelo.patch import _active_async_patch

    with _active_async_patch() as installed:
        if not installed:
            return [obj async for obj in qs]
        return await _alist(qs)


async def _alist(qs: QuerySet) -> list[Any]:
    if not _has_standard_qs_methods(qs, ("__aiter__", "_fetch_all")):
        return [obj async for obj in qs]
    if qs._result_cache is not None and (not qs._prefetch_related_lookups or qs._prefetch_done):
        return list(qs._result_cache)
    if _is_async_wire_active():
        ok, rows = await try_async_wire_select(qs)
        if ok and rows is not None:
            qs._result_cache = rows
            if qs._prefetch_related_lookups:
                qs._prefetch_done = True
            return list(rows)
    return [obj async for obj in qs]


def patched_aiter_impl(self: QuerySet, orig_aiter: Any):
    if not _has_standard_qs_methods(self, ("_fetch_all",)):
        return orig_aiter(self)

    async def generator():
        if self._result_cache is not None and (
            not self._prefetch_related_lookups or self._prefetch_done
        ):
            for item in self._result_cache:
                yield item
            return
        if _is_async_wire_active():
            ok, rows = await try_async_wire_select(self)
            if ok and rows is not None:
                self._result_cache = rows
                if self._prefetch_related_lookups:
                    self._prefetch_done = True
                for item in self._result_cache:
                    yield item
                return
        async for item in orig_aiter(self):
            yield item

    return generator()


@guard_async_fallback
async def _prefetch_iterator_batch_with_django(qs: QuerySet, batch: list[Model]) -> None:
    blocked = _guard_prefetch_fallback(qs)
    result = aprefetch_related_objects(batch, *qs._prefetch_related_lookups)
    if blocked:
        await _guard_routed_prefetch(result, blocked)
    else:
        await result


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
    if _is_async_wire_active():
        mode = getattr(self, "_fetch_mode", None)
        peers = None
        if self._iterable_class is ModelIterable and getattr(mode, "track_peers", False):
            peers = _AsyncIteratorPeers(mode)
        cursor = None
        if (
            (
                getattr(self, "_native_for_update", None) is not None
                or (
                    getattr(self._query, "select_for_update", False)
                    and _is_compiled_aggregate_projection(self)
                )
            )
            and not connections[self.db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
        ):
            cursor = _AsyncLockingCursor(operator.index(chunk_size))
        try:
            while True:
                ok, rows = await try_async_wire_select(
                    self,
                    prefetch_chunk_size=chunk_size,
                    iterator_peers=peers,
                    iterator_cursor=cursor,
                )
                if not ok or rows is None:
                    if cursor is not None and cursor.target is not None:
                        raise NotSupportedError(
                            "Cannot restart a locking iterator on another connection."
                        )
                    break
                lookups = (
                    self._prefetch_related_lookups if self._iterable_class is ModelIterable else ()
                )
                if len(rows) > chunk_size:
                    break
                if cursor is not None and len(rows) < chunk_size:
                    await cursor.close(exhausted=True)
                if peers is not None and not lookups:
                    peers.include(rows)
                for item in rows:
                    yield item
                if cursor is None or cursor.target is None:
                    return
        finally:
            if cursor is not None:
                await cursor.close()
        if ok and rows is not None:
            rows.reverse()
            for offset in range(0, len(rows), chunk_size):
                batch = [rows.pop() for _ in range(min(chunk_size, len(rows)))]
                if peers is not None and (offset or not lookups):
                    peers.include(batch)
                if lookups and offset:
                    target, reason = await _resolve_async_pg_target(self)
                    if target is not None:
                        ok, reason = await _run_async_prefetch_related(batch, lookups, self.db, target)
                    if target is None or not ok:
                        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "prefetch_related")
                        await _prefetch_iterator_batch_with_django(self, batch)
                for item in batch:
                    yield item
            return
    target_qs = self
    if not _shadow.use_stock_for_single_read() and has_native_join_filter(self):
        from stochelo.patch import _build_stock_queryset_for_read

        target_qs = _build_stock_queryset_for_read(self, "has_joins_or_relations")
        target_qs._query = with_native_join_guards(target_qs._query)
    async with aclosing(orig_aiterator(target_qs, chunk_size=chunk_size)) as stream:
        async for item in stream:
            yield item


async def _load_in_bulk_relations(
    rows: list[Model], field: models.ForeignKey, target: _AsyncExecTarget | None
) -> None:
    if target is not None and target.in_transaction:
        await _load_async_prefetch_key(rows, field.attname, {target.conn.alias: target})
    grouped: dict[str, list[tuple[Model, Any]]] = {}
    for obj in rows:
        if field.is_cached(obj):
            continue
        if field.attname not in obj.__dict__:
            await obj.arefresh_from_db(fields=[field.attname])
        key = getattr(obj, field.attname)
        if key is not None:
            alias = router.db_for_read(field.related_model, instance=obj)
            grouped.setdefault(alias, []).append((obj, key))

    for alias, pending in grouped.items():
        source = field.related_model._base_manager.using(alias)
        attname = field.target_field.attname
        keys = [key for _, key in pending]
        on_transaction = target is not None and target.in_transaction and target.conn.alias == alias
        if on_transaction:
            targets = {}
            step = target.conn.ops.bulk_batch_size([field.target_field], keys) or len(keys)
            for start in range(0, len(keys), step):
                lookup = source.filter(**{f"{attname}__in": keys[start : start + step]}).order_by()
                ok, found = await _execute_compiled_projection(lookup, target, lookup.query)
                if not ok or found is None:
                    _guard_fallback_alias(alias, "ain_bulk")
                    targets = await source.ain_bulk(keys, field_name=attname)
                    break
                targets.update((getattr(row, attname), row) for row in found)
        else:
            targets = await source.ain_bulk(keys, field_name=attname)
        for obj, key in pending:
            related = targets.get(key)
            if related is None:
                if on_transaction:
                    raise source.model.DoesNotExist(
                        f"{source.model._meta.object_name} matching query does not exist."
                    )
                related = await source.aget(field.get_reverse_related_filter(obj))
            field.set_cached_value(obj, related)
            if not field.remote_field.multiple:
                field.remote_field.set_cached_value(related, obj)


async def patched_ain_bulk_impl(
    self: QuerySet,
    orig_ain_bulk: Any,
    id_list: Any = None,
    *,
    field_name: str = "pk",
) -> dict[Any, Any]:
    if not _is_async_wire_active() or not _has_standard_read_methods(self, "in_bulk"):
        return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    conn_in_bulk = connections[self.db]
    if not is_supported_native_vendor(conn_in_bulk) or conn_in_bulk.vendor != "postgresql":
        return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    self = _prepare_async_queryset(self, "in_bulk")
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    retained = None
    if plan is None or schema is None:
        if not (
            getattr(self, "_native_combinator_plan", None) is not None
            or _is_compiled_aggregate_projection(self)
        ) or (
            _get_active_async_tx(self.db) is None
            and not _has_sync_transaction(_get_same_thread_sync_conn(self.db))
        ):
            return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)
        retained = build_combinator_django_query(self) if self._native_combinator_plan else self.query
        schema = get_native_schema(self.model)
        if schema is None:
            return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    is_sliced = retained.is_sliced if retained is not None else plan.is_sliced()
    if is_sliced:
        raise TypeError("Cannot use 'limit' or 'offset' with in_bulk().")
    if HAS_FETCH_MODES and id_list is not None and not id_list:
        return {}
    iter_cls = self._iterable_class
    is_model = issubclass(iter_cls, ModelIterable)
    if not is_model:
        if not HAS_FETCH_MODES:
            raise TypeError("in_bulk() cannot be used with values() or values_list().")
        if iter_cls not in (ValuesIterable, ValuesListIterable, NamedValuesListIterable, FlatValuesListIterable):
            return await orig_ain_bulk(self, id_list=id_list, field_name=field_name)

    opts = self.model._meta
    if field_name != "pk":
        unique_fields = [
            constraint.fields[0]
            for constraint in opts.total_unique_constraints
            if len(constraint.fields) == 1
        ]
        distinct_fields = (
            retained.distinct_fields if retained is not None else getattr(self, "_native_distinct_fields", ())
        )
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
            if not id_tuple and retained is None:
                return {}
    else:
        id_tuple = None

    field_spec = schema.fields_by_lookup_name.get(field_name)
    deferred = (
        retained.deferred_loading
        if retained is not None
        else getattr(self, "_native_deferred", (frozenset(), True))
    )
    base_qs = self
    relation = None
    relation_target = None
    load_key = is_model and field_name != "pk"
    if HAS_FETCH_MODES and load_key:
        from django.db.models.fetch_modes import FETCH_RAISE

        load_key = self._fetch_mode is not FETCH_RAISE

    if (
        load_key
        and field_spec is not None
        and field_spec.is_foreign_key
        and field_name != field_spec.attname
        and field_name not in getattr(self, "_native_select_related", ())
    ):
        rel_model = field_spec.field.related_model
        rel_schema = get_native_schema(rel_model)
        if (
            rel_schema is None
            or (rel_schema.is_mti and not rel_schema.parent_joins)
            or not is_standard_base_manager(rel_model)
            or not can_hydrate_model_natively(rel_schema)
        ):
            _ASYNC_WIRE_TELEMETRY.record_fallback("fk_object_in_bulk_key")
            return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
        relation_target, _ = await _resolve_async_pg_target(self)
        if (
            router.routers
            or not field_spec.field.db_constraint
            or (relation_target is not None and relation_target.in_transaction)
        ):
            relation = field_spec.field
            load_key = False
        elif (
            getattr(self, "_native_for_update", None) is not None
            or self._prefetch_related_lookups
            or (deferred and deferred[0])
            or retained is not None
            or plan.has_group_by()
            or (plan.is_distinct() and not plan.has_distinct_on())
        ):
            base_qs = self._chain()
            base_qs._prefetch_related_lookups += (field_name,)
            load_key = False
        else:
            base_qs = self.select_related(field_name)
            if getattr(base_qs, "_native_plan", None) is None:
                _ASYNC_WIRE_TELEMETRY.record_fallback("fk_object_in_bulk_key")
                return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)

    deferred_key = load_key and bool(deferred and deferred[0])
    combined_key = deferred_key and retained is not None and bool(retained.combinator)
    if deferred_key and not combined_key:
        ok_def, base_specs, _ = resolve_deferred_projection(
            schema,
            deferred,
            getattr(self, "_native_select_related", ()),
            getattr(self, "_native_joins", {}) | getattr(self, "_native_related_joins", {}),
            select_related_restricted=bool(
                getattr(self, "_native_select_related_restricted", True)
            ),
            filtered_relations=getattr(self, "_native_filtered_relations", None),
        )
        if not ok_def or base_specs is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("deferred_in_bulk_key")
            return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
        if field_spec is not None and not any(s.attname == field_spec.attname for s in base_specs):
            if field_spec.is_foreign_key and field_name != field_spec.attname:
                _ASYNC_WIRE_TELEMETRY.record_fallback("deferred_in_bulk_key")
                return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
            names, is_defer = deferred
            if is_defer:
                remaining = names.difference((field_spec.name, field_spec.attname))
                base_qs = base_qs.defer(None)
                if remaining:
                    base_qs = base_qs.defer(*remaining)
            else:
                base_qs = base_qs.only(*names, field_spec.name)
            if (
                getattr(base_qs, "_native_plan", None) is None
                and not _is_compiled_aggregate_projection(base_qs)
            ):
                _ASYNC_WIRE_TELEMETRY.record_fallback("deferred_in_bulk_key")
                return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)

    if is_model:
        lookup = field_name
    else:
        from stochelo.patch import _prepare_in_bulk_projection

        base_qs, get_key, get_obj, lookup = _prepare_in_bulk_projection(self, field_name, retained)

    if id_tuple is not None:
        from stochelo.patch import _filter_bulk_keys

        batch_size = connections[self.db].ops.bulk_batch_size([opts.pk], id_tuple)
        if batch_size and batch_size < len(id_tuple):
            objs_acc: list[Any] = []
            for offset in range(0, len(id_tuple), batch_size):
                batch = id_tuple[offset : offset + batch_size]
                batch_qs = _filter_bulk_keys(base_qs, lookup, batch)
                ok, rows = await try_async_wire_select(batch_qs)
                if not ok or rows is None:
                    return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
                objs_acc.extend(rows)
            if not is_model:
                return {get_key(obj): get_obj(obj) for obj in objs_acc}
            if relation is not None:
                await _load_in_bulk_relations(objs_acc, relation, relation_target)
            return {getattr(obj, field_name): obj for obj in objs_acc}
        target_qs = _filter_bulk_keys(base_qs, lookup, id_tuple)
    else:
        target_qs = base_qs._chain()

    ok, rows = await try_async_wire_select(target_qs)
    if ok and rows is not None:
        if not is_model:
            return {get_key(obj): get_obj(obj) for obj in rows}
        if relation is not None:
            await _load_in_bulk_relations(rows, relation, relation_target)
        elif combined_key and field_spec is not None:
            target, _ = await _resolve_async_pg_target(self)
            if target is None or not await _load_async_prefetch_key(
                rows, field_spec.attname, {target.conn.alias: target}
            ):
                _ASYNC_WIRE_TELEMETRY.record_fallback("deferred_in_bulk_key")
                return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)
        return {getattr(obj, field_name): obj for obj in rows}
    return await orig_ain_bulk(self, id_list=id_tuple, field_name=field_name)


async def _patched_aearliest_or_alatest_impl(
    self: QuerySet,
    orig_fn: Any,
    method_name: str,
    reverse: bool,
    *fields: Any,
) -> Any:
    self = _prepare_async_queryset(self, method_name)
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        plan = getattr(self, "_native_combinator_plan", None)
    if (
        _is_async_wire_active()
        and _has_standard_read_methods(self, method_name)
        and (plan is not None or _is_compiled_aggregate_projection(self))
    ):
        is_sliced = plan.is_sliced() if plan is not None else self._query.is_sliced
        if is_sliced:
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
        if reverse:
            ordered = ordered.reverse()
        if (
            getattr(ordered, "_native_plan", None) is not None
            or getattr(ordered, "_native_combinator_plan", None) is not None
            or _is_compiled_aggregate_projection(ordered)
        ):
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
    if not _is_async_wire_active() or not _has_standard_qs_methods(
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
    source = self
    self = _prepare_async_queryset(self, "contains")
    plan = getattr(self, "_native_plan", None)
    subquery = needs_membership_subquery(self, plan)
    if subquery or plan is not None or _is_compiled_aggregate_projection(self):
        if plan is not None and plan.is_sliced():
            raise TypeError("Cannot filter a query once a slice has been taken.")
        filtered = model_membership_query(source, obj.pk) if subquery else self.filter(pk=obj.pk)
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


async def _async_insert_returning(
    target: _AsyncExecTarget,
    schema: ModelNativeSchema,
    active_specs: tuple[FieldSpec, ...],
    db_params: tuple[Any, ...],
    statement: _InsertReturning | None = None,
    *,
    mark_rollback: bool = True,
) -> list[tuple[FieldSpec, Any]] | None:
    sql, ret_specs = statement or build_insert_returning_sql(schema, target.conn, active_specs)
    params = target.resolve_write_params(db_params, mark_rollback=mark_rollback)
    if params is None:
        return None
    return await _execute_insert_returning(target, schema, sql, params, ret_specs)


async def _execute_insert_returning(
    target: _AsyncExecTarget,
    schema: ModelNativeSchema,
    sql: str,
    db_params: tuple[Any, ...],
    ret_specs: tuple[FieldSpec, ...],
    *,
    from_compiler: bool = False,
) -> list[tuple[FieldSpec, Any]] | None:
    conn = target.conn
    ret_meta = _get_returning_wire_coercions(schema, ret_specs, conn)
    params = tuple(db_params) if from_compiler else db_params
    if ret_meta is None:
        return None
    coercions, converters = ret_meta
    rows = await _target_exec_write_returning(target, sql, params, coercions, use_cursor=from_compiler)
    if rows is None:
        return None
    if not rows:
        if target.last_short_circuited:
            return []
        raise RuntimeError("INSERT RETURNING did not return expected columns")
    if converters:
        rows = apply_row_converters(rows, list(converters), conn)
    return list(zip(ret_specs, rows[0]))


async def _async_create_from_model(
    target: _AsyncExecTarget,
    db_alias: str,
    instance: models.Model,
) -> tuple[bool, Any, str | None]:
    try:
        await patched_model_asave_impl(
            instance, None, force_insert=True, using=db_alias, save_target=target
        )
    except _UpsertFallback as exc:
        return False, None, str(exc)
    return True, instance, None


async def _async_create_on_target(
    target: _AsyncExecTarget,
    db_alias: str,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    *,
    upsert: bool = False,
) -> tuple[bool, Any, str | None]:
    conn = target.conn
    cls = schema.model
    reverse_o2o_fields = frozenset(kwargs).intersection(
        cls._meta._reverse_one_to_one_field_names
    )
    if reverse_o2o_fields:
        raise ValueError(
            "The following fields do not exist in this model: %s"
            % ", ".join(reverse_o2o_fields)
        )

    if requires_model_init(
        schema, kwargs, db_alias, in_transaction=conn.in_atomic_block or target.tx_state is not None
    ):
        return await _async_create_from_model(target, db_alias, cls(**kwargs))

    try:
        fast_res = try_fast_create_instance_and_params(
            schema, kwargs, db_alias, conn, extract_params=True, adding=False
        )
    except Exception as exc:
        if not upsert:
            target.mark_for_rollback(exc)
        raise
    if fast_res is not None:
        instance, db_params, include_pk, reverse_o2o = fast_res
        assert db_params is not None
        specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        target.validate_write_bindings(specs, db_params, mark_rollback=not upsert)
        returning_pk = (not include_pk) and schema.pk_is_auto
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        resolved_params = target.resolve_write_params(db_params, mark_rollback=not upsert)
        if resolved_params is None:
            return False, None, "non_primitive_or_converter"
        wire_res = await _target_exec_write(
            target,
            sql_str,
            resolved_params,
            returning_pk,
        )
        if wire_res is None:
            return False, None, "async_wire_exec_fallback"
        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                if not target.last_short_circuited:
                    raise RuntimeError("INSERT RETURNING did not return generated primary key")
            else:
                instance.__dict__[schema.pk_spec.attname] = ret_val
        if reverse_o2o:
            for rel_obj, rev_name in reverse_o2o:
                rel_obj._state.fields_cache[rev_name] = instance
        return True, instance, None

    if schema.callable_default_attnames:
        return await _async_create_from_model(target, db_alias, cls(**kwargs))

    prepare_value = target.prepare_write_value
    if upsert:
        prepare_value = None if _can_delegate_upsert(target) else target.prepare_field_value
    (
        ok_payload,
        db_params,
        all_values,
        fields_cache,
        include_pk,
        omitted_entries,
        payload_reason,
    ) = prepare_create_payload(schema, kwargs, prepare_value=prepare_value)
    if not ok_payload or db_params is None or all_values is None:
        if (
            payload_reason == "unsupported_filter_or_value"
            and (
                "pk" in kwargs
                or not cls._meta._property_names.isdisjoint(kwargs)
                or any(_is_scalar_subclass(value) for value in kwargs.values())
            )
        ) or (
            payload_reason == "has_annotations_or_expressions"
            and any(_is_save_expression(value) for value in kwargs.values())
        ):
            return await _async_create_from_model(target, db_alias, cls(**kwargs))
        return False, None, payload_reason or "unsupported_filter_or_value"

    returning_pk = (not include_pk) and schema.pk_is_auto

    active_specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
    if omitted_entries:
        omitted_attnames = {s.attname for _, s in omitted_entries}
        active_specs = tuple(s for s in active_specs if s.attname not in omitted_attnames)
    target.validate_write_bindings(active_specs, db_params, mark_rollback=not upsert)
    if schema.allowed_db_returning_field_objs:
        returned = await _async_insert_returning(
            target, schema, active_specs, db_params, mark_rollback=not upsert
        )
        if returned is None:
            return False, None, "async_wire_exec_fallback"
        values_list = list(all_values)
        for spec, value in returned:
            values_list[schema.col_index_by_column[spec.column]] = value
        final_values = tuple(values_list)
    else:
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        resolved_params = target.resolve_write_params(db_params, mark_rollback=not upsert)
        if resolved_params is None:
            return False, None, "non_primitive_or_converter"
        wire_res = await _target_exec_write(
            target,
            sql_str,
            resolved_params,
            returning_pk,
        )
        if wire_res is None:
            return False, None, "async_wire_exec_fallback"
        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                if not target.last_short_circuited:
                    raise RuntimeError("INSERT RETURNING did not return generated primary key")
                final_values = all_values
            else:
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


async def _execute_compiled_aggregate(
    target: _AsyncExecTarget,
    query: sql.Query,
    combined_plan: NativeCombinatorPlan | None = None,
) -> dict[str, Any]:
    from stochelo.patch import _bind_combined_columns, _can_elide_aggregate

    columns = query.annotation_select
    defaults = tuple(expr.empty_result_set_value for expr in columns.values())
    inner = getattr(query, "inner_query", None)
    elide_empty = _can_elide_aggregate(query, combined_plan) and all(
        value is not NotImplemented for value in defaults
    )
    compiler = query.get_compiler(using=target.conn.alias, elide_empty=elide_empty)
    await _ensure_async_pg_version(target, compiler_connection=compiler.connection)
    if inner and inner.combinator:
        _bind_combined_columns(query, target.conn.alias)
    try:
        statement, params = compiler.as_sql()
    except EmptyResultSet:
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(columns, defaults))

    result = await _target_exec_values_list(
        target, statement, tuple(params), bytes([_PG_CURSOR_COLUMN]) * len(columns), flat=False,
    )
    _record_target_wire_execution(target)
    if not result:
        return dict(zip(columns, defaults))
    converters = compiler.get_converters(columns.values())
    rows = compiler.apply_converters(result, converters)
    if compiler.has_composite_fields(columns.values()):
        rows = compiler.composite_fields_to_tuples(rows, columns.values())
    return dict(zip(columns, next(rows)))


async def patched_aaggregate_impl(
    self: QuerySet,
    orig_aaggregate: Any,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    if not _is_async_wire_active():
        return await orig_aaggregate(self, *args, **kwargs)
    if not _has_standard_qs_methods(self, ("aggregate",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_aaggregate(self, *args, **kwargs)

    self = _prepare_async_queryset(self, "aggregate")
    if getattr(self, "_native_plan", None) is None:
        collection_aggregate = any(
            type(expr) in (PgArrayAgg, PgJSONBAgg) for expr in (*args, *kwargs.values())
        )
        target = await _compiled_aggregate_target(self, collection_aggregate=collection_aggregate)
        if target is not None:
            from stochelo.patch import _aggregate_expressions, _compiled_async_aggregate

            if self._query.distinct_fields:
                raise NotImplementedError("aggregate() + distinct(fields) not implemented.")
            expressions = _aggregate_expressions(self, args, kwargs)
            if not expressions:
                return {}
            query = _compiled_async_aggregate(self, expressions)
            if query is not None:
                return await _execute_compiled_aggregate(target, query, self._native_combinator_plan)
            _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_aggregate")
            return await orig_aaggregate(self, *args, **kwargs)
    target, reason = await _resolve_async_pg_target(self)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_aaggregate(self, *args, **kwargs)
    conn = target.conn

    from stochelo.patch import prepare_aggregate_for_async

    spec = prepare_aggregate_for_async(self, args, kwargs, self.db)
    if isinstance(spec, sql.Query):
        return await _execute_compiled_aggregate(target, spec, self._native_combinator_plan)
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
        function_flags,
        compiler_query,
    ) = spec
    if kind == "empty":
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(aliases, empty_defaults))

    if function_flags and await _validate_async_function_features(function_flags, target):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
        rust_items = [
            ("agg", item.with_pg_legacy_uuid4())
            if item_kind == "agg"
            else ("expr", (item[0], item[1].with_pg_legacy_uuid4()))
            for item_kind, item in rust_items
        ]

    if elide_empty and exec_plan.is_known_empty(aggregate=True):
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return dict(zip(aliases, empty_defaults))

    if compiler_query is not None:
        compiler = compiler_query.get_compiler(using=conn.alias, elide_empty=elide_empty)
        await _ensure_async_pg_version(target, compiler_connection=compiler.connection)
        try:
            sql_str, params = compiler.as_sql()
        except EmptyResultSet:
            is_empty = True
        else:
            is_empty = False
    elif kind == "subquery":
        is_empty, sql_str, params = exec_plan.compile_pg_aggregate_subquery(rust_items, elide_empty)
    else:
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
    converters = []
    for idx, (ck, vk) in enumerate(coerce_value_pairs):
        if ck in ("datetime", "datetime_array") and tz_key is None:
            tz_key = _wire_tz_cache_key(conn)
        tag = _map_agg_coercion(ck, vk, conn, tz_key)
        if tag is None:
            hybrid = _pg_datetime_result_coercion(ck, conn, tz_key)
            if hybrid is None:
                _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return await orig_aaggregate(self, *args, **kwargs)
            tag, convert = hybrid
            converters.append((aliases[idx], convert))
        coercions_ba[idx] = tag
    coercions_b = bytes(coercions_ba)

    resolved_params = (
        _PgCursorParams(params)
        if compiler_query is not None and params
        else _resolve_wire_params(params, conn)
    )
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_aaggregate(self, *args, **kwargs)

    result = await _target_exec_aggregate(
        target,
        sql_str,
        resolved_params,
        aliases,
        coercions_b,
        empty_defaults,
        coerce_kinds=tuple(
            "none" if isinstance(ck, tuple) and ck[0] == "trunc_datetime" else ck
            for ck, _vk in coerce_value_pairs
        ),
        use_cursor=bool(function_flags & FUNCTION_RAW_SQL) or any(
            vk in ("str", "bool") and ck in ("float", "int", "decimal") for ck, vk in coerce_value_pairs
        ),
    )
    if result is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_aaggregate(self, *args, **kwargs)

    for alias, convert in converters:
        result[alias] = convert(result[alias], None, conn)
    _record_target_wire_execution(target)
    return result


async def patched_acreate_impl(
    self: QuerySet,
    orig_acreate: Any,
    **kwargs: Any,
) -> Any:
    if not _is_async_wire_active():
        return await orig_acreate(self, **kwargs)
    if not _has_standard_qs_methods(self, ("create",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_acreate(self, **kwargs)

    schema = get_write_schema(getattr(self, "_native_schema", None) or get_native_schema(self.model))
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
    target, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_acreate(self, **kwargs)

    ok, instance, err_reason = await _async_create_on_target(target, db_alias, schema, kwargs)
    if not ok:
        _ASYNC_WIRE_TELEMETRY.record_fallback(err_reason or "async_wire_exec_fallback")
        return await orig_acreate(self, **kwargs)

    if HAS_FETCH_MODES and instance is not None:
        instance._state.fetch_mode = getattr(self, "_fetch_mode", DEFAULT_FETCH_MODE)
    _record_target_wire_execution(target)
    return instance


def _compile_update_statement(
    qs: QuerySet, target: _AsyncExecTarget, values: dict[str, Any]
) -> tuple[str, tuple[Any, ...]] | None:
    from stochelo.patch import _build_django_query_from_native

    if not target.in_transaction or any(
        isinstance(value, QuerySet) and value._db not in (None, target.conn.alias)
        for value in values.values()
    ):
        return None
    source = _materialized_write_query(qs)
    if source is None:
        source = with_native_join_guards(_build_django_query_from_native(qs))
    query = with_write_subquery(source, target.conn.alias).chain(UpdateQuery)
    if django.VERSION >= (6, 1) and query.distinct_fields:
        raise TypeError("Cannot call update() after .distinct(*fields).")
    query.add_update_values(values)
    if query.related_updates:
        return None
    for term in query.order_by:
        key = term.removeprefix("-") if isinstance(term, str) else term
        annotation = query.annotations.get(key)
        if getattr(annotation, "contains_aggregate", False):
            raise FieldError(f"Cannot update when ordering by an aggregate: {annotation}")
    query.clear_select_clause()
    query.annotations.pop("pk", None)
    conn = _async_compiler_connection(query, target)
    try:
        sql_str, params = query.get_compiler(connection=conn).as_sql()
    except EmptyResultSet:
        return "", ()
    except Exception as exc:
        target.mark_for_rollback(exc)
        raise
    return sql_str, _PgCursorParams(params)


async def _execute_compiled_update(
    qs: QuerySet, target: _AsyncExecTarget, values: dict[str, Any]
) -> int | None:
    if target.in_transaction:
        await _ensure_async_pg_version(target, compiler_connection=target.conn)
    statement = _compile_update_statement(qs, target, values)
    if statement is None:
        return None
    sql_str, params = statement
    if not sql_str:
        return 0
    result = await _target_exec_write(target, sql_str, params)
    if result is None:
        return None
    _record_target_wire_execution(target)
    return int(result[0])


async def patched_aupdate_impl(
    self: QuerySet,
    orig_aupdate: Any,
    **kwargs: Any,
) -> int:
    if getattr(self, "_native_combinator_op", None) is not None:
        check_not_supported_on_combinator(self, "update")
    if not _is_async_wire_active():
        return await orig_aupdate(self, **kwargs)
    if not _has_standard_qs_methods(self, ("update",)):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_aupdate(self, **kwargs)

    source = self
    self = _prepare_async_queryset(self, "update", for_write=True)
    plan = getattr(self, "_native_plan", None)
    schema = get_write_schema(getattr(self, "_native_schema", None))
    retained_query = None
    if plan is None or schema is None or has_non_shadow_query(self):
        retained_query = _materialized_write_query(self)
        schema = get_native_schema(self.model) if retained_query is not None else None
        if retained_query is None or schema is None or (
            schema.is_composite_pk and (
                retained_query.count_active_tables() > 1
                or not retained_query.where.contains_aggregate
                or not groups_by_model_key(retained_query)
            )
        ):
            _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
            return await orig_aupdate(source, **kwargs)

    sliced = retained_query.is_sliced if retained_query is not None else plan.is_sliced()
    if sliced:
        raise TypeError("Cannot update a query once a slice has been taken.")

    if django.VERSION >= (6, 1) and getattr(self, "_native_distinct_fields", ()):
        raise TypeError("Cannot call update() after .distinct(*fields).")
    source._for_write = True
    validate_update_fields(schema, kwargs)
    update_annotations = getattr(self, "_native_annotations", {})
    has_blocking_annotations = retained_query is not None or plan.has_qualify() or bool(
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
        or (schema.is_composite_pk and retained_query is None and plan.has_joins())
        or getattr(self, "_native_has_outer_ref", False)
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_update_plan")
        return await orig_aupdate(source, **kwargs)

    if not kwargs and not has_blocking_annotations:
        source._result_cache = None
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    db_alias = self.db
    target, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_aupdate(source, **kwargs)
    conn = target.conn

    async def compiled_update(reason: str) -> int:
        result = await _execute_compiled_update(self, target, kwargs)
        if result is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
            return await orig_aupdate(source, **kwargs)
        source._result_cache = None
        return result

    if has_blocking_annotations or plan.is_distinct() or plan.has_distinct_on() or plan.has_group_by():
        return await compiled_update("unsupported_update_plan")

    assign_subquery_dbs: set[str] = set()
    assignments, assign_reason = prepare_update_assignments(
        schema,
        kwargs,
        subquery_dbs=assign_subquery_dbs,
        annotations=update_annotations,
        prepare_value=target.prepare_update_value,
    )
    if assign_subquery_dbs and any(db != db_alias for db in assign_subquery_dbs):
        _ASYNC_WIRE_TELEMETRY.record_fallback("cross_db_subquery")
        return await orig_aupdate(source, **kwargs)
    if assign_reason is not None or assignments is None:
        return await compiled_update(assign_reason or "unsupported_filter_or_value")

    function_flags = plan.function_flags(False, False)
    for _col, val in assignments:
        if type(val) is NativeExpr:
            function_flags |= val.function_flags()
    try:
        rewrite = function_flags and await _validate_async_function_features(function_flags, target)
    except Exception as exc:
        target.mark_for_rollback(exc)
        raise
    if rewrite:
        plan = plan.with_pg_legacy_uuid4()
        assignments = [
            (col, val.with_pg_legacy_uuid4() if type(val) is NativeExpr else val)
            for col, val in assignments
        ]

    is_empty, sql_str, params = plan.compile_update("postgresql", assignments)
    if is_empty:
        if any(type(value) in (NativeExpr, DeferredDbPrep) for _, value in assignments):
            return await compiled_update("unsupported_filter_or_value")
        source._result_cache = None
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    resolved_params = target.resolve_write_params(params)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_aupdate(source, **kwargs)

    wire_res = await _target_exec_write(
        target, sql_str, resolved_params,
        client_binding=prepare_pg_update_binding(schema, kwargs, conn, async_tx=target.tx_state),
    )
    if wire_res is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_aupdate(source, **kwargs)

    source._result_cache = None
    _record_target_wire_execution(target)
    return int(wire_res[0])


async def _exec_atomic_write_batch(
    target: _AsyncExecTarget,
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]],
) -> list[tuple[int, Any]] | None:
    before = target.wire_execs
    try:
        atomic = len(statements) > 1 or target.obs.has_wrappers
        results = await _target_exec_write_batch(target, statements, atomic)
    except BaseException:
        target.mark_for_rollback()
        raise
    if results is None and target.wire_execs != before:
        target.mark_for_rollback()
    return results


def _resolve_async_delete_graph(
    schema: ModelNativeSchema, *, in_transaction: bool
) -> CascadeGraphPlan | None:
    if not in_transaction and not schema.model._meta.many_to_many:
        return None
    graph, _ = build_cascade_graph(schema)
    if graph is None or graph.cycle_models or not graph.edges_by_parent[schema.model]:
        return None
    for model, edges in graph.edges_by_parent.items():
        parent = graph.schemas_by_model[model]
        if _model_has_delete_signals(model) or (edges and not can_hydrate_model_natively(parent)):
            return None
        for edge in edges:
            if (
                edge.parent_target_spec is not parent.pk_spec
                or type(edge.field) not in (models.ForeignKey, models.OneToOneField)
            ):
                return None
            if in_transaction and edge.action == "set_null":
                continue
            if edge.action != "cascade":
                return None
            if not in_transaction and (
                not edge.child_model._meta.auto_created
                or edge.child_model not in graph.fast_deletable_leaves
            ):
                return None
    return graph


async def _execute_async_related_delete(
    target: _AsyncExecTarget,
    schema: ModelNativeSchema,
    graph: CascadeGraphPlan,
    params: tuple[Any, ...],
    *,
    instance_sql: str | None = None,
) -> tuple[int, dict[str, int]] | None:
    conn = target.conn
    qn = conn.ops.quote_name
    dependencies = {
        model: {
            edge.child_model for edge in edges
            if edge.action == "cascade" and edge.child_model not in graph.fast_deletable_leaves
        }
        for model, edges in graph.edges_by_parent.items() if edges
    }
    if instance_sql is not None:
        collecting_children = bool(dependencies[schema.model])
        target.validate_write_bindings(
            schema.pk_specs, params, mark_rollback=not collecting_children
        )
    order = _topological_delete_order(list(dependencies), dependencies)
    keys: dict[type[models.Model], list[Any]] = {model: [] for model in order}
    chunks_by_model: dict[type[models.Model], list[tuple[Any, ...]]] = {}
    chunk_size = 5000
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]] = []
    labels: list[str | None] = []
    updates = []
    for model in reversed(order):
        if model is schema.model:
            values = params
        else:
            pk = graph.schemas_by_model[model].pk_spec
            values = _resolve_wire_params(
                tuple(_prep_pk_param(pk, key, conn) for key in dict.fromkeys(keys[model])), conn
            )
            if values is None:
                return None
        chunks = [values[i : i + chunk_size] for i in range(0, len(values), chunk_size)]
        chunks_by_model[model] = chunks
        for edge in graph.edges_by_parent[model]:
            table = qn(edge.child_schema.table)
            column = qn(edge.fk_col)
            for chunk in chunks:
                placeholders = ", ".join(["%s"] * len(chunk))
                where = f"WHERE {column} IN ({placeholders})"
                if edge.action == "set_null":
                    updates.append((f"UPDATE {table} SET {column} = NULL {where}", chunk, None))
                elif edge.child_model in graph.fast_deletable_leaves:
                    statements.append((f"DELETE FROM {table} {where}", chunk, None))
                    labels.append(edge.child_model._meta.label)
                else:
                    sql = f"SELECT {qn(edge.child_schema.pk_column)} FROM {table} {where}"
                    rows = await _target_exec_values_list(
                        target, sql, chunk, bytes([_PG_CURSOR_COLUMN]), flat=True
                    )
                    if rows is None:
                        return None
                    if edge.child_schema.pk_spec.is_custom_presave_ok:
                        rows = _convert_pk_values(edge.child_schema, rows, conn)
                    keys[edge.child_model].extend(rows)

    statements.extend(updates)
    labels.extend([None] * len(updates))
    for model in order:
        parent = graph.schemas_by_model[model]
        for chunk in chunks_by_model[model]:
            placeholders = ", ".join(["%s"] * len(chunk))
            if instance_sql and model is schema.model:
                sql = instance_sql
            else:
                sql = f"DELETE FROM {qn(parent.table)} WHERE {qn(parent.pk_column)} IN ({placeholders})"
            statements.append((sql, chunk, None))
            labels.append(model._meta.label)
    results = await _exec_atomic_write_batch(target, statements)
    if results is None:
        return None
    counts: dict[str, int] = {}
    for label, (count, _) in zip(labels, results):
        if label is not None and count and count > 0:
            counts[label] = counts.get(label, 0) + int(count)
    return sum(counts.values()), counts


def _materialized_write_query(qs: QuerySet) -> sql.Query | None:
    query = qs._query
    if (
        type(qs) is QuerySet
        and type(query) is sql.Query
        and not query.extra
        and not query.combinator
        and (
            _ACTIVE_ASYNC_TX.get()
            or _has_sync_pg_session(qs._db or router.db_for_write(qs.model, **qs._hints))
        )
    ):
        reason = getattr(query, "_stochelo_fallback_reason", None)
        if reason in ("has_joins_or_relations", "window_bulk_update") or _has_compilable_filter(query):
            return query
        if reason == "has_annotations_or_expressions" and any(
            expr.contains_over_clause or (qs._fields is not None and expr.contains_aggregate)
            for expr in query.annotations.values()
        ):
            return query
    return None


async def patched_adelete_impl(
    self: QuerySet,
    orig_adelete: Any,
) -> tuple[int, dict[str, int]]:
    if getattr(self, "_native_combinator_op", None) is not None:
        check_not_supported_on_combinator(self, "delete")
    if not _is_async_wire_active():
        return await orig_adelete(self)
    if not _has_standard_qs_methods(self, ("delete", "_chain", "_clone")):
        _ASYNC_WIRE_TELEMETRY.record_fallback("custom_queryset_method")
        return await orig_adelete(self)

    source = self
    self = _prepare_async_queryset(self, "delete", for_write=True)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    retained_query = None
    if plan is None or schema is None or has_non_shadow_query(self):
        retained_query = _materialized_write_query(self)
        schema = get_native_schema(self.model) if retained_query is not None else None
        if retained_query is None or schema is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("no_native_plan")
            return await orig_adelete(source)
        sliced = retained_query.is_sliced
        distinct_fields = retained_query.distinct_fields
    else:
        sliced = plan.is_sliced()
        distinct_fields = getattr(self, "_native_distinct_fields", ())

    if sliced:
        raise TypeError("Cannot use 'limit' or 'offset' with delete().")
    if distinct_fields:
        raise TypeError("Cannot call delete() after .distinct(*fields).")
    if self._fields is not None:
        raise TypeError("Cannot call delete() after .values() or .values_list()")

    annotated = (
        retained_query is not None
        or plan.has_group_by()
        or bool(getattr(self, "_native_annotations", None))
    )
    if schema.is_mti or getattr(self, "_native_has_outer_ref", False):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_delete_plan")
        return await orig_adelete(source)

    del_qs = self._chain()
    del_qs._for_write = True
    db_alias = del_qs.db
    target, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or target is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
        return await orig_adelete(source)
    if annotated and (
        not target.in_transaction or not _has_standard_qs_methods(self, ("_raw_delete",))
    ):
        _ASYNC_WIRE_TELEMETRY.record_fallback("unsupported_delete_plan")
        return await orig_adelete(source)
    ok_del, del_reason = can_native_delete(schema)
    delete_graph = None
    if not ok_del:
        delete_graph = _resolve_async_delete_graph(schema, in_transaction=target.in_transaction)
        if not delete_graph:
            _ASYNC_WIRE_TELEMETRY.record_fallback(del_reason or "has_cascade_or_private_relations")
            return await orig_adelete(source)

    conn = target.conn

    if not annotated:
        function_flags = plan.function_flags(False, False)
        try:
            if function_flags and await _validate_async_function_features(function_flags, target):
                plan = plan.with_pg_legacy_uuid4()
        except Exception as exc:
            if not delete_graph:
                target.mark_for_rollback(exc)
            raise

    if delete_graph:
        if self._native_deferred[0]:
            del_qs.query.get_select_mask()
        if annotated or self._prefetch_related_lookups:
            lookup = del_qs.select_related(None).prefetch_related(None)
            if retained_query is not None:
                keep_ordering = retained_query.group_by is not None or retained_query.where.contains_over_clause
            else:
                keep_ordering = plan.has_group_by() or plan.has_qualify()
            if not keep_ordering:
                lookup = lookup.order_by()
            lookup._native_for_update = None
            if retained_query is not None:
                lookup._query.select_for_update = False
                ok, selected = await _execute_compiled_projection(lookup, target, lookup._query)
            else:
                ok, selected = await try_async_wire_select(lookup)
            if not ok or selected is None:
                return await orig_adelete(source)
            if selected and self._prefetch_related_lookups:
                lookups = self._prefetch_related_lookups
                ok, reason = _preflight_async_prefetch_lookups(self.model, schema, lookups, target)
                if ok:
                    ok, reason = await _run_async_prefetch_related(selected, lookups, db_alias, target)
                if not ok:
                    _ASYNC_WIRE_TELEMETRY.record_fallback(reason or "prefetch_related")
                    return await orig_adelete(source)
            pk_vals = [obj.pk for obj in selected]
        else:
            pk_plan = plan.with_order_by([]).with_select_columns([(None, schema.pk_column)])
            if pk_plan.is_known_empty():
                source._result_cache = None
                record_native_execution(empty_short_circuit=True)
                _ASYNC_WIRE_TELEMETRY.record_execution()
                record_external_wire_execution()
                return 0, {}
            is_empty, pk_sql, pk_params = pk_plan.compile_select("postgresql")
            if is_empty:
                source._result_cache = None
                record_native_execution(empty_short_circuit=True)
                _ASYNC_WIRE_TELEMETRY.record_execution()
                record_external_wire_execution()
                return 0, {}
            resolved_pk_params = _resolve_wire_params(pk_params, conn)
            if resolved_pk_params is None:
                _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return await orig_adelete(source)
            pk_coercion = _resolve_wire_col_coercion_hybrid(schema, None, schema.pk_column, {}, conn)
            if pk_coercion is None or (
                pk_coercion[1] is not None and not schema.pk_spec.is_custom_presave_ok
            ):
                _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return await orig_adelete(source)
            pk_vals = await _target_exec_values_list(
                target, pk_sql, resolved_pk_params, bytes((pk_coercion[0],)), True
            )
            if pk_vals is None:
                _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
                return await orig_adelete(source)
            if pk_coercion[1] is not None:
                pk_vals = _convert_pk_values(schema, pk_vals, conn)
        if not pk_vals:
            source._result_cache = None
            _record_target_wire_execution(target)
            return 0, {}
        dedup_pks = tuple(
            _prep_pk_param(schema.pk_spec, pk_val, conn) for pk_val in dict.fromkeys(pk_vals)
        )
        resolved_del_pks = _resolve_wire_params(dedup_pks, conn)
        if resolved_del_pks is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return await orig_adelete(source)
        result = await _execute_async_related_delete(target, schema, delete_graph, resolved_del_pks)
        if result is None:
            _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
            return await orig_adelete(source)
        source._result_cache = None
        _record_target_wire_execution(target)
        return result

    if annotated:
        from stochelo.patch import _build_django_query_from_native

        query = retained_query
        if query is None:
            query = with_native_join_guards(_build_django_query_from_native(del_qs))
        query = with_write_subquery(query, db_alias).chain(sql.DeleteQuery)
        query.select_for_update = False
        query.select_related = False
        query.clear_ordering(force=True)
        await _ensure_async_pg_version(target, compiler_connection=conn)
        try:
            sql_str, params = query.get_compiler(connection=conn).as_sql()
            is_empty = False
        except EmptyResultSet:
            is_empty = True
        except Exception as exc:
            target.mark_for_rollback(exc)
            raise
    elif plan.has_joins():
        is_empty, sql_str, params = compile_joined_delete(plan, schema, conn)
    else:
        is_empty, sql_str, params = plan.compile_delete("postgresql")
    if is_empty:
        source._result_cache = None
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0, {}

    resolved_params = _PgCursorParams(params) if annotated else target.resolve_write_params(params)
    if resolved_params is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return await orig_adelete(source)

    if target.kind == "pool" and target.obs.has_wrappers:
        batch = await _exec_atomic_write_batch(target, [(sql_str, resolved_params, None)])
        wire_res = batch[0] if batch else None
    else:
        wire_res = await _target_exec_write(target, sql_str, resolved_params, False)
    if wire_res is None:
        _ASYNC_WIRE_TELEMETRY.record_fallback("async_wire_exec_fallback")
        return await orig_adelete(source)

    source._result_cache = None
    _record_target_wire_execution(target)
    deleted_int = int(wire_res[0]) if wire_res[0] and wire_res[0] > 0 else 0
    return deleted_int, ({self.model._meta.label: deleted_int} if deleted_int else {})


async def _exec_bulk_create_groups(
    target: _AsyncExecTarget,
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]],
    with_pk_end: int,
    apply_group: _ApplyInsertGroup,
    *,
    client_binding: bool = False,
) -> bool:
    mixed = 0 < with_pk_end < len(statements)
    atomic = len(statements) > 1
    try:
        results = await _target_exec_write_batch(
            target,
            statements,
            atomic,
            insert_groups=(with_pk_end, apply_group) if mixed else None,
            client_binding=client_binding,
            mark_rollback=False,
        )
        if results is None:
            return False
        if not mixed:
            apply_group(bool(with_pk_end), results)
        return True
    except BaseException as exc:
        if atomic or (target.tx_state is not None and isinstance(exc, asyncio.CancelledError)):
            target.mark_for_rollback()
        raise


def _requires_scalar_insert_bindings(specs: tuple[FieldSpec, ...], conn: Any) -> bool:
    placeholder = "get_placeholder_sql" if django.VERSION >= (6, 1) else "get_placeholder"
    for spec in specs:
        field = spec.field
        if hasattr(field, placeholder):
            return True
        target = field.target_field if field.is_relation else field
        if target.get_internal_type() not in conn.data_types:
            return True
    return False


def _prepare_duration_bindings(conn: Any, plan: _BulkCreatePlan, step: int) -> bool:
    """Validate mixed arrays and preserve the source type for PostgreSQL interval casts."""
    if step == 1 or len(plan.row_values) == 1 or plan.mixed_col_indices:
        return False
    client_binding = False
    for index, spec in enumerate(plan.active_specs):
        if not spec.is_duration:
            continue
        if _requires_scalar_insert_bindings(plan.active_specs, conn):
            return False
        for start in range(0, len(plan.row_values), step):
            batch = [row[index] for row in plan.row_values[start : start + step]]
            types = {type(v) for v in batch if v is not None}
            if len(types) > 1:
                from psycopg.adapt import PyFormat, Transformer

                with conn.wrap_database_errors:
                    Transformer().dump_sequence([batch], [PyFormat.AUTO])
            if types.difference((str, timedelta)):
                client_binding = True
    return client_binding


def _resolve_bulk_insert_params(
    params: tuple[Any, ...] | list[Any],
    conn: Any,
    specs: tuple[FieldSpec, ...],
    rows: int,
    mixed_defaults: bool = False,
) -> tuple[Any, ...] | None:
    resolved = _resolve_wire_params(params, conn)
    if not resolved or mixed_defaults or conn.settings_dict["OPTIONS"].get("server_side_binding"):
        return resolved
    if rows == 1:
        if type(params[0]) is not list or len(params) != len(specs):
            return resolved
        return type(resolved)(
            [0.0] if spec.is_fast_float and type(column) is list and column == [0.0] else column
            for spec, column in zip(specs, resolved)
        )
    if len(params) == len(specs) or not any(spec.is_fast_float for spec in specs):
        return resolved
    adjusted = None
    for index, value in enumerate(params):
        if type(value) is float and value == 0.0 and math.copysign(1, value) < 0:
            if adjusted is None:
                if _requires_scalar_insert_bindings(specs, conn):
                    return resolved
                adjusted = list(resolved)
            adjusted[index] = value
    return type(resolved)(adjusted) if adjusted is not None else resolved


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
    if not _is_async_wire_active():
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

    schema = get_write_schema(getattr(self, "_native_schema", None) or get_native_schema(self.model))
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")

    ok_bulk, bulk_reason = can_native_bulk_create(schema)
    if not ok_bulk:
        return await _fb(bulk_reason or "custom_field_presave_or_default")

    if schema.file_fields:
        return await _fb("file_fields")

    opts = self.model._meta
    unique_fields = tuple(unique_fields) if unique_fields else None
    resolved_unique_fields = (
        [opts.get_field(opts.pk.name if name == "pk" else name) for name in unique_fields]
        if unique_fields
        else None
    )
    update_fields = tuple(update_fields) if update_fields else None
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
    target, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or target is None:
        return await _fb(reason or "guard_rejected")
    conn = target.conn

    if not conn.features.can_return_rows_from_bulk_insert:
        return await _fb("unsupported_vendor")

    model_cls = self.model
    pk_attname = schema.pk_spec.attname
    for obj in objs_list:
        if type(obj) is not model_cls:
            return await _fb("unsupported_filter_or_value")

    objs_with_pk, objs_without_pk = prepare_bulk_create_groups(objs_list, schema)

    if objs_without_pk and not schema.insert_columns_without_pk:
        return await _fb("unsupported_write_option")

    unique_cols = [f.column for f in resolved_unique_fields] if resolved_unique_fields else []
    update_cols = [f.column for f in resolved_update_fields] if resolved_update_fields else []

    can_roll_back = target.tx_state is not None or conn.in_atomic_block
    server_binding = can_roll_back and conn.settings_dict["OPTIONS"].get("server_side_binding")

    async def insert_returning_groups() -> list[Any]:
        statements = []
        client_binding = False
        groups = {}
        with_pk_end = 0

        def apply_returned_fields(with_pk: bool, results: list[tuple[int, Any]]) -> None:
            if with_pk not in groups:
                return
            group, ret_specs, meta = groups[with_pk]
            rows = [row for _, part in results if part for row in part]
            if meta and meta[1]:
                rows = apply_row_converters(rows, list(meta[1]), conn)
            apply_bulk_create_results(group, db_alias, with_pk, ret_specs, rows)

        for group, specs, with_pk in (
            (objs_with_pk, schema.insert_fields_with_pk, True),
            (objs_without_pk, schema.insert_fields_without_pk, False),
        ):
            if not group:
                continue
            fields = [spec.field for spec in specs] or [schema.pk_spec.field]
            max_batch = conn.ops.bulk_batch_size(fields, group)
            step = max(min(batch_size, max_batch) if batch_size else max_batch, 1)
            atomic = step < len(group) or bool(objs_with_pk and objs_without_pk)
            ordered_json = can_roll_back and step < len(group) and any(spec.is_json for spec in specs)
            ret_specs = ()
            meta = None
            span = len(group)
            if span > step and (step == 1 or span % step == 1) and any(spec.is_duration for spec in specs):
                span = step
            start = 0
            while start < len(group):
                batch = group if span == len(group) else group[start : start + span]
                try:
                    plan = prepare_bulk_create_returning_group(
                        schema,
                        batch,
                        specs,
                        conn,
                        is_with_pk=with_pk,
                        on_conflict=on_conflict,
                        can_return=True,
                        prepare_value=target.prepare_field_value if can_roll_back else None,
                    )
                    compile_values = plan is None and can_roll_back and any(
                        _requires_save_compiler(obj.__dict__.get(spec.attname))
                        for obj in batch for spec in specs
                    )
                    use_compiler = compile_values or (
                        plan is not None and len(batch) > 1 and any(
                            spec.is_time and any(
                                type(row[i]) is datetime_time and row[i].tzinfo is not None
                                for row in plan.row_values
                            )
                            for i, spec in enumerate(plan.active_specs)
                        )
                    )
                    if span > step and (use_compiler or (plan is not None and plan.mixed_col_indices)):
                        span = step
                        continue
                    if not start and (plan is not None or compile_values):
                        ret_specs = plan.ret_specs if plan else bulk_create_returning_specs(
                            schema, with_pk, on_conflict
                        )
                        meta = _get_returning_wire_coercions(schema, ret_specs, conn) if ret_specs else None
                        if ret_specs and meta is None:
                            return await _fb("non_primitive_or_converter")
                    if use_compiler:
                        query = InsertQuery(
                            schema.model,
                            on_conflict=on_conflict,
                            update_fields=resolved_update_fields,
                            unique_fields=resolved_unique_fields,
                        )
                        query.insert_values(fields, batch, raw=True)
                        await _ensure_async_pg_version(target, compiler_connection=conn)
                        compiler = query.get_compiler(connection=conn)
                        compiler.returning_fields = [spec.field for spec in ret_specs] or None
                        (sql, params), = compiler.as_sql()
                        statements.append((sql, _PgCursorParams(params), meta[0] if meta else None))
                        start += span
                        continue
                    if plan is not None and can_roll_back and _prepare_duration_bindings(conn, plan, step):
                        client_binding = True
                    if server_binding and plan is not None:
                        if (
                            len(batch) == 1
                            or step == 1
                            or plan.mixed_col_indices
                            or _requires_scalar_insert_bindings(plan.active_specs, conn)
                        ):
                            for row in plan.row_values:
                                target.validate_write_bindings(plan.active_specs, row, mark_rollback=False)
                        elif len(batch) % step == 1:
                            target.validate_write_bindings(
                                plan.active_specs, plan.row_values[-1], mark_rollback=False
                            )
                except Exception as exc:
                    if can_roll_back and span > step and isinstance(
                        exc,
                        (TypeError, ValueError, OverflowError, ValidationError, DataError, ProgrammingError, struct.error),
                    ):
                        span = step
                        continue
                    if can_roll_back and atomic:
                        try:
                            if statements:
                                await _exec_bulk_create_groups(
                                    target, statements, with_pk_end, apply_returned_fields,
                                    client_binding=client_binding,
                                )
                        finally:
                            target.mark_for_rollback()
                    raise
                if plan is None:
                    return await _fb("unsupported_filter_or_value")
                inserts = iter_bulk_create_statements(
                    schema, plan, conn, step, on_conflict, unique_cols, update_cols
                )
                for index, (sql, params) in enumerate(inserts):
                    rows = min(step, len(batch) - index * step)
                    resolved = _resolve_bulk_insert_params(
                        params, conn, plan.active_specs, rows, bool(plan.mixed_col_indices)
                    )
                    if resolved is None:
                        return await _fb("non_primitive_or_converter")
                    if ordered_json:
                        resolved = _PgCursorParams(resolved)
                    statements.append((sql, resolved, meta[0] if meta else None))
                start += span
            groups[with_pk] = (group, ret_specs, meta)
            if with_pk:
                with_pk_end = len(statements)

        if not await _exec_bulk_create_groups(
            target, statements, with_pk_end, apply_returned_fields, client_binding=client_binding
        ):
            return await _fb("async_wire_exec_fallback")
        _record_target_wire_execution(target)
        return objs_list

    if schema.pg_write_casts or needs_bulk_returning_plan(schema, objs_with_pk) or (
        can_roll_back
        and batch_size
        and batch_size < len(objs_list)
        and any(s.is_json and getattr(s.field, "encoder", None) is not None for s in schema.concrete_fields)
    ):
        return await insert_returning_groups()
    if server_binding and len(objs_list) > 1:
        for group, specs in (
            (objs_with_pk, schema.insert_fields_with_pk),
            (objs_without_pk, schema.insert_fields_without_pk),
        ):
            if not group:
                continue
            step = batch_size or len(group)
            if step == 1 or len(group) % step == 1 or _requires_scalar_insert_bindings(specs, conn):
                return await insert_returning_groups()

    has_non_unnest_field = any(
        s.is_json or s.is_binary or s.is_pg_array or s.is_custom_presave_ok
        for s in schema.concrete_fields
    )
    use_pg_unnest = not has_non_unnest_field

    want_returning_with_pk = _upsert_returns_supplied_pk(schema, on_conflict)
    want_returning_without_pk = on_conflict is None or on_conflict == OnConflict.UPDATE
    conflict_mode = (
        "ignore"
        if on_conflict == OnConflict.IGNORE
        else ("update" if on_conflict == OnConflict.UPDATE else "")
    )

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
            params_with_pk = prepare_bulk_create_rich_params(
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                columnar=want_columnar,
                check_empty_fields_cache=False,
            )
        if params_with_pk is None and schema.all_fields_with_pk_rich_ok:
            params_with_pk = _prepare_bulk_create_extended_params(
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                columnar=want_columnar,
            )
        if params_with_pk is None:
            if can_roll_back:
                return await insert_returning_groups()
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
            params_without_pk = prepare_bulk_create_rich_params(
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                columnar=want_columnar,
                check_empty_fields_cache=False,
            )
        if params_without_pk is None and schema.all_fields_without_pk_rich_ok:
            params_without_pk = _prepare_bulk_create_extended_params(
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                columnar=want_columnar,
            )
        if params_without_pk is None:
            if can_roll_back:
                return await insert_returning_groups()
            return await _fb("unsupported_filter_or_value")

    if server_binding and len(objs_list) == 1:
        if params_with_pk is not None:
            target.validate_write_bindings(schema.insert_fields_with_pk, params_with_pk, mark_rollback=False)
        elif params_without_pk is not None:
            target.validate_write_bindings(
                schema.insert_fields_without_pk, params_without_pk, mark_rollback=False
            )

    ret_pk_coercions: list[int] | None = None
    ret_pk_converters: tuple[Any, ...] = ()
    if (objs_with_pk and want_returning_with_pk) or (objs_without_pk and want_returning_without_pk):
        ret_meta = _get_returning_wire_coercions(schema, (schema.pk_spec,), conn)
        if ret_meta is None:
            return await _fb("non_primitive_or_converter")
        ret_pk_coercions = list(ret_meta[0])
        ret_pk_converters = ret_meta[1]

    statements: list[tuple[str, tuple[Any, ...], list[int] | None]] = []

    if objs_with_pk and params_with_pk is not None:
        max_batch_with = conn.ops.bulk_batch_size(
            [s.field for s in schema.insert_fields_with_pk], objs_with_pk
        )
        step_with_pk = max(min(batch_size, max_batch_with) if batch_size else max_batch_with, 1)
        cols = list(schema.insert_columns_with_pk)
        col_count = len(cols)
        ret_col = schema.pk_column if want_returning_with_pk else None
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
                    ret_col,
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
                        ret_col,
                    )
                    if conflict_mode
                    else compile_insert(schema.table, cols, chunk_len, None, ignore_conflicts)
                )
                chunk_params = params_with_pk[start * col_count : end * col_count]
            resolved_chunk = _resolve_bulk_insert_params(
                chunk_params, conn, schema.insert_fields_with_pk, chunk_len
            )
            if resolved_chunk is None:
                return await _fb("non_primitive_or_converter")
            statements.append((exec_sql, resolved_chunk, ret_pk_coercions if want_returning_with_pk else None))

    with_pk_end = len(statements)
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
            resolved_chunk = _resolve_bulk_insert_params(
                chunk_params, conn, schema.insert_fields_without_pk, chunk_len
            )
            if resolved_chunk is None:
                return await _fb("non_primitive_or_converter")
            if want_returning_without_pk:
                statements.append((exec_sql, resolved_chunk, ret_pk_coercions))
            else:
                statements.append((exec_sql, resolved_chunk, None))

    def apply_returned_keys(with_pk: bool, results: list[tuple[int, Any]]) -> None:
        group = objs_with_pk if with_pk else objs_without_pk
        returning = want_returning_with_pk if with_pk else want_returning_without_pk
        if not returning:
            if with_pk:
                finalize_bulk_insert_objs(group, pk_attname, db_alias, None)
            return
        rows = [row for _, part in results if part for row in part]
        if ret_pk_converters:
            rows = apply_row_converters(rows, list(ret_pk_converters), conn)
        finalize_bulk_insert_objs(group, pk_attname, db_alias, rows)

    if not await _exec_bulk_create_groups(target, statements, with_pk_end, apply_returned_keys):
        return await _fb("async_wire_exec_fallback")

    _record_target_wire_execution(target)
    return objs_list


def _bulk_update_expression_statements(
    qs: QuerySet,
    schema: ModelNativeSchema,
    objs: list[Any],
    specs: list[FieldSpec],
    size: int,
    target: _AsyncExecTarget,
    *,
    use_compiler: bool,
) -> list[tuple[str, tuple[Any, ...], None]] | None:
    if size < 1:
        return None
    if not use_compiler and not any(
        hasattr(obj.__dict__.get(spec.attname), "resolve_expression")
        for spec in specs for obj in objs
    ):
        return None

    def prepare_scalar(spec: FieldSpec, value: Any) -> Any:
        if use_compiler:
            return value
        try:
            ok, prepared = target.prepare_field_value(spec, value)
        except (TypeError, ValueError, ValidationError, DataError, OverflowError):
            return value
        return prepared if ok else value

    conn = target.conn
    statements = []
    for start in range(0, len(objs), size):
        batch = objs[start : start + size]
        if schema.is_composite_pk:
            keys = [
                tuple(prepare_scalar(spec, val) for spec, val in zip(schema.pk_specs, obj.pk))
                for obj in batch
            ]
        else:
            keys = [prepare_scalar(schema.pk_spec, obj.pk) for obj in batch]
        query = qs.filter(pk__in=keys)
        plan = getattr(query, "_native_plan", None)
        if plan is None and not (use_compiler and _materialized_write_query(query) is not None):
            return None
        updates = {}
        for spec in specs:
            field = spec.field
            branches = []
            for obj, key in zip(batch, keys):
                if spec.attname not in obj.__dict__:
                    return None
                value = obj.__dict__[spec.attname]
                if not hasattr(value, "resolve_expression"):
                    if not use_compiler and _defer_bulk_update_value(spec, value):
                        return None
                    value = Value(prepare_scalar(spec, value), output_field=field)
                branches.append(When(pk=key, then=value))
            updates[spec.attname] = Cast(Case(*branches, output_field=field), output_field=field)

        if use_compiler:
            statement = _compile_update_statement(query, target, updates)
            if statement is None:
                return None
            if statement[0]:
                statements.append((*statement, None))
            continue

        dbs: set[str] = set()
        assignments, reason = prepare_update_assignments(schema, updates, subquery_dbs=dbs)
        if reason or assignments is None or any(db != conn.alias for db in dbs):
            return None
        if any(type(val) is NativeExpr and val.function_flags() & ~_VERSION_INDEPENDENT_FUNCTIONS for _, val in assignments):
            return None
        empty, sql_str, params = plan.compile_update("postgresql", assignments)
        if empty:
            continue
        if len(params) > _PG_MAX_BIND_PARAMS:
            return None
        resolved = _resolve_wire_params(params, conn)
        if resolved is None:
            return None
        statements.append((sql_str, resolved, None))
    return statements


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
        if _is_async_wire_active():
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
        return 0

    if not _is_async_wire_active():
        return await orig_abulk_update(
            self, objs_tuple, [f.name for f in field_objs], batch_size=batch_size
        )

    self, objs_tuple = prepare_bulk_identity(self, objs_tuple, field_objs)
    source = self

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_abulk_update(
            source, objs_tuple, [f.name for f in field_objs], batch_size=batch_size
        )

    if not _has_standard_qs_methods(self, _BULK_UPDATE_METHODS):
        return await _fb("custom_queryset_method")

    self = _prepare_async_queryset(self, "bulk_update", for_write=True)
    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None or schema.is_mti:
        return await _fb("model_inheritance_or_proxy")

    retained_query = _materialized_write_query(self)
    rejects_filter = getattr(self, "_native_combinator_op", None) is not None or (
        type(self._query) is sql.Query and (self._query.combinator or self._query.is_sliced)
    )
    if (
        ((plan is None or has_non_shadow_query(self)) and retained_query is None and not rejects_filter)
        or getattr(self, "_deferred_filter", None) is not None
        or getattr(self, "_native_has_outer_ref", False)
    ):
        return await _fb("direct_query_access")
    use_compiler = bool(
        rejects_filter
        or retained_query is not None
        or self._native_filtered_relations
        or plan.has_group_by()
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or self._native_annotations
        or plan.function_flags(False, False) & ~_VERSION_INDEPENDENT_FUNCTIONS
    )

    if any(
        not (spec.fast_type_tag or spec.is_rich or spec.is_custom_presave_ok)
        for spec in schema.pk_specs
    ):
        return await _fb("unsupported_filter_or_value")

    field_specs: list[FieldSpec] = []
    seen_attnames: set[str] = set()
    for f in field_objs:
        if getattr(f, "generated", False):
            return await _fb("custom_field_presave_or_default")
        if has_custom_save_preparation(f):
            use_compiler = True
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

    source._for_write = True
    db_alias = self.db
    target, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or target is None:
        return await _fb(reason or "guard_rejected")
    conn = target.conn

    if use_compiler:
        if not target.in_transaction:
            return await _fb("direct_query_access")
        where_is_empty, extra_where_sql, extra_where_params = False, "", ()
    else:
        ok_where, where_is_empty, extra_where_sql, extra_where_params, where_reason = (
            _compile_bulk_update_where(self, plan, schema, conn, db_alias)
        )
        if not ok_where:
            return await _fb(where_reason or "direct_query_access")

    prepare_related_fields_for_bulk(
        objs_list,
        schema,
        "bulk_update",
        field_specs=field_specs,
        field_objs=field_objs,
    )

    max_batch_size = conn.ops.bulk_batch_size([opts.pk, opts.pk, *field_objs], objs_tuple)
    size = min(batch_size, max_batch_size) if batch_size else max_batch_size
    for start in range(0, len(objs_list), size):
        batch = objs_list[start : start + size]
        for spec in field_specs:
            for obj in batch:
                if spec.attname not in obj.__dict__ and not await _load_deferred_save_fields(obj, (spec,)):
                    return await _fb("deferred_fields")

    split = target.in_transaction and size < len(objs_list)
    try:
        batches_params = None if use_compiler else _prepare_bulk_update_batches(
            conn, objs_list, schema.pk_specs, field_specs, max_batch_size, batch_size, len(extra_where_params),
            where_is_empty=where_is_empty,
            async_wire=True,
            prepare_value=target.prepare_field_value,
        )
    except Exception as exc:
        if not split or not isinstance(
            exc, (TypeError, ValueError, ValidationError, DataError, OverflowError, struct.error)
        ):
            target.mark_for_rollback(exc)
            raise
        batches_params = None
        use_compiler = True
    statements: list[tuple[str, tuple[Any, ...], list[int] | None]] = []
    if batches_params is None:
        use_compiler = use_compiler or (schema.is_composite_pk and plan.has_joins()) or (
            target.in_transaction and any(spec.is_json for spec in field_specs)
        )
        try:
            prepared = prepare_bulk_expressions(objs_tuple, field_objs)
            if prepared is not objs_tuple:
                objs_tuple = prepared
                objs_list = list(prepared)
            expr_statements = None if use_compiler else _bulk_update_expression_statements(
                self, schema, objs_list, field_specs, size, target, use_compiler=False
            )
            if expr_statements is None and target.in_transaction:
                await _ensure_async_pg_version(target, compiler_connection=conn)
                rows_updated = 0
                async with _write_scope(target):
                    window = get_window_bulk_queries(
                        self, objs_tuple, field_objs, size, async_wire=True
                    )
                    selections = []
                    if window is not None:
                        self, size, selections = window
                    if selections:
                        eligible = []
                        for group in selections:
                            keys = []
                            for rows in group.queries:
                                ok, selected = await _execute_compiled_projection(rows, target, rows.query)
                                if not ok or selected is None:
                                    return await _fb("unsupported_filter_or_value")
                                keys.extend(selected)
                            eligible.append(keys)
                        batches = iter_window_bulk_batches(self, size, selections, eligible)
                    else:
                        batches = ((i, i + size, self) for i in range(0, len(objs_list), size))
                    for start, stop, source_qs in batches:
                        batch = objs_list[start:stop]
                        compiled = _bulk_update_expression_statements(
                            source_qs, schema, batch, field_specs, size, target, use_compiler=True
                        )
                        if compiled is None:
                            return await _fb("unsupported_filter_or_value")
                        for update_sql, params, _ in compiled:
                            result = await _target_exec_write(target, update_sql, params)
                            if result is None:
                                if start:
                                    target.mark_for_rollback()
                                return await _fb("async_wire_exec_fallback")
                            rows_updated += max(0, result[0])
                _record_target_wire_execution(target)
                return rows_updated
        except Exception as exc:
            target.mark_for_rollback(exc)
            raise
        if expr_statements is None:
            return await _fb("unsupported_filter_or_value")
        statements.extend(expr_statements)
        batches_params = []

    if where_is_empty or (not statements and not batches_params):
        record_native_execution(empty_short_circuit=True)
        _ASYNC_WIRE_TELEMETRY.record_execution()
        record_external_wire_execution()
        return 0

    field_columns = [spec.column for spec in field_specs]
    extra_pk_cols = [spec.column for spec in schema.pk_specs[1:]] or None
    row_width = _bulk_update_row_width(len(schema.pk_specs), len(field_specs))
    pg_cast = [spec.field.cast_db_type(conn) for spec in field_specs]
    if any(not t for t in pg_cast):
        return await _fb("unsupported_filter_or_value")

    ordered_json = len(batches_params) > 1 and any(spec.is_json for spec in field_specs)
    sql_by_chunk_len: dict[int, str] = {}
    for batch_params in batches_params:
        chunk_len = len(batch_params) // row_width
        sql_str = sql_by_chunk_len.get(chunk_len)
        if sql_str is None:
            sql_str = compile_bulk_update(
                schema.table,
                schema.pk_column,
                field_columns,
                chunk_len,
                pg_cast,
                extra_pk_cols,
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
        if ordered_json:
            resolved_chunk = _PgCursorParams(resolved_chunk)
        statements.append((sql_str, resolved_chunk, None))

    batch_results = await _exec_atomic_write_batch(target, statements)
    if batch_results is None:
        return await _fb("async_wire_exec_fallback")

    rows_updated = sum(int(res[0]) for res in batch_results if res[0] and res[0] > 0)
    _record_target_wire_execution(target)
    return rows_updated


def _prepare_async_upsert_lookup(
    qs: QuerySet,
    plan: Any,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    target: _AsyncExecTarget,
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
    tuple[tuple[int, Any, list[Any]], ...],
    str | None,
]:
    conn = target.conn
    select_cols = tuple(s.column for s in selected_specs) if is_deferred_active else schema.columns
    select_refs = (
        tuple((s.parent_join_key, s.column) for s in selected_specs)
        if is_deferred_active
        else schema.select_refs
    )
    if is_deferred_active:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items, {}, conn, allow_cursor=True
        )
        if not v_eligible:
            return False, False, "", (), (), b"", False, (), "non_primitive_or_converter"
        attnames = tuple(s.attname for s in selected_specs)
        use_inline = not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )
    else:
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, allow_cursor=True
        )
        if not eligible:
            return False, False, "", (), (), b"", False, (), "non_primitive_or_converter"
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
                return False, False, "", (), (), b"", False, (), "non_primitive_or_converter"
            return (
                True,
                False,
                sql_sel,
                resolved_params,
                attnames,
                coercions_b,
                use_inline,
                custom_converters,
                None,
            )

    ok_plan, lookup_is_empty, lookup_plan, lookup_reason = _build_upsert_lookup_plan(
        qs,
        plan,
        schema,
        kwargs,
        conn,
        db_alias,
        force_for_update=for_update,
        select_refs=select_refs,
        in_async_transaction=target.in_transaction,
    )
    if not ok_plan:
        lock = None if for_update else getattr(qs, "_native_for_update", None)
        if (
            (kwargs or lock)
            and not _can_delegate_upsert(target)
            and sql.Query.add_q is _ORIG_QUERY_ADD_Q
        ):
            query = sql.Query(schema.model)
            try:
                query.add_q(models.Q(**kwargs))
                if lookup_reason == "unsupported_filter_or_value" and any(
                    _is_compilable_field_lookup(lookup) for lookup in query.where.leaves()
                ):
                    lookup_reason = "compiled_lookup"
                compiler = query.get_compiler(connection=conn)
                compiler.as_sql()
                if lock and lock[2]:
                    query.select_for_update_of = lock[2]
                    compiler.get_select_for_update_of_arguments()
            except EmptyResultSet:
                return True, True, "", (), attnames, coercions_b, use_inline, custom_converters, None
        return (
            False,
            False,
            "",
            (),
            (),
            b"",
            False,
            (),
            lookup_reason or "unsupported_filter_or_value",
        )
    if lookup_is_empty:
        return True, True, "", (), attnames, coercions_b, use_inline, custom_converters, None
    is_empty, sql_sel, raw_params = lookup_plan.compile_select("postgresql")
    if is_empty:
        return True, True, "", (), attnames, coercions_b, use_inline, custom_converters, None
    resolved_params = _resolve_wire_params(raw_params, conn)
    if resolved_params is None:
        return False, False, "", (), (), b"", False, (), "non_primitive_or_converter"
    return (
        True,
        False,
        sql_sel,
        resolved_params,
        attnames,
        coercions_b,
        use_inline,
        custom_converters,
        None,
    )


class _UpsertFallback(Exception):
    pass


async def _execute_upsert(
    target: _AsyncExecTarget,
    operation: Callable[[], Any],
    fallback: Callable[[str], Any],
) -> tuple[Any, bool]:
    try:
        async with _write_scope(target):
            return await operation()
    except _UpsertFallback as exc:
        return await fallback(str(exc))


@asynccontextmanager
async def _upsert_savepoint(
    target: _AsyncExecTarget, *, wrap_pool: bool
) -> AsyncIterator[_AsyncExecTarget]:
    if wrap_pool and target.kind == "pool":
        alias = target.conn.alias
        async with aatomic(using=alias):
            active, reason = await _resolve_async_pg_target_for_db(alias)
            if active is None:
                raise _UpsertFallback(reason or "guard_rejected")
            yield active
        return
    if not target.in_transaction:
        yield target
        return
    sid = f"stochelo_upsert_sp_{next(_UPSERT_SP_COUNTER)}"
    await _target_savepoint(target, sid)
    try:
        yield target
        await _target_release_savepoint(target, sid)
    except BaseException:
        state = target.tx_state if target.tx_state is not None else target.conn
        try:
            await _await_shielded(_target_rollback_and_release_savepoint(target, sid))
        except Exception:
            state.needs_rollback = True
        else:
            state.needs_rollback = False
            state.rollback_exc = None
        raise


async def _insert_for_upsert(
    target: _AsyncExecTarget,
    db_alias: str,
    schema: ModelNativeSchema,
    resolved: dict[str, Any],
    qs: QuerySet,
) -> tuple[Any, bool]:
    async with _upsert_savepoint(target, wrap_pool=target.obs.has_wrappers) as active:
        ok, instance, reason = await _async_create_on_target(
            active, db_alias, schema, resolved, upsert=True
        )
        if not ok:
            raise _UpsertFallback(reason or "async_wire_exec_fallback")
    if HAS_FETCH_MODES and instance is not None:
        instance._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
    _record_target_wire_execution(active)
    return instance, True


def _can_delegate_upsert(target: _AsyncExecTarget) -> bool:
    return not target.in_transaction or (
        target.kind == "rust_session"
        and _get_same_thread_sync_conn(target.conn.alias) is not target.conn
        and _get_active_current_thread_executor() is not None
    )


def _upsert_lookup_schema(qs: QuerySet, plan: Any) -> ModelNativeSchema | None:
    combined = getattr(qs, "_native_combinator_plan", None) is not None
    if plan is None and not combined:
        if not _is_compiled_aggregate_projection(qs):
            return None
        schema = get_native_schema(qs.model)
    else:
        if has_non_shadow_query(qs):
            return None
        schema = getattr(qs, "_native_schema", None)
    if (
        schema is None
        or schema.is_mti
        or getattr(qs, "_deferred_filter", None) is not None
        or getattr(qs, "_native_has_outer_ref", False)
        or qs._iterable_class not in (
            ModelIterable, ValuesIterable, ValuesListIterable,
            FlatValuesListIterable, NamedValuesListIterable,
        )
    ):
        return None
    return schema


def _needs_compiled_upsert(qs: QuerySet, plan: Any) -> bool:
    return bool(
        plan is None
        or plan.has_group_by()
        or has_set_returning_default(qs)
        or plan.is_sliced()
        or qs._native_filtered_relations
        or plan.is_distinct()
        or plan.has_distinct_on()
        or qs._native_annotations
        or qs._native_select_related
        or qs._prefetch_related_lookups
        or qs._fields is not None
    )


def _upsert_lookup_query(qs: QuerySet, kwargs: dict[str, Any]) -> sql.Query:
    from stochelo.patch import _build_django_query_from_native

    native = getattr(qs, "_native_plan", None) is not None
    if not native and getattr(qs, "_native_combinator_plan", None) is None:
        query = qs._query.chain()
    else:
        query = _build_django_query_from_native(qs).chain()
    if kwargs:
        if query.combinator:
            raise NotSupportedError(
                f"Calling QuerySet.get(...) with filters after {query.combinator}() is not supported."
            )
        if query.is_sliced:
            raise TypeError("Cannot filter a query once a slice has been taken.")
        query.add_q(models.Q(**kwargs))
    if can_clear_get_ordering(query):
        query.clear_ordering(force=True)
    query.set_limits(high=MAX_GET_RESULTS)
    return with_native_join_guards(query) if native else query


async def _fetch_compiled_upsert_rows(
    qs: QuerySet, target: _AsyncExecTarget, query: sql.Query
) -> list[Any]:
    lookups = qs._prefetch_related_lookups if qs._iterable_class is ModelIterable else ()
    ok, rows = await _execute_compiled_projection(qs, target, query.clone())
    if not ok or rows is None:
        raise _UpsertFallback("async_wire_exec_fallback")
    if rows and lookups:
        supported, reason = _preflight_async_prefetch_lookups(
            qs.model, get_native_schema(qs.model), lookups, target
        )
        if not supported:
            raise _UpsertFallback(reason or "prefetch_related")
        ok, reason = await _run_async_prefetch_related(rows, lookups, qs.db, target)
        if not ok:
            raise _UpsertFallback(reason or "prefetch_related")
    return rows


async def patched_aget_or_create_impl(
    self: QuerySet,
    orig_aget_or_create: Any,
    defaults: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[Any, bool]:
    if not _is_async_wire_active():
        return await orig_aget_or_create(self, defaults=defaults, **kwargs)

    source = self

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_aget_or_create(source, defaults=defaults, **kwargs)

    if not _has_standard_qs_methods(self, _GET_OR_CREATE_METHODS):
        return await _fb("custom_queryset_method")

    self = _prepare_async_queryset(self, "get_or_create", for_write=True)
    plan = getattr(self, "_native_plan", None)
    schema = get_write_schema(_upsert_lookup_schema(self, plan))
    if schema is None:
        return await _fb("unsupported_upsert_plan")

    compiled = _needs_compiled_upsert(self, plan)
    if compiled and type(self) is not QuerySet:
        return await _fb("unsupported_upsert_plan")
    requires_transaction = compiled or getattr(self, "_native_for_update", None) is not None
    if requires_transaction:
        self._for_write = True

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

    source._for_write = True
    db_alias = self.db
    target, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or target is None:
        return await _fb(reason or "guard_rejected")
    if requires_transaction and not target.in_transaction:
        return await _fb("unsupported_upsert_plan")
    conn = target.conn

    query = None
    if not compiled:
        ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
            schema, getattr(self, "_native_deferred", None)
        )
        if not ok_def:
            return await _fb("deferred_fields")
        (
            ok_sel,
            lookup_is_empty,
            sql_sel,
            sel_params,
            attnames,
            coercions_b,
            use_inline,
            sel_converters,
            sel_reason,
        ) = _prepare_async_upsert_lookup(
            self,
            plan,
            schema,
            kwargs,
            target,
            db_alias,
            is_deferred_active=is_deferred_active,
            selected_specs=selected_specs,
            for_update=False,
        )
        if not ok_sel:
            if type(self) is not QuerySet or sel_reason not in (
                "has_joins_or_relations", "compiled_lookup"
            ):
                return await _fb(sel_reason or "unsupported_filter_or_value")
            compiled = True
    if compiled:
        if not target.in_transaction:
            return await _fb("unsupported_upsert_plan")
        query = _upsert_lookup_query(self, kwargs)

    async def _lookup() -> list[Any]:
        if query is not None:
            return await _fetch_compiled_upsert_rows(self, target, query)
        if lookup_is_empty:
            return []
        rows = await _target_exec_models(
            target, sql_sel, sel_params, cls, db_alias, attnames, coercions_b, use_inline
        )
        if rows is None:
            raise _UpsertFallback("async_wire_exec_fallback")
        if sel_converters and rows:
            _apply_model_attr_converters_fast(rows, attnames, sel_converters, conn)
        if len(rows) == 1:
            if HAS_FETCH_MODES:
                apply_fetch_mode_to_models(rows, getattr(self, "_fetch_mode", None))
            _apply_known_related_objects(self, rows)
            _record_target_wire_execution(target)
        return rows

    async def _get_or_create() -> tuple[Any, bool]:
        hydrated = await _lookup()
        if len(hydrated) == 1:
            return hydrated[0], False
        if len(hydrated) > 1:
            _raise_multiple_objects(cls, len(hydrated))

        params = self._extract_model_params(defaults, **kwargs)
        if _can_delegate_upsert(target) and any(callable(v) for v in params.values()):
            raise _UpsertFallback("callable_defaults")
        resolved = dict(resolve_callables(params))
        if schema.file_fields and kwargs_has_uncommitted_file(schema, resolved):
            raise _UpsertFallback("uncommitted_file")

        try:
            return await _insert_for_upsert(target, db_alias, schema, resolved, self)
        except IntegrityError:
            try:
                retry_rows = await _lookup()
            except _UpsertFallback:
                retry_rows = []
            if len(retry_rows) == 1:
                return retry_rows[0], False
            if len(retry_rows) > 1:
                _raise_multiple_objects(cls, len(retry_rows))
            raise

    return await _execute_upsert(target, _get_or_create, _fb)


def _updated_generated_specs(
    schema: ModelNativeSchema,
    updated_names: set[str],
) -> tuple[FieldSpec, ...]:
    return tuple(
        spec for spec in schema.generated_fields
        if any(field.attname in updated_names for field in spec.field.referenced_fields)
    )


def _with_update_returning(sql: str, specs: tuple[FieldSpec, ...], conn: Any) -> str:
    return sql + " RETURNING " + ", ".join(conn.ops.quote_name(s.column) for s in specs)


def _returned_updates(
    specs: tuple[FieldSpec, ...],
    rows: list[Any],
    converters: tuple[Any, ...],
    conn: Any,
) -> list[tuple[str, Any]]:
    if converters:
        rows = apply_row_converters(rows, list(converters), conn)
    return [(spec.attname, value) for spec, value in zip(specs, rows[0])]


def _prepare_async_uoc_update(
    schema: ModelNativeSchema,
    write_meta: Any,
    resolved_update_defaults: dict[str, Any],
    target: _AsyncExecTarget,
    preserved: tuple[FieldSpec, ...],
    *,
    prepare_value: PrepareWriteValue | None = None,
) -> tuple[
    bool,
    str | None,
    tuple[Any, ...] | None,
    list[tuple[str, Any]],
    list[tuple[str, Any, bool]],
]:
    conn = target.conn
    if not resolved_update_defaults and not write_meta.extra_uoc_specs:
        return True, None, None, [], []
    if any(
        type(s.field) not in (models.DateField, models.DateTimeField, models.TimeField)
        for s in preserved
    ):
        return False, None, None, [], []

    uoc_names = set(resolved_update_defaults)
    update_specs: list[FieldSpec] = [
        s
        for s in write_meta.non_pk_fields
        if s.auto_now or s.name in uoc_names or s.attname in uoc_names
    ]
    if not update_specs and not preserved:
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

        if spec.is_foreign_key and spec.name in resolved_update_defaults and (
            router.routers or spec.attname in resolved_update_defaults or spec.field.one_to_one
        ):
            return False, None, None, [], []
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
                    if raw_val._state.db != conn.alias:
                        return False, None, None, [], []
                    if not raw_val._is_pk_set():
                        if prepare_value is None:
                            return False, None, None, [], []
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
        if not ok and prepare_value is not None:
            ok, db_param = prepare_value(spec, raw_val)
        if not ok:
            return False, None, None, [], []
        upd_params.append(db_param)
        attr_updates.append((spec.attname, raw_val))

    try:
        target.validate_write_bindings(update_specs, upd_params, mark_rollback=False)
    except (DataError, OverflowError, struct.error):
        if prepare_value is None:
            return False, None, None, [], []
        raise
    resolved_prefix = _resolve_wire_params(tuple(upd_params), conn)
    if resolved_prefix is None:
        return False, None, None, [], []
    if schema.is_composite_pk or preserved or schema.pg_write_casts:
        sql_upd = compile_multi_pk_update(
            schema.table,
            [s.column for s in schema.pk_specs],
            [s.column for s in update_specs],
            preserved_cols=[s.column for s in preserved],
            pg_casts=schema.pg_write_casts,
        )
    else:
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
    if not _is_async_wire_active():
        return await orig_aupdate_or_create(
            self, defaults=defaults, create_defaults=create_defaults, **kwargs
        )

    source = self

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_aupdate_or_create(
            source, defaults=defaults, create_defaults=create_defaults, **kwargs
        )

    if not _has_standard_qs_methods(self, _UPDATE_OR_CREATE_METHODS):
        return await _fb("custom_queryset_method")

    update_defaults = defaults or {}
    effective_create_defaults = update_defaults if create_defaults is None else create_defaults

    self = _prepare_async_queryset(self, "update_or_create", for_write=True)
    plan = getattr(self, "_native_plan", None)
    schema = get_write_schema(_upsert_lookup_schema(self, plan))
    if schema is None:
        return await _fb("unsupported_upsert_plan")

    compiled = _needs_compiled_upsert(self, plan)
    if compiled and type(self) is not QuerySet:
        return await _fb("unsupported_upsert_plan")
    requires_transaction = compiled or getattr(self, "_native_for_update", None) is not None
    if requires_transaction:
        self._for_write = True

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

    full_save = not cls._meta._non_pk_concrete_field_names.issuperset(update_defaults)

    source._for_write = True
    db_alias = self.db
    target, reason = await _resolve_async_pg_target_for_db(
        db_alias, getattr(self, "_native_subquery_dbs", ())
    )
    if reason is not None or target is None:
        return await _fb(reason or "guard_rejected")
    if requires_transaction and not target.in_transaction:
        return await _fb("unsupported_upsert_plan")
    has_update_callables = any(callable(v) for v in update_defaults.values())
    if _can_delegate_upsert(target):
        if full_save:
            return await _fb("unsupported_write_option")
        if has_update_callables:
            return await _fb("callable_defaults")
    query = None
    if not compiled:
        ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
            schema, getattr(self, "_native_deferred", None)
        )
        if not ok_def:
            return await _fb("deferred_fields")

        preserved = () if full_save else tuple(
            s for s in write_meta.extra_uoc_specs
            if not s.auto_now and s.name not in update_defaults and s.attname not in update_defaults
        )
        blocked_field = None
        if is_deferred_active and preserved:
            selected = {s.attname for s in selected_specs}
            missing = [s.attname for s in preserved if s.attname not in selected]
            if missing:
                if HAS_FETCH_MODES and self._fetch_mode is models.FETCH_RAISE:
                    blocked_field = missing[0]
                else:
                    selected.update(missing)
                    selected_specs = tuple(s for s in schema.concrete_fields if s.attname in selected)
        conn = target.conn

        (
            ok_sel,
            lookup_is_empty,
            sql_sel_fu,
            sel_params,
            attnames,
            coercions_b,
            use_inline,
            sel_converters,
            sel_reason,
        ) = _prepare_async_upsert_lookup(
            self,
            plan,
            schema,
            kwargs,
            target,
            db_alias,
            is_deferred_active=is_deferred_active,
            selected_specs=selected_specs,
            for_update=True,
        )
        if not ok_sel:
            if type(self) is not QuerySet or sel_reason not in (
                "has_joins_or_relations", "compiled_lookup"
            ):
                return await _fb(sel_reason or "unsupported_filter_or_value")
            compiled = True
    if compiled:
        if not target.in_transaction:
            return await _fb("unsupported_upsert_plan")
        query = _upsert_lookup_query(self, kwargs)
        query.select_for_update = True
        query.select_for_update_nowait = False
        query.select_for_update_skip_locked = False
        query.select_for_update_of = ()
        query.select_for_no_key_update = False
        lookup_is_empty = False
    else:
        pk_col_idx = (
            tuple(attnames.index(s.attname) for s in schema.pk_specs)
            if schema.is_composite_pk
            else attnames.index(schema.pk_spec.attname)
        )

    def _locked_object(rows: list[Any]) -> Any:
        if sel_converters:
            _apply_model_attr_converters_fast(rows, attnames, sel_converters, conn)
        if HAS_FETCH_MODES:
            apply_fetch_mode_to_models(rows, getattr(self, "_fetch_mode", None))
        _apply_known_related_objects(self, rows)
        return rows[0]

    has_auto_now = any(spec.auto_now for spec in write_meta.extra_uoc_specs)

    async def _save_locked_object(
        target: _AsyncExecTarget, obj: models.Model, updates: Iterable[tuple[str, Any]]
    ) -> models.Model:
        for name, value in updates:
            setattr(obj, name, value)
        fields = None
        if not full_save:
            fields = set(update_defaults)
            for spec in write_meta.extra_uoc_specs:
                fields.update((spec.name, spec.attname))
        await patched_model_asave_impl(
            obj, None, using=db_alias, update_fields=fields, save_target=target
        )
        return obj

    async def _run_locked_update(target: _AsyncExecTarget) -> Any | None:
        if query is not None:
            rows = await _fetch_compiled_upsert_rows(self, target, query)
            if len(rows) > 1:
                _raise_multiple_objects(cls, len(rows))
            if not rows:
                return None
            return await _save_locked_object(target, rows[0], resolve_callables(update_defaults))

        probe_rows = None
        prepared = None
        if not has_auto_now and not full_save and not has_update_callables and blocked_field is None:
            prepared = _prepare_async_uoc_update(schema, write_meta, update_defaults, target, preserved)
        if prepared is None or not prepared[0]:
            if not has_auto_now and _can_delegate_upsert(target):
                raise _UpsertFallback("async_wire_exec_fallback")
            probe_rows = await _target_exec_models(
                target, sql_sel_fu, sel_params, cls, db_alias, attnames, coercions_b, use_inline
            )
            if probe_rows is None:
                raise _UpsertFallback("async_wire_exec_fallback")
            if len(probe_rows) > 1:
                _raise_multiple_objects(cls, len(probe_rows))
            if not probe_rows:
                return None
            if full_save or not schema.forward_fks_by_name.keys().isdisjoint(update_defaults):
                return await _save_locked_object(
                    target, _locked_object(probe_rows), resolve_callables(update_defaults)
                )
            resolved_upd = (
                dict(resolve_callables(update_defaults)) if has_update_callables else update_defaults
            )
            if blocked_field is not None:
                apply_fetch_mode_to_models(probe_rows, self._fetch_mode)
                getattr(probe_rows[0], blocked_field)
            if any(_requires_save_compiler(value) for value in resolved_upd.values()):
                return await _save_locked_object(target, _locked_object(probe_rows), resolved_upd.items())
            prepared = _prepare_async_uoc_update(
                schema, write_meta, resolved_upd, target, preserved, prepare_value=target.prepare_field_value
            )
        ok_u, sql_upd, upd_prefix, attr_updates, fk_cache_updates = prepared
        if not ok_u:
            raise _UpsertFallback("async_wire_exec_fallback")
        generated = ()
        ret_meta = None
        if schema.generated_fields and sql_upd is not None:
            updated_names = {name for name, _ in attr_updates}
            updated_names.update(s.attname for s in preserved)
            generated = _updated_generated_specs(schema, updated_names)
            if generated:
                ret_meta = _get_returning_wire_coercions(schema, generated, conn)
                if ret_meta is None:
                    raise _UpsertFallback("async_wire_exec_fallback")
                sql_upd = _with_update_returning(sql_upd, generated, conn)
        res = await _target_exec_select_for_update_and_write(
            target,
            sql_sel_fu,
            sel_params,
            pk_col_idx,
            sql_upd,
            upd_prefix,
            cls,
            db_alias,
            attnames,
            coercions_b,
            use_inline,
            ret_meta[0] if ret_meta else None,
            locked_rows=probe_rows,
        )
        if res is None:
            raise _UpsertFallback("async_wire_exec_fallback")
        rows, affected, returned = res
        if len(rows) > 1:
            _raise_multiple_objects(cls, len(rows))
        if len(rows) == 0:
            return None
        obj = _locked_object(rows)
        if sql_upd is not None and affected <= 0 and not target.last_short_circuited:
            raise obj.NotUpdated("Save with update_fields did not affect any rows.")
        if returned and ret_meta:
            attr_updates.extend(_returned_updates(generated, returned, ret_meta[1], conn))
        _apply_uoc_obj_updates(obj, attr_updates, fk_cache_updates, db_alias)
        _record_target_wire_execution(target)
        return obj

    async def _update_or_create() -> tuple[Any, bool]:
        if not lookup_is_empty:
            async with _upsert_savepoint(target, wrap_pool=has_auto_now) as active:
                updated_obj = await _run_locked_update(active)
            if updated_obj is not None:
                return updated_obj, False

        params = self._extract_model_params(effective_create_defaults, **kwargs)
        if _can_delegate_upsert(target) and any(callable(v) for v in params.values()):
            raise _UpsertFallback("callable_defaults")
        resolved_create = dict(resolve_callables(params))
        try:
            return await _insert_for_upsert(target, db_alias, schema, resolved_create, self)
        except IntegrityError:
            if lookup_is_empty:
                raise
            try:
                async with _upsert_savepoint(target, wrap_pool=has_auto_now) as active:
                    updated_obj = await _run_locked_update(active)
            except _UpsertFallback:
                updated_obj = None
            if updated_obj is not None:
                return updated_obj, False
            raise

    return await _execute_upsert(target, _update_or_create, _fb)


async def _load_deferred_save_fields(
    instance: models.Model,
    specs: tuple[FieldSpec, ...],
    *,
    save_target: _AsyncExecTarget | None = None,
) -> bool:
    missing = [s.attname for s in specs if s.attname not in instance.__dict__]
    if not missing or not instance._is_pk_set():
        return True
    try:
        return await _fetch_deferred_fields(instance, missing, save_target)
    except (FieldError, instance.DoesNotExist) as exc:
        if save_target is not None:
            save_target.mark_for_rollback(exc)
        raise


async def _fetch_deferred_fields(
    instance: models.Model, missing: list[str], save_target: _AsyncExecTarget | None
) -> bool:
    cls = type(instance)
    if (
        cls.refresh_from_db is not models.Model.refresh_from_db
        or cls.arefresh_from_db is not models.Model.arefresh_from_db
    ):
        return False
    if HAS_FETCH_MODES and instance._state.fetch_mode is not DEFAULT_FETCH_MODE:
        from django.db.models.fetch_modes import FETCH_PEERS, FETCH_RAISE

        if instance._state.fetch_mode is FETCH_RAISE:
            getattr(instance, missing[0])
        if instance._state.fetch_mode is not FETCH_PEERS:
            return False
        peers = [obj for ref in instance._state.peers if (obj := ref()) is not None]
        if len(peers) > 1:
            manager = cls._base_manager.using(peers[0]._state.db)
            for name in missing:
                pending = [obj for obj in peers if name not in obj.__dict__ and obj._is_pk_set()]
                rows = await manager.only(name).ain_bulk([obj.pk for obj in pending])
                for obj in pending:
                    if obj.pk in rows:
                        setattr(obj, name, getattr(rows[obj.pk], name))
                if name not in instance.__dict__:
                    raise cls.DoesNotExist(f"{cls._meta.object_name} matching query does not exist.")
            return True
    if save_target is not None and save_target.writing:
        await patched_model_arefresh_from_db_impl(
            instance, None, fields=missing, save_target=save_target
        )
    else:
        await instance.arefresh_from_db(fields=missing)
    return True


def _is_save_expression(value: Any) -> bool:
    return hasattr(value, "resolve_expression") and not isinstance(value, DatabaseDefault)


def _requires_save_compiler(value: Any) -> bool:
    return _is_save_expression(value) or _is_scalar_subclass(value)


async def _compile_expression_save(
    target: _AsyncExecTarget,
    schema: ModelNativeSchema,
    specs: tuple[FieldSpec, ...],
    data: dict[str, Any],
    update_fields: frozenset[str] | None,
    generated: tuple[FieldSpec, ...],
) -> tuple[str, tuple[Any, ...], tuple[FieldSpec, ...]] | None:
    if any(spec.attname not in data for spec in specs + schema.pk_specs):
        return None
    values = {spec.attname: data[spec.attname] for spec in specs}
    expressions = tuple(spec for spec in specs if _is_save_expression(values[spec.attname]))
    if not generated and not expressions and not any(
        _is_scalar_subclass(value) for value in values.values()
    ):
        return None
    dbs: set[str] = set()
    assignments, reason = prepare_update_assignments(
        schema, values, subquery_dbs=dbs, prepare_value=target.prepare_write_value
    )
    if any(db != target.conn.alias for db in dbs):
        return None
    returning = generated + tuple(
        spec for spec in expressions if update_fields is None or spec.name in update_fields
    )
    if (
        reason
        or not assignments
        or (returning and _save_pk_needs_compiler(schema, data, target.conn))
        or any(
            type(value) is NativeExpr and value.function_flags() & ~_VERSION_INDEPENDENT_FUNCTIONS
            for _, value in assignments
        )
    ):
        if not target.in_transaction:
            return None
        try:
            query = UpdateQuery(schema.model)
            query.add_q(models.Q(**{s.attname: data[s.attname] for s in schema.pk_specs}))
            query.add_update_fields([(s.field, None, values[s.attname]) for s in specs])
            await _ensure_async_pg_version(target, compiler_connection=target.conn)
            sql, params = query.get_compiler(connection=target.conn).as_sql()
        except Exception as exc:
            target.mark_for_rollback(exc)
            raise
        return sql, _PgCursorParams(params), returning
    plan = NativeQueryPlan(schema.native_schema)
    for spec in schema.pk_specs:
        ok, key = _prep_upsert_write_scalar(spec, data[spec.attname], target.conn)
        if not ok or key is None:
            return None
        plan = plan.with_filter(NativeFilter.atom(spec.column, "exact", key, None), False)
    empty, sql, params = plan.compile_update("postgresql", assignments)
    if empty:
        return None
    return sql, params, returning


async def _insert_with_expressions(
    target: _AsyncExecTarget,
    schema: ModelNativeSchema,
    instance: models.Model,
    specs: tuple[FieldSpec, ...],
    expressions: tuple[FieldSpec, ...],
) -> list[tuple[FieldSpec, Any]] | None:
    query = InsertQuery(schema.model)
    query.insert_values([spec.field for spec in specs], [instance], raw=True)
    returning = tuple(s for s in schema.concrete_fields if s.field.db_returning)
    returning += tuple(s for s in expressions if not s.field.db_returning)
    await _ensure_async_pg_version(target, compiler_connection=target.conn)
    compiler = query.get_compiler(connection=target.conn)
    compiler.returning_fields = [spec.field for spec in returning]
    try:
        (sql, params), = compiler.as_sql()
    except Exception as exc:
        target.mark_for_rollback(exc)
        raise
    return await _execute_insert_returning(target, schema, sql, params, returning, from_compiler=True)


async def patched_model_asave_impl(
    self: models.Model,
    orig_asave: Any,
    *,
    force_insert: Any = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Any = None,
    save_target: _AsyncExecTarget | None = None,
) -> None:
    if save_target is None and not _is_async_wire_active():
        return await orig_asave(
            self,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def _fb(reason: str) -> Any:
        if save_target is not None:
            raise _UpsertFallback(reason)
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

    schema = get_write_schema(get_native_schema(origin))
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
    target = save_target
    if target is None:
        target, reason = await _resolve_async_pg_target_for_db(db_alias)
        if reason is not None or target is None:
            return await _fb(reason or "guard_rejected")
    conn = target.conn

    if (schema.has_foreign_keys or write_meta.has_private_relations) and self._state.fields_cache:
        self._prepare_related_fields_for_save(operation_name="save")

    pk_attname = concrete_cls._meta.pk.attname
    pk_set = self._is_pk_set()
    update_fields_set: frozenset[str] | None = None
    if update_fields is not None:
        if not update_fields:
            record_native_execution(empty_short_circuit=True)
            _ASYNC_WIRE_TELEMETRY.record_execution()
            record_external_wire_execution()
            return
        update_fields_set = frozenset(update_fields)
        if not update_fields_set:
            raise AssertionError
        update_fields = update_fields_set
        not_updatable = update_fields_set.difference(origin._meta._non_pk_concrete_field_names)
        if not_updatable:
            raise ValueError(
                "The following fields do not exist in this model, are m2m "
                "fields, primary keys, or are non-concrete fields: %s"
                % ", ".join(not_updatable)
            )
    else:
        inst_dict = self.__dict__
        if not force_insert and db_alias == self._state.db and pk_set:
            deferred_fields = [s.attname for s in schema.concrete_fields if s.attname not in inst_dict]
            if deferred_fields:
                deferred_set = set(deferred_fields)
                loaded_fields = [
                    s.attname for s in write_meta.non_pk_fields if s.attname not in deferred_set
                ]
                if loaded_fields:
                    update_fields_set = frozenset(loaded_fields)

    std_update_base_mgr = is_standard_base_manager(concrete_cls)
    if not pk_set and not isinstance(self.__dict__.get(pk_attname), DatabaseDefault):
        auto_pk = concrete_cls._meta.pk.get_pk_value_on_save(self)
        if auto_pk is not None:
            setattr(self, pk_attname, auto_pk)
            pk_set = self._is_pk_set()

    if not pk_set and (force_update or update_fields_set):
        error = ValueError("Cannot force an update in save() with no primary key.")
        target.mark_for_rollback(error)
        raise error

    effective_force_insert = force_insert
    if (
        not effective_force_insert
        and not force_update
        and self._state.adding
        and write_meta.pk_has_default
    ):
        effective_force_insert = True

    updated = False

    try_update = pk_set and not effective_force_insert
    if try_update and not std_update_base_mgr:
        return await _fb("custom_save_or_init")
    if try_update and update_fields_set is None and not write_meta.non_pk_fields:
        try:
            query = sql.Query(concrete_cls)
            query.add_q(models.Q(pk=self.pk))
            statement, params = query.exists().get_compiler(connection=conn).as_sql()
            found = await _target_exec_exists(target, statement, _PgCursorParams(params))
        except EmptyResultSet:
            found = False
        except Exception as exc:
            target.mark_for_rollback(exc)
            raise
        if found is None:
            return await _fb("async_wire_exec_fallback")
        if target.last_short_circuited:
            return
        if found:
            self._state.db = db_alias
            self._state.adding = False
            _record_target_wire_execution(target)
            return
        if force_update:
            error = self.NotUpdated("Forced update did not affect any rows.")
            target.mark_for_rollback(error)
            raise error
    elif try_update:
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
                    if not update_fields_set or not schema.generated_fields:
                        return await _fb("unsupported_write_option")
                    self._state.db = db_alias
                    self._state.adding = False
                    record_native_execution(empty_short_circuit=True)
                    return
                upd_specs = tuple(target_specs) + schema.pk_specs
                upd_attnames = tuple(s.attname for s in upd_specs)
                upd_tags = [s.fast_type_tag for s in upd_specs]
                upd_all_fast = all(t != 0 for t in upd_tags)
                if schema.is_composite_pk or schema.pg_write_casts:
                    sql_upd = compile_multi_pk_update(
                        schema.table,
                        [s.column for s in schema.pk_specs],
                        [s.column for s in target_specs],
                        pg_casts=schema.pg_write_casts,
                    )
                else:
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
            if schema.auto_now_fields:
                for spec in schema.auto_now_fields:
                    setattr(self, spec.attname, compute_auto_now_value(spec))
            upd_specs = write_meta.full_update_specs
            upd_attnames = write_meta.full_update_attnames
            upd_tags = list(write_meta.full_update_type_tags)
            upd_all_fast = write_meta.all_fields_fast
            sql_upd = write_meta.full_update_sql

        if not await _load_deferred_save_fields(self, upd_specs, save_target=target):
            return await _fb("deferred_fields")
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
            prepare_value=target.prepare_write_value,
            async_tx=target.tx_state,
        )
        pk_count = len(schema.pk_specs)
        returning = (
            _updated_generated_specs(schema, set(upd_attnames[:-pk_count]))
            if schema.generated_fields else ()
        )
        if upd_params is None or (returning and _save_pk_needs_compiler(schema, self.__dict__, conn)):
            compiled = await _compile_expression_save(
                target, schema, upd_specs[:-pk_count], self.__dict__, update_fields_set, returning
            )
            if compiled is None:
                return await _fb("unsupported_filter_or_value")
            sql_upd, upd_params, returning = compiled
        elif any(p is None for p in upd_params[-pk_count:]):
            return await _fb("unsupported_filter_or_value")

        resolved_upd = target.resolve_write_params(upd_params)
        if resolved_upd is None:
            return await _fb("non_primitive_or_converter")

        client_binding = prepare_pg_update_binding(
            schema, self.__dict__, conn,
            save_fields=update_fields_set or origin._meta._non_pk_concrete_field_names,
            async_tx=target.tx_state,
        )
        if returning:
            ret_meta = _get_returning_wire_coercions(schema, returning, conn)
            if ret_meta is None:
                return await _fb("non_primitive_or_converter")
            rows = await _target_exec_write_returning(
                target,
                _with_update_returning(sql_upd, returning, conn),
                resolved_upd,
                ret_meta[0],
                client_binding=client_binding,
            )
            if rows is None:
                return await _fb("async_wire_exec_fallback")
            updated = bool(rows)
            if updated:
                pending_upd_defaults.extend(_returned_updates(returning, rows, ret_meta[1], conn))
        else:
            wire_res = await _target_exec_write(
                target, sql_upd, resolved_upd, client_binding=client_binding
            )
            if wire_res is None:
                return await _fb("async_wire_exec_fallback")
            updated = bool(wire_res[0] and wire_res[0] > 0)
        if target.last_short_circuited:
            return
        if updated:
            for att, val in pending_upd_defaults:
                if att not in upd_attnames[-pk_count:]:
                    self.__dict__[att] = val
            self._state.db = db_alias
            self._state.adding = False
            _record_target_wire_execution(target)
            return
        if force_update or update_fields_set:
            message = (
                "Forced update did not affect any rows."
                if force_update
                else "Save with update_fields did not affect any rows."
            )
            error = self.NotUpdated(message)
            target.mark_for_rollback(error)
            raise error

    if not updated:
        if schema.auto_now_or_add_fields:
            for spec in schema.auto_now_or_add_fields:
                setattr(self, spec.attname, compute_auto_now_value(spec))

        include_pk = pk_set or (not schema.pk_is_auto)
        insert_specs = (
            schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        )
        returning_pk = (not include_pk) and schema.pk_is_auto

        if not await _load_deferred_save_fields(self, insert_specs, save_target=target):
            return await _fb("deferred_fields")
        pending_ins_defaults: list[tuple[str, Any]] = []
        compiled_fields = tuple(
            spec for spec in insert_specs if _requires_save_compiler(self.__dict__.get(spec.attname))
        )
        if compiled_fields or schema.allowed_db_returning_field_objs:
            if compiled_fields:
                expressions = tuple(
                    spec for spec in compiled_fields if _is_save_expression(self.__dict__[spec.attname])
                )
                returned = await _insert_with_expressions(target, schema, self, insert_specs, expressions)
            else:
                prepared = prepare_save_insert(
                    schema, self, include_pk, conn, pending_ins_defaults,
                    prepare_value=target.prepare_write_value, async_tx=target.tx_state,
                )
                if prepared is None:
                    return await _fb("unsupported_filter_or_value")
                active, params, statement = prepared
                target.validate_write_bindings(active, params)
                returned = await _async_insert_returning(target, schema, active, params, statement)
            if returned is None:
                return await _fb("async_wire_exec_fallback")
            for att, val in pending_ins_defaults:
                self.__dict__[att] = val
            for spec, value in returned:
                setattr(self, spec.attname, value)
            self._state.db = db_alias
            self._state.adding = False
            if save_target is None or not force_insert:
                _record_target_wire_execution(target)
            return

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
        ins_params = _extract_instance_params_any(
            self,
            insert_specs,
            insert_attnames,
            insert_tags,
            conn,
            all_fast=ins_all_fast,
            load_deferred=True,
            pending_defaults=pending_ins_defaults,
            prepare_value=target.prepare_write_value,
            async_tx=target.tx_state,
        )
        if ins_params is None:
            return await _fb("unsupported_filter_or_value")

        target.validate_write_bindings(insert_specs, ins_params)
        resolved_ins = _resolve_wire_params(ins_params, conn)
        if resolved_ins is None:
            return await _fb("non_primitive_or_converter")

        sql_ins = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        wire_res = await _target_exec_write(target, sql_ins, resolved_ins, returning_pk)
        if wire_res is None:
            return await _fb("async_wire_exec_fallback")

        if returning_pk:
            _, ret_val = wire_res
            if ret_val is None:
                if not target.last_short_circuited:
                    raise RuntimeError("INSERT RETURNING did not return generated primary key")
            else:
                self.__dict__[pk_attname] = ret_val
        elif schema.pk_is_auto and type(self.__dict__.get(pk_attname)) is str:
            self.__dict__[pk_attname] = ins_params[schema.pk_index]
        for att, val in pending_ins_defaults:
            self.__dict__[att] = val
        self._state.db = db_alias
        self._state.adding = False
        _record_target_wire_execution(target)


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
    if not _is_async_wire_active():
        return await orig_adelete(self, using=using, keep_parents=keep_parents)

    def _fb(reason: str) -> Any:
        _ASYNC_WIRE_TELEMETRY.record_fallback(reason)
        return orig_adelete(self, using=using, keep_parents=keep_parents)

    model = self.__class__
    if model.delete is not models.Model.delete:
        return await _fb("custom_delete")
    if not supports_native_delete_pk(self):
        return await _fb("unsupported_delete_pk")

    schema = get_native_schema(model)
    if schema is None or schema.is_mti or model._meta.proxy:
        return await _fb("model_inheritance_or_proxy")
    if not all(_is_supported_delete_key(s) for s in schema.pk_specs):
        return await _fb("has_cascade_or_private_relations")

    db_alias = using or router.db_for_write(model, instance=self)
    target, reason = await _resolve_async_pg_target_for_db(db_alias)
    if reason is not None or target is None:
        return await _fb(reason or "guard_rejected")
    ok_del, del_reason = can_native_delete(schema)
    delete_graph = None
    if not ok_del:
        delete_graph = _resolve_async_delete_graph(schema, in_transaction=target.in_transaction)
        if not delete_graph:
            return await _fb(del_reason or "has_cascade_or_private_relations")

    conn = target.conn

    try:
        sql_str, pk_params = compile_instance_delete(self, schema, conn)
        if ok_del:
            target.validate_write_bindings(schema.pk_specs, pk_params, mark_rollback=False)
    except Exception as exc:
        if ok_del:
            target.mark_for_rollback(exc)
        raise
    resolved_params = _resolve_wire_params(pk_params, conn)
    if resolved_params is None:
        return await _fb("non_primitive_or_converter")

    if delete_graph:
        result = await _execute_async_related_delete(
            target, schema, delete_graph, resolved_params, instance_sql=sql_str
        )
        if result is None:
            return await _fb("async_wire_exec_fallback")
        setattr(self, model._meta.pk.attname, None)
        _record_target_wire_execution(target)
        return result

    wire_res = await _target_exec_write(target, sql_str, resolved_params, False)
    if wire_res is None:
        return await _fb("async_wire_exec_fallback")

    setattr(self, model._meta.pk.attname, None)
    _record_target_wire_execution(target)
    count = int(wire_res[0]) if wire_res[0] and wire_res[0] > 0 else 0
    return count, {model._meta.label: count}


async def patched_model_arefresh_from_db_impl(
    self: models.Model,
    orig_arefresh: Any,
    using: str | None = None,
    fields: Any = None,
    from_queryset: Any = None,
    *,
    save_target: _AsyncExecTarget | None = None,
) -> None:
    if save_target is None and not _is_async_wire_active():
        return await orig_arefresh(
            self, using=using, fields=fields, from_queryset=from_queryset
        )

    def _fb(reason: str) -> Any:
        if save_target is not None:
            raise _UpsertFallback(reason)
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

    target = save_target
    if target is not None:
        db_alias = target.conn.alias
    else:
        db_alias = using or router.db_for_read(cls, instance=self)
        target, reason = await _resolve_async_pg_target_for_db(db_alias)
        if reason is not None or target is None:
            return await _fb(reason or "guard_rejected")
    conn = target.conn

    inst_dict = self.__dict__
    deferred_fields = [s.attname for s in schema.concrete_fields if s.attname not in inst_dict]
    if fields is None:
        self._prefetched_objects_cache = {}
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
        fields = tuple(fields)
        fields_set = set(fields)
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
        wanted_attnames = {spec.attname for spec in schema.pk_specs}
        for fname in fields_set:
            if (schema.is_composite_pk and fname == "pk") or fname in schema.forward_foreign_objects_by_name:
                continue
            spec = schema.fields_by_lookup_name.get(fname)
            if spec is None:
                cls._meta.get_field(fname)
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
        eligible, coercions_b, _, refresh_converters = _get_model_wire_meta_hybrid(
            schema, conn, allow_cursor=True
        )
        if not eligible:
            return await _fb("non_primitive_or_converter")
        write_meta = _get_write_meta(schema)
        sql_str = write_meta.full_refresh_sql
    else:
        exec_items = tuple(("col", (None, s.column)) for s in target_specs)
        v_eligible, coercions_b, refresh_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items, {}, conn, allow_cursor=True
        )
        if not v_eligible:
            return await _fb("non_primitive_or_converter")
        target_cols = tuple(s.column for s in target_specs)
        sql_str = _get_exact_lookup_sql(
            schema.table, target_cols, tuple((s.column, False) for s in schema.pk_specs), 2, False
        )

    prepped_pks = []
    for spec in schema.pk_specs:
        if spec.attname not in inst_dict:
            return await _fb("unsupported_filter_or_value")
        value = inst_dict[spec.attname]
        if (
            isinstance(value, DatabaseDefault)
            and spec.has_const_db_default
            and value.expression == spec.field._db_default_expression
        ):
            value = resolve_const_db_default(spec)
        ok_pk, prepped_pk, _ = _prep_write_scalar(spec, value)
        if not ok_pk:
            return await _fb("unsupported_filter_or_value")
        prepped_pks.append(prepped_pk)
    resolved_params = _resolve_wire_params(tuple(prepped_pks), conn)
    if resolved_params is None:
        return await _fb("non_primitive_or_converter")

    rows = await _target_exec_values_list(
        target,
        sql_str,
        resolved_params,
        coercions_b,
        False,
    )
    if rows is None:
        return await _fb("async_wire_exec_fallback")

    if not rows:
        raise cls.DoesNotExist(f"{cls._meta.object_name} matching query does not exist.")
    if len(rows) > 1:
        _raise_multiple_objects(cls, len(rows))
    if refresh_converters:
        rows = _apply_row_converters_fast(rows, refresh_converters, conn)

    apply_refresh_row(self, target_attnames, [False] * len(target_attnames), rows[0], db_alias)
    clear_refresh_caches(self, schema, target_specs, fields_set)
    _record_target_wire_execution(target)
