import _thread
from collections.abc import Mapping
from itertools import tee
import os
from sqlite3 import dbapi2 as Database
from typing import Any

from django.conf import settings
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.sqlite3._functions import register as register_functions
from django.db.backends.sqlite3.base import (
    FORMAT_QMARK_REGEX,
    DatabaseWrapper as DjangoSQLiteDatabaseWrapper,
)
from django.utils.asyncio import async_unsafe
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo._native import RustSqliteSession
from stochelo.wire import register_fork_handler

register_fork_handler()

_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_OBJ_GETATTR = object.__getattribute__
_SQLITE_CONVERT_QUERY_CACHE: dict[str, str] = {}
_SQLITE_CONVERT_QUERY_CACHE_MAX = 512


def _is_debug_or_logged(conn: Any) -> bool:
    if conn.force_debug_cursor:
        return True
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    if wrapped is not _EMPTY_SETTING and type(conn).queries_logged is _BASE_QUERIES_LOGGED_PROP:
        return bool(wrapped.DEBUG)
    return bool(conn.queries_logged)


def _convert_bool(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, (bytes, bytearray)):
        return val == b"1"
    if isinstance(val, str):
        return val == "1"
    return bool(val)


def _convert_date(val: Any) -> Any:
    if isinstance(val, str):
        return parse_date(val)
    if isinstance(val, (bytes, bytearray)):
        return parse_date(val.decode())
    return val


def _convert_time(val: Any) -> Any:
    if isinstance(val, str):
        return parse_time(val)
    if isinstance(val, (bytes, bytearray)):
        return parse_time(val.decode())
    return val


def _convert_datetime(val: Any) -> Any:
    if isinstance(val, str):
        return parse_datetime(val)
    if isinstance(val, (bytes, bytearray)):
        return parse_datetime(val.decode())
    return val


_SQLITE_CONVERTERS = {
    "bool": _convert_bool,
    "date": _convert_date,
    "time": _convert_time,
    "datetime": _convert_datetime,
    "timestamp": _convert_datetime,
}


def _extract_col_name_and_converter(raw_name: str, decl_type: str | None):
    conv = None
    col_name = raw_name
    bracket = raw_name.find(" [")
    if bracket != -1 and raw_name.endswith("]"):
        type_tag = raw_name[bracket + 2 : -1].strip().lower()
        col_name = raw_name[:bracket]
        conv = _SQLITE_CONVERTERS.get(type_tag)
    if conv is None and decl_type:
        base_type = decl_type.split("(")[0].split()[0].strip().lower()
        conv = _SQLITE_CONVERTERS.get(base_type)
    return col_name, conv


class _RustSqliteDbapiCursor:
    arraysize = 1

    def __init__(self, conn: "_RustSqliteDbapiConnection") -> None:
        self.connection = conn
        self._session: RustSqliteSession = conn._session
        self.description: tuple[tuple[Any, ...], ...] | None = None
        self.rowcount: int = -1
        self.lastrowid: int | None = None
        self._rows: list[tuple[Any, ...]] = []
        self._idx: int = 0
        self._closed: bool = False

    def convert_query(self, query: str, *, param_names: list[str] | None = None) -> str:
        if param_names is None:
            cached = _SQLITE_CONVERT_QUERY_CACHE.get(query)
            if cached is not None:
                return cached
            converted = FORMAT_QMARK_REGEX.sub("?", query).replace("%%", "%")
            if len(_SQLITE_CONVERT_QUERY_CACHE) >= _SQLITE_CONVERT_QUERY_CACHE_MAX:
                _SQLITE_CONVERT_QUERY_CACHE.clear()
            _SQLITE_CONVERT_QUERY_CACHE[query] = converted
            return converted
        return query % {name: f":{name}" for name in param_names}

    def execute(self, query: str, params: Any = None) -> "_RustSqliteDbapiCursor":
        if params is not None:
            param_names = list(params) if isinstance(params, Mapping) else None
            query = self.convert_query(query, param_names=param_names)
        rows, col_meta, rowcount, lastrowid = self._session.dbapi_execute(query, params)
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self._idx = 0

        if col_meta is None:
            self.description = None
            self._rows = []
            return self

        desc_entries = []
        active_convs: list[tuple[int, Any]] = []
        for idx, (raw_name, decl_type) in enumerate(col_meta):
            col_name, conv = _extract_col_name_and_converter(raw_name, decl_type)
            desc_entries.append((col_name, None, None, None, None, None, None))
            if conv is not None:
                active_convs.append((idx, conv))

        self.description = tuple(desc_entries)
        if active_convs and rows:
            converted: list[tuple[Any, ...]] = []
            for row in rows:
                vals = list(row)
                for idx, conv in active_convs:
                    val = vals[idx]
                    if val is not None:
                        vals[idx] = conv(val)
                converted.append(tuple(vals))
            self._rows = converted
        else:
            self._rows = rows
        return self

    def executemany(self, query: str, param_list: Any) -> "_RustSqliteDbapiCursor":
        peekable, param_list = tee(iter(param_list))
        first = next(peekable, None)
        param_names = list(first) if first is not None and isinstance(first, Mapping) else None
        query = self.convert_query(query, param_names=param_names)
        self.rowcount = self._session.dbapi_executemany(query, param_list)
        self.description = None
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


