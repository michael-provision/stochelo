import _thread
import asyncio
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
import datetime
from decimal import Decimal
import functools
import getpass
import itertools
import json
import logging
import math
import os
import re
import sys
import threading
import time
import types
from typing import Any, Callable, Iterator, Literal
import uuid
import weakref
import zoneinfo

import asgiref.local as _asgiref_local
from django.apps import apps
from django.conf import settings
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.backends.utils import (
    CursorDebugWrapper as _DjangoCursorDebugWrapper,
    CursorWrapper as _DjangoCursorWrapper,
)
from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    ValuesIterable,
    ValuesListIterable,
)
from django.utils import timezone
from django.utils.connection import ConnectionProxy as _ConnectionProxy
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo import _SHARED_SQLITE
from stochelo._sqlite_runtime import connection_has_pending_rows
from stochelo._transaction_guard import _ACTIVE_ASYNC_TX, _SYNC_WORKER_TRANSACTIONS, guard_sync_query
from stochelo._native import (
    FUNCTION_RAW_SQL,
    RustPgSession,
    RustSqliteSession,
    SqliteRecompiledRows,
    async_wire_close_pools,
    hydrate_models,
    hydrate_models_with_relations,
    reset_after_fork as _native_reset_after_fork,
    SqliteRegistryDefaults,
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
from stochelo.bridge import (
    DeferredDbPrep,
    I32_MAX,
    I32_MIN,
    I64_MAX,
    I64_MIN,
    apply_row_coercions,
    apply_row_converters,
    coerce_output_value,
    resolve_db_params,
)
from stochelo.coverage_ext import sql_uses_sqlite_custom_udf
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    FieldSpec,
    HAS_FETCH_MODES,
    JoinEdge,
    SUPPORTED_NATIVE_VENDORS,
    apply_fetch_mode_to_models,
    is_supported_native_vendor,
    pg_requires_cursor,
    ModelNativeSchema,
    can_hydrate_model_natively,
    has_custom_json_decoder,
    has_nested_datetime,
    query_uses_custom_json_decoder,
    resolve_colref_converters,
    resolve_column_converters,
    resolve_field_converter,
    resolve_model_from_db,
    uses_standard_db_converters,
    uses_standard_json_decoder,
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
COERCE_RANGE = 17
COERCE_HSTORE = 18
COERCE_RANGE_NAIVE = 19
COERCE_TRUNC_DATE = 20
_PG_CURSOR_COLUMN = 21
COERCE_DECIMAL_Q_BASE = 128
COERCE_DECIMAL_Q_MAX_PLACES = 30
_SQLITE_DECIMAL_MAX_DIGITS = 38

_PRIMITIVE_VALUE_KINDS = frozenset({"int", "float", "str", "bool", "null"})
_FAST_PRIMITIVE_TAGS = frozenset({1, 2, 3, 4})
_PG_DSN_OPTION_SPECS: tuple[tuple[str, str | None], ...] = (
    ("sslmode", "PGSSLMODE"),
    ("sslrootcert", "PGSSLROOTCERT"),
    ("sslcert", "PGSSLCERT"),
    ("sslkey", "PGSSLKEY"),
    ("connect_timeout", "PGCONNECT_TIMEOUT"),
    ("application_name", "PGAPPNAME"),
    ("options", "PGOPTIONS"),
    ("keepalives", None),
    ("keepalives_idle", None),
    ("keepalives_interval", None),
    ("keepalives_count", None),
    ("keepalives_retries", None),
    ("target_session_attrs", "PGTARGETSESSIONATTRS"),
    ("tcp_user_timeout", None),
    ("channel_binding", "PGCHANNELBINDING"),
)
_UTC = datetime.timezone.utc
_SQLITE_NO_TZ_KEY: tuple[Any, ...] = ("sqlite", False, None, None)
_SQLITE_UTC_TZ_KEY: tuple[Any, ...] = ("sqlite", True, _UTC, "UTC")
_PG_NO_TZ_UTC_KEY: tuple[Any, ...] = ("postgresql", False, "UTC", None)
_PG_UTC_TZ_KEY: tuple[Any, ...] = ("postgresql", True, _UTC, "UTC")

_DIRECT_DRIVER_ENABLED = False
_DRIVER_SCOPE_LOCK = threading.Lock()
_DRIVER_SCOPES: set[object] = set()
_DISABLE_ON_EXIT = False
_PG_DSN_CACHE: dict[tuple[str, ...], str] = {}
_FORK_HOOK_REGISTERED = False
_FORK_LEAKED_CONNECTIONS: list[Any] = []
_WIRE_PER_SCHEMA_CACHE_MAX = 128
_WIRE_ITEMS_CACHE_MAX = 256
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
        datetime.timedelta,
        Decimal,
    }
)
_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_BASE_TIMEZONE_PROP = BaseDatabaseWrapper.timezone
_BASE_TIMEZONE_NAME_PROP = BaseDatabaseWrapper.timezone_name
_BASE_MAKE_DEBUG_CURSOR = BaseDatabaseWrapper.make_debug_cursor
_DB_BACKENDS_LOGGER = logging.getLogger("django.db.backends")
_LOGGING_DEBUG = logging.DEBUG
_NAMED_PARAM_RE = re.compile(r"%\(([^)]+)\)s")

try:
    from django.db.backends.postgresql.base import (
        CursorDebugWrapper as _DjangoPgCursorDebugWrapper,
        DatabaseWrapper as _DjangoPgDatabaseWrapper,
    )
    from django.db.backends.postgresql.operations import (
        DatabaseOperations as _DjangoPgDatabaseOperations,
    )
except Exception:
    _DjangoPgCursorDebugWrapper = None
    _DjangoPgDatabaseWrapper = None
    _DjangoPgDatabaseOperations = None

try:
    from django.db.backends.sqlite3.base import (
        DatabaseOperations as _DjangoSqliteDatabaseOperations,
        DatabaseWrapper as _DjangoSqliteDatabaseWrapper,
        SQLiteCursorWrapper as _DjangoSqliteCursorWrapper,
    )
except Exception:
    _DjangoSqliteDatabaseOperations = None
    _DjangoSqliteDatabaseWrapper = None
    _DjangoSqliteCursorWrapper = None

_PG_MAKE_DEBUG_CURSOR = (
    _DjangoPgDatabaseWrapper.make_debug_cursor
    if _DjangoPgDatabaseWrapper is not None
    else None
)
_STOCK_SQLITE_LAST_EXECUTED_QUERY = (
    _DjangoSqliteDatabaseOperations.last_executed_query
    if _DjangoSqliteDatabaseOperations is not None
    else None
)
_STOCK_PG_LAST_EXECUTED_QUERY = (
    _DjangoPgDatabaseOperations.last_executed_query
    if _DjangoPgDatabaseOperations is not None
    else None
)
_EMPTY_DICT: dict[str, Any] = {}
_OBJ_GETATTR = object.__getattribute__
_THREAD_GET_IDENT = _thread.get_ident
_TZ_ACTIVE = timezone._active
_TZ_STORAGE_CLS = getattr(_asgiref_local, "_Storage", None)
_tz_storage_obj = getattr(_TZ_ACTIVE, "_storage", None)
_tz_maybe_cvar = getattr(_tz_storage_obj, "_data", None)
_TZ_CVAR_GET = (
    _tz_maybe_cvar.get
    if isinstance(_tz_maybe_cvar, contextvars.ContextVar)
    else None
)


@dataclass
class WireTelemetrySnapshot:
    direct_wire_executions: int
    direct_wire_fallbacks: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)
    pipelined_batches: int = 0
    pipelined_queries: int = 0
    server_side_cursor_fetches: int = 0
    copy_bulk_inserts: int = 0


class _WireTelemetryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exec_counter = itertools.count()
        self._exec_inc = self._exec_counter.__next__
        self._fallbacks = 0
        self._reasons: Counter[str] = Counter()
        self._pipelined_batches = 0
        self._pipelined_queries = 0
        self._server_side_cursor_fetches = 0
        self._copy_bulk_inserts = 0

    def record_execution(self) -> None:
        self._exec_inc()

    def record_pipelined_batch(self, query_count: int) -> None:
        for _ in range(query_count):
            self._exec_inc()
        with self._lock:
            self._pipelined_batches += 1
            self._pipelined_queries += query_count

    def record_server_side_cursor_fetch(self) -> None:
        with self._lock:
            self._server_side_cursor_fetches += 1

    def record_copy_bulk_insert(self) -> None:
        self._exec_inc()
        with self._lock:
            self._copy_bulk_inserts += 1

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
                pipelined_batches=self._pipelined_batches,
                pipelined_queries=self._pipelined_queries,
                server_side_cursor_fetches=self._server_side_cursor_fetches,
                copy_bulk_inserts=self._copy_bulk_inserts,
            )

    def reset(self) -> None:
        global _WIRE_EXEC_INC
        with self._lock:
            self._exec_counter = itertools.count()
            self._exec_inc = self._exec_counter.__next__
            _WIRE_EXEC_INC = self._exec_inc
            self._fallbacks = 0
            self._reasons.clear()
            self._pipelined_batches = 0
            self._pipelined_queries = 0
            self._server_side_cursor_fetches = 0
            self._copy_bulk_inserts = 0


_WIRE_TELEMETRY = _WireTelemetryStore()
_WIRE_EXEC_INC = _WIRE_TELEMETRY._exec_inc


def is_debug_or_logged(conn: Any) -> bool:
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    if conn.force_debug_cursor:
        return True
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if (
        wrapped is not _EMPTY_SETTING
        and getattr(type(conn), "queries_logged", None) is _BASE_QUERIES_LOGGED_PROP
    ):
        return bool(wrapped.DEBUG)
    return bool(conn.queries_logged)


def _is_unified_conn(conn: Any) -> bool:
    try:
        return bool(conn._stochelo_is_unified_backend)
    except AttributeError:
        return False


_STOCK_SQLITE_CURSOR = (
    _DjangoSqliteDatabaseWrapper.create_cursor if _DjangoSqliteDatabaseWrapper else None
)


def _tracked_sqlite_cursor(conn, name=None):
    cursor = _STOCK_SQLITE_CURSOR(conn, name)
    if type(cursor) is not _DjangoSqliteCursorWrapper:
        return cursor
    tracked = getattr(conn, "_stochelo_sqlite_cursors", None)
    if tracked is None:
        tracked = conn._stochelo_sqlite_cursors = weakref.WeakSet()
    tracked.add(cursor)
    return cursor


def enable_direct_driver() -> None:
    global _DIRECT_DRIVER_ENABLED
    if (
        _SHARED_SQLITE
        and _STOCK_SQLITE_CURSOR is not None
        and _DjangoSqliteDatabaseWrapper.create_cursor is _STOCK_SQLITE_CURSOR
    ):
        _DjangoSqliteDatabaseWrapper.create_cursor = _tracked_sqlite_cursor
    _DIRECT_DRIVER_ENABLED = True


def disable_direct_driver() -> None:
    global _DIRECT_DRIVER_ENABLED
    if (
        _DjangoSqliteDatabaseWrapper is not None
        and _DjangoSqliteDatabaseWrapper.create_cursor is _tracked_sqlite_cursor
    ):
        _DjangoSqliteDatabaseWrapper.create_cursor = _STOCK_SQLITE_CURSOR
    _DIRECT_DRIVER_ENABLED = False


def is_direct_driver_enabled() -> bool:
    return _DIRECT_DRIVER_ENABLED


@contextmanager
def direct_driver() -> Iterator[None]:
    global _DISABLE_ON_EXIT
    token = object()
    with _DRIVER_SCOPE_LOCK:
        if not _DIRECT_DRIVER_ENABLED:
            enable_direct_driver()
            _DISABLE_ON_EXIT = True
        _DRIVER_SCOPES.add(token)
    try:
        yield
    finally:
        with _DRIVER_SCOPE_LOCK:
            _DRIVER_SCOPES.discard(token)
            if not _DRIVER_SCOPES and _DISABLE_ON_EXIT:
                _DISABLE_ON_EXIT = False
                disable_direct_driver()


def close_direct_connections() -> None:
    wire_close_connections()
    async_wire_close_pools()


def record_wire_fallback(reason: str) -> None:
    _WIRE_TELEMETRY.record_fallback(reason)


def record_external_wire_execution() -> None:
    _WIRE_EXEC_INC()


def record_server_side_cursor_fetch() -> None:
    _WIRE_TELEMETRY.record_server_side_cursor_fetch()


def record_copy_bulk_insert() -> None:
    _WIRE_TELEMETRY.record_copy_bulk_insert()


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


def resolve_pg_prepare_threshold(
    settings_dict: dict[str, Any],
) -> tuple[int | None, str | None]:
    options = settings_dict.get("OPTIONS") or {}
    default = None if options.get("server_side_binding") is True else 0
    val = options.get("prepare_threshold", default)
    if val is None:
        return None, None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        return None, "invalid_prepare_threshold"
    return val, None


def resolve_pg_pool_dsn(conn: Any) -> tuple[str | None, str | None]:
    dsn, reason = resolve_pg_dsn(conn.settings_dict)
    if dsn is not None and conn.timezone_name != "UTC":
        dsn = f"stochelo_timezone={_quote_pg_dsn_value(conn.timezone_name)} {dsn}"
    return dsn, reason


def resolve_pg_dsn(settings_dict: dict[str, Any]) -> tuple[str | None, str | None]:
    options = settings_dict.get("OPTIONS") or {}
    if options and options.get("service"):
        return None, "pg_custom_options"

    raw_host = settings_dict.get("HOST")
    if raw_host:
        host = os.fspath(raw_host) if isinstance(raw_host, (str, os.PathLike)) else str(raw_host)
    else:
        host = os.environ.get("PGHOST") or "localhost"
    socket_port: str | None = None
    if host.startswith("/"):
        base = os.path.basename(host)
        if base.startswith(".s.PGSQL."):
            suffix = base[len(".s.PGSQL.") :]
            if suffix.isdigit():
                socket_port = suffix
            host = os.path.dirname(host) or "/"
        else:
            host = host.rstrip("/") or "/"
    raw_port = settings_dict.get("PORT")
    if raw_port is not None and str(raw_port) != "":
        port = str(raw_port)
    elif socket_port is not None:
        port = socket_port
    else:
        port = os.environ.get("PGPORT") or "5432"
    dbname = str(settings_dict.get("NAME") or os.environ.get("PGDATABASE") or "")
    user = str(settings_dict.get("USER") or os.environ.get("PGUSER") or getpass.getuser())
    password = str(settings_dict.get("PASSWORD") or os.environ.get("PGPASSWORD") or "")
    if not dbname:
        return None, "missing_dbname"

    extra_vals: list[tuple[str, str]] = []
    cache_parts: list[str] = [host, port, dbname, user, password]
    for opt_key, env_key in _PG_DSN_OPTION_SPECS:
        raw_val = options.get(opt_key)
        if raw_val is None and env_key is not None:
            raw_val = os.environ.get(env_key)
        if raw_val is None:
            cache_parts.append("")
            continue
        val_str = os.fspath(raw_val) if isinstance(raw_val, os.PathLike) else str(raw_val)
        cache_parts.append(val_str)
        if val_str != "":
            extra_vals.append((opt_key, val_str))

    cache_key = tuple(cache_parts)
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
        for opt_key, val_str in extra_vals:
            parts.append(f"{opt_key}={_quote_pg_dsn_value(val_str)}")
        dsn = " ".join(parts)
        _PG_DSN_CACHE[cache_key] = dsn
    return dsn, None


_GET_RUNNING_LOOP = getattr(asyncio, "_get_running_loop", None)


def _is_async_unsafe_active() -> bool:
    if _GET_RUNNING_LOOP is not None:
        if _GET_RUNNING_LOOP() is None:
            return False
    else:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
    return not os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")


_SQLITE_DATE_TYPES = (datetime.date, datetime.datetime)
_SQLITE_DEFAULT_TYPES: tuple[Any, int, SqliteRegistryDefaults] | None = None


def _sqlite_requires_cursor(conn: Any) -> bool:
    global _SQLITE_DEFAULT_TYPES
    if _SQLITE_DEFAULT_TYPES is None:
        from django.db.backends.sqlite3 import base

        db = base.Database
        converters = db.converters.copy()
        converters.pop("TIMESTAMP", None)
        boolean = converters.get("BOOL")
        if (
            len(converters) != 4
            or type(boolean) is not types.MethodWrapperType
            or boolean.__name__ != "__eq__"
            or boolean.__self__ != b"1"
        ):
            return True
        for name in ("DATE", "TIME", "DATETIME"):
            converter = converters.get(name)
            if type(converter) is not types.FunctionType or converter.__module__ != base.__name__:
                return True
        adapters = {
            (Decimal, db.PrepareProtocol): str,
            (_SQLITE_DATE_TYPES[0], db.PrepareProtocol): base.adapt_date,
            (_SQLITE_DATE_TYPES[1], db.PrepareProtocol): base.adapt_datetime,
        }
        _SQLITE_DEFAULT_TYPES = (
            db,
            db.PARSE_DECLTYPES | db.PARSE_COLNAMES,
            SqliteRegistryDefaults(adapters, converters, Decimal),
        )

    db, flags, defaults = _SQLITE_DEFAULT_TYPES
    options = conn.settings_dict.get("OPTIONS")
    if options and options.get("detect_types", flags) != flags:
        return True
    if getattr(conn.connection, "text_factory", str) is not str:
        return True
    if getattr(conn.connection, "row_factory", None) is not None:
        return True
    return defaults.requires_cursor(db.adapters, db.converters, db.PrepareProtocol)


def _session_fallback_reason(session: Any, conn: Any) -> str | None:
    if conn.vendor == "sqlite" and type(session) is RustSqliteSession:
        return "sqlite_custom_types" if _sqlite_requires_cursor(conn) else None
    if conn.vendor == "postgresql" and type(session) is RustPgSession:
        return "pg_custom_factory" if pg_requires_cursor(conn) else None
    return "vendor_session_mismatch"


def _is_stock_cursor_wrapper_method(fn: Any, expected_qualname: str) -> bool:
    return (
        isinstance(fn, types.FunctionType)
        and getattr(fn, "__module__", None) == "django.db.backends.utils"
        and getattr(fn, "__qualname__", None) == expected_qualname
        and getattr(fn, "__wrapped__", None) is None
        and fn.__closure__ is None
    )


def _find_stock_cursor_wrapper_method(fn: Any, expected_qualname: str) -> Any | None:
    cur = fn
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        if _is_stock_cursor_wrapper_method(cur, expected_qualname):
            return cur
        seen.add(id(cur))
        cur = getattr(cur, "__wrapped__", None)
    return None


_STOCK_CURSOR_WRAPPER_EXECUTE: Any | None = _find_stock_cursor_wrapper_method(
    _DjangoCursorWrapper.execute, "CursorWrapper.execute"
)
_STOCK_CURSOR_WRAPPER_EXECUTEMANY: Any | None = _find_stock_cursor_wrapper_method(
    _DjangoCursorWrapper.executemany, "CursorWrapper.executemany"
)
_STOCK_CURSOR_WRAPPER__EXECUTE: Any | None = _find_stock_cursor_wrapper_method(
    _DjangoCursorWrapper._execute, "CursorWrapper._execute"
)
_STOCK_CURSOR_WRAPPER__EXECUTEMANY: Any | None = _find_stock_cursor_wrapper_method(
    _DjangoCursorWrapper._executemany, "CursorWrapper._executemany"
)


def _is_stock_debug_cursor_method(fn: Any, expected_qualname: str) -> bool:
    return (
        isinstance(fn, types.FunctionType)
        and getattr(fn, "__module__", None) == "django.db.backends.utils"
        and getattr(fn, "__qualname__", None) == expected_qualname
        and getattr(fn, "__wrapped__", None) is None
        and fn.__code__.co_freevars in ((), ("__class__",))
    )


def _find_stock_debug_cursor_method(fn: Any, expected_qualname: str) -> Any | None:
    cur = fn
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        if _is_stock_debug_cursor_method(cur, expected_qualname):
            return cur
        seen.add(id(cur))
        cur = getattr(cur, "__wrapped__", None)
    return None


def _is_stock_debug_sql_method(fn: Any) -> bool:
    if not (
        isinstance(fn, types.FunctionType)
        and getattr(fn, "__module__", None) == "django.db.backends.utils"
        and getattr(fn, "__qualname__", None) == "CursorDebugWrapper.debug_sql"
    ):
        return False
    wrapped = getattr(fn, "__wrapped__", None)
    if not (
        isinstance(wrapped, types.FunctionType)
        and getattr(wrapped, "__module__", None) == "django.db.backends.utils"
        and getattr(wrapped, "__qualname__", None) == "CursorDebugWrapper.debug_sql"
        and getattr(wrapped, "__wrapped__", None) is None
        and wrapped.__closure__ is None
    ):
        return False
    return (
        fn.__code__.co_freevars == ("func",)
        and fn.__closure__ is not None
        and len(fn.__closure__) == 1
        and fn.__closure__[0].cell_contents is wrapped
    )


def _find_stock_debug_sql_method(fn: Any) -> Any | None:
    cur = fn
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        if _is_stock_debug_sql_method(cur):
            return cur
        seen.add(id(cur))
        cur = getattr(cur, "__wrapped__", None)
    return None


_STOCK_DEBUG_CURSOR_EXECUTE: Any | None = _find_stock_debug_cursor_method(
    _DjangoCursorDebugWrapper.execute, "CursorDebugWrapper.execute"
)
_STOCK_DEBUG_CURSOR_EXECUTEMANY: Any | None = _find_stock_debug_cursor_method(
    _DjangoCursorDebugWrapper.executemany, "CursorDebugWrapper.executemany"
)
_STOCK_DEBUG_CURSOR_DEBUG_SQL: Any | None = _find_stock_debug_sql_method(
    _DjangoCursorDebugWrapper.debug_sql
)


def _is_debug_cursor_wrapper_instrumented(conn: Any, many: bool = False) -> bool:
    global _STOCK_DEBUG_CURSOR_EXECUTE, _STOCK_DEBUG_CURSOR_EXECUTEMANY
    global _STOCK_DEBUG_CURSOR_DEBUG_SQL
    cur_dsql = _DjangoCursorDebugWrapper.debug_sql
    if cur_dsql is not _STOCK_DEBUG_CURSOR_DEBUG_SQL:
        if _STOCK_DEBUG_CURSOR_DEBUG_SQL is None and _is_stock_debug_sql_method(cur_dsql):
            _STOCK_DEBUG_CURSOR_DEBUG_SQL = cur_dsql
        else:
            return True
    if not many:
        cur_exec = _DjangoCursorDebugWrapper.execute
        if cur_exec is not _STOCK_DEBUG_CURSOR_EXECUTE:
            if _STOCK_DEBUG_CURSOR_EXECUTE is None and _is_stock_debug_cursor_method(
                cur_exec, "CursorDebugWrapper.execute"
            ):
                _STOCK_DEBUG_CURSOR_EXECUTE = cur_exec
            else:
                return True
        if _DjangoCursorDebugWrapper._execute is not _DjangoCursorWrapper._execute:
            return True
        if conn.vendor == "postgresql" and _DjangoPgCursorDebugWrapper is not None:
            if (
                _DjangoPgCursorDebugWrapper.execute is not cur_exec
                or _DjangoPgCursorDebugWrapper._execute is not _DjangoCursorDebugWrapper._execute
                or _DjangoPgCursorDebugWrapper.debug_sql is not cur_dsql
            ):
                return True
        return False

    cur_exec = _DjangoCursorDebugWrapper.executemany
    if cur_exec is not _STOCK_DEBUG_CURSOR_EXECUTEMANY:
        if _STOCK_DEBUG_CURSOR_EXECUTEMANY is None and _is_stock_debug_cursor_method(
            cur_exec, "CursorDebugWrapper.executemany"
        ):
            _STOCK_DEBUG_CURSOR_EXECUTEMANY = cur_exec
        else:
            return True
    if _DjangoCursorDebugWrapper._executemany is not _DjangoCursorWrapper._executemany:
        return True
    if conn.vendor == "postgresql" and _DjangoPgCursorDebugWrapper is not None:
        if (
            _DjangoPgCursorDebugWrapper.executemany is not cur_exec
            or _DjangoPgCursorDebugWrapper._executemany
            is not _DjangoCursorDebugWrapper._executemany
            or _DjangoPgCursorDebugWrapper.debug_sql is not cur_dsql
        ):
            return True
    return False


