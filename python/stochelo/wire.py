import _thread
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import datetime
from decimal import Decimal
import getpass
import itertools
import os
import threading
from typing import Any, Iterator
import uuid
import weakref

from django.conf import settings
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    ValuesIterable,
    ValuesListIterable,
)
from django.utils import timezone
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo._native import (
    async_wire_close_pools,
    hydrate_models,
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
from stochelo.bridge import apply_row_converters, resolve_db_params
from stochelo.coverage_ext import sql_uses_sqlite_custom_udf
from stochelo.schema import (
    FieldSpec,
    JoinEdge,
    ModelNativeSchema,
    can_hydrate_model_natively,
)

COERCE_NONE = 0
COERCE_BOOL = 1
COERCE_INT = 2
COERCE_FLOAT = 3
COERCE_STR = 4
COERCE_COUNT = 5
COERCE_UUID = 6
COERCE_DATE = 7
COERCE_DATETIME_NAIVE = 8
COERCE_DATETIME_UTC = 9
COERCE_TIME = 10
COERCE_DECIMAL = 11
COERCE_JSON = 12
COERCE_BYTES = 13
COERCE_DURATION = 14
COERCE_JSON_KEY = 15
COERCE_ARRAY = 16
COERCE_DECIMAL_Q_BASE = 128
COERCE_DECIMAL_Q_MAX_PLACES = 30
_SQLITE_DECIMAL_MAX_DIGITS = 38

_PRIMITIVE_VALUE_KINDS = frozenset({"int", "float", "str", "bool", "null"})
_FAST_PRIMITIVE_TAGS = frozenset({1, 2, 3, 4})
_PG_TLS_REQUIRED_MODES = frozenset({"require", "verify-ca", "verify-full"})
_SQLITE_NO_TZ_KEY: tuple[str, bool, Any, str | None] = ("sqlite", False, None, None)

_DIRECT_DRIVER_ENABLED = False
_PG_DSN_CACHE: dict[tuple[str, str, str, str, str], str] = {}
_WIRE_PER_SCHEMA_CACHE_MAX = 128
_WIRE_RETURNING_CACHE_MAX = 64
_WIRE_RETURNING_MISS = object()
_SQLITE_FAST_WIRE_PARAM_TYPES = frozenset({int, str, bool, float, type(None), bytes})
_PG_FAST_WIRE_PARAM_TYPES = frozenset(
    {
        int,
        str,
        bool,
        float,
        type(None),
        bytes,
        uuid.UUID,
        datetime.date,
        datetime.time,
        datetime.timedelta,
        Decimal,
    }
)
_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_OBJ_GETATTR = object.__getattribute__


@dataclass
class WireTelemetrySnapshot:
    direct_wire_executions: int
    direct_wire_fallbacks: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)


class _WireTelemetryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exec_counter = itertools.count()
        self._exec_inc = self._exec_counter.__next__
        self._fallbacks = 0
        self._reasons: Counter[str] = Counter()

    def record_execution(self) -> None:
        self._exec_inc()

    def record_fallback(self, reason: str) -> None:
        with self._lock:
            self._fallbacks += 1
            self._reasons[reason] += 1

    def snapshot(self) -> WireTelemetrySnapshot:
        with self._lock:
            return WireTelemetrySnapshot(
                direct_wire_executions=int(repr(self._exec_counter)[6:-1]),
                direct_wire_fallbacks=self._fallbacks,
                fallback_reasons=dict(self._reasons),
            )

    def reset(self) -> None:
        global _WIRE_EXEC_INC
        with self._lock:
            self._exec_counter = itertools.count()
            self._exec_inc = self._exec_counter.__next__
            _WIRE_EXEC_INC = self._exec_inc
            self._fallbacks = 0
            self._reasons.clear()


_WIRE_TELEMETRY = _WireTelemetryStore()
_WIRE_EXEC_INC = _WIRE_TELEMETRY._exec_inc


def is_debug_or_logged(conn: Any) -> bool:
    if conn.force_debug_cursor:
        return True
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if wrapped is not _EMPTY_SETTING and type(conn).queries_logged is _BASE_QUERIES_LOGGED_PROP:
        return bool(wrapped.DEBUG)
    return bool(conn.queries_logged)


def _is_unified_conn(conn: Any) -> bool:
    try:
        return bool(conn._stochelo_is_unified_backend)
    except AttributeError:
        return False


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
    _WIRE_EXEC_INC()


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

    raw_host = settings_dict.get("HOST")
    if raw_host:
        host = os.fspath(raw_host) if isinstance(raw_host, (str, os.PathLike)) else str(raw_host)
    else:
        host = os.environ.get("PGHOST") or "localhost"
    if host.startswith("/"):
        if os.path.basename(host).startswith(".s.PGSQL."):
            host = os.path.dirname(host) or "/"
        else:
            host = host.rstrip("/") or "/"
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
    if is_debug_or_logged(conn):
        return None, "debug_cursor_or_queries_logged"
    if conn.execute_wrappers:
        return None, "execute_wrappers_active"
    if conn._thread_ident != _thread.get_ident():
        conn.validate_thread_sharing()
    if conn.connection is None:
        conn.ensure_connection()
    if conn.needs_rollback:
        conn.validate_no_broken_transaction()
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

    if is_debug_or_logged(conn):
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


def _wire_tz_cache_key(conn: Any) -> tuple[str, bool, Any, str | None]:
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
    vendor = conn.vendor
    if not use_tz:
        if vendor == "sqlite":
            return _SQLITE_NO_TZ_KEY
        tz_key = conn.timezone_name if vendor == "postgresql" else None
        return (vendor, False, tz_key, None)
    return (
        vendor,
        True,
        conn.timezone,
        timezone.get_current_timezone_name(),
    )


def _wire_datetime_coercion(conn: Any) -> int | None:
    if not settings.USE_TZ:
        if conn.vendor == "postgresql" and conn.timezone_name != "UTC":
            return None
        return COERCE_DATETIME_NAIVE
    if conn.timezone != datetime.timezone.utc:
        return None
    if timezone.get_current_timezone_name() != "UTC":
        return None
    return COERCE_DATETIME_UTC


def _resolve_wire_params(params: tuple[Any, ...] | list[Any], conn: Any) -> tuple[Any, ...] | None:
    if not params:
        return ()
    params_t = params if type(params) is tuple else tuple(params)
    vendor = conn.vendor
    if vendor == "sqlite":
        fast_types = _SQLITE_FAST_WIRE_PARAM_TYPES
        for p in params_t:
            if type(p) not in fast_types:
                break
        else:
            return params_t
    elif vendor == "postgresql":
        fast_types = _PG_FAST_WIRE_PARAM_TYPES
        for p in params_t:
            pt = type(p)
            if pt not in fast_types and not (pt is datetime.datetime and p.tzinfo is not None):
                break
        else:
            return params_t
    resolved = resolve_db_params(params_t, conn)
    if type(resolved) is not tuple:
        resolved = tuple(resolved)
    if vendor == "sqlite" and resolved:
        for p in resolved:
            if type(p) in (list, tuple):
                return None
    elif vendor == "postgresql" and resolved:
        wrapped = _OBJ_GETATTR(settings, "_wrapped")
        use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
        check_naive = (not use_tz and conn.timezone_name != "UTC") or use_tz
        if check_naive:
            for p in resolved:
                pt = type(p)
                if pt is datetime.datetime and p.tzinfo is None:
                    return None
                if pt is list or pt is tuple:
                    for el in p:
                        if type(el) is datetime.datetime and el.tzinfo is None:
                            return None
    return resolved


