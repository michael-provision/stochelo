import _thread
import codecs
from collections import namedtuple
from collections.abc import Callable, Iterator, Mapping, Sequence
import datetime
from decimal import Decimal
from functools import lru_cache
import getpass
import json
import os
import re
from types import SimpleNamespace
from typing import Any
import uuid
import zoneinfo

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

try:
    import psycopg
except ImportError as exc:
    raise ImproperlyConfigured(
        "Could not import Psycopg 3 for the Stochelo PostgreSQL backend. "
        "Install it with pip install 'stochelo[postgresql]'. "
        "If no psycopg-binary wheel is available, install system libpq and run "
        "pip install 'psycopg>=3.1.12,<4'."
    ) from exc

from psycopg import sql as psycopg_sql
from psycopg._queries import (
    MAX_CACHED_STATEMENT_LENGTH,
    MAX_CACHED_STATEMENT_PARAMS,
    PostgresClientQuery,
    PostgresQuery,
    _query2pg,
    _query2pg_nocache,
)
from psycopg.adapt import AdaptersMap, PyFormat, Transformer
from psycopg.pq import ExecStatus, Format
from psycopg.rows import tuple_row
from psycopg.types.array import ListDumper, register_array
from psycopg.types.datetime import DateLoader, IntervalLoader, TimestampLoader, TimestamptzLoader
from psycopg.types.hstore import HstoreLoader
from psycopg.types.json import Json, Jsonb
from psycopg.types.numeric import Int2, Int4, Int8, IntNumeric
from django.db.backends.base.base import NO_DB_ALIAS, BaseDatabaseWrapper
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.backends.postgresql.base import (
    Cursor as DjangoPgCursor,
    CursorDebugWrapper as DjangoPgCursorDebugWrapper,
    CursorMixin as DjangoPgCursorMixin,
    DatabaseWrapper as DjangoPgDatabaseWrapper,
    ServerBindingCursor,
    psycopg_version,
)
from django.db.backends.postgresql.introspection import (
    DatabaseIntrospection as DjangoPgDatabaseIntrospection,
    TableInfo as PgTableInfo,
)
from django.db.backends.postgresql.operations import (
    DatabaseOperations as DjangoPgDatabaseOperations,
)
from django.db.backends.postgresql.psycopg_any import IsolationLevel
from django.db.backends.postgresql.schema import (
    DatabaseSchemaEditor as DjangoPgDatabaseSchemaEditor,
)
from django.db.backends.utils import CursorDebugWrapper as BaseCursorDebugWrapper
from django.db.models import Index as DjangoIndex
from django.utils.asyncio import async_unsafe
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo._native import (
    PgDumpedParam,
    RustPgSession,
    pg_needs_client_side_binding as _needs_pg_client_side_binding,
    pg_positional_count,
)
from stochelo.apps import get_pg_max_prepared_statements
from stochelo.backends._signals import send_parent_connection_created
from stochelo.schema import has_pg_factory_options, pg_template_overrides
from stochelo.sync_pool import (
    SyncPgPool,
    close_sync_pools,
    get_or_create_sync_pool,
    parse_max_prepared_statements,
    parse_sync_pool_config,
)
from stochelo.coverage_ext import is_negative_number
from stochelo.wire import (
    pg_client_numeric_params,
    record_server_side_cursor_fetch,
    register_fork_handler,
    resolve_pg_prepare_threshold,
)

if psycopg_version() < (3, 2):
    from psycopg._queries import _validate_and_reorder_params
    from psycopg.copy import _parse_row_text, format_row_text
else:
    from psycopg._copy_base import _parse_row_text, format_row_text

    _validate_and_reorder_params = PostgresQuery.validate_and_reorder_params


register_fork_handler()

_SERVER_BINDABLE_TYPES = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        str,
        bytes,
        bytearray,
        memoryview,
        Decimal,
        datetime.date,
        datetime.datetime,
        datetime.time,
        datetime.timedelta,
        uuid.UUID,
        psycopg.Binary,
        Int2,
        Int4,
        Int8,
        IntNumeric,
    }
)
_MATCHES_PARAMS_BY_EXPRESSION_RE = re.compile(r"\b(?:GROUP\s+BY|DISTINCT)\b", re.IGNORECASE)
_COPY_FROM_STDIN_RE = re.compile(r"\bFROM\s+STDIN\b", re.IGNORECASE)
_NAMED_PARAM_RE = re.compile(r"%\(([^)]+)\)s")
_ZONEINFO_CACHE: dict[str, zoneinfo.ZoneInfo | None] = {"UTC": None, "Etc/UTC": None}
_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_OBJ_GETATTR = object.__getattribute__
_ORIG_DJANGO_PG_EXECUTE_SQL_FLUSH = (
    DjangoPgDatabaseOperations.execute_sql_flush
    if (
        getattr(DjangoPgDatabaseOperations.execute_sql_flush, "__module__", None)
        in ("django.db.backends.base.operations", "django.db.backends.postgresql.operations")
        and getattr(DjangoPgDatabaseOperations.execute_sql_flush, "__qualname__", None)
        in ("BaseDatabaseOperations.execute_sql_flush", "DatabaseOperations.execute_sql_flush")
    )
    else BaseDatabaseOperations.execute_sql_flush
    if (
        getattr(BaseDatabaseOperations.execute_sql_flush, "__module__", None)
        == "django.db.backends.base.operations"
        and getattr(BaseDatabaseOperations.execute_sql_flush, "__qualname__", None)
        == "BaseDatabaseOperations.execute_sql_flush"
    )
    else None
)


def _is_debug_or_logged(conn: Any) -> bool:
    if conn.force_debug_cursor:
        return True
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if wrapped is not _EMPTY_SETTING and type(conn).queries_logged is _BASE_QUERIES_LOGGED_PROP:
        return bool(wrapped.DEBUG)
    return bool(conn.queries_logged)


def _resolve_session_zoneinfo(tz_name: str | None) -> zoneinfo.ZoneInfo | None:
    if not tz_name:
        return None
    if tz_name in _ZONEINFO_CACHE:
        return _ZONEINFO_CACHE[tz_name]
    try:
        zi: zoneinfo.ZoneInfo | None = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        zi = None
    _ZONEINFO_CACHE[tz_name] = zi
    return zi

_ColumnBase = namedtuple(
    "Column",
    (
        "name",
        "type_code",
        "display_size",
        "internal_size",
        "precision",
        "scale",
        "null_ok",
    ),
)


def _resolve_pg_type_display(conn: Any, oid: Any) -> str:
    adapters = getattr(conn, "adapters", None)
    types_map = getattr(adapters, "types", None)
    if types_map is not None:
        getter = getattr(types_map, "get", None)
        if callable(getter):
            tinfo = getter(oid)
            if tinfo is not None:
                tname = getattr(tinfo, "name", None)
                if tname:
                    return str(tname)
    return str(oid)


class Column(_ColumnBase):
    def __new__(
        cls,
        name: Any,
        type_code: Any,
        display_size: Any,
        internal_size: Any,
        precision: Any,
        scale: Any,
        null_ok: Any,
        type_display: str | None = None,
    ) -> "Column":
        obj = _ColumnBase.__new__(
            cls, name, type_code, display_size, internal_size, precision, scale, null_ok
        )
        obj._type_display = type_display
        return obj

    @property
    def type_display(self) -> str:
        if self._type_display is not None:
            return self._type_display
        return str(self.type_code)

_ISOLATION_LEVEL_SQL = {
    IsolationLevel.READ_UNCOMMITTED: "READ UNCOMMITTED",
    IsolationLevel.READ_COMMITTED: "READ COMMITTED",
    IsolationLevel.REPEATABLE_READ: "REPEATABLE READ",
    IsolationLevel.SERIALIZABLE: "SERIALIZABLE",
}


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


def _normalize_pg_host_and_port(raw_host: Any, raw_port: Any) -> tuple[str, str]:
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
    if raw_port is not None and str(raw_port) != "":
        port = str(raw_port)
    elif socket_port is not None:
        port = socket_port
    else:
        port = os.environ.get("PGPORT") or "5432"
    return host, port


def _normalize_pg_host(raw_host: Any) -> str:
    host, _ = _normalize_pg_host_and_port(raw_host, None)
    return host


def _resolve_pg_prepare_threshold(options: Mapping[str, Any]) -> int | None:
    threshold, error = resolve_pg_prepare_threshold({"OPTIONS": options})
    if error is not None:
        raise ImproperlyConfigured(
            f"Invalid prepare_threshold {options['prepare_threshold']!r} specified. "
            "Use None or a non-negative integer."
        )
    return threshold


def _quote_pg_dsn_value(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _quote_pg_literal(value: Any) -> str:
    if value is None:
        return "NULL"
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
        dumped = value.dumps(value.obj) if value.dumps is not None else json.dumps(value.obj)
        if isinstance(dumped, bytes):
            dumped = dumped.decode()
        cast = "json" if isinstance(value, Json) else "jsonb"
        return "'" + dumped.replace("'", "''") + "'::" + cast
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_quote_pg_literal(x) for x in value)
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


def _quote_pg_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _render_pg_composable(query: psycopg_sql.Composable, context: Any) -> str:
    if psycopg_version() < (3, 2):
        if type(query) is psycopg_sql.Identifier:
            return ".".join(_quote_pg_ident(part) for part in query._obj)
        if type(query) is psycopg_sql.Composed:
            return "".join(_render_pg_composable(part, context) for part in query)
    return query.as_string(context)


def _strip_trailing_kw(rest: str, kw: str) -> str | None:
    klen = len(kw)
    if len(rest) > klen and rest[-klen:].upper() == kw and rest[-(klen + 1)].isspace():
        return rest[:-klen].rstrip()
    return None