_STOCK_ENSURE_CONNECTION: Any | None = None
_TESTCASE_ENSURE_CODE: types.CodeType | None = None


def _has_cursor_override(conn: Any, cdict: dict[str, Any]) -> bool:
    global _STOCK_ENSURE_CONNECTION, _TESTCASE_ENSURE_CODE
    if "cursor" in cdict or "ensure_connection" in cdict:
        return True
    method = type(conn).ensure_connection
    if method is _STOCK_ENSURE_CONNECTION and method is not None:
        return False
    if type(method) is not types.FunctionType:
        return True
    if (
        _TESTCASE_ENSURE_CODE is None
        and method.__module__ == "django.test.testcases"
        and method.__code__.co_qualname
        == "SimpleTestCase.ensure_connection_patch_method.<locals>.patched_ensure_connection"
        and method.__code__.co_freevars == ("cls", "real_ensure_connection")
    ):
        _TESTCASE_ENSURE_CODE = method.__code__
    if method.__code__ is _TESTCASE_ENSURE_CODE:
        if cdict.get("connection") is None:
            return True
        method = method.__closure__[1].cell_contents
    if _STOCK_ENSURE_CONNECTION is not None:
        return method is not _STOCK_ENSURE_CONNECTION
    if type(method) is not types.FunctionType:
        return True
    wrapped = getattr(method, "__wrapped__", None)
    if (
        method.__globals__.get("__name__") == "django.utils.asyncio"
        and type(wrapped) is types.FunctionType
        and wrapped.__module__ == BaseDatabaseWrapper.__module__
        and wrapped.__code__.co_qualname == "BaseDatabaseWrapper.ensure_connection"
    ):
        _STOCK_ENSURE_CONNECTION = method
        return False
    return True


def _is_make_debug_cursor_overridden(conn: Any) -> bool:
    cdict = getattr(conn, "__dict__", _EMPTY_DICT)
    if "make_debug_cursor" in cdict:
        return True
    mdc = getattr(type(conn), "make_debug_cursor", None)
    if mdc is _BASE_MAKE_DEBUG_CURSOR or (
        _PG_MAKE_DEBUG_CURSOR is not None and mdc is _PG_MAKE_DEBUG_CURSOR
    ):
        return False
    if (
        isinstance(mdc, types.FunctionType)
        and getattr(mdc, "__module__", None) == "stochelo.backends.postgresql.base"
        and getattr(mdc, "__qualname__", None) == "DatabaseWrapper.make_debug_cursor"
        and getattr(mdc, "__wrapped__", None) is None
        and mdc.__closure__ is None
    ):
        return False
    return True


def _quote_pg_debug_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    vt = type(value)
    if vt is bool:
        return "true" if value else "false"
    if vt is int or vt is float or vt is Decimal:
        return str(value)
    if vt is str:
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"'\\x{bytes(value).hex()}'::bytea"
    if isinstance(value, datetime.datetime):
        return f"'{value.isoformat()}'"
    if isinstance(value, datetime.date):
        return f"'{value.isoformat()}'"
    if isinstance(value, datetime.time):
        return f"'{value.isoformat()}'"
    if isinstance(value, uuid.UUID):
        return f"'{value}'::uuid"
    if hasattr(value, "obj") and hasattr(value, "dumps"):
        dumped = value.dumps(value.obj) if value.dumps else json.dumps(value.obj)
        return "'" + dumped.replace("'", "''") + "'::jsonb"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_quote_pg_debug_literal(x) for x in value)
        return f"ARRAY[{inner}]"
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            ek = str(k).replace("\\", "\\\\").replace('"', '\\"')
            if v is None:
                parts.append(f'"{ek}"=>NULL')
            else:
                ev = str(v).replace("\\", "\\\\").replace('"', '\\"')
                parts.append(f'"{ek}"=>"{ev}"')
        return "'" + ",".join(parts).replace("'", "''") + "'::hstore"
    s = str(value)
    return "'" + s.replace("'", "''") + "'"


