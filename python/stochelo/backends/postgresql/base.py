import _thread
from collections import namedtuple
from collections.abc import Mapping
import datetime
from decimal import Decimal
import getpass
import json
import os
import re
from typing import Any
import uuid
import zoneinfo

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.postgresql.base import (
    DatabaseWrapper as DjangoPgDatabaseWrapper,
)
from django.db.backends.postgresql.operations import (
    DatabaseOperations as DjangoPgDatabaseOperations,
)
from django.db.backends.postgresql.psycopg_any import IsolationLevel
from django.db.backends.postgresql.schema import (
    DatabaseSchemaEditor as DjangoPgDatabaseSchemaEditor,
)
from django.db.backends.utils import CursorDebugWrapper as BaseCursorDebugWrapper
from django.utils.asyncio import async_unsafe
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo._native import RustPgSession
from stochelo.wire import record_server_side_cursor_fetch, register_fork_handler

register_fork_handler()

_NAMED_PARAM_RE = re.compile(r"%\(([^)]+)\)s")
_ZONEINFO_CACHE: dict[str, zoneinfo.ZoneInfo | None] = {"UTC": None, "Etc/UTC": None}
_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_OBJ_GETATTR = object.__getattribute__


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

Column = namedtuple(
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
    if "prepare_threshold" not in options:
        return 0
    val = options["prepare_threshold"]
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ImproperlyConfigured(
            f"Invalid prepare_threshold {val!r} specified. "
            "Use None or a non-negative integer."
        )
    return val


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
        dumped = value.dumps(value.obj) if value.dumps else json.dumps(value.obj)
        return "'" + dumped.replace("'", "''") + "'::jsonb"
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


_PG_CLIENT_BIND_KEYWORDS = frozenset(
    {
        "CREATE",
        "ALTER",
        "DROP",
        "DO",
        "EXECUTE",
        "EXPLAIN",
        "PREPARE",
        "DEALLOCATE",
        "SET",
        "RESET",
        "GRANT",
        "REVOKE",
        "COMMENT",
        "LOCK",
        "LISTEN",
        "UNLISTEN",
        "NOTIFY",
        "TRUNCATE",
        "VACUUM",
        "ANALYZE",
        "REINDEX",
        "CLUSTER",
        "DISCARD",
        "LOAD",
        "SECURITY",
        "REASSIGN",
        "REFRESH",
        "IMPORT",
        "COPY",
    }
)
_PSYCOPG_CLIENT_TRANSFORMER: Any = None
_PSYCOPG_CLIENT_QUERY_CLS: Any = None
_PSYCOPG_CLIENT_INIT_DONE: bool = False


def _first_pg_sql_keyword(sql_str: str) -> str:
    n = len(sql_str)
    i = 0
    while i < n:
        ch = sql_str[i]
        if ch.isspace() or ch == ";":
            i += 1
        elif ch == "-" and i + 1 < n and sql_str[i + 1] == "-":
            nl = sql_str.find("\n", i + 2)
            if nl == -1:
                return ""
            i = nl + 1
        elif ch == "/" and i + 1 < n and sql_str[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_str[i] == "/" and i + 1 < n and sql_str[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql_str[i] == "*" and i + 1 < n and sql_str[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
        else:
            break
    start = i
    while i < n and (sql_str[i].isalpha() or sql_str[i] == "_"):
        i += 1
    return sql_str[start:i].upper()


def _has_pg_dollar_quote_or_multi_stmt(sql_str: str) -> bool:
    if "$" not in sql_str and ";" not in sql_str:
        return False
    n = len(sql_str)
    i = 0
    saw_semi = False
    while i < n:
        ch = sql_str[i]
        if saw_semi and not ch.isspace() and ch != ";":
            if ch == "-" and i + 1 < n and sql_str[i + 1] == "-":
                nl = sql_str.find("\n", i + 2)
                if nl == -1:
                    break
                i = nl + 1
                continue
            if ch == "/" and i + 1 < n and sql_str[i + 1] == "*":
                depth = 1
                i += 2
                while i < n and depth > 0:
                    if sql_str[i] == "/" and i + 1 < n and sql_str[i + 1] == "*":
                        depth += 1
                        i += 2
                    elif sql_str[i] == "*" and i + 1 < n and sql_str[i + 1] == "/":
                        depth -= 1
                        i += 2
                    else:
                        i += 1
                continue
            return True
        if ch in ("'", '"'):
            quote = ch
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
        elif ch == "-" and i + 1 < n and sql_str[i + 1] == "-":
            nl = sql_str.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
        elif ch == "/" and i + 1 < n and sql_str[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_str[i] == "/" and i + 1 < n and sql_str[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql_str[i] == "*" and i + 1 < n and sql_str[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
        elif ch == "$":
            j = i + 1
            if j < n and sql_str[j] == "$":
                return True
            if j < n and (sql_str[j].isalpha() or sql_str[j] == "_"):
                j += 1
                while j < n and (sql_str[j].isalnum() or sql_str[j] == "_"):
                    j += 1
                if j < n and sql_str[j] == "$":
                    return True
            i += 1
        elif ch == ";":
            saw_semi = True
            i += 1
        else:
            i += 1
    return False


def _needs_pg_client_side_binding(sql_str: str) -> bool:
    if _first_pg_sql_keyword(sql_str) in _PG_CLIENT_BIND_KEYWORDS:
        return True
    return _has_pg_dollar_quote_or_multi_stmt(sql_str)


def _compose_pg_client_sql(sql_str: str, params: Any) -> str:
    global _PSYCOPG_CLIENT_TRANSFORMER, _PSYCOPG_CLIENT_QUERY_CLS, _PSYCOPG_CLIENT_INIT_DONE
    if not _PSYCOPG_CLIENT_INIT_DONE:
        _PSYCOPG_CLIENT_INIT_DONE = True
        try:
            from psycopg._queries import PostgresClientQuery
            from psycopg.adapt import Transformer

            _PSYCOPG_CLIENT_TRANSFORMER = Transformer()
            _PSYCOPG_CLIENT_QUERY_CLS = PostgresClientQuery
        except Exception:
            _PSYCOPG_CLIENT_TRANSFORMER = None
            _PSYCOPG_CLIENT_QUERY_CLS = None
    if _PSYCOPG_CLIENT_QUERY_CLS is not None and _PSYCOPG_CLIENT_TRANSFORMER is not None:
        try:
            q = _PSYCOPG_CLIENT_QUERY_CLS(_PSYCOPG_CLIENT_TRANSFORMER)
            q.convert(sql_str, params)
            return q.query.decode("utf-8")
        except Exception:
            pass
    return _compose_pg_sql(sql_str, params)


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


def _convert_named_pg_params(sql_str: str, params: Mapping[str, Any]) -> tuple[str, list[Any]]:
    ordered: list[Any] = []

    def _repl(m: re.Match[str]) -> str:
        ordered.append(params[m.group(1)])
        return "%s"

    rewritten = _NAMED_PARAM_RE.sub(_repl, sql_str)
    return rewritten, ordered


class RustPgOperations(DjangoPgDatabaseOperations):
    def compose_sql(self, sql, params):
        return _compose_pg_sql(str(sql), params)

    def last_executed_query(self, cursor, sql, params):
        last_q = getattr(cursor, "last_query", None)
        if last_q is not None:
            return last_q
        return _compose_pg_sql(str(sql), params)

    def adapt_integerfield_value(self, value, internal_type):
        return value


class RustPgSchemaEditor(DjangoPgDatabaseSchemaEditor):
    def quote_value(self, value):
        return _quote_pg_literal(value)


class _RustPgConnInfo:
    def __init__(self, session: RustPgSession) -> None:
        self._session = session

    @property
    def server_version(self) -> int:
        return self._session.server_version

    def parameter_status(self, name: str) -> str | None:
        return self._session.parameter_status(name)


class _RustPgDbapiCursor:
    arraysize = 1

    def __init__(
        self,
        conn: "_RustPgDbapiConnection",
        wrapper: "DatabaseWrapper",
    ) -> None:
        self.connection = conn
        self._session: RustPgSession = conn._session
        self._wrapper = wrapper
        self._col_meta: list[tuple[Any, ...]] | None = None
        self._description_cache: tuple[Column, ...] | None = None
        self.rowcount: int = -1
        self._last_sql: str | None = None
        self._last_params: Any = None
        self._last_query_cache: str | None = None
        self._rows: list[tuple[Any, ...]] = []
        self._idx: int = 0
        self._closed: bool = False

    @property
    def description(self) -> tuple[Column, ...] | None:
        if self._description_cache is None and self._col_meta is not None:
            self._description_cache = tuple(
                Column(name, oid, dsize, isize, prec, scale, None)
                for name, oid, dsize, isize, prec, scale in self._col_meta
            )
        return self._description_cache

    @description.setter
    def description(self, value: tuple[Column, ...] | None) -> None:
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

    def execute(self, query: Any, params: Any = None) -> "_RustPgDbapiCursor":
        sql_str = str(query)
        exec_params = params
        if params is not None and isinstance(params, Mapping):
            sql_str, exec_params = _convert_named_pg_params(sql_str, params)

        self._last_sql = sql_str
        self._last_params = tuple(exec_params) if isinstance(exec_params, list) else exec_params
        self._last_query_cache = None

        if (
            exec_params
            and self._wrapper.settings_dict.get("OPTIONS", {}).get("server_side_binding")
            is not True
            and _needs_pg_client_side_binding(sql_str)
        ):
            sql_str = _compose_pg_client_sql(sql_str, exec_params)
            exec_params = None

        use_tz = bool(settings.USE_TZ)
        tz = (
            self._wrapper.timezone
            if use_tz
            else _resolve_session_zoneinfo(self._wrapper.timezone_name)
        )
        rows, col_meta, rowcount = self._session.dbapi_execute(
            sql_str,
            exec_params,
            use_tz=use_tz,
            tz=tz,
        )
        self.rowcount = rowcount
        self._idx = 0
        self._description_cache = None
        if col_meta is None:
            self._col_meta = None
            self._rows = []
        else:
            self._col_meta = col_meta
            self._rows = rows
        return self

    def executemany(self, query: Any, param_list: Any) -> "_RustPgDbapiCursor":
        sql_str = str(query)
        self._last_sql = sql_str
        self._last_params = None
        self._last_query_cache = sql_str
        self.rowcount = self._session.dbapi_executemany(sql_str, param_list)
        self._col_meta = None
        self._description_cache = None
        self._rows = []
        self._idx = 0
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchmany(self, size: int | None = None) -> list[tuple[Any, ...]]:
        n = self.arraysize if size is None else size
        if n <= 0 or self._idx >= len(self._rows):
            return []
        end = min(self._idx + n, len(self._rows))
        out = self._rows[self._idx : end]
        self._idx = end
        return out

    def fetchall(self) -> list[tuple[Any, ...]]:
        if self._idx >= len(self._rows):
            return []
        out = self._rows[self._idx :]
        self._idx = len(self._rows)
        return out

    def close(self) -> None:
        self._closed = True
        self._rows = []

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class _RustPgServerSideCursor:
    arraysize = 1
    itersize = 2000

    def __init__(
        self,
        conn: "_RustPgDbapiConnection",
        wrapper: "DatabaseWrapper",
        *,
        name: str,
        scrollable: bool | None = None,
        withhold: bool = False,
    ) -> None:
        self.connection = conn
        self._session: RustPgSession = conn._session
        self._wrapper = wrapper
        self.name: str = name
        self.scrollable: bool | None = scrollable
        self.withhold: bool = bool(withhold)
        self.arraysize: int = 1
        self.itersize: int = 2000
        self.rowcount: int = -1
        self._col_meta: list[tuple[Any, ...]] | None = None
        self._description_cache: tuple[Column, ...] | None = None
        self._last_sql: str | None = None
        self._last_params: Any = None
        self._last_query_cache: str | None = None
        self._declared: bool = False
        self._exhausted: bool = False
        self._closed: bool = False
        self._iter_buf: list[tuple[Any, ...]] = []
        self._iter_idx: int = 0

    def _check_open(self) -> None:
        if self._closed:
            import psycopg

            raise psycopg.InterfaceError("the cursor is closed")

    def _resolve_tz(self) -> tuple[bool, zoneinfo.ZoneInfo | Any]:
        use_tz = bool(settings.USE_TZ)
        tz = (
            self._wrapper.timezone
            if use_tz
            else _resolve_session_zoneinfo(self._wrapper.timezone_name)
        )
        return use_tz, tz

    @property
    def description(self) -> tuple[Column, ...] | None:
        if (
            self._description_cache is None
            and self._col_meta is None
            and self._declared
            and not self._closed
        ):
            use_tz, tz = self._resolve_tz()
            _, col_meta = self._session.fetch_server_cursor(
                self.name, 0, use_tz=use_tz, tz=tz
            )
            self._col_meta = col_meta
        if self._description_cache is None and self._col_meta is not None:
            self._description_cache = tuple(
                Column(name, oid, dsize, isize, prec, scale, None)
                for name, oid, dsize, isize, prec, scale in self._col_meta
            )
        return self._description_cache

    @description.setter
    def description(self, value: tuple[Column, ...] | None) -> None:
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
        self._exhausted = False
        self._iter_buf = []
        self._iter_idx = 0
        self._col_meta = None
        self._description_cache = None

        sql_str = str(query)
        exec_params = params
        if params is not None and isinstance(params, Mapping):
            sql_str, exec_params = _convert_named_pg_params(sql_str, params)

        self._last_sql = sql_str
        self._last_params = tuple(exec_params) if isinstance(exec_params, list) else exec_params
        self._last_query_cache = None

        _, tz = self._resolve_tz()
        self._session.declare_server_cursor(
            self.name,
            sql_str,
            exec_params,
            None,
            tz,
            with_hold=self.withhold,
            scrollable=self.scrollable,
        )
        self._declared = True
        self.rowcount = -1
        return self

    def fetchmany(self, size: int | None = None) -> list[tuple[Any, ...]]:
        self._check_open()
        if not self._declared:
            return []
        n = self.itersize if size is None else size
        if n <= 0:
            return []

        out: list[tuple[Any, ...]] = []
        if self._iter_idx < len(self._iter_buf):
            take = min(n, len(self._iter_buf) - self._iter_idx)
            out.extend(self._iter_buf[self._iter_idx : self._iter_idx + take])
            self._iter_idx += take
            if self._iter_idx >= len(self._iter_buf):
                self._iter_buf = []
                self._iter_idx = 0

        remaining = n - len(out)
        if remaining > 0 and not self._exhausted:
            use_tz, tz = self._resolve_tz()
            rows, col_meta = self._session.fetch_server_cursor(
                self.name, remaining, use_tz=use_tz, tz=tz
            )
            record_server_side_cursor_fetch()
            if col_meta is not None and self._col_meta is None:
                self._col_meta = col_meta
                self._description_cache = None
            if len(rows) < remaining:
                self._exhausted = True
            if out:
                out.extend(rows)
            else:
                out = rows

        self.rowcount = len(out)
        return out

    def fetchone(self) -> tuple[Any, ...] | None:
        self._check_open()
        if not self._declared:
            return None
        if self._iter_idx < len(self._iter_buf):
            row = self._iter_buf[self._iter_idx]
            self._iter_idx += 1
            if self._iter_idx >= len(self._iter_buf):
                self._iter_buf = []
                self._iter_idx = 0
            self.rowcount = 1
            return row
        if self._exhausted:
            self.rowcount = 0
            return None
        use_tz, tz = self._resolve_tz()
        rows, col_meta = self._session.fetch_server_cursor(
            self.name, 1, use_tz=use_tz, tz=tz
        )
        record_server_side_cursor_fetch()
        if col_meta is not None and self._col_meta is None:
            self._col_meta = col_meta
            self._description_cache = None
        if not rows:
            self._exhausted = True
            self.rowcount = 0
            return None
        self.rowcount = 1
        return rows[0]

    def fetchall(self) -> list[tuple[Any, ...]]:
        self._check_open()
        if not self._declared:
            return []
        out: list[tuple[Any, ...]] = []
        if self._iter_idx < len(self._iter_buf):
            out.extend(self._iter_buf[self._iter_idx :])
            self._iter_buf = []
            self._iter_idx = 0
        batch_size = max(int(self.itersize), 2000)
        while not self._exhausted:
            chunk = self.fetchmany(batch_size)
            if not chunk:
                break
            out.extend(chunk)
        self.rowcount = len(out)
        return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._iter_buf = []
        self._iter_idx = 0
        if self._declared:
            self._declared = False
            self._session.close_server_cursor(self.name, with_hold=self.withhold)

    def __del__(self) -> None:
        if not self._closed and self._declared:
            try:
                if self._wrapper._thread_ident == _thread.get_ident():
                    self.close()
            except Exception:
                pass

    def __iter__(self):
        self._check_open()
        return self

    def __next__(self):
        self._check_open()
        if self._iter_idx < len(self._iter_buf):
            row = self._iter_buf[self._iter_idx]
            self._iter_idx += 1
            if self._iter_idx >= len(self._iter_buf):
                self._iter_buf = []
                self._iter_idx = 0
            return row
        if not self._declared or self._exhausted:
            raise StopIteration
        step = max(int(self.itersize), 1)
        use_tz, tz = self._resolve_tz()
        rows, col_meta = self._session.fetch_server_cursor(
            self.name, step, use_tz=use_tz, tz=tz
        )
        record_server_side_cursor_fetch()
        if col_meta is not None and self._col_meta is None:
            self._col_meta = col_meta
            self._description_cache = None
        if not rows:
            self._exhausted = True
            raise StopIteration
        if len(rows) < step:
            self._exhausted = True
        self._iter_buf = rows
        self._iter_idx = 1
        return rows[0]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class _NoopAdapters:
    class _Types:
        def add(self, _info: Any) -> None:
            pass

    def __init__(self) -> None:
        self.types = self._Types()

    def register_dumper(self, _cls: Any, _dumper: Any) -> None:
        pass

    def register_loader(self, _oid: Any, _loader: Any) -> None:
        pass


class _RustPgDbapiConnection:
    def __init__(self, session: RustPgSession, wrapper: "DatabaseWrapper") -> None:
        self._session = session
        self._wrapper = wrapper
        self.info = _RustPgConnInfo(session)
        try:
            from psycopg import adapt as _pg_adapt, adapters as _pg_adapters

            self.adapters: Any = _pg_adapt.AdaptersMap(_pg_adapters)
        except Exception:
            self.adapters = _NoopAdapters()

    @property
    def autocommit(self) -> bool:
        return self._session.autocommit

    @autocommit.setter
    def autocommit(self, val: bool) -> None:
        self._session.autocommit = bool(val)

    @property
    def in_transaction(self) -> bool:
        return self._session.in_transaction

    def cursor(
        self,
        name: str | None = None,
        scrollable: bool | None = None,
        withhold: bool = False,
        **kwargs: Any,
    ) -> _RustPgDbapiCursor | _RustPgServerSideCursor:
        if name:
            return _RustPgServerSideCursor(
                self,
                self._wrapper,
                name=name,
                scrollable=scrollable,
                withhold=withhold,
            )
        return _RustPgDbapiCursor(self, self._wrapper)

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()

    def close(self) -> None:
        self._session.close()


class DatabaseWrapper(DjangoPgDatabaseWrapper):
    ops_class = RustPgOperations
    SchemaEditorClass = RustPgSchemaEditor
    _stochelo_is_unified_backend = True

    def __init__(self, settings_dict, alias="default"):
        self._stochelo_rust_session: RustPgSession | None = None
        super().__init__(settings_dict, alias=alias)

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
        options = self.settings_dict["OPTIONS"]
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

        prepare_threshold = _resolve_pg_prepare_threshold(options)
        dsn = self._build_rust_pg_dsn(conn_params)
        session = RustPgSession(
            dsn,
            isolation_level=iso_sql,
            prepare_threshold=prepare_threshold,
        )
        self._stochelo_rust_session = session
        return _RustPgDbapiConnection(session, self)

    @async_unsafe
    def create_cursor(self, name=None):
        if (
            self._stochelo_rust_session is not None
            and (self.execute_wrappers or _is_debug_or_logged(self))
        ):
            with self.wrap_database_errors:
                self._stochelo_rust_session.flush_pending_control()
        if name and not self.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS"):
            return self.connection.cursor(
                name=name,
                scrollable=False,
                withhold=self.connection.autocommit,
            )
        return _RustPgDbapiCursor(self.connection, self)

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
        if self.needs_rollback:
            return None
        return self._stochelo_rust_session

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

    def _close(self):
        try:
            if self.connection is not None:
                with self.wrap_database_errors:
                    self.connection.close()
        finally:
            self._stochelo_rust_session = None

    def is_usable(self):
        if self.connection is None or self._stochelo_rust_session is None:
            return False
        try:
            return bool(self._stochelo_rust_session.is_usable())
        except Exception:
            return False

    def make_debug_cursor(self, cursor):
        if self._stochelo_rust_session is not None:
            with self.wrap_database_errors:
                self._stochelo_rust_session.flush_pending_control()
        return BaseCursorDebugWrapper(cursor, self)