def _field_wire_coercion(spec: FieldSpec, table: str, conn: Any) -> int | None:
    field = spec.field
    is_sqlite = conn.vendor == "sqlite"
    if spec.is_pg_array:
        if is_sqlite:
            return None
        col_expr = field.get_col(table)
        if field.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_ARRAY
    if not _is_standard_field(field):
        return None
    target = field.target_field if spec.is_foreign_key else field
    if not _is_standard_field(target):
        return None

    if spec.is_boolean:
        if field.get_db_converters(conn):
            return None
        return COERCE_BOOL if is_sqlite else COERCE_NONE

    if spec.fast_type_tag in _FAST_PRIMITIVE_TAGS or spec.is_file or spec.is_ip:
        col_expr = field.get_col(table)
        if field.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_NONE

    if spec.is_duration:
        col_expr = field.get_col(table)
        if conn.ops.get_db_converters(col_expr):
            return None
        field_convs = field.get_db_converters(conn)
        if is_sqlite:
            if (
                len(field_convs) != 1
                or field_convs[0] != conn.ops.convert_durationfield_value
                or type(conn.ops).convert_durationfield_value
                is not BaseDatabaseOperations.convert_durationfield_value
            ):
                return None
        elif field_convs:
            return None
        return COERCE_DURATION

    if spec.is_uuid:
        if field.get_db_converters(conn):
            return None
        return COERCE_UUID

    if spec.is_datetime:
        if field.get_db_converters(conn):
            return None
        return _wire_datetime_coercion(conn)

    if spec.is_date:
        if field.get_db_converters(conn):
            return None
        return COERCE_DATE

    if spec.is_time:
        if field.get_db_converters(conn):
            return None
        return COERCE_TIME

    if spec.is_decimal:
        if field.get_db_converters(conn):
            return None
        if not is_sqlite:
            return COERCE_DECIMAL
        dp = getattr(target, "decimal_places", None)
        md = getattr(target, "max_digits", None)
        if (
            isinstance(dp, int)
            and 0 <= dp <= COERCE_DECIMAL_Q_MAX_PLACES
            and isinstance(md, int)
            and 0 < md <= _SQLITE_DECIMAL_MAX_DIGITS
        ):
            return COERCE_DECIMAL_Q_BASE + dp
        return None

    if spec.is_json:
        if type(target) is not models.JSONField or getattr(target, "decoder", None) is not None:
            return None
        if spec.is_foreign_key and field.get_db_converters(conn):
            return None
        col_expr = field.get_col(table)
        if conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_JSON

    if isinstance(target, models.BinaryField):
        col_expr = field.get_col(table)
        if field.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_BYTES

    return None


def _field_hybrid_wire_coercion(
    spec: FieldSpec,
    table: str,
    conn: Any,
) -> tuple[int, tuple[Any, list[Any]] | None] | None:
    direct_tag = _field_wire_coercion(spec, table, conn)
    if direct_tag is not None:
        return direct_tag, None

    field = spec.field
    target = field.target_field if spec.is_foreign_key else field
    is_sqlite = conn.vendor == "sqlite"
    if _is_standard_field(field) and _is_standard_field(target):
        if is_sqlite and isinstance(target, models.DecimalField):
            dp = getattr(target, "decimal_places", None)
            md = getattr(target, "max_digits", None)
            if isinstance(dp, int) and dp >= 0 and isinstance(md, int) and md > 0:
                col_expr = field.get_col(table)
                combined = conn.ops.get_db_converters(col_expr) + field.get_db_converters(conn)
                return COERCE_NONE, ((col_expr, combined) if combined else None)
        return None

    col_expr = field.get_col(table)
    field_convs = field.get_db_converters(conn)
    ops_convs = conn.ops.get_db_converters(col_expr)

    if isinstance(target, models.DateTimeField):
        dt_tag = _wire_datetime_coercion(conn)
        if dt_tag is None:
            return None
        return dt_tag, ((col_expr, field_convs) if field_convs else None)

    if isinstance(target, models.DateField):
        return COERCE_DATE, ((col_expr, field_convs) if field_convs else None)

    if isinstance(target, models.TimeField):
        return COERCE_TIME, ((col_expr, field_convs) if field_convs else None)

    if isinstance(target, models.UUIDField):
        return COERCE_UUID, ((col_expr, field_convs) if field_convs else None)

    if isinstance(target, models.DecimalField):
        if not is_sqlite:
            return COERCE_DECIMAL, ((col_expr, field_convs) if field_convs else None)
        dp = getattr(target, "decimal_places", None)
        md = getattr(target, "max_digits", None)
        if (
            isinstance(dp, int)
            and 0 <= dp <= COERCE_DECIMAL_Q_MAX_PLACES
            and isinstance(md, int)
            and 0 < md <= _SQLITE_DECIMAL_MAX_DIGITS
        ):
            return COERCE_DECIMAL_Q_BASE + dp, ((col_expr, field_convs) if field_convs else None)
        if isinstance(dp, int) and dp >= 0 and isinstance(md, int) and md > 0:
            combined = ops_convs + field_convs
            return COERCE_NONE, ((col_expr, combined) if combined else None)
        return None

    if isinstance(target, models.BooleanField):
        bool_tag = COERCE_BOOL if is_sqlite else COERCE_NONE
        return bool_tag, ((col_expr, field_convs) if field_convs else None)

    if isinstance(target, models.BinaryField):
        combined = ops_convs + field_convs
        return COERCE_BYTES, ((col_expr, combined) if combined else None)

    if isinstance(target, models.JSONField):
        if getattr(target, "decoder", None) is not None:
            return None
        if not is_sqlite:
            if (
                not spec.is_foreign_key
                and type(target).from_db_value is models.JSONField.from_db_value
                and not ops_convs
            ):
                return COERCE_JSON, None
            return None
        combined = ops_convs + field_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.DurationField):
        combined = ops_convs + field_convs
        if is_sqlite:
            return COERCE_NONE, ((col_expr, combined) if combined else None)
        return COERCE_DURATION, ((col_expr, combined) if combined else None)

    combined = ops_convs + field_convs
    return COERCE_NONE, ((col_expr, combined) if combined else None)


def _get_model_wire_meta_hybrid(
    schema: ModelNativeSchema,
    conn: Any,
) -> tuple[bool, bytes, bool, tuple[tuple[int, Any, list[Any]], ...]]:
    cache = schema._wire_meta_hybrid_cache
    if schema.has_tz_sensitive_field:
        cache_key: Any = (conn.alias, type(conn.ops), *_wire_tz_cache_key(conn))
    else:
        cache_key = (conn.alias, conn.vendor, type(conn.ops))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    coercions: list[int] = []
    converters: list[tuple[int, Any, list[Any]]] = []
    eligible = True

    for idx, spec in enumerate(schema.concrete_fields):
        res = _field_hybrid_wire_coercion(spec, schema.table, conn)
        if res is None:
            eligible = False
            break
        tag, conv_entry = res
        coercions.append(tag)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            converters.append((idx, col_expr, combined))

    use_inline = (
        eligible
        and not converters
        and not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in schema.attnames
        )
    )
    entry = (eligible, bytes(coercions), use_inline, tuple(converters))
    cache[cache_key] = entry
    return entry


def _get_model_wire_meta(
    schema: ModelNativeSchema,
    conn: Any,
) -> tuple[bool, bytes, bool]:
    cache = schema._wire_meta_cache
    if schema.has_tz_sensitive_field:
        cache_key: Any = (type(conn.ops), *_wire_tz_cache_key(conn))
    else:
        cache_key = (conn.vendor, type(conn.ops))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    coercions: list[int] = []
    eligible = True

    for spec in schema.concrete_fields:
        tag = _field_wire_coercion(spec, schema.table, conn)
        if tag is None:
            eligible = False
            break
        coercions.append(tag)

    use_inline = eligible and not any(
        hasattr(getattr(schema.model, att, None), "__set__") for att in schema.attnames
    )
    entry = (eligible, bytes(coercions), use_inline)
    cache[cache_key] = entry
    return entry