def _format_pg_debug_sql(sql_str: str, params: Any) -> str:
    if not params:
        return sql_str
    if isinstance(params, Mapping):
        def _repl_named(m: re.Match[str]) -> str:
            return _quote_pg_debug_literal(params[m.group(1)])

        return _NAMED_PARAM_RE.sub(_repl_named, sql_str).replace("%%", "%")

    params_seq = params if type(params) is tuple else tuple(params)
    p_len = len(params_seq)
    if "'" not in sql_str and "%%" not in sql_str:
        parts = sql_str.split("%s")
        if len(parts) == p_len + 1:
            out_parts: list[str] = [parts[0]]
            for idx, p in enumerate(params_seq):
                out_parts.append(_quote_pg_debug_literal(p))
                out_parts.append(parts[idx + 1])
            return "".join(out_parts)

    out: list[str] = []
    i = 0
    n = len(sql_str)
    p_idx = 0
    while i < n:
        ch = sql_str[i]
        if ch == "'" or ch == '"':
            quote = ch
            start = i
            i += 1
            while i < n:
                if sql_str[i] == quote:
                    if i + 1 < n and sql_str[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            chunk = sql_str[start:i]
            out.append(chunk.replace("%%", "%") if "%%" in chunk else chunk)
        elif ch == "%" and i + 1 < n:
            nxt = sql_str[i + 1]
            if nxt == "s" and p_idx < p_len:
                out.append(_quote_pg_debug_literal(params_seq[p_idx]))
                p_idx += 1
                i += 2
            elif nxt == "%":
                out.append("%")
                i += 2
            else:
                out.append(ch)
                i += 1
        else:
            start = i
            i += 1
            while i < n and sql_str[i] not in ("'", '"', "%"):
                i += 1
            out.append(sql_str[start:i])
    return "".join(out)


def _quote_sqlite_debug_param(value: Any) -> str | None:
    if value is None:
        return "NULL"
    vt = type(value)
    if vt is str:
        if "\x00" in value:
            return None
        return "'" + value.replace("'", "''") + "'"
    if vt is int:
        if -9223372036854775808 <= value <= 9223372036854775807:
            return str(value)
        return None
    if vt is bool:
        return "1" if value else "0"
    if vt is bytes:
        return "X'" + value.hex().upper() + "'"
    return None


def _substitute_sqlite_debug_sql(sql_str: str, quoted_params: tuple[str, ...]) -> str:
    out: list[str] = []
    i = 0
    n = len(sql_str)
    p_idx = 0
    p_len = len(quoted_params)
    while i < n:
        ch = sql_str[i]
        if ch == "'" or ch == '"':
            quote = ch
            start = i
            i += 1
            while i < n:
                if sql_str[i] == quote:
                    if i + 1 < n and sql_str[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            chunk = sql_str[start:i]
            out.append(chunk.replace("%%", "%") if "%%" in chunk else chunk)
        elif ch == "%" and i + 1 < n:
            nxt = sql_str[i + 1]
            if nxt == "s" and p_idx < p_len:
                out.append(quoted_params[p_idx])
                p_idx += 1
                i += 2
            elif nxt == "%":
                out.append("%")
                i += 2
            else:
                out.append(ch)
                i += 1
        else:
            start = i
            i += 1
            while i < n and sql_str[i] not in ("'", '"', "%"):
                i += 1
            out.append(sql_str[start:i])
    return "".join(out)


def _format_sqlite_debug_sql(conn: Any, sql_str: str, params: Any) -> str:
    if not params:
        return sql_str
    if type(conn.ops).last_executed_query is _STOCK_SQLITE_LAST_EXECUTED_QUERY:
        if isinstance(params, (tuple, list)):
            quoted: list[str] = []
            for p in params:
                qp = _quote_sqlite_debug_param(p)
                if qp is None:
                    break
                quoted.append(qp)
            else:
                quoted_t = tuple(quoted)
                try:
                    return sql_str % quoted_t
                except (TypeError, ValueError):
                    return _substitute_sqlite_debug_sql(sql_str, quoted_t)
        elif isinstance(params, Mapping):
            quoted_map: dict[Any, str] = {}
            for k, v in params.items():
                qp = _quote_sqlite_debug_param(v)
                if qp is None:
                    break
                quoted_map[k] = qp
            else:
                try:
                    return sql_str % quoted_map
                except (TypeError, ValueError):
                    pass
    if conn.connection is None:
        conn.ensure_connection()
    try:
        return conn.ops.last_executed_query(None, sql_str, params)
    except (TypeError, ValueError):
        if isinstance(params, (tuple, list)) and hasattr(
            conn.ops, "_quote_params_for_last_executed_query"
        ):
            quoted_db = conn.ops._quote_params_for_last_executed_query(params)
            return _substitute_sqlite_debug_sql(sql_str, tuple(quoted_db))
        return sql_str


def _is_stock_pg_last_executed_query(ops_cls: type) -> bool:
    fn = getattr(ops_cls, "last_executed_query", None)
    if _STOCK_PG_LAST_EXECUTED_QUERY is not None and fn is _STOCK_PG_LAST_EXECUTED_QUERY:
        return True
    return (
        isinstance(fn, types.FunctionType)
        and getattr(fn, "__module__", None) == "stochelo.backends.postgresql.base"
        and getattr(fn, "__qualname__", None) == "RustPgOperations.last_executed_query"
        and getattr(fn, "__wrapped__", None) is None
        and fn.__closure__ is None
    )


def _format_debug_sql(conn: Any, sql_str: str, params: Any) -> str:
    vendor = conn.vendor
    if vendor == "sqlite":
        return _format_sqlite_debug_sql(conn, sql_str, params)
    if vendor == "postgresql":
        if _is_stock_pg_last_executed_query(type(conn.ops)):
            return _format_pg_debug_sql(sql_str, params)
        return conn.ops.last_executed_query(None, sql_str, params)
    return conn.ops.last_executed_query(None, sql_str, params)


def _record_debug_query(
    conn: Any,
    sql_str: str,
    params: Any,
    duration: float,
    *,
    formatted_sql: str | None = None,
) -> None:
    if formatted_sql is None:
        formatted_sql = _format_debug_sql(conn, sql_str, params)
    conn.queries_log.append(
        {
            "sql": formatted_sql,
            "time": "%.3f" % duration,
        }
    )
    if _DB_BACKENDS_LOGGER.isEnabledFor(_LOGGING_DEBUG):
        _DB_BACKENDS_LOGGER.debug(
            "(%.3f) %s; args=%s; alias=%s",
            duration,
            formatted_sql,
            params,
            conn.alias,
            extra={
                "duration": duration,
                "sql": formatted_sql,
                "params": params,
                "alias": conn.alias,
            },
        )


def _is_cursor_wrapper_instrumented(many: bool = False) -> bool:
    global _STOCK_CURSOR_WRAPPER_EXECUTE, _STOCK_CURSOR_WRAPPER_EXECUTEMANY
    global _STOCK_CURSOR_WRAPPER__EXECUTE, _STOCK_CURSOR_WRAPPER__EXECUTEMANY
    if not many:
        cur_exec = _DjangoCursorWrapper.execute
        if cur_exec is not _STOCK_CURSOR_WRAPPER_EXECUTE:
            if _STOCK_CURSOR_WRAPPER_EXECUTE is None and _is_stock_cursor_wrapper_method(
                cur_exec, "CursorWrapper.execute"
            ):
                _STOCK_CURSOR_WRAPPER_EXECUTE = cur_exec
            else:
                return True
        cur_inner = _DjangoCursorWrapper._execute
        if cur_inner is not _STOCK_CURSOR_WRAPPER__EXECUTE:
            if _STOCK_CURSOR_WRAPPER__EXECUTE is None and _is_stock_cursor_wrapper_method(
                cur_inner, "CursorWrapper._execute"
            ):
                _STOCK_CURSOR_WRAPPER__EXECUTE = cur_inner
            else:
                return True
        return False

    cur_exec = _DjangoCursorWrapper.executemany
    if cur_exec is not _STOCK_CURSOR_WRAPPER_EXECUTEMANY:
        if _STOCK_CURSOR_WRAPPER_EXECUTEMANY is None and _is_stock_cursor_wrapper_method(
            cur_exec, "CursorWrapper.executemany"
        ):
            _STOCK_CURSOR_WRAPPER_EXECUTEMANY = cur_exec
        else:
            return True
    cur_inner = _DjangoCursorWrapper._executemany
    if cur_inner is not _STOCK_CURSOR_WRAPPER__EXECUTEMANY:
        if _STOCK_CURSOR_WRAPPER__EXECUTEMANY is None and _is_stock_cursor_wrapper_method(
            cur_inner, "CursorWrapper._executemany"
        ):
            _STOCK_CURSOR_WRAPPER__EXECUTEMANY = cur_inner
        else:
            return True
    return False


def _get_unified_session_fast(conn: Any) -> Any | None:
    if _is_async_unsafe_active():
        return None
    if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS:
        guard_sync_query(_unwrap_conn(conn))
    if (
        _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
        or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
    ) and _is_cursor_wrapper_instrumented():
        return None
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    cdict = conn.__dict__
    if _has_cursor_override(conn, cdict) or not apps.ready:
        return None
    session = cdict.get("_stochelo_rust_session")
    if session is None:
        if not getattr(conn, "_stochelo_is_unified_backend", False):
            return None
        if conn.force_debug_cursor or conn.execute_wrappers:
            return None
        wrapped = _OBJ_GETATTR(settings, "_wrapped")
        if (
            wrapped is not _EMPTY_SETTING
            and getattr(type(conn), "queries_logged", None) is _BASE_QUERIES_LOGGED_PROP
        ):
            if wrapped.DEBUG:
                return None
        elif conn.queries_logged:
            return None
        if conn._thread_ident != _THREAD_GET_IDENT():
            conn.validate_thread_sharing()
        if conn.health_check_enabled and not conn.health_check_done:
            conn.close_if_health_check_failed()
        if conn.connection is None:
            conn.ensure_connection()
        if conn.needs_rollback:
            conn.validate_no_broken_transaction()
        session = cdict.get("_stochelo_rust_session")
        if session is not None and _session_fallback_reason(session, conn):
            return None
        return session
    if conn.force_debug_cursor or conn.execute_wrappers:
        return None
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if (
        wrapped is not _EMPTY_SETTING
        and getattr(type(conn), "queries_logged", None) is _BASE_QUERIES_LOGGED_PROP
    ):
        if wrapped.DEBUG:
            return None
    elif conn.queries_logged:
        return None
    if conn._thread_ident != _THREAD_GET_IDENT():
        conn.validate_thread_sharing()
    if conn.health_check_enabled and not conn.health_check_done:
        conn.close_if_health_check_failed()
        session = cdict.get("_stochelo_rust_session")
    if cdict.get("connection") is None:
        conn.ensure_connection()
        session = cdict.get("_stochelo_rust_session")
    if conn.needs_rollback:
        conn.validate_no_broken_transaction()
    if session is not None and _session_fallback_reason(session, conn):
        return None
    return session


def _unwrap_conn(conn: Any) -> Any:
    if type(conn) is _ConnectionProxy:
        return conn._connections[conn._alias]
    return conn


class _DirectWireLazyPgQuery:
    __slots__ = ("_cursor",)

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    @property
    def query(self) -> bytes | None:
        lq = self._cursor.last_query
        if lq is None:
            return None
        return lq.encode("utf-8")


class _DirectWireCursorShim:
    __slots__ = (
        "db",
        "connection",
        "cursor",
        "rowcount",
        "description",
        "query",
        "_last_query",
        "_eff_sql",
        "_eff_params",
        "_debug_logged",
        "lastrowid",
        "statusmessage",
        "arraysize",
        "closed",
        "name",
        "_query",
    )

    def __init__(
        self, conn: Any, sql: str | None = None, *, debug_logged: bool = False
    ) -> None:
        self.db = conn
        self.connection = conn
        self.cursor = self
        self.rowcount: int = -1
        self.description: Any = None
        self.query: str | None = sql
        self._last_query: str | None = None if debug_logged else sql
        self._eff_sql: str | None = None
        self._eff_params: Any = None
        self._debug_logged: bool = debug_logged
        self.lastrowid: Any = None
        self.statusmessage: str | None = None
        self.arraysize: int = 1
        self.closed: bool = False
        self.name: str | None = None
        self._query: Any = None

    @property
    def last_query(self) -> str | None:
        if self._last_query is None and self._debug_logged and self._eff_sql is not None:
            if self.db.vendor == "postgresql":
                self._last_query = _format_pg_debug_sql(self._eff_sql, self._eff_params)
            else:
                self._last_query = self._eff_sql
        return self._last_query

    @last_query.setter
    def last_query(self, value: str | None) -> None:
        self._last_query = value

    def _record_executed(self, eff_sql: Any, eff_params: Any) -> None:
        if isinstance(eff_sql, str):
            self.query = eff_sql
            if self._debug_logged:
                self._eff_sql = eff_sql
                self._eff_params = eff_params
                self._last_query = None
                if self.db.vendor == "postgresql":
                    self._query = _DirectWireLazyPgQuery(self)
            else:
                self._last_query = eff_sql


class _DirectWireSpanCursor:
    __slots__ = (
        "db",
        "connection",
        "rowcount",
        "description",
        "query",
        "_last_query",
        "_eff_sql",
        "_eff_params",
        "_debug_logged",
        "lastrowid",
        "statusmessage",
        "arraysize",
        "closed",
        "name",
        "_query",
        "_exec_fn",
    )

    def __init__(
        self,
        conn: Any,
        sql: str | None,
        exec_fn: Callable[[Any, Any, bool], Any],
        *,
        debug_logged: bool = False,
    ) -> None:
        self.db = conn
        self.connection = conn
        self.rowcount: int = -1
        self.description: Any = None
        self.query: str | None = sql
        self._last_query: str | None = None if debug_logged else sql
        self._eff_sql: str | None = None
        self._eff_params: Any = None
        self._debug_logged: bool = debug_logged
        self.lastrowid: Any = None
        self.statusmessage: str | None = None
        self.arraysize: int = 1
        self.closed: bool = False
        self.name: str | None = None
        self._query: Any = None
        self._exec_fn = exec_fn

    @property
    def last_query(self) -> str | None:
        if self._last_query is None and self._debug_logged and self._eff_sql is not None:
            if self.db.vendor == "postgresql":
                self._last_query = _format_pg_debug_sql(self._eff_sql, self._eff_params)
            else:
                self._last_query = self._eff_sql
        return self._last_query

    @last_query.setter
    def last_query(self, value: str | None) -> None:
        self._last_query = value

    def _record_executed(self, eff_sql: Any, eff_params: Any) -> None:
        if isinstance(eff_sql, str):
            self.query = eff_sql
            if self._debug_logged:
                self._eff_sql = eff_sql
                self._eff_params = eff_params
                self._last_query = None
                if self.db.vendor == "postgresql":
                    self._query = _DirectWireLazyPgQuery(self)
            else:
                self._last_query = eff_sql

    def execute(self, sql: Any, params: Any = None) -> Any:
        return self._exec_fn(sql, params, False)

    def executemany(self, sql: Any, param_list: Any) -> Any:
        return self._exec_fn(sql, param_list, True)

    def close(self) -> None:
        self.closed = True


class DirectWireCursorWrapper(_DjangoCursorWrapper):
    pass


class DirectWireCursorDebugWrapper(_DjangoCursorDebugWrapper, DirectWireCursorWrapper):
    pass


if _DjangoPgCursorDebugWrapper is not None:

    class DirectWirePgCursorDebugWrapper(
        _DjangoPgCursorDebugWrapper, DirectWireCursorWrapper
    ):
        pass

else:
    DirectWirePgCursorDebugWrapper = DirectWireCursorDebugWrapper


def _exec_raw_cursor_bypass_wrappers(
    conn: Any,
    sql: Any,
    params: Any,
    many: bool,
    fetch_mode: str,
    shim: Any = None,
) -> Any:
    with conn.cursor() as cursor:
        if many:
            if isinstance(cursor, _DjangoCursorWrapper):
                if _STOCK_CURSOR_WRAPPER__EXECUTEMANY is not None:
                    _STOCK_CURSOR_WRAPPER__EXECUTEMANY(cursor, sql, params)
                else:
                    conn.validate_no_broken_transaction()
                    with conn.wrap_database_errors:
                        cursor.cursor.executemany(sql, params)
            else:
                exec_many = getattr(cursor, "_executemany", cursor.executemany)
                exec_many(sql, params)
        else:
            if isinstance(cursor, _DjangoCursorWrapper):
                if _STOCK_CURSOR_WRAPPER__EXECUTE is not None:
                    _STOCK_CURSOR_WRAPPER__EXECUTE(cursor, sql, params)
                else:
                    conn.validate_no_broken_transaction()
                    with conn.wrap_database_errors:
                        if params is None:
                            cursor.cursor.execute(sql)
                        else:
                            cursor.cursor.execute(sql, params)
            else:
                exec_one = getattr(cursor, "_execute", cursor.execute)
                exec_one(sql, params)
        if shim is not None:
            shim.rowcount = cursor.rowcount
            shim.description = cursor.description
            shim.lastrowid = getattr(cursor, "lastrowid", None)
            shim.statusmessage = getattr(cursor, "statusmessage", None)
            raw_cur = getattr(cursor, "cursor", cursor)
            raw_q = getattr(raw_cur, "_query", None)
            if raw_q is not None:
                shim._query = raw_q
            raw_lq = getattr(raw_cur, "last_query", None)
            if raw_lq is not None:
                shim.last_query = raw_lq
        if fetch_mode == "all":
            return cursor.fetchall()
        if fetch_mode == "one":
            return cursor.fetchone()
        if fetch_mode == "write_rowcount":
            return (cursor.rowcount, None)
        if fetch_mode == "write_returning_single":
            row = cursor.fetchone()
            return (cursor.rowcount, row[0] if row is not None else None)
        if fetch_mode == "write_returning_all":
            return cursor.fetchall()
        return None


def run_with_execute_wrappers(
    conn: Any,
    sql: str,
    params: tuple[Any, ...],
    many: bool,
    rust_executor: Callable[[str, tuple[Any, ...]], Any],
    *,
    fallback_executor: Callable[[Any, Any, bool, Any], Any] | None = None,
    rowcount_fn: Callable[[Any], int] | None = None,
    queries_logged: bool | None = None,
) -> tuple[str, Any]:
    conn = _unwrap_conn(conn)
    wrappers = conn.execute_wrappers
    if not many:
        cursor_instrumented = (
            _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
            or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
        ) and _is_cursor_wrapper_instrumented(many=False)
    else:
        cursor_instrumented = _is_cursor_wrapper_instrumented(many=True)
    if queries_logged is None:
        queries_logged = is_debug_or_logged(conn)
    debug_instrumented = (
        _is_debug_cursor_wrapper_instrumented(conn, many=many)
        if queries_logged
        else False
    )
    if not wrappers and not cursor_instrumented and not debug_instrumented:
        if not queries_logged:
            try:
                res = rust_executor(sql, params)
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if res is None:
                return "miss", None
            return "wire", res
        start = time.monotonic()
        should_log = True
        try:
            if conn.needs_rollback:
                conn.validate_no_broken_transaction()
            try:
                res = rust_executor(sql, params)
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if res is None:
                should_log = False
                return "miss", None
            return "wire", res
        finally:
            if should_log:
                duration = time.monotonic() - start
                if many:
                    try:
                        times: Any = len(params)
                    except TypeError:
                        times = "?"
                    _record_debug_query(
                        conn, sql, params, duration, formatted_sql="%s times: %s" % (times, sql)
                    )
                else:
                    _record_debug_query(conn, sql, params, duration)

    def _execute(eff_sql, eff_params, eff_many, cursor):
        unchanged = not eff_many and eff_sql is sql and eff_params is params
        if unchanged:
            try:
                result = rust_executor(sql, params)
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if result is not None:
                if rowcount_fn is not None:
                    cursor.rowcount = rowcount_fn(result)
                return "wire", result
        if fallback_executor is None:
            return "miss", None
        result = fallback_executor(eff_sql, eff_params, bool(eff_many), cursor)
        if (
            not unchanged
            and not eff_many
            and isinstance(eff_sql, str)
            and (eff_params is None or isinstance(eff_params, (tuple, list)))
            and getattr(conn, "_stochelo_rust_session", None) is not None
        ):
            _WIRE_EXEC_INC()
        else:
            _WIRE_TELEMETRY.record_fallback("wrapper_mutated_fallback")
        return "fallback", result

    if cursor_instrumented or debug_instrumented:
        state: list[Any] = [False, "short_circuit", None]

        def _exec_direct(eff_sql: Any, eff_params: Any, eff_many: bool) -> Any:
            state[0] = True
            if conn.needs_rollback:
                conn.validate_no_broken_transaction()
            span_cursor._record_executed(eff_sql, eff_params)
            state[1], state[2] = _execute(eff_sql, eff_params, eff_many, span_cursor)
            return None

        span_cursor = _DirectWireSpanCursor(conn, sql, _exec_direct, debug_logged=queries_logged)
        if queries_logged:
            wrapper_cls: Any = (
                DirectWirePgCursorDebugWrapper
                if conn.vendor == "postgresql"
                else DirectWireCursorDebugWrapper
            )
            wrapper = wrapper_cls(span_cursor, conn)
            if debug_instrumented:
                if conn.vendor == "sqlite" and conn.connection is None:
                    conn.ensure_connection()
                if many:
                    wrapper_ret = wrapper.executemany(sql, params)
                else:
                    wrapper_ret = wrapper.execute(sql, params)
            else:
                start = time.monotonic()
                try:
                    if many:
                        wrapper_ret = super(_DjangoCursorDebugWrapper, wrapper).executemany(
                            sql, params
                        )
                    else:
                        wrapper_ret = super(_DjangoCursorDebugWrapper, wrapper).execute(
                            sql, params
                        )
                finally:
                    if state[1] != "miss":
                        duration = time.monotonic() - start
                        if many:
                            log_sql = (
                                span_cursor._eff_sql
                                if (state[0] and conn.vendor == "postgresql" and span_cursor._eff_sql is not None)
                                else sql
                            )
                            log_params = (
                                span_cursor._eff_params
                                if (state[0] and conn.vendor == "postgresql" and span_cursor._eff_sql is not None)
                                else params
                            )
                            try:
                                times_a: Any = len(log_params)
                            except TypeError:
                                times_a = "?"
                            _record_debug_query(
                                conn,
                                str(log_sql),
                                log_params,
                                duration,
                                formatted_sql="%s times: %s" % (times_a, log_sql),
                            )
                        elif state[0] and conn.vendor == "postgresql":
                            fmt_lq = span_cursor.last_query
                            _record_debug_query(
                                conn,
                                str(span_cursor._eff_sql if span_cursor._eff_sql is not None else sql),
                                span_cursor._eff_params if span_cursor._eff_sql is not None else params,
                                duration,
                                formatted_sql=fmt_lq if isinstance(fmt_lq, str) else None,
                            )
                        else:
                            _record_debug_query(conn, str(sql), params, duration)
        else:
            wrapper = DirectWireCursorWrapper(span_cursor, conn)
            if many:
                wrapper_ret = wrapper.executemany(sql, params)
            else:
                wrapper_ret = wrapper.execute(sql, params)
        if not state[0]:
            return "short_circuit", wrapper_ret
        return state[1], state[2]

    shim = _DirectWireCursorShim(conn, sql, debug_logged=queries_logged)
    context: dict[str, Any] = {"connection": conn, "cursor": shim}
    state = [False, "short_circuit", None]
    eff_info: list[Any] = [sql, params]

    def _base_exec(eff_sql: Any, eff_params: Any, eff_many: Any = None, eff_context: Any = None) -> Any:
        state[0] = True
        if conn.needs_rollback:
            conn.validate_no_broken_transaction()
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
        state[1], state[2] = _execute(eff_sql, eff_params, many, shim)
        if eff_cursor is not shim:
            try:
                eff_cursor.rowcount = shim.rowcount
            except Exception:
                pass
        return shim if state[1] != "miss" else None

    executor: Any = _base_exec
    for wrapper in reversed(tuple(wrappers)):
        executor = functools.partial(wrapper, executor)
    if queries_logged:
        start = time.monotonic()
        try:
            wrapper_ret = executor(sql, params, many, context)
        finally:
            if state[1] != "miss":
                duration = time.monotonic() - start
                if many:
                    log_sql = eff_info[0] if (state[0] and conn.vendor == "postgresql") else sql
                    log_params = eff_info[1] if (state[0] and conn.vendor == "postgresql") else params
                    try:
                        times_w: Any = len(log_params)
                    except TypeError:
                        times_w = "?"
                    _record_debug_query(
                        conn,
                        str(log_sql),
                        log_params,
                        duration,
                        formatted_sql="%s times: %s" % (times_w, log_sql),
                    )
                elif state[0] and conn.vendor == "postgresql":
                    fmt_sql = shim.last_query
                    _record_debug_query(
                        conn,
                        str(eff_info[0]),
                        eff_info[1],
                        duration,
                        formatted_sql=fmt_sql if isinstance(fmt_sql, str) else None,
                    )
                else:
                    _record_debug_query(conn, str(sql), params, duration)
    else:
        wrapper_ret = executor(sql, params, many, context)
    if not state[0]:
        return "short_circuit", wrapper_ret
    return state[1], state[2]


def _get_unified_session_for_write(conn: Any) -> Any | None:
    conn = _unwrap_conn(conn)
    if (
        not is_debug_or_logged(conn)
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        return _get_unified_session_fast(conn)
    if not _is_unified_conn(conn):
        return None
    session, reason = _resolve_unified_session(conn)
    if reason is not None or session is None:
        return None
    return session


def _resolve_unified_session(conn: Any) -> tuple[Any | None, str | None]:
    if _is_async_unsafe_active():
        return None, "async_context_unsafe"
    if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS:
        guard_sync_query(_unwrap_conn(conn))
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    queries_logged = is_debug_or_logged(conn)
    if queries_logged and _is_make_debug_cursor_overridden(conn):
        return None, "debug_cursor_overridden"
    cdict = conn.__dict__
    if _has_cursor_override(conn, cdict):
        return None, "cursor_method_overridden"
    if not apps.ready:
        return None, "apps_not_ready"
    if conn._thread_ident != _THREAD_GET_IDENT():
        conn.validate_thread_sharing()
    if conn.health_check_enabled and not conn.health_check_done:
        conn.close_if_health_check_failed()
    if cdict.get("connection") is None:
        conn.ensure_connection()
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
        and conn.needs_rollback
    ):
        conn.validate_no_broken_transaction()
    session = cdict.get("_stochelo_rust_session")
    if session is None:
        if conn.vendor == "sqlite":
            options = conn.settings_dict.get("OPTIONS")
            if options and options.get("factory") is not None:
                return None, "sqlite_custom_factory"
        return None, "missing_unified_session"
    reason = _session_fallback_reason(session, conn)
    if reason is not None:
        return None, reason
    if (
        queries_logged
        and not conn.needs_rollback
        and type(session) is RustPgSession
        and session.pending_savepoint_count
    ):
        with conn.wrap_database_errors:
            session.flush_pending_control()
    return session, None


def _resolve_wire_pg_prepare_threshold(conn: Any) -> int | None:
    if conn.vendor != "postgresql":
        return 0
    threshold, err = resolve_pg_prepare_threshold(conn.settings_dict)
    if err is not None:
        return 0
    return threshold


def _has_database_transaction(conn: Any) -> bool:
    raw = conn.connection
    if raw is None:
        return False
    if conn.vendor == "sqlite":
        return bool(getattr(raw, "in_transaction", False))
    if conn.vendor == "postgresql":
        return bool(getattr(getattr(raw, "info", None), "transaction_status", 0))
    return False


def _resolve_wire_target(conn: Any) -> tuple[str | None, str | None, str | None]:
    if _is_async_unsafe_active():
        return None, None, "async_context_unsafe"
    if _ACTIVE_ASYNC_TX.get() or _SYNC_WORKER_TRANSACTIONS:
        guard_sync_query(_unwrap_conn(conn))
    vendor = conn.vendor
    if vendor not in ("sqlite", "postgresql"):
        return None, None, "unsupported_vendor"

    if conn.in_atomic_block:
        return None, None, "in_atomic_block"

    if _has_cursor_override(conn, conn.__dict__):
        return None, None, "cursor_method_overridden"

    if conn.connection is not None:
        if not conn.autocommit:
            return None, None, "autocommit_disabled"
    elif not conn.get_autocommit():
        return None, None, "autocommit_disabled"

    if _has_database_transaction(conn):
        return None, None, "active_transaction"

    if is_debug_or_logged(conn) and _is_make_debug_cursor_overridden(conn):
        return None, None, "debug_cursor_overridden"

    if not apps.ready:
        return None, None, "apps_not_ready"

    settings_dict = conn.settings_dict
    if vendor == "sqlite":
        options = settings_dict.get("OPTIONS")
        if options and options.get("factory") is not None:
            return None, None, "sqlite_custom_factory"
        if _sqlite_requires_cursor(conn):
            return None, None, "sqlite_custom_types"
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
        if not _SHARED_SQLITE:
            return None, None, "separate_sqlite_runtime"
        if connection_has_pending_rows(conn):
            return None, None, "sqlite_pending_cursor"
        return "sqlite", path_str, None

    if pg_requires_cursor(conn):
        return None, None, "pg_custom_factory"
    dsn, err = resolve_pg_pool_dsn(conn)
    if err is not None or dsn is None:
        return None, None, err
    _, pt_err = resolve_pg_prepare_threshold(settings_dict)
    if pt_err is not None:
        return None, None, pt_err
    return "postgresql", dsn, None


def _is_standard_field(field: Any) -> bool:
    return type(field).__module__.startswith("django.db.models.fields")


def _get_active_tz() -> Any:
    if _TZ_CVAR_GET is not None:
        raw = _TZ_CVAR_GET(None)
        if raw is None:
            return None
        if _TZ_STORAGE_CLS is not None and type(raw) is _TZ_STORAGE_CLS:
            if raw.thread_id != _THREAD_GET_IDENT():
                return None
            return raw.data.get("value")
        if type(raw) is dict:
            return raw.get("value")
    return getattr(_TZ_ACTIVE, "value", None)


def _wire_tz_cache_key(conn: Any) -> tuple[Any, ...]:
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if wrapped is not _EMPTY_SETTING:
        use_tz = bool(wrapped.USE_TZ)
        default_tz_name = wrapped.TIME_ZONE
    else:
        use_tz = bool(settings.USE_TZ)
        default_tz_name = settings.TIME_ZONE
    vendor = conn.vendor
    cdict = getattr(conn, "__dict__", _EMPTY_DICT)
    if not use_tz:
        if vendor == "sqlite":
            return _SQLITE_NO_TZ_KEY
        if vendor == "postgresql":
            session = cdict.get("_stochelo_rust_session")
            if type(session) is RustPgSession:
                if (
                    session.tz_is_utc
                    and default_tz_name == "UTC"
                    and getattr(type(conn), "timezone_name", None) is _BASE_TIMEZONE_NAME_PROP
                    and cdict.get("timezone_name", "UTC") == "UTC"
                    and conn.settings_dict.get("TIME_ZONE") is None
                ):
                    return _PG_NO_TZ_UTC_KEY
                conn_tz_name = conn.timezone_name
                if session.tz_is_utc and conn_tz_name == "UTC":
                    return _PG_NO_TZ_UTC_KEY
                sess_tz = "UTC" if session.tz_is_utc else session.parameter_status("TimeZone")
                return ("postgresql", False, (conn_tz_name, sess_tz), None)
            tz_name = conn.timezone_name
            active = _ACTIVE_ASYNC_TX.get()
            if active:
                state = active.get(conn.alias)
                if state is not None and state.conn is conn and state.tx is not None:
                    session_zone = state.tx.time_zone
                    if session_zone and session_zone != tz_name:
                        return ("postgresql", False, (tz_name, session_zone), None)
            if tz_name == "UTC":
                return _PG_NO_TZ_UTC_KEY
            return ("postgresql", False, tz_name, None)
        return (vendor, False, None, None)

    active_tz = _get_active_tz()
    if active_tz is None and default_tz_name == "UTC":
        conn_tz = cdict.get("timezone")
        if conn_tz is _UTC or (
            conn_tz is None
            and getattr(type(conn), "timezone", None) is _BASE_TIMEZONE_PROP
            and conn.settings_dict.get("TIME_ZONE") is None
        ):
            if vendor == "sqlite":
                return _SQLITE_UTC_TZ_KEY
            if vendor == "postgresql":
                session = cdict.get("_stochelo_rust_session")
                if type(session) is not RustPgSession or session.tz_is_utc:
                    return _PG_UTC_TZ_KEY
                return ("postgresql", True, _UTC, "UTC", session.parameter_status("TimeZone"))
        cur_tz_name = "UTC"
    elif active_tz is None:
        cur_tz_name = timezone.get_default_timezone_name()
    else:
        cur_tz_name = active_tz.tzname(None) or str(active_tz)

    conn_tz = conn.timezone
    if vendor == "postgresql":
        session = cdict.get("_stochelo_rust_session")
        if type(session) is RustPgSession and not session.tz_is_utc:
            return (
                "postgresql",
                True,
                conn_tz,
                cur_tz_name,
                session.parameter_status("TimeZone"),
            )
    return (vendor, True, conn_tz, cur_tz_name)


def _sqlite_tz_is_utc(conn: Any, tz_key: tuple[Any, ...] | None = None) -> bool:
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    if conn.vendor != "sqlite":
        return False
    if tz_key is _SQLITE_UTC_TZ_KEY:
        return True
    if tz_key is _SQLITE_NO_TZ_KEY:
        return False
    if tz_key is not None:
        return bool(tz_key[1] and tz_key[2] == _UTC)
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
    if not use_tz:
        return False
    cdict = getattr(conn, "__dict__", _EMPTY_DICT)
    conn_tz = cdict.get("timezone")
    if conn_tz is _UTC:
        return True
    if conn_tz is None and getattr(type(conn), "timezone", None) is _BASE_TIMEZONE_PROP:
        return conn.settings_dict.get("TIME_ZONE") is None
    return conn.timezone == _UTC


def _wire_datetime_coercion(
    conn: Any, tz_key: tuple[Any, ...] | None = None
) -> int | None:
    if tz_key is _SQLITE_UTC_TZ_KEY or tz_key is _PG_UTC_TZ_KEY:
        return COERCE_DATETIME_UTC
    if tz_key is _SQLITE_NO_TZ_KEY or tz_key is _PG_NO_TZ_UTC_KEY:
        return COERCE_DATETIME_NAIVE
    if tz_key is None:
        tz_key = _wire_tz_cache_key(conn)
        if tz_key is _SQLITE_UTC_TZ_KEY or tz_key is _PG_UTC_TZ_KEY:
            return COERCE_DATETIME_UTC
        if tz_key is _SQLITE_NO_TZ_KEY or tz_key is _PG_NO_TZ_UTC_KEY:
            return COERCE_DATETIME_NAIVE
    if not tz_key[1]:
        if tz_key[0] == "postgresql":
            return None
        return COERCE_DATETIME_NAIVE
    if len(tz_key) > 4:
        return None
    if tz_key[2] != _UTC or tz_key[3] != "UTC":
        return None
    return COERCE_DATETIME_UTC


class _PgCursorParams(tuple):
    """Parameters that require the PostgreSQL cursor's adaptation and type information."""


class _PgClientParams(tuple):
    """Parameters that must stay together for psycopg to render the SQL literals."""


def pg_client_numeric_params(
    params: tuple[Any, ...] | list[Any], sources: tuple[Any, ...] | None = None
) -> tuple[Any, ...] | list[Any]:
    adjusted = None
    for index, value in enumerate(params):
        if sources is not None:
            source = sources[index]
            if type(source) is DeferredDbPrep and source.lookup_name in ("client_raw_sql", "order_by"):
                return _PgClientParams(params)
            if type(value) is float and math.isfinite(value):
                if adjusted is None:
                    adjusted = list(params)
                adjusted[index] = Decimal(str(value))
                continue
            if type(source) is not DeferredDbPrep or source.lookup_name != "lit":
                continue
        if type(value) is Decimal:
            if value.as_tuple().exponent != 0 or not I64_MIN <= value <= I64_MAX:
                continue
        elif sources is None or not isinstance(value, int) or type(value) is bool:
            continue
        if adjusted is None:
            adjusted = list(params)
        n = int(value)
        if I32_MIN <= n <= I32_MAX:
            from psycopg.types.numeric import Int4

            adjusted[index] = Int4(n)
        else:
            adjusted[index] = n
    return params if adjusted is None else tuple(adjusted)


def _resolve_wire_params(
    params: tuple[Any, ...] | list[Any], conn: Any, *, allow_client_binding: bool = False
) -> tuple[Any, ...] | None:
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
            if pt is float and p == 0 and math.copysign(1, p) < 0:
                break
            if pt not in fast_types and not (
                (pt is datetime.datetime and p.tzinfo is not None)
                or (pt is datetime.time and p.tzinfo is None)
            ):
                break
        else:
            return params_t
    resolved = resolve_db_params(params_t, conn)
    if type(resolved) is not tuple:
        resolved = tuple(resolved)
    if vendor == "sqlite" and resolved:
        for p in resolved:
            if type(p) in (
                list,
                tuple,
                datetime.date,
                datetime.datetime,
                datetime.time,
                datetime.timedelta,
                uuid.UUID,
            ):
                return None
    elif vendor == "postgresql" and resolved:
        if any(
            (type(source) is DeferredDbPrep and source.lookup_name == "raw_sql_array")
            or (type(value) is datetime.time and value.tzinfo is not None)
            for source, value in zip(params_t, resolved)
        ):
            return _PgCursorParams(resolved) if allow_client_binding else None
        if conn.settings_dict.get("OPTIONS", {}).get("server_side_binding") is not True:
            try:
                resolved = pg_client_numeric_params(resolved, params_t)
                if type(resolved) is _PgClientParams and not allow_client_binding:
                    return None
            except ImportError:
                return None
        wrapped = _OBJ_GETATTR(settings, "_wrapped")
        use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
        check_naive = (not use_tz and conn.timezone_name != "UTC") or use_tz
        if check_naive:
            def _contains_naive_dt(val: Any) -> bool:
                vt = type(val)
                if vt is datetime.datetime:
                    return val.tzinfo is None
                if vt is list or vt is tuple:
                    return any(_contains_naive_dt(el) for el in val)
                if hasattr(val, "isempty") and hasattr(val, "lower") and hasattr(val, "upper"):
                    if not val.isempty:
                        return _contains_naive_dt(val.lower) or _contains_naive_dt(val.upper)
                return False

            for p in resolved:
                if _contains_naive_dt(p):
                    if use_tz or not allow_client_binding:
                        return None
                    if type(p) is not datetime.datetime:
                        return _PgCursorParams(resolved)
    return resolved


try:
    from django.contrib.postgres.fields.ranges import RangeField as _PgRangeField
except Exception:
    _PgRangeField = None


def _safe_db_type(field: Any, conn: Any) -> str:
    try:
        raw = field.db_type(conn)
    except Exception:
        return ""
    return raw.strip().lower() if isinstance(raw, str) else ""


def _schema_has_tz_sensitive_hybrid(schema: ModelNativeSchema) -> bool:
    if schema.has_tz_sensitive_field:
        return True
    sdict = schema.__dict__
    cached = sdict.get("_wire_has_tz_hybrid")
    if cached is not None:
        return cached
    found = False
    for spec in schema.concrete_fields:
        fld = spec.field
        if spec.is_generated:
            tgt = getattr(fld, "output_field", None)
        else:
            tgt = fld.target_field if spec.is_foreign_key else fld
        if tgt is None:
            continue
        if isinstance(tgt, models.DateTimeField) or has_nested_datetime(tgt):
            found = True
            break
    sdict["_wire_has_tz_hybrid"] = found
    return found


def _apply_row_converters_fast(
    rows: list[tuple[Any, ...]],
    converters: tuple[tuple[int, Any, list[Any]], ...] | list[tuple[int, Any, list[Any]]],
    conn: Any,
) -> list[tuple[Any, ...]]:
    if not converters or not rows:
        return rows
    if len(converters) == 1:
        col_idx, col_expr, conv_fns = converters[0]
        if len(conv_fns) == 1:
            fn = conv_fns[0]
            nxt = col_idx + 1
            return [
                (*row[:col_idx], fn(row[col_idx], col_expr, conn), *row[nxt:])
                for row in rows
            ]
    return apply_row_converters(rows, list(converters), conn)


def _apply_flat_converters_fast(
    values: list[Any],
    converter: tuple[int, Any, list[Any]],
    conn: Any,
) -> list[Any]:
    if not values:
        return values
    _, col_expr, conv_fns = converter
    if len(conv_fns) == 1:
        fn = conv_fns[0]
        return [fn(val, col_expr, conn) for val in values]
    out: list[Any] = []
    for val in values:
        for fn in conv_fns:
            val = fn(val, col_expr, conn)
        out.append(val)
    return out


def _apply_values_dict_converters_fast(
    dicts: list[dict[str, Any]],
    keys: tuple[str, ...] | list[str],
    converters: tuple[tuple[int, Any, list[Any]], ...] | list[tuple[int, Any, list[Any]]],
    conn: Any,
) -> list[dict[str, Any]]:
    if not converters or not dicts:
        return dicts
    for col_idx, col_expr, conv_fns in converters:
        key = keys[col_idx]
        if len(conv_fns) == 1:
            fn = conv_fns[0]
            for d in dicts:
                d[key] = fn(d[key], col_expr, conn)
        else:
            for d in dicts:
                val = d[key]
                for fn in conv_fns:
                    val = fn(val, col_expr, conn)
                d[key] = val
    return dicts


def _apply_model_attr_converters_fast(
    objs: list[Any],
    attnames: tuple[str, ...],
    converters: tuple[tuple[int, Any, list[Any]], ...] | list[tuple[int, Any, list[Any]]],
    conn: Any,
) -> list[Any]:
    if not converters or not objs:
        return objs
    for col_idx, col_expr, conv_fns in converters:
        att = attnames[col_idx]
        if len(conv_fns) == 1:
            fn = conv_fns[0]
            for obj in objs:
                d = obj.__dict__
                d[att] = fn(d[att], col_expr, conn)
        else:
            for obj in objs:
                d = obj.__dict__
                val = d[att]
                for fn in conv_fns:
                    val = fn(val, col_expr, conn)
                d[att] = val
    return objs


def _build_rel_attr_converter_plan(
    base_attnames: tuple[str, ...],
    rel_specs: list[tuple[str, tuple[str, ...], int, int, int | None]],
    converters: tuple[tuple[int, Any, list[Any]], ...] | list[tuple[int, Any, list[Any]]],
) -> tuple[
    bool,
    tuple[tuple[str, Any, list[Any]], ...],
    tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...],
]:
    if not converters:
        return True, (), ()
    pk_offsets = {pk_off for _, _, _, pk_off, _ in rel_specs}
    for col_idx, _, _ in converters:
        if col_idx in pk_offsets:
            return False, (), ()

    base_len = len(base_attnames)
    base_mapped: list[tuple[str, Any, list[Any]]] = []
    paths: list[tuple[str, ...]] = []
    for cache_name, _t_attnames, _col_start, _pk_off, parent_rel_idx in rel_specs:
        if parent_rel_idx is None:
            paths.append((cache_name,))
        else:
            paths.append(paths[parent_rel_idx] + (cache_name,))

    rel_convs_by_idx: dict[int, list[tuple[str, Any, list[Any]]]] = {}
    for col_idx, col_expr, conv_fns in converters:
        if col_idx < base_len:
            base_mapped.append((base_attnames[col_idx], col_expr, conv_fns))
            continue
        matched = False
        for r_idx, (_cn, t_attnames, col_start, _pk_off, _p_idx) in enumerate(rel_specs):
            if col_start <= col_idx < col_start + len(t_attnames):
                rel_convs_by_idx.setdefault(r_idx, []).append(
                    (t_attnames[col_idx - col_start], col_expr, conv_fns)
                )
                matched = True
                break
        if not matched:
            return False, (), ()

    rel_mapped = tuple(
        (paths[r_idx], tuple(convs))
        for r_idx, convs in sorted(rel_convs_by_idx.items())
    )
    return True, tuple(base_mapped), rel_mapped


def _apply_model_and_rel_attr_converters_fast(
    objs: list[Any],
    base_mapped: tuple[tuple[str, Any, list[Any]], ...],
    rel_mapped: tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...],
    conn: Any,
) -> list[Any]:
    if not objs:
        return objs
    for att, col_expr, conv_fns in base_mapped:
        if len(conv_fns) == 1:
            fn = conv_fns[0]
            for obj in objs:
                d = obj.__dict__
                d[att] = fn(d[att], col_expr, conn)
        else:
            for obj in objs:
                d = obj.__dict__
                val = d[att]
                for fn in conv_fns:
                    val = fn(val, col_expr, conn)
                d[att] = val
    for cache_path, attr_convs in rel_mapped:
        if len(cache_path) == 1:
            c0 = cache_path[0]
            if len(attr_convs) == 1 and len(attr_convs[0][2]) == 1:
                att, col_expr, (fn,) = attr_convs[0]
                for obj in objs:
                    rel_obj = obj._state.fields_cache.get(c0)
                    if rel_obj is not None:
                        d = rel_obj.__dict__
                        d[att] = fn(d[att], col_expr, conn)
            else:
                rel_dicts = [
                    rel_obj.__dict__
                    for obj in objs
                    if (rel_obj := obj._state.fields_cache.get(c0)) is not None
                ]
                for att, col_expr, conv_fns in attr_convs:
                    if len(conv_fns) == 1:
                        fn = conv_fns[0]
                        for d in rel_dicts:
                            d[att] = fn(d[att], col_expr, conn)
                    else:
                        for d in rel_dicts:
                            val = d[att]
                            for fn in conv_fns:
                                val = fn(val, col_expr, conn)
                            d[att] = val
        else:
            rel_dicts = []
            for obj in objs:
                cur = obj
                for step in cache_path:
                    cur = cur._state.fields_cache.get(step)
                    if cur is None:
                        break
                if cur is not None:
                    rel_dicts.append(cur.__dict__)
            for att, col_expr, conv_fns in attr_convs:
                if len(conv_fns) == 1:
                    fn = conv_fns[0]
                    for d in rel_dicts:
                        d[att] = fn(d[att], col_expr, conn)
                else:
                    for d in rel_dicts:
                        val = d[att]
                        for fn in conv_fns:
                            val = fn(val, col_expr, conn)
                        d[att] = val
    return objs