class _RustSqliteDbapiConnection:
    def __init__(self, session: RustSqliteSession) -> None:
        self._session = session

    def cursor(self, factory: Any = None) -> _RustSqliteDbapiCursor:
        return _RustSqliteDbapiCursor(self)

    def execute(self, sql: str, params: Any = None) -> _RustSqliteDbapiCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()

    def close(self) -> None:
        self._session.close()

    @property
    def in_transaction(self) -> bool:
        return self._session.in_transaction

    @property
    def isolation_level(self) -> str | None:
        return self._session.isolation_level

    @isolation_level.setter
    def isolation_level(self, level: str | None) -> None:
        self._session.isolation_level = level

    def getlimit(self, category: int) -> int:
        return self._session.getlimit(category)

    def create_function(
        self,
        name: str,
        nargs: int,
        func: Any,
        *,
        deterministic: bool = False,
    ) -> None:
        self._session.create_function(name, nargs, func, deterministic=deterministic)

    def create_aggregate(self, name: str, nargs: int, agg_cls: Any) -> None:
        self._session.create_aggregate(name, nargs, agg_cls)


class DatabaseWrapper(DjangoSQLiteDatabaseWrapper):
    Database = Database
    _stochelo_is_unified_backend = True

    def __init__(self, settings_dict, alias="default"):
        self._stochelo_rust_session: RustSqliteSession | None = None
        super().__init__(settings_dict, alias=alias)

    def get_database_version(self):
        return RustSqliteSession.sqlite_version_info()

    @async_unsafe
    def get_new_connection(self, conn_params):
        raw_db = conn_params["database"]
        db_path = os.fspath(raw_db)
        uri = bool(conn_params.get("uri", True))
        timeout_sec = conn_params.get("timeout", 5.0)
        timeout_ms = max(1, int(float(timeout_sec) * 1000))

        session = RustSqliteSession(db_path, uri=uri, timeout_ms=timeout_ms)
        self._stochelo_rust_session = session
        conn = _RustSqliteDbapiConnection(session)
        register_functions(conn)

        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA legacy_alter_table = OFF")
        for init_command in self.init_commands:
            if init_command := init_command.strip():
                conn.execute(init_command)
        return conn

    def create_cursor(self, name=None):
        return self.connection.cursor()

    def _fast_control_session(self) -> RustSqliteSession | None:
        if (
            _is_debug_or_logged(self)
            or self.execute_wrappers
            or self.closed_in_transaction
        ):
            return None
        if self._thread_ident != _thread.get_ident():
            self.validate_thread_sharing()
        if self.connection is None:
            self.ensure_connection()
        if self.needs_rollback:
            return None
        return self._stochelo_rust_session

    def _start_transaction_under_autocommit(self):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.begin(self.transaction_mode)
            return
        super()._start_transaction_under_autocommit()

    def _savepoint(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.execute_control(self.ops.savepoint_create_sql(sid))
            return
        super()._savepoint(sid)

    def _savepoint_rollback(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.execute_control(self.ops.savepoint_rollback_sql(sid))
            return
        super()._savepoint_rollback(sid)

    def _savepoint_commit(self, sid):
        session = self._fast_control_session()
        if session is not None:
            with self.wrap_database_errors:
                session.execute_control(self.ops.savepoint_commit_sql(sid))
            return
        super()._savepoint_commit(sid)

    def _close(self):
        try:
            return super()._close()
        finally:
            self._stochelo_rust_session = None

    def is_usable(self):
        if self._stochelo_rust_session is None:
            return False
        return not self._stochelo_rust_session.is_closed()
