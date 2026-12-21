import _thread
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import getpass
import os
import threading
from typing import Any, Iterator
from weakref import WeakKeyDictionary

from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    ValuesIterable,
    ValuesListIterable,
)

from stochelo._native import (
    async_wire_close_pools,
    wire_close_connections,
    wire_exec_aggregate,
    wire_exec_count,
    wire_exec_exists,
    wire_exec_models,
    wire_exec_models_with_relations,
    wire_exec_values,
    wire_exec_values_list,
    wire_rewrite_sql,
)
from stochelo.coverage_ext import sql_uses_sqlite_custom_udf
from stochelo.schema import JoinEdge, ModelNativeSchema, can_hydrate_model_natively

COERCE_NONE = 0
COERCE_BOOL = 1
COERCE_INT = 2
COERCE_FLOAT = 3
COERCE_STR = 4
COERCE_COUNT = 5

_PRIMITIVE_VALUE_KINDS = frozenset({"int", "float", "str", "bool", "null"})
_FAST_PRIMITIVE_TAGS = frozenset({1, 2, 3, 4})
_PG_TLS_REQUIRED_MODES = frozenset({"require", "verify-ca", "verify-full"})

_DIRECT_DRIVER_ENABLED = False
_PG_DSN_CACHE: dict[tuple[str, str, str, str, str], str] = {}
_MODEL_WIRE_CACHE: WeakKeyDictionary[
    type, dict[str, tuple[bool, bytes, bool]]
] = WeakKeyDictionary()


@dataclass
class WireTelemetrySnapshot:
    direct_wire_executions: int
    direct_wire_fallbacks: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)


class _WireTelemetryStore:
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

    def snapshot(self) -> WireTelemetrySnapshot:
        with self._lock:
            return WireTelemetrySnapshot(
                direct_wire_executions=self._executions,
                direct_wire_fallbacks=self._fallbacks,
                fallback_reasons=dict(self._reasons),
            )

    def reset(self) -> None:
        with self._lock:
            self._executions = 0
            self._fallbacks = 0
            self._reasons.clear()


_WIRE_TELEMETRY = _WireTelemetryStore()


def enable_direct_driver() -> None:
    global _DIRECT_DRIVER_ENABLED
    _DIRECT_DRIVER_ENABLED = True


def disable_direct_driver() -> None:
    global _DIRECT_DRIVER_ENABLED
    _DIRECT_DRIVER_ENABLED = False


def is_direct_driver_enabled() -> bool:
    return _DIRECT_DRIVER_ENABLED


@contextmanager
def direct_driver() -> Iterator[None]:
    was_enabled = _DIRECT_DRIVER_ENABLED
    enable_direct_driver()
    try:
        yield
    finally:
        if not was_enabled:
            disable_direct_driver()


def close_direct_connections() -> None:
    wire_close_connections()
    async_wire_close_pools()


def record_external_wire_execution() -> None:
    _WIRE_TELEMETRY.record_execution()


def get_wire_telemetry() -> WireTelemetrySnapshot:
    return _WIRE_TELEMETRY.snapshot()


def reset_wire_telemetry() -> None:
    _WIRE_TELEMETRY.reset()


def rewrite_wire_sql(sql: str, vendor: str) -> tuple[str, int]:
    return wire_rewrite_sql(sql, vendor)


def evaluate_wire_route(
    *,
    direct_driver_enabled: bool,
    supported_vendor: bool,
    not_in_atomic_block: bool,
    autocommit_enabled: bool,
    not_debug_cursor: bool,
    not_queries_logged: bool,
    not_memory_sqlite: bool,
    primitive_columns_only: bool,
    no_custom_converters: bool,
    supported_params_only: bool,
) -> bool:
    return (
        direct_driver_enabled
        and supported_vendor
        and not_in_atomic_block
        and autocommit_enabled
        and not_debug_cursor
        and not_queries_logged
        and not_memory_sqlite
        and primitive_columns_only
        and no_custom_converters
        and supported_params_only
    )


def evaluate_wire_v2_route(
    *,
    direct_driver_enabled: bool,
    supported_vendor: bool,
    is_unified_rust_backend: bool,
    not_in_atomic_block: bool,
    autocommit_enabled: bool,
    not_memory_sqlite: bool,
    not_debug_cursor: bool,
    not_queries_logged: bool,
    no_execute_wrappers: bool,
    primitive_columns_only: bool,
    no_custom_converters: bool,
    supported_params_only: bool,
) -> bool:
    session_ok = is_unified_rust_backend or (
        not_in_atomic_block and autocommit_enabled and not_memory_sqlite
    )
    return (
        direct_driver_enabled
        and supported_vendor
        and session_ok
        and not_debug_cursor
        and not_queries_logged
        and no_execute_wrappers
        and primitive_columns_only
        and no_custom_converters
        and supported_params_only
    )