def _needs_session_timezone(
    spec: FieldSpec, conn: Any, tz_key: tuple[Any, ...] | None = None
) -> bool:
    return (
        has_nested_datetime(spec.field)
        and _wire_datetime_coercion(conn, tz_key) != COERCE_DATETIME_UTC
    )


def _can_describe_pg_columns(conn: Any) -> bool:
    if conn.vendor != "postgresql" or _resolve_wire_pg_prepare_threshold(conn) != 0:
        return False
    options = conn.settings_dict.get("OPTIONS") or {}
    capacity = options.get("max_prepared_statements")
    if capacity is None:
        from stochelo.apps import get_pg_max_prepared_statements

        capacity = get_pg_max_prepared_statements()
    return capacity > 0


def _requires_pg_cursor_column(spec: FieldSpec, conn: Any) -> bool:
    field = spec.field
    if isinstance(field, (models.CharField, models.TextField)) and not field.model._meta.managed:
        return True
    target = field.target_field if spec.is_foreign_key else field
    if spec.is_generated:
        target = field.output_field
    if (
        _is_standard_field(target)
        or type(target).db_type is models.Field.db_type
        or spec.is_pg_array
        or spec.is_pg_range
        or spec.is_pg_hstore
        or spec.is_pg_search_vector
    ):
        return False
    db_type = _safe_db_type(target, conn)
    if db_type == "text":
        return False
    base, _, width = db_type.partition("(")
    return base not in ("char", "character", "varchar", "character varying") or (
        bool(width) and not width.removesuffix(")").isdigit()
    )


def _field_wire_coercion(
    spec: FieldSpec, table: str, conn: Any, tz_key: tuple[Any, ...] | None = None
) -> int | None:
    field = spec.field
    is_sqlite = conn.vendor == "sqlite"
    if not is_sqlite and _requires_pg_cursor_column(spec, conn):
        return None
    if spec.is_pg_array:
        if is_sqlite:
            return None
        col_expr = field.get_col(table)
        if col_expr.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        if _needs_session_timezone(spec, conn, tz_key):
            return None
        return COERCE_ARRAY
    if spec.is_pg_range:
        if is_sqlite:
            return None
        col_expr = field.get_col(table)
        if col_expr.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        base_field = getattr(field, "base_field", None)
        if isinstance(base_field, models.DateTimeField):
            dt_tag = _wire_datetime_coercion(conn, tz_key)
            if dt_tag == COERCE_DATETIME_UTC:
                return COERCE_RANGE
            if dt_tag == COERCE_DATETIME_NAIVE:
                return COERCE_RANGE_NAIVE
            return None
        return COERCE_RANGE
    if spec.is_pg_hstore:
        if is_sqlite:
            return None
        col_expr = field.get_col(table)
        if col_expr.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_HSTORE
    if spec.is_pg_search_vector:
        if is_sqlite:
            return None
        col_expr = field.get_col(table)
        if col_expr.get_db_converters(conn) or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_NONE
    if spec.is_generated:
        target = getattr(field, "output_field", None)
        if target is None or not _is_standard_field(target):
            return None
    else:
        if not _is_standard_field(field):
            return None
        target = field.target_field if spec.is_foreign_key else field
        if not _is_standard_field(target):
            return None

    col_expr = field.get_col(table)
    col_convs = col_expr.get_db_converters(conn)

    if spec.is_boolean:
        if col_convs:
            return None
        return COERCE_BOOL if is_sqlite else COERCE_NONE

    if spec.fast_type_tag in _FAST_PRIMITIVE_TAGS or spec.is_file or spec.is_ip:
        if col_convs or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_NONE

    if spec.is_duration:
        if conn.ops.get_db_converters(col_expr):
            return None
        if is_sqlite:
            if (
                len(col_convs) != 1
                or col_convs[0] != conn.ops.convert_durationfield_value
                or type(conn.ops).convert_durationfield_value
                is not BaseDatabaseOperations.convert_durationfield_value
            ):
                return None
        elif col_convs:
            return None
        return COERCE_DURATION

    if spec.is_uuid:
        if col_convs:
            return None
        return COERCE_UUID

    if spec.is_datetime:
        if col_convs:
            return None
        return _wire_datetime_coercion(conn, tz_key)

    if spec.is_date:
        if col_convs:
            return None
        return COERCE_DATE

    if spec.is_time:
        if col_convs:
            return None
        return COERCE_TIME

    if spec.is_decimal:
        if col_convs:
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
        if not uses_standard_json_decoder(target) or len(col_convs) != 1 or col_convs[0] != target.from_db_value:
            return None
        if conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_JSON

    if isinstance(target, models.BinaryField):
        if col_convs or conn.ops.get_db_converters(col_expr):
            return None
        return COERCE_BYTES

    return None


def _pg_datetime_converter(tz_key: tuple[Any, ...] | None) -> Callable:
    if tz_key is not None and not tz_key[1] and isinstance(tz_key[2], tuple):
        _, session_zone = tz_key[2]
        try:
            zone = zoneinfo.ZoneInfo(session_zone) if session_zone else _UTC
        except (ValueError, zoneinfo.ZoneInfoNotFoundError):
            zone = _UTC

        return functools.partial(_convert_pg_datetime, naive_zone=zone)
    return _convert_pg_datetime


def _convert_pg_datetime(
    value: Any, _expr: Any, conn: Any, *, naive_zone: datetime.tzinfo | None = None
) -> Any:
    if not isinstance(value, datetime.datetime) or value.tzinfo is None:
        return value
    if settings.USE_TZ:
        return value.astimezone(conn.timezone)
    return value.astimezone(naive_zone or timezone.get_default_timezone()).replace(tzinfo=None)


def _pg_datetime_range_converter(tz_key: tuple[Any, ...]) -> Callable:
    convert = _pg_datetime_converter(tz_key)

    def convert_range(value: Any, expr: Any, conn: Any) -> Any:
        if value is None or value.isempty:
            return value
        return type(value)(
            convert(value.lower, expr, conn),
            convert(value.upper, expr, conn),
            value.bounds,
        )

    return convert_range


def _pg_datetime_array_converter(tz_key: tuple[Any, ...]) -> Callable:
    convert = _pg_datetime_converter(tz_key)

    def convert_array(value: Any, expr: Any, conn: Any) -> Any:
        if isinstance(value, list):
            return [convert_array(item, expr, conn) for item in value]
        return convert(value, expr, conn)

    return convert_array


def _pg_datetime_result_coercion(
    kind: Any, conn: Any, tz_key: tuple[Any, ...] | None
) -> tuple[int, Callable] | None:
    if conn.vendor == "postgresql":
        if kind == "datetime":
            return COERCE_DATETIME_UTC, _pg_datetime_converter(tz_key)
        if kind == "datetime_array":
            return COERCE_ARRAY, _pg_datetime_array_converter(tz_key or _wire_tz_cache_key(conn))
        if isinstance(kind, tuple) and kind[0] == "trunc_datetime":
            return COERCE_DATETIME_UTC, _make_trunc_datetime_converter(kind[1])
        if isinstance(kind, tuple) and kind[0] == "trunc_date":
            to_datetime = _pg_datetime_converter(tz_key or _wire_tz_cache_key(conn))

            def to_date(value: Any, expr: Any, connection: Any) -> Any:
                value = to_datetime(value, expr, connection)
                return value.date() if isinstance(value, datetime.datetime) else value

            return COERCE_DATETIME_UTC, to_date
    return None


def _field_hybrid_wire_coercion(
    spec: FieldSpec,
    table: str,
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[int, tuple[Any, list[Any]] | None] | None:
    direct_tag = _field_wire_coercion(spec, table, conn, tz_key)
    if direct_tag is not None:
        return direct_tag, None
    if not spec.is_pg_range and _needs_session_timezone(spec, conn, tz_key):
        if not spec.is_pg_array or conn.vendor != "postgresql":
            return None
        convert = _pg_datetime_array_converter(tz_key or _wire_tz_cache_key(conn))
        return COERCE_ARRAY, (spec.field.get_col(table), [convert])

    field = spec.field
    if spec.is_generated:
        target = getattr(field, "output_field", None)
        if target is None:
            return None
    else:
        target = field.target_field if spec.is_foreign_key else field
    is_sqlite = conn.vendor == "sqlite"

    col_expr = field.get_col(table)
    col_convs = col_expr.get_db_converters(conn)
    ops_convs = conn.ops.get_db_converters(col_expr)

    if not is_sqlite and _requires_pg_cursor_column(spec, conn):
        combined = ops_convs + col_convs
        return _PG_CURSOR_COLUMN, ((col_expr, combined) if combined else None)

    if spec.is_json and type(target) is models.JSONField and target.decoder is None:
        return COERCE_NONE if is_sqlite else COERCE_STR, (col_expr, ops_convs + col_convs)

    if not spec.is_custom_presave_ok and _is_standard_field(field) and _is_standard_field(target):
        if conn.vendor == "postgresql" and spec.is_datetime and not col_convs and not ops_convs:
            return COERCE_DATETIME_UTC, (col_expr, [_pg_datetime_converter(tz_key)])
        if is_sqlite and isinstance(target, models.DecimalField):
            dp = getattr(target, "decimal_places", None)
            md = getattr(target, "max_digits", None)
            if isinstance(dp, int) and dp >= 0 and isinstance(md, int) and md > 0:
                combined = ops_convs + col_convs
                return COERCE_NONE, ((col_expr, combined) if combined else None)
        return None

    if isinstance(target, models.DateTimeField):
        if type(target).db_type is models.DateTimeField.db_type:
            dt_tag = _wire_datetime_coercion(conn, tz_key)
            if dt_tag is None:
                return None
            return dt_tag, ((col_expr, col_convs) if col_convs else None)
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.DateField):
        if type(target).db_type is models.DateField.db_type:
            return COERCE_DATE, ((col_expr, col_convs) if col_convs else None)
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.TimeField):
        if type(target).db_type is models.TimeField.db_type:
            return COERCE_TIME, ((col_expr, col_convs) if col_convs else None)
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.UUIDField):
        if type(target).db_type is models.UUIDField.db_type:
            return COERCE_UUID, ((col_expr, col_convs) if col_convs else None)
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.DecimalField):
        if type(target).db_type is models.DecimalField.db_type:
            if not is_sqlite:
                return COERCE_DECIMAL, ((col_expr, col_convs) if col_convs else None)
            dp = getattr(target, "decimal_places", None)
            md = getattr(target, "max_digits", None)
            if (
                isinstance(dp, int)
                and 0 <= dp <= COERCE_DECIMAL_Q_MAX_PLACES
                and isinstance(md, int)
                and 0 < md <= _SQLITE_DECIMAL_MAX_DIGITS
            ):
                return COERCE_DECIMAL_Q_BASE + dp, ((col_expr, col_convs) if col_convs else None)
            if isinstance(dp, int) and dp >= 0 and isinstance(md, int) and md > 0:
                combined = ops_convs + col_convs
                return COERCE_NONE, ((col_expr, combined) if combined else None)
            return None
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.BooleanField):
        if (
            is_sqlite
            and not col_convs
            and type(target).db_type is models.BooleanField.db_type
            and type(target).get_prep_value is models.BooleanField.get_prep_value
            and type(target).get_db_prep_value is models.Field.get_db_prep_value
            and type(target).get_db_prep_save is models.Field.get_db_prep_save
        ):
            return COERCE_BOOL, None
        combined = ops_convs + col_convs
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.BinaryField):
        combined = ops_convs + col_convs
        db_t = _safe_db_type(target, conn)
        if type(target).db_type is models.BinaryField.db_type or db_t in ("blob", "bytea"):
            return COERCE_BYTES, ((col_expr, combined) if combined else None)
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.JSONField):
        if getattr(target, "decoder", None) is not None:
            return None
        combined = ops_convs + col_convs
        if not is_sqlite:
            if (
                not spec.is_foreign_key
                and uses_standard_json_decoder(target)
                and not ops_convs
                and len(col_convs) == 1
                and col_convs[0] == target.from_db_value
            ):
                return COERCE_JSON, None
            db_t = _safe_db_type(target, conn)
            if db_t == "json":
                return COERCE_JSON, ((col_expr, combined) if combined else None)
            if db_t in ("jsonb", "text") or db_t.startswith(("varchar", "character varying", "char")):
                return COERCE_STR, ((col_expr, combined) if combined else None)
            return None
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if isinstance(target, models.DurationField):
        combined = ops_convs + col_convs
        if is_sqlite:
            return COERCE_NONE, ((col_expr, combined) if combined else None)
        if type(target).db_type is models.DurationField.db_type:
            return COERCE_DURATION, ((col_expr, combined) if combined else None)
        return COERCE_NONE, ((col_expr, combined) if combined else None)

    if _PgRangeField is not None and isinstance(target, _PgRangeField):
        if is_sqlite:
            return None
        combined = ops_convs + col_convs
        base_field = getattr(target, "base_field", None)
        if isinstance(base_field, models.DateTimeField):
            dt_tag = _wire_datetime_coercion(conn, tz_key)
            if dt_tag == COERCE_DATETIME_UTC:
                return COERCE_RANGE, ((col_expr, combined) if combined else None)
            if dt_tag == COERCE_DATETIME_NAIVE:
                return COERCE_RANGE_NAIVE, ((col_expr, combined) if combined else None)
            if not spec.is_pg_range:
                return None
            convert = _pg_datetime_range_converter(tz_key or _wire_tz_cache_key(conn))
            return COERCE_RANGE, (col_expr, [convert, *combined])
        return COERCE_RANGE, ((col_expr, combined) if combined else None)

    combined = ops_convs + col_convs
    db_t = _safe_db_type(target, conn)
    if db_t in ("blob", "bytea"):
        return COERCE_BYTES, ((col_expr, combined) if combined else None)
    if not is_sqlite:
        if db_t == "jsonb":
            return COERCE_STR, ((col_expr, combined) if combined else None)
        if db_t == "json":
            return COERCE_JSON, ((col_expr, combined) if combined else None)
        if db_t == "timestamp with time zone":
            dt_tag = _wire_datetime_coercion(conn, tz_key)
            if dt_tag is None:
                return None
            return dt_tag, ((col_expr, combined) if combined else None)
    return COERCE_NONE, ((col_expr, combined) if combined else None)


def _get_model_wire_meta_hybrid(
    schema: ModelNativeSchema,
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
    *,
    allow_cursor: bool = False,
) -> tuple[bool, bytes, bool, tuple[tuple[int, Any, list[Any]], ...]]:
    entry = _get_model_column_plan(schema, conn, tz_key)
    if (
        not entry[0] and allow_cursor and conn.vendor == "postgresql" and not schema.is_mti
        and schema.json_fields and has_custom_json_decoder(schema)
    ):
        _, converters = resolve_colref_converters(schema, schema.select_refs, {}, conn)
        return True, bytes([_PG_CURSOR_COLUMN]) * len(schema.select_refs), False, tuple(converters)
    if not allow_cursor and _PG_CURSOR_COLUMN in entry[1] and not _can_describe_pg_columns(conn):
        return False, b"", False, ()
    return entry


def _can_cache_converters(schema: ModelNativeSchema) -> bool:
    return not schema.has_dynamic_converters and not (schema.json_fields and has_custom_json_decoder(schema))


def _get_model_column_plan(
    schema: ModelNativeSchema, conn: Any, tz_key: tuple[Any, ...] | None
) -> tuple[bool, bytes, bool, tuple[tuple[int, Any, list[Any]], ...]]:
    if not uses_standard_db_converters(conn.ops):
        return False, b"", False, ()
    cache = schema._wire_meta_hybrid_cache if _can_cache_converters(schema) else None
    if _schema_has_tz_sensitive_hybrid(schema):
        eff_tz = _wire_tz_cache_key(conn) if tz_key is None else tz_key
        cache_key: Any = (conn.alias, type(conn.ops), eff_tz)
    else:
        eff_tz = tz_key
        cache_key = (conn.alias, conn.vendor, type(conn.ops))
    cached = cache.get(cache_key) if cache is not None else None
    if cached is not None:
        return cached

    coercions: list[int] = []
    converters: list[tuple[int, Any, list[Any]]] = []
    eligible = True

    for idx, spec in enumerate(schema.concrete_fields):
        res = _field_hybrid_wire_coercion(spec, schema.table, conn, eff_tz)
        if res is None:
            eligible = False
            break
        tag, conv_entry = res
        coercions.append(tag)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            converters.append((idx, col_expr, combined))

    use_inline = eligible and not any(
        hasattr(getattr(schema.model, att, None), "__set__") for att in schema.attnames
    )
    entry = (eligible, bytes(coercions), use_inline, tuple(converters))
    if cache is not None:
        cache[cache_key] = entry
    return entry


