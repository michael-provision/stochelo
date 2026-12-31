from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import aclosing, closing, contextmanager, nullcontext
import copy
import datetime
from dataclasses import replace
from decimal import Decimal
from functools import wraps
from itertools import chain, count
import keyword
import logging
import math
import operator
import os
import sys
import threading
import time
from types import FunctionType
from typing import Any, Iterator
import uuid
import warnings
from weakref import WeakSet, ref as _weakref_ref

from asgiref.sync import AsyncToSync, SyncToAsync, sync_to_async
import django
from django.apps.registry import Apps
from django.conf import settings as _django_settings
from django.core.exceptions import (
    EmptyResultSet,
    FieldDoesNotExist,
    FieldError,
    FullResultSet,
    ImproperlyConfigured,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    SuspiciousOperation,
    ValidationError,
)
from django.db import Error as DjangoDbError, NotSupportedError, connections, models, router, transaction
from django.db.utils import ConnectionHandler
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.postgresql.compiler import SQLCompiler as PostgreSQLCompiler
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value, lookups as django_lookups, query as django_query, sql
from django.db.models.aggregates import AggregateFilter
from django.db.models.base import ModelState
from django.db.models.expressions import (
    BaseExpression,
    Col,
    ColPairs,
    Combinable,
    DatabaseDefault,
    Exists,
    NegatedExpression,
    OuterRef,
    Star,
    Subquery,
)
from django.db.models.fields import related_lookups
from django.db.models.functions import Coalesce
from django.db.models.manager import Manager
from django.db.models.query import (
    FlatValuesListIterable,
    MAX_GET_RESULTS,
    ModelIterable,
    NamedValuesListIterable,
    PROHIBITED_FILTER_KWARGS,
    Prefetch,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
    create_namedtuple_class,
)
from django.db.models.query_utils import FilteredRelation, RegisterLookupMixin
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.query import EXPLAIN_OPTIONS_PATTERN
from django.utils.functional import empty as _EMPTY_SETTING
from django.db.models.signals import class_prepared, post_delete, post_save, pre_delete, pre_save
from django.db.transaction import TransactionManagementError

from stochelo._native import (
    FUNCTION_ANY_VALUE,
    FUNCTION_RAW_SQL,
    FUNCTION_UUID4,
    FUNCTION_UUID7,
    FUNCTION_VOLATILE,
    FastAggTypes,
    FastFilterTypes,
    NativeAgg,
    NativeCombinatorPlan,
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    compile_insert,
    compile_pg_unnest_insert,
    extract_bulk_insert_columnar,
    extract_bulk_insert_params,
    finalize_bulk_insert_objs,
    hydrate_in_bulk,
    hydrate_models,
    hydrate_models_with_relations,
    hydrate_named_values_list,
    hydrate_single_model,
    hydrate_values,
    hydrate_values_list,
)
from stochelo.bridge import (
    COMPARABLE_NUMERIC_KINDS,
    DeferredDbPrep,
    I64_MAX,
    I64_MIN,
    RICH_VALUE_KINDS,
    SUPPORTED_AGG_TYPES,
    AggMeta,
    AggregateItemMeta,
    AnnotationMeta,
    ScalarExprMeta,
    _DJANGO_61,
    _SYNTH_DECIMAL_FIELD,
    _field_name_exists_on_related,
    _get_explicit_output_field,
    _group_by_identity_keys,
    _group_by_items_to_rust,
    _validate_group_ordering,
    _lookup_class_is_standard,
    _mv_edge_entry,
    _mv_edges_overlap,
    _prep_write_scalar,
    apply_row_coercions,
    apply_row_converters,
    attach_default_ordering_joins,
    attach_select_related_joins,
    can_clear_get_ordering,
    can_clear_native_get_ordering,
    model_membership_query,
    needs_membership_subquery,
    count_function_flags,
    prepare_count_plan,
    prepare_distinct_model_projection,
    prepare_exists_plan,
    with_multi_valued_ordering_joins,
    validate_distinct_projection,
    projected_model_groups,
    build_native_agg,
    build_native_distinct_fields,
    build_native_filter,
    build_native_filtered_relation,
    build_native_order_by,
    joined_order_source,
    build_native_scalar_expr,
    build_native_select_fields,
    build_native_select_fields_with_packs,
    post_agg_projection_fallback,
    coerce_output_value,
    commit_uncommitted_file_fields,
    expr_empty_result_set_value,
    get_subquery_window_seq,
    has_typed_literal,
    kwargs_has_uncommitted_file,
    mask_unselected_annotations,
    materialize_annotate_args_kwargs,
    materialize_filter_args_kwargs,
    snapshot_filter_payload,
    snapshot_nested_in,
    snapshot_query_args,
    prepare_bulk_create_rich_params,
    prepare_create_payload,
    prepare_internal_update_assignments,
    prepare_pg_update_binding,
    retire_overlapping_mv_joins,
    selected_join_columns,
    prepare_update_assignments,
    resolve_db_params,
    resolve_join_path,
    validate_bit_agg_features,
    validate_function_features,
    validate_pg_write_bindings,
    validate_update_fields,
)
from stochelo.cascade import (
    compile_joined_delete,
    supports_native_delete_pk,
    try_native_cascade_delete,
    try_native_model_delete,
)
from stochelo.coverage_ext import (
    get_raw_sql_seq,
    get_raw_sqls_since,
    make_initial_plan,
    native_mti_create,
    native_queryset_iterator,
    supports_json_has_key,
)
from stochelo.combinators import (
    COMBINATOR_ATTRS,
    _can_use_combined_in_ordering,
    _combinator_has_group_by,
    _order_by_model_key,
    align_combined_projection,
    apply_combinator_getitem,
    apply_combinator_none,
    apply_combinator_order_by,
    apply_combinator_reverse,
    apply_combinator_values,
    apply_combinator_values_list,
    build_combinator_django_query,
    check_not_supported_on_combinator,
    clear_combinator_attrs,
    clone_combinator_queryset,
    combine_querysets,
    execute_combinator_count,
    execute_combinator_exists,
    execute_combinator_explain,
    execute_combinator_fetch,
    execute_combinator_first,
    execute_combinator_get,
    execute_combinator_last,
    format_explain_rows,
    get_exists_query,
    has_set_returning_default,
    has_set_returning_rows,
    materialize_combinator_query,
    needs_combined_ordering,
    needs_exists_projection,
)
from stochelo.query_proxy import (
    detach_all_tracked_queries,
    detach_tracked_query,
    drain_native_querysets,
    drop_valid_tracked_query,
    has_non_shadow_query,
    is_tracked_query,
    live_native_querysets,
    new_native_queryset,
    sync_tracked_query_initial_alias,
    track_queryset,
    validate_tracked_query,
    wrap_tracked_query,
)
from stochelo.post_migrate_accel import (
    install_post_migrate_accel,
    uninstall_post_migrate_accel,
)
from stochelo.prefetch import native_prefetch_related_objects, run_native_prefetch_related
from stochelo import shadow as _shadow
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    HAS_FETCH_MODES,
    FieldSpec,
    JoinEdge,
    ModelNativeSchema,
    _field_supports_native_insert,
    _signal_has_listeners,
    apply_fetch_mode_to_models,
    can_fast_direct_create,
    can_hydrate_model_natively,
    can_native_bulk_create,
    can_native_create,
    can_native_delete,
    compute_auto_now_value,
    get_converter_cache,
    get_fast_save_meta,
    default_ordering_may_join,
    get_native_schema,
    get_rust_schema_meta,
    get_write_schema,
    has_standard_manager,
    has_standard_save_internals,
    hydrate_models_from_db,
    is_standard_base_manager,
    logical_parent_join_key,
    native_connection_fallback,
    query_uses_custom_json_decoder,
    resolve_colref_converters,
    resolve_const_db_default,
    resolve_field_converter,
    resolve_mti_join_key,
)
from stochelo.related_defer import (
    _lookup_parent_relation_field as _lookup_defer_parent_rel,
    build_select_mask as _build_defer_select_mask_tree,
    resolve_deferred_projection as _resolve_related_deferred_projection,
    validate_deferred_fields,
)
from stochelo.query_recovery import (
    can_recover_clean_queryset,
    can_recover_queryset,
    collect_unrestricted_select_related,
    has_native_join_filter,
    ordering_group_columns,
    try_build_recovered_clone,
    try_recover_native_plan_on_clone,
    with_native_join_guards,
    with_write_subquery,
)
from stochelo.telemetry import (
    record_circuit_breaker_open,
    record_fail_open_recovery,
    record_fallback_execution,
    record_native_execution,
    set_circuit_breaker_open_state,
    suppress_telemetry,
)
from stochelo.upserts import (
    _execute_native_insert,
    _has_standard_qs_methods,
    _has_standard_read_methods,
    _is_nested_fallback,
    bulk_create_batch_steps,
    execute_bulk_create_returning_group,
    get_bulk_identity_queryset,
    mark_write_error,
    native_bulk_create_with_conflicts,
    native_bulk_update,
    native_get_or_create,
    native_model_refresh_from_db,
    native_model_save,
    native_update_or_create,
    needs_bulk_returning_plan,
    needs_django_integer_binding,
    prepare_bulk_create_groups,
    prepare_bulk_create_returning_group,
    requires_model_init,
    suppress_nested_fallback_telemetry,
    try_fast_create_instance_and_params,
    try_pg_copy_bulk_group,
    try_pg_direct_bulk_create_all,
    try_pg_unnest_bulk_group,
)
from stochelo._transaction_guard import guard_sync_query, worker_owns_connection
from stochelo.async_wire import (
    _PREFETCH_GUARD,
    _SYNC_WORKER_TRANSACTIONS,
    _get_active_async_tx,
    _has_sync_pg_session,
    guard_async_fallback,
    guard_iterable_fallback,
    guard_on_commit,
    guard_query_fallback,
    guard_related_manager_fallback,
    guard_sqlite_atomic_enter,
    guard_sqlite_worker,
    patched_aaggregate_impl,
    patched_abulk_create_impl,
    patched_abulk_update_impl,
    patched_acontains_impl,
    patched_acount_impl,
    patched_acreate_impl,
    patched_adelete_impl,
    patched_aearliest_impl,
    patched_aexists_impl,
    patched_afirst_impl,
    patched_aget_impl,
    patched_aget_or_create_impl,
    patched_ain_bulk_impl,
    patched_aiter_impl,
    patched_aiterator_impl,
    patched_alast_impl,
    patched_alatest_impl,
    patched_aupdate_impl,
    patched_aupdate_or_create_impl,
    patched_model_adelete_impl,
    patched_model_arefresh_from_db_impl,
    patched_model_asave_impl,
)
from stochelo.oplog import (
    _OPS_EMPTY,
    _deepcopy_ops,
    _has_op_kind,
    _iter_ops,
    _ordering_terms,
    _push_op,
    _with_validated_query,
)
from stochelo.wire import (
    LazyCursor,
    is_debug_or_logged,
    is_direct_driver_enabled,
    is_supported_native_vendor,
    record_wire_fallback,
    register_fork_handler,
    try_execute_wire_aggregate,
    try_execute_wire_count,
    try_execute_wire_exists,
    try_execute_wire_get_pk,
    try_execute_wire_model_select,
    try_execute_wire_plan_aggregate,
    try_execute_wire_plan_count,
    try_execute_wire_plan_exists,
    try_execute_wire_plan_models,
    try_execute_wire_plan_select,
    try_execute_wire_plan_values_list,
    try_execute_wire_select,
    try_execute_wire_write,
    try_execute_wire_write_returning,
)

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})
_STANDARD_EXACT_LOOKUPS = frozenset(
    {
        django_lookups.Exact,
        django_lookups.IntegerFieldExact,
        related_lookups.RelatedExact,
    }
)
_STANDARD_IN_LOOKUPS = frozenset(
    {
        django_lookups.In,
        related_lookups.RelatedIn,
    }
)

_OBJ_NEW = object.__new__
_UNSET = object()
_ORIG_QS_DB_PROP = QuerySet.db
_MANAGER_METHODS: dict[str, Any] = {}
_DEFAULT_DB_ALIAS = "default"
_CONN_ROUTER_CLS = type(router)
_ORIG_ROUTER_DB_FOR_READ = _CONN_ROUTER_CLS.db_for_read
_ORIG_ROUTER_DB_FOR_WRITE = _CONN_ROUTER_CLS.db_for_write
_ROUTER_DICT = router.__dict__
_MODEL_CLS = models.Model
_UUID_CLS = uuid.UUID
_DATETIME_CLS = datetime.datetime
_DATE_CLS = datetime.date
_DECIMAL_CLS = Decimal
def _flush_deferred_filter_for_rust(qs: QuerySet) -> Any:
    return _ensure_native_plan(qs)


_FAST_FILTER_TYPES = FastFilterTypes(
    DeferredDbPrep,
    Q,
    _MODEL_CLS,
    QuerySet,
    Exists,
    NegatedExpression,
    F,
    OuterRef,
    _UUID_CLS,
    _DATETIME_CLS,
    _DATE_CLS,
    _DECIMAL_CLS,
    _flush_deferred_filter_for_rust,
    django.VERSION >= (6, 1),
    _can_use_combined_in_ordering,
    snapshot_nested_in,
    supports_json_has_key=supports_json_has_key,
)
_FAST_AGG_TYPES = FastAggTypes(
    Count,
    Sum,
    Min,
    Max,
    Avg,
    Coalesce,
    AggregateFilter,
    Value,
    Star,
    F,
    _DECIMAL_CLS,
    _SYNTH_DECIMAL_FIELD,
    [
        (models.IntegerField, 1),
        (models.BigIntegerField, 1),
        (models.SmallIntegerField, 1),
        (models.PositiveIntegerField, 1),
        (models.PositiveSmallIntegerField, 1),
        (models.PositiveBigIntegerField, 1),
        (models.AutoField, 1),
        (models.BigAutoField, 1),
        (models.SmallAutoField, 1),
        (models.FloatField, 2),
        (models.DecimalField, 3),
        (models.CharField, 4),
        (models.TextField, 4),
        (models.SlugField, 4),
        (models.EmailField, 4),
        (models.URLField, 4),
        (models.BooleanField, 5),
        (models.DateField, 6),
        (models.DateTimeField, 7),
        (models.TimeField, 8),
        (models.UUIDField, 9),
    ],
    models.DecimalField,
)
_MASK_JOINS = 1
_MASK_FILTERED_RELS = 2
_MASK_ANNOTATIONS = 4
_MASK_STICKY_FILTER = 8
_MASK_STICKY_MV = 16
_MASK_OUTER_REF = 32
_MASK_HAS_WINDOW = 64
_MASK_OUTER_REF_DEFERRED = 128
_MASK_FILTER_DISQUALIFY = (
    _MASK_FILTERED_RELS
    | _MASK_ANNOTATIONS
    | _MASK_OUTER_REF
)
_MASK_FAST_FILTER_DISQUALIFY = (
    _MASK_FILTERED_RELS
    | _MASK_OUTER_REF_DEFERRED
    | _MASK_HAS_WINDOW
)
_MASK_CLONE_MUTABLE = (
    _MASK_JOINS
    | _MASK_FILTERED_RELS
    | _MASK_ANNOTATIONS
    | _MASK_STICKY_FILTER
    | _MASK_STICKY_MV
)
_MASK_LOCAL_ORDER_DISQUALIFY = _MASK_FILTERED_RELS | _MASK_OUTER_REF
_MASK_LOCAL_FIELDS_DISQUALIFY = _MASK_ANNOTATIONS | _MASK_LOCAL_ORDER_DISQUALIFY

_ORIG_METHODS: dict[str, Any] = {}
_ORIG_LOOKUP_METHODS: dict[tuple[type, str], Any] = {}
_ORIG_MODEL_METHODS: dict[str, Any] = {}
_ASYNC_QS_FALLBACKS: dict[str, Any] = {}
_ASYNC_MODEL_FALLBACKS: dict[str, Any] = {}
_ORIG_SUBQUERY_METHODS: dict[str, Any] = {}
_ORIG_PREFETCH_FUNCS: dict[str, Any] = {}
_ORIG_ASYNC_BRIDGES: dict[Any, Any] = {}
_ORIG_ITERABLE_AITER: Any = None
_ORIG_ON_COMMIT: Any = None
_RESTORE_PG_CURSOR: Any = None
_ORIG_VALIDATE_TRANSACTION: Any = None
_ORIG_CONNECTION_GET: Any = None
_INHERITED = object()
_ORIG_STANDALONE_FETCH: Any = None
_LAZY_SUBQUERIES: WeakSet[Subquery] = WeakSet()
_INSTALLED = False
_PATCH_LOCK = threading.RLock()
_PATCH_USERS: set[object] = set()
_UNINSTALL_PENDING = False
_INSTALLED_MIGRATIONS_ACCEL = False
_INSTALLED_POST_MIGRATE_ACCEL = False
_ADDED_BASE_CONN_UNIFIED_ATTR = False

logger = logging.getLogger("stochelo.patch")

_RUNTIME_ENABLED: bool = os.environ.get("STOCHELO_DISABLED") != "1"
_FAIL_OPEN_ENABLED: bool = False
_FAIL_OPEN_THRESHOLD: int = 10
_FAIL_OPEN_COOLDOWN: float = 60.0
_CIRCUIT_LOCK = threading.Lock()
_CIRCUIT_STATE: str = "closed"
_CIRCUIT_OPEN: bool = False
_CIRCUIT_OPEN_UNTIL: float = 0.0
_CIRCUIT_ERROR_COUNT: int = 0
_CIRCUIT_PROBE_IN_FLIGHT: bool = False
_CIRCUIT_PROBE_THREAD: int | None = None
_FAIL_OPEN_LOCAL = threading.local()
_FAIL_OPEN_STOCK_THREADS: int = 0
_FAST_NATIVE_OK: bool = _RUNTIME_ENABLED

_NON_FAIL_OPEN_EXCEPTIONS: tuple[type[BaseException], ...] = (
    KeyboardInterrupt,
    SystemExit,
    GeneratorExit,
    MemoryError,
    ObjectDoesNotExist,
    MultipleObjectsReturned,
    FieldError,
    FieldDoesNotExist,
    ValidationError,
    EmptyResultSet,
    FullResultSet,
    SuspiciousOperation,
    ImproperlyConfigured,
    DjangoDbError,
    _shadow.ShadowMismatchError,
)

_USER_CODE_BOUNDARY_STOCHELO_FUNCS: frozenset[tuple[str, str]] = frozenset(
    {
        ("stochelo.bridge", "apply_row_converters"),
        ("stochelo.bridge", "resolve_db_params"),
        ("stochelo.schema", "hydrate_models_from_db"),
        ("stochelo.wire", "_hydrate_wire_rows_from_db"),
        ("stochelo.patch", "_resolve_qs_db"),
    }
)

_DJANGO_FIELD_VALIDATION_FUNCS: frozenset[str] = frozenset(
    {
        "get_prep_value",
        "get_db_prep_value",
        "get_db_prep_lookup",
        "get_db_prep_save",
        "to_python",
        "from_db_value",
        "clean",
        "validate",
        "run_validators",
    }
)


def _refresh_fast_native_ok_locked() -> None:
    global _FAST_NATIVE_OK
    _FAST_NATIVE_OK = (
        _RUNTIME_ENABLED and (not _CIRCUIT_OPEN) and (_FAIL_OPEN_STOCK_THREADS == 0)
    )


def _close_circuit_locked() -> None:
    global _CIRCUIT_STATE, _CIRCUIT_OPEN, _CIRCUIT_OPEN_UNTIL
    global _CIRCUIT_ERROR_COUNT, _CIRCUIT_PROBE_IN_FLIGHT, _CIRCUIT_PROBE_THREAD
    _CIRCUIT_STATE = "closed"
    _CIRCUIT_OPEN = False
    _CIRCUIT_OPEN_UNTIL = 0.0
    _CIRCUIT_ERROR_COUNT = 0
    _CIRCUIT_PROBE_IN_FLIGHT = False
    _CIRCUIT_PROBE_THREAD = None
    _refresh_fast_native_ok_locked()


def set_enabled(enabled: bool) -> None:
    global _RUNTIME_ENABLED
    if not isinstance(enabled, bool):
        raise ValueError(f"enabled must be a bool, got {enabled!r}.")
    with _CIRCUIT_LOCK:
        _RUNTIME_ENABLED = enabled
        _refresh_fast_native_ok_locked()


def is_enabled() -> bool:
    return _RUNTIME_ENABLED and os.environ.get("STOCHELO_DISABLED") != "1"


def configure_fail_open(
    enabled: bool = False,
    threshold: int = 10,
    cooldown: float = 60.0,
) -> None:
    global _FAIL_OPEN_ENABLED, _FAIL_OPEN_THRESHOLD, _FAIL_OPEN_COOLDOWN
    global _CIRCUIT_ERROR_COUNT
    if not isinstance(enabled, bool):
        raise ValueError(f"FAIL_OPEN must be a bool, got {enabled!r}.")
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
        raise ValueError(
            f"FAIL_OPEN_THRESHOLD must be an integer >= 0, got {threshold!r}."
        )
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
        raise ValueError(
            f"FAIL_OPEN_COOLDOWN must be a finite number >= 0.0, got {cooldown!r}."
        )
    cooldown_f = float(cooldown)
    if not math.isfinite(cooldown_f) or cooldown_f < 0.0:
        raise ValueError(
            f"FAIL_OPEN_COOLDOWN must be a finite number >= 0.0, got {cooldown!r}."
        )
    closed_circuit = False
    with _CIRCUIT_LOCK:
        _FAIL_OPEN_ENABLED = enabled
        _FAIL_OPEN_THRESHOLD = threshold
        _FAIL_OPEN_COOLDOWN = cooldown_f
        _CIRCUIT_ERROR_COUNT = 0
        if (not enabled or threshold == 0) and _CIRCUIT_OPEN:
            _close_circuit_locked()
            closed_circuit = True
    if closed_circuit:
        set_circuit_breaker_open_state(False)


def reset_circuit_breaker() -> None:
    with _CIRCUIT_LOCK:
        _close_circuit_locked()
    set_circuit_breaker_open_state(False)


def is_circuit_breaker_open() -> bool:
    return _CIRCUIT_OPEN


@contextmanager
def _fail_open_stock_context() -> Iterator[None]:
    global _FAIL_OPEN_STOCK_THREADS
    depth = getattr(_FAIL_OPEN_LOCAL, "in_stock_depth", 0)
    if depth == 0:
        with _CIRCUIT_LOCK:
            _FAIL_OPEN_STOCK_THREADS += 1
            _refresh_fast_native_ok_locked()
    _FAIL_OPEN_LOCAL.in_stock_depth = depth + 1
    with suppress_telemetry():
        try:
            yield
        finally:
            _FAIL_OPEN_LOCAL.in_stock_depth = depth
            if depth == 0:
                with _CIRCUIT_LOCK:
                    _FAIL_OPEN_STOCK_THREADS -= 1
                    _refresh_fast_native_ok_locked()


def _is_in_fail_open_stock() -> bool:
    if _FAIL_OPEN_STOCK_THREADS == 0:
        return False
    return getattr(_FAIL_OPEN_LOCAL, "in_stock_depth", 0) > 0


def _bypass_reason() -> str:
    if not _RUNTIME_ENABLED:
        return "runtime_disabled"
    if _CIRCUIT_OPEN:
        return "circuit_breaker_open"
    return "fail_open"


def _should_bypass_for_write() -> bool:
    if not _RUNTIME_ENABLED:
        return True
    if _FAIL_OPEN_STOCK_THREADS and getattr(_FAIL_OPEN_LOCAL, "in_stock_depth", 0) > 0:
        return True
    return _CIRCUIT_OPEN


def _should_bypass_for_builder() -> bool:
    global _CIRCUIT_STATE
    if not _RUNTIME_ENABLED:
        return True
    if _FAIL_OPEN_STOCK_THREADS and getattr(_FAIL_OPEN_LOCAL, "in_stock_depth", 0) > 0:
        return True
    if not _CIRCUIT_OPEN:
        return False
    with _CIRCUIT_LOCK:
        if not _RUNTIME_ENABLED:
            return True
        if _CIRCUIT_STATE == "closed":
            return False
        if _CIRCUIT_STATE == "open":
            if _FAIL_OPEN_COOLDOWN > 0.0 and time.monotonic() >= _CIRCUIT_OPEN_UNTIL:
                _CIRCUIT_STATE = "half_open"
                return False
            return True
        if _CIRCUIT_PROBE_IN_FLIGHT:
            return threading.get_ident() != _CIRCUIT_PROBE_THREAD
        return False


def _should_bypass_unprobed_read() -> bool:
    """Only a read that reports success and releases its probe may start recovery."""
    if not _RUNTIME_ENABLED or _is_in_fail_open_stock():
        return True
    return _CIRCUIT_OPEN and _CIRCUIT_PROBE_THREAD != threading.get_ident()


def _enter_circuit_read_probe() -> tuple[bool, bool]:
    global _CIRCUIT_STATE, _CIRCUIT_PROBE_IN_FLIGHT, _CIRCUIT_PROBE_THREAD
    with _CIRCUIT_LOCK:
        if not _RUNTIME_ENABLED:
            return True, False
        if _CIRCUIT_STATE == "closed":
            return False, False
        if _CIRCUIT_STATE == "open":
            if _FAIL_OPEN_COOLDOWN > 0.0 and time.monotonic() >= _CIRCUIT_OPEN_UNTIL:
                _CIRCUIT_STATE = "half_open"
            else:
                return True, False
        tid = threading.get_ident()
        if _CIRCUIT_PROBE_IN_FLIGHT:
            if _CIRCUIT_PROBE_THREAD == tid:
                return False, False
            return True, False
        _CIRCUIT_PROBE_IN_FLIGHT = True
        _CIRCUIT_PROBE_THREAD = tid
        return False, True


def _enter_read_gate() -> tuple[bool, bool]:
    if not _RUNTIME_ENABLED:
        return True, False
    if _FAIL_OPEN_STOCK_THREADS and getattr(_FAIL_OPEN_LOCAL, "in_stock_depth", 0) > 0:
        return True, False
    if not _CIRCUIT_OPEN:
        return False, False
    return _enter_circuit_read_probe()


def _release_read_probe_if_held() -> None:
    global _CIRCUIT_PROBE_IN_FLIGHT, _CIRCUIT_PROBE_THREAD
    tid = threading.get_ident()
    with _CIRCUIT_LOCK:
        if _CIRCUIT_PROBE_IN_FLIGHT and _CIRCUIT_PROBE_THREAD == tid:
            _CIRCUIT_PROBE_IN_FLIGHT = False
            _CIRCUIT_PROBE_THREAD = None


def _on_native_read_success() -> None:
    global _CIRCUIT_ERROR_COUNT
    closed_circuit = False
    tid = threading.get_ident()
    with _CIRCUIT_LOCK:
        if _CIRCUIT_STATE == "half_open" and _CIRCUIT_PROBE_THREAD == tid:
            _close_circuit_locked()
            closed_circuit = True
        elif _CIRCUIT_STATE == "closed" and _CIRCUIT_ERROR_COUNT > 0:
            _CIRCUIT_ERROR_COUNT = 0
    if closed_circuit:
        set_circuit_breaker_open_state(False)


def _raise_django_api_error(exc: Exception) -> None:
    exc._stochelo_expected_django_error = True  # type: ignore[attr-defined]
    raise exc


def _is_user_or_django_traceback(tb: Any) -> bool:
    while tb is not None:
        frame = tb.tb_frame
        mod = frame.f_globals.get("__name__", "")
        func = frame.f_code.co_name
        if (mod, func) in _USER_CODE_BOUNDARY_STOCHELO_FUNCS:
            nxt = tb.tb_next
            if nxt is not None:
                next_mod = nxt.tb_frame.f_globals.get("__name__", "")
                if not next_mod.startswith("stochelo.") and not next_mod.startswith(
                    "unittest.mock"
                ):
                    return True
        elif mod.startswith("django.dispatch"):
            return True
        elif mod == "django.db.models.base" and func in ("from_db", "__init__"):
            return True
        elif mod == "django.db.backends.utils" and func == "_execute_with_wrappers":
            nxt = tb.tb_next
            if nxt is not None:
                next_mod = nxt.tb_frame.f_globals.get("__name__", "")
                if not next_mod.startswith("django.db.backends.") and not next_mod.startswith(
                    "stochelo."
                ):
                    return True
        elif (
            mod.startswith("django.db.models.fields")
            and func in _DJANGO_FIELD_VALIDATION_FUNCS
        ):
            return True
        elif mod.startswith("django.db.models.sql"):
            return True
        elif mod == "django.db.models.options" and func == "get_field":
            return True
        elif mod == "django.db.models.query" and func != "create_namedtuple_class":
            return True
        tb = tb.tb_next
    return False


def _should_fail_open_for_exception(exc: BaseException) -> bool:
    if isinstance(exc, _NON_FAIL_OPEN_EXCEPTIONS):
        return False
    if not isinstance(exc, Exception):
        if type(exc).__name__ != "PanicException" or type(exc).__module__ != "pyo3_runtime":
            return False
    if getattr(exc, "_stochelo_expected_django_error", False):
        return False
    if _is_user_or_django_traceback(exc.__traceback__):
        return False
    return True


def _record_fail_open_failure(operation: str, model: Any, exc: BaseException) -> None:
    global _CIRCUIT_STATE, _CIRCUIT_OPEN, _CIRCUIT_OPEN_UNTIL
    global _CIRCUIT_ERROR_COUNT, _CIRCUIT_PROBE_IN_FLIGHT, _CIRCUIT_PROBE_THREAD
    model_label = model._meta.label if model is not None else "<unknown>"
    exc_name = type(exc).__name__
    logger.warning(
        "Stochelo fail-open recovery on %s.%s after %s: %s",
        model_label,
        operation,
        exc_name,
        exc,
        exc_info=True,
        extra={
            "stochelo_fail_open": {
                "operation": operation,
                "model": model_label,
                "error_type": exc_name,
                "error": str(exc),
            }
        },
    )
    record_fail_open_recovery(operation, exc_name, model=model_label)

    tripped = False
    threshold = 0
    cooldown = 0.0
    with _CIRCUIT_LOCK:
        threshold = _FAIL_OPEN_THRESHOLD
        cooldown = _FAIL_OPEN_COOLDOWN
        if _CIRCUIT_STATE == "half_open":
            _CIRCUIT_STATE = "open"
            _CIRCUIT_OPEN = True
            _CIRCUIT_OPEN_UNTIL = (
                time.monotonic() + cooldown if cooldown > 0.0 else math.inf
            )
            _CIRCUIT_PROBE_IN_FLIGHT = False
            _CIRCUIT_PROBE_THREAD = None
            _refresh_fast_native_ok_locked()
            tripped = True
        elif threshold > 0:
            _CIRCUIT_ERROR_COUNT += 1
            if _CIRCUIT_ERROR_COUNT >= threshold and _CIRCUIT_STATE == "closed":
                _CIRCUIT_STATE = "open"
                _CIRCUIT_OPEN = True
                _CIRCUIT_OPEN_UNTIL = (
                    time.monotonic() + cooldown if cooldown > 0.0 else math.inf
                )
                _CIRCUIT_PROBE_IN_FLIGHT = False
                _CIRCUIT_PROBE_THREAD = None
                _refresh_fast_native_ok_locked()
                tripped = True

    if tripped:
        logger.warning(
            "Stochelo fail-open circuit breaker opened on %s.%s after %s (threshold=%d, cooldown=%.1fs)",
            model_label,
            operation,
            exc_name,
            threshold,
            cooldown,
            extra={
                "stochelo_circuit_breaker": {
                    "operation": operation,
                    "model": model_label,
                    "error_type": exc_name,
                    "threshold": threshold,
                    "cooldown": cooldown,
                }
            },
        )
        record_circuit_breaker_open(
            operation=operation,
            error_type=exc_name,
            threshold=threshold,
            cooldown=cooldown,
            model=model_label,
        )


def _ensure_stock_query(qs: QuerySet, reason: str = "runtime_disabled") -> None:
    q = qs._query
    if q is not None and not is_tracked_query(q):
        return
    deferred = qs._deferred_filter
    if deferred is not None and q is None and qs._native_plan is not None:
        qs._deferred_filter = None
        django_query = _build_django_query_from_native(qs)
        qs._query = django_query
        qs._native_plan = None
        qs._native_ops = _OPS_EMPTY
        qs._native_fallback_reason = reason
        qs._native_filter_is_sticky = False
        qs._native_sticky_used_mv = _EMPTY_FROZENSET
        if qs._native_state_mask & (_MASK_STICKY_FILTER | _MASK_STICKY_MV):
            qs._native_state_mask &= ~(_MASK_STICKY_FILTER | _MASK_STICKY_MV)
        negate, f_args, f_kwargs = deferred
        _ORIG_METHODS["_filter_or_exclude_inplace"](qs, negate, f_args, f_kwargs)
        return
    if q is None or is_tracked_query(q):
        _materialize_django_query(qs, reason)


def _use_stock_for_filtered_write(qs: QuerySet) -> bool:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(qs, _bypass_reason())
        return True
    return _shadow.use_stock_by_default()


def _build_stock_queryset_for_read(qs: QuerySet, reason: str) -> QuerySet:
    stock_qs = _OBJ_NEW(type(qs))
    d = qs.__dict__.copy()
    for attr in _NATIVE_ATTRS:
        d.pop(attr, None)
    d["_native_fallback_reason"] = reason
    lookups = d.get("_prefetch_related_lookups")
    if lookups and type(lookups) is not tuple:
        d["_prefetch_related_lookups"] = lookups[:]
    q = qs._query
    if q is None:
        deferred = qs._deferred_filter
        d["_deferred_filter"] = None
        with _fail_open_stock_context():
            d["_query"] = _build_django_query_from_native(qs)
            stock_qs.__dict__ = d
            if deferred is not None:
                negate, f_args, f_kwargs = deferred
                _ORIG_METHODS["_filter_or_exclude_inplace"](stock_qs, negate, f_args, f_kwargs)
        return stock_qs
    if is_tracked_query(q):
        d["_query"] = q.clone()
    else:
        d["_query"] = q.chain()
    stock_qs.__dict__ = d
    return stock_qs
_EMPTY_DICT: dict[str, Any] = {}
_EMPTY_FROZENSET: frozenset[str] = frozenset()
_DEFAULT_DEFERRED: tuple[frozenset[str], bool] = (_EMPTY_FROZENSET, True)
_QUERYSET_CLASS_DEFAULTS: dict[str, Any] = {
    "_native_plan": None,
    "_native_ops": _OPS_EMPTY,
    "_native_schema": None,
    "_native_select_keys": None,
    "_native_select_refs": None,
    "_native_select_items": (),
    "_native_tuple_packs": None,
    "_native_joins": _EMPTY_DICT,
    "_native_order_joins": _EMPTY_DICT,
    "_native_related_joins": _EMPTY_DICT,
    "_native_filtered_relations": _EMPTY_DICT,
    "_native_multi_valued_joins": _EMPTY_FROZENSET,
    "_native_filter_is_sticky": False,
    "_native_sticky_used_mv": _EMPTY_FROZENSET,
    "_native_select_related": (),
    "_native_select_related_restricted": True,
    "_native_annotations": _EMPTY_DICT,
    "_native_has_agg_annotations": False,
    "_native_has_expr_order": False,
    "_native_raw_sqls": (),
    "_native_order_raw_sqls": (),
    "_native_has_outer_ref": False,
    "_native_order_explicit": False,
    "_native_deferred": _DEFAULT_DEFERRED,
    "_native_for_update": None,
    "_native_distinct_fields": (),
    "_native_group_by": (),
    "_native_subquery_dbs": _EMPTY_FROZENSET,
    "_native_fallback_reason": None,
    "_native_state_mask": 0,
    "_native_combinator_plan": None,
    "_native_combinator_op": None,
    "_native_combinator_all": False,
    "_native_combinator_branches": (),
    "_native_combinator_ops": (),
    "_native_combinator_visible_cols": None,
}


def _resolve_qs_db(qs: QuerySet | Manager, *, for_write: bool = False) -> str:
    qs_type = type(qs)
    if (
        qs_type is QuerySet
        or (for_write and qs_type is Manager)
        or qs_type.db is _ORIG_QS_DB_PROP
    ):
        db = qs._db
        if db is not None:
            return db
        if (
            _ROUTER_DICT.get("routers") == []
            and len(_ROUTER_DICT) == 2
            and _CONN_ROUTER_CLS.db_for_read is _ORIG_ROUTER_DB_FOR_READ
            and _CONN_ROUTER_CLS.db_for_write is _ORIG_ROUTER_DB_FOR_WRITE
        ):
            hints = qs._hints
            if not hints:
                return _DEFAULT_DB_ALIAS
            inst = hints.get("instance")
            if inst is not None and inst._state.db:
                return inst._state.db
            return _DEFAULT_DB_ALIAS
        if for_write or qs._for_write:
            return router.db_for_write(qs.model, **qs._hints)
        return router.db_for_read(qs.model, **qs._hints)
    return qs.db


def _has_standard_in_lookup(spec: Any) -> bool:
    fn = spec.field_class_lookups_fn
    if fn is None:
        return spec.field.get_lookup("in") in _STANDARD_IN_LOOKUPS
    fdict = spec.field_dict
    if fdict is not None:
        inst = fdict.get("instance_lookups")
        if inst:
            in_cls = inst.get("in")
            if in_cls is not None:
                return in_cls in _STANDARD_IN_LOOKUPS
    return fn().get("in") in _STANDARD_IN_LOOKUPS


def _is_safe_native_alias(alias: Any) -> bool:
    return isinstance(alias, str) and bool(alias) and alias.isascii() and alias.isidentifier()


def _has_deferred_outer_annotations(qs: QuerySet) -> bool:
    return bool(qs._native_has_outer_ref) and _has_op_kind(qs._native_ops, ("annotate", "alias"))


def _expr_contains_aggregate(expr: Any) -> bool:
    return type(expr) in SUPPORTED_AGG_TYPES or bool(getattr(expr, "contains_aggregate", False))


def _to_rust_select_items(
    items: tuple[tuple[str, Any], ...],
) -> list[tuple[str, Any]]:
    rust_items: list[tuple[str, Any]] = []
    for kind, payload in items:
        if kind == "col":
            rust_items.append(("col", payload))
        elif kind == "expr":
            alias, scalar_meta = payload
            rust_items.append(("expr", (alias, scalar_meta.native_expr)))
        elif kind == "agg":
            rust_items.append(("agg", payload.native_agg))
    return rust_items


def _init_native_qs_shell(
    qs_cls: type[QuerySet],
    schema: ModelNativeSchema,
    plan: NativeQueryPlan,
    ops: Any,
    db_alias: str | None,
    *,
    hints: dict[str, Any] | None = None,
    order_explicit: bool = False,
) -> QuerySet:
    qs = new_native_queryset(qs_cls)
    base_qs_dict = schema._base_qs_dict
    if base_qs_dict is not None:
        d = base_qs_dict.copy()
        d["_db"] = db_alias
        d["_hints"] = hints if hints else {}
        d["_known_related_objects"] = {}
        d["_native_plan"] = plan
        d["_native_ops"] = ops
        if order_explicit:
            d["_native_order_explicit"] = True
        qs.__dict__ = d
        return qs
    qs.model = schema.model
    qs._db = db_alias
    qs._hints = hints or {}
    qs._query = None
    qs._result_cache = None
    qs._sticky_filter = False
    qs._for_write = False
    qs._prefetch_related_lookups = ()
    qs._prefetch_done = False
    qs._known_related_objects = {}
    qs._iterable_class = ModelIterable
    qs._fields = None
    qs._defer_next_filter = False
    qs._deferred_filter = None
    if HAS_FETCH_MODES:
        qs._fetch_mode = DEFAULT_FETCH_MODE
        qs._cloning_enabled = True
    qs._native_plan = plan
    qs._native_ops = ops
    qs._native_schema = schema
    qs._native_select_keys = schema.attnames
    qs._native_select_refs = schema.select_refs
    qs._native_select_items = schema.default_select_items
    if schema.parent_joins:
        qs._native_joins = {e.join_key: e for e in schema.parent_joins}
        qs._native_state_mask = _MASK_JOINS
    if order_explicit:
        qs._native_order_explicit = True
    return qs


def _validated_outer_ops(qs: QuerySet, kind: str, payload: Any) -> tuple[Any, str, Any]:
    ops = _push_op(qs._native_ops, kind, payload)
    query = _build_django_query_from_native(qs, ops=ops)
    return _with_validated_query(ops, query, kind == "values" or qs._fields is not None)


def _build_django_query_from_native(qs: QuerySet, *, ops: Any = None) -> sql.Query:
    if qs._native_combinator_plan is not None:
        return build_combinator_django_query(qs)

    history = _iter_ops(qs._native_ops if ops is None else ops, stop_at="resolved")
    if history and history[0][0] == "resolved":
        query, saw_values = history[0][1]
        django_query = query.clone()
        history = history[1:]
    else:
        django_query = sql.Query(qs.model)
        saw_values = False

    for op_kind, payload in history:
        if op_kind in ("filter", "filter_sticky"):
            if op_kind == "filter":
                django_query.used_aliases = set()
            negate, args, kwargs = payload
            if negate:
                django_query.add_q(~Q(*args, **kwargs))
            else:
                django_query.add_q(Q(*args, **kwargs))
        elif op_kind == "combine":
            connector, rhs_qs = payload
            if rhs_qs._query is None and (
                rhs_qs._native_plan is not None or rhs_qs._native_combinator_plan is not None
            ):
                rhs_q = _build_django_query_from_native(rhs_qs)
            elif is_tracked_query(rhs_qs._query):
                rhs_q = rhs_qs._query.clone()
            else:
                rhs_q = rhs_qs.query
            django_query.combine(rhs_q, connector)
        elif op_kind == "order_by":
            django_query.clear_ordering(force=True, clear_default=False)
            django_query.add_ordering(*payload)
        elif op_kind == "reverse":
            django_query.standard_ordering = not django_query.standard_ordering
        elif op_kind == "distinct":
            django_query.add_distinct_fields(*payload)
        elif op_kind == "slice":
            start, stop = payload
            django_query.set_limits(start, stop)
        elif op_kind == "empty":
            django_query.set_empty()
        elif op_kind == "values":
            saw_values = True
            fields = payload
            django_query.set_values(fields)
        elif op_kind == "select_related":
            fields = payload
            if fields == (None,):
                django_query.select_related = False
            elif fields:
                django_query.add_select_related(fields)
            else:
                django_query.select_related = True
        elif op_kind in ("annotate", "alias"):
            is_selected = op_kind == "annotate"
            ann_args, ann_kwargs = payload
            annotations: dict[str, Any] = {}
            for arg in ann_args:
                annotations[arg.default_alias] = arg
            annotations.update(ann_kwargs)
            has_agg = False
            for alias, annotation in annotations.items():
                if isinstance(annotation, FilteredRelation):
                    django_query.add_filtered_relation(annotation, alias)
                    continue
                django_query.add_annotation(annotation, alias, select=is_selected)
                if django_query.annotations[alias].contains_aggregate:
                    has_agg = True
            if has_agg:
                if saw_values:
                    django_query.set_group_by()
                else:
                    django_query.group_by = True
        elif op_kind == "defer":
            if payload == (None,):
                django_query.clear_deferred_loading()
            else:
                django_query.add_deferred_loading(payload)
        elif op_kind == "only":
            django_query.add_immediate_loading(payload)
        elif op_kind == "select_for_update":
            nowait, skip_locked, of, no_key = payload
            django_query.select_for_update = True
            django_query.select_for_update_nowait = nowait
            django_query.select_for_update_skip_locked = skip_locked
            django_query.select_for_update_of = of
            django_query.select_for_no_key_update = no_key

    if not qs._native_sticky_used_mv:
        django_query.used_aliases = set()
    if qs._native_filter_is_sticky:
        django_query.filter_is_sticky = True

    if qs._result_cache is not None:
        django_query.get_initial_alias()

    return django_query


def _materialize_django_query(qs: QuerySet, reason: str) -> sql.Query:
    if qs._query is not None:
        if is_tracked_query(qs._query):
            detach_tracked_query(qs._query)
        qs._native_plan = None
        qs._native_ops = _OPS_EMPTY
        clear_combinator_attrs(qs)
        if qs._native_fallback_reason is None or (
            qs._native_fallback_reason == "direct_query_access"
            and reason != "direct_query_access"
        ):
            qs._native_fallback_reason = reason
        if qs._native_fallback_reason != "direct_query_access":
            qs._query._stochelo_fallback_reason = qs._native_fallback_reason
        return qs._query

    if qs._native_combinator_plan is not None:
        return materialize_combinator_query(qs, reason)

    django_query = _build_django_query_from_native(qs)
    if reason != "direct_query_access":
        django_query._stochelo_fallback_reason = reason
    qs._query = django_query
    qs._native_plan = None
    qs._native_ops = _OPS_EMPTY
    qs._native_fallback_reason = reason
    qs._native_filter_is_sticky = False
    qs._native_sticky_used_mv = _EMPTY_FROZENSET
    if qs._native_state_mask & (_MASK_STICKY_FILTER | _MASK_STICKY_MV):
        qs._native_state_mask &= ~(_MASK_STICKY_FILTER | _MASK_STICKY_MV)
    return django_query


def _attach_joins_to_plan(
    plan: NativeQueryPlan,
    existing_joins: dict[str, JoinEdge],
    new_joins: dict[str, JoinEdge],
    existing_mv: frozenset[Any] = _EMPTY_FROZENSET,
) -> tuple[NativeQueryPlan, dict[str, JoinEdge], frozenset[Any]]:
    if not new_joins:
        return plan, existing_joins, existing_mv
    if not existing_joins:
        merged: dict[str, JoinEdge] = {}
        mv_set: set[Any] | None = None
        next_plan = plan
        for join_key, edge in new_joins.items():
            merged[join_key] = edge
            if edge.is_multi_valued:
                mv_entry = _mv_edge_entry(edge)
                if mv_entry not in existing_mv:
                    if mv_set is None:
                        mv_set = set(existing_mv)
                    mv_set.add(mv_entry)
            t_schema = edge.target_schema
            next_plan = next_plan.with_join(
                edge.join_key,
                edge.left_col,
                t_schema.table,
                edge.right_col,
                edge.nullable,
                t_schema._join_target_cols,
                edge.parent_join_key,
                None if type(edge) is JoinEdge else getattr(edge, "extra_on", None),
            )
        return next_plan, merged, (frozenset(mv_set) if mv_set is not None else existing_mv)
    if len(new_joins) == 1:
        join_key, edge = next(iter(new_joins.items()))
        in_existing = join_key in existing_joins
        need_mv = edge.is_multi_valued and _mv_edge_entry(edge) not in existing_mv
        if in_existing and not need_mv:
            return plan, existing_joins, existing_mv
        if in_existing:
            return plan, existing_joins, existing_mv | {_mv_edge_entry(edge)}
        merged = existing_joins.copy()
        merged[join_key] = edge
        t_schema = edge.target_schema
        next_plan = plan.with_join(
            edge.join_key,
            edge.left_col,
            t_schema.table,
            edge.right_col,
            edge.nullable,
            t_schema._join_target_cols,
            edge.parent_join_key,
            None if type(edge) is JoinEdge else getattr(edge, "extra_on", None),
        )
        next_mv = existing_mv | {_mv_edge_entry(edge)} if need_mv else existing_mv
        return next_plan, merged, next_mv
    all_present = True
    mv_missing = False
    for jk, edge in new_joins.items():
        if jk not in existing_joins:
            all_present = False
            break
        if edge.is_multi_valued and _mv_edge_entry(edge) not in existing_mv:
            mv_missing = True
    if all_present and not mv_missing:
        return plan, existing_joins, existing_mv
    merged = existing_joins if all_present else existing_joins.copy()
    mv_set = None
    next_plan = plan
    for join_key, edge in new_joins.items():
        if edge.is_multi_valued:
            mv_entry = _mv_edge_entry(edge)
            if mv_entry not in existing_mv:
                if mv_set is None:
                    mv_set = set(existing_mv)
                mv_set.add(mv_entry)
        if join_key not in merged:
            merged[join_key] = edge
            t_schema = edge.target_schema
            next_plan = next_plan.with_join(
                edge.join_key,
                edge.left_col,
                t_schema.table,
                edge.right_col,
                edge.nullable,
                t_schema._join_target_cols,
                edge.parent_join_key,
                None if type(edge) is JoinEdge else getattr(edge, "extra_on", None),
            )
    return next_plan, merged, (frozenset(mv_set) if mv_set is not None else existing_mv)


_CLONE_METHODS = ("_chain", "_clone")


def _clone_native_queryset(
    qs: QuerySet,
    next_plan: NativeQueryPlan,
    next_ops: Any,
    *,
    for_clone: bool = False,
) -> QuerySet:
    if HAS_FETCH_MODES and not for_clone and not getattr(qs, "_cloning_enabled", True):
        qs._native_plan = next_plan
        qs._native_ops = next_ops
        return _patched_chain(qs)
    clone = track_queryset(_OBJ_NEW(type(qs)))
    d = qs.__dict__.copy()
    d["_native_plan"] = next_plan
    d["_native_ops"] = next_ops
    d["_result_cache"] = None
    d["_query"] = None
    d["_prefetch_done"] = False
    d["_defer_next_filter"] = False
    d["_deferred_filter"] = None
    if HAS_FETCH_MODES:
        d["_cloning_enabled"] = True
    lookups = qs._prefetch_related_lookups
    if lookups and type(lookups) is not tuple:
        d["_prefetch_related_lookups"] = lookups[:]
    mask = qs._native_state_mask
    if mask & _MASK_CLONE_MUTABLE:
        if mask & _MASK_JOINS and "_native_joins" in d:
            d["_native_joins"] = d["_native_joins"].copy()
        if "_native_order_joins" in d and d["_native_order_joins"]:
            d["_native_order_joins"] = d["_native_order_joins"].copy()
        if mask & _MASK_FILTERED_RELS and "_native_filtered_relations" in d:
            d["_native_filtered_relations"] = d["_native_filtered_relations"].copy()
        if mask & _MASK_ANNOTATIONS and "_native_annotations" in d:
            d["_native_annotations"] = d["_native_annotations"].copy()
        if mask & (_MASK_STICKY_FILTER | _MASK_STICKY_MV):
            was_sticky = bool(d.pop("_native_filter_is_sticky", False))
            mask &= ~_MASK_STICKY_FILTER
            if not was_sticky and (mask & _MASK_STICKY_MV):
                d.pop("_native_sticky_used_mv", None)
                mask &= ~_MASK_STICKY_MV
            d["_native_state_mask"] = mask
    if not for_clone and qs._sticky_filter:
        d["_native_filter_is_sticky"] = True
        d["_sticky_filter"] = False
        d["_native_state_mask"] = mask | _MASK_STICKY_FILTER
    if "_native_fallback_reason" in d:
        del d["_native_fallback_reason"]
    clone.__dict__ = d
    return clone


def _try_apply_filter_fast_inplace(
    qs: QuerySet, negate: bool, args: Any, kwargs: Any
) -> bool:
    plan = qs._native_plan
    if plan is None or qs._query is not None:
        return False
    if not args and not kwargs:
        return True
    mask = qs._native_state_mask
    if (
        (mask & _MASK_FAST_FILTER_DISQUALIFY)
        or qs._native_has_agg_annotations
        or plan.has_group_by()
    ):
        return False
    schema = qs._native_schema
    if schema is None:
        return False
    rust_meta = schema.__dict__.get("_rust_schema_meta")
    if rust_meta is None:
        rust_meta = get_rust_schema_meta(schema)
    annotations = qs._native_annotations if (mask & _MASK_ANNOTATIONS) else None
    existing_mv = qs._native_multi_valued_joins
    sticky_used_mv = qs._native_sticky_used_mv
    for _ in range(2):
        fast_res = plan.apply_filter_fast(
            rust_meta,
            args,
            kwargs,
            negate,
            _FAST_FILTER_TYPES,
            annotations,
            existing_mv if existing_mv else None,
            sticky_used_mv if sticky_used_mv else None,
        )
        if fast_res is not None or not rust_meta.is_stale():
            break
        rust_meta = get_rust_schema_meta(schema)
    if fast_res is None:
        return False
    (
        next_plan,
        added_joins,
        added_mv,
        sub_dbs,
        has_outer_ref,
        has_window,
        snap_args,
        snap_kwargs,
    ) = fast_res
    if next_plan is None:
        return True
    op_kind = "filter_sticky" if sticky_used_mv else "filter"
    op_args = args if snap_args is None else snap_args
    op_kwargs = kwargs if snap_kwargs is None else snap_kwargs
    qs._native_plan = next_plan
    qs._native_ops = _push_op(qs._native_ops, op_kind, (negate, op_args, op_kwargs))
    if added_joins is not None:
        if (mask & _MASK_JOINS) and qs._native_joins is not _EMPTY_DICT:
            qs._native_joins.update(added_joins)
        else:
            qs._native_joins = added_joins
            mask |= _MASK_JOINS
    if added_mv is not None:
        qs._native_multi_valued_joins = existing_mv | added_mv
        qs._native_sticky_used_mv = sticky_used_mv | added_mv
        mask |= _MASK_STICKY_MV
    if sub_dbs is not None:
        qs._native_subquery_dbs = qs._native_subquery_dbs | sub_dbs
    if has_outer_ref:
        qs._native_has_outer_ref = True
        mask |= _MASK_OUTER_REF
    if has_window:
        mask |= _MASK_HAS_WINDOW
    if mask:
        qs._native_state_mask = mask
    return True


def _flush_deferred_filter(qs: QuerySet) -> None:
    deferred = qs._deferred_filter
    if deferred is not None:
        negate, args, kwargs = deferred
        qs._deferred_filter = None
        if type(qs)._filter_or_exclude_inplace is _patched_filter_or_exclude_inplace:
            if not _try_apply_filter_fast_inplace(qs, negate, args, kwargs):
                _filter_or_exclude_inplace_materialized(qs, negate, args, kwargs)
        else:
            qs._filter_or_exclude_inplace(negate, args, kwargs)


def _ensure_native_plan(qs: QuerySet) -> NativeQueryPlan | None:
    q = qs._query
    if q is not None:
        if is_tracked_query(q):
            if not validate_tracked_query(qs, q):
                return None
            if HAS_FETCH_MODES and not getattr(qs, "_cloning_enabled", True):
                _materialize_django_query(qs, "direct_query_access")
                return None
            if qs._deferred_filter is not None and qs._native_plan is not None:
                detach_tracked_query(q)
                qs._query = None
                _flush_deferred_filter(qs)
            return qs._native_plan
        return None
    if qs._deferred_filter is not None and qs._native_plan is not None:
        _flush_deferred_filter(qs)
    return qs._native_plan


def _ensure_native_combinator_plan(qs: QuerySet) -> Any:
    comb_plan = qs._native_combinator_plan
    if comb_plan is None:
        return None
    if qs._query is not None and has_non_shadow_query(qs):
        return None
    if HAS_FETCH_MODES and not getattr(qs, "_cloning_enabled", True):
        _materialize_django_query(qs, "direct_query_access")
        return None
    return qs._native_combinator_plan


def _apply_known_related_objects(qs: QuerySet, objs: list[Any]) -> None:
    known_map = qs._known_related_objects
    if not known_map or not objs:
        return
    known = [
        (
            field,
            related_objs,
            tuple(
                field.attname
                if from_field == "self"
                else qs.model._meta.get_field(from_field).attname
                for from_field in field.from_fields
            ),
            operator.attrgetter(
                *[
                    (
                        field.attname
                        if from_field == "self"
                        else qs.model._meta.get_field(from_field).attname
                    )
                    for from_field in field.from_fields
                ]
            ),
        )
        for field, related_objs in known_map.items()
    ]
    for obj in objs:
        obj_dict = obj.__dict__
        for field, rel_objs, rel_attnames, rel_getter in known:
            if field.is_cached(obj):
                continue
            if HAS_FETCH_MODES and any(att not in obj_dict for att in rel_attnames):
                continue
            rel_obj_id = rel_getter(obj)
            try:
                rel_obj = rel_objs[rel_obj_id]
            except KeyError:
                pass
            else:
                setattr(obj, field.name, rel_obj)


def _validate_write_functions(flags: int, conn: Any) -> bool:
    with transaction.mark_for_rollback_on_error(using=conn.alias):
        return validate_function_features(flags, conn)


def _prepare_function_plan(
    exec_plan: NativeQueryPlan, conn: Any, *, for_write: bool = False
) -> NativeQueryPlan:
    flags = exec_plan.function_flags(not for_write, not for_write)
    if flags:
        validate = _validate_write_functions if for_write else validate_function_features
        if validate(flags, conn):
            return exec_plan.with_pg_legacy_uuid4()
    return exec_plan


def _needs_inherited_lock_compiler(qs: QuerySet, *, for_exists: bool) -> bool:
    schema = qs._native_schema
    if schema.is_mti and (for_exists or qs._fields is not None or qs._native_deferred[0]):
        return True
    return any(
        not edge.is_mti_parent and edge.target_schema.is_mti
        for edge in chain(
            qs._native_joins.values(),
            qs._native_order_joins.values(),
            qs._native_related_joins.values(),
            () if qs._native_order_explicit else schema.default_ordering_edges,
        )
    )


def _references_joined_table(qs: QuerySet) -> bool:
    base = qs._native_schema.table.lower()
    joined_tables = {
        edge.target_schema.table.lower()
        for joins in (qs._native_joins, qs._native_order_joins, qs._native_related_joins)
        for edge in joins.values()
        if edge.target_schema.table.lower() != base
    }
    return any(
        table in expression
        for expression in qs._native_raw_sqls + qs._native_order_raw_sqls
        for table in joined_tables
    )


def _can_execute_plan(
    qs: QuerySet,
    *,
    db_alias: str | None = None,
    conn: Any = None,
    is_async: bool = False,
    for_exists: bool = False,
) -> tuple[bool, str | None, Any]:
    plan = (
        qs._native_plan
        if (qs._deferred_filter is None and qs._query is None)
        else _ensure_native_plan(qs)
    )
    if plan is None:
        return False, qs._native_fallback_reason or "direct_query_access", None

    if qs._native_has_outer_ref:
        return False, "has_outer_ref", None

    schema: ModelNativeSchema | None = qs._native_schema
    if schema is None:
        return False, "model_inheritance_or_proxy", None

    if (
        (qs._fields is not None or qs._native_annotations)
        and (schema.json_fields or qs._native_joins)
        and query_uses_custom_json_decoder(schema, qs._native_joins)
        and (qs._native_annotations or any(kind != "col" for kind, _ in qs._native_select_items))
    ):
        return False, "custom_model_hydration", None

    if schema.has_unsupported_default_ordering and not qs._native_order_explicit:
        return False, "has_annotations_or_expressions", None

    if db_alias is None:
        db_alias = conn.alias if conn is not None else _resolve_qs_db(qs)
    sub_dbs = qs._native_subquery_dbs
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return False, "cross_db_subquery", None

    if conn is None:
        conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn)) is not None:
        return False, connection_reason, None

    if (
        qs._fields
        and conn.vendor == "sqlite"
        and (schema.has_sqlite_column_tags or qs._native_joins)
        and any("[" in col and "]" in col for _, col in _selected_column_refs(qs))
    ):
        return False, "has_annotations_or_expressions", None

    if (
        not is_async
        and (qs._native_has_agg_annotations or sub_dbs)
        and plan.function_flags() & FUNCTION_ANY_VALUE
        and not conn.features.supports_any_value
    ):
        return False, "has_annotations_or_expressions", None

    if qs._native_state_mask & _MASK_HAS_WINDOW:
        if plan.qualify_matches_all():
            return False, "has_annotations_or_expressions", None
        has_win, has_excl, has_bounded = plan.window_feature_flags()
        annotations = qs._native_annotations
        if annotations:
            for ann in annotations.values():
                sc = ann.scalar
                if sc is not None and sc.contains_window:
                    has_win = True
                    if sc.has_frame_exclusion:
                        has_excl = True
                    if sc.has_bounded_value_range:
                        has_bounded = True
        if has_win:
            if not conn.features.supports_over_clause:
                return False, "has_annotations_or_expressions", None
            if has_excl and not conn.features.supports_frame_exclusion:
                return False, "has_annotations_or_expressions", None
            if has_bounded and conn.features.only_supports_unbounded_with_preceding_and_following:
                return False, "has_annotations_or_expressions", None

    if qs._native_state_mask & _MASK_ANNOTATIONS:
        annotations_chk = qs._native_annotations
        if annotations_chk:
            for ann in annotations_chk.values():
                if ann.agg is not None:
                    if ann.agg.bit_agg_name is not None:
                        validate_bit_agg_features(
                            ann.agg.bit_agg_name, ann.agg.bit_agg_has_default, conn
                        )
                    if ann.agg.pg_only and conn.vendor != "postgresql":
                        return False, "has_annotations_or_expressions", None
                    if (
                        ann.agg.requires_distinct_multi_arg
                        and not conn.features.supports_aggregate_distinct_multiple_argument
                    ):
                        return False, "has_annotations_or_expressions", None

    feats = conn.features
    has_json_fn = feats.__dict__.get("has_json_object_function", _UNSET)
    if has_json_fn is _UNSET:
        has_json_fn = type(feats).has_json_object_function
    supports_json = False
    if has_json_fn is True:
        supports_json = feats.__dict__.get("supports_json_field", _UNSET)
        if supports_json is _UNSET:
            supports_json = type(feats).supports_json_field
    if supports_json is not True:
        ann_map = qs._native_annotations
        if (plan is not schema._base_native_plan or ann_map) and (
            plan.has_json_object()
            or (
                ann_map
                and any(
                    ann.scalar is not None and ann.scalar.native_expr.has_json_object()
                    for ann in ann_map.values()
                )
            )
        ) and (not feats.has_json_object_function or not feats.supports_json_field):
            return False, "has_annotations_or_expressions", None

    if (
        qs._native_for_update is not None
        and feats.has_select_for_update
        and _needs_inherited_lock_compiler(qs, for_exists=for_exists)
    ):
        return False, "model_inheritance_or_proxy", None

    if (qs._native_raw_sqls or qs._native_order_raw_sqls) and _references_joined_table(qs):
        return False, "has_annotations_or_expressions", None

    return True, None, conn


def _patched_init(self: QuerySet, model=None, query=None, using=None, hints=None) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        _ORIG_METHODS["__init__"](self, model=model, query=query, using=using, hints=hints)
        return
    if query is None and model is not None:
        schema = get_native_schema(model)
        if schema is not None:
            track_queryset(self)
            base_qs_dict = schema._base_qs_dict
            if base_qs_dict is not None:
                d = base_qs_dict.copy()
                if using is not None:
                    d["_db"] = using
                d["_hints"] = hints if hints else {}
                d["_known_related_objects"] = {}
                if type(self) is QuerySet or not self.__dict__:
                    self.__dict__ = d
                else:
                    self.__dict__.update(d)
                return
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._query = None
            self._result_cache = None
            self._sticky_filter = False
            self._for_write = False
            self._prefetch_related_lookups = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._defer_next_filter = False
            self._deferred_filter = None
            if HAS_FETCH_MODES:
                self._fetch_mode = DEFAULT_FETCH_MODE
                self._cloning_enabled = True
            init_plan, init_joins = make_initial_plan(schema)
            self._native_plan = init_plan
            if init_joins:
                self._native_joins = init_joins
                self._native_state_mask = _MASK_JOINS
            self._native_schema = schema
            self._native_select_keys = schema.attnames
            self._native_select_refs = schema.select_refs
            self._native_select_items = schema.default_select_items
            return

    _ORIG_METHODS["__init__"](self, model=model, query=query, using=using, hints=hints)
    self._native_fallback_reason = (
        "model_inheritance_or_proxy"
        if query is None and model is not None
        else (getattr(query, "_stochelo_fallback_reason", None) or "direct_query_access")
    )


def _patched_query_get(self: QuerySet) -> sql.Query:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        if self._query is None or is_tracked_query(self._query):
            _ensure_stock_query(self, _bypass_reason())
        return _ORIG_METHODS["query"].fget(self)
    if self._deferred_filter is not None and self._query is None and self._native_plan is not None:
        _flush_deferred_filter(self)
    if self._query is None:
        if self._native_plan is not None or self._native_combinator_plan is not None:
            q = _build_django_query_from_native(self)
            tracked = wrap_tracked_query(self, q)
            self._query = tracked
            return tracked
        _materialize_django_query(self, "direct_query_access")
    elif is_tracked_query(self._query) and self._result_cache is not None:
        sync_tracked_query_initial_alias(self, self._query)
    return _ORIG_METHODS["query"].fget(self)


def _patched_query_set(self: QuerySet, value: sql.Query) -> None:
    if is_tracked_query(self._query):
        detach_tracked_query(self._query)
    self._native_plan = None
    self._native_ops = _OPS_EMPTY
    clear_combinator_attrs(self)
    self._native_fallback_reason = (
        getattr(value, "_stochelo_fallback_reason", None) or "direct_query_access"
    )
    _ORIG_METHODS["query"].fset(self, value)


def _patched_chain(self: QuerySet) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["_chain"](target)
    if HAS_FETCH_MODES and not getattr(self, "_cloning_enabled", True):
        obj = self
        if obj._sticky_filter:
            if obj._query is None and obj._native_plan is not None:
                obj._native_filter_is_sticky = True
                obj._native_state_mask |= _MASK_STICKY_FILTER
                obj._sticky_filter = False
            else:
                obj.query.filter_is_sticky = True
                obj._sticky_filter = False
        return obj
    if (
        type(self) is QuerySet
        and self._native_combinator_plan is None
        and self._deferred_filter is None
    ):
        plan = self._native_plan if self._query is None else _ensure_native_plan(self)
        if plan is not None:
            return _clone_native_queryset(self, plan, self._native_ops)
    obj = self._clone()
    if obj._sticky_filter:
        if obj._query is None and obj._native_plan is not None:
            obj._native_filter_is_sticky = True
            obj._native_state_mask |= _MASK_STICKY_FILTER
            obj._sticky_filter = False
        else:
            obj.query.filter_is_sticky = True
            obj._sticky_filter = False
    return obj


def _patched_fetch_mode(self: QuerySet, fetch_mode: Any) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["fetch_mode"](target, fetch_mode)
    clone = self._chain()
    clone._fetch_mode = fetch_mode
    return clone


def _try_recover_clean_clone(
    qs: QuerySet, *, allow_cached: bool = False
) -> QuerySet | None:
    if (
        qs._native_plan is not None
        or (HAS_FETCH_MODES and not getattr(qs, "_cloning_enabled", True))
        or qs._native_combinator_plan is not None
        or qs._query is None
        or (
            qs._native_fallback_reason is not None
            and qs._native_fallback_reason != "direct_query_access"
        )
    ):
        return None
    recovered = try_build_recovered_clone(
        qs,
        joins_mask=_MASK_JOINS,
        allow_cached=allow_cached,
        allow_empty=type(qs) is QuerySet and qs._native_fallback_reason is None,
    )
    if recovered is not None and type(qs) is not QuerySet:
        for name, value in qs.__dict__.items():
            if name not in _NATIVE_ATTRS:
                recovered.__dict__.setdefault(name, value)
    return recovered


def _patched_clone(self: QuerySet) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["_clone"](target)
    comb_plan = _ensure_native_combinator_plan(self)
    if comb_plan is not None:
        return clone_combinator_queryset(self, comb_plan.clone_plan(), self._native_combinator_ops)
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is not None:
        return _clone_native_queryset(self, plan, self._native_ops, for_clone=True)
    fallback_reason = self._native_fallback_reason
    allow_recovery = fallback_reason is None or fallback_reason == "direct_query_access"
    if allow_recovery and type(self) is QuerySet:
        recovered = try_build_recovered_clone(self, joins_mask=_MASK_JOINS, allow_cached=True)
        if recovered is not None:
            return recovered
    clone = _ORIG_METHODS["_clone"](self)
    if not allow_recovery or not try_recover_native_plan_on_clone(
        self, clone, joins_mask=_MASK_JOINS, allow_cached=True
    ):
        clone._native_fallback_reason = fallback_reason or "direct_query_access"
    return clone


def _patched_has_filters(self: QuerySet) -> Any:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["_has_filters"](target)
    if _ensure_native_combinator_plan(self) is not None:
        return False
    plan = _ensure_native_plan(self)
    if plan is not None:
        return plan.has_filters()
    if can_recover_clean_queryset(self) is not None:
        return False
    return _ORIG_METHODS["_has_filters"](self)


def _patched_not_support_combined_queries(self: QuerySet, operation_name: str) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        _ORIG_METHODS["_not_support_combined_queries"](target, operation_name)
        return
    if not has_non_shadow_query(self):
        if self._native_combinator_op is not None:
            check_not_supported_on_combinator(self, operation_name)
        return
    _ORIG_METHODS["_not_support_combined_queries"](self, operation_name)


def _patched_ordered_get(self: QuerySet) -> bool:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["ordered"].fget(target)
    comb_plan = _ensure_native_combinator_plan(self)
    if comb_plan is not None:
        if (
            not self._native_order_explicit
            and not comb_plan.is_force_empty()
            and _combinator_has_group_by(self)
        ):
            return False
        return self._native_combinator_default_order_error or comb_plan.is_ordered()
    plan = _ensure_native_plan(self)
    schema = self._native_schema
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_ordered_get(recovered)
    if plan is not None and schema is not None:
        if self._native_order_explicit or plan.has_group_by():
            return plan.is_ordered()
        if not schema.has_unsupported_default_ordering:
            return plan.is_ordered()
    return _ORIG_METHODS["ordered"].fget(self)


def _match_fast_single_exact_kwarg(
    schema: ModelNativeSchema,
    k: str,
    v: Any,
) -> tuple[Any, Any] | None:
    if k in PROHIBITED_FILTER_KWARGS:
        return None
    spec = schema.fields_by_lookup_name.get(k)
    if spec is None:
        return None
    tag = spec.fast_type_tag
    vt = type(v)
    if tag:
        val_ok = (
            v is None
            or (
                tag == 1
                and vt is int
                and I64_MIN <= v <= I64_MAX
                and (spec.int_min is None or v >= spec.int_min)
                and (spec.int_max is None or v <= spec.int_max)
            )
            or (tag == 2 and vt is str)
            or (tag == 3 and vt is bool)
            or (tag == 4 and vt is float and math.isfinite(v))
        )
    elif spec.is_uuid:
        val_ok = v is None or vt is uuid.UUID
    else:
        return None
    if val_ok and spec.has_standard_exact_lookup:
        return spec, v
    return None


_FAST_FILTER_LOOKUPS = frozenset({"exact", "isnull", "gt", "gte", "lt", "lte", "in"})
_FAST_FILTER_KEY_CACHE_MAX = 512
_NOT_FAST_KEY = object()
_FAST_IN_CONTAINER_TYPES = (list, tuple, set, frozenset)


def _resolve_fast_filter_key(schema: ModelNativeSchema, k: Any) -> Any:
    if type(k) is not str or not k or k in PROHIBITED_FILTER_KWARGS:
        return _NOT_FAST_KEY

    key_cache = schema.__dict__.get("_fast_filter_key_cache")
    if key_cache is not None:
        cached = key_cache.get(k)
        if cached is not None:
            if cached is _NOT_FAST_KEY:
                return _NOT_FAST_KEY
            spec = cached[0]
            target_wref = cached[10]
            if (
                spec.field_class_lookups_fn() is cached[7]
                and not spec.field_dict.get("instance_lookups")
                and (
                    target_wref is None
                    or ((ts := target_wref()) is not None and get_native_schema(ts.model) is ts)
                )
            ):
                return cached
            del key_cache[k]

    spec = None
    lookup_name = ""
    join_edge: JoinEdge | None = None
    target_wref: Any = None
    target_cols_meta: list[tuple[str, bool]] | None = None

    if "__" not in k:
        spec = schema.fields_by_lookup_name.get(k)
        lookup_name = "exact"
    else:
        part0, _, rest = k.partition("__")
        if "__" not in rest:
            fk_spec = schema.forward_fks_by_name.get(part0)
            if fk_spec is not None:
                if not fk_spec.is_parent_link:
                    target_schema = get_native_schema(fk_spec.target_model)
                    if target_schema is not None and not target_schema.is_mti:
                        t_spec = target_schema.fields_by_lookup_name.get(rest)
                        if t_spec is not None:
                            spec = t_spec
                            lookup_name = "exact"
                            join_edge = JoinEdge(
                                join_key=fk_spec.fk_name,
                                parent_join_key=fk_spec.parent_join_key,
                                left_col=fk_spec.fk_col,
                                target_schema=target_schema,
                                right_col=fk_spec.target_join_col,
                                nullable=fk_spec.nullable,
                                is_multi_valued=False,
                                cache_name=fk_spec.fk_name,
                                reverse_cache_name=fk_spec.reverse_cache_name,
                            )
                            target_wref = _weakref_ref(target_schema)
                            t_cols = target_schema.__dict__.get("_join_target_cols")
                            if t_cols is None:
                                t_cols = [
                                    (s.column, s.nullable)
                                    for s in target_schema.local_concrete_fields
                                ]
                                target_schema.__dict__["_join_target_cols"] = t_cols
                            target_cols_meta = t_cols
                if spec is None and rest in _FAST_FILTER_LOOKUPS:
                    local_spec = schema.fields_by_lookup_name.get(part0)
                    if local_spec is not None and not _field_name_exists_on_related(
                        local_spec, rest
                    ):
                        spec = local_spec
                        lookup_name = rest
            elif rest in _FAST_FILTER_LOOKUPS:
                spec = schema.fields_by_lookup_name.get(part0)
                lookup_name = rest
        else:
            part1, _, part2 = rest.partition("__")
            if "__" not in part2 and part2 in _FAST_FILTER_LOOKUPS:
                fk_spec = schema.forward_fks_by_name.get(part0)
                if fk_spec is not None and not fk_spec.is_parent_link:
                    target_schema = get_native_schema(fk_spec.target_model)
                    if target_schema is not None and not target_schema.is_mti:
                        t_spec = target_schema.fields_by_lookup_name.get(part1)
                        if t_spec is not None and not (
                            t_spec.is_foreign_key
                            and part1 == t_spec.name
                            and _field_name_exists_on_related(t_spec, part2)
                        ):
                            spec = t_spec
                            lookup_name = part2
                            join_edge = JoinEdge(
                                join_key=fk_spec.fk_name,
                                parent_join_key=fk_spec.parent_join_key,
                                left_col=fk_spec.fk_col,
                                target_schema=target_schema,
                                right_col=fk_spec.target_join_col,
                                nullable=fk_spec.nullable,
                                is_multi_valued=False,
                                cache_name=fk_spec.fk_name,
                                reverse_cache_name=fk_spec.reverse_cache_name,
                            )
                            target_wref = _weakref_ref(target_schema)
                            t_cols = target_schema.__dict__.get("_join_target_cols")
                            if t_cols is None:
                                t_cols = [
                                    (s.column, s.nullable)
                                    for s in target_schema.local_concrete_fields
                                ]
                                target_schema.__dict__["_join_target_cols"] = t_cols
                            target_cols_meta = t_cols

    if spec is None or (
        lookup_name != "isnull"
        and (
            spec.is_json
            or spec.is_pg_array
            or spec.is_binary
            or (not spec.fast_type_tag and not spec.is_uuid)
        )
    ):
        if key_cache is None:
            key_cache = {}
            schema.__dict__["_fast_filter_key_cache"] = key_cache
        if len(key_cache) >= _FAST_FILTER_KEY_CACHE_MAX:
            key_cache.clear()
        key_cache[k] = _NOT_FAST_KEY
        return _NOT_FAST_KEY

    cl_fn = spec.field_class_lookups_fn
    if cl_fn is None or spec.field_dict.get("instance_lookups"):
        return _NOT_FAST_KEY

    class_lookups = cl_fn()
    is_std = _lookup_class_is_standard(spec.field, lookup_name)
    if spec.is_foreign_key:
        fk = spec.field
        fk_rel_model = fk.related_model
        rel_pk = fk_rel_model._meta.pk
        fk_target_att = (
            None
            if rel_pk is not None and fk.target_field == rel_pk
            else fk.target_field.attname
        )
    else:
        fk_rel_model = None
        fk_target_att = None
    uuid_target = (
        (spec.field.target_field if spec.is_foreign_key else spec.field)
        if spec.is_uuid
        else None
    )
    if spec.fast_type_tag == 1:
        int_lo = I64_MIN if spec.int_min is None else max(I64_MIN, spec.int_min)
        int_hi = I64_MAX if spec.int_max is None else min(I64_MAX, spec.int_max)
    else:
        int_lo = 0
        int_hi = 0

    entry = (
        spec,
        lookup_name,
        fk_rel_model,
        fk_target_att,
        uuid_target,
        int_lo,
        int_hi,
        class_lookups,
        is_std,
        join_edge,
        target_wref,
        target_cols_meta,
    )
    if key_cache is None:
        key_cache = {}
        schema.__dict__["_fast_filter_key_cache"] = key_cache
    if len(key_cache) >= _FAST_FILTER_KEY_CACHE_MAX:
        key_cache.clear()
    key_cache[k] = entry
    return entry


def _prep_fast_filter_scalar(
    v: Any,
    tag: int,
    lookup_name: str,
    fk_rel_model: Any,
    fk_target_att: str | None,
    uuid_target: Any,
    int_lo: int,
    int_hi: int,
) -> tuple[bool, Any]:
    if fk_rel_model is not None and isinstance(v, models.Model):
        if not isinstance(v, fk_rel_model):
            return False, None
        pk_val = v.pk
        if pk_val is None:
            return False, None
        if fk_target_att is not None:
            pk_val = getattr(v, fk_target_att)
            if pk_val is None:
                return False, None
        v = pk_val
    vt = type(v)
    if tag == 1:
        if vt is int and int_lo <= v <= int_hi:
            return True, v
        return False, None
    if tag == 2:
        if vt is str:
            return True, v
        return False, None
    if tag == 3:
        if vt is bool:
            return True, v
        return False, None
    if tag == 4:
        if vt is float and math.isfinite(v):
            return True, v
        if vt is int and math.isfinite(float(v)):
            return True, float(v)
        return False, None
    if uuid_target is not None:
        if isinstance(v, uuid.UUID):
            return True, DeferredDbPrep(uuid_target, v, lookup_name)
        return False, None
    return False, None


def _try_fast_filter_kwargs(
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
    existing_joins: dict[str, JoinEdge],
    kwargs: dict[str, Any],
    negate: bool,
) -> tuple[NativeQueryPlan | None, dict[str, JoinEdge] | None, dict[str, Any]]:
    n_kw = len(kwargs)
    if n_kw == 1:
        ((k, v),) = kwargs.items()
        entry = _resolve_fast_filter_key(schema, k)
        if entry is _NOT_FAST_KEY or not entry[8]:
            return None, None, kwargs
        (
            spec,
            lookup_name,
            fk_rel_model,
            fk_target_att,
            uuid_target,
            int_lo,
            int_hi,
            _,
            _,
            join_edge,
            _,
            target_cols_meta,
        ) = entry
        snap_kw = kwargs
        if lookup_name == "isnull":
            if type(v) is not bool:
                return None, None, kwargs
            val_arg: Any = v
        elif lookup_name == "exact":
            if v is None:
                val_arg = None
            else:
                ok, prepped = _prep_fast_filter_scalar(
                    v,
                    spec.fast_type_tag,
                    "exact",
                    fk_rel_model,
                    fk_target_att,
                    uuid_target,
                    int_lo,
                    int_hi,
                )
                if not ok:
                    return None, None, kwargs
                val_arg = prepped
        elif lookup_name == "in":
            vt = type(v)
            if vt not in _FAST_IN_CONTAINER_TYPES:
                return None, None, kwargs
            tag = spec.fast_type_tag
            prepped_items: list[Any] = []
            for item in v:
                if item is None:
                    prepped_items.append(None)
                    continue
                ok_i, prepped_i = _prep_fast_filter_scalar(
                    item,
                    tag,
                    "in",
                    fk_rel_model,
                    fk_target_att,
                    uuid_target,
                    int_lo,
                    int_hi,
                )
                if not ok_i:
                    return None, None, kwargs
                prepped_items.append(prepped_i)
            val_arg = prepped_items
            if vt is not tuple:
                snap_kw = {k: tuple(v)}
        else:
            if v is None:
                return None, None, kwargs
            ok, prepped = _prep_fast_filter_scalar(
                v,
                spec.fast_type_tag,
                lookup_name,
                fk_rel_model,
                fk_target_att,
                uuid_target,
                int_lo,
                int_hi,
            )
            if not ok:
                return None, None, kwargs
            val_arg = prepped

        if join_edge is None:
            if lookup_name == "exact":
                return (
                    plan.with_simple_eq_filter(spec.parent_join_key, spec.column, val_arg, negate),
                    None,
                    snap_kw,
                )
            return (
                plan.with_simple_atom_filter(
                    spec.parent_join_key, spec.column, lookup_name, val_arg, negate
                ),
                None,
                snap_kw,
            )
        jk = join_edge.join_key
        if jk in existing_joins:
            if lookup_name == "exact":
                return (
                    plan.with_simple_eq_filter(jk, spec.column, val_arg, negate),
                    None,
                    snap_kw,
                )
            return (
                plan.with_simple_atom_filter(jk, spec.column, lookup_name, val_arg, negate),
                None,
                snap_kw,
            )
        return (
            plan.with_join_and_simple_atom(
                jk,
                join_edge.left_col,
                join_edge.target_schema.table,
                join_edge.right_col,
                join_edge.nullable,
                target_cols_meta,
                join_edge.parent_join_key,
                spec.column,
                lookup_name,
                val_arg,
                negate,
            ),
            {jk: join_edge},
            snap_kw,
        )

    atoms: list[tuple[str | None, str, str, Any]] = []
    missing_joins: list[tuple[str, str, str, str, bool, list[tuple[str, bool]], str | None]] = []
    added_joins: dict[str, JoinEdge] | None = None
    snap_kw_multi: dict[str, Any] | None = None
    for k, v in kwargs.items():
        entry = _resolve_fast_filter_key(schema, k)
        if entry is _NOT_FAST_KEY or not entry[8]:
            return None, None, kwargs
        (
            spec,
            lookup_name,
            fk_rel_model,
            fk_target_att,
            uuid_target,
            int_lo,
            int_hi,
            _,
            _,
            join_edge,
            _,
            target_cols_meta,
        ) = entry
        if join_edge is not None:
            atom_jk: str | None = join_edge.join_key
            if atom_jk not in existing_joins and (
                added_joins is None or atom_jk not in added_joins
            ):
                if added_joins is None:
                    added_joins = {}
                added_joins[atom_jk] = join_edge
                missing_joins.append(
                    (
                        atom_jk,
                        join_edge.left_col,
                        join_edge.target_schema.table,
                        join_edge.right_col,
                        join_edge.nullable,
                        target_cols_meta,
                        join_edge.parent_join_key,
                    )
                )
        else:
            atom_jk = spec.parent_join_key

        if lookup_name == "isnull":
            if type(v) is not bool:
                return None, None, kwargs
            atoms.append((atom_jk, spec.column, "isnull", v))
        elif lookup_name == "exact":
            if v is None:
                atoms.append((atom_jk, spec.column, "exact", None))
            else:
                ok, prepped = _prep_fast_filter_scalar(
                    v,
                    spec.fast_type_tag,
                    "exact",
                    fk_rel_model,
                    fk_target_att,
                    uuid_target,
                    int_lo,
                    int_hi,
                )
                if not ok:
                    return None, None, kwargs
                atoms.append((atom_jk, spec.column, "exact", prepped))
        elif lookup_name == "in":
            vt = type(v)
            if vt not in _FAST_IN_CONTAINER_TYPES:
                return None, None, kwargs
            tag = spec.fast_type_tag
            prepped_items = []
            for item in v:
                if item is None:
                    prepped_items.append(None)
                    continue
                ok_i, prepped_i = _prep_fast_filter_scalar(
                    item,
                    tag,
                    "in",
                    fk_rel_model,
                    fk_target_att,
                    uuid_target,
                    int_lo,
                    int_hi,
                )
                if not ok_i:
                    return None, None, kwargs
                prepped_items.append(prepped_i)
            atoms.append((atom_jk, spec.column, "in", prepped_items))
            if vt is not tuple:
                if snap_kw_multi is None:
                    snap_kw_multi = dict(kwargs)
                snap_kw_multi[k] = tuple(v)
        else:
            if v is None:
                return None, None, kwargs
            ok, prepped = _prep_fast_filter_scalar(
                v,
                spec.fast_type_tag,
                lookup_name,
                fk_rel_model,
                fk_target_att,
                uuid_target,
                int_lo,
                int_hi,
            )
            if not ok:
                return None, None, kwargs
            atoms.append((atom_jk, spec.column, lookup_name, prepped))

    out_kw = snap_kw_multi if snap_kw_multi is not None else kwargs
    if missing_joins:
        return plan.with_joins_and_simple_atoms(missing_joins, atoms, negate), added_joins, out_kw
    return plan.with_simple_atoms_filter(atoms, negate), None, out_kw


def _patched_filter_or_exclude(
    self: QuerySet, negate: bool, args: Any, kwargs: Any
) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["_filter_or_exclude"](target, negate, args, kwargs)
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is not None:
        if (args or kwargs) and plan.is_sliced():
            _raise_django_api_error(
                TypeError("Cannot filter a query once a slice has been taken.")
            )
        mask = self._native_state_mask
        if (
            (args or kwargs)
            and not (mask & _MASK_FAST_FILTER_DISQUALIFY)
            and not self._defer_next_filter
            and not self._native_has_agg_annotations
            and not plan.has_group_by()
        ):
            cls = self.__class__
            if cls is QuerySet or (
                cls._chain is _patched_chain
                and cls._clone is _patched_clone
                and cls._filter_or_exclude_inplace is _patched_filter_or_exclude_inplace
            ):
                schema = self._native_schema
                if schema is not None:
                    rust_meta = schema.__dict__.get("_rust_schema_meta")
                    if rust_meta is None:
                        rust_meta = get_rust_schema_meta(schema)
                    annotations = (
                        self._native_annotations if (mask & _MASK_ANNOTATIONS) else None
                    )
                    existing_mv = self._native_multi_valued_joins
                    cur_sticky_mv = (
                        self._native_sticky_used_mv
                        if (mask & _MASK_STICKY_FILTER)
                        else _EMPTY_FROZENSET
                    )
                    for _ in range(2):
                        fast_res = plan.apply_filter_fast(
                            rust_meta,
                            args,
                            kwargs,
                            negate,
                            _FAST_FILTER_TYPES,
                            annotations,
                            existing_mv if existing_mv else None,
                            cur_sticky_mv if cur_sticky_mv else None,
                        )
                        if fast_res is not None or not rust_meta.is_stale():
                            break
                        rust_meta = get_rust_schema_meta(schema)
                    if fast_res is not None:
                        (
                            next_plan,
                            added_joins,
                            added_mv,
                            sub_dbs,
                            has_outer_ref,
                            has_window,
                            snap_args,
                            snap_kwargs,
                        ) = fast_res
                        if next_plan is None:
                            return _clone_native_queryset(self, plan, self._native_ops)
                        op_kind = "filter_sticky" if cur_sticky_mv else "filter"
                        op_args = args if snap_args is None else snap_args
                        op_kwargs = kwargs if snap_kwargs is None else snap_kwargs
                        clone = _clone_native_queryset(
                            self,
                            next_plan,
                            _push_op(
                                self._native_ops,
                                op_kind,
                                (negate, op_args, op_kwargs),
                            ),
                        )
                        clone_mask = clone._native_state_mask
                        if added_joins is not None:
                            if (clone_mask & _MASK_JOINS) and clone._native_joins is not _EMPTY_DICT:
                                clone._native_joins.update(added_joins)
                            else:
                                clone._native_joins = added_joins
                                clone_mask |= _MASK_JOINS
                        if added_mv is not None:
                            clone._native_multi_valued_joins = existing_mv | added_mv
                            clone._native_sticky_used_mv = cur_sticky_mv | added_mv
                            clone_mask |= _MASK_STICKY_MV
                        if sub_dbs is not None:
                            clone._native_subquery_dbs = clone._native_subquery_dbs | sub_dbs
                        if has_outer_ref:
                            clone._native_has_outer_ref = True
                            clone_mask |= _MASK_OUTER_REF
                        if has_window:
                            clone_mask |= _MASK_HAS_WINDOW
                        if clone_mask:
                            clone._native_state_mask = clone_mask
                        return clone
        args, kwargs = materialize_filter_args_kwargs(args, kwargs)
        clone = self._chain()
        if self._defer_next_filter:
            self._defer_next_filter = False
            clone._deferred_filter = (negate, args, kwargs)
        elif type(clone)._filter_or_exclude_inplace is _patched_filter_or_exclude_inplace:
            _filter_or_exclude_inplace_materialized(clone, negate, args, kwargs)
        else:
            clone._filter_or_exclude_inplace(negate, args, kwargs)
        return clone
    recovered = _try_recover_clean_clone(self)
    if recovered is not None:
        return _patched_filter_or_exclude(recovered, negate, args, kwargs)
    return _ORIG_METHODS["_filter_or_exclude"](self, negate, args, kwargs)


def _having_group_columns(
    qs: QuerySet, condition: Q | None = None
) -> tuple[tuple[str | None, str], ...] | None:
    query = _build_django_query_from_native(qs)
    if condition is not None:
        query.add_q(condition)
    _, having, _ = query.where.split_having_qualify()
    if not having:
        return ()
    columns = []
    for column in having.get_group_by_cols():
        if type(column) is not Col:
            return None
        if column.alias == query.base_table:
            columns.append((None, column.target.column))
            continue
        refs = {
            ref for name, ann in qs._native_annotations.items()
            if ann.scalar is not None and ann.uses_joins and name in query.annotations
            and column in query.annotations[name].get_group_by_cols()
            for ref in ann.scalar.ungrouped_col_refs
            if ref[0] is not None and ref[1] == column.target.column
        }
        if len(refs) != 1:
            return None
        columns.append(refs.pop())
    return tuple(dict.fromkeys(columns))


def _patched_filter_or_exclude_inplace(
    self: QuerySet, negate: bool, args: Any, kwargs: Any
) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        _ensure_stock_query(self, _bypass_reason())
        _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)
        return
    if self._native_plan is not None and drop_valid_tracked_query(self):
        return _filter_native_inplace(self, negate, args, kwargs)
    if self._query is None or is_tracked_query(self._query):
        _materialize_django_query(self, "direct_query_access")
    args, kwargs = materialize_filter_args_kwargs(args, kwargs)
    _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)


def _filter_native_inplace(qs: QuerySet, negate: bool, args: Any, kwargs: Any) -> None:
    if not _try_apply_filter_fast_inplace(qs, negate, args, kwargs):
        args, kwargs = materialize_filter_args_kwargs(args, kwargs)
        _filter_or_exclude_inplace_materialized(qs, negate, args, kwargs)


def _filter_or_exclude_inplace_materialized(
    self: QuerySet, negate: bool, args: Any, kwargs: Any
) -> None:
    plan = self._native_plan
    if plan is not None and self._query is None:
        if invalid_kwargs := PROHIBITED_FILTER_KWARGS.intersection(kwargs):
            invalid_kwargs_str = ", ".join(f"'{k}'" for k in sorted(invalid_kwargs))
            raise TypeError(f"The following kwargs are invalid: {invalid_kwargs_str}")

        schema: ModelNativeSchema = self._native_schema
        annotations: dict[str, AnnotationMeta] = self._native_annotations
        existing_mv: frozenset[str] = self._native_multi_valued_joins
        sticky_used_mv: frozenset[str] = self._native_sticky_used_mv
        subquery_dbs: set[str] = set()
        can_qualify = (
            not plan.has_distinct_on()
            and not plan.has_group_by()
            and not self._native_has_agg_annotations
            and self._native_for_update is None
        )
        qualify_out: list[tuple[Any, dict[str, Any]]] | None = [] if can_qualify else None
        promote_cols: frozenset[tuple[str | None, str]] | None = None
        if self._native_has_agg_annotations and self._native_group_by:
            promote_cols = frozenset(p for k, p in self._native_group_by if k == "col")
        win_seq_before = get_subquery_window_seq()
        raw_sql_seq_before = get_raw_sql_seq()
        where_filter, having_filter, required_joins, reason, is_empty = build_native_filter(
            schema,
            args,
            kwargs,
            annotations=annotations,
            under_negation=negate,
            existing_multi_valued_joins=existing_mv,
            allow_antijoin=True,
            subquery_dbs=subquery_dbs,
            filtered_relations=self._native_filtered_relations,
            qualify_out=qualify_out,
            promote_where_to_having_cols=promote_cols,
            sticky_multi_valued_joins=sticky_used_mv,
            allow_split_mv=not sticky_used_mv,
        )
        if reason is None and where_filter is not None and plan.needs_filter_alias(where_filter, negate):
            reason = "has_joins_or_relations"
        if reason is None and sticky_used_mv and _mv_edges_overlap(
            tuple(required_joins.values()), sticky_used_mv
        ):
            reason = "has_joins_or_relations"
        if reason is not None:
            if reason == "has_outer_ref" or _has_deferred_outer_annotations(self):
                op_kind = "filter_sticky" if sticky_used_mv else "filter"
                self._native_ops = _validated_outer_ops(
                    self, op_kind, snapshot_filter_payload(negate, args, kwargs)
                )
                self._native_has_outer_ref = True
                self._native_state_mask |= _MASK_OUTER_REF | _MASK_OUTER_REF_DEFERRED
                return
            _materialize_django_query(self, reason)
            _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)
            return

        if is_empty or (where_filter is None and having_filter is None and not qualify_out):
            return

        extra_groups = ()
        if having_filter is not None:
            grouped = promote_cols or _EMPTY_FROZENSET
            extra = set(having_filter.ungrouped_col_refs()).difference(grouped)
            if extra:
                condition = Q(*args, **kwargs)
                columns = _having_group_columns(self, ~condition if negate else condition)
                if promote_cols is None or columns is None or not extra.issubset(columns):
                    _materialize_django_query(self, "has_annotations_or_expressions")
                    _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)
                    return
                extra_groups = tuple(("col", ref) for ref in columns if ref not in grouped)

        base_plan = plan
        base_joins = self._native_joins
        base_mv = existing_mv
        next_annotations = annotations
        next_select_items = self._native_select_items
        next_select_refs = self._native_select_refs
        next_group_by = self._native_group_by
        did_split_mv = False
        if existing_mv and required_joins and not sticky_used_mv:
            retire_res = retire_overlapping_mv_joins(
                base_plan,
                base_joins,
                base_mv,
                required_joins,
                annotations,
                next_select_items,
                next_select_refs,
                next_group_by,
            )
            if retire_res is None:
                _materialize_django_query(self, "has_joins_or_relations")
                _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)
                return
            (
                did_split_mv,
                base_plan,
                base_joins,
                base_mv,
                next_annotations,
                next_select_items,
                next_select_refs,
                next_group_by,
                ann_changed,
            ) = retire_res
            if did_split_mv and ann_changed:
                qualify_out = [] if can_qualify else None
                subquery_dbs = set()
                promote_cols = None
                if self._native_has_agg_annotations and next_group_by:
                    promote_cols = frozenset(p for k, p in next_group_by if k == "col")
                where_filter, having_filter, required_joins, reason, is_empty = build_native_filter(
                    schema,
                    args,
                    kwargs,
                    annotations=next_annotations,
                    under_negation=negate,
                    existing_multi_valued_joins=base_mv,
                    allow_antijoin=True,
                    subquery_dbs=subquery_dbs,
                    filtered_relations=self._native_filtered_relations,
                    qualify_out=qualify_out,
                    promote_where_to_having_cols=promote_cols,
                    sticky_multi_valued_joins=sticky_used_mv,
                    allow_split_mv=True,
                )
                if reason is not None or any(
                    edge.is_multi_valued and jk in base_joins
                    for jk, edge in required_joins.items()
                ):
                    _materialize_django_query(self, reason or "has_joins_or_relations")
                    _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)
                    return

        plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
            base_plan, base_joins, required_joins, base_mv
        )
        next_plan = plan_with_joins
        if where_filter is not None:
            next_plan = next_plan.with_filter(where_filter, negate)
        if having_filter is not None:
            next_plan = next_plan.with_having(having_filter, negate)
            if extra_groups:
                next_group_by += extra_groups
                next_plan = next_plan.with_group_by_items(_group_by_items_to_rust(next_group_by))
        if qualify_out:
            q_filter, q_refs = qualify_out[0]
            next_plan = next_plan.with_qualify(q_filter, negate, list(q_refs.items()))
            self._native_state_mask |= _MASK_HAS_WINDOW
        elif get_subquery_window_seq() != win_seq_before:
            self._native_state_mask |= _MASK_HAS_WINDOW
        new_flt_raw_sqls = get_raw_sqls_since(raw_sql_seq_before)
        if new_flt_raw_sqls:
            self._native_raw_sqls = self._native_raw_sqls + new_flt_raw_sqls
        op_kind = "filter_sticky" if sticky_used_mv else "filter"
        self._native_plan = next_plan
        self._native_ops = _push_op(self._native_ops, op_kind, snapshot_filter_payload(negate, args, kwargs))
        if did_split_mv:
            if next_annotations is not annotations:
                self._native_annotations = next_annotations
            if next_select_items is not self._native_select_items:
                self._native_select_items = next_select_items
            if next_select_refs is not self._native_select_refs:
                self._native_select_refs = next_select_refs
        if next_group_by is not self._native_group_by:
            self._native_group_by = next_group_by
        if merged_joins:
            self._native_joins = merged_joins
            self._native_state_mask |= _MASK_JOINS
        self._native_multi_valued_joins = merged_mv
        if subquery_dbs:
            self._native_subquery_dbs = self._native_subquery_dbs | frozenset(subquery_dbs)
        new_mv = frozenset(
            _mv_edge_entry(edge) for edge in required_joins.values() if edge.is_multi_valued
        )
        if new_mv:
            self._native_sticky_used_mv = sticky_used_mv | new_mv
            self._native_state_mask |= _MASK_STICKY_MV
        if having_filter is not None:
            _with_correlated_groups(self, plan)
        if did_split_mv and ann_changed and self._native_distinct_fields:
            _refresh_distinct_annotations(self)
        if did_split_mv and self._native_order_explicit and (ann_changed or self._fields is not None):
            _project_ordering(self)
        return

    if self._query is None:
        _materialize_django_query(self, "direct_query_access")
    _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)


def _manager_query(original, get_queryset, name, method):
    negate = name == "exclude"
    is_get = name == "get"
    is_none = name == "none"
    is_create = name == "create"
    is_using = name == "using"

    @wraps(method if is_using else original)
    def apply(self, *args, **kwargs):
        if is_get and type(self) is Manager and (
            args or len(kwargs) != 1 or ("pk" not in kwargs and "id" not in kwargs)
        ):
            return self.get_queryset().get(*args, **kwargs)
        if (
            type(self) is Manager
            and _FAST_NATIVE_OK
            and self._queryset_class is QuerySet
            and Manager.get_queryset is get_queryset
            and "get_queryset" not in self.__dict__
            and QuerySet.__new__ is _OBJ_NEW
            and QuerySet.__init__ is _patched_init
            and getattr(QuerySet, name) is method
        ):
            if is_get:
                return _manager_get(self, kwargs)
            if is_create:
                if (
                    not args
                    and (schema := get_write_schema(get_native_schema(self.model))) is not None
                    and not schema.is_mti
                ):
                    return _create_from_schema(self, schema, kwargs)
                return original(self, *args, **kwargs)
            qs = _OBJ_NEW(QuerySet)
            _patched_init(qs, self.model, None, self._db, self._hints)
            if qs._native_plan is not None and not qs._native_state_mask:
                if is_using:
                    if QuerySet._chain is not _patched_chain:
                        return method(qs, *args, **kwargs)
                    if len(args) == 1 and not kwargs:
                        qs._db = args[0]
                    elif not args and len(kwargs) == 1 and "alias" in kwargs:
                        qs._db = kwargs["alias"]
                    else:
                        return method(qs, *args, **kwargs)
                elif is_none:
                    if args or kwargs:
                        return method(qs, *args, **kwargs)
                    qs._native_plan = qs._native_plan.with_empty()
                    qs._native_ops = _push_op(qs._native_ops, "empty", None)
                else:
                    _filter_native_inplace(qs, negate, args, kwargs)
                return qs
            return method(qs, *args, **kwargs)
        return original(self, *args, **kwargs)

    return apply


def _install_manager_methods() -> None:
    get_queryset = Manager.get_queryset
    if (
        type(get_queryset) is not FunctionType
        or get_queryset.__module__ != "django.db.models.manager"
        or get_queryset.__code__.co_qualname != "BaseManager.get_queryset"
        or hasattr(get_queryset, "__wrapped__")
    ):
        return
    for name, method in (
        ("filter", _patched_filter),
        ("exclude", _patched_exclude),
        ("get", _patched_get),
        ("none", _patched_none),
        ("create", _patched_create),
        ("using", QuerySet.using),
    ):
        original = getattr(Manager, name)
        expected = method if name == "using" else _ORIG_METHODS[name]
        if name in Manager.__dict__ or getattr(original, "__wrapped__", None) is not expected:
            continue
        replacement = _manager_query(original, get_queryset, name, method)
        _MANAGER_METHODS[name] = replacement
        setattr(Manager, name, replacement)


def _patched_filter(self: QuerySet, *args, **kwargs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["filter"](target, *args, **kwargs)
    if self._native_combinator_op is not None or self._query is not None:
        _patched_not_support_combined_queries(self, "filter")
    if type(self) is QuerySet:
        return _patched_filter_or_exclude(self, False, args, kwargs)
    return self._filter_or_exclude(False, args, kwargs)


def _patched_exclude(self: QuerySet, *args, **kwargs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["exclude"](target, *args, **kwargs)
    if self._native_combinator_op is not None or self._query is not None:
        _patched_not_support_combined_queries(self, "exclude")
    if type(self) is QuerySet:
        return _patched_filter_or_exclude(self, True, args, kwargs)
    return self._filter_or_exclude(True, args, kwargs)


def _can_group_correlated_expression(query: sql.Query, having: Any, expr: Any) -> bool:
    if len(list(having.leaves())) != 1 or any(
        ann.contains_subquery for ann in query.annotation_select.values()
    ):
        return False
    for part in expr.flatten():
        if isinstance(part, Value):
            return False
        if isinstance(part, sql.Query) and any(
            not isinstance(getattr(leaf, "rhs", None), Col) for leaf in part.where.leaves()
        ):
            return False
    return True


def _project_model_groups(source: QuerySet, qs: QuerySet) -> None:
    groups = qs._native_group_by
    if source._fields is not None or not groups or len(groups) <= len(qs._native_schema.select_refs):
        return

    required = ()
    if _has_op_kind(source._native_ops, ("filter", "filter_sticky", "combine")):
        required = _having_group_columns(source)
        if required is None:
            return
    projected = projected_model_groups(qs._native_schema, groups, qs._native_annotations, required)
    if projected != groups:
        qs._native_group_by = projected
        qs._native_plan = qs._native_plan.with_group_by_items(_group_by_items_to_rust(projected))


def _with_correlated_groups(qs: QuerySet, previous: NativeQueryPlan) -> QuerySet:
    plan = qs._native_plan
    if qs._fields is None or not qs._native_group_by:
        return qs
    if not plan.subquery_depth_outside_where():
        if previous.subquery_depth_outside_where():
            qs._native_plan = plan.with_group_by_items(_group_by_items_to_rust(qs._native_group_by))
        return qs

    if not previous.has_group_by() and plan.has_simple_group_projection():
        return qs

    query = _build_django_query_from_native(qs)
    groups = list(qs._native_group_by)
    grouped = _group_by_identity_keys(groups)

    def add_columns(columns):
        for column in columns:
            if type(column) is Col and column.alias == query.base_table:
                item = ("col", (None, column.target.column))
                if item not in grouped:
                    groups.append(item)
                    grouped.add(item)

    if isinstance(query.group_by, tuple):
        add_columns(query.group_by)
    _, having, _ = query.where.split_having_qualify()
    if having:
        columns = having.get_group_by_cols()
        add_columns(columns)
        for column in columns:
            if not column.contains_subquery:
                continue
            if all(
                c.alias == query.base_table and ("col", (None, c.target.column)) in grouped
                for c in query._gen_cols([column], include_external=True)
            ):
                continue
            if not _can_group_correlated_expression(query, having, column):
                _materialize_django_query(qs, "has_annotations_or_expressions")
                return qs
    qs._native_group_by = tuple(groups)
    for name, ann in query.annotation_select.items():
        if ("expr", name) not in grouped and isinstance(ann, (Subquery, sql.Query)):
            add_columns(ann.get_group_by_cols())
    qs._native_plan = plan.with_group_by_items(_group_by_items_to_rust(groups))
    return qs


def _can_group_sliced_composite(qs: QuerySet, schema: ModelNativeSchema, plan: NativeQueryPlan) -> bool:
    """Django groups a packed key by its first position in sliced count subqueries."""
    if plan.is_distinct() or not qs._native_order_explicit:
        return False
    names = set()
    for term in _ordering_terms(qs._native_ops):
        if isinstance(term, str):
            names.add(term.removeprefix("-"))
        elif type(term) is F:
            names.add(term.name)
        elif isinstance(term, models.OrderBy) and type(term.expression) is F:
            names.add(term.expression.name)
    return all(key.attname in names for key in schema.pk_specs[1:])


def _apply_native_annotate(
    self: QuerySet,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    select: bool,
    fallback_to_django: bool = True,
) -> QuerySet | None:
    orig_name = "annotate" if select else "alias"
    if self._native_combinator_op is not None:
        check_not_supported_on_combinator(self, orig_name)
    plan: NativeQueryPlan | None = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _apply_native_annotate(
                recovered,
                args,
                kwargs,
                select=select,
                fallback_to_django=fallback_to_django,
            )
        if not fallback_to_django:
            return None
        return _ORIG_METHODS[orig_name](self, *args, **kwargs)

    args, kwargs = materialize_annotate_args_kwargs(args, kwargs)

    def _fallback(reason: str) -> QuerySet | None:
        if not fallback_to_django:
            return None
        clone = self._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS[orig_name](clone, *args, **kwargs)

    if not args and not kwargs:
        return _clone_native_queryset(self, plan, self._native_ops)

    restrict_annotations = plan.has_qualify() or (
        schema.is_composite_pk and plan.is_sliced() and not _can_group_sliced_composite(self, schema, plan)
    )
    if restrict_annotations and (self._native_has_agg_annotations or plan.has_group_by()):
        return _fallback("has_annotations_or_expressions")

    for val in (*args, *kwargs.values()):
        if not isinstance(val, (BaseExpression, Combinable, FilteredRelation, Q)):
            return _fallback("has_annotations_or_expressions")

    incoming: dict[str, Any] = {}
    for arg in args:
        try:
            alias = arg.default_alias
        except (AttributeError, TypeError):
            return _fallback("has_annotations_or_expressions")
        if alias in kwargs or alias in incoming:
            return _fallback("has_annotations_or_expressions")
        incoming[alias] = arg
    incoming.update(kwargs)

    if self._fields is None:
        fields = self.model._meta.get_fields()
        cached = schema.__dict__.get("_annotation_field_names")
        if cached is None or cached[0] is not fields:
            conflict_names = frozenset(
                chain.from_iterable(
                    ((f.name, f.attname) if hasattr(f, "attname") else (f.name,))
                    for f in fields
                )
            )
            schema.__dict__["_annotation_field_names"] = (fields, conflict_names)
        else:
            conflict_names = cached[1]
    else:
        conflict_names = set(self._fields)

    for alias in incoming:
        if alias in conflict_names or not _is_safe_native_alias(alias):
            return _fallback("has_annotations_or_expressions")
        if not select and self._fields is not None and alias in self._native_select_keys:
            return _fallback("has_annotations_or_expressions")

    refresh_order = self._native_order_explicit and (
        not incoming.keys().isdisjoint(self._native_annotations)
        or (self._native_has_expr_order and select and bool(self._native_multi_valued_joins))
        or (self._native_has_expr_order and any(type(expr) is Value for expr in incoming.values()))
    )
    merged_annotations: dict[str, AnnotationMeta] = dict(self._native_annotations)
    merged_filtered_relations = dict(self._native_filtered_relations)
    required_joins: dict[str, JoinEdge] = {}
    subquery_dbs: set[str] = set()
    added_has_agg = False
    added_has_window = False
    added_fr_aliases: set[str] = set()
    defer_outer = False
    win_seq_before = get_subquery_window_seq()
    raw_sql_seq_before = get_raw_sql_seq()

    for alias, expr in incoming.items():
        if has_typed_literal(expr):
            return _fallback("has_annotations_or_expressions")
        if isinstance(expr, FilteredRelation):
            fr_meta, fr_reason = build_native_filtered_relation(
                schema,
                alias,
                expr,
                merged_filtered_relations,
                merged_annotations,
                subquery_dbs=subquery_dbs,
            )
            if fr_reason is not None or fr_meta is None:
                return _fallback(fr_reason or "has_annotations_or_expressions")
            if restrict_annotations and fr_meta.has_multi_valued:
                return _fallback("has_annotations_or_expressions")
            merged_filtered_relations[alias] = fr_meta
            added_fr_aliases.add(alias)
            continue

        if defer_outer:
            continue
        if (
            select
            and type(expr) is F
            and expr.name == alias
            and alias in merged_annotations
            and not merged_annotations[alias].selected
        ):
            existing_ann = merged_annotations[alias]
            if restrict_annotations and (
                existing_ann.is_agg
                or (
                    existing_ann.scalar is not None
                    and (
                        existing_ann.scalar.contains_agg
                        or existing_ann.scalar.contains_window
                    )
                )
            ):
                return _fallback("has_annotations_or_expressions")
            merged_annotations[alias] = replace(existing_ann, selected=True)
            if existing_ann.is_agg:
                added_has_agg = True
            if existing_ann.scalar is not None and existing_ann.scalar.contains_window:
                added_has_window = True
            continue

        is_agg = type(expr) in SUPPORTED_AGG_TYPES
        if is_agg:
            if restrict_annotations:
                return _fallback("has_annotations_or_expressions")
            agg_meta, reason = build_native_agg(
                schema,
                alias,
                expr,
                merged_annotations,
                required_joins,
                allow_multi_valued=True,
                subquery_dbs=subquery_dbs,
                filtered_relations=merged_filtered_relations,
            )
            if reason is not None or agg_meta is None:
                if reason == "has_outer_ref" or _has_deferred_outer_annotations(self):
                    defer_outer = True
                    continue
                return _fallback(reason or "has_annotations_or_expressions")
            merged_annotations[alias] = AnnotationMeta(
                alias=alias, is_agg=True, agg=agg_meta, selected=select
            )
            added_has_agg = True
        else:
            expr_joins: dict[str, JoinEdge] = {}
            scalar_meta, reason = build_native_scalar_expr(
                schema,
                expr,
                merged_annotations,
                expr_joins,
                allow_other_col=(type(expr) is F),
                allow_empty_subquery=select,
                allow_multi_valued=True,
                subquery_dbs=subquery_dbs,
                allow_aggregates="annotation",
                filter_annotations=merged_annotations,
                filtered_relations=merged_filtered_relations,
            )
            if (
                reason is not None
                or scalar_meta is None
                or scalar_meta.value_kind == "null"
                or scalar_meta.needs_output_field
            ):
                if reason == "has_outer_ref" or _has_deferred_outer_annotations(self):
                    defer_outer = True
                    continue
                return _fallback(reason or "has_annotations_or_expressions")
            if restrict_annotations and (
                scalar_meta.contains_agg
                or (scalar_meta.contains_window and (plan.has_qualify() or plan.is_distinct()))
                or any(edge.is_multi_valued for edge in expr_joins.values())
            ):
                return _fallback("has_annotations_or_expressions")
            for jk, edge in expr_joins.items():
                if jk not in required_joins:
                    required_joins[jk] = edge
            is_expr_agg = scalar_meta.contains_agg
            merged_annotations[alias] = AnnotationMeta(
                alias=alias,
                is_agg=is_expr_agg,
                scalar=scalar_meta,
                selected=select,
                uses_joins=bool(expr_joins) or any(
                    join_key is not None for join_key, _ in scalar_meta.ungrouped_col_refs
                ),
                literal=expr if type(expr) is Value else None,
                order_source=joined_order_source(expr, merged_annotations, expr_joins),
            )
            if is_expr_agg:
                added_has_agg = True
            if scalar_meta.contains_window:
                added_has_window = True

    if defer_outer:
        if any(
            alias in self._native_annotations
            or alias in self._native_filtered_relations
            or alias in schema.fields_by_lookup_name
            for alias in incoming
        ):
            return _fallback("has_annotations_or_expressions")
        next_ops = _validated_outer_ops(self, orig_name, snapshot_query_args(args, kwargs))
        clone = _clone_native_queryset(self, plan.clone_plan(), next_ops)
        clone._native_has_outer_ref = True
        clone._native_state_mask |= _MASK_OUTER_REF | _MASK_OUTER_REF_DEFERRED
        return clone

    was_agg = bool(self._native_has_agg_annotations)
    next_has_agg = was_agg or added_has_agg
    if next_has_agg and any(
        ann.scalar is not None and ann.scalar.is_empty_subquery
        for ann in merged_annotations.values()
    ):
        return _fallback("has_annotations_or_expressions")
    existing_mv: frozenset[str] = self._native_multi_valued_joins
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, required_joins, existing_mv
    )
    next_plan = plan_with_joins

    new_select_keys = self._native_select_keys
    new_select_items = self._native_select_items
    next_group_by: tuple[tuple[str, Any], ...] = self._native_group_by

    if self._fields is not None:
        keys_list = list(self._native_select_keys)
        items_list = list(self._native_select_items)
        packs_list = list(self._native_tuple_packs) if self._native_tuple_packs is not None else None
        if select:
            for alias in incoming:
                if alias in added_fr_aliases:
                    continue
                ann = merged_annotations[alias]
                new_item = (
                    ("agg", ann.agg)
                    if (ann.is_agg and ann.agg is not None)
                    else ("expr", (alias, ann.scalar))
                )
                if alias in keys_list:
                    previous = self._native_annotations.get(alias)
                    if self._iterable_class is ValuesIterable or (
                        previous is not None and previous.selected
                    ):
                        if keys_list.count(alias) > 1:
                            return _fallback("has_annotations_or_expressions")
                        idx = keys_list.index(alias)
                        if packs_list is not None:
                            new_sql_idx = len(items_list)
                            items_list.append(new_item)
                            packs_list[idx] = (alias, new_sql_idx)
                        else:
                            items_list[idx] = new_item
                    elif self._iterable_class is NamedValuesListIterable:
                        return _fallback("has_annotations_or_expressions")
                    else:
                        keys_list.append(alias)
                        new_sql_idx = len(items_list)
                        items_list.append(new_item)
                        if packs_list is not None:
                            packs_list.append((alias, new_sql_idx))
                else:
                    keys_list.append(alias)
                    new_sql_idx = len(items_list)
                    items_list.append(new_item)
                    if packs_list is not None:
                        packs_list.append((alias, new_sql_idx))

        if was_agg and added_has_window:
            return _fallback("has_annotations_or_expressions")
        if added_has_agg:
            group_terms: list[tuple[str, Any]] = []
            seen_cols: set[tuple[str | None, str]] = set()
            seen_expr_aliases: set[str] = set()
            agg_expr_metas: list[Any] = []
            for kind, payload in items_list:
                if kind == "col":
                    if payload not in seen_cols:
                        seen_cols.add(payload)
                        group_terms.append(("col", payload))
                elif kind == "expr":
                    expr_alias, expr_meta = payload
                    if expr_meta.contains_agg:
                        agg_expr_metas.append(expr_meta)
                    else:
                        if expr_meta.contains_window:
                            return _fallback("has_annotations_or_expressions")
                        if expr_meta.is_literal or expr_meta.is_uncorrelated_subquery:
                            continue
                        if expr_alias not in seen_expr_aliases:
                            seen_expr_aliases.add(expr_alias)
                            group_terms.append(("expr", (expr_alias, expr_meta)))
            for expr_meta in agg_expr_metas:
                for u_ref in expr_meta.ungrouped_col_refs:
                    if u_ref not in seen_cols:
                        if seen_expr_aliases:
                            return _fallback("has_annotations_or_expressions")
                        seen_cols.add(u_ref)
                        group_terms.append(("col", u_ref))
            if not group_terms:
                return _fallback("ungrouped_aggregate")
            if (
                was_agg
                and not select
                and _group_by_identity_keys(group_terms) != _group_by_identity_keys(next_group_by)
            ):
                return _fallback("has_annotations_or_expressions")
            if (
                was_agg
                and _has_op_kind(self._native_ops, ("filter", "filter_sticky", "combine"))
                and any(k == "col" and p not in seen_cols for k, p in next_group_by)
            ):
                columns = _having_group_columns(self)
                if columns is None:
                    return _fallback("has_annotations_or_expressions")
                for ref in columns:
                    if ref not in seen_cols:
                        seen_cols.add(ref)
                        group_terms.append(("col", ref))
            if all(k == "col" for k, _ in group_terms):
                next_plan = next_plan.with_group_by([p for _, p in group_terms])
            else:
                next_plan = next_plan.with_group_by_items(_group_by_items_to_rust(group_terms))
                if not next_plan.has_group_by():
                    return _fallback("ungrouped_aggregate")
            if self._native_has_expr_order and next_plan.has_ungrouped_ordering_expression():
                return _fallback("grouped_expression_ordering")
            next_group_by = tuple(group_terms)

        new_select_keys = tuple(keys_list)
        new_select_items = tuple(items_list)
        next_plan = next_plan.with_select_items(_to_rust_select_items(new_select_items))
    elif next_has_agg:
        def _scalar_has_subquery(expr_obj: Any) -> bool:
            return (
                NativeQueryPlan(schema.native_schema)
                .with_select_items([("expr", ("_s", expr_obj))])
                .has_subquery()
            )

        if any(
            ann.selected
            and (
                (not ann.is_agg and ann.scalar is None)
                or (
                    ann.scalar is not None
                    and (
                        ann.scalar.contains_window
                        or (ann.uses_joins and _scalar_has_subquery(ann.scalar.native_expr))
                    )
                )
            )
            for ann in merged_annotations.values()
        ):
            return _fallback("has_annotations_or_expressions")
        model_group_terms: list[tuple[str, Any]] = [("col", ref) for ref in schema.select_refs]
        seen_model_group_cols = set(schema.select_refs)
        model_items: list[tuple[str, Any]] = [("col", ref) for ref in schema.select_refs]
        for alias, ann in merged_annotations.items():
            if ann.scalar is not None:
                if ann.is_agg:
                    for u_ref in ann.scalar.ungrouped_col_refs:
                        if u_ref not in seen_model_group_cols:
                            seen_model_group_cols.add(u_ref)
                            model_group_terms.append(("col", u_ref))
                elif ann.selected and not ann.scalar.is_literal:
                    if ann.scalar.col_ref is not None:
                        if ann.scalar.col_ref not in seen_model_group_cols:
                            seen_model_group_cols.add(ann.scalar.col_ref)
                            model_group_terms.append(("col", ann.scalar.col_ref))
                    else:
                        model_group_terms.append(("expr", (alias, ann.scalar)))
            if not ann.selected:
                continue
            if ann.agg is not None:
                model_items.append(("agg", ann.agg))
            elif ann.scalar is not None:
                model_items.append(("expr", (alias, ann.scalar)))
        if all(k == "col" for k, _ in model_group_terms):
            next_plan = next_plan.with_group_by([p for _, p in model_group_terms])
        else:
            next_plan = next_plan.with_group_by_items(_group_by_items_to_rust(model_group_terms))
        next_plan = next_plan.with_select_items(_to_rust_select_items(tuple(model_items)))
        next_group_by = tuple(model_group_terms)

    next_ops = _push_op(self._native_ops, orig_name, snapshot_query_args(args, kwargs))
    clone = _clone_native_queryset(self, next_plan, next_ops)
    next_mask = clone._native_state_mask
    if merged_joins:
        clone._native_joins = merged_joins
        next_mask |= _MASK_JOINS
    if merged_filtered_relations:
        clone._native_filtered_relations = merged_filtered_relations
        next_mask |= _MASK_FILTERED_RELS
    clone._native_multi_valued_joins = merged_mv
    if merged_annotations:
        clone._native_annotations = merged_annotations
        next_mask |= _MASK_ANNOTATIONS
    if added_has_window or get_subquery_window_seq() != win_seq_before:
        next_mask |= _MASK_HAS_WINDOW
    if next_mask:
        clone._native_state_mask = next_mask
    clone._native_has_agg_annotations = next_has_agg
    clone._native_group_by = next_group_by
    clone._native_select_keys = new_select_keys
    clone._native_select_items = new_select_items
    if self._fields is not None and self._native_tuple_packs is not None:
        clone._native_tuple_packs = tuple(packs_list) if packs_list is not None else None
    if subquery_dbs:
        clone._native_subquery_dbs = self._native_subquery_dbs | frozenset(subquery_dbs)
    new_ann_raw_sqls = get_raw_sqls_since(raw_sql_seq_before)
    if new_ann_raw_sqls:
        clone._native_raw_sqls = self._native_raw_sqls + new_ann_raw_sqls
    if clone._native_distinct_fields and not incoming.keys().isdisjoint(clone._native_distinct_fields):
        _refresh_distinct_annotations(clone)
        if clone._native_plan is None:
            return clone
    if refresh_order:
        clone = _project_ordering(clone)
        if clone._native_plan is None:
            return clone
    return _with_correlated_groups(clone, plan)


def _patched_annotate(self: QuerySet, *args, **kwargs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["annotate"](target, *args, **kwargs)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        clone = _ORIG_METHODS["annotate"](self, *args, **kwargs)
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return clone
    return _apply_native_annotate(self, args, kwargs, select=True)


def _patched_alias(self: QuerySet, *args, **kwargs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["alias"](target, *args, **kwargs)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        clone = _ORIG_METHODS["alias"](self, *args, **kwargs)
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return clone
    return _apply_native_annotate(self, args, kwargs, select=False)


_SIMPLE_AGG_CACHE_MAX = 256


def _execute_native_aggregate(
    self: QuerySet,
    conn: Any,
    plan: NativeQueryPlan,
    required_joins: dict[str, JoinEdge],
    agg_metas: list[AggregateItemMeta],
) -> dict[str, Any]:
    exec_plan, _, _ = _attach_joins_to_plan(plan, self._native_joins, required_joins)
    function_flags = exec_plan.function_flags(False, False)
    for m in agg_metas:
        if m.kind == "agg" and m.native_agg is not None:
            function_flags |= m.native_agg.function_flags()
        elif m.native_expr is not None:
            function_flags |= m.native_expr.function_flags()
    rewrite_legacy_u4 = bool(function_flags and validate_function_features(function_flags, conn))
    if rewrite_legacy_u4:
        exec_plan = exec_plan.with_pg_legacy_uuid4()
    elide_empty = all(m.elidable for m in agg_metas)
    rust_items: list[tuple[str, Any]] = [
        (
            "agg",
            m.native_agg.with_pg_legacy_uuid4() if rewrite_legacy_u4 else m.native_agg,
        )
        if m.kind == "agg"
        else (
            "expr",
            (
                m.alias,
                m.native_expr.with_pg_legacy_uuid4() if rewrite_legacy_u4 else m.native_expr,
            ),
        )
        for m in agg_metas
    ]
    if elide_empty and exec_plan.is_known_empty(aggregate=True):
        if conn.vendor == "sqlite":
            exec_plan.validate_sqlite_aggregate_items(rust_items)
        record_native_execution(empty_short_circuit=True)
        return {m.alias: m.empty_default for m in agg_metas}

    use_cursor = function_flags & FUNCTION_RAW_SQL
    if not use_cursor:
        wire_ok, wire_result = try_execute_wire_plan_aggregate(
            conn, exec_plan, rust_items, agg_metas, elide_empty
        )
        if wire_ok and wire_result is not None:
            record_native_execution()
            return wire_result

    is_empty, sql_str, params = exec_plan.compile_aggregate_items(
        conn.vendor, rust_items, elide_empty
    )
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return {m.alias: m.empty_default for m in agg_metas}

    if not use_cursor:
        wire_ok, wire_result = try_execute_wire_aggregate(conn, sql_str, params, agg_metas)
        if wire_ok and wire_result is not None:
            record_native_execution()
            return wire_result

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    is_sqlite = conn.vendor == "sqlite"
    result: dict[str, Any] = {}
    if row is None:
        for m in agg_metas:
            result[m.alias] = m.empty_default
    else:
        for idx, m in enumerate(agg_metas):
            result[m.alias] = coerce_output_value(row[idx], m.coerce_kind, is_sqlite, conn=conn)

    record_native_execution()
    return result


def _execute_fast_native_aggregate(
    conn: Any,
    exec_plan: NativeQueryPlan,
    rust_items: list[tuple[str, Any]],
    aliases: tuple[str, ...],
    coerce_value_pairs: tuple[tuple[str, str], ...],
    empty_defaults: tuple[Any, ...],
    elide_empty: bool,
) -> dict[str, Any]:
    flags = exec_plan.function_flags(False, False)
    if flags and validate_function_features(flags, conn):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
    if elide_empty and exec_plan.is_known_empty(aggregate=True):
        if conn.vendor == "sqlite":
            exec_plan.validate_sqlite_aggregate_items(rust_items)
        record_native_execution(empty_short_circuit=True)
        return dict(zip(aliases, empty_defaults))

    raw_meta = (aliases, coerce_value_pairs, empty_defaults)
    wire_ok, wire_result = try_execute_wire_plan_aggregate(
        conn, exec_plan, rust_items, raw_meta, elide_empty
    )
    if wire_ok and wire_result is not None:
        record_native_execution()
        return wire_result

    is_empty, sql_str, params = exec_plan.compile_aggregate_items(
        conn.vendor, rust_items, elide_empty
    )
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return dict(zip(aliases, empty_defaults))

    wire_ok, wire_result = try_execute_wire_aggregate(
        conn, sql_str, params, raw_meta
    )
    if wire_ok and wire_result is not None:
        record_native_execution()
        return wire_result

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    is_sqlite = conn.vendor == "sqlite"
    if row is None:
        result = dict(zip(aliases, empty_defaults))
    else:
        result = {
            aliases[idx]: coerce_output_value(
                row[idx], coerce_value_pairs[idx][0], is_sqlite, conn=conn
            )
            for idx in range(len(aliases))
        }

    record_native_execution()
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return result


def _patched_aggregate(self: QuerySet, *args, **kwargs) -> dict[str, Any]:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["aggregate"](self, *args, **kwargs)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["aggregate"](target, *args, **kwargs)

    fallback_args = [args, kwargs]
    try:
        return _patched_aggregate_impl(self, args, kwargs, fallback_args)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("aggregate", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["aggregate"](
                stock_qs, *fallback_args[0], **fallback_args[1]
            )
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _references_aggregate(name: str, aliases: set[str]) -> bool:
    if name in aliases:
        return True
    return "__" in name and any(name.startswith(alias + "__") for alias in aliases)


def _aggregate_alias_conflict(
    annotations: dict[str, AnnotationMeta],
    items: dict[str, Any],
) -> bool:
    if not annotations and len(items) <= 1:
        return False

    shadowed = annotations.keys() & items.keys()
    for alias, expr in items.items():
        if shadowed:
            if not isinstance(expr, BaseExpression):
                return True
            for node in expr.flatten():
                if type(node) is F and _references_aggregate(node.name, shadowed):
                    return True
                if isinstance(node, Q) and any(
                    isinstance(child, tuple) and _references_aggregate(child[0], shadowed)
                    for child in node.children
                ):
                    return True
        shadowed.add(alias)
    return False


def _resolve_empty_aggregate_filters(items: list[AggregateItemMeta], conn: Any) -> None:
    """Fold numeric expressions while preserving typed results on empty querysets."""
    postgres = conn.vendor == "postgresql"
    pending = []
    live = False
    for index, item in enumerate(items):
        if item.native_expr is None:
            continue
        active, empty, folded = item.native_expr.fold_empty_aggregates(postgres)
        live |= active
        if item.value_kind not in COMPARABLE_NUMERIC_KINDS:
            continue
        if empty:
            folded = NativeExpr.lit(item.empty_default if item.elidable else 0)
        if folded is not None:
            pending.append((index, folded))

    if not pending:
        return
    live = live or any(
        m.native_agg is not None and m.native_agg.has_live_aggregate(postgres) for m in items
    )
    for index, value in pending:
        item = items[index]
        expr = item.native_expr
        if not live:
            count = NativeAgg.make("_rows", "count_star")
            if item.elidable or expr.function_flags() & FUNCTION_RAW_SQL:
                expr = NativeExpr.lit(item.empty_default)
            value = NativeExpr.case_when([(NativeFilter.agg_cmp(count, "gt", 0), value)], expr)
        items[index] = replace(item, native_expr=value)


def _aggregate_needs_join_guards(qs: QuerySet) -> bool:
    return not _shadow.use_stock_for_single_read() and (
        has_native_join_filter(qs) or _ensure_native_combinator_plan(qs) is not None
    )


def _needs_projected_totals(query: sql.Query) -> bool:
    if query.group_by is not None and not query.distinct:
        return bool(
            query.order_by or query.extra_order_by or default_ordering_may_join(query)
            or (not query.select and not query.default_cols)
        )
    return bool(
        not query.distinct_fields
        and (not query.is_sliced or query.distinct)
        and (
            query.order_by or query.extra_order_by or has_set_returning_rows(query)
            or (not query.distinct and default_ordering_may_join(query))
        )
    )


def _needs_model_membership(query: sql.Query) -> bool:
    return (
        query.default_cols and not query.combinator and not query.distinct_fields
        and (query.is_sliced or query.distinct or query.group_by is True or query.where.contains_over_clause)
    )


def _has_multi_valued_columns(query: sql.Query, expressions) -> bool:
    for column in query._gen_cols(expressions, resolve_refs=False):
        join = query.alias_map.get(column.alias)
        while field := getattr(join, "join_field", None):
            if field.one_to_many or field.many_to_many:
                return True
            join = query.alias_map.get(join.parent_alias)
    return False


def _needs_parent_keys(
    query: sql.Query, rows: sql.Query, aggregates: dict[str, Any], using: str,
) -> bool:
    if any(expr.get_refs() for expr in aggregates.values()):
        return False
    if not _has_multi_valued_columns(query, aggregates.values()):
        return False
    if not rows.distinct and rows.group_by is None and _has_multi_valued_columns(rows, [rows.where]):
        return False
    keys = list(ordering_group_columns(rows, using))
    for expr in rows.annotation_select.values():
        keys.extend(expr.get_group_by_cols())
    return not _has_multi_valued_columns(rows, keys)


def _aggregate_members(
    query: sql.Query, rows: sql.Query, where: Any, aggregates: dict[str, Any],
) -> sql.Query:
    """Resolve the parent page before joining the rows used for a related aggregate."""
    key = rows.get_meta().pk
    rows.select_for_update = False
    rows.set_extra_mask(())
    rows.set_values([key.name])
    query.clear_limits()
    query.clear_ordering(force=True)
    query.group_by = None
    query.distinct = False
    query.where = where or query.where.__class__()
    column = key.get_col(query.get_initial_alias())
    query.add_q(Q(column.get_lookup("in")(column, rows)))
    query.default_cols = False
    query.select = ()
    query.selected = None
    query.annotations = aggregates
    query.set_extra_mask(())
    query.set_annotation_mask(aggregates)
    return query


def _aggregate_overlaps_selection(
    query: sql.Query, args: tuple[Any, ...], kwargs: dict[str, Any],
) -> bool:
    if not query.annotations and not query.selected:
        return False
    inputs = query.annotations.keys() | (query.selected or {}).keys()
    return (
        bool(args)
        or not inputs.isdisjoint(kwargs)
        or any(
            name.startswith(prefix) and name[len(prefix):].isdecimal()
            for name in inputs for prefix in ("__col", "col")
        )
    )


def _django_aggregate(qs: QuerySet, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    combined_plan = None
    if _aggregate_needs_join_guards(qs):
        combined_plan = qs._native_combinator_plan
        qs = _build_stock_queryset_for_read(qs, "has_joins_or_relations")
        qs._query = with_native_join_guards(qs._query)
    if not _shadow.use_stock_for_single_read():
        query = qs.query
        if (
            query.combinator
            or _needs_projected_totals(query)
            or _aggregate_overlaps_selection(query, args, kwargs)
            or _needs_model_membership(query)
        ):
            return _aggregate_projected_rows(qs, args, kwargs, combined_plan)
    return _ORIG_METHODS["aggregate"](qs, *args, **kwargs)


def _can_elide_aggregate(
    query: sql.Query, combined_plan: NativeCombinatorPlan | None
) -> bool:
    """Keep all arms of a nonempty set operation to preserve names and multiplicity."""
    inner = getattr(query, "inner_query", None)
    if inner is None or not inner.combinator:
        return True
    return combined_plan is not None and combined_plan.is_known_empty()


def _aggregate_projected_rows(
    qs: QuerySet,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    combined_plan: NativeCombinatorPlan | None = None,
) -> dict[str, Any]:
    from django.db.models.sql.constants import SINGLE

    if qs.query.distinct_fields:
        raise NotImplementedError("aggregate() + distinct(fields) not implemented.")
    expressions = _aggregate_expressions(qs, args, kwargs)
    if not expressions:
        return {}
    using = qs.db
    query = _aggregate_query(qs.query.chain(), expressions, using)
    if qs.query.combinator:
        _bind_combined_columns(query, using)
    columns = query.annotation_select
    defaults = {name: expr.empty_result_set_value for name, expr in columns.items()}
    elide_empty = _can_elide_aggregate(query, combined_plan) and all(
        value is not NotImplemented for value in defaults.values()
    )
    compiler = query.get_compiler(using, elide_empty=elide_empty)
    result = compiler.execute_sql(SINGLE)
    if result is None:
        return defaults
    converters = compiler.get_converters(columns.values())
    rows = compiler.apply_converters((result,), converters)
    if compiler.has_composite_fields(columns.values()):
        rows = compiler.composite_fields_to_tuples(rows, columns.values())
    return dict(zip(columns, next(rows)))


def _patched_aggregate_impl(
    self: QuerySet,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    fallback_args: list[Any],
) -> dict[str, Any]:
    db_alias = _resolve_qs_db(self)
    ok, reason, conn = _can_execute_plan(self, db_alias=db_alias)
    if not ok:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_aggregate_impl(recovered, args, kwargs, fallback_args)
        record_fallback_execution(reason or "direct_query_access")
        return _django_aggregate(self, args, kwargs)

    plan: NativeQueryPlan = self._native_plan
    schema: ModelNativeSchema = self._native_schema
    all_annotations: dict[str, AnnotationMeta] = self._native_annotations

    if (
        plan.is_sliced()
        or plan.is_distinct()
        or plan.has_group_by()
        or plan.has_qualify()
        or self._native_has_agg_annotations
        or (
            all_annotations
            and any(
                ann.scalar is not None and ann.scalar.contains_window
                for ann in all_annotations.values()
            )
        )
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return _django_aggregate(self, args, kwargs)

    if not args and not kwargs:
        record_native_execution(empty_short_circuit=True)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return {}

    validate_deferred_fields(self)
    if self._native_order_joins or schema.has_multi_valued_default_ordering:
        plan = with_multi_valued_ordering_joins(self, plan)
    filtered_relations = self._native_filtered_relations
    if (
        not _shadow._SHADOW_ENABLED
        and not all_annotations
        and not filtered_relations
    ):
        rust_meta = schema.__dict__.get("_rust_schema_meta")
        if rust_meta is None:
            rust_meta = get_rust_schema_meta(schema)
        for _ in range(2):
            fast_agg = rust_meta.compile_agg_items_fast(
                plan, args, kwargs, _FAST_AGG_TYPES, _FAST_FILTER_TYPES
            )
            if fast_agg is not None or not rust_meta.is_stale():
                break
            rust_meta = get_rust_schema_meta(schema)
        if fast_agg is not None:
            (
                updated_plan,
                rust_items,
                aliases,
                coerce_value_pairs,
                empty_defaults,
                elide_empty,
                sub_dbs,
            ) = fast_agg
            if sub_dbs is not None and any(sdb != db_alias for sdb in sub_dbs):
                record_fallback_execution("cross_db_subquery")
                return _django_aggregate(self, args, kwargs)
            exec_plan = plan if updated_plan is None else updated_plan
            if _FAIL_OPEN_ENABLED and (
                not _can_repeat_query_sql(self) or any(
                    (value if kind == "agg" else value[1]).function_flags() & FUNCTION_RAW_SQL
                    for kind, value in rust_items
                )
            ):
                with _stock_read(self) as stock_qs:
                    return _ORIG_METHODS["aggregate"](stock_qs, *args, **kwargs)
            fast_agg_res = _execute_fast_native_aggregate(
                conn,
                exec_plan,
                rust_items,
                aliases,
                coerce_value_pairs,
                empty_defaults,
                elide_empty,
            )
            if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                _on_native_read_success()
            return fast_agg_res

    fast_simple_kwargs = False
    if not args and kwargs:
        fast_simple_kwargs = True
        for val in kwargs.values():
            if (
                type(val) not in SUPPORTED_AGG_TYPES
                or getattr(val, "filter", None) is not None
                or not (src := getattr(val, "source_expressions", None))
                or len(src) != 1
                or type(src[0]) not in (F, Star)
            ):
                fast_simple_kwargs = False
                break

    if fast_simple_kwargs:
        agg_kwargs: dict[str, Any] = kwargs
    else:
        args, kwargs = materialize_annotate_args_kwargs(args, kwargs)
        fallback_args[0] = args
        fallback_args[1] = kwargs

        for val in (*args, *kwargs.values()):
            if not isinstance(val, (BaseExpression, Combinable)):
                record_fallback_execution("has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)

        agg_kwargs = dict(kwargs)
        for arg in args:
            try:
                alias = arg.default_alias
            except (AttributeError, TypeError):
                record_fallback_execution("has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
            agg_kwargs[alias] = arg

    if _aggregate_alias_conflict(all_annotations, agg_kwargs) or (
        plan.is_known_empty(aggregate=True) and any(map(has_typed_literal, agg_kwargs.values()))
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return _django_aggregate(self, args, kwargs)

    if all_annotations:
        annotations: dict[str, AnnotationMeta] = {
            k: v for k, v in all_annotations.items() if v.selected
        }
        subquery_ann_aliases: set[str] = set()
        for ann_alias, ann_meta in annotations.items():
            if (
                ann_meta.scalar is not None
                and NativeQueryPlan(schema.native_schema)
                .with_select_items([("expr", ("_s", ann_meta.scalar.native_expr))])
                .has_subquery()
            ):
                subquery_ann_aliases.add(ann_alias)
        if subquery_ann_aliases:
            def _refs_subquery_ann(node: Any) -> bool:
                if type(node) is F:
                    return node.name in subquery_ann_aliases
                if type(node) in SUPPORTED_AGG_TYPES:
                    for sub in getattr(node, "source_expressions", ()) or ():
                        if sub is not None and _refs_subquery_ann(sub):
                            return True
                    return False
                src_list = getattr(node, "get_source_expressions", None)
                if callable(src_list):
                    for sub in src_list():
                        if sub is not None and _refs_subquery_ann(sub):
                            return True
                return False

            if any(_refs_subquery_ann(expr) for expr in agg_kwargs.values()):
                record_fallback_execution("has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
    else:
        annotations = _EMPTY_DICT

    use_simple_cache = not all_annotations and not filtered_relations
    simple_cache: dict[tuple[type, str, str, bool], AggregateItemMeta] | None = (
        schema.__dict__.get("_simple_agg_cache") if use_simple_cache else None
    )

    required_joins: dict[str, JoinEdge] = {}
    agg_subquery_dbs: set[str] = set()
    agg_metas: list[AggregateItemMeta] = []
    for alias, expr in agg_kwargs.items():
        expr_type = type(expr)
        if expr_type in SUPPORTED_AGG_TYPES:
            cache_key: tuple[type, str, str, bool] | None = None
            if (
                use_simple_cache
                and getattr(expr, "filter", None) is None
                and getattr(expr, "default", None) is None
                and getattr(expr, "order_by", None) is None
                and not getattr(expr, "extra", None)
                and _get_explicit_output_field(expr) is None
            ):
                src_exprs = getattr(expr, "source_expressions", None)
                if src_exprs and len(src_exprs) == 1:
                    src0 = src_exprs[0]
                    src0_type = type(src0)
                    if src0_type is F and "__" not in src0.name and src0.name in schema.fields_by_lookup_name:
                        cache_key = (
                            expr_type,
                            src0.name,
                            alias,
                            bool(getattr(expr, "distinct", False)),
                        )
                    elif src0_type is Star:
                        cache_key = (
                            expr_type,
                            "*",
                            alias,
                            bool(getattr(expr, "distinct", False)),
                        )
            if cache_key is not None and simple_cache is not None:
                cached_item = simple_cache.get(cache_key)
                if cached_item is not None:
                    agg_metas.append(cached_item)
                    continue
            if not _is_safe_native_alias(alias):
                record_fallback_execution("has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
            prev_joins_len = len(required_joins)
            prev_subq_len = len(agg_subquery_dbs)
            agg_meta, agg_reason = build_native_agg(
                schema,
                alias,
                expr,
                annotations,
                required_joins,
                allow_multi_valued=True,
                filter_annotations=all_annotations,
                subquery_dbs=agg_subquery_dbs,
                filtered_relations=filtered_relations,
            )
            if agg_reason is not None or agg_meta is None:
                record_fallback_execution(agg_reason or "has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
            item_meta = AggregateItemMeta(
                alias=agg_meta.alias,
                kind="agg",
                native_agg=agg_meta.native_agg,
                native_expr=None,
                coerce_kind=agg_meta.coerce_kind,
                empty_default=agg_meta.empty_default,
                nullable=agg_meta.nullable,
                value_kind=agg_meta.value_kind,
                elidable=True,
                pg_only=agg_meta.pg_only,
                requires_distinct_multi_arg=agg_meta.requires_distinct_multi_arg,
                bit_agg_name=agg_meta.bit_agg_name,
                bit_agg_has_default=agg_meta.bit_agg_has_default,
            )
            if (
                cache_key is not None
                and len(required_joins) == prev_joins_len
                and len(agg_subquery_dbs) == prev_subq_len
            ):
                if simple_cache is None:
                    simple_cache = {}
                    schema.__dict__["_simple_agg_cache"] = simple_cache
                elif len(simple_cache) >= _SIMPLE_AGG_CACHE_MAX:
                    simple_cache.clear()
                simple_cache[cache_key] = item_meta
            agg_metas.append(item_meta)
        else:
            if not _is_safe_native_alias(alias):
                record_fallback_execution("has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
            scalar_meta, agg_reason = build_native_scalar_expr(
                schema,
                expr,
                annotations,
                required_joins,
                allow_multi_valued=False,
                subquery_dbs=agg_subquery_dbs,
                allow_aggregates="terminal",
                filter_annotations=all_annotations,
                filtered_relations=filtered_relations,
            )
            if (
                agg_reason is not None
                or scalar_meta is None
                or not scalar_meta.contains_agg
                or scalar_meta.contains_window
                or scalar_meta.ungrouped_col_refs
                or scalar_meta.value_kind in ("other", "null")
            ):
                record_fallback_execution(agg_reason or "has_annotations_or_expressions")
                return _django_aggregate(self, args, kwargs)
            empty_val = expr_empty_result_set_value(expr)
            elidable = empty_val is not NotImplemented
            if scalar_meta.coerce_kind is not None:
                eff_coerce = scalar_meta.coerce_kind
            elif scalar_meta.value_kind == "float":
                eff_coerce = "float"
            elif scalar_meta.value_kind == "bool":
                eff_coerce = "bool_sqlite"
            elif scalar_meta.value_kind == "json":
                eff_coerce = "json_key"
            elif scalar_meta.value_kind in RICH_VALUE_KINDS:
                eff_coerce = scalar_meta.value_kind
            else:
                eff_coerce = "none"
            agg_metas.append(
                AggregateItemMeta(
                    alias=alias,
                    kind="expr",
                    native_agg=None,
                    native_expr=scalar_meta.native_expr,
                    coerce_kind=eff_coerce,
                    empty_default=empty_val if elidable else None,
                    nullable=scalar_meta.nullable,
                    value_kind=scalar_meta.value_kind,
                    elidable=elidable,
                )
            )

    _resolve_empty_aggregate_filters(agg_metas, conn)
    for m in agg_metas:
        if m.bit_agg_name is not None:
            validate_bit_agg_features(m.bit_agg_name, m.bit_agg_has_default, conn)

    if any(
        (m.pg_only and conn.vendor != "postgresql")
        or (
            m.requires_distinct_multi_arg
            and not conn.features.supports_aggregate_distinct_multiple_argument
        )
        for m in agg_metas
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return _django_aggregate(self, args, kwargs)

    if agg_subquery_dbs and any(sdb != db_alias for sdb in agg_subquery_dbs):
        record_fallback_execution("cross_db_subquery")
        return _django_aggregate(self, args, kwargs)

    if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
        action = _read_action(self, agg_metas)
        if action == "stock_only":
            with _stock_read(self) as stock_qs:
                return _ORIG_METHODS["aggregate"](stock_qs, *args, **kwargs)
        if isinstance(action, _shadow._ShadowConfig):
            stock_qs = self._clone()
            native_res: Any = None
            native_err: BaseException | None = None
            stock_res: Any = None
            stock_err: BaseException | None = None
            with _shadow.enter_shadow_context():
                t0 = time.perf_counter_ns()
                try:
                    with _shadow.isolate_native_read(db_alias):
                        native_res = _execute_native_aggregate(
                            self, conn, plan, required_joins, agg_metas
                        )
                except Exception as exc:
                    native_err = exc
                native_us = (time.perf_counter_ns() - t0) / 1000.0
                with _shadow.force_stock_context():
                    s0 = time.perf_counter_ns()
                    try:
                        if stock_qs._query is None:
                            _materialize_django_query(stock_qs, "shadow_check")
                        stock_res = _ORIG_METHODS["aggregate"](stock_qs, *args, **kwargs)
                    except Exception as exc:
                        stock_err = exc
                    stock_us = (time.perf_counter_ns() - s0) / 1000.0
            chosen, _ = _shadow.record_and_select_result(
                cfg=action,
                operation="aggregate",
                model_label=self.model._meta.label,
                stock_result=stock_res,
                stock_error=stock_err,
                native_result=native_res,
                native_error=native_err,
                stock_us=stock_us,
                native_us=native_us,
            )
            return chosen

    res = _execute_native_aggregate(self, conn, plan, required_joins, agg_metas)
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return res


def _aggregate_subquery_plan(
    qs: QuerySet,
    plan: NativeQueryPlan,
    aggregates: list[AggregateItemMeta],
) -> NativeQueryPlan | None:
    schema = qs._native_schema
    if schema.is_mti:
        return None
    if qs._fields is None and plan.has_group_by() and not schema.model._meta.concrete_model._meta.managed:
        return None
    if schema.is_composite_pk and (plan.has_group_by() or plan.has_qualify()):
        return None
    if qs._fields is None and plan.is_distinct() and qs._native_deferred[0]:
        return None
    aliases = {meta.alias for meta in aggregates}
    replaced = aliases.intersection(qs._native_annotations)
    if replaced:
        if not plan.is_distinct() and any(
            kind == "expr" and payload[0] in replaced
            for kind, payload in qs._native_group_by
        ):
            return None
        if plan.is_sliced() or (_DJANGO_61 and plan.has_group_by() and qs._fields):
            if any(
                not isinstance(field, str)
                or _references_aggregate(field.removeprefix("-"), replaced)
                for field in _ordering_terms(qs._native_ops)
            ):
                return None
    if qs._fields is None:
        items = [("col", ref) for ref in schema.select_refs]
        for name, ann in qs._native_annotations.items():
            if ann.selected and name not in replaced:
                if ann.agg is not None:
                    items.append(("agg", ann.agg))
                else:
                    items.append(("expr", (name, ann.scalar)))
    elif schema.is_composite_pk and qs._native_tuple_packs is not None:
        if qs._native_select_keys != ("pk",) or "pk" in aliases:
            return None
        items = list(qs._native_select_items)
    else:
        if len(qs._native_select_keys) != len(qs._native_select_items):
            return None
        items = list(qs._native_select_items)

    names = set()
    for kind, payload in items:
        if kind == "col":
            if payload[0] is not None:
                return None
            name = payload[1]
        else:
            name = payload.alias if kind == "agg" else payload[0]
        if name in names:
            return None
        names.add(name)

    groups = list(qs._native_group_by)
    shadowed = set()
    referenced = set()
    for meta in aggregates:
        item = meta.native_agg if meta.native_agg is not None else meta.native_expr
        columns = item.subquery_columns()
        if columns is None or not shadowed.isdisjoint(columns):
            return None
        referenced.update(columns)
        field = schema.fields_by_lookup_name.get(meta.alias)
        if field is not None:
            shadowed.add(field.column)

    if qs._fields and referenced and not plan.is_known_empty():
        if not names:
            return None
        if (
            (plan.is_sliced() or plan.has_group_by() or qs._native_has_agg_annotations)
            and not (plan.is_distinct() or plan.has_qualify())
            and names.issubset(qs._native_annotations)
            and names.isdisjoint(referenced)
        ):
            query = _build_django_query_from_native(qs)
            if not any(expr.get_group_by_cols() for expr in query.annotation_select.values()):
                return None

    for column in sorted(referenced - names):
        if column not in schema.fields_by_column:
            return None
        item = ("col", (None, column))
        items.append(item)
        if groups and item not in groups:
            groups.append(item)
    if len(groups) != len(qs._native_group_by):
        plan = plan.with_group_by_items(_group_by_items_to_rust(groups))

    plan = plan.with_select_items(_to_rust_select_items(tuple(items)))
    plan = prepare_count_plan(qs, plan)
    return plan if plan.is_sliced() or plan.is_distinct() else plan.with_order_by([])


def _aggregate_expressions(
    qs: QuerySet, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    args, kwargs = materialize_annotate_args_kwargs(args, kwargs)
    qs._validate_values_are_expressions((*args, *kwargs.values()), method_name="aggregate")
    agg_kwargs = dict(kwargs)
    for arg in args:
        try:
            alias = arg.default_alias
        except (AttributeError, TypeError):
            raise TypeError("Complex aggregates require an alias")
        agg_kwargs[alias] = arg
    return agg_kwargs


def _compiled_async_aggregate(qs: QuerySet, expressions: dict[str, Any]) -> sql.Query | None:
    from django.db.models import functions
    from django.db.models.aggregates import AggregateOrderBy
    from django.db.models.expressions import CombinedExpression, OrderBy, RawSQL

    from stochelo.bridge import PgArrayAgg, PgJSONBAgg

    supported = (
        Count, Sum, Avg, Min, Max, Value, Star, RawSQL, Coalesce, CombinedExpression,
        PgArrayAgg, PgJSONBAgg, AggregateOrderBy, OrderBy,
        AggregateFilter, models.Case, models.When, models.ExpressionWrapper,
    )

    def can_compile(expr: Any) -> bool:
        if type(expr) is F:
            return True
        if type(expr) is Q:
            return all(can_compile(c[1] if isinstance(c, tuple) else c) for c in expr.children)
        if type(expr) not in supported and not (
            isinstance(expr, models.Func) and getattr(functions, type(expr).__name__, None) is type(expr)
        ):
            return not hasattr(expr, "resolve_expression")
        if not can_compile(getattr(expr, "default", None)):
            return False
        return all(can_compile(child) for child in expr.get_source_expressions())

    if not all(can_compile(expr) for expr in expressions.values()):
        return None
    if qs._native_plan is None and qs._native_combinator_plan is None:
        return _aggregate_query(qs._query.clone(), expressions, qs.db)
    return _django_aggregate_query(qs, expressions)


def _django_aggregate_query(qs: QuerySet, expressions: dict[str, Any]) -> sql.Query:
    query = _build_django_query_from_native(qs)
    if _aggregate_needs_join_guards(qs):
        query = with_native_join_guards(query)
    return _aggregate_query(query, expressions, qs.db)


def _bind_combined_columns(query: sql.Query, using: str) -> None:
    """Refer to the columns emitted by the branches without adding to the projection."""
    from django.db.models.expressions import Ref

    combined = query.inner_query
    columns = set(combined._gen_cols(query.annotations.values(), resolve_refs=False))
    if not columns:
        return
    selection = combined.get_compiler(using).get_select(with_col_aliases=True)[0]
    projected = {
        col: Ref(alias, col)
        for col, _, alias in selection
        if isinstance(col, Col) and alias not in combined.annotation_select
    }
    for col in columns:
        if col not in projected:
            raise FieldError(
                f"Cannot aggregate over '{col.target.name}' outside the combined projection."
            )
    for name, expr in query.annotations.items():
        query.annotations[name] = expr.replace_expressions(projected)


class _DistinctSelection:
    def get_select(self, with_col_aliases=False):
        selected, model, annotations = super().get_select(with_col_aliases=with_col_aliases)
        if with_col_aliases and annotations:
            names = (f"__field{i}" for i in count() if f"__field{i}" not in annotations)
            for i, (expr, compiled, alias) in enumerate(selected):
                if alias in annotations and annotations[alias] != i:
                    selected[i] = (expr, compiled, next(names))
        return selected, model, annotations


class _SQLiteDistinctRowsCompiler(_DistinctSelection, SQLCompiler):
    pass


class _DistinctRowsCompiler(_DistinctSelection, PostgreSQLCompiler):
    pass


class _DistinctRowsQuery(sql.Query):
    def get_compiler(self, using=None, connection=None, elide_empty=True):
        compiler = super().get_compiler(using, connection, elide_empty)
        if type(compiler) is PostgreSQLCompiler and compiler.connection.vendor == "postgresql":
            return _DistinctRowsCompiler(self, compiler.connection, using, elide_empty)
        if type(compiler) is SQLCompiler and compiler.connection.vendor == "sqlite":
            return _SQLiteDistinctRowsCompiler(self, compiler.connection, using, elide_empty)
        return compiler


def _aggregate_query(inner: sql.Query, expressions: dict[str, Any], using: str) -> sql.Query:
    from django.db.models.expressions import Ref
    from django.db.models.sql.subqueries import AggregateQuery

    combined = inner if inner.combinator else None
    if combined is not None:
        inner = inner.clone()
    elif (
        not inner.distinct and not inner.is_sliced
        and (
            (inner.group_by is None and (inner.order_by or inner.extra_order_by))
            or (inner.group_by is not True and default_ordering_may_join(inner))
        )
    ):
        inner.get_compiler(using=using).get_order_by()
    members = inner.clone() if _needs_model_membership(inner) else None
    mask = inner.annotation_select_mask
    selected_columns = inner.selected
    inputs = inner.annotations
    inner.annotations = inputs.copy()
    replacements = {}
    referenced_subquery = False
    for name, expr in expressions.items():
        inner.check_alias(name)
        resolved = expr.resolve_expression(inner, summarize=True)
        if not resolved.contains_aggregate:
            raise TypeError(f"{name} is not an aggregate expression")
        inner.append_annotation_mask([name])
        for ref in resolved.get_refs():
            value = inner.annotations[ref]
            if getattr(value, "contains_subquery", False) or getattr(value, "contains_over_clause", True):
                referenced_subquery = True
        resolved = resolved.replace_expressions(replacements)
        inner.annotations[name] = resolved
        replacements[Ref(name, resolved)] = resolved
    aggregates = {name: inner.annotations[name] for name in expressions}
    if combined is not None:
        combined.subquery = True
        if not needs_combined_ordering(combined):
            combined.clear_ordering(force=False)
        outer = AggregateQuery(combined.model, combined)
        outer.annotations = aggregates
        return outer

    inner.annotations = inputs
    inner.selected = selected_columns
    inner.set_annotation_mask(mask)
    where, having, qualify = inner.where.split_having_qualify()
    grouped = having or any(e.contains_aggregate for e in inner.annotations.values())
    inner.select_for_update = False
    inner.select_related = False
    if members is not None and _needs_parent_keys(inner, members, aggregates, using):
        return _aggregate_members(inner, members, where, aggregates)

    set_returning = has_set_returning_rows(inner)
    if not (
        inner.is_sliced or inner.distinct or isinstance(inner.group_by, tuple)
        or grouped or qualify or referenced_subquery or set_returning
    ):
        inner.select = ()
        inner.selected = None
        inner.default_cols = False
        refs = {Ref(name, expr): expr for name, expr in inner.annotations.items()}
        inner.annotations = {
            name: expr.replace_expressions(refs) for name, expr in aggregates.items()
        }
        inner.set_annotation_mask(aggregates)
        inner.clear_ordering(force=True)
        return inner

    if inner.distinct and type(inner) is sql.Query:
        inner = inner.chain(_DistinctRowsQuery)
    inner.subquery = True
    inner.set_annotation_mask(inner.annotation_select)
    group_columns = ()
    if inner.group_by is True and not inner.distinct and not inner.is_sliced:
        group_columns = ordering_group_columns(inner, using)
    if not set_returning and (
        not (inner.order_by or inner.extra_order_by)
        or (not inner.distinct and not isinstance(inner.group_by, tuple))
    ):
        inner.clear_ordering(force=False)
    if not inner.distinct:
        if inner.default_cols and grouped:
            key = inner.model._meta.pk.get_col(inner.get_initial_alias())
            inner.group_by = (key, *group_columns)
        inner.default_cols = False
        if not qualify and inner.group_by != ():
            selected = {
                name for name, expr in inner.annotation_select.items()
                if expr.get_group_by_cols() or getattr(expr, "set_returning", False)
            }
            for expr in aggregates.values():
                selected.update(expr.get_refs())
            if isinstance(inner.group_by, tuple):
                for expr in inner.group_by:
                    selected.update(expr.get_refs())
            if selected or inner.select or not inner.selected:
                inner.set_annotation_mask(selected)

    outer = AggregateQuery(inner.model, inner)
    refs = {}
    used = inner.annotations.keys() | (inner.selected or {}).keys() | inner.extra.keys()
    columns = (f"__col{i}" for i in count(1) if f"__col{i}" not in used)
    for name, expr in aggregates.items():
        for column in inner._gen_cols([expr], resolve_refs=False):
            if column not in refs:
                alias = next(columns)
                inner.add_annotation(column, alias)
                refs[column] = Ref(alias, column)
        outer.annotations[name] = expr.replace_expressions(refs)
    if not inner.select and not inner.default_cols and not inner.annotation_select:
        inner.select = (inner.model._meta.pk.get_col(inner.get_initial_alias()),)
    return outer


def prepare_aggregate_for_async(
    qs: QuerySet,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    db_alias: str,
) -> (
    tuple[
        str,
        Any,
        list[tuple[str, Any]],
        tuple[str, ...],
        tuple[tuple[str, str], ...],
        tuple[Any, ...],
        bool,
        int,
        sql.Query | None,
    ]
    | sql.Query
    | None
):
    if qs._native_combinator_plan is not None:
        expressions = _aggregate_expressions(qs, args, kwargs)
        if not expressions:
            return ("empty", qs._native_combinator_plan, [], (), (), (), True, 0, None)
        return _compiled_async_aggregate(qs, expressions)

    ok, _reason, _conn = _can_execute_plan(qs, db_alias=db_alias, is_async=True)
    if not ok:
        recovered = _try_recover_clean_clone(qs)
        if recovered is not None:
            return prepare_aggregate_for_async(recovered, args, kwargs, db_alias)
        return None

    plan: NativeQueryPlan = qs._native_plan
    schema: ModelNativeSchema = qs._native_schema
    all_annotations: dict[str, AnnotationMeta] = qs._native_annotations

    over_select = (
        plan.is_sliced()
        or plan.is_distinct()
        or plan.has_group_by()
        or plan.has_qualify()
        or qs._native_has_agg_annotations
    )

    if plan.has_distinct_on():
        raise NotImplementedError("aggregate() + distinct(fields) not implemented.")
    if not args and not kwargs:
        return ("empty", plan, [], (), (), (), True, 0, None)

    validate_deferred_fields(qs)
    if not over_select and (qs._native_order_joins or schema.has_multi_valued_default_ordering):
        plan = with_multi_valued_ordering_joins(qs, plan)
    filtered_relations = qs._native_filtered_relations
    if not over_select and not all_annotations and not filtered_relations:
        rust_meta = schema.__dict__.get("_rust_schema_meta")
        if rust_meta is None:
            rust_meta = get_rust_schema_meta(schema)
        for _ in range(2):
            fast_agg = rust_meta.compile_agg_items_fast(
                plan, args, kwargs, _FAST_AGG_TYPES, _FAST_FILTER_TYPES
            )
            if fast_agg is not None or not rust_meta.is_stale():
                break
            rust_meta = get_rust_schema_meta(schema)
        if fast_agg is not None:
            (
                updated_plan,
                rust_items,
                aliases,
                coerce_value_pairs,
                empty_defaults,
                elide_empty,
                sub_dbs,
            ) = fast_agg
            if sub_dbs is not None and any(sdb != db_alias for sdb in sub_dbs):
                return None
            exec_plan = plan if updated_plan is None else updated_plan
            return (
                "exec",
                exec_plan,
                rust_items,
                aliases,
                coerce_value_pairs,
                empty_defaults,
                elide_empty,
                exec_plan.function_flags(False, False),
                None,
            )

    agg_kwargs = _aggregate_expressions(qs, args, kwargs)

    if _aggregate_alias_conflict(all_annotations, agg_kwargs) or (
        plan.is_known_empty(aggregate=True) and any(map(has_typed_literal, agg_kwargs.values()))
    ):
        return _compiled_async_aggregate(qs, agg_kwargs)

    if all_annotations:
        if not over_select:
            over_select = any(
                ann.scalar is not None and ann.scalar.contains_window and name not in agg_kwargs
                for name, ann in all_annotations.items()
            )
        annotations: dict[str, AnnotationMeta] = {
            k: v for k, v in all_annotations.items() if v.selected
        }
        subquery_ann_aliases: set[str] = set()
        for ann_alias, ann_meta in annotations.items():
            if (
                ann_meta.scalar is not None
                and NativeQueryPlan(schema.native_schema)
                .with_select_items([("expr", ("_s", ann_meta.scalar.native_expr))])
                .has_subquery()
            ):
                subquery_ann_aliases.add(ann_alias)
        if subquery_ann_aliases:
            def _refs_subquery_ann(node: Any) -> bool:
                if type(node) is F:
                    return node.name in subquery_ann_aliases
                if type(node) in SUPPORTED_AGG_TYPES:
                    for sub in getattr(node, "source_expressions", ()) or ():
                        if sub is not None and _refs_subquery_ann(sub):
                            return True
                    return False
                src_list = getattr(node, "get_source_expressions", None)
                if callable(src_list):
                    for sub in src_list():
                        if sub is not None and _refs_subquery_ann(sub):
                            return True
                return False

            if any(_refs_subquery_ann(expr) for expr in agg_kwargs.values()):
                over_select = True
    else:
        annotations = _EMPTY_DICT

    if over_select:
        projected = {}
        for name, ann in annotations.items():
            value = ann.agg if ann.agg is not None else ann.scalar
            if value is None:
                return None
            projected[name] = AnnotationMeta(
                alias=name,
                is_agg=False,
                scalar=ScalarExprMeta(
                    native_expr=NativeExpr.col(name, None),
                    value_kind=value.value_kind,
                    is_col=True,
                    nullable=value.nullable,
                    output_type=value.output_type,
                ),
            )
        annotations = all_annotations = projected

    required_joins: dict[str, JoinEdge] = {}
    agg_subquery_dbs: set[str] = set()
    agg_metas: list[AggregateItemMeta] = []
    for alias, expr in agg_kwargs.items():
        if not _is_safe_native_alias(alias):
            return _compiled_async_aggregate(qs, agg_kwargs)
        if type(expr) in SUPPORTED_AGG_TYPES:
            agg_meta, agg_reason = build_native_agg(
                schema,
                alias,
                expr,
                annotations,
                required_joins,
                allow_multi_valued=True,
                filter_annotations=all_annotations,
                subquery_dbs=agg_subquery_dbs,
                filtered_relations=filtered_relations,
                pg_terminal=True,
            )
            if agg_reason is not None or agg_meta is None:
                return _compiled_async_aggregate(qs, agg_kwargs)
            if agg_meta.bit_agg_name is not None:
                validate_bit_agg_features(
                    agg_meta.bit_agg_name, agg_meta.bit_agg_has_default, _conn
                )
            if (agg_meta.pg_only and _conn.vendor != "postgresql") or (
                agg_meta.requires_distinct_multi_arg
                and not _conn.features.supports_aggregate_distinct_multiple_argument
            ):
                return None
            agg_metas.append(
                AggregateItemMeta(
                    alias=agg_meta.alias,
                    kind="agg",
                    native_agg=agg_meta.native_agg,
                    native_expr=None,
                    coerce_kind=agg_meta.coerce_kind,
                    empty_default=agg_meta.empty_default,
                    nullable=agg_meta.nullable,
                    value_kind=agg_meta.value_kind,
                    elidable=True,
                    pg_only=agg_meta.pg_only,
                    requires_distinct_multi_arg=agg_meta.requires_distinct_multi_arg,
                    bit_agg_name=agg_meta.bit_agg_name,
                    bit_agg_has_default=agg_meta.bit_agg_has_default,
                )
            )
        else:
            scalar_meta, agg_reason = build_native_scalar_expr(
                schema,
                expr,
                annotations,
                required_joins,
                allow_multi_valued=False,
                subquery_dbs=agg_subquery_dbs,
                allow_aggregates=True if over_select else "terminal",
                filter_annotations=all_annotations,
                filtered_relations=filtered_relations,
            )
            if (
                agg_reason is not None
                or scalar_meta is None
                or not scalar_meta.contains_agg
                or scalar_meta.contains_window
                or scalar_meta.ungrouped_col_refs
                or scalar_meta.value_kind in ("other", "null")
            ):
                return _compiled_async_aggregate(qs, agg_kwargs)
            empty_val = expr_empty_result_set_value(expr)
            elidable = empty_val is not NotImplemented
            if scalar_meta.coerce_kind is not None:
                eff_coerce = scalar_meta.coerce_kind
            elif scalar_meta.value_kind == "float":
                eff_coerce = "float"
            elif scalar_meta.value_kind == "bool":
                eff_coerce = "bool_sqlite"
            elif scalar_meta.value_kind == "json":
                eff_coerce = "json_key"
            elif scalar_meta.value_kind in RICH_VALUE_KINDS:
                eff_coerce = scalar_meta.value_kind
            else:
                eff_coerce = "none"
            agg_metas.append(
                AggregateItemMeta(
                    alias=alias,
                    kind="expr",
                    native_agg=None,
                    native_expr=scalar_meta.native_expr,
                    coerce_kind=eff_coerce,
                    empty_default=empty_val if elidable else None,
                    nullable=scalar_meta.nullable,
                    value_kind=scalar_meta.value_kind,
                    elidable=elidable,
                )
            )

    if agg_subquery_dbs and any(sdb != db_alias for sdb in agg_subquery_dbs):
        return None
    projected_plan = None
    if over_select:
        if not required_joins and qs._native_annotations.keys().isdisjoint(agg_kwargs):
            projected_plan = _aggregate_subquery_plan(qs, plan, agg_metas)
        exec_plan = plan if projected_plan is None else projected_plan
    else:
        _resolve_empty_aggregate_filters(agg_metas, _conn)
        exec_plan, _, _ = _attach_joins_to_plan(plan, qs._native_joins, required_joins)
    function_flags = exec_plan.function_flags(over_select, over_select)
    for m in agg_metas:
        if m.kind == "agg" and m.native_agg is not None:
            function_flags |= m.native_agg.function_flags()
        elif m.native_expr is not None:
            function_flags |= m.native_expr.function_flags()
    if over_select and function_flags & (FUNCTION_UUID7 | FUNCTION_ANY_VALUE):
        return _django_aggregate_query(qs, agg_kwargs)
    compiler_query = None
    if over_select and (projected_plan is None or function_flags & FUNCTION_RAW_SQL):
        compiler_query = _django_aggregate_query(qs, agg_kwargs)
    elide_empty = all(m.elidable for m in agg_metas)
    rust_items = [
        ("agg", m.native_agg) if m.kind == "agg" else ("expr", (m.alias, m.native_expr))
        for m in agg_metas
    ]
    aliases = tuple(m.alias for m in agg_metas)
    coerce_value_pairs = tuple((m.coerce_kind, m.value_kind) for m in agg_metas)
    empty_defaults = tuple(m.empty_default for m in agg_metas)
    return (
        "subquery" if over_select else "exec",
        exec_plan,
        rust_items,
        aliases,
        coerce_value_pairs,
        empty_defaults,
        elide_empty,
        function_flags,
        compiler_query,
    )


def _patched_order_by(self: QuerySet, *field_names) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["order_by"](target, *field_names)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        if field_names or self._native_has_outer_ref or _ensure_native_plan(self) is None:
            clone = _ORIG_METHODS["order_by"](self, *field_names)
            if any(not isinstance(term, str) or term == "?" for term in field_names):
                _materialize_django_query(clone, "has_annotations_or_expressions")
            return clone
        if self._native_plan.is_sliced():
            raise TypeError("Cannot reorder a query once a slice has been taken.")
        self = self._chain()
        if _ensure_native_plan(self) is None:
            self.query.clear_ordering(force=True, clear_default=False)
            self.query.add_ordering()
            return self
    return _apply_order_by(self, field_names)


def _local_order_plan(
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
    fields: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta],
) -> NativeQueryPlan | None:
    lookup = schema.fields_by_lookup_name
    terms = None if len(fields) == 1 else []
    for field in fields:
        if type(field) is not str or not field or field == "?" or "__" in field:
            return None
        desc = field[0] == "-"
        raw = field[1:] if desc else field
        if annotations and raw in annotations:
            return None
        spec = lookup.get(raw)
        if spec is None or (spec.is_foreign_key and raw == spec.name):
            return None
        if terms is None:
            return plan.with_column_order(spec.parent_join_key, spec.column, desc)
        terms.append((spec.parent_join_key, spec.column, desc))
    return plan.with_order_by(terms)


def _selected_aggregate_order(
    qs: QuerySet, plan: NativeQueryPlan, name: Any
) -> NativeQueryPlan | None:
    if type(name) is not str:
        return None
    alias = name.removeprefix("-")
    ann = qs._native_annotations.get(alias)
    if ann is None or not ann.selected or ann.agg is None:
        return None
    if qs._fields is not None:
        for kind, payload in qs._native_select_items:
            if kind == "agg" and payload is ann.agg:
                break
        else:
            return None
    return plan.with_order_by_items([("alias", alias, name.startswith("-"))])


def _clear_ordering_dependencies(qs: QuerySet) -> None:
    if qs._native_order_joins:
        qs._native_order_joins = _EMPTY_DICT
    if qs._native_has_expr_order:
        qs._native_has_expr_order = False
    if qs._native_order_raw_sqls:
        qs._native_order_raw_sqls = ()


def _apply_order_by(self: QuerySet, field_names: tuple[Any, ...]) -> QuerySet:
    if _ensure_native_combinator_plan(self) is not None:
        return apply_combinator_order_by(
            self, field_names, _ORIG_METHODS["order_by"], _materialize_django_query
        )
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_order_by(recovered, *field_names)
        return _ORIG_METHODS["order_by"](self, *field_names)

    if plan.is_sliced():
        _raise_django_api_error(
            TypeError("Cannot reorder a query once a slice has been taken.")
        )

    next_plan = None
    aggregate_order = False
    if not field_names:
        if not self._native_has_outer_ref:
            next_plan = plan.with_order_by([])
    elif (
        not (self._native_state_mask & _MASK_LOCAL_ORDER_DISQUALIFY)
        and (self._fields is None or not self._native_multi_valued_joins)
    ):
        if not plan.has_group_by():
            next_plan = _local_order_plan(plan, self._native_schema, field_names, self._native_annotations)
        elif self._native_has_agg_annotations and len(field_names) == 1:
            next_plan = _selected_aggregate_order(self, plan, field_names[0])
            aggregate_order = next_plan is not None
    if next_plan is not None:
        clone = _clone_native_queryset(
            self, next_plan, _push_op(self._native_ops, "order_by", field_names)
        )
        clone._native_order_explicit = True
        _clear_ordering_dependencies(clone)
        if aggregate_order:
            clone._native_has_expr_order = True
        return clone

    annotations: dict[str, AnnotationMeta] = self._native_annotations
    if not self._native_has_agg_annotations or self._native_has_outer_ref:
        selected_agg_aliases = _EMPTY_FROZENSET
    elif self._fields is None:
        selected_agg_aliases = frozenset(
            alias for alias, ann in annotations.items() if ann.is_agg and ann.selected
        )
    else:
        selected_agg_aliases = frozenset(
            payload.alias if kind == "agg" else payload[0]
            for kind, payload in self._native_select_items
            if kind == "agg" or (kind == "expr" and payload[1].contains_agg)
        )
    order_subquery_dbs: set[str] = set()
    allowed_grp_exprs: frozenset[str] | None = None
    grp_col_set = None
    if plan.has_group_by():
        cur_gb = self._native_group_by
        grp_col_set = {p for k, p in cur_gb if k == "col"}
        if not all(ref in grp_col_set for ref in self._native_schema.select_refs):
            allowed_grp_exprs = frozenset(
                p[0]
                for k, p in (*self._native_select_items, *cur_gb)
                if k == "expr" and not p[1].contains_agg and not p[1].contains_window
            )
    raw_sql_seq_before = get_raw_sql_seq()
    order_items, required_joins, reason, has_non_col = build_native_order_by(
        self._native_schema,
        field_names,
        annotations,
        selected_agg_aliases,
        subquery_dbs=order_subquery_dbs,
        allowed_grouped_expr_aliases=allowed_grp_exprs,
        grouped_columns=grp_col_set,
        selected_fields=self._native_select_keys if self._fields is not None else (),
        selected_columns=_projected_order_columns(self),
        distinct_on=bool(self._native_distinct_fields),
        filtered_relations=self._native_filtered_relations,
    )
    if reason is not None or order_items is None:
        if reason == "has_outer_ref" or _has_deferred_outer_annotations(self):
            next_ops = _validated_outer_ops(self, "order_by", field_names)
            clone = _clone_native_queryset(self, plan.clone_plan(), next_ops)
            clone._native_has_outer_ref = True
            clone._native_state_mask |= _MASK_OUTER_REF | _MASK_OUTER_REF_DEFERRED
            clone._native_order_explicit = True
            return clone
        clone = self._chain()
        if reason == "has_annotations_or_expressions" and plan.has_group_by():
            reason = "grouped_expression_ordering"
        _materialize_django_query(clone, reason or "has_annotations_or_expressions")
        return _ORIG_METHODS["order_by"](clone, *field_names)

    if has_non_col:
        next_plan = plan.with_order_by_items(order_items)
    else:
        col_terms = [(ref[0], ref[1], desc) for _, ref, desc in order_items]
        next_plan = plan.with_order_by(col_terms)
    next_ops = _push_op(self._native_ops, "order_by", field_names)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._native_order_joins = dict(required_joins) if required_joins else _EMPTY_DICT
    if required_joins:
        clone._native_state_mask |= _MASK_JOINS
    clone._native_order_explicit = True
    clone._native_has_expr_order = has_non_col
    clone._native_order_raw_sqls = get_raw_sqls_since(raw_sql_seq_before)
    if (
        has_non_col
        and not (clone._native_state_mask & _MASK_HAS_WINDOW)
        and next_plan.window_feature_flags()[0]
    ):
        clone._native_state_mask |= _MASK_HAS_WINDOW
    if order_subquery_dbs:
        clone._native_subquery_dbs = self._native_subquery_dbs | frozenset(order_subquery_dbs)
    return clone


def _patched_select_related(self: QuerySet, *fields) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["select_related"](target, *fields)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["select_related"](self, *fields)
    return _apply_select_related(self, fields)


def _apply_select_related(self: QuerySet, fields: tuple[Any, ...]) -> QuerySet:
    if self._native_combinator_op is not None or self._query is not None:
        _patched_not_support_combined_queries(self, "select_related")
    if self._fields is not None:
        raise TypeError("Cannot call select_related() after .values() or .values_list()")

    plan = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_select_related(recovered, *fields)
        return _ORIG_METHODS["select_related"](self, *fields)

    if fields == (None,):
        next_ops = _push_op(self._native_ops, "select_related", (None,))
        clone = _clone_native_queryset(self, plan, next_ops)
        clone._native_select_related = ()
        clone._native_select_related_restricted = True
        clone._native_related_joins = _EMPTY_DICT
        return clone

    if not fields:
        new_joins, selected_names, sr_reason = collect_unrestricted_select_related(schema)
        if sr_reason is not None or new_joins is None:
            clone = self._chain()
            _materialize_django_query(clone, sr_reason or "has_joins_or_relations")
            return _ORIG_METHODS["select_related"](clone, *fields)
        if django.VERSION >= (6, 1):
            from django.utils.deprecation import RemovedInDjango70Warning, warn_about_external_use

            warn_about_external_use(
                "Calling select_related() with no arguments is deprecated. "
                "Specify the fields to fetch instead.",
                category=RemovedInDjango70Warning,
                skip_name_prefixes=("django.db.models", "stochelo."),
            )
        next_ops = _push_op(self._native_ops, "select_related", ())
        clone = _clone_native_queryset(self, plan, next_ops)
        clone._native_related_joins = new_joins
        clone._native_select_related = tuple(selected_names)
        clone._native_select_related_restricted = False
        return clone

    new_joins = {}
    added_names: list[str] = []
    use_sr_cache = not self._native_filtered_relations and not schema.is_mti
    sr_cached = None
    if use_sr_cache:
        sr_cache = schema.__dict__.get("_sr_path_cache")
        if sr_cache is not None:
            entry = sr_cache.get(fields)
            if entry is not None:
                c_edges, c_added, c_wrefs = entry
                if all(
                    (ts := w()) is not None and get_native_schema(ts.model) is ts
                    for w in c_wrefs
                ):
                    sr_cached = (c_edges, c_added)
                else:
                    del sr_cache[fields]

    if sr_cached is not None:
        c_edges, c_added = sr_cached
        for edge in c_edges:
            new_joins[edge.join_key] = edge
        added_names = list(c_added)
    else:
        for f in fields:
            if not isinstance(f, str) or not f:
                clone = self._chain()
                _materialize_django_query(clone, "has_joins_or_relations")
                return _ORIG_METHODS["select_related"](clone, *fields)
            if "__" not in f:
                fk_direct = schema.forward_fks_by_name.get(f)
                if fk_direct is not None and fk_direct.is_parent_link:
                    continue
            parts = f.split("__")
            edges, _, _, _, reason = resolve_join_path(
                schema,
                parts,
                allow_multi_valued=False,
                for_select_related=True,
                filtered_relations=self._native_filtered_relations,
            )
            if reason is not None or not edges:
                clone = self._chain()
                _materialize_django_query(clone, reason or "has_joins_or_relations")
                return _ORIG_METHODS["select_related"](clone, *fields)
            for edge in edges:
                if edge.join_key not in new_joins:
                    new_joins[edge.join_key] = edge
                if not edge.is_mti_parent and edge.join_key not in added_names:
                    added_names.append(edge.join_key)
        if use_sr_cache and new_joins:
            edges_t = tuple(new_joins.values())
            forward_only = not any(e.is_mti_parent for e in edges_t)
            for edge in edges_t:
                if not forward_only:
                    break
                if edge.parent_join_key is None:
                    p_schema = schema
                else:
                    p_edge = new_joins.get(edge.parent_join_key)
                    if p_edge is None:
                        forward_only = False
                        break
                    p_schema = p_edge.target_schema
                if edge.cache_name not in p_schema.forward_fks_by_name:
                    forward_only = False
                    break
            if forward_only:
                sr_cache = schema.__dict__.get("_sr_path_cache")
                if sr_cache is None:
                    sr_cache = {}
                    schema.__dict__["_sr_path_cache"] = sr_cache
                if len(sr_cache) >= 64:
                    sr_cache.clear()
                sr_cache[fields] = (
                    edges_t,
                    tuple(added_names),
                    tuple(_weakref_ref(e.target_schema) for e in edges_t),
                )

    next_ops = _push_op(self._native_ops, "select_related", fields)
    clone = _clone_native_queryset(self, plan, next_ops)
    if not self._native_select_related_restricted:
        clone._native_related_joins = new_joins
        merged_sr = list(added_names)
    else:
        clone._native_related_joins = self._native_related_joins | new_joins
        merged_sr = list(self._native_select_related)
        for name in added_names:
            if name not in merged_sr:
                merged_sr.append(name)
    clone._native_select_related = tuple(merged_sr)
    clone._native_select_related_restricted = True
    return clone


def _patched_reverse(self: QuerySet) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["reverse"](target)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["reverse"](self)
    if _ensure_native_combinator_plan(self) is not None:
        return apply_combinator_reverse(self)
    plan = _ensure_native_plan(self)
    schema = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_reverse(recovered)
        return _ORIG_METHODS["reverse"](self)

    if plan.is_sliced():
        _raise_django_api_error(
            TypeError("Cannot reverse a query once a slice has been taken.")
        )

    if not self._native_order_explicit and (
        schema.has_unsupported_default_ordering or (schema.is_composite_pk and plan.has_group_by())
    ):
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["reverse"](clone)

    next_plan = plan.with_reversed()
    next_ops = _push_op(self._native_ops, "reverse", None)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_defer(self: QuerySet, *fields) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["defer"](target, *fields)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["defer"](self, *fields)
    if self._native_combinator_op is not None or self._query is not None:
        _patched_not_support_combined_queries(self, "defer")
    if self._fields is not None:
        raise TypeError("Cannot call defer() after .values() or .values_list()")
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_defer(recovered, *fields)
        return _ORIG_METHODS["defer"](self, *fields)

    if fields == (None,):
        next_ops = _push_op(self._native_ops, "defer", (None,))
        clone = _clone_native_queryset(self, plan, next_ops)
        clone._native_deferred = (frozenset(), True)
        return clone

    if any(not isinstance(f, str) for f in fields):
        clone = self._chain()
        _materialize_django_query(clone, "has_unsupported_lookup")
        return _ORIG_METHODS["defer"](clone, *fields)

    existing, is_defer = self._native_deferred
    if is_defer:
        next_deferred = (existing | frozenset(fields), True)
    else:
        new_existing = existing.difference(fields)
        if new_existing:
            next_deferred = (new_existing, False)
        else:
            new_only = frozenset(fields).difference(existing)
            next_deferred = (new_only, True)

    next_ops = _push_op(self._native_ops, "defer", fields)
    clone = _clone_native_queryset(self, plan, next_ops)
    clone._native_deferred = next_deferred
    return clone


def _patched_only(self: QuerySet, *fields) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["only"](target, *fields)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["only"](self, *fields)
    if self._native_combinator_op is not None or self._query is not None:
        _patched_not_support_combined_queries(self, "only")
    if self._fields is not None:
        raise TypeError("Cannot call only() after .values() or .values_list()")
    if fields == (None,):
        raise TypeError("Cannot pass None as an argument to only().")

    plan = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_only(recovered, *fields)
        return _ORIG_METHODS["only"](self, *fields)

    if any(not isinstance(f, str) for f in fields):
        clone = self._chain()
        _materialize_django_query(clone, "has_unsupported_lookup")
        return _ORIG_METHODS["only"](clone, *fields)

    if self._native_filtered_relations:
        for f in fields:
            if f.split("__", 1)[0] in self._native_filtered_relations:
                raise ValueError("only() is not supported with FilteredRelation.")

    existing, is_defer = self._native_deferred
    field_set = set(fields)
    if "pk" in field_set:
        field_set.remove("pk")
        field_set.add(schema.pk_spec.name)

    if is_defer:
        next_deferred = (frozenset(field_set.difference(existing)), False)
    else:
        next_deferred = (frozenset(field_set), False)

    next_ops = _push_op(self._native_ops, "only", fields)
    clone = _clone_native_queryset(self, plan, next_ops)
    clone._native_deferred = next_deferred
    return clone


def _patched_select_for_update(
    self: QuerySet,
    nowait: bool = False,
    skip_locked: bool = False,
    of: tuple[str, ...] = (),
    no_key: bool = False,
) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["select_for_update"](
            target, nowait=nowait, skip_locked=skip_locked, of=of, no_key=no_key
        )
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["select_for_update"](
            self, nowait=nowait, skip_locked=skip_locked, of=of, no_key=no_key
        )
    if nowait and skip_locked:
        raise ValueError("The nowait option cannot be used with skip_locked.")

    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_select_for_update(
                recovered,
                nowait=nowait,
                skip_locked=skip_locked,
                of=of,
                no_key=no_key,
            )
        return _ORIG_METHODS["select_for_update"](
            self, nowait=nowait, skip_locked=skip_locked, of=of, no_key=no_key
        )
    if plan.has_qualify():
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["select_for_update"](
            clone, nowait=nowait, skip_locked=skip_locked, of=of, no_key=no_key
        )

    of_tuple = tuple(of)
    next_ops = _push_op(
        self._native_ops, "select_for_update", (nowait, skip_locked, of_tuple, no_key)
    )
    clone = _clone_native_queryset(self, plan, next_ops)
    clone._for_write = True
    clone._native_for_update = (nowait, skip_locked, of_tuple, no_key)
    return clone


def _refresh_distinct_annotations(qs: QuerySet) -> None:
    targets, _, reason = build_native_distinct_fields(
        qs._native_schema,
        qs._native_distinct_fields,
        filtered_relations=qs._native_filtered_relations,
        annotations=qs._native_annotations,
    )
    if reason is not None or targets is None:
        _materialize_django_query(qs, "distinct_on_fields")
    else:
        qs._native_plan = qs._native_plan.with_distinct_on_targets(targets)


def _patched_distinct(self: QuerySet, *field_names) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["distinct"](target, *field_names)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["distinct"](self, *field_names)
    if self._native_combinator_op is not None:
        check_not_supported_on_combinator(self, "distinct")
    plan = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_distinct(recovered, *field_names)
        return _ORIG_METHODS["distinct"](self, *field_names)

    if plan.is_sliced():
        raise TypeError("Cannot create distinct fields once a slice has been taken.")

    if field_names and plan.has_qualify():
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["distinct"](clone, *field_names)

    if field_names:
        targets, required_joins, reason = build_native_distinct_fields(
            schema,
            field_names,
            filtered_relations=self._native_filtered_relations,
            annotations=self._native_annotations,
        )
        if reason is not None or targets is None:
            clone = self._chain()
            _materialize_django_query(clone, "distinct_on_fields")
            return _ORIG_METHODS["distinct"](clone, *field_names)
        existing_mv: frozenset[str] = self._native_multi_valued_joins
        plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
            plan, self._native_joins, required_joins, existing_mv
        )
        next_plan = plan_with_joins.with_distinct_on_targets(targets)
        next_ops = _push_op(self._native_ops, "distinct", field_names)
        clone = _clone_native_queryset(self, next_plan, next_ops)
        if merged_joins:
            clone._native_joins = merged_joins
            clone._native_state_mask |= _MASK_JOINS
        clone._native_multi_valued_joins = merged_mv
        clone._native_distinct_fields = tuple(field_names)
    else:
        next_plan = plan.with_distinct()
        next_ops = _push_op(self._native_ops, "distinct", ())
        clone = _clone_native_queryset(self, next_plan, next_ops)
        clone._native_distinct_fields = ()
    if (
        _DJANGO_61 and clone._native_has_expr_order and clone._native_multi_valued_joins
        and bool(field_names) != bool(self._native_distinct_fields)
        and len(clone._native_annotations) > 1
    ):
        return _project_ordering(clone)
    return clone


def _patched_none(self: QuerySet) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["none"](target)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["none"](self)
    if _ensure_native_combinator_plan(self) is not None:
        return apply_combinator_none(self)
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_none(recovered)
        return _ORIG_METHODS["none"](self)
    next_plan = plan.with_empty()
    next_ops = _push_op(self._native_ops, "empty", None)
    return _clone_native_queryset(self, next_plan, next_ops)


def _projected_order_columns(qs: QuerySet) -> dict[str, tuple[str, str]] | None:
    if qs._fields is None or not qs._native_multi_valued_joins or qs._native_has_outer_ref:
        return None
    return selected_join_columns(
        qs._native_select_keys, qs._native_select_items, qs._native_tuple_packs
    )


def _projection_changes_ordering(
    qs: QuerySet,
    fields: Sequence[Any],
    previous_keys: tuple[str, ...] | None,
) -> bool:
    if previous_keys is None:
        return bool(fields)
    annotations = qs._native_annotations
    if qs._native_multi_valued_joins:
        schema = qs._native_schema
        if annotations or schema.is_mti:
            return bool(fields)
        for term in fields:
            if type(term) is not str or "__" in term:
                return True
            spec = schema.fields_by_lookup_name.get(term.removeprefix("-"))
            if spec is None or spec.is_foreign_key:
                return True
        return False
    for term in fields:
        if not isinstance(term, str):
            inner = term.expression if isinstance(term, models.OrderBy) else term
            if type(inner) is F:
                ann = annotations.get(inner.name)
                if ann is not None and ann.literal is not None:
                    return True
            elif type(inner) is Value and annotations:
                return True
            continue
        name = term.removeprefix("-")
        ann = annotations.get(name)
        if ann is not None and ann.literal is not None:
            return True
        if (name in qs._native_schema.forward_fks_by_name or "__" in name) and (
            (name in previous_keys) != (name in qs._native_select_keys)
        ):
            return True
    return False


def _project_ordering(
    qs: QuerySet, previous_keys: tuple[str, ...] | None = None
) -> QuerySet:
    if qs._native_plan is None:
        return qs
    schema = qs._native_schema
    explicit = qs._native_order_explicit
    if not explicit and not schema.default_ordering_edges:
        return qs
    if explicit:
        fields = _ordering_terms(qs._native_ops)
    else:
        fields = schema.model._meta.ordering

    if not _projection_changes_ordering(qs, fields, previous_keys):
        return qs
    selected_aliases = frozenset(
        k for k, ann in qs._native_annotations.items() if ann.is_agg and ann.selected
    )
    if previous_keys is None:
        selected_aliases = selected_aliases.intersection(qs._native_plan.order_by_aliases())
    items, joins, reason, has_non_col = build_native_order_by(
        schema, fields, qs._native_annotations,
        selected_agg_aliases=selected_aliases,
        selected_fields=qs._native_select_keys if qs._fields is not None else (),
        selected_columns=_projected_order_columns(qs),
        distinct_on=bool(qs._native_distinct_fields),
        filtered_relations=qs._native_filtered_relations,
    )
    if reason is not None or items is None:
        _materialize_django_query(qs, reason or "has_joins_or_relations")
        return qs
    qs._native_plan = qs._native_plan.with_order_by_items(items, explicit=explicit)
    qs._native_has_expr_order = has_non_col
    qs._native_order_joins = joins
    if joins:
        qs._native_state_mask |= _MASK_JOINS
    return qs


def _try_fast_local_values_clone(
    qs: QuerySet,
    plan: NativeQueryPlan,
    fields: tuple[Any, ...],
    iterable_class: type,
    flat: bool,
    named: bool,
) -> QuerySet | None:
    if (
        (qs._native_state_mask & _MASK_LOCAL_FIELDS_DISQUALIFY)
        or qs._native_has_agg_annotations
        or qs._native_group_by
        or qs._native_tuple_packs is not None
    ):
        return None
    schema = qs._native_schema
    if schema is None or schema.is_mti:
        return None
    base_plan = schema._base_native_plan
    is_base_plan = plan is base_plan
    if not is_base_plan and plan.has_group_by():
        return None

    n_fields = len(fields)
    if n_fields == 1:
        f0 = fields[0]
        if type(f0) is not str:
            return None
        entry = schema._local_single_col_proj.get(f0)
        if entry is None or (named and not entry[4]):
            return None
        keys, col_refs, select_items, column, _ = entry
        if is_base_plan:
            next_plan = schema._base_single_col_plans.get(f0)
            if next_plan is None:
                next_plan = plan.with_local_column(column)
                schema._base_single_col_plans[f0] = next_plan
        else:
            next_plan = plan.with_local_column(column)
        out_fields = fields
    elif n_fields == 2:
        f0, f1 = fields
        if type(f0) is not str or type(f1) is not str:
            return None
        single_map = schema._local_single_col_proj
        e0 = single_map.get(f0)
        e1 = single_map.get(f1)
        if e0 is None or e1 is None:
            return None
        if f0 == f1 and iterable_class is not ValuesIterable:
            return None
        if named and (not e0[4] or not e1[4]):
            return None
        r0 = e0[1][0]
        r1 = e1[1][0]
        keys = fields
        col_refs = (r0, r1)
        select_items = (e0[2][0], e1[2][0])
        out_fields = fields
        next_plan = plan.with_select_columns([r0, r1])
    elif n_fields == 0:
        if flat:
            flat_empty = schema._flat_empty_proj
            if flat_empty is None:
                return None
            keys, col_refs, select_items, col_refs_list = flat_empty
            out_fields = keys
            next_plan = plan.with_select_columns(col_refs_list)
        else:
            if named and not schema._attnames_valid_named:
                return None
            keys = schema.attnames
            col_refs = schema.select_refs
            select_items = schema.default_select_items
            out_fields = fields
            next_plan = (
                plan
                if qs._native_select_items is select_items
                else plan.with_select_columns(list(col_refs))
            )
    else:
        single_map = schema._local_single_col_proj
        col_refs_list_m: list[tuple[None, str]] = []
        select_items_list_m: list[tuple[str, tuple[None, str]]] = []
        if named:
            seen_named: set[str] = set()
            for f in fields:
                if type(f) is not str:
                    return None
                entry = single_map.get(f)
                if entry is None or not entry[4] or f in seen_named:
                    return None
                seen_named.add(f)
                col_refs_list_m.append(entry[1][0])
                select_items_list_m.append(entry[2][0])
        else:
            for f in fields:
                if type(f) is not str:
                    return None
                entry = single_map.get(f)
                if entry is None:
                    return None
                col_refs_list_m.append(entry[1][0])
                select_items_list_m.append(entry[2][0])
        if iterable_class is ValuesListIterable and len(set(fields)) != n_fields:
            return None
        keys = fields
        col_refs = tuple(col_refs_list_m)
        select_items = tuple(select_items_list_m)
        out_fields = fields
        next_plan = plan.with_select_columns(col_refs_list_m)

    previous_keys = qs._native_select_keys
    clone = _clone_native_queryset(qs, next_plan, (qs._native_ops, "values", fields))
    cd = clone.__dict__
    cd["_fields"] = out_fields
    cd["_iterable_class"] = iterable_class
    cd["_native_select_keys"] = keys
    cd["_native_select_refs"] = col_refs
    cd["_native_select_items"] = select_items
    if clone._native_select_related:
        cd["_native_select_related"] = ()
    if (
        previous_keys is schema.attnames
        and schema._local_projection_preserves_ordering
        and not qs._native_multi_valued_joins
        and not qs._native_annotations
    ):
        return clone
    return _project_ordering(clone, previous_keys)


def _patched_values(self: QuerySet, *fields, **expressions) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["values"](target, *fields, **expressions)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["values"](self, *fields, **expressions)
    if _ensure_native_combinator_plan(self) is not None:
        projected = apply_combinator_values(
            self, fields, expressions, _ORIG_METHODS["values"], _materialize_django_query
        )
        return align_combined_projection(projected)
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_values(recovered, *fields, **expressions)
        projected = _ORIG_METHODS["values"](self, *fields, **expressions)
        return align_combined_projection(projected)
    if not expressions:
        fast = _try_fast_local_values_clone(self, plan, fields, ValuesIterable, False, False)
        if fast is not None:
            return fast
    has_agg = bool(self._native_has_agg_annotations)
    if has_agg and expressions:
        clone = self._chain()
        _materialize_django_query(clone, "grouped_projection")
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    target_qs = self
    eff_fields = fields
    if expressions:
        if any(_expr_contains_aggregate(e) for e in expressions.values()):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values"](clone, *fields, **expressions)
        annotated = _apply_native_annotate(
            self, (), expressions, select=True, fallback_to_django=False
        )
        if annotated is None or annotated._native_plan is None:
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values"](clone, *fields, **expressions)
        target_qs = annotated
        eff_fields = fields + tuple(expressions)

    plan = target_qs._native_plan
    annotations: dict[str, AnnotationMeta] = target_qs._native_annotations
    keys, select_items, required_joins, tuple_packs, reason = build_native_select_fields_with_packs(
        target_qs._native_schema,
        eff_fields,
        annotations,
        filtered_relations=target_qs._native_filtered_relations,
    )
    if reason is not None or keys is None or select_items is None:
        if _has_deferred_outer_annotations(target_qs) and eff_fields and all(
            isinstance(f, str) for f in eff_fields
        ):
            next_ops = _validated_outer_ops(target_qs, "values", eff_fields)
            clone = _clone_native_queryset(target_qs, plan.clone_plan(), next_ops)
            mask_unselected_annotations(clone._native_annotations, eff_fields)
            clone._fields = eff_fields
            clone._iterable_class = ValuesIterable
            clone._native_select_keys = eff_fields
            clone._native_select_related = ()
            clone._native_has_outer_ref = True
            clone._native_state_mask |= _MASK_OUTER_REF | _MASK_OUTER_REF_DEFERRED
            return clone
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    if has_agg and (reason := post_agg_projection_fallback(
        select_items,
        target_qs._native_group_by,
        target_qs._native_schema,
        annotations,
        plan,
        target_qs._native_select_items,
        bool(target_qs._native_has_expr_order),
    )):
        clone = self._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    existing_mv: frozenset[str] = target_qs._native_multi_valued_joins
    if required_joins:
        plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
            plan, target_qs._native_joins, required_joins, existing_mv
        )
    else:
        plan_with_joins, merged_joins, merged_mv = plan, target_qs._native_joins, existing_mv
    all_cols = all(kind == "col" for kind, _ in select_items)
    if all_cols:
        col_refs = tuple(payload for _, payload in select_items)
        next_plan = plan_with_joins.with_select_columns(list(col_refs))
    else:
        col_refs = tuple(payload for kind, payload in select_items if kind == "col")
        next_plan = plan_with_joins.with_select_items(_to_rust_select_items(select_items))
    next_ops = _push_op(target_qs._native_ops, "values", eff_fields)
    previous_keys = target_qs._native_select_keys
    clone = _clone_native_queryset(target_qs, next_plan, next_ops)
    mask_unselected_annotations(clone._native_annotations, eff_fields)
    clone._fields = eff_fields
    clone._iterable_class = ValuesIterable
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_select_items = select_items
    clone._native_tuple_packs = tuple_packs
    if merged_joins:
        clone._native_joins = merged_joins
        clone._native_state_mask |= _MASK_JOINS
    clone._native_multi_valued_joins = merged_mv
    clone._native_select_related = ()
    if has_agg:
        _project_model_groups(target_qs, clone)
    return _project_ordering(_with_correlated_groups(clone, plan), previous_keys)


def _patched_values_list(
    self: QuerySet,
    *fields,
    flat: bool = False,
    named: bool = False,
) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["values_list"](target, *fields, flat=flat, named=named)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["values_list"](self, *fields, flat=flat, named=named)
    if flat and named:
        raise TypeError("'flat' and 'named' can't be used together.")
    if flat and len(fields) > 1:
        raise TypeError("'flat' is not valid when values_list is called with more than one field.")
    if flat and not fields:
        if django.VERSION >= (6, 1):
            from django.utils.deprecation import RemovedInDjango70Warning

            warnings.warn(
                "Calling values_list() with no field name and flat=True "
                "is deprecated. Pass an explicit field name instead, like 'pk'.",
                RemovedInDjango70Warning,
                stacklevel=2,
            )
        fields = (self.model._meta.concrete_fields[0].attname,)

    if _ensure_native_combinator_plan(self) is not None:
        projected = apply_combinator_values_list(
            self, fields, flat, named, _ORIG_METHODS["values_list"], _materialize_django_query
        )
        return align_combined_projection(projected)

    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_values_list(recovered, *fields, flat=flat, named=named)
        projected = _ORIG_METHODS["values_list"](self, *fields, flat=flat, named=named)
        return align_combined_projection(projected)

    iter_cls = (
        NamedValuesListIterable
        if named
        else (FlatValuesListIterable if flat else ValuesListIterable)
    )
    fast = _try_fast_local_values_clone(self, plan, fields, iter_cls, flat, named)
    if fast is not None:
        return fast

    has_agg = bool(self._native_has_agg_annotations)
    has_expressions = any(hasattr(f, "resolve_expression") for f in fields)
    repeated = not has_expressions and len(set(fields)) != len(fields)
    if (has_agg and has_expressions) or (
        repeated
        and (has_agg or named or any(f not in self._native_schema._local_single_col_proj for f in fields))
    ):
        clone = self._chain()
        reason = "grouped_projection" if has_agg else "has_annotations_or_expressions"
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    target_qs = self
    eff_fields = fields
    if has_expressions or repeated:
        if any(
            _expr_contains_aggregate(f) for f in fields if hasattr(f, "resolve_expression")
        ):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)
        field_names = {f: False for f in fields if not hasattr(f, "resolve_expression")}
        extracted_fields: list[str] = []
        expressions: dict[str, Any] = {}
        counter = 1
        for f_item in fields:
            f_name = f_item
            expr_item = None
            if hasattr(f_item, "resolve_expression"):
                f_name = getattr(f_item, "default_alias", f_item.__class__.__name__.lower())
                expr_item = f_item
                seen = True
            else:
                seen = field_names[f_name]
                if seen:
                    expr_item = F(f_name)
            if seen:
                prefix = f_name
                while (f_name := f"{prefix}{counter}") in field_names:
                    counter += 1
            if expr_item is not None:
                expressions[f_name] = expr_item
            field_names[f_name] = True
            extracted_fields.append(f_name)
        annotated = _apply_native_annotate(
            self, (), expressions, select=True, fallback_to_django=False
        )
        if annotated is None or annotated._native_plan is None:
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)
        target_qs = annotated
        eff_fields = tuple(extracted_fields)

    plan = target_qs._native_plan
    annotations: dict[str, AnnotationMeta] = target_qs._native_annotations
    keys, select_items, required_joins, tuple_packs, reason = build_native_select_fields_with_packs(
        target_qs._native_schema,
        eff_fields,
        annotations,
        filtered_relations=target_qs._native_filtered_relations,
    )

    if named and (reason is None and keys is not None):
        if len(set(keys)) != len(keys) or any(
            (not k.isidentifier()) or keyword.iskeyword(k) or k.startswith("_") for k in keys
        ):
            clone = self._chain()
            _materialize_django_query(clone, "has_unsupported_lookup")
            return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    if reason is not None or keys is None or select_items is None:
        if (
            _has_deferred_outer_annotations(target_qs)
            and eff_fields
            and all(isinstance(f, str) for f in eff_fields)
            and not (
                named
                and (
                    len(set(eff_fields)) != len(eff_fields)
                    or any(
                        (not k.isidentifier()) or keyword.iskeyword(k) or k.startswith("_")
                        for k in eff_fields
                    )
                )
            )
        ):
            next_ops = _validated_outer_ops(target_qs, "values", eff_fields)
            clone = _clone_native_queryset(target_qs, plan.clone_plan(), next_ops)
            mask_unselected_annotations(clone._native_annotations, eff_fields)
            clone._fields = eff_fields
            clone._iterable_class = iter_cls
            clone._native_select_keys = eff_fields
            clone._native_select_related = ()
            clone._native_has_outer_ref = True
            clone._native_state_mask |= _MASK_OUTER_REF | _MASK_OUTER_REF_DEFERRED
            return clone
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    if has_agg and (reason := post_agg_projection_fallback(
        select_items,
        target_qs._native_group_by,
        target_qs._native_schema,
        annotations,
        plan,
        target_qs._native_select_items,
        bool(target_qs._native_has_expr_order),
    )):
        clone = self._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    existing_mv: frozenset[str] = target_qs._native_multi_valued_joins
    if required_joins:
        plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
            plan, target_qs._native_joins, required_joins, existing_mv
        )
    else:
        plan_with_joins, merged_joins, merged_mv = plan, target_qs._native_joins, existing_mv
    all_cols = all(kind == "col" for kind, _ in select_items)
    if all_cols:
        col_refs = tuple(payload for _, payload in select_items)
        next_plan = plan_with_joins.with_select_columns(list(col_refs))
    else:
        col_refs = tuple(payload for kind, payload in select_items if kind == "col")
        next_plan = plan_with_joins.with_select_items(_to_rust_select_items(select_items))
    next_ops = _push_op(target_qs._native_ops, "values", eff_fields)
    previous_keys = target_qs._native_select_keys
    clone = _clone_native_queryset(target_qs, next_plan, next_ops)
    mask_unselected_annotations(clone._native_annotations, eff_fields)
    clone._fields = eff_fields
    clone._iterable_class = iter_cls
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_select_items = select_items
    clone._native_tuple_packs = tuple_packs
    if merged_joins:
        clone._native_joins = merged_joins
        clone._native_state_mask |= _MASK_JOINS
    clone._native_multi_valued_joins = merged_mv
    clone._native_select_related = ()
    if has_agg:
        _project_model_groups(target_qs, clone)
    return _project_ordering(_with_correlated_groups(clone, plan), previous_keys)


def _patched_getitem(self: QuerySet, k: int | slice) -> Any:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        if self._result_cache is not None:
            return self._result_cache[k]
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["__getitem__"](target, k)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["__getitem__"](self, k)
    if not isinstance(k, (int, slice)):
        raise TypeError(f"QuerySet indices must be integers or slices, not {type(k).__name__}.")
    if (isinstance(k, int) and k < 0) or (
        isinstance(k, slice)
        and ((k.start is not None and k.start < 0) or (k.stop is not None and k.stop < 0))
    ):
        raise ValueError("Negative indexing is not supported.")

    if self._result_cache is not None:
        return self._result_cache[k]

    if _ensure_native_combinator_plan(self) is not None:
        return apply_combinator_getitem(self, k)

    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_getitem(recovered, k)
        return _ORIG_METHODS["__getitem__"](self, k)

    if isinstance(k, slice):
        start = int(k.start) if k.start is not None else None
        stop = int(k.stop) if k.stop is not None else None
        next_plan = plan.with_slice(start, stop)
        next_ops = _push_op(self._native_ops, "slice", (start, stop))
        qs = _clone_native_queryset(self, next_plan, next_ops)
        return list(qs)[:: k.step] if k.step else qs

    next_plan = plan.with_slice(k, k + 1)
    next_ops = _push_op(self._native_ops, "slice", (k, k + 1))
    qs = _clone_native_queryset(self, next_plan, next_ops)
    qs._fetch_all()
    return qs._result_cache[0]


def _resolve_items_converters(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> tuple[list[bool], list[tuple[int, Any, list[Any]]], list[tuple[int, str]]]:
    cached_schema = None
    cache = None
    is_sqlite = conn.vendor == "sqlite"
    bool_mask: list[bool] = []
    converters: list[tuple[int, Any, list[Any]]] = []
    coercions: list[tuple[int, str]] = []

    for idx, (kind, payload) in enumerate(items):
        if kind == "col" or (
            kind == "expr" and payload[1].coerce_kind is None and payload[1].col_ref is not None
        ):
            join_key, col = payload if kind == "col" else payload[1].col_ref
            target_schema = schema if join_key is None else joins_by_key[join_key].target_schema
            if cached_schema is not target_schema:
                cache = get_converter_cache(target_schema, conn)
                cached_schema = target_schema
            is_bool, conv_entry = resolve_field_converter(target_schema, col, conn, cache)
            bool_mask.append(is_bool)
            if conv_entry is not None:
                col_expr, combined = conv_entry
                converters.append((idx, col_expr, combined))
        elif kind == "expr":
            _, scalar_meta = payload
            if (
                isinstance(scalar_meta.coerce_kind, tuple)
                and scalar_meta.coerce_kind[0] == "raw_sql"
            ):
                bool_mask.append(False)
                expr = scalar_meta.coerce_kind[1]
                combined = conn.ops.get_db_converters(expr) + expr.get_db_converters(conn)
                if combined:
                    converters.append((idx, expr, combined))
            elif scalar_meta.coerce_kind == "bool_cast":
                bool_mask.append(False)
                if is_sqlite:
                    coercions.append((idx, "bool_cast"))
            elif scalar_meta.coerce_kind == "bool" or (is_sqlite and scalar_meta.value_kind == "bool"):
                bool_mask.append(True)
            else:
                bool_mask.append(False)
                if isinstance(scalar_meta.coerce_kind, tuple):
                    coercions.append((idx, scalar_meta.coerce_kind))
                elif scalar_meta.coerce_kind in (
                    "int",
                    "float",
                    "str",
                    "json",
                    "json_key",
                    "json_array",
                ) or scalar_meta.coerce_kind in RICH_VALUE_KINDS:
                    coercions.append((idx, scalar_meta.coerce_kind))
                elif scalar_meta.coerce_kind is None and scalar_meta.value_kind == "json":
                    coercions.append((idx, "json_key"))
                elif scalar_meta.coerce_kind is None and scalar_meta.value_kind in RICH_VALUE_KINDS:
                    coercions.append((idx, scalar_meta.value_kind))
                elif not is_sqlite and scalar_meta.value_kind == "float":
                    coercions.append((idx, "float"))
        elif kind == "agg":
            agg_meta: AggMeta = payload
            if is_sqlite and agg_meta.coerce_kind == "bool_sqlite":
                bool_mask.append(True)
            else:
                bool_mask.append(False)
                if agg_meta.coerce_kind in (
                    "avg_float",
                    "sum_float",
                    "sum_int",
                    "float",
                    "int",
                    "str",
                    "json",
                    "json_key",
                    "json_array",
                    "bool",
                ) or agg_meta.coerce_kind in RICH_VALUE_KINDS:
                    coercions.append((idx, agg_meta.coerce_kind))
                elif not is_sqlite and agg_meta.coerce_kind == "count":
                    coercions.append((idx, agg_meta.coerce_kind))
        else:
            bool_mask.append(False)

    return bool_mask, converters, coercions


def _patched_prefetch_related(self: QuerySet, *lookups) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        return _ORIG_METHODS["prefetch_related"](target, *lookups)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["prefetch_related"](self, *lookups)
    if self._native_combinator_op is not None:
        check_not_supported_on_combinator(self, "prefetch_related")
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_prefetch_related(recovered, *lookups)
        return _ORIG_METHODS["prefetch_related"](self, *lookups)

    clone = _clone_native_queryset(self, plan, self._native_ops)
    if lookups == (None,):
        clone._prefetch_related_lookups = ()
    else:
        for lookup in lookups:
            if isinstance(lookup, Prefetch):
                lkp_str = lookup.prefetch_to
            else:
                lkp_str = lookup
            if not isinstance(lkp_str, str):
                # Delegate non-string lookups so Django raises its exact TypeError/AttributeError
                mat = self._chain()
                _materialize_django_query(mat, "has_joins_or_relations")
                return _ORIG_METHODS["prefetch_related"](mat, *lookups)
            if self._native_filtered_relations and lkp_str.split("__", 1)[0] in self._native_filtered_relations:
                raise ValueError("prefetch_related() is not supported with FilteredRelation.")
        clone._prefetch_related_lookups = clone._prefetch_related_lookups + lookups
    return clone


def _patched_prefetch_related_objects(self: QuerySet) -> None:
    if _shadow.use_stock_for_single_read():
        with _shadow.force_stock_context():
            _ORIG_METHODS["_prefetch_related_objects"](self)
        return
    if not _FAST_NATIVE_OK and _should_bypass_unprobed_read():
        _ORIG_METHODS["_prefetch_related_objects"](self)
        return
    if self._fields is not None or self._iterable_class is not ModelIterable:
        _ORIG_METHODS["_prefetch_related_objects"](self)
        return
    if not self._result_cache or not self._prefetch_related_lookups:
        self._prefetch_done = True
        return
    try:
        run_native_prefetch_related(
            self._result_cache, tuple(self._prefetch_related_lookups), _resolve_qs_db(self)
        )
        self._prefetch_done = True
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("_prefetch_related_objects", self.model, exc)
        with _fail_open_stock_context():
            _ORIG_METHODS["_prefetch_related_objects"](self)


def _patched_prefetch_related_objects_fn(model_instances, *related_lookups) -> None:
    if _shadow.use_stock_for_single_read():
        with _shadow.force_stock_context():
            _ORIG_PREFETCH_FUNCS["query"](model_instances, *related_lookups)
        return
    if _PREFETCH_GUARD.get() or (not _FAST_NATIVE_OK and _should_bypass_unprobed_read()):
        _ORIG_PREFETCH_FUNCS["query"](model_instances, *related_lookups)
        return
    native_prefetch_related_objects(model_instances, *related_lookups)


def _resolve_mti_reverse_deferred_projection(
    schema: ModelNativeSchema,
    deferred: tuple[frozenset[str], bool],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    *,
    select_related_restricted: bool = True,
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[bool, tuple[Any, ...] | None, dict[str, tuple[Any, ...]] | None]:
    _, is_defer = deferred
    ok_mask, select_mask = _build_defer_select_mask_tree(
        schema.model, deferred, filtered_relations
    )
    if not ok_mask:
        return False, None, None
    if not select_mask:
        return (
            True,
            schema.concrete_fields,
            {jk: joins_by_key[jk].target_schema.concrete_fields for jk in select_related_keys},
        )
    base_specs = tuple(s for s in schema.concrete_fields if s.field in select_mask)
    base_attnames = {s.attname for s in base_specs}
    if any(pks.attname not in base_attnames for pks in schema.pk_specs):
        return False, None, None

    mask_by_join_key: dict[str, dict[Any, Any]] = {}
    specs_by_jk: dict[str | None, tuple[Any, ...]] = {None: base_specs}
    rel_specs_by_key: dict[str, tuple[Any, ...]] = {}
    active_fr = filtered_relations or {}

    for jk in select_related_keys:
        edge = joins_by_key[jk]
        parent_jk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
        if parent_jk is None:
            parent_opts = schema.model._meta
            parent_mask = select_mask
        else:
            parent_opts = joins_by_key[parent_jk].target_schema.model._meta
            parent_mask = mask_by_join_key.get(parent_jk, {})

        if parent_jk is None and jk in active_fr:
            fr_meta = active_fr[jk]
            if len(fr_meta.edges) != 1:
                return False, None, None
            rel_field = parent_opts.get_field(fr_meta.relation_name)
            rel_mask = parent_mask.get((jk, rel_field)) or {}
        else:
            seg = jk.rsplit("__", 1)[-1]
            try:
                rel_field = _lookup_defer_parent_rel(parent_opts, seg)
            except FieldDoesNotExist:
                return False, None, None
            if select_related_restricted and parent_mask and rel_field not in parent_mask:
                raise FieldError(
                    f"Field {rel_field.model._meta.object_name}.{rel_field.name} cannot be both "
                    "deferred and traversed using select_related at the same time."
                )
            rel_mask = parent_mask.get(rel_field) or {}

        mask_by_join_key[jk] = rel_mask
        t_schema = edge.target_schema
        if edge.is_parent_link_reverse:
            parent_schema = schema if parent_jk is None else joins_by_key[parent_jk].target_schema
            parent_field_objs = {s.field for s in parent_schema.concrete_fields}
            selected_field_set = {s.field for s in specs_by_jk.get(parent_jk, ())}
            for s in t_schema.concrete_fields:
                if s.field not in parent_field_objs and (not rel_mask or s.field in rel_mask):
                    selected_field_set.add(s.field)
            t_specs = tuple(s for s in t_schema.concrete_fields if s.field in selected_field_set)
            t_attnames = {s.attname for s in t_specs}
            if any(pks.attname not in t_attnames for pks in t_schema.pk_specs):
                return False, None, None
        elif not rel_mask:
            t_specs = t_schema.concrete_fields
        else:
            selected_field_set = {s.field for s in t_schema.concrete_fields if s.field in rel_mask}
            t_specs = tuple(s for s in t_schema.concrete_fields if s.field in selected_field_set)
            t_attnames = {s.attname for s in t_specs}
            if any(pks.attname not in t_attnames for pks in t_schema.pk_specs):
                return False, None, None
        rel_specs_by_key[jk] = t_specs
        specs_by_jk[jk] = t_specs

    return True, base_specs, rel_specs_by_key


def _resolve_deferred_projection(
    schema: ModelNativeSchema,
    deferred: tuple[frozenset[str], bool],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    *,
    select_related_restricted: bool = True,
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[bool, tuple[Any, ...] | None, dict[str, tuple[Any, ...]] | None]:
    if (
        bool(deferred[0])
        and select_related_keys
        and any(joins_by_key[jk].is_parent_link_reverse for jk in select_related_keys)
    ):
        return _resolve_mti_reverse_deferred_projection(
            schema,
            deferred,
            select_related_keys,
            joins_by_key,
            select_related_restricted=select_related_restricted,
            filtered_relations=filtered_relations,
        )
    return _resolve_related_deferred_projection(
        schema,
        deferred,
        select_related_keys,
        joins_by_key,
        select_related_restricted=select_related_restricted,
        filtered_relations=filtered_relations,
    )


def _resolve_for_update_exec(
    for_update: tuple[bool, bool, tuple[str, ...], bool] | None,
    conn: Any,
    iterable_cls: Any,
    plan: NativeQueryPlan,
    select_related_keys: tuple[str, ...],
    *,
    schema: ModelNativeSchema | None = None,
    select_items: tuple[tuple[str, Any], ...] = (),
    joins_by_key: dict[str, JoinEdge] | None = None,
    for_exists: bool = False,
) -> tuple[bool, tuple[bool, bool, bool, list[str | None]] | None, str | None]:
    if for_update is None or not conn.features.has_select_for_update:
        return True, None, None
    if conn.get_autocommit() and conn.features.supports_transactions:
        raise TransactionManagementError(
            "select_for_update cannot be used outside of a transaction."
        )
    if conn.features.for_update_after_from:
        return False, None, "has_annotations_or_expressions"
    if (plan.is_sliced() or for_exists) and not conn.features.supports_select_for_update_with_limit:
        raise NotSupportedError(
            "LIMIT/OFFSET is not supported with select_for_update on this database backend."
        )
    if plan.has_group_by() or plan.is_distinct() or plan.has_distinct_on():
        return False, None, "has_annotations_or_expressions"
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
                    if conn.queries_logged and joins_by_key is not None:
                        edge = joins_by_key.get(name)
                        if edge is not None and edge.target_schema.is_mti:
                            return False, None, "model_inheritance_or_proxy"
                    of_join_keys.append(name)
                else:
                    return False, None, "has_joins_or_relations"
        elif iterable_cls in (
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            if schema is None or schema.is_mti:
                return False, None, "has_annotations_or_expressions"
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
            return False, None, "has_annotations_or_expressions"
    return True, (nowait, skip_locked, no_key, of_join_keys), None


def _apply_debug_values_aliases(
    qs: QuerySet,
    exec_plan: NativeQueryPlan,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
) -> NativeQueryPlan:
    if exec_plan.has_qualify():
        return exec_plan
    select_keys = qs._native_select_keys
    if not select_keys or len(select_keys) != len(exec_items):
        return exec_plan
    explicit_fields = bool(qs._fields)
    if explicit_fields:
        if not any(kind == "col" for kind, _ in exec_items):
            return exec_plan
    elif not (
        joins_by_key
        and any(kind == "col" and payload[0] is not None for kind, payload in exec_items)
    ):
        return exec_plan
    debug_rust_items: list[tuple[str, Any]] = []
    for idx, (kind, payload) in enumerate(exec_items):
        if kind == "col" and (explicit_fields or payload[0] is not None):
            jk, col = payload
            debug_rust_items.append(
                ("expr", (select_keys[idx], NativeExpr.col(col, jk)))
            )
        elif kind == "col":
            debug_rust_items.append(("col", payload))
        elif kind == "expr":
            alias, scalar_meta = payload
            debug_rust_items.append(("expr", (alias, scalar_meta.native_expr)))
        elif kind == "agg":
            debug_rust_items.append(("agg", payload.native_agg))
    return exec_plan.with_debug_select_items(debug_rust_items)


def _execute_native_fetch_results(
    self: QuerySet,
    plan: NativeQueryPlan,
    conn: Any,
    base_specs: tuple[Any, ...] | None,
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None,
    selected_annotations: dict[str, AnnotationMeta],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    deferred: tuple[frozenset[str], bool],
    *,
    db_alias: str | None = None,
    limit_one_spec: tuple[tuple[str | None, str, bool] | None, bool] | None = None,
) -> list[Any]:
    schema = self._native_schema
    iterable_cls = self._iterable_class
    is_sqlite = conn.vendor == "sqlite"
    if db_alias is None:
        db_alias = conn.alias

    rel_offsets: list[tuple[str, JoinEdge, int, int | None, tuple[Any, ...]]] = []
    ann_aliases: tuple[str, ...] = ()
    is_deferred_active = bool(deferred[0])
    defer_debug_aliases = False
    sr_col_refs: list[tuple[str | None, str]] | None = None

    if iterable_cls is ModelIterable:
        assert base_specs is not None and rel_specs_by_key is not None
        has_mti_sr_target = bool(
            select_related_keys
            and any(joins_by_key[jk].target_schema.is_mti for jk in select_related_keys)
        )
        if (
            select_related_keys
            and not has_mti_sr_target
            and not selected_annotations
            and not is_deferred_active
            and not plan.has_group_by()
        ):
            sr_col_refs = list(schema.select_refs)
            key_to_rel_idx: dict[str, int] = {}
            for idx, join_key in enumerate(select_related_keys):
                edge = joins_by_key[join_key]
                key_to_rel_idx[join_key] = idx
                logical_pjk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
                parent_rel_idx = (
                    None
                    if logical_pjk is None
                    else key_to_rel_idx.get(logical_pjk)
                )
                col_start = len(sr_col_refs)
                t_specs = rel_specs_by_key[join_key]
                rel_offsets.append((join_key, edge, col_start, parent_rel_idx, t_specs))
                for t_spec in t_specs:
                    sr_col_refs.append((join_key, t_spec.column))
            exec_items: tuple[tuple[str, Any], ...] = ()
            exec_plan = plan.with_select_columns(sr_col_refs)
        elif selected_annotations or select_related_keys or is_deferred_active:
            model_items: list[tuple[str, Any]] = [
                ("col", (spec.parent_join_key, spec.column)) for spec in base_specs
            ]
            ann_names_list: list[str] = []
            for alias, ann in selected_annotations.items():
                ann_names_list.append(alias)
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            ann_aliases = tuple(ann_names_list)

            key_to_rel_idx = {}
            extra_group_cols: list[tuple[str | None, str]] = []
            for idx, join_key in enumerate(select_related_keys):
                edge = joins_by_key[join_key]
                key_to_rel_idx[join_key] = idx
                logical_pjk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
                parent_rel_idx = (
                    None
                    if logical_pjk is None
                    else key_to_rel_idx.get(logical_pjk)
                )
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
                has_expr_gb = any(k == "expr" for k, _ in self._native_group_by)
                if extra_group_cols or has_expr_gb:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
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
                        full_group_items: list[tuple[str, Any]] = [
                            ("col", ref) for ref in selected_base
                        ]
                        seen_g_cols = set(selected_base)
                        for k, p in self._native_group_by:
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
                        full_group_items = list(self._native_group_by)
                        seen_g_cols = {p for k, p in self._native_group_by if k == "col"}
                    for g_col in extra_group_cols:
                        if g_col not in seen_g_cols:
                            seen_g_cols.add(g_col)
                            full_group_items.append(("col", g_col))
                    exec_plan = exec_plan.with_group_by_items(
                        _group_by_items_to_rust(full_group_items, joins_by_key)
                    )
                else:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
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
                        full_group = list(selected_base)
                        for k, p in self._native_group_by:
                            if (
                                k == "col"
                                and p[0] not in mti_keys
                                and p[0] not in rel_key_set
                                and p not in full_group
                            ):
                                full_group.append(p)
                    else:
                        full_group = [
                            p for k, p in self._native_group_by if k == "col"
                        ] or [(spec.parent_join_key, spec.column) for spec in base_specs]
                    for g_col in extra_group_cols:
                        if g_col not in full_group:
                            full_group.append(g_col)
                    exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_items = ()
            exec_plan = plan
    else:
        exec_items = self._native_select_items
        exec_plan = plan
        if self._native_tuple_packs is None:
            defer_debug_aliases = not (
                schema.default_ordering_edges or self._native_order_joins
                or self._native_annotations or for_update_args is not None
            )
            if not defer_debug_aliases and is_debug_or_logged(conn):
                exec_plan = _apply_debug_values_aliases(self, exec_plan, exec_items, joins_by_key)

    if (
        schema.default_ordering_edges
        and not self._native_order_explicit
        and (limit_one_spec is None or limit_one_spec[0] is None)
    ) or self._native_order_joins:
        exec_plan, joins_by_key = attach_default_ordering_joins(
            exec_plan,
            schema,
            joins_by_key,
            self._native_order_explicit,
            self._native_order_joins,
        )

    if for_update_args is not None:
        fu_nowait, fu_skip, fu_nokey, fu_of = for_update_args
        exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)

    exec_plan = _prepare_function_plan(exec_plan, conn)
    fetch_mode = getattr(self, "_fetch_mode", None) if HAS_FETCH_MODES else None

    use_rust_hydrate = True
    if iterable_cls is ModelIterable:
        use_rust_hydrate = can_hydrate_model_natively(schema) and (
            not select_related_keys
            or all(
                can_hydrate_model_natively(joins_by_key[jk].target_schema)
                for jk in select_related_keys
            )
        )

    tuple_packs = self._native_tuple_packs
    wire_fallback = None
    if tuple_packs is None:
        if iterable_cls is FlatValuesListIterable or iterable_cls is ValuesListIterable:
            wire_ok, wire_result = try_execute_wire_plan_values_list(
                conn, schema, exec_items, joins_by_key, exec_plan,
                iterable_cls is FlatValuesListIterable, limit_one_spec,
            )
        else:
            wire_ok, wire_result = try_execute_wire_plan_select(
                self,
                conn,
                schema,
                iterable_cls,
                exec_plan,
                exec_items,
                joins_by_key,
                ann_aliases,
                rel_offsets,
                can_hydrate_natively=use_rust_hydrate,
                is_deferred_active=is_deferred_active,
                db_alias=db_alias,
                limit_one_spec=limit_one_spec,
                fetch_mode=fetch_mode,
            )
        if wire_ok:
            if iterable_cls is ModelIterable and self._known_related_objects and wire_result:
                _apply_known_related_objects(self, wire_result)
            record_native_execution()
            return wire_result
        wire_fallback = wire_result
        if defer_debug_aliases and is_debug_or_logged(conn):
            exec_plan = _apply_debug_values_aliases(self, exec_plan, exec_items, joins_by_key)

    if limit_one_spec is not None:
        is_empty, sql_str, params = exec_plan.compile_select_limit_one(
            conn.vendor, limit_one_spec[0], limit_one_spec[1]
        )
    else:
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return []

    if wire_fallback is not None:
        record_wire_fallback(wire_fallback)
    elif tuple_packs is None:
        wire_ok, wire_result = try_execute_wire_select(
            self,
            conn,
            schema,
            iterable_cls,
            sql_str,
            params,
            exec_items,
            joins_by_key,
            ann_aliases,
            rel_offsets,
            can_hydrate_natively=use_rust_hydrate,
            is_deferred_active=is_deferred_active,
            db_alias=db_alias,
            fetch_mode=fetch_mode,
        )
        if wire_ok:
            if iterable_cls is ModelIterable and self._known_related_objects and wire_result:
                _apply_known_related_objects(self, wire_result)
            record_native_execution()
            return wire_result

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        rows = cursor.fetchall()

    if (
        iterable_cls is ModelIterable
        and not selected_annotations
        and not select_related_keys
        and not is_deferred_active
    ):
        bool_mask_t, converters = resolve_colref_converters(
            schema, self._native_select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        coercions: list[tuple[int, str]] = []
    else:
        if sr_col_refs is not None and not exec_items:
            exec_items = tuple(("col", ref) for ref in sr_col_refs)
        bool_mask, converters, coercions = _resolve_items_converters(
            schema, exec_items, joins_by_key, conn
        )

    if converters:
        rows = apply_row_converters(rows, converters, conn)
    if coercions:
        rows = apply_row_coercions(rows, coercions, is_sqlite, conn=conn)

    if iterable_cls is ModelIterable:
        assert base_specs is not None
        base_field_attnames = (
            tuple(s.attname for s in base_specs) if is_deferred_active else schema.attnames
        )
        base_attnames = base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
        rel_payload: list[Any] = []
        base_bool: list[bool] = bool_mask
        if rel_offsets:
            base_len = len(base_attnames)
            base_bool = bool_mask[:base_len]
            for join_key, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
                target_schema = edge.target_schema
                t_len = len(t_specs)
                t_bool = bool_mask[col_start : col_start + t_len]
                t_attnames = tuple(s.attname for s in t_specs)
                t_pk_idx = next(
                    i for i, s in enumerate(t_specs) if s.attname == target_schema.pk_spec.attname
                )
                rel_payload.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        t_attnames,
                        t_bool,
                        col_start,
                        col_start + t_pk_idx,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
        if not use_rust_hydrate:
            results: list[Any] = hydrate_models_from_db(
                self.model,
                db_alias,
                base_field_attnames,
                bool_mask,
                rows,
                ann_aliases=ann_aliases,
                rel_payload=rel_payload if rel_payload else None,
                fetch_mode=fetch_mode,
            )
        elif rel_payload:
            results = hydrate_models_with_relations(
                self.model,
                ModelState,
                db_alias,
                base_attnames,
                base_bool,
                rel_payload,
                rows,
            )
            apply_fetch_mode_to_models(
                results,
                fetch_mode,
                tuple((rp[0], rp[7]) for rp in rel_payload),
            )
        else:
            results = hydrate_models(
                self.model,
                ModelState,
                db_alias,
                base_attnames,
                bool_mask,
                rows,
            )
            apply_fetch_mode_to_models(results, fetch_mode)
        if self._known_related_objects and results:
            _apply_known_related_objects(self, results)
    elif tuple_packs is not None:
        bool_indices = tuple(i for i, b in enumerate(bool_mask) if b)
        packed_rows: list[Any] = []
        if iterable_cls is ValuesIterable:
            pack_keys = tuple(k for k, _ in tuple_packs)
            pack_specs = tuple(sp for _, sp in tuple_packs)
            for row in rows:
                if bool_indices:
                    r_list = list(row)
                    for bi in bool_indices:
                        v = r_list[bi]
                        if v in (1, 0):
                            r_list[bi] = bool(v)
                    row = tuple(r_list)
                packed_rows.append(
                    {
                        k: (tuple(row[i] for i in sp) if type(sp) is tuple else row[sp])
                        for k, sp in zip(pack_keys, pack_specs)
                    }
                )
        elif iterable_cls is FlatValuesListIterable:
            sp0 = tuple_packs[0][1]
            for row in rows:
                if bool_indices:
                    r_list = list(row)
                    for bi in bool_indices:
                        v = r_list[bi]
                        if v in (1, 0):
                            r_list[bi] = bool(v)
                    row = tuple(r_list)
                packed_rows.append(tuple(row[i] for i in sp0) if type(sp0) is tuple else row[sp0])
        elif iterable_cls is NamedValuesListIterable:
            tuple_cls = create_namedtuple_class(*self._native_select_keys)
            pack_specs = tuple(sp for _, sp in tuple_packs)
            for row in rows:
                if bool_indices:
                    r_list = list(row)
                    for bi in bool_indices:
                        v = r_list[bi]
                        if v in (1, 0):
                            r_list[bi] = bool(v)
                    row = tuple(r_list)
                packed_rows.append(
                    tuple_cls(
                        *(tuple(row[i] for i in sp) if type(sp) is tuple else row[sp] for sp in pack_specs)
                    )
                )
        else:
            pack_specs = tuple(sp for _, sp in tuple_packs)
            for row in rows:
                if bool_indices:
                    r_list = list(row)
                    for bi in bool_indices:
                        v = r_list[bi]
                        if v in (1, 0):
                            r_list[bi] = bool(v)
                    row = tuple(r_list)
                packed_rows.append(
                    tuple(
                        tuple(row[i] for i in sp) if type(sp) is tuple else row[sp]
                        for sp in pack_specs
                    )
                )
        results = packed_rows
    elif iterable_cls is ValuesIterable:
        results = hydrate_values(
            self._native_select_keys,
            bool_mask,
            rows,
        )
    elif iterable_cls is FlatValuesListIterable:
        results = hydrate_values_list(bool_mask, True, rows)
    elif iterable_cls is NamedValuesListIterable:
        tuple_cls = create_namedtuple_class(*self._native_select_keys)
        results = hydrate_named_values_list(tuple_cls, bool_mask, rows)
    else:
        results = hydrate_values_list(bool_mask, False, rows)

    record_native_execution()
    return results


def _execute_native_fetch(
    self: QuerySet,
    plan: NativeQueryPlan,
    conn: Any,
    base_specs: tuple[Any, ...] | None,
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None,
    selected_annotations: dict[str, AnnotationMeta],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    deferred: tuple[frozenset[str], bool],
    *,
    db_alias: str | None = None,
) -> None:
    self._result_cache = _execute_native_fetch_results(
        self,
        plan,
        conn,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        selected_annotations,
        select_related_keys,
        joins_by_key,
        deferred,
        db_alias=db_alias,
    )
    if self._prefetch_related_lookups and not self._prefetch_done:
        self._prefetch_related_objects()


def _fetch_prefetch_on_alias(qs: QuerySet, blocked: frozenset[str], fetch: Any) -> bool:
    alias = qs.db
    if alias in blocked:
        raise NotSupportedError(
            f"prefetch_related() cannot fall back to a separate connection on {alias!r}."
        )
    if qs._db is not None or alias is None:
        return False
    qs._db = alias
    try:
        fetch(qs)
    finally:
        qs._db = None
    return True


def _patched_fetch_all(self: QuerySet) -> None:
    if self._result_cache is not None:
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()
        return

    if blocked := _PREFETCH_GUARD.get():
        if _fetch_prefetch_on_alias(self, blocked, _patched_fetch_all):
            return

    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        _ORIG_METHODS["_fetch_all"](self)
        return

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            if self._query is not None and not is_tracked_query(self._query):
                _ORIG_METHODS["_fetch_all"](self)
                return
            stock_qs = _build_stock_queryset_for_read(self, _bypass_reason())
            with _fail_open_stock_context():
                _ORIG_METHODS["_fetch_all"](stock_qs)
            self._result_cache = stock_qs._result_cache
            self._prefetch_done = stock_qs._prefetch_done
            return

    try:
        _patched_fetch_all_impl(self)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("_fetch_all", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            _ORIG_METHODS["_fetch_all"](stock_qs)
        self._result_cache = stock_qs._result_cache
        self._prefetch_done = stock_qs._prefetch_done
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _can_repeat_selection(model: type[models.Model] | None, related: Any = None) -> bool:
    schema = get_native_schema(model)
    if (
        schema is None
        or schema.custom_converter_columns
        or not can_hydrate_model_natively(schema)
        or related is True
    ):
        return False
    if related:
        for name, nested in related.items():
            try:
                target = model._meta.get_field(name).related_model
            except FieldDoesNotExist:
                return False
            if not _can_repeat_selection(target, nested):
                return False
    return True


def _can_repeat_model_fetch(qs: QuerySet) -> bool:
    query = qs._query
    related = query.select_related if query is not None and not is_tracked_query(query) else None
    if not _can_repeat_selection(qs.model, related):
        return False
    for edge in getattr(qs, "_native_related_joins", {}).values():
        if edge.target_schema.custom_converter_columns or not can_hydrate_model_natively(edge.target_schema):
            return False
    aliases = {}
    for lookup in qs._prefetch_related_lookups:
        if isinstance(lookup, Prefetch):
            if lookup.queryset is not None and (
                not _can_repeat_query_sql(lookup.queryset) or not _can_repeat_model_fetch(lookup.queryset)
            ):
                return False
            path = lookup.prefetch_through
        else:
            path = lookup
        if not isinstance(path, str):
            return False
        model = qs.model
        prefix = ()
        for part in path.split("__"):
            prefix += (part,)
            if prefix in aliases:
                model = aliases[prefix]
                continue
            try:
                model = model._meta.get_field(part).related_model
            except FieldDoesNotExist:
                return False
            if not _can_repeat_selection(model) or not has_standard_manager(model):
                return False
        if isinstance(lookup, Prefetch) and lookup.to_attr:
            aliases[tuple(lookup.prefetch_to.split("__"))] = model
    return True


_NON_REPEATABLE_FUNCTIONS = FUNCTION_RAW_SQL | FUNCTION_VOLATILE | FUNCTION_UUID4 | FUNCTION_UUID7


def _can_repeat_query_sql(qs: QuerySet) -> bool:
    plan = qs._native_combinator_plan or qs._native_plan
    if plan is None or (qs._query is not None and not is_tracked_query(qs._query)):
        return can_recover_queryset(qs, allow_cached=True) is not None
    if qs._native_raw_sqls or qs._native_order_raw_sqls or plan.function_flags() & _NON_REPEATABLE_FUNCTIONS:
        return False
    for annotation in qs._native_annotations.values():
        if annotation.scalar is not None and annotation.scalar.native_expr.function_flags() & _NON_REPEATABLE_FUNCTIONS:
            return False
        if annotation.agg is not None and annotation.agg.native_agg.function_flags() & _NON_REPEATABLE_FUNCTIONS:
            return False
    return True


def _selected_column_refs(qs: QuerySet) -> Iterator[tuple[str | None, str]]:
    if qs._iterable_class is ModelIterable:
        for annotation in qs._native_annotations.values():
            scalar = annotation.scalar
            if annotation.selected and scalar is not None and scalar.col_ref is not None:
                yield scalar.col_ref
        return
    for kind, payload in qs._native_select_items:
        if kind == "col":
            yield payload
        elif kind == "expr" and payload[1].col_ref is not None:
            yield payload[1].col_ref


def _can_repeat_fetch(qs: QuerySet) -> bool:
    if not _can_repeat_query_sql(qs):
        return False
    if qs._iterable_class is ModelIterable and not _can_repeat_model_fetch(qs):
        return False
    schema = qs._native_schema
    if schema is None:
        return False
    joins = qs._native_joins
    if not schema.custom_converter_columns and not joins:
        return True
    for key, column in _selected_column_refs(qs):
        target = schema if key is None else joins[key].target_schema
        if column in target.custom_converter_columns:
            return False
    return True


def _read_action(
    qs: QuerySet, aggregates: Sequence[AggregateItemMeta] = (), *, fetch: bool = False
) -> str | _shadow._ShadowConfig:
    action = _shadow.decide_shadow_action()
    if action == "stock_only" or (action == "native_only" and not _FAIL_OPEN_ENABLED):
        return action
    if not (_can_repeat_fetch(qs) if fetch else _can_repeat_query_sql(qs)):
        return "stock_only"
    for item in aggregates:
        expr = item.native_agg if item.kind == "agg" else item.native_expr
        if expr is not None and expr.function_flags() & _NON_REPEATABLE_FUNCTIONS:
            return "stock_only"
    return action


@contextmanager
def _stock_read(qs: QuerySet) -> Iterator[QuerySet]:
    if not _shadow._SHADOW_ENABLED:
        with _fail_open_stock_context():
            stock_qs = _build_stock_queryset_for_read(qs, "fail_open")
            if qs._native_plan is not None:
                stock_qs._query = with_native_join_guards(stock_qs._query)
            yield stock_qs
        return
    stock_qs = qs._clone()
    with _shadow.force_stock_context():
        if stock_qs._query is None:
            _materialize_django_query(stock_qs, "shadow_check")
        if qs._native_plan is not None and not _shadow.use_stock_by_default():
            stock_qs._query = with_native_join_guards(stock_qs._query)
        yield stock_qs


def _patched_fetch_all_impl(self: QuerySet) -> None:
    if _ensure_native_combinator_plan(self) is not None:
        if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
            action = _read_action(self, fetch=True)
            if action == "stock_only":
                with _stock_read(self) as stock_qs:
                    _ORIG_METHODS["_fetch_all"](stock_qs)
                self._result_cache = stock_qs._result_cache
                self._prefetch_done = stock_qs._prefetch_done
                return
            if isinstance(action, _shadow._ShadowConfig):
                native_qs = self._clone()
                stock_qs = self._clone()
                native_res: Any = None
                native_err: BaseException | None = None
                stock_res: Any = None
                stock_err: BaseException | None = None
                with _shadow.enter_shadow_context():
                    t0 = time.perf_counter_ns()
                    try:
                        with _shadow.isolate_native_read(_resolve_qs_db(self)):
                            execute_combinator_fetch(
                                native_qs,
                                _ORIG_METHODS["_fetch_all"],
                                _resolve_items_converters,
                                apply_row_converters,
                                apply_row_coercions,
                            )
                            native_res = native_qs._result_cache
                    except Exception as exc:
                        native_err = exc
                    native_us = (time.perf_counter_ns() - t0) / 1000.0
                    with _shadow.force_stock_context():
                        s0 = time.perf_counter_ns()
                        try:
                            if stock_qs._query is None:
                                _materialize_django_query(stock_qs, "shadow_check")
                            _ORIG_METHODS["_fetch_all"](stock_qs)
                            stock_res = stock_qs._result_cache
                        except Exception as exc:
                            stock_err = exc
                        stock_us = (time.perf_counter_ns() - s0) / 1000.0
                chosen, use_native = _shadow.record_and_select_result(
                    cfg=action,
                    operation="_fetch_all",
                    model_label=self.model._meta.label,
                    stock_result=stock_res,
                    stock_error=stock_err,
                    native_result=native_res,
                    native_error=native_err,
                    stock_us=stock_us,
                    native_us=native_us,
                )
                self._result_cache = chosen
                self._prefetch_done = (
                    native_qs._prefetch_done if use_native else stock_qs._prefetch_done
                )
                return
        execute_combinator_fetch(
            self,
            _ORIG_METHODS["_fetch_all"],
            _resolve_items_converters,
            apply_row_converters,
            apply_row_coercions,
        )
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return

    db_alias = _resolve_qs_db(self)
    ok, reason, conn = _can_execute_plan(self, db_alias=db_alias)
    select_related_keys: tuple[str, ...] = self._native_select_related
    joins_by_key: dict[str, JoinEdge] = self._native_joins
    annotations: dict[str, AnnotationMeta] = self._native_annotations
    selected_annotations = (
        {k: v for k, v in annotations.items() if v.selected} if annotations else _EMPTY_DICT
    )
    has_expr_order: bool = self._native_has_expr_order
    deferred: tuple[frozenset[str], bool] = self._native_deferred
    for_update = self._native_for_update

    base_specs: tuple[Any, ...] | None = None
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None = None
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None = None

    if ok:
        plan_check: NativeQueryPlan = self._native_plan
        if select_related_keys:
            plan_check, joins_by_key = attach_select_related_joins(self, plan_check, joins_by_key)
        iterable_cls = self._iterable_class
        schema: ModelNativeSchema = self._native_schema
        if plan_check.has_distinct_on():
            validate_distinct_projection(self)
            if plan_check.is_known_empty():
                validate_deferred_fields(self, include_related=True)
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                self._result_cache = []
                if self._prefetch_related_lookups and not self._prefetch_done:
                    self._prefetch_related_objects()
                return
            if not conn.features.can_distinct_on_fields:
                raise NotSupportedError(
                    "DISTINCT ON fields is not supported by this database backend"
                )
            if plan_check.has_group_by() or self._native_has_agg_annotations:
                _raise_django_api_error(
                    NotImplementedError("annotate() + distinct(fields) is not implemented.")
                )
        if ok and for_update is not None:
            ok_fu, for_update_args, fu_reason = _resolve_for_update_exec(
                for_update,
                conn,
                iterable_cls,
                plan_check,
                select_related_keys,
                schema=schema,
                select_items=self._native_select_items,
                joins_by_key=joins_by_key,
            )
            if not ok_fu:
                ok = False
                reason = fu_reason
        if ok and iterable_cls is ModelIterable:
            if not deferred[0] and not select_related_keys:
                base_specs, rel_specs_by_key = schema.concrete_fields, _EMPTY_DICT
            else:
                ok_def, base_specs, rel_specs_by_key = _resolve_deferred_projection(
                    schema,
                    deferred,
                    select_related_keys,
                    joins_by_key,
                    select_related_restricted=self._native_select_related_restricted,
                    filtered_relations=self._native_filtered_relations,
                )
                if not ok_def:
                    ok = False
                    reason = "has_unsupported_lookup"
        elif ok and iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"

    if not ok:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            _patched_fetch_all_impl(recovered)
            self._result_cache = recovered._result_cache
            self._prefetch_done = recovered._prefetch_done
            return
        record_fallback_execution(reason or "direct_query_access")
        _ORIG_METHODS["_fetch_all"](self)
        return

    if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
        action = _read_action(self, fetch=True)
        if action == "stock_only":
            with _stock_read(self) as stock_qs:
                _ORIG_METHODS["_fetch_all"](stock_qs)
            self._result_cache = stock_qs._result_cache
            self._prefetch_done = stock_qs._prefetch_done
            return
        if isinstance(action, _shadow._ShadowConfig):
            native_qs = self._clone()
            stock_qs = self._clone()
            native_res = None
            native_err = None
            stock_res = None
            stock_err = None
            with _shadow.enter_shadow_context():
                t0 = time.perf_counter_ns()
                try:
                    with _shadow.isolate_native_read(db_alias):
                        _execute_native_fetch(
                            native_qs,
                            plan_check,
                            conn,
                            base_specs,
                            rel_specs_by_key,
                            for_update_args,
                            selected_annotations,
                            select_related_keys,
                            joins_by_key,
                            deferred,
                        )
                        native_res = native_qs._result_cache
                except Exception as exc:
                    native_err = exc
                native_us = (time.perf_counter_ns() - t0) / 1000.0
                with _shadow.force_stock_context():
                    s0 = time.perf_counter_ns()
                    try:
                        if stock_qs._query is None:
                            _materialize_django_query(stock_qs, "shadow_check")
                        _ORIG_METHODS["_fetch_all"](stock_qs)
                        stock_res = stock_qs._result_cache
                    except Exception as exc:
                        stock_err = exc
                    stock_us = (time.perf_counter_ns() - s0) / 1000.0
            chosen, use_native = _shadow.record_and_select_result(
                cfg=action,
                operation="_fetch_all",
                model_label=self.model._meta.label,
                stock_result=stock_res,
                stock_error=stock_err,
                native_result=native_res,
                native_error=native_err,
                stock_us=stock_us,
                native_us=native_us,
            )
            self._result_cache = chosen
            self._prefetch_done = (
                native_qs._prefetch_done if use_native else stock_qs._prefetch_done
            )
            return

    _execute_native_fetch(
        self,
        plan_check,
        conn,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        selected_annotations,
        select_related_keys,
        joins_by_key,
        deferred,
        db_alias=db_alias,
    )
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()


def _patched_iterator(self: QuerySet, chunk_size=None):
    if chunk_size is None:
        if self._prefetch_related_lookups:
            raise ValueError(
                "chunk_size must be provided when using QuerySet.iterator() after "
                "prefetch_related()."
            )
    elif chunk_size <= 0:
        raise ValueError("Chunk size must be strictly positive.")

    return _iterate_queryset(self, chunk_size, _ORIG_METHODS["iterator"])


def _iterate_queryset(self: QuerySet, chunk_size: int | None, orig_iterator: Any) -> Iterator[Any]:
    import sys

    if not is_installed():
        yield from orig_iterator(self, chunk_size=chunk_size)
        return
    if _shadow.use_stock_for_single_read():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        stream = orig_iterator(self, chunk_size=chunk_size)
        if not self._prefetch_related_lookups:
            yield from stream
            return
        with closing(stream):
            while True:
                with _shadow.force_stock_context():
                    item = next(stream, _UNSET)
                if item is _UNSET:
                    return
                yield item

    if not _FAST_NATIVE_OK and _should_bypass_unprobed_read():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        yield from orig_iterator(target, chunk_size=chunk_size)
        return

    if self._native_tuple_packs is not None:
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "has_joins_or_relations")
        yield from orig_iterator(self, chunk_size=chunk_size)
        return

    recovered = _try_recover_clean_clone(self)
    target_qs = recovered if recovered is not None else self
    yield from native_queryset_iterator(target_qs, chunk_size, orig_iterator, sys.modules[__name__])


def _needs_sqlite_annotation_fallback(
    qs: QuerySet, plan: NativeQueryPlan, conn: Any, *, count: bool
) -> bool:
    if conn.vendor != "sqlite" or not (plan.has_group_by() or (count and plan.is_sliced())):
        return False
    for ann in qs._native_annotations.values():
        if not ann.selected:
            continue
        if ann.scalar is not None and ann.scalar.native_expr.has_sqlite_compile_error():
            return True
        if ann.agg is not None and ann.agg.native_agg.has_sqlite_compile_error():
            return True
    return False


def _execute_native_count(plan: NativeQueryPlan, conn: Any) -> int:
    wire_ok, wire_count = try_execute_wire_plan_count(conn, plan)
    if wire_ok:
        record_native_execution()
        return wire_count

    is_empty, sql_str, params = plan.compile_count(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return 0

    wire_ok, wire_count = try_execute_wire_count(conn, sql_str, params)
    if wire_ok:
        record_native_execution()
        return wire_count

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    record_native_execution()
    return int(row[0]) if row else 0
def _patched_count(self: QuerySet) -> int:
    if self._result_cache is not None:
        return len(self._result_cache)

    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["count"](self)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["count"](target)

    try:
        return _patched_count_impl(self)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("count", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["count"](stock_qs)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_count_impl(self: QuerySet) -> int:
    if _ensure_native_combinator_plan(self) is not None:
        if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
            action = _read_action(self)
            if action == "stock_only":
                with _stock_read(self) as stock_qs:
                    return _ORIG_METHODS["count"](stock_qs)
            if isinstance(action, _shadow._ShadowConfig):
                native_qs = self._clone()
                stock_qs = self._clone()
                native_res: Any = None
                native_err: BaseException | None = None
                stock_res: Any = None
                stock_err: BaseException | None = None
                with _shadow.enter_shadow_context():
                    t0 = time.perf_counter_ns()
                    try:
                        with _shadow.isolate_native_read(_resolve_qs_db(self)):
                            native_res = execute_combinator_count(native_qs, _ORIG_METHODS["count"])
                    except Exception as exc:
                        native_err = exc
                    native_us = (time.perf_counter_ns() - t0) / 1000.0
                    with _shadow.force_stock_context():
                        s0 = time.perf_counter_ns()
                        try:
                            if stock_qs._query is None:
                                _materialize_django_query(stock_qs, "shadow_check")
                            stock_res = _ORIG_METHODS["count"](stock_qs)
                        except Exception as exc:
                            stock_err = exc
                        stock_us = (time.perf_counter_ns() - s0) / 1000.0
                chosen, _ = _shadow.record_and_select_result(
                    cfg=action,
                    operation="count",
                    model_label=self.model._meta.label,
                    stock_result=stock_res,
                    stock_error=stock_err,
                    native_result=native_res,
                    native_error=native_err,
                    stock_us=stock_us,
                    native_us=native_us,
                )
                return chosen
        comb_cnt = execute_combinator_count(self, _ORIG_METHODS["count"])
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_cnt

    db_alias = _resolve_qs_db(self)
    ok, reason, conn = _can_execute_plan(self, db_alias=db_alias)
    if not ok:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_count_impl(recovered)
        record_fallback_execution(reason or "direct_query_access")
        query = self.query
        if needs_combined_ordering(query) or _needs_projected_totals(query):
            return _aggregate_projected_rows(self, (), {"__count": models.Count("*")})["__count"]
        return _ORIG_METHODS["count"](self)

    plan: NativeQueryPlan = self._native_plan
    validate_deferred_fields(self)
    exec_plan = plan
    ordering_joins = self._native_order_joins or self._native_schema.has_multi_valued_default_ordering
    flags = None if ordering_joins else plan.simple_count_flags()
    if flags is None:
        has_distinct_on = plan.has_distinct_on()
        if has_distinct_on:
            validate_distinct_projection(self)
            if plan.is_known_empty():
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return 0
            if not conn.features.can_distinct_on_fields:
                raise NotSupportedError(
                    "DISTINCT ON fields is not supported by this database backend"
                )
            if plan.has_group_by() or self._native_has_agg_annotations:
                _raise_django_api_error(
                    NotImplementedError("annotate() + distinct(fields) is not implemented.")
                )

        if has_distinct_on and self._fields is None:
            ann_select_items: list[tuple[str, Any]] = []
            for alias in plan.distinct_on_aliases():
                ann = self._native_annotations.get(alias)
                if ann is not None and ann.scalar is not None:
                    ann_select_items.append(("expr", (alias, ann.scalar)))
            if ann_select_items:
                exec_plan = exec_plan.with_select_items(_to_rust_select_items(tuple(ann_select_items)))
        elif self._fields is None and plan.is_distinct():
            projected = prepare_distinct_model_projection(self, exec_plan, exists=False)
            if projected is None:
                record_fallback_execution("has_unsupported_lookup")
                return _ORIG_METHODS["count"](self)
            exec_plan = projected
        exec_plan = prepare_count_plan(self, exec_plan)
        flags = count_function_flags(self, exec_plan)
    if flags:
        try:
            if validate_function_features(flags, conn):
                exec_plan = exec_plan.with_pg_legacy_uuid4()
        except NotSupportedError:
            record_fallback_execution("has_annotations_or_expressions")
            return _ORIG_METHODS["count"](self)
    if self._native_annotations and _needs_sqlite_annotation_fallback(
        self, exec_plan, conn, count=True
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return _ORIG_METHODS["count"](self)

    if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
        action = _read_action(self)
        if action == "stock_only":
            with _stock_read(self) as stock_qs:
                return _ORIG_METHODS["count"](stock_qs)
        if isinstance(action, _shadow._ShadowConfig):
            stock_qs = self._clone()
            native_res = None
            native_err = None
            stock_res = None
            stock_err = None
            with _shadow.enter_shadow_context():
                t0 = time.perf_counter_ns()
                try:
                    with _shadow.isolate_native_read(db_alias):
                        native_res = _execute_native_count(exec_plan, conn)
                except Exception as exc:
                    native_err = exc
                native_us = (time.perf_counter_ns() - t0) / 1000.0
                with _shadow.force_stock_context():
                    s0 = time.perf_counter_ns()
                    try:
                        if stock_qs._query is None:
                            _materialize_django_query(stock_qs, "shadow_check")
                        stock_res = _ORIG_METHODS["count"](stock_qs)
                    except Exception as exc:
                        stock_err = exc
                    stock_us = (time.perf_counter_ns() - s0) / 1000.0
            chosen, _ = _shadow.record_and_select_result(
                cfg=action,
                operation="count",
                model_label=self.model._meta.label,
                stock_result=stock_res,
                stock_error=stock_err,
                native_result=native_res,
                native_error=native_err,
                stock_us=stock_us,
                native_us=native_us,
            )
            return chosen

    cnt = _execute_native_count(exec_plan, conn)
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return cnt


def _execute_native_exists(exec_plan: NativeQueryPlan, conn: Any) -> bool:
    flags = exec_plan.exists_function_flags()
    if flags and validate_function_features(flags, conn):
        exec_plan = exec_plan.with_pg_legacy_uuid4()
    wire_ok, wire_exists = try_execute_wire_plan_exists(conn, exec_plan)
    if wire_ok:
        record_native_execution()
        return wire_exists

    is_empty, sql_str, params = exec_plan.compile_exists(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return False

    wire_ok, wire_exists = try_execute_wire_exists(conn, sql_str, params)
    if wire_ok:
        record_native_execution()
        return wire_exists

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    record_native_execution()
    return row is not None


def _patched_exists(self: QuerySet) -> bool:
    if self._result_cache is not None:
        return bool(self._result_cache)

    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["exists"](self)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["exists"](target)

    try:
        return _patched_exists_impl(self)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("exists", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["exists"](stock_qs)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_exists_impl(self: QuerySet) -> bool:
    if _ensure_native_combinator_plan(self) is not None:
        if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
            action = _read_action(self)
            if action == "stock_only":
                with _stock_read(self) as stock_qs:
                    return _ORIG_METHODS["exists"](stock_qs)
            if isinstance(action, _shadow._ShadowConfig):
                native_qs = self._clone()
                stock_qs = self._clone()
                native_res: Any = None
                native_err: BaseException | None = None
                stock_res: Any = None
                stock_err: BaseException | None = None
                with _shadow.enter_shadow_context():
                    t0 = time.perf_counter_ns()
                    try:
                        with _shadow.isolate_native_read(_resolve_qs_db(self)):
                            native_res = execute_combinator_exists(native_qs, _ORIG_METHODS["exists"])
                    except Exception as exc:
                        native_err = exc
                    native_us = (time.perf_counter_ns() - t0) / 1000.0
                    with _shadow.force_stock_context():
                        s0 = time.perf_counter_ns()
                        try:
                            if stock_qs._query is None:
                                _materialize_django_query(stock_qs, "shadow_check")
                            stock_res = _ORIG_METHODS["exists"](stock_qs)
                        except Exception as exc:
                            stock_err = exc
                        stock_us = (time.perf_counter_ns() - s0) / 1000.0
                chosen, _ = _shadow.record_and_select_result(
                    cfg=action,
                    operation="exists",
                    model_label=self.model._meta.label,
                    stock_result=stock_res,
                    stock_error=stock_err,
                    native_result=native_res,
                    native_error=native_err,
                    stock_us=stock_us,
                    native_us=native_us,
                )
                return chosen
        comb_ex = execute_combinator_exists(self, _ORIG_METHODS["exists"])
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_ex

    db_alias = _resolve_qs_db(self)
    ok, reason, conn = _can_execute_plan(self, db_alias=db_alias, for_exists=True)
    if not ok:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_exists_impl(recovered)
        record_fallback_execution(reason or "direct_query_access")
        if needs_exists_projection(self.query):
            return get_exists_query(self.query).get_compiler(db_alias).has_results()
        return _ORIG_METHODS["exists"](self)

    plan: NativeQueryPlan = self._native_plan
    validate_deferred_fields(self)
    if plan.has_distinct_on():
        validate_distinct_projection(self)
        if plan.is_known_empty():
            if plan.is_sliced():
                validate_deferred_fields(self, include_related=True)
            record_native_execution(empty_short_circuit=True)
            if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                _on_native_read_success()
            return False
        if not conn.features.can_distinct_on_fields:
            raise NotSupportedError(
                "DISTINCT ON fields is not supported by this database backend"
            )
        if plan.has_group_by() or self._native_has_agg_annotations:
            _raise_django_api_error(
                NotImplementedError("annotate() + distinct(fields) is not implemented.")
            )

    for_update = self._native_for_update
    exec_plan = plan
    if (
        self._native_distinct_fields or self._native_group_by or plan.is_distinct()
        or (
            (self._native_order_joins or self._native_schema.has_multi_valued_default_ordering)
            and (plan.is_sliced() or plan.has_qualify())
        )
    ):
        exec_plan = prepare_exists_plan(self, plan)
    if exec_plan is None:
        record_fallback_execution("has_unsupported_lookup")
        return get_exists_query(self.query).get_compiler(db_alias).has_results()
    if self._native_annotations and _needs_sqlite_annotation_fallback(
        self, exec_plan, conn, count=False
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return get_exists_query(self.query).get_compiler(db_alias).has_results()
    if for_update is not None and conn.features.has_select_for_update:
        ok_fu, fu_args, fu_reason = _resolve_for_update_exec(
            for_update,
            conn,
            self._iterable_class,
            plan,
            self._native_select_related,
            for_exists=True,
        )
        if not ok_fu:
            record_fallback_execution(fu_reason or "has_annotations_or_expressions")
            return _ORIG_METHODS["exists"](self)
        if fu_args is not None:
            fu_nowait, fu_skip, fu_nokey, fu_of = fu_args
            exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)

    if _shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED:
        action = _read_action(self)
        if action == "stock_only":
            with _stock_read(self) as stock_qs:
                return _ORIG_METHODS["exists"](stock_qs)
        if isinstance(action, _shadow._ShadowConfig):
            stock_qs = self._clone()
            native_res = None
            native_err = None
            stock_res = None
            stock_err = None
            with _shadow.enter_shadow_context():
                t0 = time.perf_counter_ns()
                try:
                    with _shadow.isolate_native_read(db_alias):
                        native_res = _execute_native_exists(exec_plan, conn)
                except Exception as exc:
                    native_err = exc
                native_us = (time.perf_counter_ns() - t0) / 1000.0
                with _shadow.force_stock_context():
                    s0 = time.perf_counter_ns()
                    try:
                        if stock_qs._query is None:
                            _materialize_django_query(stock_qs, "shadow_check")
                        stock_res = _ORIG_METHODS["exists"](stock_qs)
                    except Exception as exc:
                        stock_err = exc
                    stock_us = (time.perf_counter_ns() - s0) / 1000.0
            chosen, _ = _shadow.record_and_select_result(
                cfg=action,
                operation="exists",
                model_label=self.model._meta.label,
                stock_result=stock_res,
                stock_error=stock_err,
                native_result=native_res,
                native_error=native_err,
                stock_us=stock_us,
                native_us=native_us,
            )
            return chosen

    ex = _execute_native_exists(exec_plan, conn)
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return ex


def _get_single_result(model: type, results: list[Any], *, record: bool = True) -> Any:
    if record:
        record_native_execution()
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
    num = len(results)
    if num == 1:
        return results[0]
    if not num:
        raise model.DoesNotExist(
            f"{model._meta.object_name} matching query does not exist."
        )
    returned_desc = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise model.MultipleObjectsReturned(
        f"get() returned more than one {model._meta.object_name} -- "
        f"it returned {returned_desc}!"
    )


def _exact_get_plan(
    plan: NativeQueryPlan, spec: FieldSpec, value: Any, *, clear_ordering: bool,
) -> NativeQueryPlan:
    if spec.is_uuid and value is not None:
        field = spec.field.target_field if spec.is_foreign_key else spec.field
        value = DeferredDbPrep(field, value, "exact")
    return plan.with_exact_get(
        spec.parent_join_key, spec.column, value, clear_ordering, MAX_GET_RESULTS
    )


def _get_compiled_model(
    schema: ModelNativeSchema,
    conn: Any,
    db_alias: str,
    plan: NativeQueryPlan,
    use_rust_hydrate: bool,
    fetch_mode: Any,
    *,
    source: QuerySet | Manager | None = None,
    wire_fallback: str | None = None,
) -> Any:
    empty, sql_str, params = plan.compile_select(conn.vendor)
    if empty:
        record_native_execution(empty_short_circuit=True)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        raise schema.model.DoesNotExist(
            f"{schema.model._meta.object_name} matching query does not exist."
        )
    qs = source if isinstance(source, QuerySet) else None
    joins = qs._native_joins if qs is not None else _EMPTY_DICT
    if wire_fallback is not None:
        record_wire_fallback(wire_fallback)
    elif source is not None:
        ok, results = try_execute_wire_select(
            source, conn, schema, ModelIterable, sql_str, params, (), joins, (), [],
            can_hydrate_natively=use_rust_hydrate, is_deferred_active=False,
            db_alias=db_alias, fetch_mode=fetch_mode,
        )
        if ok:
            return _get_single_result(schema.model, results)
    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        rows = cursor.fetchall()
    refs = qs._native_select_refs if qs is not None else schema.select_refs
    mask, converters = resolve_colref_converters(schema, refs, joins, conn)
    if converters:
        rows = apply_row_converters(rows, converters, conn)
    if use_rust_hydrate:
        results = hydrate_models(
            schema.model, ModelState, db_alias, schema.attnames, list(mask), rows,
        )
        apply_fetch_mode_to_models(results, fetch_mode)
    else:
        results = hydrate_models_from_db(
            schema.model, db_alias, schema.attnames, list(mask), rows, fetch_mode=fetch_mode,
        )
    return _get_single_result(schema.model, results)


def _unrouted_get_alias(source: QuerySet | Manager) -> str | None:
    if source._db is not None:
        return source._db
    if (
        not source._hints
        and _ROUTER_DICT.get("routers") == []
        and len(_ROUTER_DICT) == 2
        and _CONN_ROUTER_CLS.db_for_read is _ORIG_ROUTER_DB_FOR_READ
    ):
        return _DEFAULT_DB_ALIAS
    return None


def _manager_get(manager: Manager, kwargs: dict[str, Any]) -> Any:
    if (
        not _FAIL_OPEN_ENABLED
        and not _shadow._SHADOW_ENABLED
        and not _shadow.is_in_shadow_stock_eval()
        and (alias := _unrouted_get_alias(manager)) is not None
    ):
        schema = get_native_schema(manager.model)
        if (
            schema is not None and schema._base_native_plan is not None
            and not schema.is_composite_pk and not schema.has_unsupported_default_ordering
        ):
            ((key, value),) = kwargs.items()
            if (
                schema.fields_by_lookup_name.get(key) is schema.pk_spec
                and schema.pk_spec.field_class_lookups_fn is not None
                and _match_fast_single_exact_kwarg(schema, key, value) is not None
            ):
                conn = connections[alias]
                direct = is_direct_driver_enabled()
                if is_supported_native_vendor(conn):
                    fetch_mode = DEFAULT_FETCH_MODE if HAS_FETCH_MODES else None
                    fallback = None
                    if direct and getattr(conn, "_stochelo_is_unified_backend", False):
                        ok, result = try_execute_wire_get_pk(conn, schema, value, alias, fetch_mode=fetch_mode)
                        if ok:
                            return _get_single_result(manager.model, result)
                        if result is None:
                            return _patched_get_impl(
                                manager.get_queryset(), (), kwargs, [(), kwargs], tried_pk=True
                            )
                        fallback = result
                    use_rust_hydrate = can_hydrate_model_natively(schema)
                    plan = _exact_get_plan(
                        schema._base_native_plan, schema.pk_spec, value,
                        clear_ordering=bool(schema.default_ordering),
                    )
                    return _get_compiled_model(
                        schema, conn, alias, _prepare_function_plan(plan, conn), use_rust_hydrate,
                        fetch_mode, source=manager if direct else None, wire_fallback=fallback,
                    )
    return manager.get_queryset().get(**kwargs)


def _patched_get(self: QuerySet, *args, **kwargs) -> Any:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["get"](self, *args, **kwargs)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, ("filter", "order_by")):
        return _ORIG_METHODS["get"](self, *args, **kwargs)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["get"](target, *args, **kwargs)

    fallback_args = [args, kwargs]
    try:
        return _patched_get_impl(self, args, kwargs, fallback_args)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("get", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["get"](stock_qs, *fallback_args[0], **fallback_args[1])
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _get_from_django_query(qs: QuerySet, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    query = qs.query
    if (
        query.combinator or query.is_sliced or query.distinct_fields
        or (query.group_by is None and not query.annotations and not has_set_returning_rows(query))
        or (query.select_for_update and not connections[qs.db].features.supports_select_for_update_with_limit)
    ):
        return _ORIG_METHODS["get"](qs, *args, **kwargs)
    clone = qs.filter(*args, **kwargs)
    if can_clear_get_ordering(clone.query):
        clone = clone.order_by()
    clone.query.set_limits(high=MAX_GET_RESULTS)
    clone._fetch_all()
    return _get_single_result(qs.model, clone._result_cache, record=False)


def _patched_get_impl(
    self: QuerySet,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    fallback_args: list[Any],
    *,
    tried_pk: bool = False,
) -> Any:
    if _ensure_native_combinator_plan(self) is not None:
        comb_res = execute_combinator_get(self, args, kwargs)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_res
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_get_impl(recovered, args, kwargs, fallback_args)
        return _get_from_django_query(self, args, kwargs)

    if (
        type(self) is QuerySet
        and not _shadow._SHADOW_ENABLED
        and (not _FAIL_OPEN_ENABLED or _can_repeat_fetch(self))
        and not plan.is_sliced()
        and not args
        and len(kwargs) == 1
        and not (self._native_state_mask & _MASK_FILTER_DISQUALIFY)
        and not self._defer_next_filter
    ):
        schema: ModelNativeSchema | None = self._native_schema
        if (
            schema is not None and not schema.is_composite_pk
            and (self._native_order_explicit or not schema.has_unsupported_default_ordering)
        ):
            ((k, v),) = kwargs.items()
            matched = _match_fast_single_exact_kwarg(schema, k, v)
            if matched is not None:
                spec, eq_val = matched
                is_clean_base = (
                    not self._native_ops
                    and self._iterable_class is ModelIterable
                    and not self._prefetch_related_lookups
                    and not self._known_related_objects
                    and not schema.is_mti
                )
                if is_clean_base or (
                    self._iterable_class is ModelIterable
                    and not self._native_select_related
                    and not self._prefetch_related_lookups
                    and not self._native_deferred[0]
                    and self._native_for_update is None
                    and not self._known_related_objects
                    and not self._native_subquery_dbs
                    and not self._native_raw_sqls
                    and not schema.is_mti
                    and not plan.is_distinct()
                    and not plan.has_distinct_on()
                    and not plan.has_group_by()
                    and not plan.has_qualify()
                    and not (self._native_state_mask & _MASK_HAS_WINDOW)
                ):
                    db_alias = _resolve_qs_db(self)
                    conn = connections[db_alias]
                    if is_supported_native_vendor(conn):
                        use_rust_hydrate = can_hydrate_model_natively(schema)
                        get_fetch_mode = getattr(self, "_fetch_mode", None) if HAS_FETCH_MODES else None
                        pk_results = None
                        if (
                            not tried_pk
                            and is_clean_base
                            and spec is schema.pk_spec
                            and plan is schema.__dict__.get("_base_native_plan")
                        ):
                            pk_ok, pk_results = try_execute_wire_get_pk(
                                conn,
                                schema,
                                eq_val,
                                db_alias,
                                can_hydrate_natively=use_rust_hydrate,
                                fetch_mode=get_fetch_mode,
                            )
                            if pk_ok:
                                return _get_single_result(self.model, pk_results)
                        exec_plan = _exact_get_plan(
                            plan, spec, eq_val,
                            clear_ordering=not is_clean_base or bool(schema.default_ordering),
                        )
                        exec_plan = _prepare_function_plan(exec_plan, conn)
                        if pk_results is not None:
                            return _get_compiled_model(
                                schema, conn, db_alias, exec_plan, use_rust_hydrate, get_fetch_mode,
                                source=self, wire_fallback=pk_results,
                            )
                        wire_ok, wire_result = try_execute_wire_plan_select(
                            self,
                            conn,
                            schema,
                            ModelIterable,
                            exec_plan,
                            (),
                            self._native_joins,
                            (),
                            [],
                            can_hydrate_natively=use_rust_hydrate,
                            is_deferred_active=False,
                            db_alias=db_alias,
                            fetch_mode=get_fetch_mode,
                        )
                        if wire_ok:
                            results = wire_result
                        else:
                            return _get_compiled_model(
                                schema, conn, db_alias, exec_plan, use_rust_hydrate, get_fetch_mode,
                                source=self, wire_fallback=wire_result,
                            )
                        return _get_single_result(self.model, results)
                clear_ordering = not plan.has_distinct_on()
                next_plan = _exact_get_plan(plan, spec, eq_val, clear_ordering=clear_ordering)
                if (
                    clear_ordering
                    and self._iterable_class in (
                        ValuesIterable, ValuesListIterable, FlatValuesListIterable, NamedValuesListIterable
                    )
                    and not self._native_state_mask
                    and not self._prefetch_related_lookups
                    and not self._for_write
                    and not self._native_order_joins
                    and not schema.default_ordering_edges
                    and not self._native_has_expr_order
                    and not self._native_subquery_dbs
                    and not _FAIL_OPEN_ENABLED
                    and not _PREFETCH_GUARD.get()
                    and (not HAS_FETCH_MODES or self._cloning_enabled)
                    and (db_alias := _unrouted_get_alias(self)) is not None
                ):
                    ok, _, conn = _can_execute_plan(self, db_alias=db_alias)
                    if ok:
                        results = _execute_native_fetch_results(
                            self, next_plan, conn, None, None, None, _EMPTY_DICT, (),
                            self._native_joins, self._native_deferred, db_alias=db_alias,
                        )
                        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                            _on_native_read_success()
                        return _get_single_result(self.model, results, record=False)
                next_ops = _push_op(self._native_ops, "filter", (False, args, kwargs))
                if clear_ordering:
                    next_ops = _push_op(next_ops, "order_by", ())
                next_ops = _push_op(next_ops, "slice", (0, MAX_GET_RESULTS))
                clone = _clone_native_queryset(self, next_plan, next_ops)
                if clear_ordering:
                    clone._native_order_explicit = True
                    _clear_ordering_dependencies(clone)
                clone._fetch_all()
                return _get_single_result(self.model, clone._result_cache, record=False)

    args, kwargs = materialize_filter_args_kwargs(args, kwargs)
    fallback_args[0] = args
    fallback_args[1] = kwargs
    clone = self.filter(*args, **kwargs)
    if clone._native_plan is None:
        return _get_from_django_query(clone, (), {})

    if can_clear_native_get_ordering(clone._native_plan) and not has_set_returning_default(clone):
        clone = clone.order_by()
    if clone._native_plan is not None:
        clone = _clone_native_queryset(
            clone,
            clone._native_plan.with_slice(0, MAX_GET_RESULTS),
            _push_op(clone._native_ops, "slice", (0, MAX_GET_RESULTS)),
        )
    else:
        clone.query.set_limits(high=MAX_GET_RESULTS)

    num = len(clone)
    if num == 1:
        return clone._result_cache[0]
    if not num:
        raise self.model.DoesNotExist(
            f"{self.model._meta.object_name} matching query does not exist."
        )
    returned_desc = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise self.model.MultipleObjectsReturned(
        f"get() returned more than one {self.model._meta.object_name} -- "
        f"it returned {returned_desc}!"
    )


def _try_direct_first_or_last(
    self: QuerySet,
    plan: NativeQueryPlan,
    *,
    is_last: bool,
) -> tuple[bool, Any]:
    if (
        self._result_cache is not None
        or _shadow._SHADOW_ENABLED
        or (_FAIL_OPEN_ENABLED and not _can_repeat_fetch(self))
        or (self._query is not None and has_non_shadow_query(self))
        or self._native_combinator_plan is not None
        or self._prefetch_related_lookups
        or plan.is_sliced()
        or plan.has_qualify()
    ):
        return False, None
    cls = type(self)
    if cls is not QuerySet and not (
        cls.first is _patched_first
        and cls.last is _patched_last
        and cls._fetch_all is _patched_fetch_all
        and cls.__iter__ is QuerySet.__iter__
        and cls.order_by is _patched_order_by
        and cls.reverse is _patched_reverse
        and cls.__getitem__ is _patched_getitem
        and cls._clone is _patched_clone
        and cls._chain is QuerySet._chain
    ):
        return False, None

    db_alias = _resolve_qs_db(self)
    ok, _, conn = _can_execute_plan(self, db_alias=db_alias)
    if not ok:
        return False, None

    schema: ModelNativeSchema = self._native_schema
    is_ordered = plan.is_ordered()
    preserves_order = _first_last_preserves_ordering(self, is_ordered)
    if plan.has_group_by() and not preserves_order:
        return False, None

    iterable_cls = self._iterable_class
    select_related_keys: tuple[str, ...] = self._native_select_related
    joins_by_key: dict[str, JoinEdge] = self._native_joins
    if select_related_keys:
        plan, joins_by_key = attach_select_related_joins(self, plan, joins_by_key)
    annotations: dict[str, AnnotationMeta] = self._native_annotations
    selected_annotations = (
        {k: v for k, v in annotations.items() if v.selected} if annotations else _EMPTY_DICT
    )
    deferred: tuple[frozenset[str], bool] = self._native_deferred

    if plan.has_distinct_on():
        validate_distinct_projection(self)
        if plan.is_known_empty():
            validate_deferred_fields(self, include_related=True)
            record_native_execution(empty_short_circuit=True)
            if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                _on_native_read_success()
            return True, None
        if not conn.features.can_distinct_on_fields:
            raise NotSupportedError(
                "DISTINCT ON fields is not supported by this database backend"
            )
        if plan.has_group_by() or self._native_has_agg_annotations:
            _raise_django_api_error(
                NotImplementedError("annotate() + distinct(fields) is not implemented.")
            )

    for_update_args = None
    if self._native_for_update is not None:
        ok_fu, for_update_args, _ = _resolve_for_update_exec(
            self._native_for_update,
            conn,
            iterable_cls,
            plan,
            select_related_keys,
            schema=schema,
            select_items=self._native_select_items,
            joins_by_key=joins_by_key,
        )
        if not ok_fu:
            return False, None

    base_specs: tuple[Any, ...] | None = None
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None = None
    if iterable_cls is ModelIterable:
        if not deferred[0] and not select_related_keys:
            base_specs, rel_specs_by_key = schema.concrete_fields, _EMPTY_DICT
        else:
            if (
                bool(deferred[0])
                and plan.has_group_by()
                and any(k != "col" for k, _ in self._native_group_by)
            ):
                return False, None
            ok_def, base_specs, rel_specs_by_key = _resolve_deferred_projection(
                schema,
                deferred,
                select_related_keys,
                joins_by_key,
                select_related_restricted=self._native_select_related_restricted,
                filtered_relations=self._native_filtered_relations,
            )
            if not ok_def:
                return False, None
    elif iterable_cls not in (
        ValuesIterable,
        ValuesListIterable,
        FlatValuesListIterable,
        NamedValuesListIterable,
    ):
        return False, None

    if preserves_order:
        limit_one_spec: tuple[tuple[str | None, str, bool] | None, bool] = (None, is_last)
    elif schema.is_composite_pk:
        return False, None
    else:
        pk_spec = schema.pk_spec
        limit_one_spec = ((pk_spec.parent_join_key, pk_spec.column, is_last), False)

    results = _execute_native_fetch_results(
        self,
        plan,
        conn,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        selected_annotations,
        select_related_keys,
        joins_by_key,
        deferred,
        db_alias=db_alias,
        limit_one_spec=limit_one_spec,
    )
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return True, (results[0] if results else None)


def _patched_first(self: QuerySet) -> Any:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["first"](self)
    if type(self) is not QuerySet and not _has_standard_read_methods(self, "first"):
        return _ORIG_METHODS["first"](self)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["first"](target)

    try:
        return _patched_first_impl(self)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("first", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["first"](stock_qs)
    finally:
        if is_probe:
            _release_read_probe_if_held()


_DJANGO_61_FIRST_LAST = django.VERSION >= (6, 1)


def _first_last_preserves_ordering(qs: QuerySet, is_ordered: bool) -> bool:
    if is_ordered:
        return True
    if not _DJANGO_61_FIRST_LAST:
        return False
    if qs._query is not None and not is_tracked_query(qs._query):
        return not qs._query.default_ordering
    return bool(getattr(qs, "_native_order_explicit", False))


def _fallback_first_last(qs: QuerySet, method: str) -> Any:
    query = qs.query
    if (
        ("pk" in query.annotations or "pk" in query.extra)
        and not _first_last_preserves_ordering(qs, qs.ordered)
    ):
        qs._check_ordering_first_last_queryset_aggregation(method=method)
        qs = _order_by_model_key(qs)
    return _ORIG_METHODS[method](qs)


def _patched_first_impl(self: QuerySet) -> Any:
    if _ensure_native_combinator_plan(self) is not None:
        comb_res = execute_combinator_first(self)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_res
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_first_impl(recovered)
        return _fallback_first_last(self, "first")
    handled, res = _try_direct_first_or_last(self, plan, is_last=False)
    if handled:
        return res
    is_ordered = self.ordered
    preserves_order = _first_last_preserves_ordering(self, is_ordered)
    if plan.has_group_by() and not preserves_order:
        _validate_group_ordering(self, "first")
    if preserves_order and self._result_cache is not None:
        return self._result_cache[0] if self._result_cache else None
    queryset = self if preserves_order else _order_by_model_key(self)
    for obj in queryset[:1]:
        return obj
    return None


def _patched_last(self: QuerySet) -> Any:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["last"](self)
    if type(self) is not QuerySet and not _has_standard_read_methods(self, "last"):
        return _ORIG_METHODS["last"](self)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["last"](target)

    try:
        return _patched_last_impl(self)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("last", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["last"](stock_qs)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_last_impl(self: QuerySet) -> Any:
    if _ensure_native_combinator_plan(self) is not None:
        comb_res = execute_combinator_last(self)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_res
    plan = (
        self._native_plan
        if (self._deferred_filter is None and self._query is None)
        else _ensure_native_plan(self)
    )
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_last_impl(recovered)
        return _fallback_first_last(self, "last")
    handled, res = _try_direct_first_or_last(self, plan, is_last=True)
    if handled:
        return res
    is_ordered = self.ordered
    preserves_order = _first_last_preserves_ordering(self, is_ordered)
    if plan.has_group_by() and not preserves_order:
        _validate_group_ordering(self, "last")
    queryset = self.reverse() if preserves_order else _order_by_model_key(self, descending=True)
    for obj in queryset[:1]:
        return obj
    return None


def _patched_earliest(self: QuerySet, *fields) -> Any:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["earliest"](self, *fields)
    if type(self) is not QuerySet and not _has_standard_read_methods(self, "earliest"):
        return _ORIG_METHODS["earliest"](self, *fields)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["earliest"](target, *fields)

    try:
        return _patched_earliest_impl(self, fields)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("earliest", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["earliest"](stock_qs, *fields)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_earliest_impl(self: QuerySet, fields: tuple[Any, ...]) -> Any:
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_earliest_impl(recovered, fields)
        return _ORIG_METHODS["earliest"](self, *fields)
    if plan.is_sliced():
        _raise_django_api_error(
            TypeError("Cannot change a query once a slice has been taken.")
        )
    if fields:
        order_by = fields
    else:
        order_by = getattr(self.model._meta, "get_latest_by")
        if order_by and not isinstance(order_by, (tuple, list)):
            order_by = (order_by,)
    if order_by is None:
        _raise_django_api_error(
            ValueError(
                "earliest() and latest() require either fields as positional "
                "arguments or 'get_latest_by' in the model's Meta."
            )
        )
    ordered = self.order_by(*order_by)
    if ordered._native_plan is None:
        return _ORIG_METHODS["earliest"](self, *fields)
    return ordered[:1].get()


def _patched_latest(self: QuerySet, *fields) -> Any:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["latest"](self, *fields)
    if type(self) is not QuerySet and not _has_standard_read_methods(self, "latest"):
        return _ORIG_METHODS["latest"](self, *fields)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["latest"](target, *fields)

    try:
        return _patched_latest_impl(self, fields)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("latest", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["latest"](stock_qs, *fields)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_latest_impl(self: QuerySet, fields: tuple[Any, ...]) -> Any:
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_latest_impl(recovered, fields)
        return _ORIG_METHODS["latest"](self, *fields)
    if plan.is_sliced():
        _raise_django_api_error(
            TypeError("Cannot change a query once a slice has been taken.")
        )
    if fields:
        order_by = fields
    else:
        order_by = getattr(self.model._meta, "get_latest_by")
        if order_by and not isinstance(order_by, (tuple, list)):
            order_by = (order_by,)
    if order_by is None:
        _raise_django_api_error(
            ValueError(
                "earliest() and latest() require either fields as positional "
                "arguments or 'get_latest_by' in the model's Meta."
            )
        )
    ordered = self.order_by(*order_by)
    if ordered._native_plan is None:
        return _ORIG_METHODS["latest"](self, *fields)
    return ordered.reverse()[:1].get()


def _patched_contains(self: QuerySet, obj: Any) -> bool:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["contains"](self, obj)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["contains"](target, obj)

    try:
        return _patched_contains_impl(self, obj)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("contains", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["contains"](stock_qs, obj)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_contains_impl(self: QuerySet, obj: Any) -> bool:
    plan = _ensure_native_plan(self)
    if plan is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_contains_impl(recovered, obj)
    subquery = needs_membership_subquery(self, plan)
    if plan is None and not subquery:
        return _ORIG_METHODS["contains"](self, obj)
    if self._fields is not None:
        _raise_django_api_error(
            TypeError(
                "Cannot call QuerySet.contains() after .values() or .values_list()."
            )
        )
    try:
        if obj._meta.concrete_model != self.model._meta.concrete_model:
            return False
    except AttributeError:
        _raise_django_api_error(TypeError("'obj' must be a model instance."))
    if not obj._is_pk_set():
        _raise_django_api_error(
            ValueError("QuerySet.contains() cannot be used on unsaved objects.")
        )
    if self._result_cache is not None:
        return obj in self._result_cache
    if subquery:
        return model_membership_query(self, obj.pk).exists()
    return self.filter(pk=obj.pk).exists()


def _execute_native_explain(
    self: QuerySet,
    plan: NativeQueryPlan,
    conn: Any,
    base_specs: tuple[Any, ...] | None,
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None,
    selected_annotations: dict[str, AnnotationMeta],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    deferred: tuple[frozenset[str], bool],
    explain_format: str | None,
    options: dict[str, Any],
) -> str:
    schema = self._native_schema
    iterable_cls = self._iterable_class
    is_deferred_active = bool(deferred[0])

    if iterable_cls is ModelIterable:
        assert base_specs is not None and rel_specs_by_key is not None
        has_mti_sr_target = bool(
            select_related_keys
            and any(joins_by_key[jk].target_schema.is_mti for jk in select_related_keys)
        )
        if (
            select_related_keys
            and not has_mti_sr_target
            and not selected_annotations
            and not is_deferred_active
            and not plan.has_group_by()
        ):
            sr_col_refs: list[tuple[str | None, str]] = list(schema.select_refs)
            for join_key in select_related_keys:
                for t_spec in rel_specs_by_key[join_key]:
                    sr_col_refs.append((join_key, t_spec.column))
            exec_plan = plan.with_select_columns(sr_col_refs)
        elif selected_annotations or select_related_keys or is_deferred_active:
            model_items: list[tuple[str, Any]] = [
                ("col", (spec.parent_join_key, spec.column)) for spec in base_specs
            ]
            for alias, ann in selected_annotations.items():
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            extra_group_cols: list[tuple[str | None, str]] = []
            for join_key in select_related_keys:
                for t_spec in rel_specs_by_key[join_key]:
                    eff_col_jk = resolve_mti_join_key(join_key, t_spec.parent_join_key)
                    model_items.append(("col", (eff_col_jk, t_spec.column)))
                    if plan.has_group_by():
                        extra_group_cols.append((eff_col_jk, t_spec.column))
            exec_plan = plan.with_select_items(_to_rust_select_items(tuple(model_items)))
            if plan.has_group_by() and (extra_group_cols or is_deferred_active):
                has_expr_gb = any(k == "expr" for k, _ in self._native_group_by)
                if extra_group_cols or has_expr_gb:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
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
                        full_group_items: list[tuple[str, Any]] = [
                            ("col", ref) for ref in selected_base
                        ]
                        seen_g_cols = set(selected_base)
                        for k, p in self._native_group_by:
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
                        full_group_items = list(self._native_group_by)
                        seen_g_cols = {p for k, p in self._native_group_by if k == "col"}
                    for g_col in extra_group_cols:
                        if g_col not in seen_g_cols:
                            seen_g_cols.add(g_col)
                            full_group_items.append(("col", g_col))
                    exec_plan = exec_plan.with_group_by_items(
                        _group_by_items_to_rust(full_group_items, joins_by_key)
                    )
                else:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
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
                        full_group = list(selected_base)
                        for k, p in self._native_group_by:
                            if (
                                k == "col"
                                and p[0] not in mti_keys
                                and p[0] not in rel_key_set
                                and p not in full_group
                            ):
                                full_group.append(p)
                    else:
                        full_group = [
                            p for k, p in self._native_group_by if k == "col"
                        ] or [(spec.parent_join_key, spec.column) for spec in base_specs]
                    for g_col in extra_group_cols:
                        if g_col not in full_group:
                            full_group.append(g_col)
                    exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_plan = plan
    else:
        exec_items = self._native_select_items
        exec_plan = plan
        if self._native_tuple_packs is None and is_debug_or_logged(conn):
            exec_plan = _apply_debug_values_aliases(self, exec_plan, exec_items, joins_by_key)

    if (schema.default_ordering_edges and not self._native_order_explicit) or self._native_order_joins:
        exec_plan, joins_by_key = attach_default_ordering_joins(
            exec_plan,
            schema,
            joins_by_key,
            self._native_order_explicit,
            self._native_order_joins,
        )

    if for_update_args is not None:
        fu_nowait, fu_skip, fu_nokey, fu_of = for_update_args
        exec_plan = exec_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, fu_of)

    exec_plan = _prepare_function_plan(exec_plan, conn)
    is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return ""

    prefix = conn.ops.explain_query_prefix(explain_format, **options)
    explain_sql = f"{prefix} {sql_str}"

    with conn.cursor() as cursor:
        cursor.execute(explain_sql, resolve_db_params(params, conn))
        rows = cursor.fetchall()

    record_native_execution(empty_short_circuit=False)
    return format_explain_rows(rows, explain_format)


def _patched_explain(self: QuerySet, *, format: str | None = None, **options: Any) -> str:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["explain"](self, format=format, **options)

    for option_name in options:
        if not EXPLAIN_OPTIONS_PATTERN.fullmatch(option_name) or "--" in option_name:
            raise ValueError(f"Invalid option name: {option_name!r}.")

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["explain"](target, format=format, **options)

    try:
        return _patched_explain_impl(self, format, options)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("explain", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["explain"](stock_qs, format=format, **options)
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _patched_explain_impl(
    self: QuerySet, format: str | None, options: dict[str, Any]
) -> str:
    if _ensure_native_combinator_plan(self) is not None:
        if (_shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED) and _read_action(self) == "stock_only":
            with _stock_read(self) as stock_qs:
                return _ORIG_METHODS["explain"](stock_qs, format=format, **options)
        comb_exp = execute_combinator_explain(self, _ORIG_METHODS["explain"], format, options)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return comb_exp

    db_alias = _resolve_qs_db(self)
    ok, reason, conn = _can_execute_plan(self, db_alias=db_alias)
    select_related_keys: tuple[str, ...] = self._native_select_related
    joins_by_key: dict[str, JoinEdge] = self._native_joins
    annotations: dict[str, AnnotationMeta] = self._native_annotations
    selected_annotations = (
        {k: v for k, v in annotations.items() if v.selected} if annotations else _EMPTY_DICT
    )
    deferred: tuple[frozenset[str], bool] = self._native_deferred
    for_update = self._native_for_update

    base_specs: tuple[Any, ...] | None = None
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None = None
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None = None

    if ok:
        plan_check: NativeQueryPlan = self._native_plan
        if select_related_keys:
            plan_check, joins_by_key = attach_select_related_joins(self, plan_check, joins_by_key)
        iterable_cls = self._iterable_class
        schema: ModelNativeSchema = self._native_schema
        if plan_check.has_distinct_on():
            validate_distinct_projection(self)
            if plan_check.is_known_empty():
                validate_deferred_fields(self, include_related=True)
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return ""
            if not conn.features.can_distinct_on_fields:
                raise NotSupportedError(
                    "DISTINCT ON fields is not supported by this database backend"
                )
            if plan_check.has_group_by() or self._native_has_agg_annotations:
                _raise_django_api_error(
                    NotImplementedError("annotate() + distinct(fields) is not implemented.")
                )
        ok_fu, for_update_args, fu_reason = _resolve_for_update_exec(
            for_update,
            conn,
            iterable_cls,
            plan_check,
            select_related_keys,
            schema=schema,
            select_items=self._native_select_items,
            joins_by_key=joins_by_key,
        )
        if not ok_fu:
            ok = False
            reason = fu_reason
        if ok and iterable_cls is ModelIterable:
            ok_def, base_specs, rel_specs_by_key = _resolve_deferred_projection(
                schema,
                deferred,
                select_related_keys,
                joins_by_key,
                select_related_restricted=self._native_select_related_restricted,
                filtered_relations=self._native_filtered_relations,
            )
            if not ok_def:
                ok = False
                reason = "has_unsupported_lookup"
        elif ok and iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"

    if not ok:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_explain_impl(recovered, format, options)
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["explain"](self, format=format, **options)

    if (_shadow._SHADOW_ENABLED or _FAIL_OPEN_ENABLED) and _read_action(self) == "stock_only":
        with _stock_read(self) as stock_qs:
            return _ORIG_METHODS["explain"](stock_qs, format=format, **options)

    exp_res = _execute_native_explain(
        self,
        plan_check,
        conn,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        selected_annotations,
        select_related_keys,
        joins_by_key,
        deferred,
        format,
        options,
    )
    if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
        _on_native_read_success()
    return exp_res


def _in_bulk_source(qs: QuerySet, field_name: str) -> QuerySet:
    if not issubclass(qs._iterable_class, ModelIterable):
        return qs
    source = get_bulk_identity_queryset(qs)
    if source._query is None or not source._query.extra_select:
        return source
    projection = _identity_projection(source._query, field_name)
    if projection is source._query:
        return source
    clone = source._clone()
    clone.query = projection
    return clone


def _patched_in_bulk(
    self: QuerySet, id_list: Any = None, *, field_name: str = "pk"
) -> dict[Any, Any]:
    if _shadow.is_in_shadow_stock_eval():
        if self._query is None or is_tracked_query(self._query):
            _materialize_django_query(self, "shadow_check")
        return _ORIG_METHODS["in_bulk"](self, id_list=id_list, field_name=field_name)
    if type(self) is not QuerySet and not _has_standard_read_methods(self, "in_bulk"):
        return _ORIG_METHODS["in_bulk"](self, id_list=id_list, field_name=field_name)

    is_probe = False
    if not _FAST_NATIVE_OK:
        bypass, is_probe = _enter_read_gate()
        if bypass:
            target = (
                self
                if (self._query is not None and not is_tracked_query(self._query))
                else _build_stock_queryset_for_read(self, _bypass_reason())
            )
            return _ORIG_METHODS["in_bulk"](target, id_list=id_list, field_name=field_name)

    self = _in_bulk_source(self, field_name)
    fallback_id_list = [id_list]
    try:
        return _patched_in_bulk_impl(self, id_list, field_name, fallback_id_list)
    except BaseException as exc:
        if not _FAIL_OPEN_ENABLED or not _should_fail_open_for_exception(exc):
            raise
        _record_fail_open_failure("in_bulk", self.model, exc)
        stock_qs = _build_stock_queryset_for_read(self, "fail_open")
        with _fail_open_stock_context():
            return _ORIG_METHODS["in_bulk"](
                stock_qs, id_list=fallback_id_list[0], field_name=field_name
            )
    finally:
        if is_probe:
            _release_read_probe_if_held()


def _has_bulk_key_alias(query: sql.Query, field_name: str) -> bool:
    return (
        field_name in query.annotations
        or field_name in query.extra
        or (field_name == "pk" and query.get_meta().pk.attname in query.extra)
    )


def _aliased_bulk_projection(
    qs: QuerySet, field_name: str, selected: tuple[str, ...], query: sql.Query,
) -> tuple[QuerySet, Callable, Callable, str]:
    """Keep an unambiguous lookup column beside the requested projection."""
    opts = qs.model._meta
    field = opts.pk if field_name == "pk" else opts.get_field(field_name)
    used = set(selected) | query.annotations.keys() | query.extra.keys()
    candidates = (f"stochelo_bulk_key{i}" for i in count())
    name = next(k for k in candidates if k not in used and not hasattr(qs.model, k))
    column = field.get_col(query.clone().get_initial_alias())
    rows = qs.annotate(**{name: column}).values_list(name, *selected)
    if isinstance(column, ColPairs) and qs._native_plan is not None and rows._native_plan is None:
        rows.query._stochelo_fallback_reason = "composite_bulk_projection"
    iterator = qs._iterable_class
    if issubclass(iterator, ValuesIterable):
        def value(row):
            return dict(zip(selected, row[1:], strict=True))
    elif issubclass(iterator, NamedValuesListIterable):
        visible = field_name in selected
        row_type = create_namedtuple_class(*(selected if visible else (field_name, *selected)))

        def value(row):
            return row_type._make(row[1:] if visible else row)
    elif issubclass(iterator, FlatValuesListIterable):
        value = operator.itemgetter(1)
    else:
        value = operator.itemgetter(slice(1, None))
    return rows, operator.itemgetter(0), value, name


def _prepare_in_bulk_projection(
    qs: QuerySet, field_name: str, query: sql.Query | None = None,
) -> tuple[QuerySet, Callable, Callable, str]:
    def _identity_obj(obj: Any) -> Any:
        return obj

    iter_cls = qs._iterable_class
    if issubclass(iter_cls, ModelIterable):
        return qs, operator.attrgetter(field_name), _identity_obj, field_name
    if not qs._cloning_enabled:
        qs = qs._clone()
    selected_fields = qs._native_select_keys if query is None else tuple(
        query.selected or (*query.extra_select, *query.values_select, *query.annotation_select)
    )
    if field_name in qs._native_annotations or (
        query is not None and _has_bulk_key_alias(query, field_name)
    ):
        return _aliased_bulk_projection(qs, field_name, selected_fields, query or qs.query)
    qs_vals: QuerySet = qs
    get_obj: Any = _identity_obj
    if issubclass(iter_cls, ValuesIterable):
        values_select = query.values_select if query is not None else (
            qs._fields or tuple(k for k in selected_fields if k not in qs._native_annotations)
        )
        if field_name not in values_select:
            qs_vals = qs_vals.values(field_name, *selected_fields)

            def _pop_key_obj(obj: dict[str, Any]) -> dict[str, Any]:
                del obj[field_name]
                return obj

            get_obj = _pop_key_obj
        get_key: Any = operator.itemgetter(field_name)
    elif issubclass(iter_cls, ValuesListIterable):
        try:
            field_index = selected_fields.index(field_name)
        except ValueError:
            field_index = 0
            if issubclass(iter_cls, NamedValuesListIterable):
                qs_vals = qs_vals.values_list(field_name, *selected_fields, named=True)
            else:
                qs_vals = qs_vals.values_list(field_name, *selected_fields)
                get_obj = operator.itemgetter(slice(1, None))
        get_key = operator.itemgetter(field_index)
    else:
        values_select = query.values_select if query is not None else qs._fields or selected_fields
        if values_select == (field_name,):
            get_key = _identity_obj
        else:
            qs_vals = qs_vals.values_list(field_name, *selected_fields)
            get_key = operator.itemgetter(0)
            get_obj = operator.itemgetter(1)

    return qs_vals, get_key, get_obj, field_name


def _needs_outer_bulk_filter(qs: QuerySet, lookup: str) -> bool:
    plan = qs._native_plan
    if plan is not None:
        return bool(
            qs._native_state_mask & _MASK_HAS_WINDOW or plan.has_qualify()
            or (plan.has_distinct_on() and lookup not in qs._native_distinct_fields)
        )
    query = qs._query
    return bool(
        query is not None and not query.combinator and (
            (query.distinct_fields and lookup not in query.distinct_fields)
            or query.where.contains_over_clause
            or any(expr.contains_over_clause for expr in query.annotation_select.values())
        )
    )


def _filter_bulk_keys(qs: QuerySet, lookup: str, ids: tuple[Any, ...]) -> QuerySet:
    """Use Django's QUALIFY wrapper to apply each batch after ranking or DISTINCT ON."""
    name = f"{lookup}__in"
    if not _needs_outer_bulk_filter(qs, lookup):
        return qs.filter(**{name: ids})
    target = qs._clone()
    query = _materialize_django_query(target, "has_annotations_or_expressions")
    batch, _ = query.build_filter((name, ids))
    for predicate in batch.leaves():
        predicate.contains_over_clause = True
    query.where = type(query.where)([query.where, batch])
    return target


def _patched_in_bulk_impl(
    self: QuerySet,
    id_list: Any,
    field_name: str,
    fallback_id_list: list[Any],
) -> dict[Any, Any]:
    plan = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    retained = None
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            return _patched_in_bulk_impl(recovered, id_list, field_name, fallback_id_list)
        if not (
            (id_list is not None and _needs_outer_bulk_filter(self, field_name))
            or (
                HAS_FETCH_MODES and self._fields is not None and self._query is not None
                and _has_bulk_key_alias(self._query, field_name)
            )
        ):
            return _ORIG_METHODS["in_bulk"](self, id_list=id_list, field_name=field_name)
        retained = self.query

    is_sliced = retained.is_sliced if retained is not None else plan.is_sliced()
    if is_sliced:
        _raise_django_api_error(
            TypeError("Cannot use 'limit' or 'offset' with in_bulk().")
        )
    if HAS_FETCH_MODES and id_list is not None and not id_list:
        record_native_execution(empty_short_circuit=True)
        if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
            _on_native_read_success()
        return {}
    iter_cls = self._iterable_class
    is_model_iter = issubclass(iter_cls, ModelIterable)
    if not is_model_iter:
        if not HAS_FETCH_MODES:
            _raise_django_api_error(
                TypeError("in_bulk() cannot be used with values() or values_list().")
            )
        if not issubclass(iter_cls, (ValuesIterable, ValuesListIterable, FlatValuesListIterable)):
            _raise_django_api_error(
                TypeError(f"in_bulk() cannot be used with {iter_cls.__name__}.")
            )

    opts = self.model._meta
    if field_name != "pk":
        unique_fields = [
            constraint.fields[0]
            for constraint in opts.total_unique_constraints
            if len(constraint.fields) == 1
        ]
        distinct_fields = (
            retained.distinct_fields if retained is not None else self._native_distinct_fields
        )
        if (
            not opts.get_field(field_name).unique
            and field_name not in unique_fields
            and distinct_fields != (field_name,)
        ):
            _raise_django_api_error(
                ValueError(
                    "in_bulk()'s field_name must be a unique field but %r isn't." % field_name
                )
            )

    if id_list is not None:
        if isinstance(id_list, (list, tuple, set, frozenset)):
            if not id_list:
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return {}
            id_tuple = id_list if type(id_list) is tuple else tuple(id_list)
        else:
            id_tuple = tuple(id_list)
            if not id_tuple:
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return {}
        fallback_id_list[0] = id_tuple
    else:
        id_tuple = None

    db_alias = _resolve_qs_db(self)
    conn_in_bulk = connections[db_alias]

    if not is_model_iter or retained is not None or (
        id_tuple is not None and _needs_outer_bulk_filter(self, field_name)
    ):
        qs_vals, get_key, get_obj, lookup = _prepare_in_bulk_projection(self, field_name, retained)
        if id_tuple is not None:
            batch_size = conn_in_bulk.ops.bulk_batch_size(list(opts.pk_fields), id_tuple)
            if batch_size and batch_size < len(id_tuple):
                rows_acc: list[Any] = []
                for offset in range(0, len(id_tuple), batch_size):
                    batch = id_tuple[offset : offset + batch_size]
                    rows_acc.extend(_filter_bulk_keys(qs_vals, lookup, batch))
                return {get_key(obj): get_obj(obj) for obj in rows_acc}
            target_vals = _filter_bulk_keys(qs_vals, lookup, id_tuple)
        else:
            target_vals = qs_vals._chain()
        return {get_key(obj): get_obj(obj) for obj in target_vals}

    ok, _, conn = _can_execute_plan(self, db_alias=db_alias, conn=conn_in_bulk)
    field_spec = schema.fields_by_lookup_name.get(field_name)
    deferred = self._native_deferred
    is_deferred_active = bool(deferred[0])
    can_direct_dict = (
        ok
        and not _shadow._SHADOW_ENABLED
        and (not _FAIL_OPEN_ENABLED or _can_repeat_fetch(self))
        and field_spec is not None
        and (not field_spec.is_foreign_key or field_name == field_spec.attname)
        and can_hydrate_model_natively(schema)
        and not self._native_select_related
        and not any(v.selected for v in self._native_annotations.values())
        and not self._prefetch_related_lookups
        and not is_deferred_active
        and not plan.has_group_by()
        and not plan.has_qualify()
    )

    if id_tuple is not None:
        batch_size = conn_in_bulk.ops.bulk_batch_size(list(opts.pk_fields), id_tuple)
        if batch_size and batch_size < len(id_tuple):
            objs_acc: list[Any] = []
            for offset in range(0, len(id_tuple), batch_size):
                batch = id_tuple[offset : offset + batch_size]
                objs_acc.extend(self.filter(**{f"{field_name}__in": batch}))
            return {getattr(obj, field_name): obj for obj in objs_acc}
        target_qs = self.filter(**{f"{field_name}__in": id_tuple})
    else:
        target_qs = self

    if (
        can_direct_dict
        and target_qs._native_plan is not None
        and conn is not None
    ):
        exec_plan: NativeQueryPlan = target_qs._native_plan
        if exec_plan.has_distinct_on():
            if not conn.features.can_distinct_on_fields:
                raise NotSupportedError(
                    "DISTINCT ON fields is not supported by this database backend"
                )
        for_update = target_qs._native_for_update
        ok_fu, fu_args, _ = _resolve_for_update_exec(
            for_update, conn, ModelIterable, exec_plan, ()
        )
        if ok_fu:
            if (
                (schema.default_ordering_edges and not target_qs._native_order_explicit)
                or target_qs._native_order_joins
            ):
                exec_plan, _ = attach_default_ordering_joins(
                    exec_plan,
                    schema,
                    target_qs._native_joins,
                    target_qs._native_order_explicit,
                    target_qs._native_order_joins,
                )
            if fu_args is not None:
                exec_plan = exec_plan.with_for_update(*fu_args)
            exec_plan = _prepare_function_plan(exec_plan, conn)
            ib_fetch_mode = getattr(self, "_fetch_mode", None) if HAS_FETCH_MODES else None
            wire_ok, wire_objs = try_execute_wire_plan_models(
                conn, schema, db_alias, exec_plan, fetch_mode=ib_fetch_mode
            )
            if wire_ok and wire_objs is not None:
                if self._known_related_objects and wire_objs:
                    _apply_known_related_objects(self, wire_objs)
                key_att = field_spec.attname
                result = {getattr(obj, key_att): obj for obj in wire_objs}
                record_native_execution()
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return result
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if is_empty:
                record_native_execution(empty_short_circuit=True)
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return {}
            wire_ok, wire_objs = try_execute_wire_model_select(
                conn, schema, db_alias, sql_str, params, fetch_mode=ib_fetch_mode
            )
            if wire_ok and wire_objs is not None:
                if self._known_related_objects and wire_objs:
                    _apply_known_related_objects(self, wire_objs)
                key_att = field_spec.attname
                result = {getattr(obj, key_att): obj for obj in wire_objs}
                record_native_execution()
                if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                    _on_native_read_success()
                return result
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            bool_mask_t, converters = resolve_colref_converters(
                schema, target_qs._native_select_refs, target_qs._native_joins, conn
            )
            if converters:
                rows = apply_row_converters(rows, converters, conn)
            key_idx = next(
                i for i, s in enumerate(schema.concrete_fields) if s.attname == field_spec.attname
            )
            result = hydrate_in_bulk(
                self.model,
                ModelState,
                db_alias,
                schema.attnames,
                list(bool_mask_t),
                key_idx,
                rows,
            )
            if result:
                if ib_fetch_mode is not None and ib_fetch_mode is not DEFAULT_FETCH_MODE:
                    apply_fetch_mode_to_models(list(result.values()), ib_fetch_mode)
                if self._known_related_objects:
                    _apply_known_related_objects(self, list(result.values()))
            record_native_execution()
            if _CIRCUIT_ERROR_COUNT or _CIRCUIT_OPEN:
                _on_native_read_success()
            return result

    if target_qs is self:
        target_qs = self._chain()
    return {getattr(obj, field_name): obj for obj in target_qs}


def _patched_create(self: QuerySet, **kwargs) -> Any:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return _ORIG_METHODS["create"](self, **kwargs)
    schema = get_write_schema(self._native_schema or get_native_schema(self.model))
    if schema is None:
        return _stock_create(self, kwargs, "model_inheritance_or_proxy")

    if schema.is_mti:
        ok_mti, mti_obj = native_mti_create(self, schema, kwargs, sys.modules[__name__])
        if ok_mti:
            if HAS_FETCH_MODES and mti_obj is not None:
                mti_obj._state.fetch_mode = getattr(self, "_fetch_mode", DEFAULT_FETCH_MODE)
            return mti_obj
        ok_mti_gen, mti_obj_gen = _try_native_mti_create(self, schema, kwargs)
        if ok_mti_gen:
            if HAS_FETCH_MODES and mti_obj_gen is not None:
                mti_obj_gen._state.fetch_mode = getattr(self, "_fetch_mode", DEFAULT_FETCH_MODE)
            return mti_obj_gen
        return _stock_create(self, kwargs, "model_inheritance_or_proxy")

    return _create_from_schema(self, schema, kwargs)


def _stock_create(source: QuerySet | Manager, kwargs: dict[str, Any], reason: str) -> Any:
    qs = source.get_queryset() if type(source) is Manager else source
    record_fallback_execution(reason)
    with suppress_nested_fallback_telemetry():
        return _ORIG_METHODS["create"](qs, **kwargs)


def _create_from_schema(
    self: QuerySet | Manager, schema: ModelNativeSchema, kwargs: dict[str, Any]
) -> Any:
    ok_create, reason = can_native_create(schema)
    if not ok_create:
        return _stock_create(self, kwargs, reason or "custom_save_or_init")

    cls = self.model
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    has_custom_save = cls.save is not models.Model.save
    if has_custom_save and not is_installed():
        return _stock_create(self, kwargs, "custom_save_or_init")

    qs = None if type(self) is Manager else self
    if qs is not None:
        qs._for_write = True
    db_alias = _resolve_qs_db(self, for_write=True)
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        return _stock_create(self, kwargs, connection_reason)

    init_required = requires_model_init(schema, kwargs, db_alias, in_transaction=conn.in_atomic_block)
    if init_required or not can_fast_direct_create(schema) or (
        schema.file_fields and kwargs_has_uncommitted_file(schema, kwargs)
    ):
        reverse_one_to_one_fields = frozenset(kwargs).intersection(
            cls._meta._reverse_one_to_one_field_names
        )
        if reverse_one_to_one_fields:
            raise ValueError(
                "The following fields do not exist in this model: %s"
                % ", ".join(reverse_one_to_one_fields)
            )
        obj = None
        if not init_required and can_hydrate_model_natively(schema):
            fast_inst = try_fast_create_instance_and_params(
                schema, kwargs, db_alias, conn, extract_params=False, adding=True
            )
            if fast_inst is not None:
                obj, _, _, rev_o2o_entries = fast_inst
                if rev_o2o_entries:
                    for rel_obj, rev_name in rev_o2o_entries:
                        rel_obj._state.fields_cache[rev_name] = obj
        if obj is None:
            obj = cls(**kwargs)
        if has_custom_save:
            obj.save(force_insert=True, using=db_alias)
        else:
            native_model_save(
                obj,
                force_insert=True,
                force_update=False,
                using=db_alias,
                update_fields=None,
                orig_save=_ORIG_MODEL_METHODS.get("save", models.Model.save),
            )
        if HAS_FETCH_MODES:
            obj._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        return obj

    try:
        fast_res = try_fast_create_instance_and_params(
            schema, kwargs, db_alias, conn, extract_params=True, adding=False
        )
    except Exception as exc:
        mark_write_error(conn, exc)
        raise
    if fast_res is not None:
        instance, db_params, include_pk, reverse_o2o = fast_res
        assert db_params is not None
        returning_pk = (not include_pk) and schema.pk_is_auto
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        try:
            specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
            validate_pg_write_bindings(conn, specs, db_params)
            wire_ok, wire_res = try_execute_wire_write(
                conn, sql_str, db_params, returning_single=returning_pk
            )
            if wire_ok and wire_res is not None:
                if returning_pk:
                    _, ret_val = wire_res
                    if ret_val is None:
                        raise RuntimeError("INSERT RETURNING did not return generated primary key")
                    instance.__dict__[schema.pk_spec.attname] = ret_val
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(db_params, conn))
                    if returning_pk:
                        row = cursor.fetchone()
                        if row is None:
                            raise RuntimeError(
                                "INSERT RETURNING did not return generated primary key"
                            )
                        instance.__dict__[schema.pk_spec.attname] = row[0]
        except Exception as exc:
            mark_write_error(conn, exc)
            raise
        if reverse_o2o:
            for rel_obj, rev_name in reverse_o2o:
                rel_obj._state.fields_cache[rev_name] = instance
        record_native_execution()
        if post_save.receivers and not concrete_cls._meta.auto_created and post_save.has_listeners(cls):
            post_save.send(
                sender=cls,
                instance=instance,
                created=True,
                update_fields=None,
                raw=False,
                using=db_alias,
            )
        if HAS_FETCH_MODES:
            instance._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        return instance

    (
        ok_payload,
        db_params,
        all_values,
        fields_cache,
        include_pk,
        omitted_entries,
        payload_reason,
    ) = prepare_create_payload(schema, kwargs)
    if (
        not ok_payload
        or db_params is None
        or all_values is None
        or (schema.allowed_db_returning_field_objs and not conn.features.can_return_columns_from_insert)
    ):
        return _stock_create(self, kwargs, payload_reason or "unsupported_filter_or_value")

    try:
        instance = _execute_native_insert(
            schema,
            db_alias,
            conn,
            db_params,
            all_values,
            fields_cache,
            include_pk,
            omitted_entries,
        )
    except Exception as exc:
        mark_write_error(conn, exc)
        raise
    record_native_execution()
    if post_save.receivers and not concrete_cls._meta.auto_created and post_save.has_listeners(cls):
        post_save.send(
            sender=cls,
            instance=instance,
            created=True,
            update_fields=None,
            raw=False,
            using=db_alias,
        )
    if HAS_FETCH_MODES:
        instance._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
    return instance


def _patched_bulk_create(
    self: QuerySet,
    objs,
    batch_size=None,
    ignore_conflicts: bool = False,
    update_conflicts: bool = False,
    update_fields=None,
    unique_fields=None,
):
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return _ORIG_METHODS["bulk_create"](
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")

    if ignore_conflicts or update_conflicts or update_fields is not None or unique_fields is not None:
        return native_bulk_create_with_conflicts(
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
            orig_bulk_create=_ORIG_METHODS["bulk_create"],
        )

    schema = get_write_schema(self._native_schema or get_native_schema(self.model))
    if schema is None:
        record_fallback_execution("model_inheritance_or_proxy")
        return _ORIG_METHODS["bulk_create"](
            self, objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    ok_bulk, reason = can_native_bulk_create(schema)
    if not ok_bulk:
        record_fallback_execution(reason or "custom_field_presave_or_default")
        return _ORIG_METHODS["bulk_create"](
            self, objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    if not objs:
        return objs

    objs_list = list(objs)
    if not objs_list:
        return objs_list

    self._for_write = True
    db_alias = self.db
    conn = connections[db_alias]
    connection_reason = native_connection_fallback(conn, write_schema=schema)
    if (
        connection_reason is not None
        or not conn.features.can_return_rows_from_bulk_insert
        or (ignore_conflicts and not conn.features.supports_ignore_conflicts)
    ):
        record_fallback_execution(connection_reason or "unsupported_vendor")
        return _ORIG_METHODS["bulk_create"](
            self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    if needs_django_integer_binding(conn, schema, objs_list):
        record_fallback_execution("unsupported_filter_or_value")
        return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)

    model_cls = self.model
    if (
        not ignore_conflicts
        and conn.vendor == "postgresql"
        and try_pg_direct_bulk_create_all(
            conn, schema, model_cls, objs_list, db_alias, batch_size
        )
    ):
        return objs_list

    pk_attname = schema.pk_spec.attname

    for obj in objs_list:
        if type(obj) is not model_cls:
            record_fallback_execution("unsupported_filter_or_value")
            return _ORIG_METHODS["bulk_create"](
                self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
            )

    objs_with_pk, objs_without_pk = prepare_bulk_create_groups(objs_list, schema)

    if objs_without_pk and (
        (not schema.insert_columns_without_pk and not schema.generated_fields)
        or (
            conn.vendor == "sqlite"
            and not ignore_conflicts
            and not schema.is_composite_pk
            and schema.pk_spec.is_fast_int
            and not schema.pk_spec.field.db_returning
        )
    ):
        record_fallback_execution("unsupported_write_option")
        return _ORIG_METHODS["bulk_create"](
            self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    step_with_pk, step_without_pk, split = bulk_create_batch_steps(
        conn, schema, objs_with_pk, objs_without_pk, batch_size
    )
    if schema.file_fields:
        if split and any(kwargs_has_uncommitted_file(schema, obj.__dict__) for obj in objs_list):
            record_fallback_execution("uncommitted_file")
            return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)
        for obj in objs_list:
            commit_uncommitted_file_fields(obj, schema.file_fields, add=True)

    needs_returning = needs_bulk_returning_plan(schema, objs_with_pk)
    if conn.vendor == "postgresql" and not schema.file_fields and not needs_returning:
        if objs_with_pk and not objs_without_pk:
            step_single = batch_size if batch_size is not None else len(objs_with_pk)
            if try_pg_copy_bulk_group(conn, schema, objs_with_pk, db_alias, step_single):
                record_native_execution(empty_short_circuit=False)
                return objs_list
        elif objs_without_pk and not objs_with_pk:
            step_single = batch_size if batch_size is not None else len(objs_without_pk)
            if try_pg_unnest_bulk_group(conn, schema, objs_without_pk, db_alias, step_single):
                record_native_execution(empty_short_circuit=False)
                return objs_list

    has_non_unnest_field = any(
        s.is_json
        or s.is_binary
        or s.is_pg_array
        or s.is_pg_range
        or s.is_pg_hstore
        or s.is_pg_search_vector
        or s.is_generated
        or s.is_custom_presave_ok
        for s in schema.concrete_fields
    )
    use_pg_unnest = conn.vendor == "postgresql" and not has_non_unnest_field

    def _pg_cast_types(specs) -> list[str]:
        types: list[str] = []
        for s in specs:
            target = s.field.target_field if s.is_foreign_key else s.field
            raw_ct = target.cast_db_type(conn)
            if "(" in raw_ct and ")" in raw_ct:
                raw_ct = raw_ct[: raw_ct.index("(")] + raw_ct[raw_ct.rindex(")") + 1 :]
            types.append(raw_ct)
        return types

    returning_plan_with = None
    params_with_pk = None
    if objs_with_pk:
        if schema.pg_write_casts or needs_returning:
            returning_plan_with = prepare_bulk_create_returning_group(
                schema,
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                is_with_pk=True,
                on_conflict=None,
                can_return=True,
            )
            if returning_plan_with is None:
                record_fallback_execution("unsupported_filter_or_value")
                return _ORIG_METHODS["bulk_create"](
                    self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
                )
        else:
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
            if params_with_pk is None:
                record_fallback_execution("unsupported_filter_or_value")
                return _ORIG_METHODS["bulk_create"](
                    self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
                )

    returning_plan_without = None
    params_without_pk = None
    if objs_without_pk:
        if schema.pg_write_casts or schema.allowed_db_returning_field_objs:
            returning_plan_without = prepare_bulk_create_returning_group(
                schema,
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                is_with_pk=False,
                on_conflict=None,
                can_return=True,
            )
            if returning_plan_without is None:
                record_fallback_execution("unsupported_filter_or_value")
                return _ORIG_METHODS["bulk_create"](
                    self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
                )
        else:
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
            if params_without_pk is None:
                record_fallback_execution("unsupported_filter_or_value")
                return _ORIG_METHODS["bulk_create"](
                    self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
                )

    outer_ctx = (
        transaction.atomic(using=db_alias, savepoint=False)
        if split
        else nullcontext()
    )

    with outer_ctx:
        if objs_with_pk and returning_plan_with is not None:
            execute_bulk_create_returning_group(
                schema,
                objs_with_pk,
                returning_plan_with,
                conn,
                db_alias,
                step_with_pk,
                is_with_pk=True,
                on_conflict=None,
                unique_cols=[],
                update_cols=[],
            )
        elif objs_with_pk and not ignore_conflicts and try_pg_copy_bulk_group(
            conn, schema, objs_with_pk, db_alias, step_with_pk
        ):
            pass
        elif objs_with_pk and params_with_pk is not None:
            cols = list(schema.insert_columns_with_pk)
            col_count = len(cols)
            columnar_with = use_pg_unnest and len(objs_with_pk) > 1
            unnest_sql = (
                compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_with_pk),
                    None,
                    ignore_conflicts,
                )
                if columnar_with
                else None
            )
            with LazyCursor(conn) as lazy_cur:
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
                        exec_sql = compile_insert(
                            schema.table, cols, chunk_len, None, ignore_conflicts
                        )
                        chunk_params = params_with_pk[start * col_count : end * col_count]
                    wire_ok, _ = try_execute_wire_write(conn, exec_sql, chunk_params)
                    if not wire_ok:
                        cur = lazy_cur.get()
                        cur.execute(exec_sql, chunk_params)
            finalize_bulk_insert_objs(objs_with_pk, pk_attname, db_alias, None)

        if objs_without_pk and returning_plan_without is not None:
            execute_bulk_create_returning_group(
                schema,
                objs_without_pk,
                returning_plan_without,
                conn,
                db_alias,
                step_without_pk,
                is_with_pk=False,
                on_conflict=None,
                unique_cols=[],
                update_cols=[],
            )
        elif objs_without_pk and not ignore_conflicts and try_pg_unnest_bulk_group(
            conn, schema, objs_without_pk, db_alias, step_without_pk
        ):
            pass
        elif objs_without_pk and params_without_pk is not None:
            cols = list(schema.insert_columns_without_pk)
            col_count = len(cols)
            columnar_without = use_pg_unnest and len(objs_without_pk) > 1
            ret_col = None if ignore_conflicts else schema.pk_column
            unnest_sql = (
                compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk),
                    ret_col,
                    ignore_conflicts,
                )
                if columnar_without
                else None
            )
            returned_rows: list[Any] = []
            ret_pk_specs = (schema.pk_spec,)
            with LazyCursor(conn) as lazy_cur:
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
                        exec_sql = compile_insert(
                            schema.table, cols, chunk_len, ret_col, ignore_conflicts
                        )
                        chunk_params = params_without_pk[start * col_count : end * col_count]
                    if not ignore_conflicts:
                        wire_ok, wire_rows = try_execute_wire_write_returning(
                            conn, schema, ret_pk_specs, exec_sql, chunk_params
                        )
                        if wire_ok and wire_rows is not None:
                            returned_rows.extend(wire_rows)
                            continue
                        cur = lazy_cur.get()
                        cur.execute(exec_sql, chunk_params)
                        returned_rows.extend(cur.fetchall())
                    else:
                        wire_ok, _ = try_execute_wire_write(conn, exec_sql, chunk_params)
                        if not wire_ok:
                            cur = lazy_cur.get()
                            cur.execute(exec_sql, chunk_params)
            if not ignore_conflicts:
                finalize_bulk_insert_objs(objs_without_pk, pk_attname, db_alias, returned_rows)

    record_native_execution(empty_short_circuit=False)
    return objs_list


def _patched_bulk_update(self: QuerySet, objs, fields, batch_size=None) -> int:
    if _use_stock_for_filtered_write(self):
        if _should_bypass_for_write() or not (
            self._native_annotations or (self._query is not None and self._query.annotations)
        ):
            return _ORIG_METHODS["bulk_update"](self, objs, fields, batch_size=batch_size)
        target = _build_stock_queryset_for_read(self, "shadow_check")
        try:
            return native_bulk_update(target, objs, fields, batch_size, _ORIG_METHODS["bulk_update"])
        finally:
            self._for_write = target._for_write
    return native_bulk_update(self, objs, fields, batch_size, _ORIG_METHODS["bulk_update"])


def _patched_get_or_create(self: QuerySet, defaults=None, **kwargs) -> tuple[Any, bool]:
    if _use_stock_for_filtered_write(self):
        return _ORIG_METHODS["get_or_create"](self, defaults=defaults, **kwargs)
    orig_save = _ORIG_MODEL_METHODS.get("save", models.Model.save)
    return native_get_or_create(
        self,
        defaults,
        _ORIG_METHODS["get_or_create"],
        _ORIG_METHODS["create"],
        kwargs,
        orig_model_save=orig_save,
        model_save_patched=is_installed(),
    )


def _patched_update_or_create(
    self: QuerySet, defaults=None, create_defaults=None, **kwargs
) -> tuple[Any, bool]:
    if _use_stock_for_filtered_write(self):
        return _ORIG_METHODS["update_or_create"](
            self, defaults=defaults, create_defaults=create_defaults, **kwargs
        )
    orig_save = _ORIG_MODEL_METHODS.get("save", models.Model.save)
    return native_update_or_create(
        self,
        defaults,
        create_defaults,
        _ORIG_METHODS["update_or_create"],
        _ORIG_METHODS["create"],
        orig_save,
        kwargs,
        model_save_patched=is_installed(),
    )


def _collect_mti_save_hierarchy(
    schema: ModelNativeSchema,
) -> dict[type[models.Model], ModelNativeSchema] | None:
    concrete_cls = schema._concrete_model
    schemas_by_model: dict[type[models.Model], ModelNativeSchema] = {}
    stack: list[type[models.Model]] = [concrete_cls]
    while stack:
        cur = stack.pop()
        if cur in schemas_by_model:
            continue
        cur_schema = schema if cur is schema.model else get_write_schema(get_native_schema(cur))
        if cur_schema is None or cur_schema.is_composite_pk:
            return None
        opts = cur._meta
        if opts.order_with_respect_to is not None or opts.select_on_save:
            return None
        if not is_standard_base_manager(cur):
            return None
        for spec in cur_schema.local_concrete_fields:
            if (
                spec.is_generated
                or spec.is_file
                or spec.has_now_db_default
                or not _field_supports_native_insert(spec.field)
            ):
                return None
        if opts.db_returning_fields and any(
            f != opts.pk and f not in cur_schema.const_db_default_field_objs
            for f in opts.db_returning_fields
        ):
            return None
        schemas_by_model[cur] = cur_schema
        for parent_model, ptr_field in opts.parents.items():
            if ptr_field is None or parent_model._meta.abstract or parent_model._meta.proxy:
                return None
            stack.append(parent_model)
    return schemas_by_model


def _try_native_mti_model_save(
    instance: models.Model,
    schema: ModelNativeSchema,
    *,
    force_insert: Any = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Any = None,
) -> bool:
    if _is_nested_fallback():
        return False
    if update_fields is not None and type(update_fields) not in (list, tuple, set, frozenset):
        return False
    origin = instance.__class__
    concrete_cls = schema._concrete_model
    if (
        not has_standard_save_internals(origin)
        or origin._save_parents is not models.Model._save_parents
        or getattr(origin._validate_force_insert, "__func__", None)
        is not getattr(models.Model._validate_force_insert, "__func__", None)
        or origin._prepare_related_fields_for_save is not models.Model._prepare_related_fields_for_save
    ):
        return False
    if (
        not concrete_cls._meta.auto_created
        and pre_save.receivers
        and _signal_has_listeners(pre_save, origin, schema._model_weakref)
    ):
        return False
    schemas_by_model = _collect_mti_save_hierarchy(schema)
    if schemas_by_model is None:
        return False

    if using:
        db_alias = using
    elif not router.routers:
        db_alias = instance._state.db or _DEFAULT_DB_ALIAS
    else:
        db_alias = router.db_for_write(origin, instance=instance)
    conn = connections[db_alias]
    if not is_supported_native_vendor(conn, write_schema=schema):
        return False

    instance._prepare_related_fields_for_save(operation_name="save")
    if force_insert and (force_update or update_fields):
        raise ValueError("Cannot force both insert and updating in model saving.")

    deferred_non_generated_fields = {
        f.attname
        for f in origin._meta.concrete_fields
        if f.attname not in instance.__dict__ and f.generated is False
    }
    resolved_update_fields: frozenset[str] | None = None
    if update_fields is not None:
        if not update_fields:
            record_native_execution(empty_short_circuit=True)
            return True
        resolved_update_fields = frozenset(update_fields)
        not_updatable = resolved_update_fields.difference(origin._meta._non_pk_concrete_field_names)
        if not_updatable:
            raise ValueError(
                "The following fields do not exist in this model, are m2m "
                "fields, primary keys, or are non-concrete fields: %s"
                % ", ".join(not_updatable)
            )
    elif (
        not force_insert
        and deferred_non_generated_fields
        and db_alias == instance._state.db
        and instance._is_pk_set()
    ):
        field_names: set[str] = set()
        pk_fields = origin._meta.pk_fields
        for field in origin._meta.concrete_fields:
            if field not in pk_fields and not hasattr(field, "through"):
                field_names.add(field.attname)
        loaded_fields = field_names.difference(deferred_non_generated_fields)
        if loaded_fields:
            resolved_update_fields = frozenset(loaded_fields)

    inst_dict = instance.__dict__
    if deferred_non_generated_fields:
        if resolved_update_fields is None:
            return False
        for m_schema in schemas_by_model.values():
            for spec in m_schema.local_concrete_fields:
                if (
                    spec.name in resolved_update_fields or spec.attname in resolved_update_fields
                ) and spec.attname not in inst_dict:
                    return False

    for lvl_cls, m_schema in schemas_by_model.items():
        lvl_pk_field = lvl_cls._meta.pk
        if (
            lvl_pk_field.attname not in inst_dict or inst_dict[lvl_pk_field.attname] is None
        ) and getattr(
            lvl_pk_field.get_pk_value_on_save, "__func__", None
        ) is not models.Field.get_pk_value_on_save:
            return False
        for spec in m_schema.local_concrete_fields:
            if spec.is_generated or spec.attname not in inst_dict or spec.auto_now:
                continue
            raw_v = inst_dict[spec.attname]
            if isinstance(raw_v, DatabaseDefault):
                if (
                    spec.has_const_db_default
                    and spec.field.has_db_default()
                    and getattr(raw_v, "expression", None) == spec.field._db_default_expression
                ):
                    raw_v = resolve_const_db_default(spec)
                else:
                    return False
            elif isinstance(raw_v, (BaseExpression, Combinable, QuerySet)):
                return False
            if spec.auto_now_add and raw_v is None:
                continue
            ok_chk, _, _ = _prep_write_scalar(spec, raw_v)
            if not ok_chk:
                return False

    validated_fi = origin._validate_force_insert(force_insert)
    qn = conn.ops.quote_name

    def _prep_lvl_field(spec: Any, *, add: bool) -> Any:
        if spec.auto_now or (add and spec.auto_now_add):
            val = compute_auto_now_value(spec)
            setattr(instance, spec.attname, val)
        else:
            val = getattr(instance, spec.attname)
            if isinstance(val, DatabaseDefault):
                val = resolve_const_db_default(spec)
        ok_p, db_p, _ = _prep_write_scalar(spec, val)
        if not ok_p:
            raise RuntimeError(f"Unexpected unpreparable value for {spec.attname}")
        return db_p

    def _save_table_native(
        lvl_cls: type[models.Model],
        force_insert_lvl: bool,
        force_update_lvl: bool,
    ) -> bool:
        lvl_meta = lvl_cls._meta
        lvl_schema = schemas_by_model[lvl_cls]
        pk_field = lvl_meta.pk
        pk_spec = lvl_schema.pk_spec
        non_pk_specs = [
            s for s in lvl_schema.local_concrete_fields if s.field is not pk_field and not s.is_generated
        ]
        if resolved_update_fields is not None:
            non_pk_specs = [
                s
                for s in non_pk_specs
                if s.name in resolved_update_fields or s.attname in resolved_update_fields
            ]
        if not instance._is_pk_set(lvl_meta):
            pk_val = pk_field.get_pk_value_on_save(instance)
            setattr(instance, pk_field.attname, pk_val)
        pk_set = instance._is_pk_set(lvl_meta)
        if not pk_set and (force_update_lvl or resolved_update_fields is not None):
            raise ValueError("Cannot force an update in save() with no primary key.")

        eff_force_insert = force_insert_lvl
        if (
            not eff_force_insert
            and not force_update_lvl
            and instance._state.adding
            and all(f.has_default() or f.has_db_default() for f in lvl_meta.pk_fields)
        ):
            eff_force_insert = True

        updated = False
        if pk_set and not eff_force_insert:
            raw_pk = getattr(instance, pk_spec.attname)
            ok_pk, db_pk, _ = _prep_write_scalar(pk_spec, raw_pk)
            if not ok_pk:
                raise RuntimeError(f"Unexpected unpreparable primary key for {pk_spec.attname}")
            if not non_pk_specs:
                if resolved_update_fields is not None:
                    updated = True
                else:
                    exists_sql = (
                        f"SELECT 1 AS {qn('a')} FROM {qn(lvl_schema.table)} "
                        f"WHERE {qn(lvl_schema.table)}.{qn(pk_spec.column)} = %s LIMIT 1"
                    )
                    with conn.cursor() as cursor:
                        cursor.execute(exists_sql, resolve_db_params((db_pk,), conn))
                        updated = cursor.fetchone() is not None
            else:
                set_clauses: list[str] = []
                upd_params: list[Any] = []
                for fspec in non_pk_specs:
                    db_v = _prep_lvl_field(fspec, add=False)
                    set_clauses.append(f"{qn(fspec.column)} = %s")
                    upd_params.append(db_v)
                upd_params.append(db_pk)
                upd_sql = (
                    f"UPDATE {qn(lvl_schema.table)} SET {', '.join(set_clauses)} "
                    f"WHERE {qn(lvl_schema.table)}.{qn(pk_spec.column)} = %s"
                )
                upd_tuple = tuple(upd_params)
                wire_ok, wire_res = try_execute_wire_write(conn, upd_sql, upd_tuple)
                if wire_ok and wire_res is not None:
                    updated = wire_res[0] > 0
                else:
                    with conn.cursor() as cursor:
                        cursor.execute(upd_sql, resolve_db_params(upd_tuple, conn))
                        updated = cursor.rowcount > 0
            if not updated:
                if force_update_lvl:
                    raise origin.NotUpdated("Forced update did not affect any rows.")
                if resolved_update_fields is not None:
                    raise origin.NotUpdated("Save with update_fields did not affect any rows.")

        if not updated:
            auto_f = lvl_meta.auto_field
            insert_specs = [
                s
                for s in lvl_schema.local_concrete_fields
                if not s.is_generated and (pk_set or s.field is not auto_f)
            ]
            ins_params: list[Any] = []
            for fspec in insert_specs:
                db_v = _prep_lvl_field(fspec, add=True)
                ins_params.append(db_v)
            returning_pk = (not pk_set) and (auto_f is not None)
            ins_sql = compile_insert(
                lvl_schema.table,
                [s.column for s in insert_specs],
                1,
                auto_f.column if returning_pk else None,
            )
            ins_tuple = tuple(ins_params)
            wire_ok, wire_res = try_execute_wire_write(
                conn, ins_sql, ins_tuple, returning_single=returning_pk
            )
            if wire_ok and wire_res is not None:
                if returning_pk:
                    _, ret_val = wire_res
                    if ret_val is None:
                        raise RuntimeError("INSERT RETURNING did not return generated primary key")
                    setattr(instance, auto_f.attname, ret_val)
            else:
                with conn.cursor() as cursor:
                    cursor.execute(ins_sql, resolve_db_params(ins_tuple, conn))
                    if returning_pk:
                        row = cursor.fetchone()
                        if row is None:
                            raise RuntimeError(
                                "INSERT RETURNING did not return generated primary key"
                            )
                        setattr(instance, auto_f.attname, row[0])
        return updated

    def _save_parents_native(
        lvl_cls: type[models.Model],
        force_insert_tuple: tuple[type[models.Model], ...],
        updated_parents: dict[type[models.Model], bool],
    ) -> bool:
        inserted = False
        for parent, ptr_field in lvl_cls._meta.parents.items():
            if (
                ptr_field
                and getattr(instance, parent._meta.pk.attname) is None
                and getattr(instance, ptr_field.attname) is not None
            ):
                setattr(instance, parent._meta.pk.attname, getattr(instance, ptr_field.attname))
            parent_updated = updated_parents.get(parent)
            if parent_updated is None:
                parent_inserted = _save_parents_native(parent, force_insert_tuple, updated_parents)
                p_upd = _save_table_native(
                    parent,
                    force_insert_lvl=(parent_inserted or issubclass(parent, force_insert_tuple)),
                    force_update_lvl=False,
                )
                if not p_upd:
                    inserted = True
                updated_parents[parent] = p_upd
            elif not parent_updated:
                inserted = True
            if ptr_field:
                setattr(instance, ptr_field.attname, instance._get_pk_val(parent._meta))
                if ptr_field.is_cached(instance):
                    ptr_field.delete_cached_value(instance)
        return inserted

    with transaction.atomic(using=db_alias, savepoint=False):
        parent_inserted = _save_parents_native(concrete_cls, validated_fi, {})
        updated = _save_table_native(
            concrete_cls,
            force_insert_lvl=bool(validated_fi or parent_inserted),
            force_update_lvl=force_update,
        )

    instance._state.db = db_alias
    instance._state.adding = False
    if (
        not concrete_cls._meta.auto_created
        and post_save.receivers
        and _signal_has_listeners(post_save, origin, schema._model_weakref)
    ):
        post_save.send(
            sender=origin,
            instance=instance,
            created=(not updated),
            update_fields=resolved_update_fields,
            raw=False,
            using=db_alias,
        )
    record_native_execution()
    return True


def _try_native_mti_create(
    qs: QuerySet,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[bool, Any]:
    cls = schema.model
    concrete_cls = schema._concrete_model
    if (
        not schema.standard_save_methods
        or cls.save is not models.Model.save
        or not has_standard_save_internals(cls)
        or cls._save_parents is not models.Model._save_parents
        or getattr(cls._validate_force_insert, "__func__", None)
        is not getattr(models.Model._validate_force_insert, "__func__", None)
        or cls._prepare_related_fields_for_save is not models.Model._prepare_related_fields_for_save
    ):
        return False, None
    if (
        not concrete_cls._meta.auto_created
        and pre_save.receivers
        and _signal_has_listeners(pre_save, cls, schema._model_weakref)
    ):
        return False, None
    if any(isinstance(v, (BaseExpression, Combinable, QuerySet)) for v in kwargs.values()):
        return False, None
    if _collect_mti_save_hierarchy(schema) is None:
        return False, None
    qs._for_write = True
    db_alias = _resolve_qs_db(qs, for_write=True)
    if not is_supported_native_vendor(connections[db_alias], write_schema=schema):
        return False, None
    obj = cls(**kwargs)
    handled = _try_native_mti_model_save(
        obj,
        schema,
        force_insert=True,
        force_update=False,
        using=db_alias,
        update_fields=None,
    )
    if handled:
        return True, obj
    record_fallback_execution("model_inheritance_or_proxy")
    with suppress_nested_fallback_telemetry():
        _ORIG_MODEL_METHODS["save"](obj, force_insert=True, using=db_alias)
    return True, obj


def _try_native_mti_refresh_from_db(
    instance: models.Model,
    schema: ModelNativeSchema,
    *,
    using: str | None = None,
    fields: Any = None,
) -> bool:
    if _is_nested_fallback():
        return False
    cls = instance.__class__
    if not is_standard_base_manager(cls):
        return False
    raw_pk = instance.__dict__.get(schema.pk_spec.attname)
    if raw_pk is None:
        return False
    ok_pk, prepped_pk, _ = _prep_write_scalar(schema.pk_spec, raw_pk)
    if not ok_pk:
        return False

    db_alias = using or (
        instance._state.db or _DEFAULT_DB_ALIAS
        if not router.routers
        else router.db_for_read(cls, instance=instance)
    )
    conn = connections[db_alias]
    if not is_supported_native_vendor(conn):
        return False

    inst_dict = instance.__dict__
    fields_set: set[str] | None = None
    if fields is None:
        instance._prefetched_objects_cache = {}
        target_specs = tuple(s for s in schema.concrete_fields if s.attname in inst_dict)
        if not target_specs:
            return False
    else:
        if not fields:
            return True
        fields_set = set(fields)
        prefetched_cache = getattr(instance, "_prefetched_objects_cache", None)
        if prefetched_cache:
            for fld in list(fields_set):
                if fld in prefetched_cache:
                    prefetched_cache.pop(fld, None)
                    fields_set.discard(fld)
            if not fields_set:
                return True
        resolved_specs = [schema.pk_spec]
        seen_att = {schema.pk_spec.attname}
        for fld in fields_set:
            sp = schema.fields_by_lookup_name.get(fld)
            if sp is None:
                return False
            if sp.attname not in seen_att:
                seen_att.add(sp.attname)
                resolved_specs.append(sp)
        target_specs = tuple(resolved_specs)

    plan, joins = make_initial_plan(schema)
    plan = plan.with_filter(NativeFilter.atom(schema.pk_column, "exact", prepped_pk, None), False)
    col_refs = tuple((s.parent_join_key, s.column) for s in target_specs)
    plan = _prepare_function_plan(plan.with_select_columns(list(col_refs)), conn)
    is_empty, sql_str, params = plan.compile_select(conn.vendor)
    if is_empty:
        raise cls.DoesNotExist(
            "%s matching query does not exist." % cls._meta.object_name
        )
    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()
    if row is None:
        raise cls.DoesNotExist(
            "%s matching query does not exist." % cls._meta.object_name
        )
    bool_mask_t, converters = resolve_colref_converters(schema, col_refs, joins, conn)
    rows_conv = apply_row_converters([row], converters, conn) if converters else [row]
    final_row = rows_conv[0]
    for idx, sp in enumerate(target_specs):
        val = final_row[idx]
        if bool_mask_t[idx] and val in (1, 0):
            val = bool(val)
        inst_dict[sp.attname] = val
        if sp.field.is_relation and sp.field.is_cached(instance):
            sp.field.delete_cached_value(instance)
    for rel_field in chain(cls._meta.related_objects, cls._meta.private_fields):
        if (
            (fields_set is None or rel_field.name in fields_set)
            and rel_field.is_relation
            and rel_field.is_cached(instance)
        ):
            rel_field.delete_cached_value(instance)
    instance._state.db = db_alias
    record_native_execution()
    return True


def _try_native_proxy_model_delete(
    instance: models.Model,
    *,
    using: str | None = None,
    keep_parents: bool = False,
) -> tuple[bool, tuple[int, dict[str, int]] | None]:
    model = instance.__class__
    if not model._meta.proxy or model.delete is not models.Model.delete:
        return False, None
    concrete_cls = model._meta.concrete_model
    concrete_schema = get_native_schema(concrete_cls)
    if (
        concrete_schema is None
        or concrete_schema.is_mti
        or concrete_schema.is_composite_pk
    ):
        return False, None
    proxy_schema = get_native_schema(model)
    if proxy_schema is None:
        return False, None
    if (
        (pre_delete.receivers and _signal_has_listeners(pre_delete, model, proxy_schema._model_weakref))
        or (post_delete.receivers and _signal_has_listeners(post_delete, model, proxy_schema._model_weakref))
    ):
        return False, None
    ok_del, _ = can_native_delete(concrete_schema)
    if not ok_del:
        return False, None
    ok_proxy_del, _ = can_native_delete(proxy_schema)
    if not ok_proxy_del:
        return False, None
    raw_pk = getattr(instance, concrete_schema.pk_spec.attname)
    ok_pk, prepped_pk, _ = _prep_write_scalar(concrete_schema.pk_spec, raw_pk)
    if not ok_pk:
        return False, None
    db_alias = using or router.db_for_write(model, instance=instance)
    conn = connections[db_alias]
    if not is_supported_native_vendor(conn):
        return False, None
    qn = conn.ops.quote_name
    sql_str = (
        f"DELETE FROM {qn(concrete_schema.table)} "
        f"WHERE {qn(concrete_schema.pk_column)} IN (%s)"
    )
    pk_params = (prepped_pk,)
    with transaction.mark_for_rollback_on_error(using=db_alias):
        wire_ok, wire_res = try_execute_wire_write(conn, sql_str, pk_params)
        if wire_ok and wire_res is not None:
            deleted = wire_res[0]
        else:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(pk_params, conn))
                deleted = cursor.rowcount
    setattr(instance, concrete_cls._meta.pk.attname, None)
    record_native_execution()
    deleted_int = int(deleted) if deleted and deleted > 0 else 0
    return True, (deleted_int, {model._meta.label: deleted_int})


def _try_native_mti_update(
    qs: QuerySet,
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[bool, int]:
    if schema.is_composite_pk:
        return False, 0
    kwargs_by_model: dict[type[models.Model], dict[str, Any]] = {}
    for key, val in kwargs.items():
        if isinstance(val, QuerySet):
            return False, 0
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return False, 0
        owner_model = spec.field.model
        if owner_model not in schema.parent_join_key_by_model:
            return False, 0
        kwargs_by_model.setdefault(owner_model, {})[key] = val
    if not kwargs_by_model:
        return False, 0

    assign_subquery_dbs: set[str] = set()
    prepared_targets: list[tuple[type[models.Model], ModelNativeSchema, str | None, list[tuple[str, Any]]]] = []
    for owner_model, owner_kwargs in kwargs_by_model.items():
        owner_schema = schema if owner_model is schema.model else get_write_schema(get_native_schema(owner_model))
        if owner_schema is None:
            return False, 0
        owner_assigns, owner_reason = prepare_update_assignments(
            owner_schema,
            owner_kwargs,
            subquery_dbs=assign_subquery_dbs,
            annotations=None,
        )
        if owner_reason is not None or owner_assigns is None:
            return False, 0
        if not owner_assigns:
            continue
        owner_jk = schema.parent_join_key_by_model[owner_model]
        prepared_targets.append((owner_model, owner_schema, owner_jk, owner_assigns))

    if not prepared_targets:
        qs._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return True, 0

    qs._for_write = True
    db_alias = _resolve_qs_db(qs, for_write=True)
    all_sub_dbs = qs._native_subquery_dbs | assign_subquery_dbs
    if all_sub_dbs and any(sdb != db_alias for sdb in all_sub_dbs):
        return False, 0
    conn = connections[db_alias]
    if not is_supported_native_vendor(conn, write_schema=schema):
        return False, 0

    if len(prepared_targets) == 1:
        _, owner_schema, owner_jk, owner_assigns = prepared_targets[0]
        id_subplan = _prepare_function_plan(
            plan.clone_plan()
            .with_order_by([])
            .with_select_columns([(owner_jk, owner_schema.pk_column)]),
            conn,
        )
        upd_plan = NativeQueryPlan(owner_schema.native_schema).with_filter(
            NativeFilter.in_subquery(owner_schema.pk_column, id_subplan, None), False
        )
        upd_plan = _prepare_function_plan(upd_plan, conn)
        is_empty, sql_str, params = upd_plan.compile_update(conn.vendor, owner_assigns)
        if is_empty:
            qs._result_cache = None
            record_native_execution(empty_short_circuit=True)
            return True, 0
        try:
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
            if wire_ok and wire_res is not None:
                rows_affected = wire_res[0]
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows_affected = cursor.rowcount
        except Exception as exc:
            if conn.in_atomic_block:
                conn.needs_rollback = True
                conn.rollback_exc = exc
            raise
        qs._result_cache = None
        record_native_execution()
        return True, int(rows_affected)

    sel_refs = [(owner_jk, owner_schema.pk_column) for _, owner_schema, owner_jk, _ in prepared_targets]
    sel_plan = _prepare_function_plan(
        plan.clone_plan().with_order_by([]).with_select_columns(sel_refs), conn
    )
    is_empty, sel_sql, sel_params = sel_plan.compile_select(conn.vendor)
    if is_empty:
        qs._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return True, 0

    with transaction.atomic(using=db_alias, savepoint=False):
        with conn.cursor() as cursor:
            cursor.execute(sel_sql, resolve_db_params(sel_params, conn))
            matched_rows = cursor.fetchall()
        if not matched_rows:
            qs._result_cache = None
            record_native_execution()
            return True, 0
        updates = []
        for idx, (owner_model, owner_schema, _, owner_assigns) in enumerate(prepared_targets):
            pk_vals = list(dict.fromkeys(r[idx] for r in matched_rows if r[idx] is not None))
            if not pk_vals:
                continue
            prepped_pks: list[Any] = []
            for pv in pk_vals:
                ok_p, dp, _ = _prep_write_scalar(owner_schema.pk_spec, pv)
                if not ok_p:
                    return False, 0
                prepped_pks.append(dp)
            upd_plan = NativeQueryPlan(owner_schema.native_schema).with_filter(
                NativeFilter.atom(owner_schema.pk_column, "in", prepped_pks, None), False
            )
            upd_plan = _prepare_function_plan(upd_plan, conn)
            _, upd_sql, upd_params = upd_plan.compile_update(conn.vendor, owner_assigns)
            updates.append((owner_model, upd_sql, upd_params))

        rows_result = 0
        for owner_model, upd_sql, upd_params in updates:
            wire_ok, wire_res = try_execute_wire_write(conn, upd_sql, upd_params)
            if wire_ok and wire_res is not None:
                rc = int(wire_res[0])
            else:
                with conn.cursor() as cursor:
                    cursor.execute(upd_sql, resolve_db_params(upd_params, conn))
                    rc = int(cursor.rowcount)
            if owner_model is schema._concrete_model or rows_result == 0:
                rows_result = rc

    qs._result_cache = None
    record_native_execution()
    return True, rows_result


def _patched_model_save(
    self: models.Model,
    *,
    force_insert=False,
    force_update=False,
    using=None,
    update_fields=None,
) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ORIG_MODEL_METHODS["save"](
            self,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        return
    origin = self.__class__
    schema = get_native_schema(origin)
    if schema is not None and schema.is_mti:
        schema = get_write_schema(schema)
        if schema is not None and _try_native_mti_model_save(
            self,
            schema,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        ):
            return
    elif (
        schema is not None
        and type(force_insert) is not bool
        and getattr(origin._validate_force_insert, "__func__", None)
        is getattr(models.Model._validate_force_insert, "__func__", None)
        and has_standard_save_internals(origin)
        and not (
            not schema._concrete_is_auto_created
            and pre_save.receivers
            and _signal_has_listeners(pre_save, origin, schema._model_weakref)
        )
    ):
        if force_insert and (force_update or update_fields):
            raise ValueError("Cannot force both insert and updating in model saving.")
        validated_fi = origin._validate_force_insert(force_insert)
        force_insert = bool(validated_fi)
    native_model_save(
        self,
        force_insert=force_insert,
        force_update=force_update,
        using=using,
        update_fields=update_fields,
        orig_save=_ORIG_MODEL_METHODS["save"],
    )


def _patched_model_refresh_from_db(
    self: models.Model,
    using=None,
    fields=None,
    from_queryset=None,
) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_unprobed_read():
        _ORIG_MODEL_METHODS["refresh_from_db"](
            self, using=using, fields=fields, from_queryset=from_queryset
        )
        return
    if from_queryset is None:
        schema = get_native_schema(self.__class__)
        if schema is not None and schema.is_mti:
            if fields is not None:
                fields = tuple(fields)
            if _try_native_mti_refresh_from_db(self, schema, using=using, fields=fields):
                return
    native_model_refresh_from_db(
        self,
        using=using,
        fields=fields,
        from_queryset=from_queryset,
        orig_refresh=_ORIG_MODEL_METHODS["refresh_from_db"],
    )


def _patched_model_delete(
    self: models.Model,
    using=None,
    keep_parents=False,
) -> tuple[int, dict[str, int]]:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        return _ORIG_MODEL_METHODS["delete"](self, using=using, keep_parents=keep_parents)
    if not self._is_pk_set():
        raise ValueError(
            "%s object can't be deleted because its %s attribute is set "
            "to None." % (self._meta.object_name, self._meta.pk.attname)
        )
    if supports_native_delete_pk(self):
        handled, res, reason = try_native_model_delete(self, using=using, keep_parents=keep_parents)
        if handled and res is not None:
            return res
        if self.__class__._meta.proxy:
            p_handled, p_res = _try_native_proxy_model_delete(
                self, using=using, keep_parents=keep_parents
            )
            if p_handled and p_res is not None:
                return p_res
    else:
        reason = "unsupported_delete_pk"
    if not _is_nested_fallback():
        record_fallback_execution(reason or "has_cascade_or_private_relations")
    with suppress_nested_fallback_telemetry():
        return _ORIG_MODEL_METHODS["delete"](self, using=using, keep_parents=keep_parents)


def _execute_queryset_update(
    qs: QuerySet,
    schema: ModelNativeSchema,
    values: dict[str, Any],
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
) -> int:
    try:
        wire_ok, wire_res = False, None
        if not prepare_pg_update_binding(schema, values, conn):
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
        if wire_ok and wire_res is not None:
            rows_affected = wire_res[0]
        else:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows_affected = cursor.rowcount
    except Exception as exc:
        if conn.in_atomic_block:
            conn.needs_rollback = True
            conn.rollback_exc = exc
        raise

    qs._result_cache = None
    record_native_execution()
    return int(rows_affected)


def _prepare_joined_update(
    query: sql.Query, values: dict[str, Any]
) -> tuple[sql.Query, dict[str, Any]]:
    """Resolve assignments before Django adds its internal pk__in for joined updates."""
    alias = query.annotations.get("pk")
    if alias is None or query.is_sliced or query.combinator:
        return query, values
    if query.count_active_tables() <= 1 and not query.get_meta().parents:
        return query, values
    if alias.contains_aggregate and any(term in ("pk", "-pk") for term in query.order_by):
        return query, values
    source = query.clone()
    resolved = {
        name: value.resolve_expression(source, allow_joins=False, for_save=True)
        if hasattr(value, "resolve_expression") else value
        for name, value in values.items()
    }
    source.annotations.pop("pk")
    return source, resolved


def _model_key_names(opts) -> set[str]:
    names = {"pk"}
    for field in opts.pk_fields:
        names.update((field.name, field.attname))
    return names


def _identity_projection(query: sql.Query, field_name: str = "pk") -> sql.Query:
    """Prevent selected aliases from overwriting keys on model instances."""
    if "pk" not in query.annotation_select and not query.extra_select:
        return query
    opts = query.get_meta()
    identity = _model_key_names(opts)
    if field_name not in identity:
        for field in opts.concrete_fields:
            if field_name in (field.name, field.attname):
                identity.update((field.name, field.attname))
                break
    if identity.isdisjoint(query.annotation_select) and identity.isdisjoint(query.extra_select):
        return query
    source = query.clone()
    source.set_annotation_mask(query.annotation_select.keys() - identity)
    source.extra = {name: value for name, value in query.extra.items() if name not in identity}
    source.set_extra_mask(query.extra_select.keys() - identity)
    return source


def _django_write(qs: QuerySet, name: str, /, *args, **kwargs):
    method = _ORIG_METHODS[name]
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        return method(qs, *args, **kwargs)
    guard_joins = not _shadow.use_stock_by_default() and has_native_join_filter(qs)
    if not guard_joins and not (qs._query or qs._native_annotations):
        return method(qs, *args, **kwargs)
    query = qs.query
    adjusted = with_native_join_guards(query) if guard_joins else query
    adjusted = with_write_subquery(adjusted, _resolve_qs_db(qs, for_write=True))
    if name == "update":
        adjusted, kwargs = _prepare_joined_update(adjusted, kwargs)
    elif name == "delete":
        adjusted = _identity_projection(adjusted)
    if adjusted is query:
        return method(qs, *args, **kwargs)
    qs._query = adjusted
    try:
        return method(qs, *args, **kwargs)
    finally:
        qs._query = query


def _patched_update(self: QuerySet, **kwargs) -> int:
    if _use_stock_for_filtered_write(self):
        return _django_write(self, "update", **kwargs)
    if self._native_combinator_op is not None:
        check_not_supported_on_combinator(self, "update")
    plan: NativeQueryPlan | None = _ensure_native_plan(self)
    schema = get_write_schema(self._native_schema)
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            try:
                res = _patched_update(recovered, **kwargs)
            finally:
                self._for_write = recovered._for_write
            self._result_cache = None
            return res
        if not _is_nested_fallback():
            record_fallback_execution(
                self._native_fallback_reason or "direct_query_access"
            )
        return _django_write(self, "update", **kwargs)

    if plan.is_sliced():
        raise TypeError("Cannot update a query once a slice has been taken.")

    if django.VERSION >= (6, 1) and self._native_distinct_fields:
        raise TypeError("Cannot call update() after .distinct(*fields).")
    self._for_write = True
    if "pk" in kwargs:
        validate_update_fields(schema, kwargs)
    update_annotations = self._native_annotations
    has_blocking_annotations = plan.has_qualify() or bool(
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
    if schema.is_composite_pk and plan.has_joins():
        if (
            kwargs
            and not plan.is_distinct()
            and not plan.has_distinct_on()
            and not plan.has_group_by()
            and not has_blocking_annotations
            and not self._native_has_outer_ref
        ):
            assign_subquery_dbs_cpk: set[str] = set()
            cpk_assigns, cpk_reason = prepare_update_assignments(
                schema,
                kwargs,
                subquery_dbs=assign_subquery_dbs_cpk,
                annotations=update_annotations,
            )
            if cpk_reason is None and cpk_assigns is not None:
                if not cpk_assigns:
                    self._result_cache = None
                    record_native_execution(empty_short_circuit=True)
                    return 0
                db_alias_cpk = _resolve_qs_db(self, for_write=True)
                all_sub_cpk = self._native_subquery_dbs | assign_subquery_dbs_cpk
                if not (all_sub_cpk and any(sdb != db_alias_cpk for sdb in all_sub_cpk)):
                    conn_cpk = connections[db_alias_cpk]
                    if is_supported_native_vendor(conn_cpk, write_schema=schema):
                        pk_refs_cpk = [(pks.parent_join_key, pks.column) for pks in schema.pk_specs]
                        sel_plan_cpk = _prepare_function_plan(
                            plan.clone_plan().with_order_by([]).with_select_columns(pk_refs_cpk),
                            conn_cpk,
                        )
                        is_empty_cpk, sel_sql_cpk, sel_params_cpk = sel_plan_cpk.compile_select(
                            conn_cpk.vendor
                        )
                        if is_empty_cpk:
                            self._result_cache = None
                            record_native_execution(empty_short_circuit=True)
                            return 0
                        with conn_cpk.cursor() as cursor:
                            cursor.execute(sel_sql_cpk, resolve_db_params(sel_params_cpk, conn_cpk))
                            matched_pks_raw = cursor.fetchall()
                        if not matched_pks_raw:
                            self._result_cache = None
                            record_native_execution()
                            return 0
                        pk_rows_prepped: list[list[Any]] = []
                        ok_all_pks = True
                        for r_pk in dict.fromkeys(matched_pks_raw):
                            row_p: list[Any] = []
                            for pks, rv in zip(schema.pk_specs, r_pk):
                                ok_one, dp, _ = _prep_write_scalar(pks, rv)
                                if not ok_one:
                                    ok_all_pks = False
                                    break
                                row_p.append(dp)
                            if not ok_all_pks:
                                break
                            pk_rows_prepped.append(row_p)
                        if ok_all_pks:
                            upd_plan_cpk = NativeQueryPlan(schema.native_schema).with_filter(
                                NativeFilter.tuple_in(
                                    [(None, pks.column) for pks in schema.pk_specs],
                                    pk_rows_prepped,
                                    guard_null=True,
                                ),
                                False,
                            )
                            upd_plan_cpk = _prepare_function_plan(upd_plan_cpk, conn_cpk)
                            _, upd_sql_cpk, upd_params_cpk = upd_plan_cpk.compile_update(
                                conn_cpk.vendor, cpk_assigns
                            )
                            wire_ok, wire_res = try_execute_wire_write(
                                conn_cpk, upd_sql_cpk, upd_params_cpk
                            )
                            if wire_ok and wire_res is not None:
                                rc_cpk = int(wire_res[0])
                            else:
                                with conn_cpk.cursor() as cursor:
                                    cursor.execute(
                                        upd_sql_cpk, resolve_db_params(upd_params_cpk, conn_cpk)
                                    )
                                    rc_cpk = int(cursor.rowcount)
                            self._result_cache = None
                            record_native_execution()
                            return rc_cpk
        if not _is_nested_fallback():
            record_fallback_execution("has_joins_or_relations")
        return _django_write(self, "update", **kwargs)

    if schema.is_mti:
        if (
            not plan.is_distinct()
            and not plan.has_distinct_on()
            and not plan.has_group_by()
            and not has_blocking_annotations
            and not self._native_has_outer_ref
        ):
            if not kwargs:
                self._result_cache = None
                record_native_execution(empty_short_circuit=True)
                return 0
            mti_ok, mti_rows = _try_native_mti_update(self, plan, schema, kwargs)
            if mti_ok:
                return mti_rows
        if not _is_nested_fallback():
            record_fallback_execution("model_inheritance_or_proxy")
        return _django_write(self, "update", **kwargs)

    if (
        plan.is_distinct()
        or plan.has_distinct_on()
        or plan.has_group_by()
        or has_blocking_annotations
        or self._native_has_outer_ref
    ):
        if not _is_nested_fallback():
            record_fallback_execution(
                "distinct_on_fields"
                if (plan.is_distinct() or plan.has_distinct_on())
                else "has_annotations_or_expressions"
            )
        return _django_write(self, "update", **kwargs)

    if not kwargs:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0

    fast_save_meta = get_fast_save_meta(schema) if not plan.has_joins() else None
    if fast_save_meta is not None:
        db_alias_f = _resolve_qs_db(self, for_write=True)
        if not (
            self._native_subquery_dbs
            and any(sdb != db_alias_f for sdb in self._native_subquery_dbs)
        ):
            conn_f = connections[db_alias_f]
            if is_supported_native_vendor(conn_f, write_schema=schema):
                wrapped_f = object.__getattribute__(_django_settings, "_wrapped")
                use_tz_f = (
                    bool(wrapped_f.USE_TZ)
                    if wrapped_f is not _EMPTY_SETTING
                    else bool(_django_settings.USE_TZ)
                )
                fast_plan = _prepare_function_plan(plan, conn_f, for_write=True)
                try:
                    fast_res = fast_save_meta.prepare_fast_update(
                        fast_plan,
                        kwargs,
                        conn_f.vendor,
                        None,
                        None,
                        use_tz_f,
                        conn_f,
                    )
                except Exception as exc:
                    mark_write_error(conn_f, exc)
                    raise
                if fast_res is not None:
                    is_empty_f, sql_str_f, params_f = fast_res
                    if is_empty_f:
                        self._result_cache = None
                        record_native_execution(empty_short_circuit=True)
                        return 0
                    return _execute_queryset_update(
                        self, schema, kwargs, conn_f, sql_str_f, params_f
                    )

    assign_subquery_dbs: set[str] = set()
    assignments, reason = prepare_update_assignments(
        schema,
        kwargs,
        subquery_dbs=assign_subquery_dbs,
        annotations=update_annotations,
    )
    if reason is not None or assignments is None:
        if not _is_nested_fallback():
            record_fallback_execution(reason or "unsupported_filter_or_value")
        return _django_write(self, "update", **kwargs)
    if not assignments:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0

    db_alias = _resolve_qs_db(self, for_write=True)
    all_sub_dbs = self._native_subquery_dbs | assign_subquery_dbs
    if all_sub_dbs and any(sdb != db_alias for sdb in all_sub_dbs):
        if not _is_nested_fallback():
            record_fallback_execution("cross_db_subquery")
        return _django_write(self, "update", **kwargs)
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        if not _is_nested_fallback():
            record_fallback_execution(connection_reason)
        return _django_write(self, "update", **kwargs)

    function_flags = plan.function_flags(False, False)
    for _col, val in assignments:
        if type(val) is NativeExpr:
            function_flags |= val.function_flags()
    if function_flags and _validate_write_functions(function_flags, conn):
        plan = plan.with_pg_legacy_uuid4()
        assignments = [
            (col, val.with_pg_legacy_uuid4() if type(val) is NativeExpr else val)
            for col, val in assignments
        ]

    is_empty, sql_str, params = plan.compile_update(conn.vendor, assignments)
    if is_empty:
        if any(type(value) in (NativeExpr, DeferredDbPrep) for _, value in assignments):
            return _django_write(self, "update", **kwargs)
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0

    return _execute_queryset_update(self, schema, kwargs, conn, sql_str, params)


def _patched_update_internal(self: QuerySet, values, returning_fields=None) -> Any:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return _ORIG_METHODS["_update"](self, values, returning_fields=returning_fields)
    plan: NativeQueryPlan | None = _ensure_native_plan(self)
    schema = get_write_schema(self._native_schema)
    if plan is not None and plan.is_sliced():
        raise TypeError("Cannot update a query once a slice has been taken.")

    if (
        plan is None
        or schema is None
        or returning_fields
        or (schema.is_composite_pk and plan.has_joins())
        or schema.is_mti
        or plan.is_distinct()
        or plan.has_distinct_on()
        or plan.has_group_by()
        or self._native_annotations
        or self._native_has_outer_ref
    ):
        return _ORIG_METHODS["_update"](self, values, returning_fields=returning_fields)

    assign_subquery_dbs: set[str] = set()
    assignments, reason = prepare_internal_update_assignments(
        schema, values, subquery_dbs=assign_subquery_dbs
    )
    if reason is not None or assignments is None:
        return _ORIG_METHODS["_update"](self, values, returning_fields=returning_fields)

    db_alias = self.db
    all_sub_dbs = self._native_subquery_dbs | assign_subquery_dbs
    if all_sub_dbs and any(sdb != db_alias for sdb in all_sub_dbs):
        return _ORIG_METHODS["_update"](self, values, returning_fields=returning_fields)

    conn = connections[db_alias]
    if not is_supported_native_vendor(conn, write_schema=schema):
        return _ORIG_METHODS["_update"](self, values, returning_fields=returning_fields)

    function_flags = plan.function_flags(False, False)
    for _col, val in assignments:
        if type(val) is NativeExpr:
            function_flags |= val.function_flags()
    if function_flags and _validate_write_functions(function_flags, conn):
        plan = plan.with_pg_legacy_uuid4()
        assignments = [
            (col, val.with_pg_legacy_uuid4() if type(val) is NativeExpr else val)
            for col, val in assignments
        ]

    is_empty, sql_str, params = plan.compile_update(conn.vendor, assignments)
    if is_empty:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0 if returning_fields is None else []

    wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
    if wire_ok and wire_res is not None:
        rows_affected = wire_res[0]
    else:
        with conn.cursor() as cursor:
            cursor.execute(sql_str, resolve_db_params(params, conn))
            rows_affected = cursor.rowcount

    self._result_cache = None
    record_native_execution(empty_short_circuit=False)
    rows_int = int(rows_affected) if rows_affected and rows_affected > 0 else 0
    if returning_fields is None:
        return rows_int
    return [()] * rows_int


def _patched_delete(self: QuerySet) -> tuple[int, dict[str, int]]:
    if _use_stock_for_filtered_write(self):
        return _django_write(self, "delete")
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["delete"](self)
    if self._native_combinator_op is not None:
        check_not_supported_on_combinator(self, "delete")
    plan: NativeQueryPlan | None = _ensure_native_plan(self)
    schema: ModelNativeSchema | None = self._native_schema
    if plan is None or schema is None:
        recovered = _try_recover_clean_clone(self)
        if recovered is not None:
            res = _patched_delete(recovered)
            self._result_cache = None
            return res
        if not _is_nested_fallback():
            record_fallback_execution(
                self._native_fallback_reason or "direct_query_access"
            )
        with suppress_nested_fallback_telemetry():
            return _django_write(self, "delete")

    if plan.is_sliced():
        raise TypeError("Cannot use 'limit' or 'offset' with delete().")
    if self._native_distinct_fields:
        raise TypeError("Cannot call delete() after .distinct(*fields).")
    if self._fields is not None:
        raise TypeError("Cannot call delete() after .values() or .values_list()")

    if (
        schema.is_mti
        or plan.is_distinct()
        or plan.has_group_by()
        or self._native_annotations
        or self._native_has_outer_ref
        or (self._native_raw_sqls and _references_joined_table(self))
    ):
        if not _is_nested_fallback():
            record_fallback_execution(
                "model_inheritance_or_proxy"
                if schema.is_mti
                else "has_annotations_or_expressions"
            )
        with suppress_nested_fallback_telemetry():
            return _django_write(self, "delete")

    if type(self) is QuerySet or type(self).db is _ORIG_QS_DB_PROP:
        db_alias = _resolve_qs_db(self, for_write=True)
    else:
        del_qs = self._chain()
        del_qs._for_write = True
        db_alias = del_qs.db

    sub_dbs = self._native_subquery_dbs
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        if not _is_nested_fallback():
            record_fallback_execution("cross_db_subquery")
        with suppress_nested_fallback_telemetry():
            return _django_write(self, "delete")

    ok_del, reason = can_native_delete(schema)
    if not ok_del:
        if reason in ("has_cascade_or_private_relations", "has_signals"):
            handled, res, casc_reason = try_native_cascade_delete(self, plan, schema)
            if handled and res is not None:
                return res
            reason = casc_reason or reason
        if not _is_nested_fallback():
            record_fallback_execution(reason or "has_cascade_or_private_relations")
        with suppress_nested_fallback_telemetry():
            return _django_write(self, "delete")

    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn)) is not None:
        if not _is_nested_fallback():
            record_fallback_execution(connection_reason)
        with suppress_nested_fallback_telemetry():
            return _django_write(self, "delete")

    plan = _prepare_function_plan(plan, conn, for_write=True)
    if plan.has_joins():
        if not conn.features.delete_can_self_reference_subquery:
            if not _is_nested_fallback():
                record_fallback_execution("has_joins_or_relations")
            with suppress_nested_fallback_telemetry():
                return _django_write(self, "delete")
        is_empty, sql_str, params = compile_joined_delete(plan, schema, conn)
    else:
        is_empty, sql_str, params = plan.compile_delete(conn.vendor)
    if is_empty:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0, {}

    if conn.in_atomic_block and conn.commit_on_exit:
        try:
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
            if wire_ok and wire_res is not None:
                deleted = wire_res[0]
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    deleted = cursor.rowcount
        except Exception as exc:
            conn.needs_rollback = True
            conn.rollback_exc = exc
            raise
    else:
        with transaction.atomic(using=db_alias, savepoint=False):
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
            if wire_ok and wire_res is not None:
                deleted = wire_res[0]
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    deleted = cursor.rowcount

    self._result_cache = None
    record_native_execution()
    deleted_int = int(deleted) if deleted and deleted > 0 else 0
    return deleted_int, ({self.model._meta.label: deleted_int} if deleted_int else {})


def _patched_raw_delete(self: QuerySet, using: str) -> int | None:
    if _use_stock_for_filtered_write(self):
        return _django_write(self, "_raw_delete", using)
    plan: NativeQueryPlan | None = _ensure_native_plan(self)
    if plan is None and self._native_fallback_reason in (None, "direct_query_access"):
        recovered = try_build_recovered_clone(self, joins_mask=_MASK_JOINS, for_delete=True)
        if recovered is not None:
            return _patched_raw_delete(recovered, using)
    schema: ModelNativeSchema | None = self._native_schema
    if (
        plan is None
        or schema is None
        or schema.is_mti
        or plan.is_sliced()
        or plan.is_distinct()
        or self._native_distinct_fields
        or plan.has_group_by()
        or self._native_annotations
        or self._native_has_outer_ref
        or (self._native_raw_sqls and _references_joined_table(self))
    ):
        return _django_write(self, "_raw_delete", using)

    sub_dbs = self._native_subquery_dbs
    if sub_dbs and any(sdb != using for sdb in sub_dbs):
        return _django_write(self, "_raw_delete", using)

    conn = connections[using]
    if not is_supported_native_vendor(conn):
        return _django_write(self, "_raw_delete", using)

    if plan.has_joins():
        plan = _prepare_function_plan(plan, conn)
        if not conn.features.delete_can_self_reference_subquery:
            return _django_write(self, "_raw_delete", using)
        is_empty, sql_str, params = compile_joined_delete(plan, schema, conn)
    else:
        plan = _prepare_function_plan(plan, conn)
        is_empty, sql_str, params = plan.compile_delete(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return None

    wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
    if wire_ok and wire_res is not None:
        deleted = wire_res[0]
    else:
        with conn.cursor() as cursor:
            cursor.execute(sql_str, resolve_db_params(params, conn))
            deleted = cursor.rowcount

    record_native_execution(empty_short_circuit=False)
    return int(deleted) if deleted and deleted > 0 else 0


def _has_qualify_in_combinator_args(qs: QuerySet, other_qs: tuple[Any, ...]) -> bool:
    for branch in (qs, *other_qs):
        b_plan = getattr(branch, "_native_plan", None)
        if b_plan is not None and b_plan.has_qualify():
            return True
    return False


def _combine_native_querysets(
    lhs: QuerySet,
    rhs: Any,
    op_symbol: str,
    django_connector: str,
    orig_fn: Any,
) -> QuerySet:
    if not isinstance(rhs, QuerySet):
        return orig_fn(lhs, rhs)

    if _ensure_native_combinator_plan(lhs) is not None or _ensure_native_combinator_plan(rhs) is not None:
        raise TypeError(f"Cannot use {op_symbol} operator with combined queryset.")
    if (
        (lhs._query is not None and not is_tracked_query(lhs._query) and lhs._query.combinator)
        or (rhs._query is not None and not is_tracked_query(rhs._query) and rhs._query.combinator)
    ):
        raise TypeError(f"Cannot use {op_symbol} operator with combined queryset.")

    lhs_plan = (
        lhs._native_plan
        if (lhs._deferred_filter is None and lhs._query is None)
        else _ensure_native_plan(lhs)
    )
    rhs_plan = (
        rhs._native_plan
        if (rhs._deferred_filter is None and rhs._query is None)
        else _ensure_native_plan(rhs)
    )
    if lhs_plan is None:
        rec = _try_recover_clean_clone(lhs)
        if rec is not None:
            lhs = rec
            lhs_plan = rec._native_plan
    if rhs_plan is None:
        rec = _try_recover_clean_clone(rhs)
        if rec is not None:
            rhs = rec
            rhs_plan = rec._native_plan
    if lhs_plan is None or rhs_plan is None:
        combined = orig_fn(lhs, rhs)
        if (
            lhs_plan is not None
            and type(lhs) is type(rhs) is QuerySet
            and lhs._db == rhs._db == combined._db
            and combined is not lhs
            and combined is not rhs
        ):
            reason = getattr(rhs._query, "_stochelo_fallback_reason", None)
            if reason in (
                "has_joins_or_relations", "has_annotations_or_expressions", "has_unsupported_lookup"
            ):
                _materialize_django_query(combined, reason)
        return combined

    lhs_empty = lhs_plan.is_force_empty()
    rhs_empty = rhs_plan.is_force_empty()
    if lhs_empty or rhs_empty:
        if lhs._fields is not None:
            if (
                rhs._fields is None
                or set(lhs._native_select_keys or ()) != set(rhs._native_select_keys or ())
                or lhs._native_annotations
                or rhs._native_annotations
            ):
                return orig_fn(lhs, rhs)
        if op_symbol == "&":
            return rhs if rhs_empty else lhs
        return rhs if lhs_empty else lhs

    if (
        lhs_plan.is_sliced()
        or rhs_plan.is_sliced()
        or (op_symbol == "^" and (lhs._native_joins or rhs._native_joins))
    ):
        combined = orig_fn(lhs, rhs)
        if type(lhs) is type(rhs) is QuerySet and lhs._db == rhs._db == combined._db:
            _materialize_django_query(combined, "has_joins_or_relations")
        return combined

    schema: ModelNativeSchema | None = lhs._native_schema
    if (
        lhs.model is not rhs.model
        or schema is None
        or rhs._native_schema is not schema
        or schema.is_mti
        or lhs._db != rhs._db
        or lhs_plan.is_distinct() != rhs_plan.is_distinct()
        or lhs._native_distinct_fields != rhs._native_distinct_fields
        or lhs_plan.has_distinct_on()
        or rhs_plan.has_distinct_on()
        or lhs_plan.has_group_by()
        or rhs_plan.has_group_by()
        or lhs_plan.has_qualify()
        or rhs_plan.has_qualify()
        or lhs._native_has_agg_annotations
        or rhs._native_has_agg_annotations
        or lhs._native_annotations
        or rhs._native_annotations
        or lhs._native_filtered_relations
        or rhs._native_filtered_relations
        or lhs._native_has_outer_ref
        or rhs._native_has_outer_ref
        or lhs._native_for_update is not None
        or rhs._native_for_update is not None
        or (
            (lhs._native_state_mask | rhs._native_state_mask)
            & (
                _MASK_HAS_WINDOW
                | _MASK_OUTER_REF
                | _MASK_OUTER_REF_DEFERRED
                | _MASK_FILTERED_RELS
                | _MASK_ANNOTATIONS
            )
        )
        or lhs._defer_next_filter
        or rhs._defer_next_filter
        or lhs._sticky_filter
        or rhs._sticky_filter
        or lhs._native_filter_is_sticky
        or rhs._native_filter_is_sticky
        or lhs._iterable_class is not rhs._iterable_class
        or lhs._fields != rhs._fields
        or (
            lhs._fields is not None
            and (
                lhs._native_select_keys != rhs._native_select_keys
                or lhs._native_select_refs != rhs._native_select_refs
                or lhs._native_select_items != rhs._native_select_items
            )
        )
        or lhs._native_deferred != rhs._native_deferred
        or (
            bool(rhs._native_select_related)
            and (
                lhs._native_select_related != rhs._native_select_related
                or lhs._native_select_related_restricted != rhs._native_select_related_restricted
            )
        )
        or (
            bool(lhs._native_select_related)
            and any(
                jk in lhs._native_select_related and edge.is_multi_valued
                for jk, edge in rhs._native_joins.items()
            )
        )
    ):
        return orig_fn(lhs, rhs)

    did_split = False
    lhs_joins = lhs._native_joins
    if lhs._native_multi_valued_joins and rhs._native_multi_valued_joins and (
        op_symbol == "&" or len(rhs._native_multi_valued_joins) > 1
    ):
        overlapping = {
            jk: edge for jk, edge in rhs._native_joins.items()
            if edge.is_multi_valued and jk in lhs_joins
        }
        if op_symbol == "|":
            lhs_paths = Counter(entry[1:] for entry in lhs._native_multi_valued_joins)
            rhs_paths = Counter(entry[1:] for entry in rhs._native_multi_valued_joins)
            extra = rhs_paths - lhs_paths
            overlapping = {k: e for k, e in overlapping.items() if _mv_edge_entry(e)[1:] in extra}
        retired = retire_overlapping_mv_joins(
            lhs_plan, lhs_joins, lhs._native_multi_valued_joins, overlapping, {}
        )
        if retired is None:
            return orig_fn(lhs, rhs)
        did_split, lhs_plan, lhs_joins, *_ = retired
    lhs_mv_keys = {jk for jk, e in lhs_joins.items() if e.is_multi_valued}
    rhs_mv_keys = {jk for jk, e in rhs._native_joins.items() if e.is_multi_valued}
    next_plan, rhs_remap, promoted_keys = lhs_plan.combine_plan(
        rhs_plan, op_symbol, lhs_mv_keys, rhs_mv_keys
    )
    select_refs = None
    if rhs._fields is not None and (did_split or rhs_remap):
        if len(rhs._native_select_refs) != len(rhs._native_select_items):
            return orig_fn(lhs, rhs)
        select_refs = tuple((rhs_remap.get(jk, jk), col) for jk, col in rhs._native_select_refs)
        next_plan = next_plan.with_select_columns(list(select_refs))
    rhs_snapshot = rhs._clone()
    next_ops = _push_op(lhs._native_ops, "combine", (django_connector, rhs_snapshot))
    combined = _clone_native_queryset(lhs, next_plan, next_ops)
    combined._merge_known_related_objects(rhs)
    if select_refs is not None:
        combined._native_select_refs = select_refs
        combined._native_select_items = tuple(("col", ref) for ref in select_refs)

    if lhs_joins or rhs._native_joins:
        promoted_set = set(promoted_keys)
        merged_joins: dict[str, JoinEdge] = {}
        for jk, edge in lhs_joins.items():
            if jk in promoted_set and not edge.nullable:
                merged_joins[jk] = JoinEdge(
                    join_key=edge.join_key,
                    parent_join_key=edge.parent_join_key,
                    left_col=edge.left_col,
                    target_schema=edge.target_schema,
                    right_col=edge.right_col,
                    nullable=True,
                    is_multi_valued=edge.is_multi_valued,
                    cache_name=edge.cache_name,
                    reverse_cache_name=edge.reverse_cache_name,
                )
            else:
                merged_joins[jk] = edge
        for jk, edge in rhs._native_joins.items():
            mapped_jk = rhs_remap.get(jk, jk)
            if mapped_jk in merged_joins:
                continue
            mapped_parent = (
                rhs_remap.get(edge.parent_join_key, edge.parent_join_key)
                if edge.parent_join_key is not None
                else None
            )
            merged_joins[mapped_jk] = JoinEdge(
                join_key=mapped_jk,
                parent_join_key=mapped_parent,
                left_col=edge.left_col,
                target_schema=edge.target_schema,
                right_col=edge.right_col,
                nullable=(edge.nullable or mapped_jk in promoted_set),
                is_multi_valued=edge.is_multi_valued,
                cache_name=edge.cache_name,
                reverse_cache_name=edge.reverse_cache_name,
            )
        combined._native_joins = merged_joins
        combined._native_state_mask |= _MASK_JOINS
        combined._native_multi_valued_joins = frozenset(
            _mv_edge_entry(e) for e in merged_joins.values() if e.is_multi_valued
        )

    if rhs_plan.has_explicit_nonempty_ordering():
        combined._native_order_explicit = True
        combined._native_has_expr_order = rhs._native_has_expr_order
        if rhs._native_order_joins:
            remapped_ord_joins: dict[str, JoinEdge] = {}
            for jk, edge in rhs._native_order_joins.items():
                mapped_jk = rhs_remap.get(jk, jk)
                mapped_parent = (
                    rhs_remap.get(edge.parent_join_key, edge.parent_join_key)
                    if edge.parent_join_key is not None
                    else None
                )
                remapped_ord_joins[mapped_jk] = (
                    edge
                    if (mapped_jk == jk and mapped_parent == edge.parent_join_key)
                    else JoinEdge(
                        join_key=mapped_jk,
                        parent_join_key=mapped_parent,
                        left_col=edge.left_col,
                        target_schema=edge.target_schema,
                        right_col=edge.right_col,
                        nullable=edge.nullable,
                        is_multi_valued=edge.is_multi_valued,
                        cache_name=edge.cache_name,
                        reverse_cache_name=edge.reverse_cache_name,
                    )
                )
            combined._native_order_joins = remapped_ord_joins
        else:
            combined._native_order_joins = _EMPTY_DICT

    if rhs._native_subquery_dbs:
        combined._native_subquery_dbs = lhs._native_subquery_dbs | rhs._native_subquery_dbs

    return combined


def _patched_and(self: QuerySet, other: Any) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        rhs_t = (
            other
            if (
                not isinstance(other, QuerySet)
                or (other._query is not None and not is_tracked_query(other._query))
            )
            else _build_stock_queryset_for_read(other, reason)
        )
        return _ORIG_METHODS["__and__"](lhs_t, rhs_t)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["__and__"](self, other)
    return _combine_native_querysets(self, other, "&", sql.AND, _ORIG_METHODS["__and__"])


def _patched_or(self: QuerySet, other: Any) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        rhs_t = (
            other
            if (
                not isinstance(other, QuerySet)
                or (other._query is not None and not is_tracked_query(other._query))
            )
            else _build_stock_queryset_for_read(other, reason)
        )
        return _ORIG_METHODS["__or__"](lhs_t, rhs_t)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["__or__"](self, other)
    return _combine_native_querysets(self, other, "|", sql.OR, _ORIG_METHODS["__or__"])


def _patched_xor(self: QuerySet, other: Any) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        rhs_t = (
            other
            if (
                not isinstance(other, QuerySet)
                or (other._query is not None and not is_tracked_query(other._query))
            )
            else _build_stock_queryset_for_read(other, reason)
        )
        return _ORIG_METHODS["__xor__"](lhs_t, rhs_t)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["__xor__"](self, other)
    return _combine_native_querysets(self, other, "^", sql.XOR, _ORIG_METHODS["__xor__"])


def _recover_combinator_operand(qs: Any) -> Any:
    if not isinstance(qs, QuerySet) or type(qs)._clone is not QuerySet._clone:
        return qs
    recovered = _try_recover_clean_clone(qs, allow_cached=True)
    return recovered if recovered is not None else qs


def _patched_union(self: QuerySet, *other_qs, all: bool = False) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        others_t = tuple(
            (
                q
                if (
                    not isinstance(q, QuerySet)
                    or (q._query is not None and not is_tracked_query(q._query))
                )
                else _build_stock_queryset_for_read(q, reason)
            )
            for q in other_qs
        )
        return _ORIG_METHODS["union"](lhs_t, *others_t, all=all)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["union"](self, *other_qs, all=all)
    if _has_qualify_in_combinator_args(self, other_qs):
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return align_combined_projection(_ORIG_METHODS["union"](clone, *other_qs, all=all))
    return combine_querysets(
        self,
        "union",
        other_qs,
        all,
        _ORIG_METHODS["union"],
        _materialize_django_query,
        _recover_combinator_operand,
    )


def _patched_intersection(self: QuerySet, *other_qs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        others_t = tuple(
            (
                q
                if (
                    not isinstance(q, QuerySet)
                    or (q._query is not None and not is_tracked_query(q._query))
                )
                else _build_stock_queryset_for_read(q, reason)
            )
            for q in other_qs
        )
        return _ORIG_METHODS["intersection"](lhs_t, *others_t)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["intersection"](self, *other_qs)
    if _has_qualify_in_combinator_args(self, other_qs):
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return align_combined_projection(_ORIG_METHODS["intersection"](clone, *other_qs))
    return combine_querysets(
        self,
        "intersection",
        other_qs,
        False,
        _ORIG_METHODS["intersection"],
        _materialize_django_query,
        _recover_combinator_operand,
    )


def _patched_difference(self: QuerySet, *other_qs) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        reason = _bypass_reason()
        lhs_t = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, reason)
        )
        others_t = tuple(
            (
                q
                if (
                    not isinstance(q, QuerySet)
                    or (q._query is not None and not is_tracked_query(q._query))
                )
                else _build_stock_queryset_for_read(q, reason)
            )
            for q in other_qs
        )
        return _ORIG_METHODS["difference"](lhs_t, *others_t)
    if type(self) is not QuerySet and not _has_standard_qs_methods(self, _CLONE_METHODS):
        return _ORIG_METHODS["difference"](self, *other_qs)
    if _has_qualify_in_combinator_args(self, other_qs):
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return align_combined_projection(_ORIG_METHODS["difference"](clone, *other_qs))
    return combine_querysets(
        self,
        "difference",
        other_qs,
        False,
        _ORIG_METHODS["difference"],
        _materialize_django_query,
        _recover_combinator_operand,
    )


_NATIVE_ATTRS = frozenset(
    {
        "_native_plan",
        "_native_ops",
        "_native_schema",
        "_native_select_keys",
        "_native_select_refs",
        "_native_select_items",
        "_native_tuple_packs",
        "_native_joins",
        "_native_order_joins",
        "_native_related_joins",
        "_native_filtered_relations",
        "_native_multi_valued_joins",
        "_native_filter_is_sticky",
        "_native_sticky_used_mv",
        "_native_select_related",
        "_native_select_related_restricted",
        "_native_annotations",
        "_native_has_agg_annotations",
        "_native_has_expr_order",
        "_native_has_outer_ref",
        "_native_order_explicit",
        "_native_deferred",
        "_native_for_update",
        "_native_distinct_fields",
        "_native_group_by",
        "_native_subquery_dbs",
        "_native_fallback_reason",
        "_native_state_mask",
    }
    | COMBINATOR_ATTRS
)


def _patched_getstate(self: QuerySet) -> dict[str, Any]:
    q = getattr(self, "_query", None)
    if q is None and (
        getattr(self, "_native_plan", None) is not None
        or getattr(self, "_native_combinator_plan", None) is not None
    ):
        state = _ORIG_METHODS["__getstate__"](self)
        state["_query"] = _build_django_query_from_native(self)
        for key in _NATIVE_ATTRS:
            state.pop(key, None)
        return state
    if q is None:
        _materialize_django_query(self, "direct_query_access")
    elif is_tracked_query(q):
        validate_tracked_query(self, q)
    state = _ORIG_METHODS["__getstate__"](self)
    if is_tracked_query(state.get("_query")):
        plain_q = state["_query"].clone()
        if not plain_q.alias_map and state.get("_result_cache") is not None:
            plain_q.get_initial_alias()
        state["_query"] = plain_q
    for key in _NATIVE_ATTRS:
        state.pop(key, None)
    return state


_NATIVE_DEEPCOPY_IMMUTABLE_ATTRS = frozenset(
    {
        "_native_schema",
        "_native_select_keys",
        "_native_select_refs",
        "_native_select_items",
        "_native_tuple_packs",
        "_native_multi_valued_joins",
        "_native_filter_is_sticky",
        "_native_sticky_used_mv",
        "_native_select_related",
        "_native_select_related_restricted",
        "_native_has_agg_annotations",
        "_native_has_expr_order",
        "_native_has_outer_ref",
        "_native_order_explicit",
        "_native_deferred",
        "_native_for_update",
        "_native_distinct_fields",
        "_native_group_by",
        "_native_subquery_dbs",
        "_native_fallback_reason",
        "_native_state_mask",
        "_native_combinator_op",
        "_native_combinator_all",
        "_native_combinator_visible_cols",
    }
)
_NATIVE_DEEPCOPY_SHALLOW_DICT_ATTRS = frozenset(
    {
        "_native_joins",
        "_native_order_joins",
        "_native_filtered_relations",
        "_native_related_joins",
        "_native_annotations",
    }
)


def _deepcopy_native_into(src: QuerySet, obj: QuerySet, memo: dict[int, Any]) -> None:
    new_dict: dict[str, Any] = {}
    for k, v in src.__dict__.items():
        if k == "_result_cache":
            new_dict[k] = None
        elif k == "_query":
            new_dict[k] = None
        elif k == "_prefetch_done":
            new_dict[k] = False
        elif k == "_native_plan":
            new_dict[k] = v.clone_plan() if v is not None else None
        elif k == "_native_ops":
            new_dict[k] = _deepcopy_ops(v, memo)
        elif k == "_native_combinator_plan":
            new_dict[k] = v.clone_plan() if v is not None else None
        elif k in _NATIVE_DEEPCOPY_IMMUTABLE_ATTRS:
            new_dict[k] = v
        elif k in _NATIVE_DEEPCOPY_SHALLOW_DICT_ATTRS:
            new_dict[k] = v.copy() if isinstance(v, dict) else v
        elif k == "_native_combinator_branches":
            new_dict[k] = tuple(copy.deepcopy(b, memo) for b in v) if v else ()
        else:
            new_dict[k] = copy.deepcopy(v, memo)
    new_dict["_result_cache"] = None
    new_dict["_query"] = None
    new_dict["_prefetch_done"] = False
    new_dict.pop("_native_fallback_reason", None)
    obj.__dict__.update(new_dict)


def _deepcopy_django_into(
    src: QuerySet,
    obj: QuerySet,
    memo: dict[int, Any],
    *,
    extra_source: QuerySet | None = None,
) -> None:
    obj.__dict__.clear()
    for k, v in src.__dict__.items():
        if k in _NATIVE_ATTRS:
            continue
        if k == "_result_cache":
            obj.__dict__[k] = None
        elif k == "_prefetch_done":
            obj.__dict__[k] = False
        else:
            obj.__dict__[k] = copy.deepcopy(v, memo)
    if extra_source is not None:
        for k, v in extra_source.__dict__.items():
            if k in _NATIVE_ATTRS or k in obj.__dict__ or k == "_query":
                continue
            if k == "_result_cache":
                obj.__dict__[k] = None
            elif k == "_prefetch_done":
                obj.__dict__[k] = False
            else:
                obj.__dict__[k] = copy.deepcopy(v, memo)
    obj._native_fallback_reason = getattr(src, "_native_fallback_reason", None) or "direct_query_access"


def _patched_deepcopy(self: QuerySet, memo: dict[int, Any]) -> QuerySet:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        target = (
            self
            if (self._query is not None and not is_tracked_query(self._query))
            else _build_stock_queryset_for_read(self, _bypass_reason())
        )
        obj = target.__class__.__new__(target.__class__)
        memo[id(self)] = obj
        _deepcopy_django_into(target, obj, memo)
        return obj
    if not has_non_shadow_query(self) and (
        getattr(self, "_native_plan", None) is not None
        or getattr(self, "_native_combinator_plan", None) is not None
    ):
        obj = self.__class__.__new__(self.__class__)
        memo[id(self)] = obj
        try:
            _deepcopy_native_into(self, obj, memo)
            return track_queryset(obj)
        except Exception:
            tmp = self._clone()
            _materialize_django_query(tmp, "direct_query_access")
            fallback_memo = memo.copy()
            fallback_memo[id(self)] = obj
            fallback_memo[id(tmp)] = obj
            _deepcopy_django_into(tmp, obj, fallback_memo, extra_source=self)
            return obj

    if (
        getattr(self, "_query", None) is not None
        and getattr(self, "_native_plan", None) is None
        and getattr(self, "_native_combinator_plan", None) is None
        and getattr(self, "_native_fallback_reason", None) in (None, "direct_query_access")
    ):
        recovered = try_build_recovered_clone(self, joins_mask=_MASK_JOINS, allow_cached=True)
        if recovered is not None:
            obj = self.__class__.__new__(self.__class__)
            memo[id(self)] = obj
            try:
                new_dict: dict[str, Any] = {}
                for k, v in self.__dict__.items():
                    if k in _NATIVE_ATTRS or k == "_query":
                        continue
                    if k == "_result_cache":
                        new_dict[k] = None
                    elif k == "_prefetch_done":
                        new_dict[k] = False
                    else:
                        new_dict[k] = copy.deepcopy(v, memo)
                for k, v in recovered.__dict__.items():
                    if k not in _NATIVE_ATTRS:
                        continue
                    if k == "_native_plan":
                        new_dict[k] = v.clone_plan() if v is not None else None
                    elif k in _NATIVE_DEEPCOPY_IMMUTABLE_ATTRS:
                        new_dict[k] = v
                    elif k in _NATIVE_DEEPCOPY_SHALLOW_DICT_ATTRS:
                        new_dict[k] = v.copy() if isinstance(v, dict) else v
                    else:
                        new_dict[k] = copy.deepcopy(v, memo)
                new_dict["_result_cache"] = None
                new_dict["_query"] = None
                new_dict["_prefetch_done"] = False
                new_dict.pop("_native_fallback_reason", None)
                obj.__dict__.update(new_dict)
                return track_queryset(obj)
            except Exception:
                fallback_memo = memo.copy()
                fallback_memo[id(self)] = obj
                _deepcopy_django_into(self, obj, fallback_memo)
                return obj

    obj = self.__class__.__new__(self.__class__)
    memo[id(self)] = obj
    _deepcopy_django_into(self, obj, memo)
    return obj


def _patched_subquery_init(self: Subquery, queryset, output_field=None, **extra) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        if isinstance(queryset, QuerySet) and (
            queryset._query is None or is_tracked_query(queryset._query)
        ):
            queryset = _build_stock_queryset_for_read(queryset, _bypass_reason())
        self.__dict__["_native_subquery_qs"] = None
        self.__dict__["_native_subquery_is_exists"] = False
        _ORIG_SUBQUERY_METHODS["Subquery.__init__"](
            self, queryset, output_field=output_field, **extra
        )
        return
    if type(self) in (Subquery, Exists) and isinstance(queryset, QuerySet):
        if (
            getattr(queryset, "_native_plan", None) is not None
            and not has_non_shadow_query(queryset)
        ):
            self.__dict__["_native_subquery_qs"] = QuerySet._clone(queryset)
            self.__dict__["_native_subquery_is_exists"] = False
            self.template = extra.pop("template", self.template)
            self.extra = extra
            BaseExpression.__init__(self, output_field)
            _LAZY_SUBQUERIES.add(self)
            return
        if (
            getattr(queryset, "_native_plan", None) is None
            and getattr(queryset, "_query", None) is not None
        ):
            recovered = _try_recover_clean_clone(queryset)
            if recovered is not None:
                self.__dict__["_native_subquery_qs"] = recovered
                self.__dict__["_native_subquery_is_exists"] = False
                self.template = extra.pop("template", self.template)
                self.extra = extra
                BaseExpression.__init__(self, output_field)
                _LAZY_SUBQUERIES.add(self)
                return
    self.__dict__["_native_subquery_qs"] = None
    self.__dict__["_native_subquery_is_exists"] = False
    _ORIG_SUBQUERY_METHODS["Subquery.__init__"](self, queryset, output_field=output_field, **extra)


def _uses_projection_compiler(compiler):
    return (
        (_FAST_NATIVE_OK or not _should_bypass_unprobed_read())
        and not _shadow.is_in_shadow_stock_eval()
        and type(compiler) in (
            SQLCompiler, PostgreSQLCompiler, _DistinctRowsCompiler, _SQLiteDistinctRowsCompiler
        )
        and is_supported_native_vendor(compiler.connection)
    )


def _needs_composite_projection(query):
    if query.combinator:
        return query.default_cols and bool(query.order_by)
    if any(isinstance(field, ColPairs) for field in (*query.select, *query.annotations.values())):
        return True
    return query.where.contains_over_clause and bool(
        query.order_by or (query.default_ordering and query.get_meta().ordering)
    )


def _patched_select_sql(self, with_limits=True, with_col_aliases=False):
    original = _ORIG_SUBQUERY_METHODS["SQLCompiler.as_sql"]
    query = self.query
    if (
        query.model
        and query.model._meta.is_composite_pk
        and _needs_composite_projection(query)
        and _uses_projection_compiler(self)
    ):
        from stochelo.composite_projection import compile_composite_projection

        result = compile_composite_projection(self, original, with_limits, with_col_aliases)
    else:
        result = original(self, with_limits, with_col_aliases)
    if (
        self.klass_info and self.annotation_col_map
        and (query.extra or "pk" in self.annotation_col_map)
        and _uses_projection_compiler(self)
    ):
        for name in _model_key_names(query.get_meta()):
            self.annotation_col_map.pop(name, None)
    return result


def _generated_membership_keys(query: sql.Query) -> Subquery:
    """Generate the model rows before projecting their keys for an implicit IN lookup."""
    keys = Subquery(query, output_field=query.get_meta().pk)
    keys._db = getattr(query, "_db", None)
    used = set(query.annotations) | set(query.extra)
    used.update(field.column for field in query.get_meta().concrete_fields)
    aliases = (f"__key{i}" for i in count() if f"__key{i}" not in used)
    names = []
    for field in query.get_meta().pk_fields:
        name = next(aliases)
        keys.query.add_annotation(field.get_col(keys.query.get_initial_alias()), name)
        names.append(name)
    keys.template = f"(SELECT {', '.join(names)} FROM (%(subquery)s) member_rows)"
    return keys


def _patched_in_prep_lookup(self):
    """Keep the rows that supply keys to an IN lookup."""
    original = _ORIG_SUBQUERY_METHODS["In.get_prep_lookup"]
    rhs = self.rhs
    if (
        isinstance(rhs, sql.Query) and not rhs.combinator
        and (rhs.group_by is not None or rhs.where.contains_over_clause or has_set_returning_rows(rhs))
        and (_FAST_NATIVE_OK or not _should_bypass_unprobed_read())
        and not _shadow.is_in_shadow_stock_eval()
    ):
        if not rhs.has_select_fields and rhs.default_cols and any(
            getattr(expr, "set_returning", False) for expr in rhs.annotation_select.values()
        ):
            keys = _generated_membership_keys(rhs)
            original(self)
            self.rhs = keys
            return keys
        ordering = rhs.order_by, rhs.extra_order_by, rhs.default_ordering
        prepared = original(self)
        rhs.order_by, rhs.extra_order_by, rhs.default_ordering = ordering
        return prepared
    return original(self)


def _patched_group_order_by(self):
    """Resolve ordering joins before omitting the model sort on a single aggregate row."""
    ordering = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_order_by"](self)
    query = self.query
    if (
        query.group_by == () and self._meta_ordering and not query.distinct
        and (
            query.where.contains_aggregate
            or any(expr.contains_aggregate for expr in query.annotation_select.values())
        )
        and _uses_projection_compiler(self)
    ):
        return [item for item in ordering if getattr(item[0].expression, "set_returning", False)]
    return ordering


def _patched_extra_select(self, order_by, select):
    """Keep aggregate and distinct projections valid without widening their visible results.

    SQLite requires an aggregate in the SELECT list for HAVING without GROUP BY.
    Wrapping a constant keeps its value even on empty input and preserves UNION arity.
    """
    extra = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_extra_select"](self, order_by, select)
    if (
        self.query.group_by == () and self.connection.vendor == "sqlite" and getattr(self, "having", None)
        and select and not extra and _uses_projection_compiler(self)
        and not any(expr.contains_aggregate or expr.get_group_by_cols() for expr, _, _ in select)
    ):
        expr, (text, params), alias = select[0]
        select[0] = expr, (f"CASE WHEN COUNT(*) IS NOT NULL THEN {text} END", params), alias
    if (
        not extra or not self.query.subquery or self.connection.vendor != "postgresql"
        or not _uses_projection_compiler(self)
    ):
        return extra
    used = {alias or (expr.target.column if isinstance(expr, Col) else None) for expr, _, alias in select}
    names = (f"__order{i}" for i in count() if f"__order{i}" not in used)
    return [(expr, compiled, next(names)) for expr, compiled, _ in extra]


def _patched_qualify_sql(self):
    original = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_qualify_sql"]
    if not _uses_projection_compiler(self):
        return original(self)
    from stochelo.ranked_projection import ranked_projection

    return ranked_projection(self, original)


def _patched_exists_init(self: Exists, queryset, **kwargs) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_builder():
        if isinstance(queryset, QuerySet) and (
            queryset._query is None or is_tracked_query(queryset._query)
        ):
            queryset = _build_stock_queryset_for_read(queryset, _bypass_reason())
        self.__dict__["_native_subquery_qs"] = None
        self.__dict__["_native_subquery_is_exists"] = False
        _ORIG_SUBQUERY_METHODS["Exists.__init__"](self, queryset, **kwargs)
        return
    if type(self) is Exists and isinstance(queryset, QuerySet):
        if (
            queryset._native_combinator_plan is not None or has_set_returning_default(queryset)
            or (queryset._query is not None and needs_exists_projection(queryset._query))
        ):
            _patched_subquery_init(self, queryset, **kwargs)
            self.query = get_exists_query(self.query)
            return
        if (
            getattr(queryset, "_native_plan", None) is not None
            and not has_non_shadow_query(queryset)
        ):
            _patched_subquery_init(self, queryset, **kwargs)
            self.__dict__["_native_subquery_is_exists"] = True
            return
        if (
            getattr(queryset, "_native_plan", None) is None
            and getattr(queryset, "_query", None) is not None
        ):
            recovered = _try_recover_clean_clone(queryset)
            if recovered is not None:
                _patched_subquery_init(self, recovered, **kwargs)
                self.__dict__["_native_subquery_is_exists"] = True
                return
    _ORIG_SUBQUERY_METHODS["Exists.__init__"](self, queryset, **kwargs)


def _patched_subquery_query_get(self: Subquery) -> sql.Query:
    if "query" in self.__dict__:
        return self.__dict__["query"]
    qs = self.__dict__.get("_native_subquery_qs")
    if qs is None:
        raise AttributeError("'Subquery' object has no attribute 'query'")
    q = qs.query.clone()
    q.subquery = True
    if self.__dict__.get("_native_subquery_is_exists", False):
        q = get_exists_query(q)
    self.__dict__["query"] = q
    self.__dict__["_native_subquery_qs"] = None
    return q


def _patched_subquery_query_set(self: Subquery, value: sql.Query) -> None:
    self.__dict__["query"] = value
    self.__dict__["_native_subquery_qs"] = None


def _patched_subquery_copy(self: Subquery) -> Subquery:
    qs = self.__dict__.get("_native_subquery_qs")
    if "query" not in self.__dict__ and qs is not None:
        clone = self.__class__.__new__(self.__class__)
        clone.__dict__.update(self.__dict__)
        clone.__dict__["_native_subquery_qs"] = QuerySet._clone(qs)
        _LAZY_SUBQUERIES.add(clone)
        return clone
    return _ORIG_SUBQUERY_METHODS["Subquery.copy"](self)


def _patched_subquery_deepcopy(self: Subquery, memo: dict[int, Any]) -> Subquery:
    qs = self.__dict__.get("_native_subquery_qs")
    if "query" not in self.__dict__ and qs is not None:
        clone = self.__class__.__new__(self.__class__)
        memo[id(self)] = clone
        for k, v in self.__dict__.items():
            if k == "convert_value":
                continue
            clone.__dict__[k] = copy.deepcopy(v, memo)
        _LAZY_SUBQUERIES.add(clone)
        return clone
    clone = self.__class__.__new__(self.__class__)
    memo[id(self)] = clone
    state = _patched_subquery_getstate(self)
    for k, v in state.items():
        clone.__dict__[k] = copy.deepcopy(v, memo)
    return clone


def _patched_subquery_getstate(self: Subquery) -> dict[str, Any]:
    if "query" not in self.__dict__ and self.__dict__.get("_native_subquery_qs") is not None:
        _ = self.query
    state = _ORIG_SUBQUERY_METHODS["Subquery.__getstate__"](self)
    state.pop("_native_subquery_qs", None)
    state.pop("_native_subquery_is_exists", None)
    return state


def _copy_method_metadata(original: Any, replacement: Any) -> Any:
    if isinstance(original, property) or isinstance(replacement, property):
        return replacement
    replacement.__doc__ = getattr(original, "__doc__", None)
    replacement.__name__ = getattr(original, "__name__", replacement.__name__)
    replacement.__qualname__ = getattr(original, "__qualname__", replacement.__qualname__)
    for attr in ("queryset_only", "alters_data"):
        if hasattr(original, attr):
            setattr(replacement, attr, getattr(original, attr))
    return replacement


@contextmanager
def _active_async_patch() -> Iterator[bool]:
    token = _retain_patch()
    try:
        yield token is not None
    finally:
        if token is not None:
            _release_patch(token, sys.exception())


def _guard_async_method(name: str, replacement: Any, fallback: Any) -> Any:
    if name in ("__aiter__", "aiterator"):
        @wraps(fallback)
        async def iterate(*args: Any, **kwargs: Any):
            with _active_async_patch() as installed:
                stream = (replacement if installed else fallback)(*args, **kwargs)
                async with aclosing(stream):
                    async for item in stream:
                        yield item

        return iterate

    @wraps(fallback)
    async def execute(*args: Any, **kwargs: Any) -> Any:
        with _active_async_patch() as installed:
            return await (replacement if installed else fallback)(*args, **kwargs)

    return execute


def _get_async_read_fallback(qs: QuerySet) -> QuerySet | None:
    """Let Django dispatch a recovery probe to the worker that executes the sync read."""
    if qs._native_tuple_packs is not None and qs._native_combinator_plan is None:
        plan = qs._native_plan
        single_key = (
            plan is not None
            and len(qs._native_tuple_packs) == 1
            and not plan.is_distinct()
            and not plan.has_qualify()
        )
        if not single_key:
            alias = qs.db
            if _get_active_async_tx(alias) is None and not _has_sync_pg_session(alias):
                if qs._query is not None and not is_tracked_query(qs._query):
                    return qs
                return _build_stock_queryset_for_read(qs, "has_joins_or_relations")
    if not _should_bypass_for_builder():
        return qs if _CIRCUIT_OPEN else None
    if qs._query is not None and not is_tracked_query(qs._query):
        return qs
    return _build_stock_queryset_for_read(qs, _bypass_reason())


async def _patched_aget(self: QuerySet, *args, **kwargs) -> Any:
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["aget"](target, *args, **kwargs)
    return await patched_aget_impl(self, _ASYNC_QS_FALLBACKS["aget"], *args, **kwargs)


async def _patched_acount(self: QuerySet) -> int:
    if not _FAST_NATIVE_OK:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["acount"](target)
    return await patched_acount_impl(self, _ASYNC_QS_FALLBACKS["acount"])


async def _patched_aexists(self: QuerySet) -> bool:
    if not _FAST_NATIVE_OK:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["aexists"](target)
    return await patched_aexists_impl(self, _ASYNC_QS_FALLBACKS["aexists"])


async def _patched_afirst(self: QuerySet) -> Any:
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["afirst"](target)
    return await patched_afirst_impl(self, _ASYNC_QS_FALLBACKS["afirst"])


async def _patched_alast(self: QuerySet) -> Any:
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["alast"](target)
    return await patched_alast_impl(self, _ASYNC_QS_FALLBACKS["alast"])


async def _patched_aaggregate(self: QuerySet, *args, **kwargs) -> dict[str, Any]:
    if not _FAST_NATIVE_OK:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["aaggregate"](target, *args, **kwargs)
    return await patched_aaggregate_impl(self, _ASYNC_QS_FALLBACKS["aaggregate"], *args, **kwargs)


def _patched_aiter(self: QuerySet):
    if not _FAST_NATIVE_OK and _should_bypass_unprobed_read():
        return _ASYNC_QS_FALLBACKS["__aiter__"](self)
    return patched_aiter_impl(self, _ASYNC_QS_FALLBACKS["__aiter__"])


async def _patched_aiterator(self: QuerySet, chunk_size=2000):
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        if self._native_tuple_packs is not None and getattr(AsyncToSync.executors, "current", None):
            target = await sync_to_async(_get_async_read_fallback)(self)
        else:
            target = _get_async_read_fallback(self)
        if target is not None:
            stream = _ASYNC_QS_FALLBACKS["aiterator"](target, chunk_size=chunk_size)
            async with aclosing(stream):
                async for item in stream:
                    yield item
            return
    stream = patched_aiterator_impl(self, _ASYNC_QS_FALLBACKS["aiterator"], chunk_size=chunk_size)
    async with aclosing(stream):
        async for item in stream:
            yield item


async def _patched_ain_bulk(
    self: QuerySet, id_list=None, *, field_name="pk"
) -> dict[Any, Any]:
    if not _FAST_NATIVE_OK:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["ain_bulk"](target, id_list=id_list, field_name=field_name)
    self = _in_bulk_source(self, field_name)
    return await patched_ain_bulk_impl(
        self, _ASYNC_QS_FALLBACKS["ain_bulk"], id_list=id_list, field_name=field_name
    )


async def _patched_aearliest(self: QuerySet, *fields) -> Any:
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["aearliest"](target, *fields)
    return await patched_aearliest_impl(self, _ASYNC_QS_FALLBACKS["aearliest"], *fields)


async def _patched_alatest(self: QuerySet, *fields) -> Any:
    if not _FAST_NATIVE_OK or self._native_tuple_packs is not None:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["alatest"](target, *fields)
    return await patched_alatest_impl(self, _ASYNC_QS_FALLBACKS["alatest"], *fields)


async def _patched_acontains(self: QuerySet, obj: Any) -> bool:
    if not _FAST_NATIVE_OK:
        target = _get_async_read_fallback(self)
        if target is not None:
            return await _ASYNC_QS_FALLBACKS["acontains"](target, obj)
    return await patched_acontains_impl(self, _ASYNC_QS_FALLBACKS["acontains"], obj)


async def _patched_acreate(self: QuerySet, **kwargs) -> Any:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["acreate"](self, **kwargs)
    return await patched_acreate_impl(self, _ASYNC_QS_FALLBACKS["acreate"], **kwargs)


async def _patched_aupdate(self: QuerySet, **kwargs) -> int:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["aupdate"](self, **kwargs)
    return await patched_aupdate_impl(self, _ASYNC_QS_FALLBACKS["aupdate"], **kwargs)


async def _patched_adelete(self: QuerySet) -> tuple[int, dict[str, int]]:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["adelete"](self)
    return await patched_adelete_impl(self, _ASYNC_QS_FALLBACKS["adelete"])


async def _patched_abulk_create(
    self: QuerySet,
    objs,
    batch_size=None,
    ignore_conflicts=False,
    update_conflicts=False,
    update_fields=None,
    unique_fields=None,
):
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["abulk_create"](
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
    return await patched_abulk_create_impl(
        self,
        _ASYNC_QS_FALLBACKS["abulk_create"],
        objs,
        batch_size=batch_size,
        ignore_conflicts=ignore_conflicts,
        update_conflicts=update_conflicts,
        update_fields=update_fields,
        unique_fields=unique_fields,
    )


async def _patched_abulk_update(self: QuerySet, objs, fields, batch_size=None) -> int:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["abulk_update"](
            self, objs, fields, batch_size=batch_size
        )
    return await patched_abulk_update_impl(
        self,
        _ASYNC_QS_FALLBACKS["abulk_update"],
        objs,
        fields,
        batch_size=batch_size,
    )


async def _patched_aget_or_create(self: QuerySet, defaults=None, **kwargs) -> tuple[Any, bool]:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["aget_or_create"](self, defaults=defaults, **kwargs)
    return await patched_aget_or_create_impl(
        self,
        _ASYNC_QS_FALLBACKS["aget_or_create"],
        defaults=defaults,
        **kwargs,
    )


async def _patched_aupdate_or_create(
    self: QuerySet,
    defaults=None,
    create_defaults=None,
    **kwargs,
) -> tuple[Any, bool]:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        _ensure_stock_query(self, _bypass_reason())
        return await _ASYNC_QS_FALLBACKS["aupdate_or_create"](
            self,
            defaults=defaults,
            create_defaults=create_defaults,
            **kwargs,
        )
    return await patched_aupdate_or_create_impl(
        self,
        _ASYNC_QS_FALLBACKS["aupdate_or_create"],
        defaults=defaults,
        create_defaults=create_defaults,
        **kwargs,
    )


async def _patched_model_asave(
    self: models.Model,
    *,
    force_insert=False,
    force_update=False,
    using=None,
    update_fields=None,
) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        return await _ASYNC_MODEL_FALLBACKS["asave"](
            self,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
    return await patched_model_asave_impl(
        self,
        _ASYNC_MODEL_FALLBACKS["asave"],
        force_insert=force_insert,
        force_update=force_update,
        using=using,
        update_fields=update_fields,
    )


async def _patched_model_adelete(
    self: models.Model,
    using=None,
    keep_parents=False,
) -> tuple[int, dict[str, int]]:
    if not _FAST_NATIVE_OK and _should_bypass_for_write():
        return await _ASYNC_MODEL_FALLBACKS["adelete"](
            self, using=using, keep_parents=keep_parents
        )
    return await patched_model_adelete_impl(
        self,
        _ASYNC_MODEL_FALLBACKS["adelete"],
        using=using,
        keep_parents=keep_parents,
    )


async def _patched_model_arefresh_from_db(
    self: models.Model,
    using=None,
    fields=None,
    from_queryset=None,
) -> None:
    if not _FAST_NATIVE_OK and _should_bypass_unprobed_read():
        return await _ASYNC_MODEL_FALLBACKS["arefresh_from_db"](
            self, using=using, fields=fields, from_queryset=from_queryset
        )
    return await patched_model_arefresh_from_db_impl(
        self,
        _ASYNC_MODEL_FALLBACKS["arefresh_from_db"],
        using=using,
        fields=fields,
        from_queryset=from_queryset,
    )


def _call_optional_migrations_accel(fn_name: str) -> None:
    import importlib

    try:
        _migrations_accel = importlib.import_module("stochelo.migrations_accel")
    except ModuleNotFoundError as exc:
        if exc.name == "stochelo.migrations_accel":
            return
        raise
    fn = getattr(_migrations_accel, fn_name, None)
    if callable(fn):
        fn()


def reconcile_accel_toggles(
    *,
    accelerate_migrations: bool = True,
    accelerate_post_migrate: bool = True,
) -> None:
    global _INSTALLED_MIGRATIONS_ACCEL, _INSTALLED_POST_MIGRATE_ACCEL
    if not _INSTALLED:
        return
    if accelerate_post_migrate and not _INSTALLED_POST_MIGRATE_ACCEL:
        install_post_migrate_accel()
        _INSTALLED_POST_MIGRATE_ACCEL = True
    elif not accelerate_post_migrate and _INSTALLED_POST_MIGRATE_ACCEL:
        uninstall_post_migrate_accel()
        _INSTALLED_POST_MIGRATE_ACCEL = False
    if accelerate_migrations and not _INSTALLED_MIGRATIONS_ACCEL:
        _call_optional_migrations_accel("install_migrations_accel")
        _INSTALLED_MIGRATIONS_ACCEL = True
    elif not accelerate_migrations and _INSTALLED_MIGRATIONS_ACCEL:
        _call_optional_migrations_accel("uninstall_migrations_accel")
        _INSTALLED_MIGRATIONS_ACCEL = False


def _invalidate_queryset_getitem_cache() -> None:
    """Invalidate CPython 3.13's cached subscript call after repeated class edits.

    Once the type runs out of version tags, replacing __getitem__ can leave a
    specialized call pointing at the old function. Reassigning its defaults
    changes the function version without changing its signature or behavior.
    """
    if sys.version_info[:2] == (3, 13) and sys.implementation.name == "cpython":
        method = QuerySet.__dict__["__getitem__"]
        if isinstance(method, FunctionType):
            method.__defaults__ = method.__defaults__


def _install_sqlite_worker_guard() -> None:
    with _PATCH_LOCK:
        key = (SyncToAsync, "__call__")
        if key not in _ORIG_LOOKUP_METHODS:
            _ORIG_LOOKUP_METHODS[key] = SyncToAsync.__call__
            _ORIG_LOOKUP_METHODS[transaction.Atomic, "__enter__"] = transaction.Atomic.__enter__
            transaction.Atomic.__enter__ = guard_sqlite_atomic_enter(transaction.Atomic.__enter__)
            SyncToAsync.__call__ = guard_sqlite_worker(SyncToAsync.__call__)


def _refresh_async_guards() -> None:
    global _ORIG_ITERABLE_AITER, _ORIG_STANDALONE_FETCH, _ORIG_ON_COMMIT
    global _ORIG_VALIDATE_TRANSACTION, _ORIG_CONNECTION_GET
    with _PATCH_LOCK:
        if _SYNC_WORKER_TRANSACTIONS and _ORIG_CONNECTION_GET is None:
            get_connection = ConnectionHandler.__getitem__
            _ORIG_CONNECTION_GET = ConnectionHandler.__dict__.get("__getitem__", _INHERITED)

            @wraps(get_connection)
            def guarded_connection(handler: Any, alias: str) -> Any:
                conn = get_connection(handler, alias)
                if handler is connections and worker_owns_connection(conn):
                    guard_sync_query(conn)
                return conn

            ConnectionHandler.__getitem__ = guarded_connection
        elif not _SYNC_WORKER_TRANSACTIONS and _ORIG_CONNECTION_GET is not None:
            if _ORIG_CONNECTION_GET is _INHERITED:
                del ConnectionHandler.__getitem__
            else:
                ConnectionHandler.__getitem__ = _ORIG_CONNECTION_GET
            _ORIG_CONNECTION_GET = None

        if not _INSTALLED and _SYNC_WORKER_TRANSACTIONS and _ORIG_STANDALONE_FETCH is None:
            fetch = _ORIG_STANDALONE_FETCH = QuerySet._fetch_all

            @wraps(fetch)
            def guarded_fetch(qs: QuerySet) -> None:
                if qs._result_cache is None and (blocked := _PREFETCH_GUARD.get()):
                    if _fetch_prefetch_on_alias(qs, blocked, fetch):
                        return
                fetch(qs)

            QuerySet._fetch_all = guarded_fetch

        if _INSTALLED or _SYNC_WORKER_TRANSACTIONS:
            if _ORIG_ITERABLE_AITER is not None:
                return
            from django.db.models import base as django_base
            from django.db.models.fields import related_descriptors as _rel_desc_mod

            validate = _ORIG_VALIDATE_TRANSACTION = BaseDatabaseWrapper.validate_no_broken_transaction

            @wraps(validate)
            def guarded_validate(conn: Any) -> None:
                guard_sync_query(conn)
                validate(conn)

            BaseDatabaseWrapper.validate_no_broken_transaction = guarded_validate
            _ORIG_ON_COMMIT = BaseDatabaseWrapper.on_commit
            BaseDatabaseWrapper.on_commit = guard_on_commit(_ORIG_ON_COMMIT)
            _ORIG_ITERABLE_AITER = django_query.BaseIterable.__aiter__
            django_query.BaseIterable.__aiter__ = guard_iterable_fallback(_ORIG_ITERABLE_AITER)
            for module in (django_query, django_base):
                _ORIG_ASYNC_BRIDGES[module] = module.sync_to_async
                module.sync_to_async = guard_query_fallback(module.sync_to_async)
            if hasattr(_rel_desc_mod, "sync_to_async"):
                _ORIG_ASYNC_BRIDGES[_rel_desc_mod] = _rel_desc_mod.sync_to_async
                _rel_desc_mod.sync_to_async = guard_related_manager_fallback(_rel_desc_mod.sync_to_async)
            class_prepared.connect(_guard_contenttype_managers)
            _guard_contenttype_managers()
        elif _ORIG_ITERABLE_AITER is not None:
            class_prepared.disconnect(_guard_contenttype_managers)
            for module, bridge in _ORIG_ASYNC_BRIDGES.items():
                module.sync_to_async = bridge
            _ORIG_ASYNC_BRIDGES.clear()
            django_query.BaseIterable.__aiter__ = _ORIG_ITERABLE_AITER
            _ORIG_ITERABLE_AITER = None
            BaseDatabaseWrapper.validate_no_broken_transaction = _ORIG_VALIDATE_TRANSACTION
            _ORIG_VALIDATE_TRANSACTION = None
            BaseDatabaseWrapper.on_commit = _ORIG_ON_COMMIT
            _ORIG_ON_COMMIT = None
            if _ORIG_STANDALONE_FETCH is not None:
                QuerySet._fetch_all = _ORIG_STANDALONE_FETCH
                _ORIG_STANDALONE_FETCH = None


def _guard_contenttype_managers(**kwargs: Any) -> None:
    module = sys.modules.get("django.contrib.contenttypes.fields")
    if module is None and hasattr(sys.modules.get("django.contrib.contenttypes.models"), "ContentType"):
        from django.contrib.contenttypes import fields as module
    if not hasattr(module, "sync_to_async"):
        return
    if module not in _ORIG_ASYNC_BRIDGES:
        _ORIG_ASYNC_BRIDGES[module] = module.sync_to_async
        module.sync_to_async = guard_related_manager_fallback(module.sync_to_async)
    class_prepared.disconnect(_guard_contenttype_managers)


def _preserve_query_lookups(method):
    """Keep the current Django lookup bindings for replay without replacing live native plans."""
    @wraps(method)
    def change(*args, **kwargs):
        registry = args[0] if args and isinstance(args[0], Apps) else None
        for qs in live_native_querysets():
            if registry is not None and qs.model._meta.apps is not registry:
                continue
            ops = qs._native_ops
            if ops and ops[1] != "resolved":
                query = _build_django_query_from_native(qs)
                qs._native_ops = _push_op(ops, "resolved", (query, qs._fields is not None))
        return method(*args, **kwargs)

    return change


def _exclude_pg_not_null() -> bool:
    return django.VERSION >= (6, 1) or (
        _INSTALLED
        and is_enabled()
        and not _should_bypass_unprobed_read()
        and not _shadow.is_in_shadow_stock_eval()
    )


class _PgConstraintCursor:
    """Keep PostgreSQL 18 column nullability out of Django 6.0's constraint map."""

    def __init__(self, cursor):
        self.cursor = cursor

    def __getattr__(self, name):
        return getattr(self.cursor, name)

    def fetchall(self):
        columns = self.cursor.description or ()
        rows = self.cursor.fetchall()
        for index, column in enumerate(columns):
            if column[0] == "contype":
                return [row for row in rows if row[index] != "n"]
        return rows


def _pg_column_nullability(method):
    @wraps(method)
    def get_constraints(self, cursor, table_name):
        if _exclude_pg_not_null() and self.connection.pg_version >= 180000:
            cursor = _PgConstraintCursor(cursor)
        return method(self, cursor, table_name)

    return get_constraints


def _install_sqlite_placeholders() -> None:
    try:
        from django.db.backends.sqlite3.base import SQLiteCursorWrapper
    except ImportError:
        return

    original = vars(SQLiteCursorWrapper).get("convert_query")
    if (
        not isinstance(original, FunctionType)
        or original.__module__ != SQLiteCursorWrapper.__module__
        or original.__qualname__ != "SQLiteCursorWrapper.convert_query"
        or hasattr(original, "__wrapped__")
    ):
        return

    @wraps(original)
    def convert_query(self, query, *, param_names=None):
        if param_names is None and type(query) is str and "%%" not in query:
            return query.replace("%s", "?")
        return original(self, query, param_names=param_names)

    _ORIG_LOOKUP_METHODS[SQLiteCursorWrapper, "convert_query"] = original
    SQLiteCursorWrapper.convert_query = convert_query


def _install_sqlite_parameter_limit() -> None:
    try:
        from django.db.backends.sqlite3.base import DatabaseFeatures as SQLiteFeatures
    except ImportError:
        return

    original = SQLiteFeatures.max_query_params

    def max_query_params(self):
        if self.connection.connection is None:
            self.connection.ensure_connection()
        return original.fget(self)

    _ORIG_LOOKUP_METHODS[SQLiteFeatures, "max_query_params"] = original
    SQLiteFeatures.max_query_params = original.getter(max_query_params)


def _install_lookup_hooks() -> None:
    for attr in ("set_available_apps", "unset_available_apps", "set_installed_apps", "unset_installed_apps"):
        method = Apps.__dict__[attr]
        _ORIG_LOOKUP_METHODS[Apps, attr] = method
        setattr(Apps, attr, _preserve_query_lookups(method))
    for prefix in ("register", "_unregister"):
        name = f"{prefix}_lookup"
        cls_name = f"{prefix}_class_lookup"
        inst_name = f"{prefix}_instance_lookup"
        for attr in (name, cls_name, inst_name):
            _ORIG_LOOKUP_METHODS[RegisterLookupMixin, attr] = RegisterLookupMixin.__dict__[attr]
        descriptor = _ORIG_LOOKUP_METHODS[RegisterLookupMixin, name]
        on_class = _preserve_query_lookups(descriptor.class_method)
        on_instance = _preserve_query_lookups(descriptor.instance_method)
        setattr(RegisterLookupMixin, name, type(descriptor)(on_class, on_instance))
        setattr(RegisterLookupMixin, cls_name, classmethod(on_class))
        setattr(RegisterLookupMixin, inst_name, on_instance)


def _reset_patch_after_fork() -> None:
    global _PATCH_LOCK, _UNINSTALL_PENDING
    _PATCH_LOCK = threading.RLock()
    _PATCH_USERS.clear()
    _UNINSTALL_PENDING = False
    _refresh_async_guards()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_patch_after_fork)


def install(
    *,
    accelerate_migrations: bool = True,
    accelerate_post_migrate: bool = True,
) -> None:
    with _PATCH_LOCK:
        _install(accelerate_migrations, accelerate_post_migrate)


def _install(accelerate_migrations: bool, accelerate_post_migrate: bool) -> None:
    global _INSTALLED, _ADDED_BASE_CONN_UNIFIED_ATTR, _RESTORE_PG_CURSOR
    global _INSTALLED_MIGRATIONS_ACCEL, _INSTALLED_POST_MIGRATE_ACCEL
    if os.environ.get("STOCHELO_DISABLED") == "1":
        return
    register_fork_handler()
    if _INSTALLED:
        return

    for attr, default_val in _QUERYSET_CLASS_DEFAULTS.items():
        setattr(QuerySet, attr, default_val)

    if "_stochelo_is_unified_backend" not in BaseDatabaseWrapper.__dict__:
        BaseDatabaseWrapper._stochelo_is_unified_backend = False
        _ADDED_BASE_CONN_UNIFIED_ATTR = True

    targets = {
        "__init__": _patched_init,
        "__getstate__": _patched_getstate,
        "__deepcopy__": _patched_deepcopy,
        "query": property(_patched_query_get, _patched_query_set),
        "_chain": _patched_chain,
        "_clone": _patched_clone,
        "_has_filters": _patched_has_filters,
        "_not_support_combined_queries": _patched_not_support_combined_queries,
        "ordered": property(_patched_ordered_get),
        "_filter_or_exclude": _patched_filter_or_exclude,
        "_filter_or_exclude_inplace": _patched_filter_or_exclude_inplace,
        "filter": _patched_filter,
        "exclude": _patched_exclude,
        "annotate": _patched_annotate,
        "alias": _patched_alias,
        "aggregate": _patched_aggregate,
        "order_by": _patched_order_by,
        "select_related": _patched_select_related,
        "prefetch_related": _patched_prefetch_related,
        "defer": _patched_defer,
        "only": _patched_only,
        "select_for_update": _patched_select_for_update,
        "reverse": _patched_reverse,
        "distinct": _patched_distinct,
        "none": _patched_none,
        "values": _patched_values,
        "values_list": _patched_values_list,
        "__getitem__": _patched_getitem,
        "_fetch_all": _patched_fetch_all,
        "_prefetch_related_objects": _patched_prefetch_related_objects,
        "iterator": _patched_iterator,
        "count": _patched_count,
        "exists": _patched_exists,
        "contains": _patched_contains,
        "explain": _patched_explain,
        "in_bulk": _patched_in_bulk,
        "get": _patched_get,
        "first": _patched_first,
        "last": _patched_last,
        "earliest": _patched_earliest,
        "latest": _patched_latest,
        "create": _patched_create,
        "bulk_create": _patched_bulk_create,
        "bulk_update": _patched_bulk_update,
        "get_or_create": _patched_get_or_create,
        "update_or_create": _patched_update_or_create,
        "update": _patched_update,
        "_update": _patched_update_internal,
        "delete": _patched_delete,
        "_raw_delete": _patched_raw_delete,
        "union": _patched_union,
        "intersection": _patched_intersection,
        "difference": _patched_difference,
        "__and__": _patched_and,
        "__or__": _patched_or,
        "__xor__": _patched_xor,
    }
    async_targets = {
        "aget": _patched_aget,
        "acount": _patched_acount,
        "aexists": _patched_aexists,
        "afirst": _patched_afirst,
        "alast": _patched_alast,
        "aaggregate": _patched_aaggregate,
        "__aiter__": _patched_aiter,
        "aiterator": _patched_aiterator,
        "ain_bulk": _patched_ain_bulk,
        "aearliest": _patched_aearliest,
        "alatest": _patched_alatest,
        "acontains": _patched_acontains,
        "acreate": _patched_acreate,
        "aupdate": _patched_aupdate,
        "adelete": _patched_adelete,
        "abulk_create": _patched_abulk_create,
        "abulk_update": _patched_abulk_update,
        "aget_or_create": _patched_aget_or_create,
        "aupdate_or_create": _patched_aupdate_or_create,
    }
    if HAS_FETCH_MODES and "fetch_mode" in QuerySet.__dict__:
        targets["fetch_mode"] = _patched_fetch_mode

    _invalidate_queryset_getitem_cache()
    for name, replacement in (targets | async_targets).items():
        orig = QuerySet.__dict__[name]
        _ORIG_METHODS[name] = orig
        if name in async_targets:
            _ASYNC_QS_FALLBACKS[name] = guard_async_fallback(orig)
            replacement = _guard_async_method(name, replacement, _ASYNC_QS_FALLBACKS[name])
        setattr(QuerySet, name, _copy_method_metadata(orig, replacement))

    _install_lookup_hooks()
    _install_sqlite_placeholders()
    _install_manager_methods()
    if django.VERSION[:3] == (6, 0, 0):
        _install_sqlite_parameter_limit()
    if django.VERSION < (6, 1):
        from django.db.backends.postgresql.introspection import (
            DatabaseIntrospection as PostgreSQLIntrospection,
        )

        original = PostgreSQLIntrospection.get_constraints
        _ORIG_LOOKUP_METHODS[PostgreSQLIntrospection, "get_constraints"] = original
        PostgreSQLIntrospection.get_constraints = _pg_column_nullability(original)

    model_targets = {
        "save": _patched_model_save,
        "refresh_from_db": _patched_model_refresh_from_db,
        "delete": _patched_model_delete,
        "asave": _patched_model_asave,
        "arefresh_from_db": _patched_model_arefresh_from_db,
        "adelete": _patched_model_adelete,
    }
    for name, replacement in model_targets.items():
        orig = models.Model.__dict__[name]
        _ORIG_MODEL_METHODS[name] = orig
        if name in ("asave", "arefresh_from_db", "adelete"):
            _ASYNC_MODEL_FALLBACKS[name] = guard_async_fallback(orig)
            replacement = _guard_async_method(name, replacement, _ASYNC_MODEL_FALLBACKS[name])
        setattr(models.Model, name, _copy_method_metadata(orig, replacement))

    _ORIG_SUBQUERY_METHODS["Subquery.__init__"] = Subquery.__dict__["__init__"]
    _ORIG_SUBQUERY_METHODS["Subquery.copy"] = Subquery.__dict__["copy"]
    _ORIG_SUBQUERY_METHODS["Subquery.__getstate__"] = BaseExpression.__dict__["__getstate__"]
    _ORIG_SUBQUERY_METHODS["Subquery.__deepcopy__"] = Subquery.__dict__.get("__deepcopy__")
    _ORIG_SUBQUERY_METHODS["Subquery.query"] = Subquery.__dict__.get("query")
    _ORIG_SUBQUERY_METHODS["Exists.__init__"] = Exists.__dict__["__init__"]
    Subquery.__init__ = _patched_subquery_init
    Subquery.copy = _patched_subquery_copy
    Subquery.__getstate__ = _patched_subquery_getstate
    Subquery.__deepcopy__ = _patched_subquery_deepcopy
    Subquery.query = property(_patched_subquery_query_get, _patched_subquery_query_set)
    Exists.__init__ = _patched_exists_init
    _ORIG_SUBQUERY_METHODS["SQLCompiler.as_sql"] = SQLCompiler.as_sql
    SQLCompiler.as_sql = _patched_select_sql
    _ORIG_SUBQUERY_METHODS["SQLCompiler.get_order_by"] = SQLCompiler.get_order_by
    SQLCompiler.get_order_by = _patched_group_order_by
    _ORIG_SUBQUERY_METHODS["SQLCompiler.get_extra_select"] = SQLCompiler.get_extra_select
    SQLCompiler.get_extra_select = _patched_extra_select
    _ORIG_SUBQUERY_METHODS["In.get_prep_lookup"] = django_lookups.In.get_prep_lookup
    django_lookups.In.get_prep_lookup = _patched_in_prep_lookup
    _ORIG_SUBQUERY_METHODS["SQLCompiler.get_qualify_sql"] = SQLCompiler.get_qualify_sql
    SQLCompiler.get_qualify_sql = _patched_qualify_sql

    _ORIG_PREFETCH_FUNCS["models"] = models.prefetch_related_objects
    _ORIG_PREFETCH_FUNCS["query"] = django_query.prefetch_related_objects
    models.prefetch_related_objects = _patched_prefetch_related_objects_fn
    django_query.prefetch_related_objects = _patched_prefetch_related_objects_fn
    from django.db.models.fields import related_descriptors as _rel_desc_mod

    if hasattr(_rel_desc_mod, "prefetch_related_objects"):
        _ORIG_PREFETCH_FUNCS["related_descriptors"] = _rel_desc_mod.prefetch_related_objects
        _rel_desc_mod.prefetch_related_objects = _patched_prefetch_related_objects_fn
    _ct_fields_mod = sys.modules.get("django.contrib.contenttypes.fields")
    if _ct_fields_mod is not None and hasattr(_ct_fields_mod, "prefetch_related_objects"):
        _ORIG_PREFETCH_FUNCS["contenttypes_fields"] = _ct_fields_mod.prefetch_related_objects
        _ct_fields_mod.prefetch_related_objects = _patched_prefetch_related_objects_fn

    if accelerate_post_migrate:
        install_post_migrate_accel()
        _INSTALLED_POST_MIGRATE_ACCEL = True
    else:
        _INSTALLED_POST_MIGRATE_ACCEL = False

    if accelerate_migrations:
        _call_optional_migrations_accel("install_migrations_accel")
        _INSTALLED_MIGRATIONS_ACCEL = True
    else:
        _INSTALLED_MIGRATIONS_ACCEL = False

    pg = sys.modules.get("django.db.backends.postgresql.base")
    if getattr(pg, "ServerBindingCursor", None) is not None:
        from stochelo.backends.postgresql.integers import guard_server_cursor

        _RESTORE_PG_CURSOR = guard_server_cursor(pg.ServerBindingCursor, pg.DatabaseWrapper)

    _INSTALLED = True
    _refresh_async_guards()


def _restore_lazy_queries() -> list[Exception]:
    failures = []
    for sq in list(_LAZY_SUBQUERIES):
        if "query" not in sq.__dict__ and sq.__dict__.get("_native_subquery_qs") is not None:
            try:
                _ = sq.query
            except Exception as exc:
                failures.append(exc)
        sq.__dict__.pop("_native_subquery_qs", None)
        sq.__dict__.pop("_native_subquery_is_exists", None)
    _LAZY_SUBQUERIES.clear()

    for qs in drain_native_querysets():
        d = qs.__dict__
        if d.get("_query") is None and (
            d.get("_native_plan") is not None or d.get("_native_combinator_plan") is not None
        ):
            try:
                qs._query = _build_django_query_from_native(qs)
            except Exception as exc:
                failures.append(exc)
        for attr in _NATIVE_ATTRS:
            d.pop(attr, None)
    detach_all_tracked_queries()
    return failures


def uninstall() -> None:
    global _UNINSTALL_PENDING
    with _PATCH_LOCK:
        if _PATCH_USERS:
            _UNINSTALL_PENDING = True
            return
        _UNINSTALL_PENDING = False
        _uninstall()


def _uninstall() -> None:
    global _INSTALLED, _ADDED_BASE_CONN_UNIFIED_ATTR, _RESTORE_PG_CURSOR
    global _INSTALLED_MIGRATIONS_ACCEL, _INSTALLED_POST_MIGRATE_ACCEL, _RUNTIME_ENABLED
    if not _INSTALLED:
        return

    if _INSTALLED_MIGRATIONS_ACCEL:
        _call_optional_migrations_accel("uninstall_migrations_accel")
        _INSTALLED_MIGRATIONS_ACCEL = False
    if _INSTALLED_POST_MIGRATE_ACCEL:
        uninstall_post_migrate_accel()
        _INSTALLED_POST_MIGRATE_ACCEL = False

    for (owner, name), original in _ORIG_LOOKUP_METHODS.items():
        setattr(owner, name, original)
    _ORIG_LOOKUP_METHODS.clear()
    for name, replacement in _MANAGER_METHODS.items():
        if Manager.__dict__.get(name) is replacement:
            delattr(Manager, name)
    _MANAGER_METHODS.clear()

    failures = _restore_lazy_queries()

    Subquery.__init__ = _ORIG_SUBQUERY_METHODS["Subquery.__init__"]
    Subquery.copy = _ORIG_SUBQUERY_METHODS["Subquery.copy"]
    del Subquery.__getstate__
    if _ORIG_SUBQUERY_METHODS["Subquery.__deepcopy__"] is None:
        del Subquery.__deepcopy__
    else:
        Subquery.__deepcopy__ = _ORIG_SUBQUERY_METHODS["Subquery.__deepcopy__"]
    if _ORIG_SUBQUERY_METHODS["Subquery.query"] is None:
        del Subquery.query
    else:
        Subquery.query = _ORIG_SUBQUERY_METHODS["Subquery.query"]
    Exists.__init__ = _ORIG_SUBQUERY_METHODS["Exists.__init__"]
    SQLCompiler.as_sql = _ORIG_SUBQUERY_METHODS["SQLCompiler.as_sql"]
    SQLCompiler.get_order_by = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_order_by"]
    SQLCompiler.get_extra_select = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_extra_select"]
    django_lookups.In.get_prep_lookup = _ORIG_SUBQUERY_METHODS["In.get_prep_lookup"]
    SQLCompiler.get_qualify_sql = _ORIG_SUBQUERY_METHODS["SQLCompiler.get_qualify_sql"]
    _ORIG_SUBQUERY_METHODS.clear()

    models.prefetch_related_objects = _ORIG_PREFETCH_FUNCS["models"]
    django_query.prefetch_related_objects = _ORIG_PREFETCH_FUNCS["query"]
    if "related_descriptors" in _ORIG_PREFETCH_FUNCS:
        from django.db.models.fields import related_descriptors as _rel_desc_mod

        _rel_desc_mod.prefetch_related_objects = _ORIG_PREFETCH_FUNCS["related_descriptors"]
    _ct_fields_mod = sys.modules.get("django.contrib.contenttypes.fields")
    if getattr(_ct_fields_mod, "prefetch_related_objects", None) is _patched_prefetch_related_objects_fn:
        _ct_fields_mod.prefetch_related_objects = _ORIG_PREFETCH_FUNCS.get(
            "contenttypes_fields", _ORIG_PREFETCH_FUNCS["query"]
        )
    _ORIG_PREFETCH_FUNCS.clear()
    for name, original in _ORIG_MODEL_METHODS.items():
        setattr(models.Model, name, original)
    _ORIG_MODEL_METHODS.clear()
    _ASYNC_QS_FALLBACKS.clear()
    _ASYNC_MODEL_FALLBACKS.clear()

    _invalidate_queryset_getitem_cache()
    for name, original in _ORIG_METHODS.items():
        setattr(QuerySet, name, original)

    for attr in _QUERYSET_CLASS_DEFAULTS:
        if hasattr(QuerySet, attr):
            delattr(QuerySet, attr)

    if _ADDED_BASE_CONN_UNIFIED_ATTR:
        if "_stochelo_is_unified_backend" in BaseDatabaseWrapper.__dict__:
            delattr(BaseDatabaseWrapper, "_stochelo_is_unified_backend")
        _ADDED_BASE_CONN_UNIFIED_ATTR = False

    _ORIG_METHODS.clear()
    if _RESTORE_PG_CURSOR is not None:
        _RESTORE_PG_CURSOR()
        _RESTORE_PG_CURSOR = None

    _INSTALLED = False
    _refresh_async_guards()
    with _CIRCUIT_LOCK:
        _RUNTIME_ENABLED = os.environ.get("STOCHELO_DISABLED") != "1"
        _refresh_fast_native_ok_locked()

    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise ExceptionGroup("Failed to restore lazy queries", failures)


def is_installed() -> bool:
    return _INSTALLED


def _retain_patch() -> object | None:
    with _PATCH_LOCK:
        if not _INSTALLED:
            return None
        token = object()
        _PATCH_USERS.add(token)
        return token


def _release_patch(token: object, error: BaseException | None = None) -> None:
    with _PATCH_LOCK:
        _PATCH_USERS.discard(token)
        if not _PATCH_USERS and _UNINSTALL_PENDING:
            try:
                uninstall()
            except Exception as cleanup_error:
                if error is None:
                    raise
                error.add_note(f"Could not restore all Stochelo queries: {cleanup_error}")


@contextmanager
def patch_django(
    *,
    accelerate_migrations: bool = True,
    accelerate_post_migrate: bool = True,
) -> Iterator[None]:
    global _UNINSTALL_PENDING
    with _PATCH_LOCK:
        if not _INSTALLED:
            install(
                accelerate_migrations=accelerate_migrations,
                accelerate_post_migrate=accelerate_post_migrate,
            )
            _UNINSTALL_PENDING = _INSTALLED
        token = _retain_patch()
    try:
        yield
    except BaseException as exc:
        if token is not None:
            _release_patch(token, exc)
        raise
    else:
        if token is not None:
            _release_patch(token)