def _quote_pg_dsn_value(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def resolve_pg_dsn(settings_dict: dict[str, Any]) -> tuple[str | None, str | None]:
    options = settings_dict.get("OPTIONS") or {}
    if options:
        sslmode = str(options.get("sslmode") or "").lower()
        if sslmode in _PG_TLS_REQUIRED_MODES:
            return None, "pg_tls_required"
        if options.get("options") or options.get("service"):
            return None, "pg_custom_options"

    host = str(settings_dict.get("HOST") or os.environ.get("PGHOST") or "localhost")
    port = str(settings_dict.get("PORT") or os.environ.get("PGPORT") or "5432")
    dbname = str(settings_dict.get("NAME") or os.environ.get("PGDATABASE") or "")
    user = str(settings_dict.get("USER") or os.environ.get("PGUSER") or getpass.getuser())
    password = str(settings_dict.get("PASSWORD") or os.environ.get("PGPASSWORD") or "")
    if not dbname:
        return None, "missing_dbname"

    cache_key = (host, port, dbname, user, password)
    dsn = _PG_DSN_CACHE.get(cache_key)
    if dsn is None:
        parts = [
            f"host={_quote_pg_dsn_value(host)}",
            f"port={_quote_pg_dsn_value(port)}",
            f"dbname={_quote_pg_dsn_value(dbname)}",
            f"user={_quote_pg_dsn_value(user)}",
        ]
        if password:
            parts.append(f"password={_quote_pg_dsn_value(password)}")
        dsn = " ".join(parts)
        _PG_DSN_CACHE[cache_key] = dsn
    return dsn, None


def _resolve_unified_session(conn: Any) -> tuple[Any | None, str | None]:
    if conn.force_debug_cursor or conn.queries_logged:
        return None, "debug_cursor_or_queries_logged"
    if conn.execute_wrappers:
        return None, "execute_wrappers_active"
    if conn._thread_ident != _thread.get_ident():
        conn.validate_thread_sharing()
    if conn.needs_rollback:
        conn.validate_no_broken_transaction()
    if conn.connection is None:
        conn.ensure_connection()
    session = conn._stochelo_rust_session
    if session is None:
        return None, "missing_unified_session"
    return session, None


def _resolve_wire_target(conn: Any) -> tuple[str | None, str | None, str | None]:
    vendor = conn.vendor
    if vendor not in ("sqlite", "postgresql"):
        return None, None, "unsupported_vendor"

    if conn.in_atomic_block:
        return None, None, "in_atomic_block"

    if conn.connection is not None:
        if not conn.autocommit:
            return None, None, "autocommit_disabled"
    elif not conn.get_autocommit():
        return None, None, "autocommit_disabled"

    if conn.force_debug_cursor or conn.queries_logged:
        return None, None, "debug_cursor_or_queries_logged"

    if getattr(conn, "execute_wrappers", None):
        return None, None, "execute_wrappers_active"

    settings_dict = conn.settings_dict
    if vendor == "sqlite":
        raw_name = settings_dict.get("NAME")
        if not raw_name:
            return None, None, "memory_sqlite"
        path_str = os.fspath(raw_name)
        if not isinstance(path_str, str):
            return None, None, "memory_sqlite"
        if (
            path_str == ":memory:"
            or ":memory:" in path_str
            or "mode=memory" in path_str
            or path_str.startswith("file:")
        ):
            return None, None, "memory_sqlite"
        return "sqlite", path_str, None

    dsn, err = resolve_pg_dsn(settings_dict)
    if err is not None or dsn is None:
        return None, None, err
    return "postgresql", dsn, None


def _is_standard_field(field: Any) -> bool:
    return type(field).__module__.startswith("django.db.models.fields")


def _get_model_wire_meta(
    schema: ModelNativeSchema,
    conn: Any,
) -> tuple[bool, bytes, bool]:
    vendor = conn.vendor
    by_vendor = _MODEL_WIRE_CACHE.get(schema.model)
    if by_vendor is not None and vendor in by_vendor:
        return by_vendor[vendor]

    is_sqlite = vendor == "sqlite"
    coercions: list[int] = []
    eligible = True

    for spec in schema.concrete_fields:
        if spec.fast_type_tag not in _FAST_PRIMITIVE_TAGS or not _is_standard_field(spec.field):
            eligible = False
            break
        if is_sqlite and spec.is_boolean:
            coercions.append(COERCE_BOOL)
            continue
        col_expr = spec.field.get_col(schema.table)
        combined = spec.field.get_db_converters(conn) + conn.ops.get_db_converters(col_expr)
        if combined:
            eligible = False
            break
        coercions.append(COERCE_NONE)

    use_inline = eligible and not any(
        hasattr(getattr(schema.model, att, None), "__set__") for att in schema.attnames
    )
    entry = (eligible, bytes(coercions), use_inline)
    if by_vendor is None:
        by_vendor = {}
        _MODEL_WIRE_CACHE[schema.model] = by_vendor
    by_vendor[vendor] = entry
    return entry


def _map_expr_coercion(coerce_kind: str | None, value_kind: str, is_sqlite: bool) -> int | None:
    if value_kind not in _PRIMITIVE_VALUE_KINDS:
        return None
    if coerce_kind == "bool" or (is_sqlite and value_kind == "bool"):
        return COERCE_BOOL
    if coerce_kind == "int":
        return COERCE_INT
    if coerce_kind == "float":
        return COERCE_FLOAT
    if coerce_kind == "str":
        return COERCE_STR
    if coerce_kind is None:
        if not is_sqlite and value_kind == "float":
            return COERCE_FLOAT
        return COERCE_NONE
    return None


def _map_agg_coercion(coerce_kind: str, value_kind: str, is_sqlite: bool) -> int | None:
    if value_kind not in _PRIMITIVE_VALUE_KINDS:
        return None
    if coerce_kind == "count":
        return COERCE_COUNT
    if coerce_kind == "avg_float":
        return COERCE_FLOAT
    if coerce_kind == "sum_int":
        return COERCE_INT
    if coerce_kind == "sum_float":
        return COERCE_FLOAT
    if coerce_kind == "bool_sqlite":
        return COERCE_BOOL if is_sqlite else COERCE_NONE
    if coerce_kind == "none":
        return COERCE_NONE
    return None


def _resolve_wire_items_coercions(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> list[int] | None:
    is_sqlite = conn.vendor == "sqlite"
    coercions: list[int] = []

    for kind, payload in items:
        if kind == "col":
            join_key, col = payload
            target_schema = schema if join_key is None else joins_by_key[join_key].target_schema
            eligible, model_coercions, _ = _get_model_wire_meta(target_schema, conn)
            if eligible:
                spec = target_schema.fields_by_column[col]
                col_idx = target_schema.columns.index(spec.column)
                coercions.append(model_coercions[col_idx])
                continue
            spec = target_schema.fields_by_column[col]
            if spec.fast_type_tag not in _FAST_PRIMITIVE_TAGS or not _is_standard_field(spec.field):
                return None
            if is_sqlite and spec.is_boolean:
                coercions.append(COERCE_BOOL)
                continue
            col_expr = spec.field.get_col(target_schema.table)
            combined = spec.field.get_db_converters(conn) + conn.ops.get_db_converters(col_expr)
            if combined:
                return None
            coercions.append(COERCE_NONE)
        elif kind == "expr":
            _, scalar_meta = payload
            tag = _map_expr_coercion(scalar_meta.coerce_kind, scalar_meta.value_kind, is_sqlite)
            if tag is None:
                return None
            coercions.append(tag)
        elif kind == "agg":
            agg_meta = payload
            tag = _map_agg_coercion(agg_meta.coerce_kind, agg_meta.value_kind, is_sqlite)
            if tag is None:
                return None
            coercions.append(tag)
        else:
            return None

    return coercions


def try_execute_wire_select(
    qs: Any,
    conn: Any,
    schema: ModelNativeSchema,
    iterable_cls: type,
    sql_str: str,
    params: tuple[Any, ...],
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    ann_aliases: tuple[str, ...],
    rel_offsets: list[tuple[str, JoinEdge, int, int | None]],
) -> tuple[bool, Any]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None

    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if getattr(conn, "_stochelo_is_unified_backend", False):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, None
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, None

    if schema.is_mti:
        _WIRE_TELEMETRY.record_fallback("mti_model")
        return False, None

    if vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, None

    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        FlatValuesListIterable,
        ValuesListIterable,
    ):
        _WIRE_TELEMETRY.record_fallback("unsupported_iterable")
        return False, None

    if iterable_cls is ModelIterable:
        if not can_hydrate_model_natively(schema):
            _WIRE_TELEMETRY.record_fallback("custom_model_hydration")
            return False, None
        for _join_key, edge, *_rest in rel_offsets:
            if not can_hydrate_model_natively(edge.target_schema):
                _WIRE_TELEMETRY.record_fallback("custom_model_hydration")
                return False, None

    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    if deferred and deferred[0]:
        _WIRE_TELEMETRY.record_fallback("deferred_fields")
        return False, None

    if iterable_cls is ModelIterable and not ann_aliases and not rel_offsets:
        eligible, coercions_b, use_inline = _get_model_wire_meta(schema, conn)
        if not eligible:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        if unified_session is not None:
            result = unified_session.exec_models(
                sql_str,
                params,
                qs.model,
                ModelState,
                qs.db,
                schema.attnames,
                coercions_b,
                use_inline,
            )
        else:
            result = wire_exec_models(
                vendor,
                target,
                sql_str,
                params,
                qs.model,
                ModelState,
                qs.db,
                schema.attnames,
                coercions_b,
                use_inline,
            )
        if result is None:
            _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
            return False, None
        _WIRE_TELEMETRY.record_execution()
        return True, result

    coercions = _resolve_wire_items_coercions(schema, exec_items, joins_by_key, conn)
    if coercions is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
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
            for _join_key, edge, col_start, parent_rel_idx, _rel_fields in rel_offsets:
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
            if unified_session is not None:
                result = unified_session.exec_models_with_relations(
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                )
            else:
                result = wire_exec_models_with_relations(
                    vendor,
                    target,
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                )
        else:
            if unified_session is not None:
                result = unified_session.exec_models(
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    coercions_b,
                    base_use_inline,
                )
            else:
                result = wire_exec_models(
                    vendor,
                    target,
                    sql_str,
                    params,
                    qs.model,
                    ModelState,
                    qs.db,
                    base_attnames,
                    coercions_b,
                    base_use_inline,
                )
    elif iterable_cls is ValuesIterable:
        if unified_session is not None:
            result = unified_session.exec_values(
                sql_str,
                params,
                qs._native_select_keys,
                coercions_b,
            )
        else:
            result = wire_exec_values(
                vendor,
                target,
                sql_str,
                params,
                qs._native_select_keys,
                coercions_b,
            )
    elif iterable_cls is FlatValuesListIterable:
        if unified_session is not None:
            result = unified_session.exec_values_list(
                sql_str,
                params,
                coercions_b,
                True,
            )
        else:
            result = wire_exec_values_list(
                vendor,
                target,
                sql_str,
                params,
                coercions_b,
                True,
            )
    else:
        if unified_session is not None:
            result = unified_session.exec_values_list(
                sql_str,
                params,
                coercions_b,
                False,
            )
        else:
            result = wire_exec_values_list(
                vendor,
                target,
                sql_str,
                params,
                coercions_b,
                False,
            )

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, None
    _WIRE_TELEMETRY.record_execution()
    return True, result


def try_execute_wire_count(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
) -> tuple[bool, int]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, 0

    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if getattr(conn, "_stochelo_is_unified_backend", False):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, 0
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, 0

    if vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, 0

    if unified_session is not None:
        result = unified_session.exec_count(sql_str, params)
    else:
        result = wire_exec_count(vendor, target, sql_str, params)

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, 0
    _WIRE_TELEMETRY.record_execution()
    return True, int(result)


def try_execute_wire_exists(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
) -> tuple[bool, bool]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, False

    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if getattr(conn, "_stochelo_is_unified_backend", False):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, False
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, False

    if vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, False

    if unified_session is not None:
        result = unified_session.exec_exists(sql_str, params)
    else:
        result = wire_exec_exists(vendor, target, sql_str, params)

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, False
    _WIRE_TELEMETRY.record_execution()
    return True, bool(result)


def try_execute_wire_aggregate(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
    agg_metas: list[Any],
) -> tuple[bool, dict[str, Any] | None]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None

    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if getattr(conn, "_stochelo_is_unified_backend", False):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, None
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            _WIRE_TELEMETRY.record_fallback(reason or "guard_rejected")
            return False, None

    if vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, None

    is_sqlite = vendor == "sqlite"
    aliases: list[str] = []
    coercions: list[int] = []
    empty_defaults: list[Any] = []
    for meta in agg_metas:
        tag = _map_agg_coercion(meta.coerce_kind, meta.value_kind, is_sqlite)
        if tag is None:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        aliases.append(meta.alias)
        coercions.append(tag)
        empty_defaults.append(meta.empty_default)

    if unified_session is not None:
        result = unified_session.exec_aggregate(
            sql_str,
            params,
            tuple(aliases),
            bytes(coercions),
            tuple(empty_defaults),
        )
    else:
        result = wire_exec_aggregate(
            vendor,
            target,
            sql_str,
            params,
            tuple(aliases),
            bytes(coercions),
            tuple(empty_defaults),
        )
    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, None
    _WIRE_TELEMETRY.record_execution()
    return True, result


def try_execute_wire_write(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
    *,
    returning_single: bool = False,
) -> tuple[bool, tuple[int, Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or not getattr(conn, "_stochelo_is_unified_backend", False):
        return False, None
    if conn.vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, None
    session, reason = _resolve_unified_session(conn)
    if reason is not None or session is None:
        return False, None
    with conn.wrap_database_errors:
        result = session.exec_write(sql_str, params, returning_single)
    if result is None:
        return False, None
    _WIRE_TELEMETRY.record_execution()
    return True, result