def _get_model_wire_meta(
    schema: ModelNativeSchema,
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[bool, bytes, bool]:
    if not uses_standard_db_converters(conn.ops) or (schema.json_fields and has_custom_json_decoder(schema)):
        return False, b"", False
    cache = schema._wire_meta_cache
    if schema.has_tz_sensitive_field:
        eff_tz = _wire_tz_cache_key(conn) if tz_key is None else tz_key
        cache_key: Any = (type(conn.ops), eff_tz)
    else:
        eff_tz = tz_key
        cache_key = (conn.vendor, type(conn.ops))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    coercions: list[int] = []
    eligible = True

    for spec in schema.concrete_fields:
        tag = _field_wire_coercion(spec, schema.table, conn, eff_tz)
        if tag is None:
            eligible = False
            break
        coercions.append(tag)

    use_inline = eligible and not any(
        hasattr(getattr(schema.model, att, None), "__set__") for att in schema.attnames
    )
    entry = (eligible, bytes(coercions), use_inline)
    if not schema.has_dynamic_converters:
        cache[cache_key] = entry
    return entry


def _wire_date_expression_coercion(conn: Any, tz_key: tuple[Any, ...] | None) -> int:
    if conn.vendor == "postgresql":
        return _wire_datetime_coercion(conn, tz_key) or COERCE_DATE
    return COERCE_DATE


def _map_expr_coercion(
    coerce_kind: str | tuple[Any, ...] | None,
    value_kind: str,
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> int | None:
    if isinstance(coerce_kind, tuple):
        if coerce_kind[0] == "trunc_date":
            if conn.vendor == "sqlite":
                return COERCE_DATE
            return COERCE_TRUNC_DATE if _wire_datetime_coercion(conn, tz_key) is not None else None
        return None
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
        return COERCE_NONE
    if coerce_kind == "decimal" or (coerce_kind is None and value_kind == "decimal"):
        return COERCE_DECIMAL
    if coerce_kind == "date" or (coerce_kind is None and value_kind == "date"):
        return _wire_date_expression_coercion(conn, tz_key)
    if coerce_kind == "datetime" or (coerce_kind is None and value_kind == "datetime"):
        return _wire_datetime_coercion(conn, tz_key)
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
    if coerce_kind == "json_array":
        return None if is_sqlite else COERCE_ARRAY
    if coerce_kind in ("array", "datetime_array", "range"):
        if is_sqlite or _wire_datetime_coercion(conn, tz_key) != COERCE_DATETIME_UTC:
            return None
        return COERCE_RANGE if coerce_kind == "range" else COERCE_ARRAY
    if coerce_kind == "hstore":
        return None if is_sqlite else COERCE_HSTORE
    if coerce_kind is None:
        if value_kind == "search_vector":
            return None if is_sqlite else COERCE_NONE
        if value_kind not in _PRIMITIVE_VALUE_KINDS:
            return None
        if not is_sqlite and value_kind == "float":
            return COERCE_FLOAT
        return COERCE_NONE
    return None


def _map_agg_coercion(
    coerce_kind: str,
    value_kind: str,
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> int | None:
    is_sqlite = conn.vendor == "sqlite"
    if coerce_kind == "count":
        return COERCE_COUNT
    if coerce_kind in ("avg_float", "sum_float", "float"):
        return COERCE_FLOAT
    if coerce_kind in ("sum_int", "int"):
        return COERCE_INT
    if coerce_kind == "str":
        return COERCE_NONE
    if coerce_kind == "bool":
        return COERCE_BOOL
    if coerce_kind == "bool_cast":
        return None if is_sqlite else COERCE_NONE
    if coerce_kind == "bool_sqlite":
        return COERCE_BOOL if is_sqlite else COERCE_NONE
    if coerce_kind == "decimal":
        return COERCE_DECIMAL
    if coerce_kind == "date":
        return _wire_date_expression_coercion(conn, tz_key)
    if coerce_kind == "datetime":
        return _wire_datetime_coercion(conn, tz_key)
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
    if coerce_kind == "datetime_array":
        if is_sqlite or _wire_datetime_coercion(conn, tz_key) != COERCE_DATETIME_UTC:
            return None
        return COERCE_ARRAY
    if coerce_kind in ("array", "json_array"):
        return None if is_sqlite else COERCE_ARRAY
    if coerce_kind == "none":
        if value_kind not in _PRIMITIVE_VALUE_KINDS and (is_sqlite or value_kind != "raw"):
            return None
        return COERCE_NONE
    return None


def _resolve_wire_col_coercion(
    schema: ModelNativeSchema,
    join_key: str | None,
    col: str,
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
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
        eligible, model_coercions, _ = _get_model_wire_meta(target_schema, conn, tz_key)
        if eligible:
            col_idx = target_schema.col_index_by_column[spec.column]
            return model_coercions[col_idx]
    return _field_wire_coercion(spec, target_schema.table, conn, tz_key)


def _resolve_wire_col_coercion_hybrid(
    schema: ModelNativeSchema,
    join_key: str | None,
    col: str,
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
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
        eligible, model_coercions, _ = _get_model_wire_meta(target_schema, conn, tz_key)
        if eligible:
            col_idx = target_schema.col_index_by_column[spec.column]
            return model_coercions[col_idx], None
    return _field_hybrid_wire_coercion(spec, target_schema.table, conn, tz_key)


def _resolve_wire_items_coercions(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> list[int] | None:
    coercions: list[int] = []
    eff_tz = tz_key

    for kind, payload in items:
        if kind == "col":
            join_key, col = payload
            if eff_tz is None:
                target_s = schema if join_key is None else (
                    joins_by_key[join_key].target_schema if join_key in joins_by_key else None
                )
                if target_s is not None and target_s.has_tz_sensitive_field:
                    eff_tz = _wire_tz_cache_key(conn)
            tag = _resolve_wire_col_coercion(schema, join_key, col, joins_by_key, conn, eff_tz)
            if tag is None:
                return None
            coercions.append(tag)
        elif kind == "expr":
            _, scalar_meta = payload
            if scalar_meta.coerce_kind is None and scalar_meta.col_ref is not None:
                join_key, col = scalar_meta.col_ref
                if eff_tz is None:
                    target_s = schema if join_key is None else (
                        joins_by_key[join_key].target_schema if join_key in joins_by_key else None
                    )
                    if target_s is not None and target_s.has_tz_sensitive_field:
                        eff_tz = _wire_tz_cache_key(conn)
                tag = _resolve_wire_col_coercion(schema, join_key, col, joins_by_key, conn, eff_tz)
            else:
                if eff_tz is None and (
                    scalar_meta.coerce_kind == "datetime" or scalar_meta.value_kind == "datetime"
                ):
                    eff_tz = _wire_tz_cache_key(conn)
                tag = _map_expr_coercion(
                    scalar_meta.coerce_kind, scalar_meta.value_kind, conn, eff_tz
                )
            if tag is None:
                return None
            coercions.append(tag)
        elif kind == "agg":
            agg_meta = payload
            if eff_tz is None and agg_meta.coerce_kind == "datetime":
                eff_tz = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(agg_meta.coerce_kind, agg_meta.value_kind, conn, eff_tz)
            if tag is None:
                return None
            coercions.append(tag)
        else:
            return None

    return coercions


def _make_trunc_datetime_converter(tzinfo: Any) -> Any:
    def _conv(val: Any, _expr: Any, conn: Any) -> Any:
        if val is None or not settings.USE_TZ:
            return val
        if val.tzinfo is not None and conn.vendor == "postgresql":
            val = val.astimezone(conn.timezone)
        return timezone.make_aware(val.replace(tzinfo=None), tzinfo)

    return _conv


def _coerce_cursor_value(value: Any, kind: Any, conn: Any) -> Any:
    return coerce_output_value(value, kind, conn.vendor == "sqlite", conn)


def _resolve_wire_items_coercions_hybrid(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[list[int], list[tuple[int, Any, list[Any]]]] | None:
    coercions: list[int] = []
    converters: list[tuple[int, Any, list[Any]]] = []
    eff_tz = tz_key

    for idx, (kind, payload) in enumerate(items):
        if kind == "col":
            join_key, col = payload
            if eff_tz is None:
                target_s = schema if join_key is None else (
                    joins_by_key[join_key].target_schema if join_key in joins_by_key else None
                )
                if target_s is not None and _schema_has_tz_sensitive_hybrid(target_s):
                    eff_tz = _wire_tz_cache_key(conn)
            res = _resolve_wire_col_coercion_hybrid(
                schema, join_key, col, joins_by_key, conn, eff_tz
            )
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
                if eff_tz is None:
                    target_s = schema if join_key is None else (
                        joins_by_key[join_key].target_schema if join_key in joins_by_key else None
                    )
                    if target_s is not None and _schema_has_tz_sensitive_hybrid(target_s):
                        eff_tz = _wire_tz_cache_key(conn)
                res = _resolve_wire_col_coercion_hybrid(
                    schema, join_key, col, joins_by_key, conn, eff_tz
                )
                if res is None:
                    return None
                tag, conv_entry = res
                coercions.append(tag)
                if conv_entry is not None:
                    col_expr, combined = conv_entry
                    converters.append((idx, col_expr, combined))
            elif scalar_meta.is_raw_sql and scalar_meta.coerce_kind in ("int", "float"):
                if conn.vendor == "postgresql" and scalar_meta.raw_sql_needs_cursor:
                    coercions.append(_PG_CURSOR_COLUMN)
                else:
                    coercions.append(COERCE_NONE)
                converters.append((idx, scalar_meta.coerce_kind, [_coerce_cursor_value]))
            else:
                if (
                    isinstance(scalar_meta.coerce_kind, tuple)
                    and scalar_meta.coerce_kind[0] == "trunc_datetime"
                ):
                    tz_ov = scalar_meta.coerce_kind[1]
                    if eff_tz is None:
                        eff_tz = _wire_tz_cache_key(conn)
                    if (
                        conn.vendor == "sqlite"
                        and (tz_ov is None or tz_ov == _UTC)
                        and _wire_datetime_coercion(conn, eff_tz) == COERCE_DATETIME_UTC
                    ):
                        coercions.append(COERCE_DATETIME_UTC)
                    else:
                        coercions.append(
                            COERCE_DATETIME_UTC if conn.vendor == "postgresql" else COERCE_DATETIME_NAIVE
                        )
                        converters.append((idx, None, [_make_trunc_datetime_converter(tz_ov)]))
                else:
                    if eff_tz is None and (
                        scalar_meta.coerce_kind == "datetime" or scalar_meta.value_kind == "datetime"
                    ):
                        eff_tz = _wire_tz_cache_key(conn)
                    tag = _map_expr_coercion(
                        scalar_meta.coerce_kind, scalar_meta.value_kind, conn, eff_tz
                    )
                    if tag is None:
                        hybrid = _pg_datetime_result_coercion(scalar_meta.coerce_kind, conn, eff_tz)
                        if hybrid is None:
                            return None
                        tag, convert = hybrid
                        converters.append((idx, None, [convert]))
                    coercions.append(tag)
        elif kind == "agg":
            agg_meta = payload
            if eff_tz is None and agg_meta.coerce_kind == "datetime":
                eff_tz = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(agg_meta.coerce_kind, agg_meta.value_kind, conn, eff_tz)
            if tag is None:
                hybrid = _pg_datetime_result_coercion(agg_meta.coerce_kind, conn, eff_tz)
                if hybrid is None:
                    return None
                tag, convert = hybrid
                converters.append((idx, None, [convert]))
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
    *,
    fetch_mode: Any = None,
) -> list[Any]:
    base_field_count = len(base_field_attnames)
    eff_mode = fetch_mode if (HAS_FETCH_MODES and fetch_mode is not None) else DEFAULT_FETCH_MODE
    base_from_db = resolve_model_from_db(model, eff_mode)
    track_peers = bool(HAS_FETCH_MODES and getattr(eff_mode, "track_peers", False))
    peers: list[Any] | None = [] if track_peers else None
    rel_from_dbs = (
        tuple(resolve_model_from_db(rm[1], eff_mode) for rm in rel_meta) if rel_meta else ()
    )
    rel_peers: list[list[Any]] | None = [[] for _ in rel_meta] if (track_peers and rel_meta) else None
    wref = weakref.ref
    out: list[Any] = []
    for row in rows:
        obj = base_from_db(db_alias, base_field_attnames, row[:base_field_count])
        if track_peers and peers is not None:
            peers.append(wref(obj))
            obj._state.peers = peers
        if ann_aliases:
            for idx, alias in enumerate(ann_aliases):
                setattr(obj, alias, row[base_field_count + idx])
        if rel_meta:
            base_fc = obj._state.fields_cache
            hydrated_rels: list[Any] = []
            for r_idx, (
                cache_name,
                _rel_model,
                t_attnames,
                col_start,
                t_len,
                pk_col_offset,
                reverse_cache_name,
                parent_rel_idx,
            ) in enumerate(rel_meta):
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
                rel_obj = rel_from_dbs[r_idx](
                    db_alias, t_attnames, row[col_start : col_start + t_len]
                )
                if track_peers and rel_peers is not None:
                    rp = rel_peers[r_idx]
                    rp.append(wref(rel_obj))
                    rel_obj._state.peers = rp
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
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[
    bool,
    bytes,
    bytes,
    bool,
    tuple[tuple[str, tuple[str, ...], bytes, int, int, str | None, int | None, bool], ...],
    tuple[tuple[int, Any, list[Any]], ...],
] | None:
    if not uses_standard_db_converters(conn.ops):
        return None
    any_tz = _schema_has_tz_sensitive_hybrid(schema)
    cacheable = _can_cache_converters(schema)
    rel_key_parts: list[Any] = []
    for entry in rel_offsets:
        edge = entry[1]
        target_schema = edge.target_schema
        if target_schema.is_mti:
            return None
        if len(entry) >= 5 and entry[4] is not None and entry[4] is not target_schema.concrete_fields:
            return None
        if _schema_has_tz_sensitive_hybrid(target_schema):
            any_tz = True
        if not _can_cache_converters(target_schema):
            cacheable = False
        rel_key_parts.append(
            (entry[0], id(target_schema), entry[2], entry[3], edge.cache_name, edge.reverse_cache_name)
        )
    rel_cache_key = tuple(rel_key_parts)
    if any_tz:
        eff_tz = _wire_tz_cache_key(conn) if tz_key is None else tz_key
        conn_cache_key: Any = (conn.alias, type(conn.ops), eff_tz)
    else:
        eff_tz = tz_key
        conn_cache_key = (conn.alias, conn.vendor, type(conn.ops))

    sdict = schema.__dict__
    sr_cache = sdict.get("_wire_sr_cache") if cacheable else {}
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
                if _PG_CURSOR_COLUMN in cached[1][1] and not _can_describe_pg_columns(conn):
                    return None
                return cached[1]
        del sr_cache[full_key]

    base_eligible, base_coercions_b, base_use_inline, base_converters = _get_model_column_plan(
        schema, conn, eff_tz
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
        t_eligible, t_coercions_b, t_use_inline, t_converters = _get_model_column_plan(
            target_schema, conn, eff_tz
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

    all_coercions = b"".join(coercion_chunks)
    result_entry = (
        True,
        all_coercions,
        all_coercions if conn.vendor == "sqlite" else base_coercions_b,
        base_use_inline,
        tuple(rel_templates),
        tuple(all_converters),
    )
    if len(sr_cache) >= _WIRE_PER_SCHEMA_CACHE_MAX:
        sr_cache.clear()
    sr_cache[full_key] = (tuple(target_wrefs_list), result_entry)
    if _PG_CURSOR_COLUMN in result_entry[1] and not _can_describe_pg_columns(conn):
        return None
    return result_entry


def _get_items_wire_coercions_hybrid(
    schema: ModelNativeSchema,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
    *,
    allow_cursor: bool = False,
) -> tuple[bool, bytes, tuple[tuple[int, Any, list[Any]], ...]]:
    entry = _get_items_column_plan(schema, exec_items, joins_by_key, conn, tz_key)
    if not entry[0] and allow_cursor and conn.vendor == "postgresql" and (
        query_uses_custom_json_decoder(schema, joins_by_key)
        or any(
            (kind == "expr" and payload[1].native_expr.function_flags() & FUNCTION_RAW_SQL)
            or (kind == "agg" and payload.native_agg.function_flags() & FUNCTION_RAW_SQL)
            for kind, payload in exec_items
        )
    ):
        from stochelo.patch import _resolve_items_converters

        mask, converters, coercions = _resolve_items_converters(schema, exec_items, joins_by_key, conn)
        converters.extend((idx, kind, [_coerce_cursor_value]) for idx, kind in coercions)
        converters.extend((idx, "bool", [_coerce_cursor_value]) for idx, flag in enumerate(mask) if flag)
        return True, bytes([_PG_CURSOR_COLUMN]) * len(exec_items), tuple(converters)
    if not allow_cursor and _PG_CURSOR_COLUMN in entry[1]:
        if not _can_describe_pg_columns(conn) or any(
            kind == "expr" and payload[1].raw_sql_needs_cursor for kind, payload in exec_items
        ):
            return False, b"", ()
    return entry


def _local_columns_ignore_timezone(
    schema: ModelNativeSchema,
    columns: tuple[tuple[str, Any], ...],
    conn: Any,
) -> bool:
    ops = _DjangoSqliteDatabaseOperations if conn.vendor == "sqlite" else _DjangoPgDatabaseOperations
    if ops is None or getattr(conn.ops.get_db_converters, "__func__", None) is not ops.get_db_converters:
        return False
    for _, (_, col) in columns:
        spec = schema.local_fields_by_column.get(col)
        if spec is None or spec.is_generated or spec.has_custom_converter:
            return False
        if spec.fast_type_tag not in _FAST_PRIMITIVE_TAGS and not spec.is_uuid:
            return False
    return True


def _get_items_column_plan(
    schema: ModelNativeSchema,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
    tz_key: tuple[Any, ...] | None,
) -> tuple[bool, bytes, tuple[tuple[int, Any, list[Any]], ...]]:
    if not exec_items or not uses_standard_db_converters(conn.ops):
        return False, b"", ()

    columns_to_check = () if exec_items is schema.default_select_items and not schema.is_mti else exec_items
    all_col = True
    for kind, payload in columns_to_check:
        if kind != "col":
            all_col = False
            break
        if not joins_by_key and payload[0] is not None:
            return False, b"", ()

    sdict = schema.__dict__
    items_cache = sdict.get("_wire_items_cache") if _can_cache_converters(schema) else {}
    if items_cache is None:
        items_cache = {}
        sdict["_wire_items_cache"] = items_cache

    local_key = None
    if all_col and columns_to_check and not joins_by_key:
        local_key = (exec_items, (), (conn.alias, conn.vendor, type(conn.ops)))
        cached = items_cache.get(local_key)
        if cached is not None:
            return cached[1]

    any_tz = _schema_has_tz_sensitive_hybrid(schema)
    used_targets: list[tuple[str, ModelNativeSchema]] = []
    seen_jks: set[str] | None = None

    if all_col:
        items_key: Any = exec_items
        if joins_by_key:
            for _, p in columns_to_check:
                jk = p[0]
                if jk is not None:
                    if seen_jks is None:
                        seen_jks = {jk}
                    elif jk in seen_jks:
                        continue
                    else:
                        seen_jks.add(jk)
                    edge = joins_by_key.get(jk)
                    if edge is None:
                        return False, b"", ()
                    ts = edge.target_schema
                    used_targets.append((jk, ts))
                    if _schema_has_tz_sensitive_hybrid(ts):
                        any_tz = True
    else:
        key_parts: list[Any] = []
        for kind, payload in exec_items:
            if kind == "col":
                jk, col = payload
                key_parts.append(payload)
                if jk is not None:
                    if seen_jks is None:
                        seen_jks = {jk}
                    elif jk in seen_jks:
                        continue
                    else:
                        seen_jks.add(jk)
                    edge = joins_by_key.get(jk)
                    if edge is None:
                        return False, b"", ()
                    ts = edge.target_schema
                    used_targets.append((jk, ts))
                    if _schema_has_tz_sensitive_hybrid(ts):
                        any_tz = True
            elif kind == "expr":
                _, sm = payload
                if sm.coerce_kind is None and sm.col_ref is not None:
                    jk, col = sm.col_ref
                    key_parts.append(("ec", jk, col))
                    if jk is not None:
                        if seen_jks is None:
                            seen_jks = {jk}
                        elif jk in seen_jks:
                            continue
                        else:
                            seen_jks.add(jk)
                        edge = joins_by_key.get(jk)
                        if edge is None:
                            return False, b"", ()
                        ts = edge.target_schema
                        used_targets.append((jk, ts))
                        if _schema_has_tz_sensitive_hybrid(ts):
                            any_tz = True
                else:
                    if isinstance(sm.coerce_kind, tuple):
                        if sm.coerce_kind[0] not in ("trunc_date", "trunc_datetime"):
                            return False, b"", ()
                        try:
                            hash(sm.coerce_kind)
                        except TypeError:
                            return False, b"", ()
                        any_tz = True
                    if sm.is_raw_sql:
                        key_parts.append(("raw_sql", sm.coerce_kind, sm.value_kind, sm.raw_sql_needs_cursor))
                    elif sm.native_expr.function_flags() & FUNCTION_RAW_SQL:
                        return False, b"", ()
                    else:
                        key_parts.append(("e", sm.coerce_kind, sm.value_kind))
                    if sm.coerce_kind == "datetime" or sm.value_kind in ("date", "datetime"):
                        any_tz = True
            elif kind == "agg":
                if payload.native_agg.function_flags() & FUNCTION_RAW_SQL:
                    return False, b"", ()
                key_parts.append(("a", payload.coerce_kind, payload.value_kind))
                if payload.coerce_kind in ("date", "datetime"):
                    any_tz = True
            else:
                return False, b"", ()
        items_key = tuple(key_parts)

    joins_sig = tuple((jk, id(ts)) for jk, ts in used_targets) if used_targets else ()
    if any_tz:
        eff_tz = _wire_tz_cache_key(conn) if tz_key is None else tz_key
        conn_key: Any = (conn.alias, type(conn.ops), eff_tz)
    else:
        eff_tz = tz_key
        conn_key = (conn.alias, conn.vendor, type(conn.ops))

    full_key = (items_key, joins_sig, conn_key)
    if used_targets and any(not _can_cache_converters(ts) for _, ts in used_targets):
        items_cache = {}
    cached = items_cache.get(full_key)
    if cached is not None:
        if not used_targets:
            return cached[1]
        target_wrefs = cached[0]
        if len(target_wrefs) == len(used_targets):
            refs_valid = True
            for i, w in enumerate(target_wrefs):
                if w() is not used_targets[i][1]:
                    refs_valid = False
                    break
            if refs_valid:
                return cached[1]
        del items_cache[full_key]

    res = _resolve_wire_items_coercions_hybrid(schema, exec_items, joins_by_key, conn, eff_tz)
    if res is None:
        entry: tuple[bool, bytes, tuple[tuple[int, Any, list[Any]], ...]] = (False, b"", ())
    else:
        coercions, custom_converters = res
        entry = (True, bytes(coercions), tuple(custom_converters))
        if (
            any_tz and local_key is not None and not custom_converters
            and _local_columns_ignore_timezone(schema, columns_to_check, conn)
        ):
            full_key = local_key

    target_wrefs = tuple(weakref.ref(ts) for _, ts in used_targets) if used_targets else ()
    if len(items_cache) >= _WIRE_ITEMS_CACHE_MAX:
        items_cache.clear()
    items_cache[full_key] = (target_wrefs, entry)
    return entry


def _get_base_cols_wire_coercions_hybrid(
    schema: ModelNativeSchema,
    exec_items: tuple[tuple[str, Any], ...],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[bool, bytes, tuple[tuple[int, Any, list[Any]], ...]] | None:
    if not exec_items or any(k != "col" or p[0] is not None for k, p in exec_items):
        return None
    return _get_items_wire_coercions_hybrid(schema, exec_items, {}, conn, tz_key)


def _convert_dbapi_returning_rows(
    schema: ModelNativeSchema,
    ret_specs: tuple[FieldSpec, ...] | list[FieldSpec],
    rows: list[tuple[Any, ...]],
    conn: Any,
) -> list[tuple[Any, ...]]:
    if not rows:
        return rows
    is_sqlite = conn.vendor == "sqlite"
    col_conv_info: list[tuple[bool, tuple[Any, list[Any]] | None]] = [
        resolve_field_converter(schema, spec.column, conn) for spec in ret_specs
    ]
    if not any(is_b or entry is not None for is_b, entry in col_conv_info):
        return rows
    out: list[tuple[Any, ...]] = []
    for row in rows:
        vals = list(row)
        for idx, (is_b, entry) in enumerate(col_conv_info):
            val = vals[idx]
            if entry is not None:
                col_expr, conv_fns = entry
                for fn in conv_fns:
                    val = fn(val, col_expr, conn)
            elif is_b and is_sqlite and val in (1, 0):
                val = bool(val)
            vals[idx] = val
        out.append(tuple(vals))
    return out


def _hydrate_fallback_select_rows(
    qs: Any,
    conn: Any,
    schema: ModelNativeSchema,
    iterable_cls: type,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    ann_aliases: tuple[str, ...],
    rel_offsets: list[tuple[Any, ...]],
    rows: list[tuple[Any, ...]],
    *,
    can_hydrate_natively: bool | None,
    is_deferred_active: bool,
    db_alias: str,
    fetch_mode: Any = None,
) -> Any:
    if HAS_FETCH_MODES and fetch_mode is None:
        fetch_mode = getattr(qs, "_fetch_mode", None)
    is_sqlite = conn.vendor == "sqlite"
    if (
        iterable_cls is ModelIterable
        and not ann_aliases
        and not rel_offsets
        and not is_deferred_active
        and not exec_items
    ):
        bool_mask_t, converters = resolve_colref_converters(
            schema, schema.select_refs, joins_by_key, conn
        )
        if converters and rows:
            rows = apply_row_converters(rows, converters, conn)
        can_native = (
            can_hydrate_model_natively(schema)
            if can_hydrate_natively is None
            else can_hydrate_natively
        )
        if can_native:
            res = hydrate_models(
                qs.model,
                ModelState,
                db_alias,
                schema.attnames,
                list(bool_mask_t),
                rows,
            )
            apply_fetch_mode_to_models(res, fetch_mode)
            return res
        if is_sqlite and any(bool_mask_t) and rows:
            rows = [
                tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask_t))
                for r in rows
            ]
        return _hydrate_wire_rows_from_db(
            qs.model, db_alias, schema.attnames, (), [], rows, fetch_mode=fetch_mode
        )

    if exec_items:
        from stochelo.patch import _resolve_items_converters

        bool_mask, converters, coercions = _resolve_items_converters(
            schema, exec_items, joins_by_key, conn
        )
        if converters and rows:
            rows = apply_row_converters(rows, converters, conn)
        if coercions and rows:
            rows = apply_row_coercions(rows, coercions, is_sqlite, conn=conn)
    else:
        bool_mask_t, base_convs = resolve_colref_converters(
            schema, schema.select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        all_convs: list[tuple[int, Any, list[Any]]] = list(base_convs)
        for entry in rel_offsets:
            edge = entry[1]
            col_start = entry[2]
            t_schema = edge.target_schema
            t_bm, t_convs = resolve_colref_converters(t_schema, t_schema.select_refs, {}, conn)
            bool_mask.extend(t_bm)
            for c_idx, c_expr, c_fns in t_convs:
                all_convs.append((col_start + c_idx, c_expr, c_fns))
        if all_convs and rows:
            rows = apply_row_converters(rows, all_convs, conn)

    if iterable_cls is ModelIterable:
        if is_sqlite and any(bool_mask) and rows:
            rows = [
                tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask))
                for r in rows
            ]
        if rel_offsets:
            base_total_len = rel_offsets[0][2]
        elif exec_items:
            base_total_len = len(exec_items)
        else:
            base_total_len = len(schema.attnames)
        base_field_count = base_total_len - len(ann_aliases)
        if not is_deferred_active and base_field_count == len(schema.attnames):
            base_field_attnames = schema.attnames
        else:
            base_field_attnames = tuple(
                schema.fields_by_column[item_payload[1]].attname
                for _k, item_payload in exec_items[:base_field_count]
            )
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
                    i for i, s in enumerate(t_specs) if s.attname == target_schema.pk_spec.attname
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
        return _hydrate_wire_rows_from_db(
            qs.model, db_alias, base_field_attnames, ann_aliases, rel_meta, rows, fetch_mode=fetch_mode
        )
    if iterable_cls is ValuesIterable:
        keys = qs._native_select_keys
        if is_sqlite and any(bool_mask) and rows:
            rows = [
                tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask))
                for r in rows
            ]
        return [dict(zip(keys, row)) for row in rows]
    if iterable_cls is FlatValuesListIterable:
        if is_sqlite and bool_mask and bool_mask[0] and rows:
            return [bool(row[0]) if row[0] in (1, 0) else row[0] for row in rows]
        return [row[0] for row in rows]
    if is_sqlite and any(bool_mask) and rows:
        return [
            tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask))
            for r in rows
        ]
    return rows


def _execute_direct(conn: Any, execute: Callable[..., Any], *args: Any) -> Any:
    try:
        return execute(*args)
    except Exception:
        with conn.wrap_database_errors:
            raise


def _run_wrapped_select_call(
    conn: Any,
    sql_str: str,
    resolved_params: tuple[Any, ...],
    rust_fn: Callable[[str, tuple[Any, ...]], Any],
    *,
    queries_logged: bool | None = None,
) -> tuple[str, Any]:
    def _fb(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
        return _exec_raw_cursor_bypass_wrappers(
            conn, eff_sql, eff_params, eff_many, "all", shim
        )

    return run_with_execute_wrappers(
        conn,
        sql_str,
        resolved_params,
        False,
        rust_fn,
        fallback_executor=_fb,
        rowcount_fn=len,
        queries_logged=queries_logged,
    )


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
    fetch_mode: Any = None,
) -> tuple[bool, Any]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None
    if HAS_FETCH_MODES and fetch_mode is None:
        fetch_mode = getattr(qs, "_fetch_mode", None)

    conn = _unwrap_conn(conn)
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

    queries_logged = is_debug_or_logged(conn)
    has_wrappers = (
        queries_logged
        or bool(conn.execute_wrappers)
        or (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    )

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
        if can_native:
            if not has_wrappers:
                if unified_session is not None:
                    try:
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
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    result = _execute_direct(
                        conn, wire_exec_models,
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
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, result = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (
                        lambda s, p: unified_session.exec_models(
                            s, p, qs.model, ModelState, db_alias, schema.attnames, coercions_b, use_inline
                        )
                    )
                    if unified_session is not None
                    else (
                        lambda s, p: wire_exec_models(
                            vendor, target, s, p, qs.model, ModelState, db_alias, schema.attnames, coercions_b, use_inline, pt
                        )
                    ),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        result,
                        can_hydrate_natively=can_native,
                        is_deferred_active=False,
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
            if result is not None and custom_converters:
                _apply_model_attr_converters_fast(result, schema.attnames, custom_converters, conn)
            if result is not None:
                apply_fetch_mode_to_models(result, fetch_mode)
        else:
            if not has_wrappers:
                if unified_session is not None:
                    try:
                        rows = unified_session.exec_values_list(
                            sql_str,
                            resolved_params,
                            coercions_b,
                            False,
                        )
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    rows = _execute_direct(
                        conn, wire_exec_values_list,
                        vendor,
                        target,
                        sql_str,
                        resolved_params,
                        coercions_b,
                        False,
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, rows = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
                    if unified_session is not None
                    else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        rows,
                        can_hydrate_natively=can_native,
                        is_deferred_active=False,
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
            if rows is not None and custom_converters:
                rows = _apply_row_converters_fast(rows, custom_converters, conn)
            result = (
                _hydrate_wire_rows_from_db(
                    qs.model, db_alias, schema.attnames, (), [], rows, fetch_mode=fetch_mode
                )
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
            sr_ok_inplace = False
            sr_base_mapped: tuple[tuple[str, Any, list[Any]], ...] = ()
            sr_rel_mapped: tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...] = ()
            if all_native_hydrate:
                if not sr_converters:
                    sr_ok_inplace = True
                else:
                    sr_conv_specs = [
                        (cache_name, t_attnames, col_start, pk_col_offset, parent_rel_idx)
                        for (
                            cache_name,
                            t_attnames,
                            _t_cb,
                            col_start,
                            pk_col_offset,
                            _rev,
                            parent_rel_idx,
                            _t_inl,
                        ) in rel_templates
                    ]
                    sr_ok_inplace, sr_base_mapped, sr_rel_mapped = _build_rel_attr_converter_plan(
                        schema.attnames, sr_conv_specs, sr_converters
                    )
            if sr_ok_inplace:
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
                if not has_wrappers:
                    if unified_session is not None:
                        try:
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
                        except Exception:
                            with conn.wrap_database_errors:
                                raise
                    else:
                        result = _execute_direct(
                            conn, wire_exec_models_with_relations,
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
                            _resolve_wire_pg_prepare_threshold(conn),
                        )
                else:
                    pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                    status, result = _run_wrapped_select_call(
                        conn,
                        sql_str,
                        resolved_params,
                        (
                            lambda s, p: unified_session.exec_models_with_relations(
                                s,
                                p,
                                qs.model,
                                ModelState,
                                db_alias,
                                schema.attnames,
                                base_coercions_b,
                                base_use_inline,
                                rel_payload,
                            )
                        )
                        if unified_session is not None
                        else (
                            lambda s, p: wire_exec_models_with_relations(
                                vendor,
                                target,
                                s,
                                p,
                                qs.model,
                                ModelState,
                                db_alias,
                                schema.attnames,
                                base_coercions_b,
                                base_use_inline,
                                rel_payload,
                                pt,
                            )
                        ),
                    )
                    if status == "short_circuit":
                        return True, []
                    if status == "fallback":
                        return True, _hydrate_fallback_select_rows(
                            qs,
                            conn,
                            schema,
                            iterable_cls,
                            exec_items,
                            joins_by_key,
                            ann_aliases,
                            rel_offsets,
                            result,
                            can_hydrate_natively=all_native_hydrate,
                            is_deferred_active=False,
                            db_alias=db_alias,
                            fetch_mode=fetch_mode,
                        )
                if result is None:
                    _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                    return False, None
                if sr_converters and result:
                    _apply_model_and_rel_attr_converters_fast(
                        result, sr_base_mapped, sr_rel_mapped, conn
                    )
                if result:
                    apply_fetch_mode_to_models(
                        result,
                        fetch_mode,
                        tuple((e[1].cache_name, e[3]) for e in rel_offsets),
                    )
                _WIRE_EXEC_INC()
                return True, result
            if not has_wrappers:
                if unified_session is not None:
                    try:
                        rows = unified_session.exec_values_list(
                            sql_str,
                            resolved_params,
                            all_coercions_b,
                            False,
                        )
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    rows = _execute_direct(
                        conn, wire_exec_values_list,
                        vendor,
                        target,
                        sql_str,
                        resolved_params,
                        all_coercions_b,
                        False,
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, rows = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (lambda s, p: unified_session.exec_values_list(s, p, all_coercions_b, False))
                    if unified_session is not None
                    else (lambda s, p: wire_exec_values_list(vendor, target, s, p, all_coercions_b, False, pt)),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        rows,
                        can_hydrate_natively=all_native_hydrate,
                        is_deferred_active=False,
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
            if rows is None:
                _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                return False, None
            if sr_converters:
                rows = _apply_row_converters_fast(rows, sr_converters, conn)
            if all_native_hydrate:
                rel_hydrate = [
                    (
                        cache_name,
                        rel_offsets[idx][1].target_schema.model,
                        t_attnames,
                        [False] * len(t_attnames),
                        col_start,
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
                result = hydrate_models_with_relations(
                    qs.model,
                    ModelState,
                    db_alias,
                    schema.attnames,
                    [False] * len(schema.attnames),
                    rel_hydrate,
                    rows,
                )
                apply_fetch_mode_to_models(
                    result,
                    fetch_mode,
                    tuple((e[1].cache_name, e[3]) for e in rel_offsets),
                )
            else:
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
                    qs.model, db_alias, schema.attnames, (), rel_meta, rows, fetch_mode=fetch_mode
                )
            _WIRE_EXEC_INC()
            return True, result

    if not exec_items:
        return False, None

    v_eligible, coercions_b, v_convs = _get_items_wire_coercions_hybrid(
        schema, exec_items, joins_by_key, conn
    )
    if not v_eligible:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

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

        rel_ok_inplace = True
        rel_base_mapped: tuple[tuple[str, Any, list[Any]], ...] = ()
        rel_attr_mapped: tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...] = ()
        rel_spec_meta: list[tuple[str, type, tuple[str, ...], int, int, int, str | None, int | None]] = []
        if rel_offsets:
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
                rel_spec_meta.append(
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
            if v_convs and all_native_hydrate:
                rel_conv_specs = [
                    (cn, t_atts, cs, pk_off, p_idx)
                    for cn, _m, t_atts, cs, _tl, pk_off, _rev, p_idx in rel_spec_meta
                ]
                rel_ok_inplace, rel_base_mapped, rel_attr_mapped = _build_rel_attr_converter_plan(
                    base_attnames, rel_conv_specs, v_convs
                )

        if not all_native_hydrate or (rel_offsets and not rel_ok_inplace):
            if not has_wrappers:
                if unified_session is not None:
                    try:
                        rows = unified_session.exec_values_list(
                            sql_str,
                            resolved_params,
                            coercions_b,
                            False,
                        )
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    rows = _execute_direct(
                        conn, wire_exec_values_list,
                        vendor,
                        target,
                        sql_str,
                        resolved_params,
                        coercions_b,
                        False,
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, rows = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
                    if unified_session is not None
                    else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        rows,
                        can_hydrate_natively=all_native_hydrate,
                        is_deferred_active=bool(is_deferred_active),
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
            if rows is None:
                _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
                return False, None
            if v_convs and rows:
                rows = _apply_row_converters_fast(rows, v_convs, conn)
            if all_native_hydrate and rel_spec_meta:
                rel_hydrate = [
                    (cn, m, t_atts, [False] * t_len, cs, pk_off, rev, p_idx)
                    for cn, m, t_atts, cs, t_len, pk_off, rev, p_idx in rel_spec_meta
                ]
                result = hydrate_models_with_relations(
                    qs.model,
                    ModelState,
                    db_alias,
                    base_attnames,
                    [False] * len(base_attnames),
                    rel_hydrate,
                    rows,
                )
                apply_fetch_mode_to_models(
                    result,
                    fetch_mode,
                    tuple((cn, p_idx) for cn, _m, _ta, _cs, _tl, _pk, _rv, p_idx in rel_spec_meta),
                )
            else:
                result = _hydrate_wire_rows_from_db(
                    qs.model,
                    db_alias,
                    base_field_attnames,
                    ann_aliases,
                    rel_spec_meta,
                    rows,
                    fetch_mode=fetch_mode,
                )
            _WIRE_EXEC_INC()
            return True, result

        base_use_inline = not any(
            hasattr(getattr(qs.model, att, None), "__set__") for att in base_attnames
        )
        if rel_offsets:
            base_len = len(base_attnames)
            base_coercions_b = coercions_b if conn.vendor == "sqlite" else coercions_b[:base_len]
            rel_payload = [
                (
                    cn,
                    m,
                    t_atts,
                    coercions_b[cs : cs + t_len],
                    cs,
                    pk_off,
                    rev,
                    p_idx,
                    not any(hasattr(getattr(m, att, None), "__set__") for att in t_atts),
                )
                for cn, m, t_atts, cs, t_len, pk_off, rev, p_idx in rel_spec_meta
            ]
            if not has_wrappers:
                if unified_session is not None:
                    try:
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
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    result = _execute_direct(
                        conn, wire_exec_models_with_relations,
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
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, result = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (
                        lambda s, p: unified_session.exec_models_with_relations(
                            s,
                            p,
                            qs.model,
                            ModelState,
                            db_alias,
                            base_attnames,
                            base_coercions_b,
                            base_use_inline,
                            rel_payload,
                        )
                    )
                    if unified_session is not None
                    else (
                        lambda s, p: wire_exec_models_with_relations(
                            vendor,
                            target,
                            s,
                            p,
                            qs.model,
                            ModelState,
                            db_alias,
                            base_attnames,
                            base_coercions_b,
                            base_use_inline,
                            rel_payload,
                            pt,
                        )
                    ),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        result,
                        can_hydrate_natively=all_native_hydrate,
                        is_deferred_active=bool(is_deferred_active),
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
        else:
            if not has_wrappers:
                if unified_session is not None:
                    try:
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
                    except Exception:
                        with conn.wrap_database_errors:
                            raise
                else:
                    result = _execute_direct(
                        conn, wire_exec_models,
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
                        _resolve_wire_pg_prepare_threshold(conn),
                    )
            else:
                pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
                status, result = _run_wrapped_select_call(
                    conn,
                    sql_str,
                    resolved_params,
                    (
                        lambda s, p: unified_session.exec_models(
                            s, p, qs.model, ModelState, db_alias, base_attnames, coercions_b, base_use_inline
                        )
                    )
                    if unified_session is not None
                    else (
                        lambda s, p: wire_exec_models(
                            vendor, target, s, p, qs.model, ModelState, db_alias, base_attnames, coercions_b, base_use_inline, pt
                        )
                    ),
                )
                if status == "short_circuit":
                    return True, []
                if status == "fallback":
                    return True, _hydrate_fallback_select_rows(
                        qs,
                        conn,
                        schema,
                        iterable_cls,
                        exec_items,
                        joins_by_key,
                        ann_aliases,
                        rel_offsets,
                        result,
                        can_hydrate_natively=all_native_hydrate,
                        is_deferred_active=bool(is_deferred_active),
                        db_alias=db_alias,
                        fetch_mode=fetch_mode,
                    )
    elif iterable_cls is ValuesIterable:
        if not has_wrappers:
            if unified_session is not None:
                try:
                    result = unified_session.exec_values(
                        sql_str,
                        resolved_params,
                        qs._native_select_keys,
                        coercions_b,
                    )
                except Exception:
                    with conn.wrap_database_errors:
                        raise
            else:
                result = _execute_direct(
                    conn, wire_exec_values,
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    qs._native_select_keys,
                    coercions_b,
                    _resolve_wire_pg_prepare_threshold(conn),
                )
        else:
            pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
            select_keys = qs._native_select_keys
            status, result = _run_wrapped_select_call(
                conn,
                sql_str,
                resolved_params,
                (lambda s, p: unified_session.exec_values(s, p, select_keys, coercions_b))
                if unified_session is not None
                else (lambda s, p: wire_exec_values(vendor, target, s, p, select_keys, coercions_b, pt)),
            )
            if status == "short_circuit":
                return True, []
            if status == "fallback":
                return True, _hydrate_fallback_select_rows(
                    qs,
                    conn,
                    schema,
                    iterable_cls,
                    exec_items,
                    joins_by_key,
                    ann_aliases,
                    rel_offsets,
                    result,
                    can_hydrate_natively=can_hydrate_natively,
                    is_deferred_active=bool(is_deferred_active),
                    db_alias=db_alias,
                )
    elif iterable_cls is FlatValuesListIterable:
        if not has_wrappers:
            if unified_session is not None:
                try:
                    result = unified_session.exec_values_list(
                        sql_str,
                        resolved_params,
                        coercions_b,
                        True,
                    )
                except Exception:
                    with conn.wrap_database_errors:
                        raise
            else:
                result = _execute_direct(
                    conn, wire_exec_values_list,
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    coercions_b,
                    True,
                    _resolve_wire_pg_prepare_threshold(conn),
                )
        else:
            pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
            status, result = _run_wrapped_select_call(
                conn,
                sql_str,
                resolved_params,
                (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, True))
                if unified_session is not None
                else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, True, pt)),
            )
            if status == "short_circuit":
                return True, []
            if status == "fallback":
                return True, _hydrate_fallback_select_rows(
                    qs,
                    conn,
                    schema,
                    iterable_cls,
                    exec_items,
                    joins_by_key,
                    ann_aliases,
                    rel_offsets,
                    result,
                    can_hydrate_natively=can_hydrate_natively,
                    is_deferred_active=bool(is_deferred_active),
                    db_alias=db_alias,
                )
    else:
        if not has_wrappers:
            if unified_session is not None:
                try:
                    result = unified_session.exec_values_list(
                        sql_str,
                        resolved_params,
                        coercions_b,
                        False,
                    )
                except Exception:
                    with conn.wrap_database_errors:
                        raise
            else:
                result = _execute_direct(
                    conn, wire_exec_values_list,
                    vendor,
                    target,
                    sql_str,
                    resolved_params,
                    coercions_b,
                    False,
                    _resolve_wire_pg_prepare_threshold(conn),
                )
        else:
            pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
            status, result = _run_wrapped_select_call(
                conn,
                sql_str,
                resolved_params,
                (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
                if unified_session is not None
                else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
            )
            if status == "short_circuit":
                return True, []
            if status == "fallback":
                return True, _hydrate_fallback_select_rows(
                    qs,
                    conn,
                    schema,
                    iterable_cls,
                    exec_items,
                    joins_by_key,
                    ann_aliases,
                    rel_offsets,
                    result,
                    can_hydrate_natively=can_hydrate_natively,
                    is_deferred_active=bool(is_deferred_active),
                    db_alias=db_alias,
                )

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, None
    if v_convs and result:
        if iterable_cls is ModelIterable:
            if rel_offsets:
                _apply_model_and_rel_attr_converters_fast(
                    result, rel_base_mapped, rel_attr_mapped, conn
                )
            else:
                _apply_model_attr_converters_fast(result, base_attnames, v_convs, conn)
        elif iterable_cls is ValuesIterable:
            _apply_values_dict_converters_fast(result, qs._native_select_keys, v_convs, conn)
        elif iterable_cls is FlatValuesListIterable:
            result = _apply_flat_converters_fast(result, v_convs[0], conn)
        else:
            result = _apply_row_converters_fast(result, v_convs, conn)
    if iterable_cls is ModelIterable and result:
        apply_fetch_mode_to_models(
            result,
            fetch_mode,
            tuple((cn, p_idx) for cn, _m, _ta, _cs, _tl, _pk, _rv, p_idx in rel_spec_meta)
            if rel_offsets
            else None,
        )
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_count(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
) -> tuple[bool, int]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, 0

    conn = _unwrap_conn(conn)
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

    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        if unified_session is not None:
            try:
                result = unified_session.exec_count(sql_str, resolved_params)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            result = _execute_direct(
                conn, wire_exec_count,
                vendor, target, sql_str, resolved_params, _resolve_wire_pg_prepare_threshold(conn)
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)

        def _rust_count(eff_sql: str, eff_params: tuple[Any, ...]) -> Any:
            if unified_session is not None:
                return unified_session.exec_count(eff_sql, eff_params)
            return wire_exec_count(vendor, target, eff_sql, eff_params, pt)

        def _fb_count(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
            return _exec_raw_cursor_bypass_wrappers(
                conn, eff_sql, eff_params, eff_many, "one", shim
            )

        status, result = run_with_execute_wrappers(
            conn,
            sql_str,
            resolved_params,
            False,
            _rust_count,
            fallback_executor=_fb_count,
            rowcount_fn=lambda _r: 1,
            queries_logged=queries_logged,
        )
        if status == "short_circuit":
            return True, 0
        if status == "fallback":
            return True, int(result[0]) if result else 0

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

    conn = _unwrap_conn(conn)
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

    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        if unified_session is not None:
            try:
                result = unified_session.exec_exists(sql_str, resolved_params)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            result = _execute_direct(
                conn, wire_exec_exists,
                vendor, target, sql_str, resolved_params, _resolve_wire_pg_prepare_threshold(conn)
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)

        def _rust_exists(eff_sql: str, eff_params: tuple[Any, ...]) -> Any:
            if unified_session is not None:
                return unified_session.exec_exists(eff_sql, eff_params)
            return wire_exec_exists(vendor, target, eff_sql, eff_params, pt)

        def _fb_exists(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
            return _exec_raw_cursor_bypass_wrappers(
                conn, eff_sql, eff_params, eff_many, "one", shim
            )

        status, result = run_with_execute_wrappers(
            conn,
            sql_str,
            resolved_params,
            False,
            _rust_exists,
            fallback_executor=_fb_exists,
            rowcount_fn=lambda r: 1 if r else 0,
            queries_logged=queries_logged,
        )
        if status == "short_circuit":
            return True, False
        if status == "fallback":
            return True, result is not None

    if result is None:
        _WIRE_TELEMETRY.record_fallback("wire_exec_fallback")
        return False, False
    _WIRE_EXEC_INC()
    return True, bool(result)


def try_execute_wire_aggregate(
    conn: Any,
    sql_str: str,
    params: tuple[Any, ...],
    agg_metas: Any,
) -> tuple[bool, dict[str, Any] | None]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None

    conn = _unwrap_conn(conn)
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

    agg_tz_key: tuple[Any, ...] | None = None
    coerce_kinds_for_fb: tuple[str, ...]
    if type(agg_metas) is tuple:
        aliases_tup, coerce_value_pairs, empty_defaults_tup = agg_metas
        coercions_ba = bytearray(len(aliases_tup))
        for idx, (ck, vk) in enumerate(coerce_value_pairs):
            if ck == "datetime" and agg_tz_key is None:
                agg_tz_key = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(ck, vk, conn, agg_tz_key)
            if tag is None:
                _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return False, None
            coercions_ba[idx] = tag
        coercions_b = bytes(coercions_ba)
        coerce_kinds_for_fb = tuple(ck for ck, _vk in coerce_value_pairs)
    else:
        aliases_l: list[str] = []
        coercions_l: list[int] = []
        empty_defaults_l: list[Any] = []
        ck_l: list[str] = []
        for meta in agg_metas:
            if meta.coerce_kind == "datetime" and agg_tz_key is None:
                agg_tz_key = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(meta.coerce_kind, meta.value_kind, conn, agg_tz_key)
            if tag is None:
                _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
                return False, None
            aliases_l.append(meta.alias)
            coercions_l.append(tag)
            empty_defaults_l.append(meta.empty_default)
            ck_l.append(meta.coerce_kind)
        aliases_tup = tuple(aliases_l)
        coercions_b = bytes(coercions_l)
        empty_defaults_tup = tuple(empty_defaults_l)
        coerce_kinds_for_fb = tuple(ck_l)

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        _WIRE_TELEMETRY.record_fallback("non_primitive_or_converter")
        return False, None

    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        if unified_session is not None:
            try:
                result = unified_session.exec_aggregate(
                    sql_str,
                    resolved_params,
                    aliases_tup,
                    coercions_b,
                    empty_defaults_tup,
                )
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            result = _execute_direct(
                conn, wire_exec_aggregate,
                vendor,
                target,
                sql_str,
                resolved_params,
                aliases_tup,
                coercions_b,
                empty_defaults_tup,
                _resolve_wire_pg_prepare_threshold(conn),
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)

        def _rust_agg(eff_sql: str, eff_params: tuple[Any, ...]) -> Any:
            if unified_session is not None:
                return unified_session.exec_aggregate(
                    eff_sql, eff_params, aliases_tup, coercions_b, empty_defaults_tup
                )
            return wire_exec_aggregate(
                vendor, target, eff_sql, eff_params, aliases_tup, coercions_b, empty_defaults_tup, pt
            )

        def _fb_agg(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
            return _exec_raw_cursor_bypass_wrappers(
                conn, eff_sql, eff_params, eff_many, "one", shim
            )

        status, result = run_with_execute_wrappers(
            conn,
            sql_str,
            resolved_params,
            False,
            _rust_agg,
            fallback_executor=_fb_agg,
            rowcount_fn=lambda _r: 1,
            queries_logged=queries_logged,
        )
        if status == "short_circuit":
            return True, dict(zip(aliases_tup, empty_defaults_tup))
        if status == "fallback":
            if result is None:
                return True, dict(zip(aliases_tup, empty_defaults_tup))
            is_sqlite = conn.vendor == "sqlite"
            return True, {
                aliases_tup[idx]: coerce_output_value(
                    result[idx], coerce_kinds_for_fb[idx], is_sqlite, conn=conn
                )
                for idx in range(len(aliases_tup))
            }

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
    if not _DIRECT_DRIVER_ENABLED:
        return False, None
    conn = _unwrap_conn(conn)
    session = _get_unified_session_for_write(conn)
    if session is None:
        return False, None
    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None
    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        with conn.wrap_database_errors:
            result = session.exec_write(sql_str, resolved_params, returning_single)
        if result is None:
            return False, None
        _WIRE_EXEC_INC()
        if returning_single and type(result[1]) is SqliteRecompiledRows:
            return True, (result[0], conn.connection._convert_returning_rows(result[1])[0][0])
        return True, result

    def _rust_write(eff_sql: str, eff_params: tuple[Any, ...]) -> tuple[int, Any] | None:
        with conn.wrap_database_errors:
            return session.exec_write(eff_sql, eff_params, returning_single)

    fetch_mode = "write_returning_single" if returning_single else "write_rowcount"

    def _fb_write(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
        return _exec_raw_cursor_bypass_wrappers(
            conn, eff_sql, eff_params, eff_many, fetch_mode, shim
        )

    status, result = run_with_execute_wrappers(
        conn,
        sql_str,
        resolved_params,
        False,
        _rust_write,
        fallback_executor=_fb_write,
        rowcount_fn=lambda res: int(res[0]) if res else -1,
        queries_logged=queries_logged,
    )
    if status == "wire":
        _WIRE_EXEC_INC()
        if returning_single and type(result[1]) is SqliteRecompiledRows:
            return True, (result[0], conn.connection._convert_returning_rows(result[1])[0][0])
        return True, result
    if status == "fallback":
        return True, result
    if status == "short_circuit":
        return True, (0, None)
    return False, None


def _get_returning_wire_coercions(
    schema: ModelNativeSchema,
    ret_specs: tuple[FieldSpec, ...] | list[FieldSpec],
    conn: Any,
    tz_key: tuple[Any, ...] | None = None,
) -> tuple[bytes, tuple[tuple[int, Any, list[Any]], ...]] | None:
    if not uses_standard_db_converters(conn.ops):
        return None
    cacheable = _can_cache_converters(schema)
    ret_attnames = tuple(s.attname for s in ret_specs)
    eff_tz = (
        (_wire_tz_cache_key(conn) if tz_key is None else tz_key)
        if _schema_has_tz_sensitive_hybrid(schema)
        else None
    )
    cache_key = (conn.alias, conn.vendor, type(conn.ops), eff_tz, ret_attnames)
    cache = schema.__dict__.get("_wire_returning_cache") if cacheable else None
    if cache is not None:
        cached = cache.get(cache_key, _WIRE_RETURNING_MISS)
        if cached is not _WIRE_RETURNING_MISS:
            return cached
    coercions: list[int] = []
    custom_converters: list[tuple[int, Any, list[Any]]] = []
    for idx, spec in enumerate(ret_specs):
        res = _field_hybrid_wire_coercion(spec, schema.table, conn, eff_tz)
        if res is None or res[0] == _PG_CURSOR_COLUMN:
            entry: tuple[bytes, tuple[tuple[int, Any, list[Any]], ...]] | None = None
            break
        tag, conv_entry = res
        coercions.append(tag)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            custom_converters.append((idx, col_expr, combined))
    else:
        entry = (bytes(coercions), tuple(custom_converters))
    if not cacheable:
        return entry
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
    if not _DIRECT_DRIVER_ENABLED:
        return False, None
    conn = _unwrap_conn(conn)
    session = _get_unified_session_for_write(conn)
    if session is None:
        return False, None
    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None
    ret_meta = _get_returning_wire_coercions(schema, ret_specs, conn)
    if ret_meta is None:
        return False, None
    coercions_b, custom_converters = ret_meta
    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        with conn.wrap_database_errors:
            rows = session.exec_write_returning(sql_str, resolved_params, coercions_b)
        if rows is None:
            return False, None
        if type(rows) is SqliteRecompiledRows:
            _WIRE_EXEC_INC()
            values = conn.connection._convert_returning_rows(rows)
            return True, _convert_dbapi_returning_rows(schema, ret_specs, values, conn)
        if custom_converters:
            rows = apply_row_converters(rows, custom_converters, conn)
        _WIRE_EXEC_INC()
        return True, rows

    def _rust_write_ret(eff_sql: str, eff_params: tuple[Any, ...]) -> list[tuple[Any, ...]] | None:
        with conn.wrap_database_errors:
            return session.exec_write_returning(eff_sql, eff_params, coercions_b)

    def _fb_write_ret(eff_sql: Any, eff_params: Any, eff_many: bool, shim: _DirectWireCursorShim) -> Any:
        return _exec_raw_cursor_bypass_wrappers(
            conn, eff_sql, eff_params, eff_many, "write_returning_all", shim
        )

    status, rows = run_with_execute_wrappers(
        conn,
        sql_str,
        resolved_params,
        False,
        _rust_write_ret,
        fallback_executor=_fb_write_ret,
        rowcount_fn=len,
        queries_logged=queries_logged,
    )
    if status == "wire":
        if type(rows) is SqliteRecompiledRows:
            _WIRE_EXEC_INC()
            values = conn.connection._convert_returning_rows(rows)
            return True, _convert_dbapi_returning_rows(schema, ret_specs, values, conn)
        if custom_converters:
            rows = apply_row_converters(rows, custom_converters, conn)
        _WIRE_EXEC_INC()
        return True, rows
    if status == "fallback":
        return True, _convert_dbapi_returning_rows(schema, ret_specs, rows, conn)
    if status == "short_circuit":
        return True, []
    return False, None


def try_execute_wire_model_select(
    conn: Any,
    schema: ModelNativeSchema,
    db_alias: str,
    sql_str: str,
    params: tuple[Any, ...],
    selected_specs: tuple[FieldSpec, ...] | None = None,
    *,
    fetch_mode: Any = None,
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    conn = _unwrap_conn(conn)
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
        cols_for_fb = schema.columns
    else:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        cached_vals = _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if cached_vals is None or not cached_vals[0]:
            return False, None
        _, coercions_b, custom_converters = cached_vals
        attnames = tuple(s.attname for s in selected_specs)
        cols_for_fb = tuple(s.column for s in selected_specs)
        use_inline = not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )

    can_native = can_hydrate_model_natively(schema)
    queries_logged = is_debug_or_logged(conn)
    has_wrappers = (
        queries_logged
        or bool(conn.execute_wrappers)
        or (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    )

    def _hydrate_fb_models(fb_rows: list[tuple[Any, ...]]) -> list[Any]:
        bool_mask, fb_convs = resolve_column_converters(schema, cols_for_fb, conn)
        if fb_convs and fb_rows:
            fb_rows = apply_row_converters(fb_rows, fb_convs, conn)
        if can_native:
            res = hydrate_models(
                schema.model, ModelState, db_alias, attnames, list(bool_mask), fb_rows
            )
            apply_fetch_mode_to_models(res, fetch_mode)
            return res
        if conn.vendor == "sqlite" and any(bool_mask) and fb_rows:
            fb_rows = [
                tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask))
                for r in fb_rows
            ]
        return _hydrate_wire_rows_from_db(
            schema.model, db_alias, attnames, (), [], fb_rows, fetch_mode=fetch_mode
        )

    if can_native:
        if not has_wrappers:
            if unified_session is not None:
                try:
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
                except Exception:
                    with conn.wrap_database_errors:
                        raise
            else:
                result = _execute_direct(
                    conn, wire_exec_models,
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
                    _resolve_wire_pg_prepare_threshold(conn),
                )
        else:
            pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
            status, result = _run_wrapped_select_call(
                conn,
                sql_str,
                resolved_params,
                (
                    lambda s, p: unified_session.exec_models(
                        s, p, schema.model, ModelState, db_alias, attnames, coercions_b, use_inline
                    )
                )
                if unified_session is not None
                else (
                    lambda s, p: wire_exec_models(
                        vendor, target, s, p, schema.model, ModelState, db_alias, attnames, coercions_b, use_inline, pt
                    )
                ),
            )
            if status == "short_circuit":
                return True, []
            if status == "fallback":
                return True, _hydrate_fb_models(result)
        if result is None:
            return False, None
        if custom_converters and result:
            _apply_model_attr_converters_fast(result, attnames, custom_converters, conn)
        apply_fetch_mode_to_models(result, fetch_mode)
        _WIRE_EXEC_INC()
        return True, result

    if not has_wrappers:
        if unified_session is not None:
            try:
                rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            rows = _execute_direct(
                conn, wire_exec_values_list,
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
                _resolve_wire_pg_prepare_threshold(conn),
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
        status, rows = _run_wrapped_select_call(
            conn,
            sql_str,
            resolved_params,
            (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
            if unified_session is not None
            else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
        )
        if status == "short_circuit":
            return True, []
        if status == "fallback":
            return True, _hydrate_fb_models(rows)
    if rows is None:
        return False, None
    if custom_converters:
        rows = _apply_row_converters_fast(rows, custom_converters, conn)
    result = _hydrate_wire_rows_from_db(
        schema.model, db_alias, attnames, (), [], rows, fetch_mode=fetch_mode
    )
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
    conn = _unwrap_conn(conn)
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
        cols_for_fb = schema.columns
    else:
        exec_items = tuple(("col", (None, s.column)) for s in target_specs)
        cached_vals = _get_base_cols_wire_coercions_hybrid(schema, exec_items, conn)
        if cached_vals is None or not cached_vals[0]:
            return False, None
        _, coercions_b, custom_converters = cached_vals
        cols_for_fb = tuple(s.column for s in target_specs)

    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        if unified_session is not None:
            try:
                rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            rows = _execute_direct(
                conn, wire_exec_values_list,
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
                _resolve_wire_pg_prepare_threshold(conn),
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
        status, rows = _run_wrapped_select_call(
            conn,
            sql_str,
            resolved_params,
            (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
            if unified_session is not None
            else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
            queries_logged=queries_logged,
        )
        if status == "short_circuit":
            return True, []
        if status == "fallback":
            bool_mask, fb_convs = resolve_column_converters(schema, cols_for_fb, conn)
            if fb_convs and rows:
                rows = apply_row_converters(rows, fb_convs, conn)
            if conn.vendor == "sqlite" and any(bool_mask) and rows:
                rows = [
                    tuple(bool(v) if (b and v in (1, 0)) else v for v, b in zip(r, bool_mask))
                    for r in rows
                ]
            return True, rows
    if rows is None:
        return False, None
    if custom_converters:
        rows = apply_row_converters(rows, list(custom_converters), conn)
    _WIRE_EXEC_INC()
    return True, rows


def _plan_limit_one(
    spec: tuple[tuple[str | None, str, bool] | None, bool],
) -> tuple[str | None, bool] | None:
    order_pk, reverse_existing = spec
    if order_pk is None:
        return None, bool(reverse_existing)
    jk, col, desc = order_pk
    if jk is not None or reverse_existing:
        return None
    return col, bool(desc)


_PlanRead = tuple[Literal[True], list[Any]] | tuple[Literal[False], str | None]
_CONVERTER_FALLBACK: _PlanRead = (False, "non_primitive_or_converter")


def _column_decline(is_sqlite: bool, exec_plan: Any) -> _PlanRead:
    """Skip the SQL retry only when the same conversion applies and no parameters need adapting."""
    if is_sqlite and not exec_plan.has_opaque_params():
        return _CONVERTER_FALLBACK
    return False, None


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
    fetch_mode: Any = None,
) -> _PlanRead:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti or exec_plan.is_known_empty():
        return False, None
    if HAS_FETCH_MODES and fetch_mode is None:
        fetch_mode = getattr(qs, "_fetch_mode", None)

    if iterable_cls is not ModelIterable and iterable_cls is not ValuesIterable:
        return False, None

    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, None

    limit_one_arg = None
    if limit_one_spec is not None:
        limit_one_arg = _plan_limit_one(limit_one_spec)
        if limit_one_arg is None:
            return False, None

    if is_deferred_active is None:
        deferred = getattr(qs, "_native_deferred", None)
        is_deferred_active = bool(deferred and deferred[0])
    if is_deferred_active and iterable_cls is ModelIterable and not exec_items:
        return False, None

    if db_alias is None:
        db_alias = conn.alias if hasattr(conn, "alias") else qs.db

    is_sqlite = conn.vendor == "sqlite"
    tz_key = (
        _wire_tz_cache_key(conn)
        if iterable_cls is ModelIterable and _schema_has_tz_sensitive_hybrid(schema)
        else None
    )

    if (
        iterable_cls is ModelIterable
        and not ann_aliases
        and not rel_offsets
        and not is_deferred_active
        and not exec_items
    ):
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, tz_key
        )
        if not eligible:
            return _column_decline(is_sqlite, exec_plan)
        can_native = (
            can_hydrate_model_natively(schema)
            if can_hydrate_natively is None
            else can_hydrate_natively
        )
        sqlite_tz = is_sqlite and exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn, tz_key)
        if not can_native:
            try:
                if is_sqlite:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, coercions_b, False, limit_one_arg, sqlite_tz
                    )
                else:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, coercions_b, False, limit_one_arg
                    )
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if rows is None:
                return False, None
            if custom_converters and rows:
                rows = _apply_row_converters_fast(rows, custom_converters, conn)
            result = _hydrate_wire_rows_from_db(
                qs.model, db_alias, schema.attnames, (), [], rows, fetch_mode=fetch_mode
            )
        elif limit_one_arg is not None:
            try:
                if is_sqlite:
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
                        sqlite_tz,
                    )
                else:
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
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if result is not None and custom_converters:
                _apply_model_attr_converters_fast(result, schema.attnames, custom_converters, conn)
            if result is not None:
                apply_fetch_mode_to_models(result, fetch_mode)
        else:
            try:
                if is_sqlite:
                    result = unified_session.exec_plan_models(
                        exec_plan,
                        qs.model,
                        ModelState,
                        db_alias,
                        schema.attnames,
                        coercions_b,
                        use_inline,
                        sqlite_tz,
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
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if result is not None and custom_converters:
                _apply_model_attr_converters_fast(result, schema.attnames, custom_converters, conn)
            if result is not None:
                apply_fetch_mode_to_models(result, fetch_mode)
        if result is None:
            return False, None
        _WIRE_EXEC_INC()
        return True, result

    if (
        iterable_cls is ModelIterable
        and rel_offsets
        and not ann_aliases
        and not is_deferred_active
    ):
        sr_meta = _get_select_related_wire_meta(schema, rel_offsets, conn, tz_key)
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
                return _column_decline(is_sqlite, exec_plan)
            if can_hydrate_natively is not None:
                all_native_hydrate = can_hydrate_natively
            else:
                all_native_hydrate = can_hydrate_model_natively(schema) and all(
                    can_hydrate_model_natively(entry[1].target_schema) for entry in rel_offsets
                )
            sqlite_tz = is_sqlite and exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn, tz_key)
            sr_ok_inplace = False
            sr_base_mapped: tuple[tuple[str, Any, list[Any]], ...] = ()
            sr_rel_mapped: tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...] = ()
            if all_native_hydrate:
                if not sr_converters:
                    sr_ok_inplace = True
                else:
                    sr_conv_specs = [
                        (cache_name, t_attnames, col_start, pk_col_offset, parent_rel_idx)
                        for (
                            cache_name,
                            t_attnames,
                            _t_cb,
                            col_start,
                            pk_col_offset,
                            _rev,
                            parent_rel_idx,
                            _t_inl,
                        ) in rel_templates
                    ]
                    sr_ok_inplace, sr_base_mapped, sr_rel_mapped = _build_rel_attr_converter_plan(
                        schema.attnames, sr_conv_specs, sr_converters
                    )
            if sr_ok_inplace:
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
                try:
                    if is_sqlite:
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
                            sqlite_tz,
                        )
                    else:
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
                except Exception:
                    with conn.wrap_database_errors:
                        raise
                if result is None:
                    return False, None
                if sr_converters and result:
                    _apply_model_and_rel_attr_converters_fast(
                        result, sr_base_mapped, sr_rel_mapped, conn
                    )
                if result:
                    apply_fetch_mode_to_models(
                        result,
                        fetch_mode,
                        tuple((e[1].cache_name, e[3]) for e in rel_offsets),
                    )
                _WIRE_EXEC_INC()
                return True, result
            try:
                if is_sqlite:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, all_coercions_b, False, limit_one_arg, sqlite_tz
                    )
                else:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, all_coercions_b, False, limit_one_arg
                    )
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if rows is None:
                return False, None
            if sr_converters and rows:
                rows = _apply_row_converters_fast(rows, sr_converters, conn)
            if all_native_hydrate:
                rel_hydrate = [
                    (
                        cache_name,
                        rel_offsets[idx][1].target_schema.model,
                        t_attnames,
                        [False] * len(t_attnames),
                        col_start,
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
                result = hydrate_models_with_relations(
                    qs.model,
                    ModelState,
                    db_alias,
                    schema.attnames,
                    [False] * len(schema.attnames),
                    rel_hydrate,
                    rows,
                )
                apply_fetch_mode_to_models(
                    result,
                    fetch_mode,
                    tuple((e[1].cache_name, e[3]) for e in rel_offsets),
                )
            else:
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
                    qs.model, db_alias, schema.attnames, (), rel_meta, rows, fetch_mode=fetch_mode
                )
            _WIRE_EXEC_INC()
            return True, result

    if not exec_items:
        return False, None

    v_eligible, coercions_b, v_convs = _get_items_wire_coercions_hybrid(
        schema, exec_items, joins_by_key, conn, tz_key
    )
    if not v_eligible:
        return _column_decline(is_sqlite, exec_plan)

    sqlite_tz = is_sqlite and exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn, tz_key)

    if iterable_cls is ModelIterable:
        base_total_len = rel_offsets[0][2] if rel_offsets else len(exec_items)
        base_field_count = base_total_len - len(ann_aliases)
        if base_field_count < 0:
            return False, None
        if not is_deferred_active and base_field_count == len(schema.attnames):
            base_field_attnames = schema.attnames
        else:
            projected_atts = []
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
        rel_ok_inplace = True
        rel_base_mapped: tuple[tuple[str, Any, list[Any]], ...] = ()
        rel_attr_mapped: tuple[tuple[tuple[str, ...], tuple[tuple[str, Any, list[Any]], ...]], ...] = ()
        rel_spec_meta: list[tuple[str, type, tuple[str, ...], int, int, int, str | None, int | None]] = []
        if rel_offsets:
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
                rel_spec_meta.append(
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
            if v_convs and all_native_hydrate:
                rel_conv_specs = [
                    (cn, t_atts, cs, pk_off, p_idx)
                    for cn, _m, t_atts, cs, _tl, pk_off, _rev, p_idx in rel_spec_meta
                ]
                rel_ok_inplace, rel_base_mapped, rel_attr_mapped = _build_rel_attr_converter_plan(
                    base_attnames, rel_conv_specs, v_convs
                )

        if not all_native_hydrate or (rel_offsets and not rel_ok_inplace):
            try:
                if is_sqlite:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, coercions_b, False, limit_one_arg, sqlite_tz
                    )
                else:
                    rows = unified_session.exec_plan_values_list(
                        exec_plan, coercions_b, False, limit_one_arg
                    )
            except Exception:
                with conn.wrap_database_errors:
                    raise
            if rows is None:
                return False, None
            if v_convs and rows:
                rows = _apply_row_converters_fast(rows, v_convs, conn)
            if all_native_hydrate and rel_spec_meta:
                rel_hydrate = [
                    (cn, m, t_atts, [False] * t_len, cs, pk_off, rev, p_idx)
                    for cn, m, t_atts, cs, t_len, pk_off, rev, p_idx in rel_spec_meta
                ]
                result = hydrate_models_with_relations(
                    qs.model,
                    ModelState,
                    db_alias,
                    base_attnames,
                    [False] * len(base_attnames),
                    rel_hydrate,
                    rows,
                )
                apply_fetch_mode_to_models(
                    result,
                    fetch_mode,
                    tuple((cn, p_idx) for cn, _m, _ta, _cs, _tl, _pk, _rv, p_idx in rel_spec_meta),
                )
            else:
                result = _hydrate_wire_rows_from_db(
                    qs.model,
                    db_alias,
                    base_field_attnames,
                    ann_aliases,
                    rel_spec_meta,
                    rows,
                    fetch_mode=fetch_mode,
                )
            _WIRE_EXEC_INC()
            return True, result

        base_use_inline = not any(
            hasattr(getattr(qs.model, att, None), "__set__") for att in base_attnames
        )
        if rel_offsets:
            base_len = len(base_attnames)
            base_coercions_b = coercions_b if conn.vendor == "sqlite" else coercions_b[:base_len]
            rel_payload = [
                (
                    cn,
                    m,
                    t_atts,
                    coercions_b[cs : cs + t_len],
                    cs,
                    pk_off,
                    rev,
                    p_idx,
                    not any(hasattr(getattr(m, att, None), "__set__") for att in t_atts),
                )
                for cn, m, t_atts, cs, t_len, pk_off, rev, p_idx in rel_spec_meta
            ]
            try:
                if is_sqlite:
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
                        sqlite_tz,
                    )
                else:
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
            except Exception:
                with conn.wrap_database_errors:
                    raise
        elif limit_one_arg is not None:
            try:
                if is_sqlite:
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
                        sqlite_tz,
                    )
                else:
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
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            try:
                if is_sqlite:
                    result = unified_session.exec_plan_models(
                        exec_plan,
                        qs.model,
                        ModelState,
                        db_alias,
                        base_attnames,
                        coercions_b,
                        base_use_inline,
                        sqlite_tz,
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
            except Exception:
                with conn.wrap_database_errors:
                    raise
    else:
        try:
            if is_sqlite:
                result = unified_session.exec_plan_values(
                    exec_plan,
                    qs._native_select_keys,
                    coercions_b,
                    limit_one_arg,
                    sqlite_tz,
                )
            else:
                result = unified_session.exec_plan_values(
                    exec_plan,
                    qs._native_select_keys,
                    coercions_b,
                    limit_one_arg,
                )
        except Exception:
            with conn.wrap_database_errors:
                raise

    if result is None:
        return False, None
    if v_convs and result:
        if iterable_cls is ModelIterable:
            if rel_offsets:
                _apply_model_and_rel_attr_converters_fast(
                    result, rel_base_mapped, rel_attr_mapped, conn
                )
            else:
                _apply_model_attr_converters_fast(result, base_attnames, v_convs, conn)
        else:
            _apply_values_dict_converters_fast(result, qs._native_select_keys, v_convs, conn)
    if iterable_cls is ModelIterable and result:
        apply_fetch_mode_to_models(
            result,
            fetch_mode,
            tuple((cn, p_idx) for cn, _m, _ta, _cs, _tl, _pk, _rv, p_idx in rel_spec_meta)
            if rel_offsets
            else None,
        )
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_count(
    conn: Any,
    exec_plan: Any,
) -> tuple[bool, int]:
    if not _DIRECT_DRIVER_ENABLED or exec_plan.is_known_empty():
        return False, 0
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, 0
    try:
        if conn.vendor == "sqlite":
            sqlite_tz = exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn)
            result = unified_session.exec_plan_count(exec_plan, sqlite_tz)
        else:
            result = unified_session.exec_plan_count(exec_plan)
    except Exception:
        with conn.wrap_database_errors:
            raise
    if result is None:
        return False, 0
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_exists(
    conn: Any,
    exec_plan: Any,
) -> tuple[bool, bool]:
    if not _DIRECT_DRIVER_ENABLED or exec_plan.is_known_empty():
        return False, False
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, False
    try:
        if conn.vendor == "sqlite":
            sqlite_tz = exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn)
            result = unified_session.exec_plan_exists(exec_plan, sqlite_tz)
        else:
            result = unified_session.exec_plan_exists(exec_plan)
    except Exception:
        with conn.wrap_database_errors:
            raise
    if result is None:
        return False, False
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_aggregate(
    conn: Any,
    exec_plan: Any,
    rust_items: list[tuple[str, Any]],
    agg_metas: Any,
    elide_empty: bool = True,
) -> tuple[bool, dict[str, Any] | None]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, None

    tz_key: tuple[Any, ...] | None = None
    if type(agg_metas) is tuple:
        aliases_tup, coerce_value_pairs, empty_defaults_tup = agg_metas
        coercions_ba = bytearray(len(aliases_tup))
        for idx, (ck, vk) in enumerate(coerce_value_pairs):
            if ck == "datetime" and tz_key is None:
                tz_key = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(ck, vk, conn, tz_key)
            if tag is None:
                return False, None
            coercions_ba[idx] = tag
        coercions_b = bytes(coercions_ba)
    else:
        aliases_l: list[str] = []
        coercions_l: list[int] = []
        empty_defaults_l: list[Any] = []
        for meta in agg_metas:
            ck = meta.coerce_kind
            if ck == "datetime" and tz_key is None:
                tz_key = _wire_tz_cache_key(conn)
            tag = _map_agg_coercion(ck, meta.value_kind, conn, tz_key)
            if tag is None:
                return False, None
            aliases_l.append(meta.alias)
            coercions_l.append(tag)
            empty_defaults_l.append(meta.empty_default)
        aliases_tup = tuple(aliases_l)
        coercions_b = bytes(coercions_l)
        empty_defaults_tup = tuple(empty_defaults_l)

    try:
        if conn.vendor == "sqlite":
            result = unified_session.exec_plan_aggregate(
                exec_plan,
                rust_items,
                aliases_tup,
                coercions_b,
                empty_defaults_tup,
                elide_empty,
                _sqlite_tz_is_utc(conn, tz_key),
            )
        else:
            result = unified_session.exec_plan_aggregate(
                exec_plan,
                rust_items,
                aliases_tup,
                coercions_b,
                empty_defaults_tup,
                elide_empty,
            )
    except Exception:
        with conn.wrap_database_errors:
            raise
    if result is None:
        return False, None
    if not (elide_empty and exec_plan.is_known_empty()):
        _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_models(
    conn: Any,
    schema: ModelNativeSchema,
    db_alias: str,
    exec_plan: Any,
    selected_specs: tuple[FieldSpec, ...] | None = None,
    *,
    fetch_mode: Any = None,
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti or exec_plan.is_known_empty():
        return False, None
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        uconn = _unwrap_conn(conn)
        if is_supported_native_vendor(uconn) and (
            is_debug_or_logged(uconn)
            or bool(uconn.execute_wrappers)
            or (
                (
                    _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                    or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
                )
                and _is_cursor_wrapper_instrumented()
            )
        ):
            if _is_unified_conn(uconn) or not uconn.in_atomic_block:
                is_empty, sql_str, params = exec_plan.compile_select(uconn.vendor)
                if is_empty:
                    return True, []
                return try_execute_wire_model_select(
                    uconn,
                    schema,
                    db_alias,
                    sql_str,
                    params,
                    selected_specs=selected_specs,
                    fetch_mode=fetch_mode,
                )
        return False, None

    is_sqlite = conn.vendor == "sqlite"
    tz_key = _wire_tz_cache_key(conn) if _schema_has_tz_sensitive_hybrid(schema) else None

    if selected_specs is None:
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, tz_key
        )
        if not eligible:
            return False, None
        attnames = schema.attnames
    else:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items, {}, conn, tz_key
        )
        if not v_eligible:
            return False, None
        attnames = tuple(s.attname for s in selected_specs)
        use_inline = not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )

    can_native = can_hydrate_model_natively(schema)
    sqlite_tz = is_sqlite and exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn, tz_key)
    if can_native:
        try:
            if is_sqlite:
                result = unified_session.exec_plan_models(
                    exec_plan,
                    schema.model,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                    sqlite_tz,
                )
            else:
                result = unified_session.exec_plan_models(
                    exec_plan,
                    schema.model,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        except Exception:
            with conn.wrap_database_errors:
                raise
        if result is None:
            return False, None
        if custom_converters and result:
            _apply_model_attr_converters_fast(result, attnames, custom_converters, conn)
        apply_fetch_mode_to_models(result, fetch_mode)
        _WIRE_EXEC_INC()
        return True, result

    try:
        if is_sqlite:
            rows = unified_session.exec_plan_values_list(
                exec_plan, coercions_b, False, None, sqlite_tz
            )
        else:
            rows = unified_session.exec_plan_values_list(exec_plan, coercions_b, False, None)
    except Exception:
        with conn.wrap_database_errors:
            raise
    if rows is None:
        return False, None
    if custom_converters and rows:
        rows = _apply_row_converters_fast(rows, custom_converters, conn)
    result = _hydrate_wire_rows_from_db(
        schema.model, db_alias, attnames, (), [], rows, fetch_mode=fetch_mode
    )
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_plan_values_list(
    conn: Any,
    schema: ModelNativeSchema,
    exec_items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    exec_plan: Any,
    flat: bool,
    limit_one_spec: tuple[tuple[str | None, str, bool] | None, bool] | None = None,
) -> _PlanRead:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti or exec_plan.is_known_empty():
        return False, None
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, None

    limit_one_arg = None
    if limit_one_spec is not None:
        limit_one_arg = _plan_limit_one(limit_one_spec)
        if limit_one_arg is None:
            return False, None

    is_sqlite = conn.vendor == "sqlite"
    v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
        schema, exec_items, joins_by_key, conn
    )
    if not v_eligible:
        return _column_decline(is_sqlite, exec_plan)

    sqlite_tz = is_sqlite and exec_plan.has_opaque_params() and _sqlite_tz_is_utc(conn)
    try:
        if is_sqlite:
            out = unified_session.exec_plan_values_list(
                exec_plan, coercions_b, flat, limit_one_arg, sqlite_tz
            )
        else:
            out = unified_session.exec_plan_values_list(exec_plan, coercions_b, flat, limit_one_arg)
    except Exception:
        with conn.wrap_database_errors:
            raise
    if out is None:
        return False, None
    if custom_converters and out:
        if flat:
            out = _apply_flat_converters_fast(out, custom_converters[0], conn)
        else:
            out = _apply_row_converters_fast(out, custom_converters, conn)
    _WIRE_EXEC_INC()
    return True, out