def _parse_truncate_flush_sql(sql: str) -> tuple[list[str], bool, bool] | None:
    s = sql.strip()
    if s.endswith(";"):
        s = s[:-1].rstrip()
    if len(s) < 10 or s[:8].upper() != "TRUNCATE" or not s[8].isspace():
        return None
    rest = s[8:].strip()
    if not rest:
        return None
    cascade = False
    stripped = _strip_trailing_kw(rest, "CASCADE")
    if stripped is not None:
        cascade = True
        rest = stripped
    else:
        stripped = _strip_trailing_kw(rest, "RESTRICT")
        if stripped is not None:
            rest = stripped
    restart_identity = False
    stripped_ident = _strip_trailing_kw(rest, "IDENTITY")
    if stripped_ident is not None:
        stripped_restart = _strip_trailing_kw(stripped_ident, "RESTART")
        if stripped_restart is not None:
            restart_identity = True
            rest = stripped_restart
        else:
            stripped_continue = _strip_trailing_kw(stripped_ident, "CONTINUE")
            if stripped_continue is None:
                return None
            rest = stripped_continue
    if not rest:
        return None
    tables: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        while i < n and rest[i].isspace():
            i += 1
        if i >= n or rest[i] != '"':
            return None
        i += 1
        buf: list[str] = []
        closed = False
        while i < n:
            ch = rest[i]
            if ch == '"':
                if i + 1 < n and rest[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    i += 1
                    closed = True
                    break
            else:
                buf.append(ch)
                i += 1
        if not closed or not buf:
            return None
        tables.append("".join(buf))
        while i < n and rest[i].isspace():
            i += 1
        if i == n:
            break
        if rest[i] != ",":
            return None
        i += 1
        if i >= n:
            return None
    return (tables, restart_identity, cascade) if tables else None


def _parse_simple_truncate_sql(sql: str) -> tuple[list[str], bool] | None:
    parsed = _parse_truncate_flush_sql(sql)
    if parsed is None:
        return None
    tables, restart_identity, cascade = parsed
    if restart_identity:
        return None
    return (tables, cascade)


def _is_standalone_setval_sql(sql: str) -> bool:
    s = sql.strip()
    if s.endswith(";"):
        s = s[:-1].rstrip()
    if len(s) < 15 or s[:6].upper() != "SELECT" or not s[6].isspace():
        return False
    rest = s[6:].lstrip()
    if len(rest) < 8 or rest[:6].upper() != "SETVAL":
        return False
    after_fn = rest[6:].lstrip()
    if not after_fn.startswith("("):
        return False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                if s[i] == quote:
                    if i + 1 < n and s[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
        elif ch == ";":
            return False
        elif ch == "-" and i + 1 < n and s[i + 1] == "-":
            return False
        elif ch == "/" and i + 1 < n and s[i + 1] == "*":
            return False
        else:
            i += 1
    return True


def _resolve_wrapper_tz(wrapper: "DatabaseWrapper | None") -> tuple[bool, Any]:
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if wrapper is None:
        if wrapped is _EMPTY_SETTING:
            return False, None
        use_tz = bool(getattr(wrapped, "USE_TZ", False))
        if use_tz:
            return True, datetime.timezone.utc
        tz_name = getattr(wrapped, "TIME_ZONE", None)
        return False, _resolve_session_zoneinfo(tz_name)
    use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
    wdict = wrapper.__dict__
    if use_tz:
        tz = wdict.get("timezone")
        if tz is None:
            tz = wrapper.timezone
        return True, tz
    tz_name = wdict.get("timezone_name")
    if tz_name is None:
        tz_name = wrapper.timezone_name
    return False, _resolve_session_zoneinfo(tz_name)


class _DatetimeListDumper(ListDumper):
    def _find_list_element(self, values: list[Any], format: PyFormat) -> Any:
        sample = super()._find_list_element(values, format)
        if type(sample) is datetime.datetime and sample.utcoffset() is None:
            for item in self._flatiter(values, set()):
                if type(item) is datetime.datetime and item.utcoffset() is not None:
                    return item
        return sample


class _PgTextParameters:
    _encoding = "utf-8"

    def __init__(self, session: RustPgSession) -> None:
        self._session = session

    def parameter_status(self, name: bytes) -> bytes | None:
        value = self._session.parameter_status(name.decode())
        return value.encode() if value is not None else None


class _PsycopgAdaptContext:
    def __init__(self, adapters: AdaptersMap, session: RustPgSession | None = None) -> None:
        self.adapters = adapters
        self.pgconn = _PgTextParameters(session) if session is not None else None

    @property
    def connection(self):
        return self if self.pgconn is not None else None


def _uses_standard_json_dumper(value: Any) -> bool:
    return type(value) in (Json, Jsonb) and (value.dumps is None or value.dumps is json.dumps)


def _needs_client_side_params(sql_str: str, params: Any, *, many: bool = False) -> bool:
    has_untyped = False
    check_sign = "::" in sql_str or "-" in sql_str
    for row in params if many else (params,):
        values = row.values() if isinstance(row, Mapping) else row
        for value in values:
            if type(value) not in _SERVER_BINDABLE_TYPES and not _uses_standard_json_dumper(value):
                return True
            if value is None or type(value) is str:
                has_untyped = True
            elif type(value) is datetime.time and value.tzinfo is not None:
                return True
            elif check_sign and is_negative_number(value):
                return True
    return (
        _needs_pg_client_side_binding(sql_str, has_untyped)
        or _MATCHES_PARAMS_BY_EXPRESSION_RE.search(sql_str) is not None
    )


def _uses_server_side_binding(wrapper: "DatabaseWrapper | None") -> bool:
    if wrapper is None:
        return False
    options = wrapper.settings_dict.get("OPTIONS")
    return bool(options) and options.get("server_side_binding") is True


def _compose_pg_sql(sql_str: str, params: Any) -> str:
    if not params:
        return sql_str
    if isinstance(params, Mapping):
        def _repl_named(m: re.Match[str]) -> str:
            return _quote_pg_literal(params[m.group(1)])

        return _NAMED_PARAM_RE.sub(_repl_named, sql_str).replace("%%", "%")

    out: list[str] = []
    i = 0
    n = len(sql_str)
    p_idx = 0
    params_seq = tuple(params)
    while i < n:
        ch = sql_str[i]
        if ch in ("'", '"'):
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
            out.append(sql_str[start:i].replace("%%", "%"))
        elif ch == "%" and i + 1 < n:
            nxt = sql_str[i + 1]
            if nxt == "s" and p_idx < len(params_seq):
                out.append(_quote_pg_literal(params_seq[p_idx]))
                p_idx += 1
                i += 2
            elif nxt == "%":
                out.append("%")
                i += 2
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


_cached_positional_count = lru_cache()(pg_positional_count)


def _positional_count(sql: str) -> int | None:
    if len(sql) > MAX_CACHED_STATEMENT_LENGTH:
        return pg_positional_count(sql)
    return _cached_positional_count(sql)


def _compose_client_sql(sql: str, params: Any, context) -> str:
    query = PostgresClientQuery(Transformer.from_context(context))
    query.convert(sql, params)
    return query.query.decode()


_SIGNED_LIMITS = {Int2: 1 << 15, Int4: 1 << 31, Int8: 1 << 63}


def _needs_server_dumpers(params: Any, *, many: bool = False) -> bool:
    for row in params if many else (params,):
        if type(row) not in (tuple, list):
            return True
        for value in row:
            cls = type(value)
            if cls not in _SERVER_BINDABLE_TYPES and not _uses_standard_json_dumper(value):
                return True
            if cls is datetime.time and value.tzinfo is not None:
                return True
            limit = _SIGNED_LIMITS.get(cls)
            if limit is not None and not -limit <= value < limit:
                return True
    return False


def _server_params(sql: str, params: Any, context=None) -> tuple[str, Sequence[Any]]:
    if context is not None and (
        isinstance(context, Transformer)
        or _positional_count(sql) is None
        or _needs_server_dumpers(params)
    ):
        statement = PostgresQuery(Transformer.from_context(context))
        statement.convert(sql, params)
        values = []
        for oid, fmt, data in zip(statement.types, statement.formats or (), statement.params or (), strict=True):
            if data is not None:
                data = bytes(data) if fmt == Format.BINARY else bytes(data).decode()
            values.append(PgDumpedParam(oid, data))
        return statement.query.decode(), values
    query = sql.encode()
    if len(query) <= MAX_CACHED_STATEMENT_LENGTH and len(params) <= MAX_CACHED_STATEMENT_PARAMS:
        parse = _query2pg
    else:
        parse = _query2pg_nocache
    statement, _, order, parts = parse(query, "utf-8")
    return statement.decode(), _validate_and_reorder_params(parts, params, order)


def _batch_requires_conversion(sql: str, rows: Sequence[Any]) -> bool:
    count = _positional_count(sql)
    return count is None or any(type(row) not in (list, tuple) or len(row) != count for row in rows)


class RustPgOperations(DjangoPgDatabaseOperations):
    def __init__(self, connection):
        super().__init__(connection)
        self._flush_meta_cache: (
            tuple[
                int,
                int,
                frozenset[str],
                dict[str, tuple[str, ...]],
                dict[str, tuple[tuple[str, str, int, int], ...]],
            ]
            | None
        ) = None

    def compose_sql(self, sql, params):
        self.connection.ensure_connection()
        if not isinstance(self.connection.connection, _RustPgDbapiConnection):
            return super().compose_sql(sql, params)
        return self.connection.connection.compose_client_sql(str(sql), params)

    def last_executed_query(self, cursor, sql, params):
        if isinstance(self.connection.connection, psycopg.Connection):
            return super().last_executed_query(cursor, sql, params)
        last_q = getattr(cursor, "last_query", None)
        if last_q is not None:
            return last_q
        return _compose_pg_sql(str(sql), params)

    def _get_delete_safe_flush_meta(
        self, session: RustPgSession
    ) -> tuple[
        frozenset[str],
        dict[str, tuple[str, ...]],
        dict[str, tuple[tuple[str, str, int, int], ...]],
    ]:
        sid = session.session_id
        epoch = session.ddl_epoch
        cached = self._flush_meta_cache
        if cached is not None and cached[0] == sid and cached[1] == epoch:
            return cached[2], cached[3], cached[4]
        safe_list, fk_edges, seq_rows = session.get_delete_safe_flush_metadata()
        safe_set = frozenset(safe_list)
        incoming: dict[str, list[str]] = {}
        for ref_table, src_table in fk_edges:
            incoming.setdefault(ref_table, []).append(src_table)
        incoming_frozen = {k: tuple(v) for k, v in incoming.items()}
        table_seqs: dict[str, list[tuple[str, str, int, int]]] = {}
        for tbl_name, seq_schema, seq_name, start_val, seq_oid in seq_rows:
            table_seqs.setdefault(tbl_name, []).append(
                (seq_schema, seq_name, start_val, seq_oid)
            )
        table_seqs_frozen = {k: tuple(v) for k, v in table_seqs.items()}
        self._flush_meta_cache = (sid, epoch, safe_set, incoming_frozen, table_seqs_frozen)
        return safe_set, incoming_frozen, table_seqs_frozen

    def execute_sql_flush(self, sql_list):
        if (
            DjangoPgDatabaseOperations.execute_sql_flush
            is not _ORIG_DJANGO_PG_EXECUTE_SQL_FLUSH
        ):
            return super().execute_sql_flush(sql_list)
        if not sql_list:
            return
        conn = self.connection
        if (
            _is_debug_or_logged(conn)
            or conn.execute_wrappers
            or conn.in_atomic_block
            or conn.closed_in_transaction
            or conn.needs_rollback
            or not conn.autocommit
        ):
            super().execute_sql_flush(sql_list)
            return
        if conn._thread_ident != _thread.get_ident():
            conn.validate_thread_sharing()
        if conn.health_check_enabled and not conn.health_check_done:
            conn.close_if_health_check_failed()
        if conn.connection is None:
            conn.ensure_connection()
        session = conn._stochelo_rust_session
        if (
            session is None
            or session.in_transaction
            or conn.connection._bound_cursor_factory is not _DEFAULT_CURSOR
        ):
            super().execute_sql_flush(sql_list)
            return

        parsed = _parse_truncate_flush_sql(sql_list[0])
        if parsed is not None and (
            len(sql_list) == 1
            or all(_is_standalone_setval_sql(stmt) for stmt in sql_list[1:])
        ):
            target_tables, restart_identity, has_cascade = parsed
            extra_setvals = list(sql_list[1:]) if len(sql_list) > 1 else []
            with conn.wrap_database_errors:
                safe_tables, incoming_fks, table_seqs = self._get_delete_safe_flush_meta(session)
                target_set = set(target_tables)
                if has_cascade:
                    closure = set(target_set)
                    stack = list(target_set)
                    while stack:
                        tbl = stack.pop()
                        for ref in incoming_fks.get(tbl, ()):
                            if ref not in closure:
                                closure.add(ref)
                                stack.append(ref)
                    can_delete = all(t in safe_tables for t in closure)
                    check_tables = sorted(closure)
                else:
                    can_delete = all(
                        t in safe_tables
                        and all(ref in target_set for ref in incoming_fks.get(t, ()))
                        for t in target_set
                    )
                    check_tables = sorted(target_set)
                if can_delete and check_tables:
                    check_seqs: list[tuple[str, str, int, int]] = []
                    if restart_identity:
                        seen_oids: set[int] = set()
                        for tbl in check_tables:
                            for seq_entry in table_seqs.get(tbl, ()):
                                seq_oid = seq_entry[3]
                                if seq_oid not in seen_oids:
                                    seen_oids.add(seq_oid)
                                    check_seqs.append(seq_entry)
                    if check_seqs:
                        nonempty_flags, advanced_flags = session.check_flush_state(
                            check_tables, check_seqs
                        )
                        advanced_seqs = [
                            (seq_schema, seq_name)
                            for (seq_schema, seq_name, _, _), is_adv in zip(
                                check_seqs, advanced_flags
                            )
                            if is_adv
                        ]
                    else:
                        nonempty_flags = session.check_nonempty_tables(check_tables)
                        advanced_seqs = []
                    nonempty = [
                        tbl
                        for tbl, has_rows in zip(check_tables, nonempty_flags)
                        if has_rows
                    ]
                    if not nonempty and not advanced_seqs and not extra_setvals:
                        return
                    batch: list[str] = []
                    if nonempty:
                        quoted = [_quote_pg_ident(t) for t in nonempty]
                        batch.append(
                            f"LOCK TABLE {', '.join(quoted)} IN ACCESS EXCLUSIVE MODE"
                        )
                        batch.append("SET CONSTRAINTS ALL DEFERRED")
                        batch.extend(f"DELETE FROM {q}" for q in quoted)
                    for seq_schema, seq_name in advanced_seqs:
                        batch.append(
                            f"ALTER SEQUENCE {_quote_pg_ident(seq_schema)}.{_quote_pg_ident(seq_name)} RESTART"
                        )
                    batch.extend(extra_setvals)
                    session.exec_sql_flush_batch(batch)
                    return

        with conn.wrap_database_errors:
            session.exec_sql_flush_batch(list(sql_list))


class RustPgIntrospection(DjangoPgDatabaseIntrospection):
    def _fast_introspect_session(self, cursor: Any = None) -> RustPgSession | None:
        conn = self.connection
        if (
            _is_debug_or_logged(conn)
            or conn.execute_wrappers
            or conn.closed_in_transaction
            or conn.needs_rollback
        ):
            return None
        if cursor is not None and isinstance(cursor, BaseCursorDebugWrapper):
            return None
        if conn._thread_ident != _thread.get_ident():
            conn.validate_thread_sharing()
        if conn.health_check_enabled and not conn.health_check_done:
            conn.close_if_health_check_failed()
        if conn.connection is None:
            conn.ensure_connection()
        session = conn._stochelo_rust_session
        if session is None or conn.connection._bound_cursor_factory is not _DEFAULT_CURSOR:
            return None
        if cursor is not None:
            raw_cur = getattr(cursor, "cursor", cursor)
            if not (isinstance(raw_cur, _RustPgDbapiCursor) and raw_cur._session is session):
                return None
        return session

    def get_constraints(self, cursor, table_name):
        session = self._fast_introspect_session(cursor)
        if session is not None:
            with self.connection.wrap_database_errors:
                return session.introspect_constraints(
                    table_name,
                    self.index_default_access_method,
                    DjangoIndex.suffix,
                    django.VERSION >= (6, 1),
                )
        return super().get_constraints(cursor, table_name)

    def get_table_list(self, cursor):
        session = self._fast_introspect_session(cursor)
        if session is not None:
            with self.connection.wrap_database_errors:
                rows = session.introspect_table_list()
            ignored = self.ignored_tables
            if ignored:
                return [PgTableInfo(*row) for row in rows if row[0] not in ignored]
            return [PgTableInfo(*row) for row in rows]
        return super().get_table_list(cursor)

    def table_names(self, cursor=None, include_views=False):
        if cursor is None and not self.ignored_tables:
            session = self._fast_introspect_session(None)
            if session is not None:
                with self.connection.wrap_database_errors:
                    return session.introspect_table_names(bool(include_views))
        return super().table_names(cursor=cursor, include_views=include_views)


class RustPgSchemaEditor(DjangoPgDatabaseSchemaEditor):
    def quote_value(self, value):
        raw_connection = self.connection.connection
        if isinstance(raw_connection, psycopg.Connection):
            return super().quote_value(value)
        context = raw_connection.adapt_context if raw_connection is not None else None
        return psycopg_sql.quote(value, context)


try:
    from psycopg.pq import (
        ConnStatus as _PQConnStatus,
        TransactionStatus as _PQTransactionStatus,
    )
except Exception:
    _PQConnStatus = None
    _PQTransactionStatus = None

_CONN_STATUS_OK: Any = _PQConnStatus.OK if _PQConnStatus is not None else 0
_CONN_STATUS_BAD: Any = _PQConnStatus.BAD if _PQConnStatus is not None else 1
_TX_STATUS_IDLE: Any = _PQTransactionStatus.IDLE if _PQTransactionStatus is not None else 0
_TX_STATUS_INTRANS: Any = (
    _PQTransactionStatus.INTRANS if _PQTransactionStatus is not None else 2
)
_TX_STATUS_INERROR: Any = (
    _PQTransactionStatus.INERROR if _PQTransactionStatus is not None else 3
)
_TX_STATUS_UNKNOWN: Any = (
    _PQTransactionStatus.UNKNOWN if _PQTransactionStatus is not None else 4
)


class _RustPgConnectionInfo:
    def __init__(
        self,
        session: RustPgSession,
        conn: "_RustPgDbapiConnection | None" = None,
    ) -> None:
        self._session = session
        self._conn = conn
        try:
            self._server_version_cache: int | None = int(session.server_version)
        except Exception:
            self._server_version_cache = None

    def _is_dead(self) -> bool:
        if self._conn is not None and (self._conn._closed or self._conn._broken):
            return True
        try:
            return bool(self._session.is_closed())
        except Exception:
            return True

    @property
    def status(self) -> Any:
        return _CONN_STATUS_BAD if self._is_dead() else _CONN_STATUS_OK

    @property
    def transaction_status(self) -> Any:
        if self._is_dead():
            return _TX_STATUS_UNKNOWN
        try:
            in_transaction, aborted = self._session.transaction_state
        except Exception:
            return _TX_STATUS_UNKNOWN
        if aborted:
            return _TX_STATUS_INERROR
        return _TX_STATUS_INTRANS if in_transaction else _TX_STATUS_IDLE

    @property
    def encoding(self) -> str:
        raw: str | None = None
        try:
            raw = self.parameter_status("client_encoding")
        except Exception:
            raw = None
        enc = raw or "UTF8"
        try:
            return codecs.lookup(enc).name
        except LookupError:
            return enc

    @property
    def vendor(self) -> str:
        return "PostgreSQL"

    @property
    def server_version(self) -> int:
        if self._conn is not None:
            self._conn._check_open()
        if self._server_version_cache is not None:
            return self._server_version_cache
        ver = int(self._session.server_version)
        self._server_version_cache = ver
        return ver

    @property
    def backend_pid(self) -> int:
        if self._conn is not None:
            self._conn._check_open()
        return self._session.backend_pid

    def parameter_status(self, name: str) -> str | None:
        if self._conn is not None:
            self._conn._check_open()
        return self._session.parameter_status(name)


_RustPgConnInfo = _RustPgConnectionInfo


class _RustPgCopy:
    """A psycopg-style COPY context manager that buffers the whole payload in memory."""

    def __init__(self, cursor: "_RustPgDbapiCursor", statement: str) -> None:
        self._cursor = cursor
        self._statement = statement
        self._is_copy_in = _COPY_FROM_STDIN_RE.search(statement) is not None
        self._chunks: Iterator[bytes] = iter(())
        self._pending = bytearray()
        self._transformer = Transformer.from_context(cursor._parameter_context())
        self._has_loaders = False

    def __enter__(self) -> "_RustPgCopy":
        self._cursor._reset_result()
        if not self._is_copy_in:
            self._cursor._check_open()
            self._chunks = iter(self._cursor._session.dbapi_copy_out(self._statement))
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._is_copy_in and exc_type is None:
            self._cursor._check_open()
            self._cursor.rowcount = self._cursor._session.dbapi_copy_in(
                self._statement, bytes(self._pending)
            )

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks

    def read(self) -> bytes:
        return next(self._chunks, b"")

    def set_types(self, types: Sequence[int | str]) -> None:
        registry = self._transformer.adapters.types
        oids = [t if isinstance(t, int) else registry.get_oid(t) for t in types]
        if self._is_copy_in:
            self._transformer.set_dumper_types(oids, psycopg.pq.Format.TEXT)
        else:
            self._set_loader_oids(oids)

    def _set_loader_oids(self, oids: Sequence[int]) -> None:
        self._transformer.set_loader_types(oids, psycopg.pq.Format.TEXT)
        self._has_loaders = True

    def read_row(self) -> tuple[Any, ...] | None:
        chunk = self.read()
        if not chunk:
            return None
        if not self._has_loaders:
            self._set_loader_oids([0] * (chunk.count(b"\t") + 1))
        return _parse_row_text(chunk, self._transformer)

    def rows(self) -> Iterator[tuple[Any, ...]]:
        return iter(self.read_row, None)

    def write(self, data: str | bytes | bytearray | memoryview) -> None:
        self._pending += data.encode() if isinstance(data, str) else data

    def write_row(self, row: Any) -> None:
        format_row_text(row, self._transformer, self._pending)


class _PgResultMetadata:
    def __init__(self, columns: list[Column] | None, count: int | None):
        self._columns = columns or ()
        self.nfields = len(self._columns)
        self.ntuples = count or 0
        self.status = (
            ExecStatus.TUPLES_OK
            if columns is not None and count is not None
            else ExecStatus.COMMAND_OK
        )

    def fname(self, index: int) -> bytes | None:
        if 0 <= index < self.nfields:
            return self._columns[index].name.encode()
        return None

    def ftype(self, index: int) -> int:
        return self._columns[index].type_code if 0 <= index < self.nfields else 0


class _ClientQuote(psycopg.adapt.Dumper):
    def __init__(self, source):
        super().__init__(source.cls)
        self._source = source

    def dump(self, obj):
        return self._source.dump(obj)


class _PgDumperAdapters(AdaptersMap):
    def __init__(self, template, connection):
        super().__init__(template)
        self.custom_dumpers = template.custom_dumpers
        self._connection = connection

    def _bind(self, dumper):
        if dumper not in self.custom_dumpers or not issubclass(dumper, psycopg.adapt.Dumper):
            return dumper
        context = SimpleNamespace(connection=self._connection, adapters=self)

        class CursorDumper(dumper):
            def __init__(self, cls, tx):
                super().__init__(cls, context)

            if dumper.quote is psycopg.adapt.Dumper.quote:
                def quote(self, obj):
                    return _ClientQuote(self).quote(obj)

        return CursorDumper

    def get_dumper(self, cls, format):
        return self._bind(super().get_dumper(cls, format))

    def get_dumper_by_oid(self, oid, format):
        return self._bind(super().get_dumper_by_oid(oid, format))


def _extension_array_adapters(info, oid):
    if info is None or info.name not in ("hstore", "citext") or oid != info.array_oid:
        return None
    expected = AdaptersMap()
    register_array(info, expected)
    return expected


class _PgAdapters(AdaptersMap):
    _snapshot = None

    def __init__(self, template: AdaptersMap) -> None:
        super().__init__(template)
        self.custom_dumpers = getattr(template, "custom_dumpers", frozenset())
        self.custom_loaders = getattr(template, "custom_loaders", frozenset())
        self.requires_cursor = getattr(template, "requires_cursor", False)

    def for_parameters(self, connection):
        if self.custom_dumpers:
            return _PgDumperAdapters(self, connection)
        return self

    def snapshot(self):
        if self._snapshot is None:
            self._snapshot = _PgAdapters(self)
        return self._snapshot

    def register_dumper(self, cls, dumper):
        super().register_dumper(cls, dumper)
        self._snapshot = None
        if dumper is _DatetimeListDumper:
            return
        if cls is None and dumper.oid:
            expected = _extension_array_adapters(self.types.get(dumper.oid), dumper.oid)
            if expected is not None and dumper is expected.get_dumper_by_oid(dumper.oid, dumper.format):
                return
        if cls is dict and dumper.__module__ == "psycopg.types.hstore":
            return
        self.custom_dumpers = self.custom_dumpers | {dumper}
        self.requires_cursor = True

    def register_loader(self, oid, loader):
        super().register_loader(oid, loader)
        self._snapshot = None
        if loader.format == Format.TEXT:
            if isinstance(oid, str):
                oid = self.types[oid].oid
            self.custom_loaders = self.custom_loaders | {oid}
            info = self.types.get(oid)
            if info is not None and info.name == "hstore" and loader is HstoreLoader:
                return
            expected = _extension_array_adapters(info, oid)
            if expected is not None and loader is expected.get_loader(oid, loader.format):
                return
            self.requires_cursor = True


class _RustPgCursorMixin(DjangoPgCursorMixin):
    _encoding = "utf-8"
    _make_row: Callable[..., Any]
    _has_result = False
    _result_size: int | None = None
    _result_loaders = frozenset()
    _private_adapters = False
    _dumper_query = None
    _dump_transformer = None

    @property
    def adapters(self) -> _PgAdapters:
        if not self._private_adapters:
            self._adapters = _PgAdapters(self._adapters)
            self._private_adapters = True
        return self._adapters

    _result_formats = None

    def _resolve_tz(self) -> tuple[bool, Any]:
        use_tz, tz = _resolve_wrapper_tz(self._wrapper)
        if not use_tz:
            formats = self._result_formats or self._session
            tz = _resolve_session_zoneinfo(formats.parameter_status("TimeZone"))
        return use_tz, tz

    @staticmethod
    def _is_absolute_scroll(mode: str) -> bool:
        if mode not in ("relative", "absolute"):
            raise ValueError(f"bad mode: {mode}. It should be 'relative' or 'absolute'")
        return mode == "absolute"

    def _parameter_context(self):
        return self._dump_transformer or self._adapters

    @property
    def pgresult(self) -> _PgResultMetadata | None:
        if not self._has_result or self._closed:
            return None
        return _PgResultMetadata(self.description, self._result_size)

    @property
    def row_factory(self):
        return self._row_factory

    @row_factory.setter
    def row_factory(self, factory):
        self._row_factory = factory
        if self._has_result:
            self._set_row_maker()

    def _set_row_maker(self) -> None:
        self._has_result = True
        if self._row_factory is tuple_row:
            self._make_row = tuple
        else:
            maker = self._row_factory(self)
            if psycopg.pq.__impl__ == "python" and maker is not tuple:
                self._make_row = lambda row: maker(list(row))
            else:
                self._make_row = maker
        self._result_loaders = self._adapters.custom_loaders
        self._text_loader = None if self._result_loaders else (
            self._result_formats.load_text if self._result_formats else self.connection.load_text
        )
        if self._result_loaders and self.description:
            tx = self.connection.text_transformer(self._adapters, self)
            tx.set_loader_types([col.type_code for col in self.description], Format.TEXT)
            make_row = self._make_row
            self._make_row = lambda row: make_row(tx.load_sequence(row))

    @property
    def closed(self) -> bool:
        return self._closed

    def _check_open(self) -> None:
        if self._closed:
            raise psycopg.InterfaceError("the cursor is closed")
        self.connection._check_open()

    def _to_query_text(self, query: Any) -> str:
        if self._adapters.custom_dumpers and self._dumper_query is not query:
            self._dump_transformer = Transformer(self._adapters.for_parameters(self.connection))
            self._dumper_query = query
        if type(query) is str:
            return query
        if isinstance(query, psycopg_sql.Composable):
            return _render_pg_composable(query, self._parameter_context())
        if isinstance(query, bytes):
            return query.decode()
        return str(query)


class _RustPgDbapiCursor(_RustPgCursorMixin):
    arraysize = 1

    def __init__(
        self,
        conn: "_RustPgDbapiConnection",
        wrapper: "DatabaseWrapper | None",
        *,
        row_factory: Any = None,
    ) -> None:
        self.connection = conn
        self._adapters = conn.adapters.snapshot()
        self._row_factory = row_factory or getattr(conn, "row_factory", tuple_row)
        self._session: RustPgSession = conn._session
        self._wrapper = wrapper
        self._col_meta: list[tuple[Any, ...]] | None = None
        self._description_cache: list[Column] | None = None
        self.rowcount: int = -1
        self._last_sql: str | None = None
        self._last_params: Any = None
        self._last_query_cache: str | None = None
        self._rows = []
        self._results: list[tuple] = []
        self._result_index = 0
        self._idx: int = 0
        self._closed: bool = False

    @property
    def description(self) -> list[Column] | None:
        if self._description_cache is None and self._col_meta is not None:
            self._description_cache = [
                Column(
                    name,
                    oid,
                    dsize,
                    isize,
                    prec,
                    scale,
                    None,
                    _resolve_pg_type_display(self.connection, oid),
                )
                for name, oid, dsize, isize, prec, scale in self._col_meta
            ]
        return self._description_cache

    @description.setter
    def description(self, value: list[Column] | None) -> None:
        self._col_meta = None
        self._description_cache = value

    @property
    def last_query(self) -> str | None:
        if self._last_query_cache is None and self._last_sql is not None:
            self._last_query_cache = _compose_pg_sql(self._last_sql, self._last_params)
        return self._last_query_cache

    @property
    def query(self) -> bytes | None:
        q = self.last_query
        return q.encode("utf-8") if q is not None else None

    def _reset_result(self) -> None:
        self._rows = []
        self._results.clear()
        self._result_index = 0
        self._has_result = False
        self._idx = 0
        self._col_meta = None
        self._description_cache = None
        self.rowcount = -1
        self._last_sql = None
        self._last_params = None
        self._last_query_cache = None

    @property
    def rownumber(self) -> int | None:
        return self._idx if self._col_meta is not None else None

    def _check_result(self) -> None:
        self._check_open()
        if self._col_meta is None:
            raise psycopg.ProgrammingError("no result available")
        if self._result_loaders is not self._adapters.custom_loaders:
            self._set_row_maker()

    def scroll(self, value: int, mode: str = "relative") -> None:
        self._check_result()
        position = value if self._is_absolute_scroll(mode) else self._idx + value
        if not 0 <= position < len(self._rows):
            raise IndexError("position out of bound")
        self._idx = position

    def _bind_on_client(self) -> bool:
        return not _uses_server_side_binding(self._wrapper)

    def execute(self, query: Any, params: Any = None) -> "_RustPgDbapiCursor":
        self._check_open()
        self._reset_result()
        self._results = self._execute(self._to_query_text(query), params, many=False)
        return self.set_result(0)

    def _execute(self, sql_str: str, params: Any, *, many: bool) -> list[tuple]:
        exec_params = params
        client_binding = self._bind_on_client()
        native_sql = False
        if params is not None:
            convert = type(params) not in (list, tuple) or len(params) != _positional_count(sql_str)
            if client_binding:
                if (
                    self._adapters.custom_dumpers
                    or convert
                    or "$" in sql_str
                    or (params and _needs_client_side_params(sql_str, params))
                ):
                    sql_str = _compose_client_sql(sql_str, params, self._parameter_context())
                    exec_params = None
                elif params:
                    exec_params = pg_client_numeric_params(params)
            elif convert or self._adapters.custom_dumpers or _needs_server_dumpers(params):
                native_sql = True
        self._last_sql = sql_str
        self._last_params = tuple(exec_params) if type(exec_params) is list else exec_params
        self._last_query_cache = None

        if native_sql:
            sql_str, exec_params = _server_params(sql_str, params, self._parameter_context())
            if not exec_params:
                exec_params = None
        results = []
        first = self._session.dbapi_execute(
            sql_str,
            exec_params,
            text_loader=self.connection.load_text,
            deferred=True,
            client_binding=client_binding,
            nextsets=results,
            many=many,
            native_sql=native_sql,
        )
        formats = self.connection.result_formats() if first[1] is not None or results else None
        if not results:
            return [(*first, formats)]
        results.insert(0, first)
        return [(*result, formats) for result in results]

    def set_result(self, index: int) -> "_RustPgDbapiCursor":
        count = len(self._results)
        if not -count <= index < count:
            raise IndexError(f"index {index} out of range: {count} result(s) available")
        self._result_index = index % count
        rows, col_meta, self.rowcount, self._result_formats = self._results[self._result_index]
        self._use_tz, self._tz = self._resolve_tz()
        self._col_meta = col_meta
        self._description_cache = None
        self._rows = rows
        self._idx = 0
        self._result_size = len(rows)
        self._set_row_maker()
        return self

    def nextset(self) -> bool | None:
        if self._result_index + 1 >= len(self._results):
            return None
        self.set_result(self._result_index + 1)
        return True

    def results(self) -> Iterator["_RustPgDbapiCursor"]:
        if self._has_result:
            yield self
            while self.nextset():
                yield self

    def executemany(self, query: Any, param_list: Any, *, returning: bool = False) -> None:
        self._check_open()
        self._reset_result()
        sql_str = self._to_query_text(query)
        streamed = type(param_list) not in (list, tuple)
        rows = param_list
        client_binding = self._bind_on_client()
        owns_transaction = (streamed or len(rows) > 1) and self._session.suspend_autocommit_for_batch(sql_str)
        try:
            if (
                returning
                or streamed
                or self._adapters.custom_dumpers
                or (rows and _batch_requires_conversion(sql_str, rows))
                or (not client_binding and _needs_server_dumpers(rows, many=True))
                or (client_binding and _needs_client_side_params(sql_str, rows, many=True))
            ):
                rowcount = 0
                parameterless = None
                for row in rows:
                    if parameterless is None:
                        parameterless = row is None
                    elif parameterless and row is not None:
                        raise TypeError("cannot mix parameter rows after a missing parameter set")
                    results = self._execute(sql_str, row, many=True)
                    if returning:
                        self._results.extend(results)
                    else:
                        rowcount += max(0, results[0][2])
            else:
                if client_binding:
                    rows = [pg_client_numeric_params(row) for row in rows]
                rowcount = self._session.dbapi_executemany(sql_str, rows, client_binding=client_binding)
            if owns_transaction:
                self._session.commit()
        except BaseException:
            if not returning:
                self._reset_result()
            if owns_transaction:
                self._session.rollback()
            raise
        finally:
            if owns_transaction:
                self._session.autocommit = True
            if returning and self._results:
                self.set_result(0)
        if not returning:
            self.rowcount = rowcount
        self._last_sql = sql_str
        self._last_params = None
        self._last_query_cache = sql_str

    def copy(self, statement: Any, params: Any = None) -> _RustPgCopy:
        """Return a context manager for a COPY ... TO STDOUT or FROM STDIN statement."""
        self._check_open()
        copy_sql = self._to_query_text(statement)
        if params is not None:
            copy_sql = _compose_client_sql(copy_sql, params, self._parameter_context())
        return _RustPgCopy(self, copy_sql)

    def fetchone(self) -> Any:
        if self._idx < len(self._rows):
            return self.__next__()
        self._check_result()
        return None

    def __next__(self):
        self._check_result()
        if self._idx >= len(self._rows):
            raise StopIteration
        row = self._rows.row(self._idx, self._use_tz, self._tz, self._text_loader)
        if self._make_row is not tuple:
            row = self._make_row(row)
        self._idx += 1
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        self._check_result()
        n = size or self.arraysize
        end = min(self._idx + n, len(self._rows))
        if end < 0:
            raise psycopg.InterfaceError(f"rows must be included between 0 and {len(self._rows)}")
        return self._fetch_to(end)

    def fetchall(self) -> list[Any]:
        self._check_result()
        return self._fetch_to(len(self._rows))

    def _fetch_to(self, end: int) -> list[Any]:
        if end <= self._idx:
            return []
        out = self._rows.rows(self._idx, end, self._use_tz, self._tz, self._text_loader)
        if self._make_row is not tuple:
            out = list(map(self._make_row, out))
        self._idx = end
        return out

    def close(self) -> None:
        self._closed = True
        self._dumper_query = self._dump_transformer = None
        self._reset_result()
        self._make_row = tuple

    def __iter__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


_DEFAULT_CURSOR = object()


class _RustPgCustomCursor(_RustPgDbapiCursor):
    connection = None
    rowcount = -1
    __repr__ = object.__repr__

    def __init__(self, connection, *, row_factory=None):
        self._conn = connection
        self.format = Format.TEXT
        super().__init__(connection, connection._wrapper, row_factory=row_factory)

    def execute(self, query, params=None, *, prepare=None, binary=None):
        if prepare is not None or binary:
            raise psycopg.NotSupportedError("Explicit query modes require a psycopg connection")
        return super().execute(query, params)

    def _bind_on_client(self) -> bool:
        return False


class _RustPgCustomClientCursor(_RustPgCustomCursor):
    def _bind_on_client(self) -> bool:
        return True

    def mogrify(self, query, params=None):
        return _compose_client_sql(self._to_query_text(query), params, self._parameter_context())


def _bind_cursor_factory(factory):
    """Keep cursor overrides ahead of the native implementation in the method resolution order."""
    if not isinstance(factory, type) or not issubclass(factory, psycopg.Cursor):
        return factory
    base = next(
        cls for cls in (DjangoPgCursor, ServerBindingCursor, psycopg.ClientCursor, psycopg.Cursor)
        if issubclass(factory, cls)
    )
    native = (
        _RustPgCustomClientCursor
        if issubclass(factory, psycopg.ClientCursor)
        else _RustPgCustomCursor
    )

    class NativeCursor(native, base):
        pass

    if factory is base:
        return NativeCursor

    class CustomCursor(factory, NativeCursor):
        pass

    return CustomCursor


class _RustPgServerSideCursor(_RustPgCursorMixin):
    arraysize = 1
    itersize = 2000

    def __init__(
        self,
        conn: "_RustPgDbapiConnection",
        wrapper: "DatabaseWrapper | None",
        *,
        name: str,
        row_factory: Any = None,
        scrollable: bool | None = None,
        withhold: bool = False,
        client_binding: bool = False,
    ) -> None:
        self.connection = conn
        self._client_binding = client_binding
        self._adapters = conn.adapters.snapshot()
        self._row_factory = row_factory or getattr(conn, "row_factory", tuple_row)
        self._session: RustPgSession = conn._session
        self._wrapper = wrapper
        self._owner_thread_ident = _thread.get_ident()
        self.name: str = name
        self.scrollable: bool | None = scrollable
        self.withhold: bool = bool(withhold)
        self.arraysize: int = 1
        self.itersize: int = 2000
        self.rowcount: int = -1
        self._col_meta: list[tuple[Any, ...]] | None = None
        self._description_cache: list[Column] | None = None
        self._last_sql: str | None = None
        self._last_params: Any = None
        self._last_query_cache: str | None = None
        self._pos = 0
        self._declared: bool = False
        self._exhausted: bool = False
        self._closed: bool = False
        self._iter_buf: list[Any] = []
        self._iter_idx: int = 0

    @property
    def description(self) -> list[Column] | None:
        if (
            self._description_cache is None
            and self._col_meta is None
            and self._declared
            and not self._closed
            and not self.connection._closed
        ):
            use_tz, tz = self._resolve_tz()
            _, col_meta = self._session.fetch_server_cursor(
                self.name, 0, use_tz=use_tz, tz=tz
            )
            self._col_meta = col_meta if self._result_size is None else (col_meta or [])
        if self._description_cache is None and self._col_meta is not None:
            self._description_cache = [
                Column(
                    name,
                    oid,
                    dsize,
                    isize,
                    prec,
                    scale,
                    None,
                    _resolve_pg_type_display(self.connection, oid),
                )
                for name, oid, dsize, isize, prec, scale in self._col_meta
            ]
        return self._description_cache

    @description.setter
    def description(self, value: list[Column] | None) -> None:
        self._col_meta = None
        self._description_cache = value

    @property
    def last_query(self) -> str | None:
        if self._last_query_cache is None and self._last_sql is not None:
            self._last_query_cache = _compose_pg_sql(self._last_sql, self._last_params)
        return self._last_query_cache

    @property
    def query(self) -> bytes | None:
        q = self.last_query
        return q.encode("utf-8") if q is not None else None

    def execute(self, query: Any, params: Any = None) -> "_RustPgServerSideCursor":
        self._check_open()
        if self._declared:
            self._session.close_server_cursor(self.name, with_hold=self.withhold)
            self._declared = False
        self._pos = 0
        self._has_result = False
        self._result_size = None
        self._exhausted = False
        self._iter_buf = []
        self._iter_idx = 0
        self._col_meta = None
        self._description_cache = None

        sql_str = self._to_query_text(query)
        exec_params = params
        if params is not None and self._client_binding:
            sql_str = _compose_client_sql(sql_str, params, self._parameter_context())
            exec_params = None
        self._last_sql = sql_str
        self._last_params = tuple(exec_params) if isinstance(exec_params, list) else exec_params
        self._last_query_cache = None

        _, tz = self._resolve_tz()
        native_sql = exec_params is not None
        if native_sql:
            sql_str, exec_params = _server_params(sql_str, exec_params, self._parameter_context())
        self._session.declare_server_cursor(
            self.name,
            sql_str,
            exec_params,
            None,
            tz,
            with_hold=self.withhold,
            scrollable=self.scrollable,
            native_sql=native_sql,
        )
        self._declared = True
        self.rowcount = -1
        self._describe_rows()
        return self

    def _describe_rows(self) -> None:
        try:
            self._set_row_maker()
        except BaseException:
            self._has_result = False
            raise

    @property
    def rownumber(self) -> int | None:
        return self._pos if self._declared else None

    def scroll(self, value: int, mode: str = "relative") -> None:
        absolute = self._is_absolute_scroll(mode)
        self.connection._check_open()
        query = psycopg_sql.SQL("MOVE{} {} FROM {}").format(
            psycopg_sql.SQL(" ABSOLUTE" if absolute else ""),
            psycopg_sql.Literal(value),
            psycopg_sql.Identifier(self.name),
        )
        context = self.connection.adapters.for_parameters(self.connection)
        self._session.dbapi_execute(_render_pg_composable(query, context))
        self._pos = value if absolute else self._pos + value

    def _fetch(self, size: int | None) -> list[Any]:
        self._check_open()
        if not self._declared:
            _, self._col_meta = self._session.fetch_server_cursor(self.name, 0)
            self._declared = True
            self._pos = 0
        if not self._has_result or self._result_loaders is not self._adapters.custom_loaders:
            self._describe_rows()
        use_tz, tz = self._resolve_tz()
        if size is None or (type(size) is int and size > 0 and not self.connection.adapters.custom_dumpers):
            rows, col_meta = self._session.fetch_server_cursor(
                self.name,
                -1 if size is None else size,
                use_tz=use_tz,
                tz=tz,
                text_loader=self.connection.load_text,
                deferred=bool(self._result_loaders),
            )
        else:
            query = psycopg_sql.SQL("FETCH FORWARD {} FROM {}").format(
                psycopg_sql.Literal(size), psycopg_sql.Identifier(self.name)
            )
            rows, col_meta, _ = self._session.dbapi_execute(
                _render_pg_composable(query, self.connection.adapters.for_parameters(self.connection)),
                None,
                use_tz=use_tz,
                tz=tz,
                text_loader=self.connection.load_text,
                deferred=bool(self._result_loaders),
            )
        record_server_side_cursor_fetch()
        if self._col_meta is None:
            self._col_meta = col_meta
        self._result_size = len(rows)
        if self._result_loaders:
            rows = rows.rows(0, len(rows), use_tz, tz, None) if rows else []
        if self._make_row is not tuple:
            return list(map(self._make_row, rows))
        return rows

    def fetchmany(self, size: int | None = None) -> list[Any]:
        rows = self._fetch(size or self.arraysize)
        self._pos += len(rows)
        return rows

    def fetchone(self) -> Any:
        rows = self._fetch(1)
        if not rows:
            return None
        self._pos += 1
        return rows[0]

    def fetchall(self) -> list[Any]:
        rows = self._fetch(None)
        self._pos += len(rows)
        return rows

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._dumper_query = self._dump_transformer = None
        self._make_row = tuple
        self._iter_buf = []
        self._iter_idx = 0
        self._declared = False
        self._col_meta = None
        self._description_cache = None
        if not self.connection._closed:
            self._session.close_server_cursor(self.name, with_hold=self.withhold)

    def __del__(self) -> None:
        if not self._closed and self._declared:
            try:
                owner_tid = (
                    self._wrapper._thread_ident
                    if self._wrapper is not None
                    else self._owner_thread_ident
                )
                if owner_tid == _thread.get_ident():
                    self.close()
            except Exception:
                pass

    if hasattr(psycopg.ServerCursor, "__next__"):
        def __iter__(self):
            self._check_open()
            return self

        def __next__(self):
            self._check_open()
            if self._iter_idx >= len(self._iter_buf):
                if self._exhausted:
                    raise StopIteration
                self._iter_buf = self._fetch(self.itersize)
                self._iter_idx = 0
                self._exhausted = len(self._iter_buf) < self.itersize
                if not self._iter_buf:
                    raise StopIteration
            row = self._iter_buf[self._iter_idx]
            self._iter_idx += 1
            self._pos += 1
            return row
    else:
        def __iter__(self):
            while page := self._fetch(self.itersize):
                for row in page:
                    self._pos += 1
                    yield row
                if len(page) < self.itersize:
                    return

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class _PgResultAdapters(AdaptersMap):
    def __init__(self, template):
        super().__init__(template)
        self.text_loaders = {}

    def get_loader(self, oid, format):
        if format == Format.TEXT and oid in self.text_loaders:
            return self.text_loaders[oid]
        return super().get_loader(oid, format)


def _build_cursor_loader(loader, cursor):
    class CursorLoader(psycopg.adapt.Loader):
        def __init__(self, oid, context):
            super().__init__(oid, cursor)
            self._loader = loader(oid, cursor)

        def load(self, data):
            return self._loader.load(data)

    return CursorLoader


def _build_temporal_loader(loader, session, context, setting):
    uses_timezone = issubclass(loader, TimestamptzLoader)

    class TemporalLoader(psycopg.adapt.Loader):
        _decoder = None
        _style = None

        def load(self, data):
            style = session.parameter_status(setting)
            if uses_timezone:
                style = (style, session.parameter_status("TimeZone"))
            if self._decoder is None or style != self._style:
                self._decoder = loader(self.oid, context)
                self._style = style
            return self._decoder.load(data)

    return TemporalLoader


def _build_timestamptz_loader(wrapper: "DatabaseWrapper") -> type[TimestamptzLoader]:
    class WrapperTimestamptzLoader(TimestamptzLoader):
        def load(self, data: Any) -> datetime.datetime:
            use_tz, tz = _resolve_wrapper_tz(wrapper)
            return super().load(data).replace(tzinfo=tz if use_tz else None)

    return WrapperTimestamptzLoader


def _text_transformer(template: AdaptersMap, session, wrapper, cursor=None) -> Transformer:
    adapters = _PgResultAdapters(template)
    if cursor is not None:
        for oid in template.custom_loaders:
            loader = template.get_loader(oid, Format.TEXT)
            if issubclass(loader, psycopg.adapt.Loader) and not loader.__module__.startswith("psycopg."):
                adapters.text_loaders[oid] = _build_cursor_loader(loader, cursor)
    context = _PsycopgAdaptContext(template, session)
    for name, loader in (
        ("date", DateLoader),
        ("timestamp", TimestampLoader),
        ("timestamptz", _build_timestamptz_loader(wrapper)),
        ("interval", IntervalLoader),
    ):
        oid = adapters.types[name].oid
        if oid in getattr(template, "custom_loaders", ()) or (
            name != "timestamptz"
            and adapters.get_loader(oid, Format.TEXT) is not psycopg.adapters.get_loader(oid, Format.TEXT)
        ):
            continue
        setting = "IntervalStyle" if name == "interval" else "DateStyle"
        adapters.text_loaders[oid] = _build_temporal_loader(
            loader, session, context, setting
        )
    return Transformer(_PsycopgAdaptContext(adapters))


class _PgResultFormats:
    def __init__(self, settings, template, wrapper):
        self.settings = settings
        self._template = template
        self._wrapper = wrapper
        self._transformer = None

    def parameter_status(self, name: str) -> str | None:
        return self.settings.get(name)

    def load_text(self, oid: int, value: str) -> Any:
        if self._transformer is None:
            self._transformer = _text_transformer(self._template, self, self._wrapper)
        return self._transformer.get_loader(oid, Format.TEXT).load(value.encode())


class _RustPgDbapiConnection:
    def __init__(
        self,
        session: RustPgSession,
        wrapper: "DatabaseWrapper | None" = None,
        *,
        pool: SyncPgPool | None = None,
        adapters: AdaptersMap | None = None,
        isolation_level: IsolationLevel | None = None,
        cursor_factory: Any = None,
    ) -> None:
        self._session = session
        self._wrapper = wrapper
        self._pool = pool
        self._pooled = pool is not None
        self._closed = False
        self._broken = False
        self.isolation_level = isolation_level
        self._default_cursor_factory = cursor_factory
        self._cursor_factory = cursor_factory
        self._bound_cursor_factory = _DEFAULT_CURSOR
        self.row_factory = tuple_row
        self._owner_pid = os.getpid()
        self._info = _RustPgConnectionInfo(session, self)
        self._initial_adapters = psycopg.adapters if adapters is None else adapters
        self.adapters = _PgAdapters(self._initial_adapters)
        dumpers, loaders = pg_template_overrides(self._initial_adapters)
        if dumpers or loaders:
            self.adapters.custom_dumpers = dumpers
            self.adapters.custom_loaders = loaders
            self.adapters.requires_cursor = True
        if self.adapters.get_dumper(list, PyFormat.AUTO) is ListDumper:
            self.adapters.register_dumper(list, _DatetimeListDumper)
        self.adapt_context = _PsycopgAdaptContext(self.adapters)
        self._text_transformer: Transformer | None = None
        self._result_formats: _PgResultFormats | None = None

    @property
    def cursor_factory(self):
        return self._cursor_factory

    @cursor_factory.setter
    def cursor_factory(self, factory):
        bound = (
            _DEFAULT_CURSOR
            if factory is self._default_cursor_factory
            else _bind_cursor_factory(factory)
        )
        self._cursor_factory = factory
        self._bound_cursor_factory = bound

    def compose_client_sql(self, sql_str: str, params: Any) -> str:
        return _compose_client_sql(sql_str, params, self.adapters.for_parameters(self))

    @property
    def pgconn(self):
        return _PgTextParameters(self._session)

    def result_formats(self) -> _PgResultFormats:
        formats = {
            name: self._session.parameter_status(name)
            for name in ("DateStyle", "IntervalStyle", "TimeZone")
        }
        cached = self._result_formats
        if cached is None or cached.settings != formats or cached._wrapper is not self._wrapper:
            self._result_formats = _PgResultFormats(formats, self._initial_adapters, self._wrapper)
        return self._result_formats

    def text_transformer(self, template: AdaptersMap, cursor=None) -> Transformer:
        formats = getattr(cursor, "_result_formats", None)
        return _text_transformer(template, formats or self._session, self._wrapper, cursor)

    def load_text(self, type_oid: int, value: str) -> Any:
        if self._text_transformer is None:
            self._text_transformer = self.text_transformer(self._initial_adapters)
        return self._text_transformer.get_loader(type_oid, Format.TEXT).load(value.encode())

    @property
    def info(self) -> _RustPgConnectionInfo:
        return self._info

    def _check_open(self) -> None:
        if self._closed:
            raise psycopg.OperationalError("the connection is closed")

    def _session_is_closed(self) -> bool:
        try:
            return bool(self._session.is_closed())
        except Exception:
            return True

    @property
    def closed(self) -> bool:
        if self._closed:
            return True
        return self._session_is_closed()

    @property
    def broken(self) -> bool:
        if self._broken or self._closed:
            return True
        return self._session_is_closed()

    @property
    def isolation_level(self) -> IsolationLevel | None:
        return self._isolation_level

    @isolation_level.setter
    def isolation_level(self, val: IsolationLevel | None) -> None:
        if val is None:
            self._isolation_level = None
        else:
            self._isolation_level = IsolationLevel(val)

    @property
    def autocommit(self) -> bool:
        self._check_open()
        return self._session.autocommit

    @autocommit.setter
    def autocommit(self, val: bool) -> None:
        self._check_open()
        status = self.info.transaction_status
        if status in (_TX_STATUS_INTRANS, _TX_STATUS_INERROR):
            raise psycopg.ProgrammingError(
                f"can't change 'autocommit' now: connection in transaction status {status.name}"
            )
        self._session.autocommit = bool(val)

    @property
    def in_transaction(self) -> bool:
        self._check_open()
        return self._session.in_transaction

    def execute(self, query: Any, params: Any = None) -> _RustPgDbapiCursor:
        return self.cursor().execute(query, params)

    def cursor(
        self,
        name: str | None = None,
        scrollable: bool | None = None,
        withhold: bool = False,
        row_factory: Any = None,
        **kwargs: Any,
    ) -> _RustPgDbapiCursor | _RustPgServerSideCursor:
        self._check_open()
        if name:
            return _RustPgServerSideCursor(
                self,
                self._wrapper,
                name=name,
                row_factory=row_factory,
                scrollable=scrollable,
                withhold=withhold,
            )
        if self._bound_cursor_factory is not _DEFAULT_CURSOR:
            return self._bound_cursor_factory(self, row_factory=row_factory or self.row_factory)
        return _RustPgDbapiCursor(self, self._wrapper, row_factory=row_factory)

    def commit(self) -> None:
        self._check_open()
        self._session.commit()

    def rollback(self) -> None:
        self._check_open()
        self._session.rollback()

    def close(self, *, discard: bool = False) -> None:
        if self._closed:
            return
        effective_discard = bool(discard or self._broken or self._session_is_closed())
        self._closed = True
        if self._pool is not None:
            self._pool.release(self._session, discard=effective_discard)
        else:
            self._session.close()

    def __del__(self) -> None:
        if not self._closed and self._pool is not None:
            try:
                if os.getpid() == self._owner_pid:
                    self.close(discard=True)
            except Exception:
                pass


def _make_pool_connection_factory(
    isolation_level: IsolationLevel | None,
    cursor_factory: Any,
    adapters: AdaptersMap | None = None,
) -> Callable[[RustPgSession, SyncPgPool], _RustPgDbapiConnection]:
    def _factory(session: RustPgSession, pool: SyncPgPool) -> _RustPgDbapiConnection:
        return _RustPgDbapiConnection(
            session,
            None,
            pool=pool,
            adapters=adapters,
            isolation_level=isolation_level,
            cursor_factory=cursor_factory,
        )

    return _factory


class DatabaseWrapper(DjangoPgDatabaseWrapper):
    ops_class = RustPgOperations
    introspection_class = RustPgIntrospection
    SchemaEditorClass = RustPgSchemaEditor
    _stochelo_is_unified_backend = True

    def __init__(self, settings_dict, alias="default"):
        self._stochelo_rust_session: RustPgSession | None = None
        self._stochelo_sync_pool: SyncPgPool | None = None
        super().__init__(settings_dict, alias=alias)

    @async_unsafe
    def connect(self):
        super().connect()
        if isinstance(self.connection, _RustPgDbapiConnection):
            self.connection._wrapper = self
            self._stochelo_rust_session = self.connection._session
        send_parent_connection_created(self, DjangoPgDatabaseWrapper)

    def _resolve_isolation_level(self, options: Mapping[str, Any]) -> str | None:
        iso_sql: str | None = None
        try:
            isolation_level_value = options["isolation_level"]
        except KeyError:
            self.isolation_level = IsolationLevel.READ_COMMITTED
        else:
            try:
                self.isolation_level = IsolationLevel(isolation_level_value)
                iso_sql = _ISOLATION_LEVEL_SQL.get(self.isolation_level)
            except ValueError as err:
                raise ImproperlyConfigured(
                    f"Invalid transaction isolation level {isolation_level_value} "
                    f"specified. Use one of the psycopg.IsolationLevel values."
                ) from err
        return iso_sql

    def get_connection_params(self):
        conn_params = super().get_connection_params()
        conn_params.pop("max_prepared_statements", None)
        return conn_params

    @property
    def pool(self):
        options = self.settings_dict.get("OPTIONS") or {}
        if has_pg_factory_options(options):
            return super().pool
        pool_option = options.get("pool")
        if self.alias == NO_DB_ALIAS or not pool_option:
            return None
        if self.settings_dict.get("CONN_MAX_AGE", 0) != 0:
            raise ImproperlyConfigured(
                "Pooling doesn't support persistent connections."
            )
        cached = self._stochelo_sync_pool
        if cached is not None and not cached.closed and cached._owner_pid == os.getpid():
            return cached
        default_max_prepared = (
            parse_max_prepared_statements(options["max_prepared_statements"])
            if options.get("max_prepared_statements") is not None
            else parse_max_prepared_statements(get_pg_max_prepared_statements())
        )
        pool_cfg = parse_sync_pool_config(
            pool_option,
            default_max_prepared_statements=default_max_prepared,
        )
        if pool_cfg is None:
            return None
        iso_sql = self._resolve_isolation_level(options)
        explicit_iso = self.isolation_level if iso_sql is not None else None
        prepare_threshold = _resolve_pg_prepare_threshold(options)
        conn_params = self.get_connection_params()
        dsn = self._build_rust_pg_dsn(conn_params)
        pool = get_or_create_sync_pool(
            alias=self.alias,
            dsn=dsn,
            isolation_level=iso_sql,
            prepare_threshold=prepare_threshold,
            config=pool_cfg,
            connection_factory=_make_pool_connection_factory(
                explicit_iso,
                conn_params.get("cursor_factory"),
                conn_params.get("context"),
            ),
            check=self._get_pool_check(),
        )
        self._stochelo_sync_pool = pool
        return pool

    def _get_pool_check(self) -> Any:
        pool = (self.settings_dict.get("OPTIONS") or {}).get("pool")
        if isinstance(pool, Mapping) and "check" in pool:
            return pool["check"]
        return (
            SyncPgPool.check_connection
            if self.settings_dict.get("CONN_HEALTH_CHECKS")
            else None
        )

    def close_pool(self) -> None:
        if has_pg_factory_options(self.settings_dict.get("OPTIONS")):
            return super().close_pool()
        self._stochelo_sync_pool = None
        close_sync_pools(alias=self.alias)

    def init_connection_state(self):
        if not isinstance(self.connection, _RustPgDbapiConnection):
            return super().init_connection_state()
        self.connection._wrapper = self
        self._stochelo_rust_session = self.connection._session
        BaseDatabaseWrapper.init_connection_state(self)
        commit = self._configure_connection(self.connection)
        if commit and not self.get_autocommit():
            self.connection.commit()

    def _build_rust_pg_dsn(self, conn_params: dict[str, Any]) -> str:
        options = self.settings_dict.get("OPTIONS") or {}
        host, port = _normalize_pg_host_and_port(
            conn_params.get("host"), conn_params.get("port")
        )
        dbname = str(conn_params.get("dbname") or os.environ.get("PGDATABASE") or "postgres")
        user = str(conn_params.get("user") or os.environ.get("PGUSER") or getpass.getuser())
        password = str(conn_params.get("password") or os.environ.get("PGPASSWORD") or "")
        parts = [
            f"host={_quote_pg_dsn_value(host)}",
            f"port={_quote_pg_dsn_value(port)}",
            f"dbname={_quote_pg_dsn_value(dbname)}",
            f"user={_quote_pg_dsn_value(user)}",
        ]
        if password:
            parts.append(f"password={_quote_pg_dsn_value(password)}")
        for opt_key, env_key in _PG_DSN_OPTION_SPECS:
            raw_val = options.get(opt_key)
            if raw_val is None:
                raw_val = conn_params.get(opt_key)
            if raw_val is None and env_key is not None:
                raw_val = os.environ.get(env_key)
            if raw_val is None:
                continue
            val_str = os.fspath(raw_val) if isinstance(raw_val, os.PathLike) else str(raw_val)
            if val_str == "":
                continue
            parts.append(f"{opt_key}={_quote_pg_dsn_value(val_str)}")
        return " ".join(parts)

    @async_unsafe
    def get_new_connection(self, conn_params):
        options = self.settings_dict.get("OPTIONS") or {}
        if has_pg_factory_options(options):
            self._stochelo_rust_session = None
            return super().get_new_connection(conn_params)
        iso_sql = self._resolve_isolation_level(options)
        explicit_iso = self.isolation_level if iso_sql is not None else None
        cursor_factory = conn_params.get("cursor_factory")
        prepare_threshold = _resolve_pg_prepare_threshold(options)
        default_max_prepared = (
            parse_max_prepared_statements(options["max_prepared_statements"])
            if options.get("max_prepared_statements") is not None
            else parse_max_prepared_statements(get_pg_max_prepared_statements())
        )
        pool_cfg = (
            parse_sync_pool_config(
                options.get("pool"),
                default_max_prepared_statements=default_max_prepared,
            )
            if self.alias != NO_DB_ALIAS
            else None
        )
        dsn = self._build_rust_pg_dsn(conn_params)
        if pool_cfg is not None:
            if self.settings_dict.get("CONN_MAX_AGE", 0) != 0:
                raise ImproperlyConfigured(
                    "Pooling doesn't support persistent connections."
                )
            pool = get_or_create_sync_pool(
                alias=self.alias,
                dsn=dsn,
                isolation_level=iso_sql,
                prepare_threshold=prepare_threshold,
                config=pool_cfg,
                connection_factory=_make_pool_connection_factory(
                    explicit_iso,
                    cursor_factory,
                    conn_params.get("context"),
                ),
                check=self._get_pool_check(),
            )
            self._stochelo_sync_pool = pool
            conn = pool.getconn()
            conn._wrapper = self
            self._stochelo_rust_session = conn._session
            return conn

        self._stochelo_sync_pool = None
        session = RustPgSession(
            dsn,
            isolation_level=iso_sql,
            prepare_threshold=prepare_threshold,
            max_prepared_statements=default_max_prepared,
        )
        self._stochelo_rust_session = session
        return self._build_dbapi_connection(session, conn_params)

    def _build_dbapi_connection(
        self,
        session: RustPgSession,
        conn_params: dict[str, Any],
        *,
        pool: SyncPgPool | None = None,
    ) -> _RustPgDbapiConnection:
        options = self.settings_dict.get("OPTIONS") or {}
        return _RustPgDbapiConnection(
            session,
            self,
            pool=pool,
            adapters=conn_params.get("context"),
            isolation_level=self.isolation_level if "isolation_level" in options else None,
            cursor_factory=conn_params.get("cursor_factory"),
        )

    @async_unsafe
    def create_cursor(self, name=None):
        if not isinstance(self.connection, _RustPgDbapiConnection):
            return super().create_cursor(name=name)
        if self.connection._wrapper is None:
            self.connection._wrapper = self
        if self._stochelo_rust_session is None:
            self._stochelo_rust_session = self.connection._session
        if (
            self.execute_wrappers
            or _is_debug_or_logged(self)
            or self.connection._bound_cursor_factory is not _DEFAULT_CURSOR
        ):
            with self.wrap_database_errors:
                self._stochelo_rust_session.flush_pending_control()
        if name and not self.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS"):
            return _RustPgServerSideCursor(
                self.connection,
                self,
                name=name,
                scrollable=False,
                withhold=self.connection.autocommit,
                client_binding=not _uses_server_side_binding(self),
            )
        return self.connection.cursor()

    def _fast_control_session(self) -> RustPgSession | None:
        if (
            _is_debug_or_logged(self)
            or self.execute_wrappers
            or self.closed_in_transaction
        ):
            return None
        if self._thread_ident != _thread.get_ident():
            self.validate_thread_sharing()
        if self.health_check_enabled and not self.health_check_done:
            self.close_if_health_check_failed()
        if self.connection is None:
            self.ensure_connection()
        if (
            self.needs_rollback
            or getattr(self.connection, "_bound_cursor_factory", _DEFAULT_CURSOR) is not _DEFAULT_CURSOR
        ):
            return None
        return self._stochelo_rust_session

    def _commit(self):
        session = self._stochelo_rust_session
        if self.run_on_commit and session is not None:
            _, aborted = session.transaction_state
            if aborted:
                self.run_on_commit = []
        return super()._commit()

    def _savepoint(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.queue_savepoint(sid)
            return
        super()._savepoint(sid)

    def _savepoint_rollback(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.exec_savepoint_rollback(sid)
            return
        super()._savepoint_rollback(sid)

    def _savepoint_commit(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.queue_savepoint_commit(sid)
            return
        super()._savepoint_commit(sid)

    @async_unsafe
    def close(self):
        try:
            super().close()
        finally:
            if self.connection is None or self.closed_in_transaction:
                self._stochelo_rust_session = None

    def _close(self):
        if isinstance(self.connection, psycopg.Connection):
            return super()._close()
        try:
            if self.connection is not None:
                with self.wrap_database_errors:
                    self.connection.close()
        finally:
            self._stochelo_rust_session = None

    def is_usable(self):
        if isinstance(self.connection, psycopg.Connection):
            return super().is_usable()
        if (
            self.connection is None
            or getattr(self.connection, "_closed", False)
            or getattr(self.connection, "broken", False)
        ):
            return False
        session = self._stochelo_rust_session
        if session is None and isinstance(self.connection, _RustPgDbapiConnection):
            session = self.connection._session
        if session is None:
            return False
        try:
            if session.is_closed():
                return False
            return bool(session.is_usable())
        except Exception:
            return False

    def make_debug_cursor(self, cursor):
        if self._stochelo_rust_session is not None:
            with self.wrap_database_errors:
                self._stochelo_rust_session.flush_pending_control()
        return DjangoPgCursorDebugWrapper(cursor, self)