def _map_expr_coercion(coerce_kind: str | None, value_kind: str, conn: Any) -> int | None:
    is_sqlite = conn.vendor == "sqlite"
    if coerce_kind == "bool_cast":
        return None if is_sqlite else COERCE_NONE
    if coerce_kind == "bool" or (is_sqlite and value_kind == "bool"):
        return COERCE_BOOL
    if coerce_kind == "int":
        return COERCE_INT
    if coerce_kind == "float":
        return COERCE_FLOAT
    if coerce_kind == "str":
        return COERCE_STR
    if coerce_kind == "decimal" or (coerce_kind is None and value_kind == "decimal"):
        return COERCE_DECIMAL
    if coerce_kind == "date" or (coerce_kind is None and value_kind == "date"):
        return COERCE_DATE
    if coerce_kind == "datetime" or (coerce_kind is None and value_kind == "datetime"):
        return _wire_datetime_coercion(conn)
    if coerce_kind == "time" or (coerce_kind is None and value_kind == "time"):
        return COERCE_TIME
    if coerce_kind == "uuid" or (coerce_kind is None and value_kind == "uuid"):
        return COERCE_UUID
    if coerce_kind == "duration" or (coerce_kind is None and value_kind == "duration"):
        return COERCE_DURATION
    if coerce_kind == "json":
        return COERCE_JSON
    if coerce_kind == "json_key" or (coerce_kind is None and value_kind == "json"):
        return COERCE_JSON_KEY
    if coerce_kind is None:
        if value_kind not in _PRIMITIVE_VALUE_KINDS:
            return None
        if not is_sqlite and value_kind == "float":
            return COERCE_FLOAT
        return COERCE_NONE
    return None


def _map_agg_coercion(coerce_kind: str, value_kind: str, conn: Any) -> int | None:
    is_sqlite = conn.vendor == "sqlite"
    if coerce_kind == "count":
        return COERCE_COUNT
    if coerce_kind in ("avg_float", "sum_float", "float"):
        return COERCE_FLOAT
    if coerce_kind in ("sum_int", "int"):
        return COERCE_INT
    if coerce_kind == "str":
        return COERCE_STR
    if coerce_kind == "bool":
        return COERCE_BOOL
    if coerce_kind == "bool_cast":
        return None if is_sqlite else COERCE_NONE
    if coerce_kind == "bool_sqlite":
        return COERCE_BOOL if is_sqlite else COERCE_NONE
    if coerce_kind == "decimal":
        return COERCE_DECIMAL
    if coerce_kind == "date":
        return COERCE_DATE
    if coerce_kind == "datetime":
        return _wire_datetime_coercion(conn)
    if coerce_kind == "time":
        return COERCE_TIME
    if coerce_kind == "uuid":
        return COERCE_UUID
    if coerce_kind == "duration":
        return COERCE_DURATION
    if coerce_kind == "json":
        return COERCE_JSON
    if coerce_kind == "json_key":
        return COERCE_JSON_KEY
    if coerce_kind == "none":
        if value_kind not in _PRIMITIVE_VALUE_KINDS:
            return None
        return COERCE_NONE
    return None