def try_execute_wire_get_pk(
    conn: Any,
    schema: ModelNativeSchema,
    pk_val: Any,
    db_alias: str,
    *,
    can_hydrate_natively: bool | None = None,
    selected_specs: tuple[FieldSpec, ...] | None = None,
    fetch_mode: Any = None,
) -> _PlanRead:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, None

    is_sqlite = conn.vendor == "sqlite"
    tz_key = _wire_tz_cache_key(conn) if _schema_has_tz_sensitive_hybrid(schema) else None
    if selected_specs is None:
        eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, tz_key
        )
        if not eligible:
            if is_sqlite and (type(pk_val) in (int, str) or pk_val is None):
                return _CONVERTER_FALLBACK
            return False, None
        select_cols = schema.native_schema if is_sqlite and pk_val is not None else schema.columns
        attnames = schema.attnames
    else:
        exec_items = tuple(("col", (None, s.column)) for s in selected_specs)
        v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items, {}, conn, tz_key
        )
        if not v_eligible:
            return False, None
        select_cols = tuple(s.column for s in selected_specs)
        attnames = tuple(s.attname for s in selected_specs)
        use_inline = not any(
            hasattr(getattr(schema.model, att, None), "__set__") for att in attnames
        )

    can_native = (
        can_hydrate_model_natively(schema)
        if can_hydrate_natively is None
        else can_hydrate_natively
    )
    sqlite_tz = (
        is_sqlite
        and type(pk_val) is not int
        and type(pk_val) is not str
        and _sqlite_tz_is_utc(conn, tz_key)
    )
    if can_native:
        try:
            if is_sqlite:
                result = unified_session.exec_plan_get_pk(
                    schema.table,
                    schema.pk_spec.column,
                    select_cols,
                    pk_val,
                    schema.model,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                    sqlite_tz,
                )
            else:
                result = unified_session.exec_plan_get_pk(
                    schema.table,
                    schema.pk_spec.column,
                    select_cols,
                    pk_val,
                    schema.model,
                    ModelState,
                    db_alias,
                    attnames,
                    coercions_b,
                    use_inline,
                )
        except Exception:
            with conn.wrap_database_errors:
                raise
        if result is None:
            return False, None
        if custom_converters and result:
            _apply_model_attr_converters_fast(result, attnames, custom_converters, conn)
        apply_fetch_mode_to_models(result, fetch_mode)
        _WIRE_EXEC_INC()
        return True, result

    try:
        if is_sqlite:
            rows = unified_session.exec_plan_get_pk_rows(
                schema.table,
                schema.pk_spec.column,
                select_cols,
                pk_val,
                coercions_b,
                sqlite_tz,
            )
        else:
            rows = unified_session.exec_plan_get_pk_rows(
                schema.table,
                schema.pk_spec.column,
                select_cols,
                pk_val,
                coercions_b,
            )
    except Exception:
        with conn.wrap_database_errors:
            raise
    if rows is None:
        return False, None
    if custom_converters and rows:
        rows = _apply_row_converters_fast(rows, custom_converters, conn)
    result = _hydrate_wire_rows_from_db(
        schema.model, db_alias, attnames, (), [], rows, fetch_mode=fetch_mode
    )
    _WIRE_EXEC_INC()
    return True, result


def try_execute_wire_get_pk_rows(
    conn: Any,
    schema: ModelNativeSchema,
    target_specs: tuple[FieldSpec, ...],
    pk_val: Any,
    *,
    is_full: bool = False,
) -> tuple[bool, list[tuple[Any, ...]] | None]:
    if not _DIRECT_DRIVER_ENABLED or schema.is_mti:
        return False, None
    unified_session = _get_unified_session_fast(conn)
    if unified_session is None:
        return False, None

    is_sqlite = conn.vendor == "sqlite"
    tz_key = _wire_tz_cache_key(conn) if _schema_has_tz_sensitive_hybrid(schema) else None
    if is_full:
        eligible, coercions_b, _, custom_converters = _get_model_wire_meta_hybrid(
            schema, conn, tz_key
        )
        if not eligible:
            return False, None
        select_cols = schema.native_schema if is_sqlite and pk_val is not None else schema.columns
    else:
        exec_items = tuple(("col", (None, s.column)) for s in target_specs)
        v_eligible, coercions_b, custom_converters = _get_items_wire_coercions_hybrid(
            schema, exec_items, {}, conn, tz_key
        )
        if not v_eligible:
            return False, None
        select_cols = tuple(s.column for s in target_specs)

    sqlite_tz = (
        is_sqlite
        and type(pk_val) is not int
        and type(pk_val) is not str
        and _sqlite_tz_is_utc(conn, tz_key)
    )
    try:
        if is_sqlite:
            rows = unified_session.exec_plan_get_pk_rows(
                schema.table,
                schema.pk_spec.column,
                select_cols,
                pk_val,
                coercions_b,
                sqlite_tz,
            )
        else:
            rows = unified_session.exec_plan_get_pk_rows(
                schema.table,
                schema.pk_spec.column,
                select_cols,
                pk_val,
                coercions_b,
            )
    except Exception:
        with conn.wrap_database_errors:
            raise
    if rows is None:
        return False, None
    if custom_converters and rows:
        rows = apply_row_converters(rows, list(custom_converters), conn)
    _WIRE_EXEC_INC()
    return True, rows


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
    conn = _unwrap_conn(conn)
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
    queries_logged = is_debug_or_logged(conn)
    has_wrappers = (
        queries_logged
        or bool(conn.execute_wrappers)
        or (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    )

    def _finish_fb(fb_rows: list[tuple[Any, ...]]) -> list[Any]:
        bool_mask, fb_convs = resolve_column_converters(schema, (target_spec.column,), conn)
        if fb_convs and fb_rows:
            fb_rows = apply_row_converters(fb_rows, fb_convs, conn)
        if conn.vendor == "sqlite" and bool_mask and bool_mask[0] and fb_rows:
            fb_rows = [(bool(r[0]) if r[0] is not None else None,) for r in fb_rows]
        if flat:
            return [r[0] for r in fb_rows]
        return fb_rows

    if not has_wrappers:
        if unified_session is not None:
            try:
                out = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, flat)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            out = _execute_direct(
                conn, wire_exec_values_list,
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                flat,
                _resolve_wire_pg_prepare_threshold(conn),
            )
    else:
        pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
        status, out = _run_wrapped_select_call(
            conn,
            sql_str,
            resolved_params,
            (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, flat))
            if unified_session is not None
            else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, flat, pt)),
        )
        if status == "short_circuit":
            return True, []
        if status == "fallback":
            return True, _finish_fb(out)
    if out is None:
        return False, None
    if custom_converters and out:
        if flat:
            out = _apply_flat_converters_fast(out, custom_converters[0], conn)
        else:
            out = _apply_row_converters_fast(out, custom_converters, conn)
    _WIRE_EXEC_INC()
    return True, out