def _resolve_wire_col_coercion(
    schema: ModelNativeSchema,
    join_key: str | None,
    col: str,
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> int | None:
    if join_key is None:
        target_schema = schema
    else:
        edge = joins_by_key.get(join_key)
        if edge is None:
            return None
        target_schema = edge.target_schema
    spec = target_schema.local_fields_by_column.get(col)
    if spec is None:
        return None
    if not target_schema.is_mti:
        eligible, model_coercions, _ = _get_model_wire_meta(target_schema, conn)
        if eligible:
            col_idx = target_schema.col_index_by_column[spec.column]
            return model_coercions[col_idx]
    return _field_wire_coercion(spec, target_schema.table, conn)


def _resolve_wire_col_coercion_hybrid(
    schema: ModelNativeSchema,
    join_key: str | None,
    col: str,
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> tuple[int, tuple[Any, list[Any]] | None] | None:
    if join_key is None:
        target_schema = schema
    else:
        edge = joins_by_key.get(join_key)
        if edge is None:
            return None
        target_schema = edge.target_schema
    spec = target_schema.local_fields_by_column.get(col)
    if spec is None:
        return None
    if not target_schema.is_mti:
        eligible, model_coercions, _ = _get_model_wire_meta(target_schema, conn)
        if eligible:
            col_idx = target_schema.col_index_by_column[spec.column]
            return model_coercions[col_idx], None
    return _field_hybrid_wire_coercion(spec, target_schema.table, conn)


def _resolve_wire_items_coercions(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> list[int] | None:
    coercions: list[int] = []

    for kind, payload in items:
        if kind == "col":
            join_key, col = payload
            tag = _resolve_wire_col_coercion(schema, join_key, col, joins_by_key, conn)
            if tag is None:
                return None
            coercions.append(tag)
        elif kind == "expr":
            _, scalar_meta = payload
            if scalar_meta.coerce_kind is None and scalar_meta.col_ref is not None:
                join_key, col = scalar_meta.col_ref
                tag = _resolve_wire_col_coercion(schema, join_key, col, joins_by_key, conn)
            else:
                tag = _map_expr_coercion(scalar_meta.coerce_kind, scalar_meta.value_kind, conn)
            if tag is None:
                return None
            coercions.append(tag)
        elif kind == "agg":
            agg_meta = payload
            tag = _map_agg_coercion(agg_meta.coerce_kind, agg_meta.value_kind, conn)
            if tag is None:
                return None
            coercions.append(tag)
        else:
            return None

    return coercions


def _resolve_wire_items_coercions_hybrid(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> tuple[list[int], list[tuple[int, Any, list[Any]]]] | None:
    coercions: list[int] = []
    converters: list[tuple[int, Any, list[Any]]] = []

    for idx, (kind, payload) in enumerate(items):
        if kind == "col":
            join_key, col = payload
            res = _resolve_wire_col_coercion_hybrid(schema, join_key, col, joins_by_key, conn)
            if res is None:
                return None
            tag, conv_entry = res
            coercions.append(tag)
            if conv_entry is not None:
                col_expr, combined = conv_entry
                converters.append((idx, col_expr, combined))
        elif kind == "expr":
            _, scalar_meta = payload
            if scalar_meta.coerce_kind is None and scalar_meta.col_ref is not None:
                join_key, col = scalar_meta.col_ref
                res = _resolve_wire_col_coercion_hybrid(schema, join_key, col, joins_by_key, conn)
                if res is None:
                    return None
                tag, conv_entry = res
                coercions.append(tag)
                if conv_entry is not None:
                    col_expr, combined = conv_entry
                    converters.append((idx, col_expr, combined))
            else:
                tag = _map_expr_coercion(scalar_meta.coerce_kind, scalar_meta.value_kind, conn)
                if tag is None:
                    return None
                coercions.append(tag)
        elif kind == "agg":
            agg_meta = payload
            tag = _map_agg_coercion(agg_meta.coerce_kind, agg_meta.value_kind, conn)
            if tag is None:
                return None
            coercions.append(tag)
        else:
            return None

    return coercions, converters


def _hydrate_wire_rows_from_db(
    model: type,
    db_alias: str,
    base_field_attnames: tuple[str, ...],
    ann_aliases: tuple[str, ...],
    rel_meta: list[tuple[str, type, tuple[str, ...], int, int, int, str | None, int | None]],
    rows: list[tuple[Any, ...]],
) -> list[Any]:
    base_field_count = len(base_field_attnames)
    out: list[Any] = []
    for row in rows:
        obj = model.from_db(db_alias, base_field_attnames, row[:base_field_count])
        if ann_aliases:
            for idx, alias in enumerate(ann_aliases):
                setattr(obj, alias, row[base_field_count + idx])
        if rel_meta:
            base_fc = obj._state.fields_cache
            hydrated_rels: list[Any] = []
            for (
                cache_name,
                rel_model,
                t_attnames,
                col_start,
                t_len,
                pk_col_offset,
                reverse_cache_name,
                parent_rel_idx,
            ) in rel_meta:
                if parent_rel_idx is None:
                    parent_obj = obj
                    parent_fc = base_fc
                else:
                    parent_obj = hydrated_rels[parent_rel_idx]
                    if parent_obj is None:
                        hydrated_rels.append(None)
                        continue
                    parent_fc = parent_obj._state.fields_cache
                if row[pk_col_offset] is None:
                    parent_fc[cache_name] = None
                    hydrated_rels.append(None)
                    continue
                rel_obj = rel_model.from_db(
                    db_alias, t_attnames, row[col_start : col_start + t_len]
                )
                parent_fc[cache_name] = rel_obj
                if reverse_cache_name is not None:
                    rel_obj._state.fields_cache[reverse_cache_name] = parent_obj
                hydrated_rels.append(rel_obj)
        out.append(obj)
    return out


def _get_select_related_wire_meta(
    schema: ModelNativeSchema,
    rel_offsets: list[tuple[Any, ...]],
    conn: Any,
) -> tuple[
    bool,
    bytes,
    bytes,
    bool,
    tuple[tuple[str, tuple[str, ...], bytes, int, int, str | None, int | None, bool], ...],
    tuple[tuple[int, Any, list[Any]], ...],
] | None:
    any_tz = schema.has_tz_sensitive_field
    rel_key_parts: list[Any] = []
    for entry in rel_offsets:
        edge = entry[1]
        target_schema = edge.target_schema
        if target_schema.is_mti:
            return None
        if len(entry) >= 5 and entry[4] is not None and entry[4] is not target_schema.concrete_fields:
            return None
        if target_schema.has_tz_sensitive_field:
            any_tz = True
        rel_key_parts.append(
            (entry[0], id(target_schema), entry[2], entry[3], edge.cache_name, edge.reverse_cache_name)
        )
    rel_cache_key = tuple(rel_key_parts)
    if any_tz:
        conn_cache_key: Any = (conn.alias, type(conn.ops), *_wire_tz_cache_key(conn))
    else:
        conn_cache_key = (conn.alias, conn.vendor, type(conn.ops))

    sdict = schema.__dict__
    sr_cache = sdict.get("_wire_sr_cache")
    if sr_cache is None:
        sr_cache = {}
        sdict["_wire_sr_cache"] = sr_cache

    full_key = (rel_cache_key, conn_cache_key)
    cached = sr_cache.get(full_key)
    if cached is not None:
        target_wrefs = cached[0]
        if len(target_wrefs) == len(rel_offsets):
            refs_valid = True
            for i, w in enumerate(target_wrefs):
                if w() is not rel_offsets[i][1].target_schema:
                    refs_valid = False
                    break
            if refs_valid:
                return cached[1]
        del sr_cache[full_key]

    base_eligible, base_coercions_b, base_use_inline, base_converters = _get_model_wire_meta_hybrid(
        schema, conn
    )
    if not base_eligible:
        result_entry = (False, b"", b"", False, (), ())
        target_wrefs = tuple(weakref.ref(entry[1].target_schema) for entry in rel_offsets)
        if len(sr_cache) >= _WIRE_PER_SCHEMA_CACHE_MAX:
            sr_cache.clear()
        sr_cache[full_key] = (target_wrefs, result_entry)
        return result_entry

    coercion_chunks: list[bytes] = [base_coercions_b]
    all_converters: list[tuple[int, Any, list[Any]]] = list(base_converters)
    rel_templates: list[
        tuple[str, tuple[str, ...], bytes, int, int, str | None, int | None, bool]
    ] = []
    target_wrefs_list: list[weakref.ref[ModelNativeSchema]] = []

    for entry in rel_offsets:
        edge = entry[1]
        col_start = entry[2]
        parent_rel_idx = entry[3]
        target_schema = edge.target_schema
        target_wrefs_list.append(weakref.ref(target_schema))
        t_eligible, t_coercions_b, t_use_inline, t_converters = _get_model_wire_meta_hybrid(
            target_schema, conn
        )
        if not t_eligible:
            result_entry = (False, b"", b"", False, (), ())
            target_wrefs = tuple(weakref.ref(e[1].target_schema) for e in rel_offsets)
            if len(sr_cache) >= _WIRE_PER_SCHEMA_CACHE_MAX:
                sr_cache.clear()
            sr_cache[full_key] = (target_wrefs, result_entry)
            return result_entry
        coercion_chunks.append(t_coercions_b)
        if t_converters:
            for c_idx, col_expr, convs in t_converters:
                all_converters.append((col_start + c_idx, col_expr, convs))
        rel_templates.append(
            (
                edge.cache_name,
                target_schema.attnames,
                t_coercions_b,
                col_start,
                col_start + target_schema.pk_index,
                edge.reverse_cache_name,
                parent_rel_idx,
                t_use_inline,
            )
        )

    result_entry = (
        True,
        b"".join(coercion_chunks),
        base_coercions_b,
        base_use_inline,
        tuple(rel_templates),
        tuple(all_converters),
    )
    if len(sr_cache) >= _WIRE_PER_SCHEMA_CACHE_MAX:
        sr_cache.clear()
    sr_cache[full_key] = (tuple(target_wrefs_list), result_entry)
    return result_entry


def _get_base_cols_wire_coercions_hybrid(
    schema: ModelNativeSchema,
    exec_items: tuple[tuple[str, Any], ...],
    conn: Any,
) -> tuple[bool, bytes, tuple[tuple[int, Any, list[Any]], ...]] | None:
    if not exec_items or any(k != "col" or p[0] is not None for k, p in exec_items):
        return None
    if schema.has_tz_sensitive_field:
        conn_key: Any = (conn.alias, type(conn.ops), *_wire_tz_cache_key(conn))
    else:
        conn_key = (conn.alias, conn.vendor, type(conn.ops))
    sdict = schema.__dict__
    vals_cache = sdict.get("_wire_vals_cache")
    if vals_cache is None:
        vals_cache = {}
        sdict["_wire_vals_cache"] = vals_cache
    full_key = (exec_items, conn_key)
    cached = vals_cache.get(full_key)
    if cached is not None:
        return cached

    res = _resolve_wire_items_coercions_hybrid(schema, exec_items, {}, conn)
    if res is None:
        entry = (False, b"", ())
    else:
        coercions, custom_converters = res
        entry = (True, bytes(coercions), tuple(custom_converters))
    if len(vals_cache) >= _WIRE_PER_SCHEMA_CACHE_MAX:
        vals_cache.clear()
    vals_cache[full_key] = entry
    return entry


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
    rel_offsets: list[tuple[Any, ...]],
    *,
    can_hydrate_natively: bool | None = None,
    is_deferred_active: bool | None = None,
    db_alias: str | None = None,
) -> tuple[bool, Any]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None

    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if _is_unified_conn(conn):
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

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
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

    if is_deferred_active is None:
        deferred = getattr(qs, "_native_deferred", None)
        is_deferred_active = bool(deferred and deferred[0])
    if is_deferred_active and iterable_cls is ModelIterable and not exec_items:
        _WIRE_TELEMETRY.record_fallback("deferred_fields")
        return False, None

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

    if db_alias is None:
        db_alias = conn.alias if hasattr(conn, "alias") else qs.db

    if (
        iterable_cls is ModelIterable
        and not ann_aliases
        and not rel_offsets
        and not is_deferred_active
        and not exec_items
    ):
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn
        )
        if not eligible:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        can_native = (
            can_hydrate_model_natively(schema)
            if can_hydrate_natively is None
            else can_hydrate_natively
        )
        if custom_converters:
            if unified_session is not None:
                rows = unified_session.exec_values_list(
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            else:
                rows = wire_exec_values_list(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            if rows is None:
                _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                return False, None
            rows = apply_row_converters(rows, list(custom_converters), conn)
            if can_native:
                result = hydrate_models(
                    qs.model,
                    ModelState,
                    db_alias,
                    schema.attnames,
                    [False] * len(schema.attnames),
                    rows,
                )
            else:
                result = _hydrate_wire_rows_from_db(
                    qs.model, db_alias, schema.attnames, (), [], rows
                )
        elif can_native:
            if unified_session is not None:
                result = unified_session.exec_models(
                    sql_str,
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
                    schema.attnames,
                    coercions_b,
                    use_inline,
                )
            else:
                result = wire_exec_models(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
                    schema.attnames,
                    coercions_b,
                    use_inline,
                )
        else:
            if unified_session is not None:
                rows = unified_session.exec_values_list(
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            else:
                rows = wire_exec_values_list(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            result = (
                _hydrate_wire_rows_from_db(qs.model, db_alias, schema.attnames, (), [], rows)
                if rows is not None
                else None
            )
        if result is None:
            _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
            return False, None
        _WIRE_EXEC_INC()
        return True, result

    if (
        iterable_cls is ModelIterable
        and rel_offsets
        and not ann_aliases
        and not is_deferred_active
    ):
        sr_meta = _get_select_related_wire_meta(schema, rel_offsets, conn)
        if sr_meta is not None:
            (
                sr_eligible,
                all_coercions_b,
                base_coercions_b,
                base_use_inline,
                rel_templates,
                sr_converters,
            ) = sr_meta
            if not sr_eligible:
                _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return False, None
            if can_hydrate_natively is not None:
                all_native_hydrate = can_hydrate_natively
            else:
                all_native_hydrate = can_hydrate_model_natively(schema) and all(
                    can_hydrate_model_natively(entry[1].target_schema) for entry in rel_offsets
                )
            if not sr_converters and all_native_hydrate:
                rel_payload = [
                    (
                        cache_name,
                        rel_offsets[idx][1].target_schema.model,
                        t_attnames,
                        t_coercions_b,
                        col_start,
                        pk_col_offset,
                        reverse_cache_name,
                        parent_rel_idx,
                        t_use_inline,
                    )
                    for idx, (
                        cache_name,
                        t_attnames,
                        t_coercions_b,
                        col_start,
                        pk_col_offset,
                        reverse_cache_name,
                        parent_rel_idx,
                        t_use_inline,
                    ) in enumerate(rel_templates)
                ]
                if unified_session is not None:
                    result = unified_session.exec_models_with_relations(
                        sql_str,
                        resolved_params,
                        qs.model,
                        ModelState,
                        db_alias,
                        schema.attnames,
                        base_coercions_b,
                        base_use_inline,
                        rel_payload,
                    )
                else:
                    result = wire_exec_models_with_relations(
                        vendor,
                        target,
                        sql_str,
                        resolved_params,
                        qs.model,
                        ModelState,
                        db_alias,
                        schema.attnames,
                        base_coercions_b,
                        base_use_inline,
                        rel_payload,
                    )
                if result is None:
                    _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                    return False, None
                _WIRE_EXEC_INC()
                return True, result
            if unified_session is not None:
                rows = unified_session.exec_values_list(
                    sql_str,
                    resolved_params,
                    all_coercions_b,
                    False,
                )
            else:
                rows = wire_exec_values_list(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    all_coercions_b,
                    False,
                )
            if rows is None:
                _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                return False, None
            if sr_converters:
                rows = apply_row_converters(rows, list(sr_converters), conn)
            rel_meta = [
                (
                    cache_name,
                    rel_offsets[idx][1].target_schema.model,
                    t_attnames,
                    col_start,
                    len(t_attnames),
                    pk_col_offset,
                    reverse_cache_name,
                    parent_rel_idx,
                )
                for idx, (
                    cache_name,
                    t_attnames,
                    _t_cb,
                    col_start,
                    pk_col_offset,
                    reverse_cache_name,
                    parent_rel_idx,
                    _t_inl,
                ) in enumerate(rel_templates)
            ]
            result = _hydrate_wire_rows_from_db(
                qs.model, db_alias, schema.attnames, (), rel_meta, rows
            )
            _WIRE_EXEC_INC()
            return True, result

    cached_vals = (
        _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if iterable_cls is not ModelIterable and not joins_by_key
        else None
    )
    if cached_vals is not None:
        v_eligible, coercions_b, v_convs = cached_vals
        if not v_eligible:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        custom_converters = list(v_convs) if v_convs else []
    else:
        hybrid_resolved = _resolve_wire_items_coercions_hybrid(
            schema, exec_items, joins_by_key, conn
        )
        if hybrid_resolved is None:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        coercions, custom_converters = hybrid_resolved
        coercions_b = bytes(coercions)
    if custom_converters:
        if iterable_cls is ModelIterable:
            base_total_len = rel_offsets[0][2] if rel_offsets else len(exec_items)
            base_field_count = base_total_len - len(ann_aliases)
            if base_field_count < 0:
                _WIRE_TELEMETRY.record_fallback("deferred_fields")
                return False, None
            if not is_deferred_active and base_field_count == len(schema.attnames):
                base_field_attnames = schema.attnames
            else:
                projected_atts: list[str] = []
                for item_kind, item_payload in exec_items[:base_field_count]:
                    if item_kind != "col":
                        _WIRE_TELEMETRY.record_fallback("deferred_fields")
                        return False, None
                    item_jk, item_col = item_payload
                    if item_jk is not None or item_col not in schema.fields_by_column:
                        _WIRE_TELEMETRY.record_fallback("deferred_fields")
                        return False, None
                    projected_atts.append(schema.fields_by_column[item_col].attname)
                base_field_attnames = tuple(projected_atts)

        if unified_session is not None:
            rows = unified_session.exec_values_list(
                sql_str,
                resolved_params,
                coercions_b,
                False,
            )
        else:
            rows = wire_exec_values_list(
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
            )
        if rows is None:
            _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
            return False, None
        rows = apply_row_converters(rows, custom_converters, conn)

        if iterable_cls is ModelIterable:
            can_native_base = (
                can_hydrate_model_natively(schema)
                if can_hydrate_natively is None
                else can_hydrate_natively
            )
            if not rel_offsets and not ann_aliases and can_native_base:
                result = hydrate_models(
                    qs.model,
                    ModelState,
                    db_alias,
                    base_field_attnames,
                    [False] * len(base_field_attnames),
                    rows,
                )
            else:
                rel_meta = []
                for entry in rel_offsets:
                    edge = entry[1]
                    col_start = entry[2]
                    parent_rel_idx = entry[3]
                    target_schema = edge.target_schema
                    t_specs = entry[4] if len(entry) >= 5 and entry[4] is not None else None
                    if t_specs is not None:
                        t_attnames = tuple(s.attname for s in t_specs)
                        t_len = len(t_specs)
                        t_pk_idx = next(
                            i
                            for i, s in enumerate(t_specs)
                            if s.attname == target_schema.pk_spec.attname
                        )
                    else:
                        t_attnames = target_schema.attnames
                        t_len = len(target_schema.columns)
                        t_pk_idx = target_schema.pk_index
                    rel_meta.append(
                        (
                            edge.cache_name,
                            target_schema.model,
                            t_attnames,
                            col_start,
                            t_len,
                            col_start + t_pk_idx,
                            edge.reverse_cache_name,
                            parent_rel_idx,
                        )
                    )
                result = _hydrate_wire_rows_from_db(
                    qs.model, db_alias, base_field_attnames, ann_aliases, rel_meta, rows
                )
        elif iterable_cls is ValuesIterable:
            keys = qs._native_select_keys
            result = [dict(zip(keys, row)) for row in rows]
        elif iterable_cls is FlatValuesListIterable:
            result = [row[0] for row in rows]
        else:
            result = rows
        _WIRE_EXEC_INC()
        return True, result

    if iterable_cls is ModelIterable:
        base_total_len = rel_offsets[0][2] if rel_offsets else len(exec_items)
        base_field_count = base_total_len - len(ann_aliases)
        if base_field_count < 0:
            _WIRE_TELEMETRY.record_fallback("deferred_fields")
            return False, None
        if not is_deferred_active and base_field_count == len(schema.attnames):
            base_field_attnames = schema.attnames
        else:
            projected_atts: list[str] = []
            for item_kind, item_payload in exec_items[:base_field_count]:
                if item_kind != "col":
                    _WIRE_TELEMETRY.record_fallback("deferred_fields")
                    return False, None
                item_jk, item_col = item_payload
                if item_jk is not None or item_col not in schema.fields_by_column:
                    _WIRE_TELEMETRY.record_fallback("deferred_fields")
                    return False, None
                projected_atts.append(schema.fields_by_column[item_col].attname)
            base_field_attnames = tuple(projected_atts)

        base_attnames = (
            base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
        )

        if can_hydrate_natively is not None:
            all_native_hydrate = can_hydrate_natively
        else:
            all_native_hydrate = can_hydrate_model_natively(schema) and all(
                can_hydrate_model_natively(entry[1].target_schema) for entry in rel_offsets
            )

        if not all_native_hydrate:
            if unified_session is not None:
                rows = unified_session.exec_values_list(
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            else:
                rows = wire_exec_values_list(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                )
            if rows is None:
                _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                return False, None
            rel_meta = []
            for entry in rel_offsets:
                edge = entry[1]
                col_start = entry[2]
                parent_rel_idx = entry[3]
                target_schema = edge.target_schema
                t_specs = entry[4] if len(entry) >= 5 and entry[4] is not None else None
                if t_specs is not None:
                    t_attnames = tuple(s.attname for s in t_specs)
                    t_len = len(t_specs)
                    t_pk_idx = next(
                        i
                        for i, s in enumerate(t_specs)
                        if s.attname == target_schema.pk_spec.attname
                    )
                else:
                    t_attnames = target_schema.attnames
                    t_len = len(target_schema.columns)
                    t_pk_idx = target_schema.pk_index
                rel_meta.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        t_attnames,
                        col_start,
                        t_len,
                        col_start + t_pk_idx,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
            result = _hydrate_wire_rows_from_db(
                qs.model, db_alias, base_field_attnames, ann_aliases, rel_meta, rows
            )
            _WIRE_EXEC_INC()
            return True, result

        base_use_inline = not any(
            hasattr(getattr(qs.model, att, None), "__set__") for att in base_attnames
        )
        if rel_offsets:
            base_len = len(base_attnames)
            base_coercions_b = coercions_b[:base_len]
            rel_payload = []
            for entry in rel_offsets:
                edge = entry[1]
                col_start = entry[2]
                parent_rel_idx = entry[3]
                target_schema = edge.target_schema
                t_specs = entry[4] if len(entry) >= 5 and entry[4] is not None else None
                if t_specs is not None:
                    t_attnames = tuple(s.attname for s in t_specs)
                    t_len = len(t_specs)
                    t_pk_idx = next(
                        i
                        for i, s in enumerate(t_specs)
                        if s.attname == target_schema.pk_spec.attname
                    )
                else:
                    t_attnames = target_schema.attnames
                    t_len = len(target_schema.columns)
                    t_pk_idx = target_schema.pk_index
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
            if unified_session is not None:
                result = unified_session.exec_models_with_relations(
                    sql_str,
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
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
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_coercions_b,
                    base_use_inline,
                    rel_payload,
                )
        else:
            if unified_session is not None:
                result = unified_session.exec_models(
                    sql_str,
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
                    base_attnames,
                    coercions_b,
                    base_use_inline,
                )
            else:
                result = wire_exec_models(
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    qs.model,
                    ModelState,
                    db_alias,
                    base_attnames,
                    coercions_b,
                    base_use_inline,
                )
    elif iterable_cls is ValuesIterable:
        if unified_session is not None:
            result = unified_session.exec_values(
                sql_str,
                resolved_params,
                qs._native_select_keys,
                coercions_b,
            )
        else:
            result = wire_exec_values(
                vendor,
                target,
                sql_str,
                resolved_params,
                qs._native_select_keys,
                coercions_b,
            )
    elif iterable_cls is FlatValuesListIterable:
        if unified_session is not None:
            result = unified_session.exec_values_list(
                sql_str,
                resolved_params,
                coercions_b,
                True,
            )
        else:
            result = wire_exec_values_list(
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                True,
            )
    else:
        if unified_session is not None:
            result = unified_session.exec_values_list(
                sql_str,
                resolved_params,
                coercions_b,
                False,
            )
        else:
            result = wire_exec_values_list(
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
            )

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, None
    _WIRE_EXEC_INC()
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
    if _is_unified_conn(conn):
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

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, 0

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, 0

    if unified_session is not None:
        result = unified_session.exec_count(sql_str, resolved_params)
    else:
        result = wire_exec_count(vendor, target, sql_str, resolved_params)

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, 0
    _WIRE_EXEC_INC()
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
    if _is_unified_conn(conn):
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

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, False

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, False

    if unified_session is not None:
        result = unified_session.exec_exists(sql_str, resolved_params)
    else:
        result = wire_exec_exists(vendor, target, sql_str, resolved_params)

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, False
    _WIRE_EXEC_INC()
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
    if _is_unified_conn(conn):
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

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        _WIRE_TELEMETRY.record_fallback("sqlite_custom_udf")
        return False, None

    aliases: list[str] = []
    coercions: list[int] = []
    empty_defaults: list[Any] = []
    for meta in agg_metas:
        tag = _map_agg_coercion(meta.coerce_kind, meta.value_kind, conn)
        if tag is None:
            _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
            return False, None
        aliases.append(meta.alias)
        coercions.append(tag)
        empty_defaults.append(meta.empty_default)

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

    if unified_session is not None:
        result = unified_session.exec_aggregate(
            sql_str,
            resolved_params,
            tuple(aliases),
            bytes(coercions),
            tuple(empty_defaults),
        )
    else:
        result = wire_exec_aggregate(
            vendor,
            target,
            sql_str,
            resolved_params,
            tuple(aliases),
            bytes(coercions),
            tuple(empty_defaults),
        )
    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, None
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_write(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
    *,
    returning_single: bool = False,
) -> tuple[bool, tuple[int, Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn):
        return False, None
    session, reason = _resolve_unified_session(conn)
    if reason is not None or session is None:
        return False, None
    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None
    with conn.wrap_database_errors:
        result = session.exec_write(sql_str, resolved_params, returning_single)
    if result is None:
        return False, None
    _WIRE_EXEC_INC()
    return True, result


def _get_returning_wire_coercions(
    schema: ModelNativeSchema,
    ret_specs: tuple[FieldSpec, ...] | list[FieldSpec],
    conn: Any,
) -> tuple[bytes, tuple[tuple[int, Any, list[Any]], ...]] | None:
    ret_attnames = tuple(s.attname for s in ret_specs)
    tz_key = _wire_tz_cache_key(conn) if schema.has_tz_sensitive_field else None
    cache_key = (conn.alias, conn.vendor, type(conn.ops), tz_key, ret_attnames)
    cache = schema.__dict__.get("_wire_returning_cache")
    if cache is not None:
        cached = cache.get(cache_key, _WIRE_RETURNING_MISS)
        if cached is not _WIRE_RETURNING_MISS:
            return cached
    coercions: list[int] = []
    custom_converters: list[tuple[int, Any, list[Any]]] = []
    for idx, spec in enumerate(ret_specs):
        res = _field_hybrid_wire_coercion(spec, schema.table, conn)
        if res is None:
            entry: tuple[bytes, tuple[tuple[int, Any, list[Any]], ...]] | None = None
            break
        tag, conv_entry = res
        coercions.append(tag)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            custom_converters.append((idx, col_expr, combined))
    else:
        entry = (bytes(coercions), tuple(custom_converters))
    if cache is None:
        cache = {}
        schema.__dict__["_wire_returning_cache"] = cache
    elif len(cache) >= _WIRE_RETURNING_CACHE_MAX:
        cache.clear()
    cache[cache_key] = entry
    return entry


def try_execute_wire_write_returning(
    conn: Any,
    schema: ModelNativeSchema,
    ret_specs: tuple[FieldSpec, ...] | list[FieldSpec],
    sql_str: str,
    params: tuple[Any, ...],
) -> tuple[bool, list[tuple[Any, ...]] | None]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn):
        return False, None
    session, reason = _resolve_unified_session(conn)
    if reason is not None or session is None:
        return False, None
    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None
    ret_meta = _get_returning_wire_coercions(schema, ret_specs, conn)
    if ret_meta is None:
        return False, None
    coercions_b, custom_converters = ret_meta
    with conn.wrap_database_errors:
        rows = session.exec_write_returning(sql_str, resolved_params, coercions_b)
    if rows is None:
        return False, None
    if custom_converters:
        rows = apply_row_converters(rows, custom_converters, conn)
    _WIRE_EXEC_INC()
    return True, rows


def try_execute_wire_model_select(
    conn: Any,
    schema: ModelNativeSchema,
    db_alias: str,
    sql_str: str,
    params: tuple[Any, ...],
    selected_specs: tuple[FieldSpec, ...] | None = None,
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if _is_unified_conn(conn):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            return False, None
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            return False, None

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        return False, None

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None

    if selected_specs is None:
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn
        )
        if not eligible:
            return False, None
        attnames = schema.attnames
    else:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        cached_vals = _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if cached_vals is None or not cached_vals[0]:
            return False, None
        _, coercions_b, custom_converters = cached_vals
        attnames = tuple(s.attname for s in selected_specs)
        use_inline = not custom_converters and not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )

    can_native = can_hydrate_model_natively(schema)
    if not custom_converters and can_native:
        if unified_session is not None:
            result = unified_session.exec_models(
                sql_str,
                resolved_params,
                schema.model,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
            )
        else:
            result = wire_exec_models(
                vendor,
                target,
                sql_str,
                resolved_params,
                schema.model,
                ModelState,
                db_alias,
                attnames,
                coercions_b,
                use_inline,
            )
        if result is None:
            return False, None
        _WIRE_EXEC_INC()
        return True, result

    if unified_session is not None:
        rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
    else:
        rows = wire_exec_values_list(vendor, target, sql_str, resolved_params, coercions_b, False)
    if rows is None:
        return False, None
    if custom_converters:
        rows = apply_row_converters(rows, list(custom_converters), conn)
    if can_native:
        result = hydrate_models(
            schema.model,
            ModelState,
            db_alias,
            attnames,
            [False] * len(attnames),
            rows,
        )
    else:
        result = _hydrate_wire_rows_from_db(schema.model, db_alias, attnames, (), [], rows)
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_rows(
    conn: Any,
    schema: ModelNativeSchema,
    target_specs: tuple[FieldSpec, ...],
    sql_str: str,
    params: tuple[Any, ...],
    *,
    is_full: bool = False,
) -> tuple[bool, list[tuple[Any, ...]] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if _is_unified_conn(conn):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            return False, None
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            return False, None

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        return False, None

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None

    if is_full:
        eligible, coercions_b, _, custom_converters = _get_model_wire_meta_hybrid(schema, conn)
        if not eligible:
            return False, None
    else:
        exec_items = tuple(("col", (None, s.column)) for s in target_specs)
        cached_vals = _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if cached_vals is None or not cached_vals[0]:
            return False, None
        _, coercions_b, custom_converters = cached_vals

    if unified_session is not None:
        rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
    else:
        rows = wire_exec_values_list(vendor, target, sql_str, resolved_params, coercions_b, False)
    if rows is None:
        return False, None
    if custom_converters:
        rows = apply_row_converters(rows, list(custom_converters), conn)
    _WIRE_EXEC_INC()
    return True, rows


def try_execute_wire_plan_select(
    qs: Any,
    conn: Any,
    schema: ModelNativeSchema,
    iterable_cls: type,
    exec_plan: Any,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    ann_aliases: tuple[str, ...],
    rel_offsets: list[tuple[Any, ...]],
    *,
    can_hydrate_natively: bool | None = None,
    is_deferred_active: bool | None = None,
    db_alias: str | None = None,
    limit_one_spec: tuple[tuple[str | None, str, bool] | None, bool] | None = None,
) -> tuple[bool, Any]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn) or schema.is_mti:
        return False, None

    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        FlatValuesListIterable,
        ValuesListIterable,
    ):
        return False, None

    unified_session, reason = _resolve_unified_session(conn)
    if reason is not None or unified_session is None:
        return False, None

    limit_one_arg: tuple[str | None, bool] | None = None
    if limit_one_spec is not None:
        order_pk, reverse_existing = limit_one_spec
        if order_pk is None:
            limit_one_arg = (None, bool(reverse_existing))
        else:
            jk, col, desc = order_pk
            if jk is not None or reverse_existing:
                return False, None
            limit_one_arg = (col, bool(desc))

    if is_deferred_active is None:
        deferred = getattr(qs, "_native_deferred", None)
        is_deferred_active = bool(deferred and deferred[0])
    if is_deferred_active and iterable_cls is ModelIterable and not exec_items:
        return False, None

    if db_alias is None:
        db_alias = conn.alias if hasattr(conn, "alias") else qs.db

    if (
        iterable_cls is ModelIterable
        and not ann_aliases
        and not rel_offsets
        and not is_deferred_active
        and not exec_items
    ):
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn
        )
        if not eligible or custom_converters:
            return False, None
        can_native = (
            can_hydrate_model_natively(schema)
            if can_hydrate_natively is None
            else can_hydrate_natively
        )
        if not can_native:
            return False, None
        if limit_one_arg is not None:
            result = unified_session.exec_plan_first(
                exec_plan,
                limit_one_arg[0],
                limit_one_arg[1],
                qs.model,
                ModelState,
                db_alias,
                schema.attnames,
                coercions_b,
                use_inline,
            )
        else:
            result = unified_session.exec_plan_models(
                exec_plan,
                qs.model,
                ModelState,
                db_alias,
                schema.attnames,
                coercions_b,
                use_inline,
            )
        if result is None:
            return False, None
        if result or not exec_plan.is_known_empty():
            _WIRE_EXEC_INC()
        return True, result

    if (
        iterable_cls is ModelIterable
        and rel_offsets
        and not ann_aliases
        and not is_deferred_active
    ):
        sr_meta = _get_select_related_wire_meta(schema, rel_offsets, conn)
        if sr_meta is not None:
            (
                sr_eligible,
                _all_coercions_b,
                base_coercions_b,
                base_use_inline,
                rel_templates,
                sr_converters,
            ) = sr_meta
            if not sr_eligible or sr_converters:
                return False, None
            if can_hydrate_natively is not None:
                all_native_hydrate = can_hydrate_natively
            else:
                all_native_hydrate = can_hydrate_model_natively(schema) and all(
                    can_hydrate_model_natively(entry[1].target_schema) for entry in rel_offsets
                )
            if not all_native_hydrate:
                return False, None
            rel_payload = [
                (
                    cache_name,
                    rel_offsets[idx][1].target_schema.model,
                    t_attnames,
                    t_coercions_b,
                    col_start,
                    pk_col_offset,
                    reverse_cache_name,
                    parent_rel_idx,
                    t_use_inline,
                )
                for idx, (
                    cache_name,
                    t_attnames,
                    t_coercions_b,
                    col_start,
                    pk_col_offset,
                    reverse_cache_name,
                    parent_rel_idx,
                    t_use_inline,
                ) in enumerate(rel_templates)
            ]
            result = unified_session.exec_plan_models_with_relations(
                exec_plan,
                qs.model,
                ModelState,
                db_alias,
                schema.attnames,
                base_coercions_b,
                base_use_inline,
                rel_payload,
                limit_one_arg,
            )
            if result is None:
                return False, None
            if result or not exec_plan.is_known_empty():
                _WIRE_EXEC_INC()
            return True, result

    if not exec_items:
        return False, None

    cached_vals = (
        _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if iterable_cls is not ModelIterable and not joins_by_key
        else None
    )
    if cached_vals is not None:
        v_eligible, coercions_b, v_convs = cached_vals
        if not v_eligible or v_convs:
            return False, None
    else:
        hybrid_resolved = _resolve_wire_items_coercions_hybrid(
            schema, exec_items, joins_by_key, conn
        )
        if hybrid_resolved is None:
            return False, None
        coercions, custom_converters = hybrid_resolved
        if custom_converters:
            return False, None
        coercions_b = bytes(coercions)

    if iterable_cls is ModelIterable:
        base_total_len = rel_offsets[0][2] if rel_offsets else len(exec_items)
        base_field_count = base_total_len - len(ann_aliases)
        if base_field_count < 0:
            return False, None
        if not is_deferred_active and base_field_count == len(schema.attnames):
            base_field_attnames = schema.attnames
        else:
            projected_atts: list[str] = []
            for item_kind, item_payload in exec_items[:base_field_count]:
                if item_kind != "col":
                    return False, None
                item_jk, item_col = item_payload
                if item_jk is not None or item_col not in schema.fields_by_column:
                    return False, None
                projected_atts.append(schema.fields_by_column[item_col].attname)
            base_field_attnames = tuple(projected_atts)

        base_attnames = (
            base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
        )
        if can_hydrate_natively is not None:
            all_native_hydrate = can_hydrate_natively
        else:
            all_native_hydrate = can_hydrate_model_natively(schema) and all(
                can_hydrate_model_natively(entry[1].target_schema) for entry in rel_offsets
            )
        if not all_native_hydrate:
            return False, None

        base_use_inline = not any(
            hasattr(getattr(qs.model, att, None), "__set__") for att in base_attnames
        )
        if rel_offsets:
            base_len = len(base_attnames)
            base_coercions_b = coercions_b[:base_len]
            rel_payload = []
            for entry in rel_offsets:
                edge = entry[1]
                col_start = entry[2]
                parent_rel_idx = entry[3]
                target_schema = edge.target_schema
                t_specs = entry[4] if len(entry) >= 5 and entry[4] is not None else None
                if t_specs is not None:
                    t_attnames = tuple(s.attname for s in t_specs)
                    t_len = len(t_specs)
                    t_pk_idx = next(
                        i
                        for i, s in enumerate(t_specs)
                        if s.attname == target_schema.pk_spec.attname
                    )
                else:
                    t_attnames = target_schema.attnames
                    t_len = len(target_schema.columns)
                    t_pk_idx = target_schema.pk_index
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
            result = unified_session.exec_plan_models_with_relations(
                exec_plan,
                qs.model,
                ModelState,
                db_alias,
                base_attnames,
                base_coercions_b,
                base_use_inline,
                rel_payload,
                limit_one_arg,
            )
        elif limit_one_arg is not None:
            result = unified_session.exec_plan_first(
                exec_plan,
                limit_one_arg[0],
                limit_one_arg[1],
                qs.model,
                ModelState,
                db_alias,
                base_attnames,
                coercions_b,
                base_use_inline,
            )
        else:
            result = unified_session.exec_plan_models(
                exec_plan,
                qs.model,
                ModelState,
                db_alias,
                base_attnames,
                coercions_b,
                base_use_inline,
            )
    elif iterable_cls is ValuesIterable:
        result = unified_session.exec_plan_values(
            exec_plan,
            qs._native_select_keys,
            coercions_b,
            limit_one_arg,
        )
    elif iterable_cls is FlatValuesListIterable:
        result = unified_session.exec_plan_values_list(
            exec_plan,
            coercions_b,
            True,
            limit_one_arg,
        )
    else:
        result = unified_session.exec_plan_values_list(
            exec_plan,
            coercions_b,
            False,
            limit_one_arg,
        )

    if result is None:
        return False, None
    if result or not exec_plan.is_known_empty():
        _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_count(
    conn: Any,
    exec_plan: Any,
) -> tuple[bool, int]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn):
        return False, 0
    unified_session, reason = _resolve_unified_session(conn)
    if reason is not None or unified_session is None:
        return False, 0
    result = unified_session.exec_plan_count(exec_plan)
    if result is None:
        return False, 0
    count_val = int(result)
    if count_val or not exec_plan.is_known_empty():
        _WIRE_EXEC_INC()
    return True, count_val


def try_execute_wire_plan_exists(
    conn: Any,
    exec_plan: Any,
) -> tuple[bool, bool]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn):
        return False, False
    unified_session, reason = _resolve_unified_session(conn)
    if reason is not None or unified_session is None:
        return False, False
    result = unified_session.exec_plan_exists(exec_plan)
    if result is None:
        return False, False
    exists_val = bool(result)
    if exists_val or not exec_plan.is_known_empty():
        _WIRE_EXEC_INC()
    return True, exists_val


def try_execute_wire_get_pk(
    conn: Any,
    schema: ModelNativeSchema,
    pk_val: Any,
    db_alias: str,
    *,
    can_hydrate_natively: bool | None = None,
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or not _is_unified_conn(conn) or schema.is_mti:
        return False, None
    unified_session, reason = _resolve_unified_session(conn)
    if reason is not None or unified_session is None:
        return False, None
    eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
        schema, conn
    )
    if not eligible or custom_converters:
        return False, None
    can_native = (
        can_hydrate_model_natively(schema)
        if can_hydrate_natively is None
        else can_hydrate_natively
    )
    if not can_native:
        return False, None
    result = unified_session.exec_plan_get_pk(
        schema.table,
        schema.pk_spec.column,
        schema.columns,
        pk_val,
        schema.model,
        ModelState,
        db_alias,
        schema.attnames,
        coercions_b,
        use_inline,
    )
    if result is None:
        return False, None
    _WIRE_EXEC_INC()
    return True, result


class LazyCursor:
    __slots__ = ("_conn", "_cursor")

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._cursor: Any = None

    def get(self) -> Any:
        if self._cursor is None:
            self._cursor = self._conn.cursor()
        return self._cursor

    def close(self) -> None:
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None

    def __enter__(self) -> "LazyCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def try_execute_wire_values_list(
    conn: Any,
    schema: ModelNativeSchema,
    target_spec: FieldSpec,
    sql_str: str,
    params: tuple[Any, ...] | list[Any],
    *,
    flat: bool = True,
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if _is_unified_conn(conn):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            return False, None
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            return False, None

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        return False, None

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None

    exec_items = (("col", (None, target_spec.column)),)
    cached_vals = _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
    if cached_vals is None or not cached_vals[0]:
        return False, None
    _, coercions_b, custom_converters = cached_vals

    if custom_converters:
        if unified_session is not None:
            rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
        else:
            rows = wire_exec_values_list(vendor, target, sql_str, resolved_params, coercions_b, False)
        if rows is None:
            return False, None
        rows = apply_row_converters(rows, list(custom_converters), conn)
        _WIRE_EXEC_INC()
        if flat:
            return True, [r[0] for r in rows]
        return True, rows

    if unified_session is not None:
        out = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, flat)
    else:
        out = wire_exec_values_list(vendor, target, sql_str, resolved_params, coercions_b, flat)
    if out is None:
        return False, None
    _WIRE_EXEC_INC()
    return True, out