def try_execute_wire_models_with_key(
    conn: Any,
    schema: ModelNativeSchema,
    db_alias: str,
    sql_str: str,
    params: tuple[Any, ...],
    coercions: bytes,
    use_inline: bool,
) -> tuple[list[Any], list[Any]] | None:
    if not _DIRECT_DRIVER_ENABLED or conn.vendor != "postgresql" or not _is_unified_conn(conn):
        return None
    session = _get_unified_session_fast(conn)
    if session is None or not can_hydrate_model_natively(schema):
        return None
    resolved = _resolve_wire_params(params, conn)
    if resolved is None:
        return None
    with conn.wrap_database_errors:
        result = session.exec_models_with_key(
            sql_str, resolved, schema.model, ModelState, db_alias, schema.attnames, coercions, use_inline
        )
    if result is not None:
        _WIRE_EXEC_INC()
    return result


def try_execute_wire_coerced_rows(
    conn: Any,
    coercions_b: bytes,
    sql_str: str,
    params: tuple[Any, ...] | list[Any],
) -> tuple[bool, list[tuple[Any, ...]] | None, bool]:
    if not _DIRECT_DRIVER_ENABLED:
        return False, None, False
    conn = _unwrap_conn(conn)
    unified_session = None
    vendor: str | None = None
    target: str | None = None
    if _is_unified_conn(conn):
        unified_session, reason = _resolve_unified_session(conn)
        if reason is not None or unified_session is None:
            return False, None, False
        vendor = conn.vendor
    else:
        vendor, target, reason = _resolve_wire_target(conn)
        if reason is not None or vendor is None or target is None:
            return False, None, False

    if unified_session is None and vendor == "sqlite" and sql_uses_sqlite_custom_udf(sql_str):
        return False, None, False

    resolved_params = _resolve_wire_params(params, conn)
    if resolved_params is None:
        return False, None, False

    queries_logged = is_debug_or_logged(conn)
    if (
        not queries_logged
        and not conn.execute_wrappers
        and not (
            (
                _DjangoCursorWrapper.execute is not _STOCK_CURSOR_WRAPPER_EXECUTE
                or _DjangoCursorWrapper._execute is not _STOCK_CURSOR_WRAPPER__EXECUTE
            )
            and _is_cursor_wrapper_instrumented()
        )
    ):
        if unified_session is not None:
            try:
                rows = unified_session.exec_values_list(sql_str, resolved_params, coercions_b, False)
            except Exception:
                with conn.wrap_database_errors:
                    raise
        else:
            rows = _execute_direct(
                conn, wire_exec_values_list,
                vendor,
                target,
                sql_str,
                resolved_params,
                coercions_b,
                False,
                _resolve_wire_pg_prepare_threshold(conn),
            )
        if rows is None:
            return False, None, False
        _WIRE_EXEC_INC()
        return True, rows, False

    pt = None if unified_session is not None else _resolve_wire_pg_prepare_threshold(conn)
    status, rows = _run_wrapped_select_call(
        conn,
        sql_str,
        resolved_params,
        (lambda s, p: unified_session.exec_values_list(s, p, coercions_b, False))
        if unified_session is not None
        else (lambda s, p: wire_exec_values_list(vendor, target, s, p, coercions_b, False, pt)),
        queries_logged=queries_logged,
    )
    if status == "wire":
        _WIRE_EXEC_INC()
        return True, rows, False
    if status == "fallback":
        return True, rows, True
    if status == "short_circuit":
        return True, [], False
    return False, None, False


def can_pipeline_pg_batch(conn: Any) -> bool:
    if not _DIRECT_DRIVER_ENABLED or conn.vendor != "postgresql":
        return False
    if not _is_unified_conn(conn):
        return False
    session = _get_unified_session_fast(conn)
    return session is not None and hasattr(session, "exec_pipelined_batch")


def try_execute_wire_pipelined_batch(
    conn: Any,
    items: list[tuple[Any, int, tuple[Any, ...]]],
) -> tuple[bool, list[Any] | None]:
    if not _DIRECT_DRIVER_ENABLED or conn.vendor != "postgresql":
        return False, None
    if not _is_unified_conn(conn):
        return False, None
    session = _get_unified_session_fast(conn)
    if session is None or not hasattr(session, "exec_pipelined_batch"):
        return False, None
    try:
        res = session.exec_pipelined_batch(items)
    except Exception:
        with conn.wrap_database_errors:
            raise
    if res is None:
        return False, None
    out_list, executed_count = res
    if executed_count > 0:
        _WIRE_TELEMETRY.record_pipelined_batch(executed_count)
    return True, out_list


def _detach_connection_wrapper_after_fork(wrapper: Any) -> None:
    wdict = getattr(wrapper, "__dict__", None)
    if wdict is None:
        return

    rust_session = wdict.get("_stochelo_rust_session")
    if rust_session is not None and hasattr(rust_session, "discard_after_fork"):
        try:
            rust_session.discard_after_fork()
        except Exception:
            pass

    sqlite_session = wdict.get("_stochelo_sqlite_session")
    if sqlite_session is not None and hasattr(sqlite_session, "discard_after_fork"):
        try:
            sqlite_session.discard_after_fork()
        except Exception:
            pass

    old_conn = wdict.get("connection")
    if old_conn is not None:
        inner_sess = getattr(old_conn, "_session", None)
        if inner_sess is not None and hasattr(inner_sess, "discard_after_fork"):
            try:
                inner_sess.discard_after_fork()
            except Exception:
                pass
        else:
            # Retain non-Rust DBAPI handles in child without closing or GC-finalizing
            # so inherited sockets do not send Terminate on parent connections.
            _FORK_LEAKED_CONNECTIONS.append(old_conn)

    if "_stochelo_rust_session" in wdict or hasattr(wrapper, "_stochelo_rust_session"):
        wrapper._stochelo_rust_session = None
    if "_stochelo_sqlite_session" in wdict or hasattr(wrapper, "_stochelo_sqlite_session"):
        wrapper._stochelo_sqlite_session = None

    wrapper.connection = None
    wrapper.in_atomic_block = False
    wrapper.closed_in_transaction = False
    wrapper.needs_rollback = False
    wrapper.rollback_exc = None
    wrapper.savepoint_ids = []
    wrapper.savepoint_state = 0
    wrapper.atomic_blocks = []
    wrapper.run_on_commit = []
    wrapper.autocommit = False
    wrapper.health_check_done = False
    wrapper.close_at = None
    wrapper.errors_occurred = False
    wrapper._thread_ident = _THREAD_GET_IDENT()
    wrapper._thread_sharing_lock = threading.Lock()
    wrapper._thread_sharing_count = 0


def reset_after_fork() -> None:
    global _DRIVER_SCOPE_LOCK, _DISABLE_ON_EXIT
    _DRIVER_SCOPE_LOCK = threading.Lock()
    _DRIVER_SCOPES.clear()
    _DISABLE_ON_EXIT = False
    _native_reset_after_fork()
    _PG_DSN_CACHE.clear()
    _WIRE_TELEMETRY._lock = threading.Lock()

    async_mod = sys.modules.get("stochelo.async_wire")
    if async_mod is not None:
        reset_async = getattr(async_mod, "_reset_after_fork_python", None)
        if reset_async is not None:
            reset_async()

    try:
        if settings.configured:
            from django.db import connections as _django_connections

            for wrapper in _django_connections.all(initialized_only=True):
                _detach_connection_wrapper_after_fork(wrapper)
    except Exception:
        pass


def register_fork_handler() -> None:
    global _FORK_HOOK_REGISTERED
    if _FORK_HOOK_REGISTERED or not hasattr(os, "register_at_fork"):
        return
    _FORK_HOOK_REGISTERED = True
    os.register_at_fork(after_in_child=reset_after_fork)


register_fork_handler()
