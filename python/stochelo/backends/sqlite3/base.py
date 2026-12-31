import _thread
from collections.abc import Mapping, Sequence
from contextlib import closing
from functools import lru_cache
from itertools import chain, islice
from operator import index
import os
from sqlite3 import dbapi2 as Database
import sys
import tempfile
from types import MemberDescriptorType
from typing import Any
import warnings

from django.conf import settings
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.backends.sqlite3._functions import register as register_functions
from django.db.backends.sqlite3.base import (
    FORMAT_QMARK_REGEX,
    DatabaseWrapper as DjangoSQLiteDatabaseWrapper,
)
from django.db.backends.sqlite3.operations import (
    DatabaseOperations as DjangoSQLiteDatabaseOperations,
)
from django.db.backends.utils import CursorWrapper
from django.db.utils import DatabaseErrorWrapper
from django.utils.asyncio import async_unsafe
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo import _SHARED_SQLITE
from stochelo._native import RustSqliteSession, SqliteRecompiledRows
from stochelo.backends._signals import send_parent_connection_created
from stochelo.wire import register_fork_handler

register_fork_handler()

_BASE_QUERIES_LOGGED_PROP = BaseDatabaseWrapper.queries_logged
_OBJ_GETATTR = object.__getattribute__
_SQLITE_CONVERT_QUERY_CACHE: dict[str, str] = {}
_SQLITE_CONVERT_QUERY_CACHE_MAX = 512
_ORIG_DJANGO_SQLITE_EXECUTE_SQL_FLUSH = (
    DjangoSQLiteDatabaseOperations.execute_sql_flush
    if (
        getattr(DjangoSQLiteDatabaseOperations.execute_sql_flush, "__module__", None)
        in ("django.db.backends.base.operations", "django.db.backends.sqlite3.operations")
        and getattr(DjangoSQLiteDatabaseOperations.execute_sql_flush, "__qualname__", None)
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


_DEFAULT_DETECT_TYPES = Database.PARSE_DECLTYPES | Database.PARSE_COLNAMES
_SQLITE_DECODE_ERROR_BYTES = 198


@lru_cache(maxsize=_SQLITE_CONVERT_QUERY_CACHE_MAX)
def _column_plan(columns: tuple[tuple[str, str | None], ...], detect_types: int):
    entries = []
    lookups = []
    for idx, (name, decl_type) in enumerate(columns):
        alias = declared = None
        if detect_types & Database.PARSE_COLNAMES and "[" in name:
            name, _, tag = name.partition("[")
            name = name.removesuffix(" ")
            tag, closed, _ = tag.partition("]")
            if closed:
                alias = tag.rsplit("[", 1)[-1].upper()
        if detect_types & Database.PARSE_DECLTYPES and decl_type:
            declared = decl_type.partition("(")[0].partition(" ")[0].upper()
        entries.append((name, None, None, None, None, None, None))
        if alias is not None or declared is not None:
            lookups.append((idx, alias, declared))
    return tuple(entries), tuple(lookups)


class _UnadaptedFloat(float):
    pass


_DEFAULT_FETCH_SIZE = object()
_LEGACY_FETCH_SIZE = isinstance(Database.Cursor.arraysize, MemberDescriptorType)
_TRUNCATES_ARRAYSIZE_ON_OVERFLOW = (
    (3, 14) <= sys.version_info < (3, 14, 8) or sys.version_info[:3] == (3, 15, 0)
)


def _sqlite_fetch_size(size: Any, *, arraysize: bool = False) -> int:
    if type(size) is int and 0 <= size <= 2**31 - 1:
        return size
    if not _LEGACY_FETCH_SIZE and sys.version_info < (3, 14) and not isinstance(size, int):
        raise TypeError("an integer is required")
    n = index(size)
    if _LEGACY_FETCH_SIZE:
        if not -(2**31) <= n < 2**31:
            if not arraysize:
                raise OverflowError("Python int too large to convert to C int")
            if not -sys.maxsize - 1 <= n <= sys.maxsize:
                raise OverflowError("Python int too large to convert to C long")
            warnings.warn("Truncation of value to int", RuntimeWarning, stacklevel=3)
            return (n + 2**31) % 2**32 - 2**31
        return n
    if n < 0:
        if sys.version_info < (3, 14):
            raise ValueError("value must be positive")
        raise ValueError("Cannot convert negative int")
    if n >= 2**32:
        if sys.version_info < (3, 14) and n > 2 * sys.maxsize + 1:
            raise OverflowError("Python int too large to convert to C size_t")
        if arraysize:
            if _TRUNCATES_ARRAYSIZE_ON_OVERFLOW:
                return n
            raise OverflowError("Python int too large to convert to C uint32_t")
        raise OverflowError("Python int too large for C uint32_t")
    return n


def _django_method(method, qualname):
    code = getattr(method, "__code__", None)
    return method if getattr(code, "co_qualname", None) == qualname else None


_BASE_MAKE_CURSOR = _django_method(BaseDatabaseWrapper.make_cursor, "BaseDatabaseWrapper.make_cursor")
_CURSOR_GETATTR = _django_method(CursorWrapper.__getattr__, "CursorWrapper.__getattr__")
_WRAP_ERRORS = _django_method(DatabaseErrorWrapper.__call__, "DatabaseErrorWrapper.__call__")


def _uses_standard_fetch(errors):
    return (
        type(errors) is DatabaseErrorWrapper
        and DatabaseErrorWrapper.__call__ is _WRAP_ERRORS
        and CursorWrapper.__getattr__ is _CURSOR_GETATTR
    )


class _RustCursorWrapper(CursorWrapper):
    def fetchone(self):
        errors = self.db.wrap_database_errors
        if not _uses_standard_fetch(errors):
            return super().__getattr__("fetchone")()
        with errors:
            return self.cursor.fetchone()

    def fetchmany(self, *args, **kwargs):
        errors = self.db.wrap_database_errors
        if not _uses_standard_fetch(errors):
            return super().__getattr__("fetchmany")(*args, **kwargs)
        with errors:
            return self.cursor.fetchmany(*args, **kwargs)

    def fetchall(self):
        errors = self.db.wrap_database_errors
        if not _uses_standard_fetch(errors):
            return super().__getattr__("fetchall")()
        with errors:
            return self.cursor.fetchall()

    def close(self):
        if CursorWrapper.__getattr__ is not _CURSOR_GETATTR:
            return super().__getattr__("close")()
        return self.cursor.close()


class _RustSqliteDbapiCursor:
    _arraysize = 1
    row_factory: Any = None
    _metadata: Database.Cursor | None = None
    _result_key: int | None = None

    def __init__(self, conn: "_RustSqliteDbapiConnection") -> None:
        self.connection = conn
        self.row_factory = conn.row_factory
        self._session: RustSqliteSession = conn._session
        self.description: tuple[tuple[Any, ...], ...] | None = None
        self._rowcount: int = -1
        self.lastrowid: int | None = None
        self._rows: list[tuple[Any, ...]] = []
        self._closed: bool = False
        self._executing = False
        self._converters: list[tuple[int, Any]] = []
        self._invalid_text: dict[tuple[int, int], str] = {}

    @property
    def arraysize(self) -> int:
        return self._arraysize

    @arraysize.setter
    def arraysize(self, size: int) -> None:
        n = _sqlite_fetch_size(size, arraysize=True)
        if n >= 2**32:
            self._arraysize = n % 2**32
            raise OverflowError("Python int too large to convert to C uint32_t")
        self._arraysize = n

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def _check_open(self, *, closing: bool = False) -> None:
        if self._closed and not closing:
            raise Database.ProgrammingError("Cannot operate on a closed cursor.")
        if self.connection._closed:
            self.connection._check_open()
        if self._executing:
            raise Database.ProgrammingError("Recursive use of cursors not allowed.")

    def _start_rows(self, key: int) -> None:
        self._result_key = key

    def _finish_rows(self) -> None:
        if self._result_key is not None:
            self._session.dbapi_close_rows(self._result_key)
            self._result_key = None

    def __del__(self) -> None:
        if self._result_key is not None:
            self._finish_rows()

    def _fetch_rows(self, size: int) -> list[tuple[Any, ...]]:
        result = self._rows
        self._executing = True
        try:
            self._invalid_text.clear()
            rows, changes = self._session.dbapi_fetch_rows(
                self._result_key, self._invalid_text, size
            )
            if changes is None:
                if size == 1:
                    self._rows = rows
                    return result
                self._rows = [rows.pop()]
            else:
                self._rows = []
                self._result_key = None
                if self._rowcount >= 0:
                    self._rowcount = changes
        except BaseException:
            self._rows = []
            self._finish_rows()
            raise
        finally:
            self._executing = False
        if rows:
            rows[:0] = result
            result = rows
        if self._invalid_text and len(result) != size:
            result.extend(islice(self, size - len(result)) if size else self)
        return result

    def _clear_result(self) -> None:
        if self._result_key is not None:
            self._finish_rows()
        self._metadata = None
        self.description = None
        self._converters.clear()
        self._invalid_text.clear()
        if self._rows:
            self._rows = []
        self._rowcount = -1

    def convert_query(self, query: str, *, param_names: list[str] | None = None) -> str:
        if param_names is not None:
            return query % {name: f":{name}" for name in param_names}
        cacheable = type(query) is str
        if cacheable:
            cached = _SQLITE_CONVERT_QUERY_CACHE.get(query)
            if cached is not None:
                return cached
        if cacheable and "%%" not in query:
            converted = query.replace("%s", "?")
        else:
            converted = FORMAT_QMARK_REGEX.sub("?", query).replace("%%", "%")
        if cacheable:
            if len(_SQLITE_CONVERT_QUERY_CACHE) >= _SQLITE_CONVERT_QUERY_CACHE_MAX:
                _SQLITE_CONVERT_QUERY_CACHE.clear()
            _SQLITE_CONVERT_QUERY_CACHE[query] = converted
        return converted

    def execute(self, query: str, params: Any = None) -> "_RustSqliteDbapiCursor":
        self._check_open()
        if params is not None:
            if type(params) is not tuple and type(params) is not list and isinstance(params, Mapping):
                query = self.convert_query(query, param_names=list(params))
            else:
                query = self.convert_query(query)
        self._clear_result()
        self._executing = True
        try:
            rows, col_meta, rowcount, lastrowid = self._session._execute_cursor(
                query, params, self._invalid_text, self
            )
            self._rowcount = rowcount
            if lastrowid is not None:
                self.lastrowid = lastrowid

            if col_meta is not None:
                self._set_columns(col_meta)
            self._rows = rows
            return self
        finally:
            self._executing = False

    def _set_columns(self, col_meta: Sequence[tuple[str, str | None]]) -> None:
        description, lookups = _column_plan(tuple(col_meta), self.connection._detect_types)
        converters = Database.converters
        for idx, alias, declared in lookups:
            conv = converters.get(alias) if alias is not None else None
            if conv is None and declared is not None:
                conv = converters.get(declared)
            if conv is not None:
                self._converters.append((idx, conv))
        self.description = description

    def executemany(self, query: str, param_list: Any) -> "_RustSqliteDbapiCursor":
        self._check_open()
        if type(param_list) in (list, tuple):
            first = param_list[0] if param_list else None
        else:
            rows = iter(param_list)
            try:
                first = next(rows)
            except StopIteration:
                first, param_list = None, ()
            else:
                param_list = chain((first,), rows)
        param_names = list(first) if first is not None and isinstance(first, Mapping) else None
        query = self.convert_query(query, param_names=param_names)
        self._clear_result()
        self._executing = True
        try:
            self._rowcount = self._session.dbapi_executemany(
                query, param_list, cursor=self
            )
        except BaseException:
            self._rowcount = -1
            raise
        finally:
            self._executing = False
        return self

    def _executemany_returning(
        self,
        key: int,
        rows: list[tuple[Any, ...]],
        invalid_text: dict[tuple[int, int], str],
    ) -> None:
        self._result_key = key
        self._invalid_text = invalid_text
        self._rows = rows

    def fetchone(self) -> Any:
        if self._rows:
            return self.__next__()
        self._check_open()
        return None

    def __next__(self):
        self._check_open()
        if not self._rows:
            raise StopIteration
        row = self._rows[0]
        self._executing = True
        try:
            if self._converters or self._invalid_text or self.connection.text_factory is not str:
                row = self._convert_row(row)
                self._invalid_text.clear()
            try:
                changes = self._session._advance_cursor(
                    self._result_key, self._invalid_text, self._rows
                )
            except BaseException:
                self._rows = []
                self._finish_rows()
                raise
            if changes is not None:
                self._rows = []
                self._result_key = None
                if self._rowcount >= 0:
                    self._rowcount = changes
        finally:
            self._executing = False
        factory = self.row_factory
        if factory is None:
            return row
        if isinstance(factory, type) and issubclass(factory, Database.Row):
            if self._metadata is None:
                fields = ", ".join(
                    'NULL AS "' + column[0].replace('"', '""') + '"'
                    for column in self.description
                )
                self._metadata = self.connection._converter_db().execute(f"SELECT {fields} LIMIT 0")
            return factory(self._metadata, row)
        return factory(self, row)

    def _convert_row(self, row: tuple[Any, ...], row_index: int = 0) -> tuple[Any, ...]:
        conn = self.connection
        values = list(row)
        start = 0
        for idx, converter in self._converters:
            if start < idx and (self._invalid_text or conn.text_factory is not str):
                self._convert_text(values, start, idx, row_index)
            value = values[idx]
            if type(value) is int and value in (0, 1):
                values[idx] = converter((b"0", b"1")[value])
            elif value is not None:
                data = conn._converter_bytes(value)
                values[idx] = converter(data) if data else None
            start = idx + 1
        if start < len(row) and (self._invalid_text or conn.text_factory is not str):
            self._convert_text(values, start, len(row), row_index)
        return tuple(values)

    def _convert_text(self, values: list[Any], start: int, end: int, row_index: int) -> None:
        for idx in range(start, end):
            value = values[idx]
            factory = self.connection.text_factory
            if isinstance(value, str):
                if factory is not str:
                    values[idx] = factory(value.encode())
            elif self._invalid_text and (row_index, idx) in self._invalid_text:
                if factory is str:
                    column = self._invalid_text[row_index, idx]
                    limit = _SQLITE_DECODE_ERROR_BYTES
                    message = b"Could not decode to UTF-8 column '%s' with text '%s'" % (
                        column.encode(), value[:limit].partition(b"\0")[0]
                    )
                    raise Database.OperationalError(message[:limit].decode("ascii", errors="replace"))
                values[idx] = factory(value)

    def fetchmany(self, size: Any = _DEFAULT_FETCH_SIZE) -> list[Any]:
        self._check_open()
        n = self._arraysize if size is _DEFAULT_FETCH_SIZE else _sqlite_fetch_size(size)
        if n <= 0:
            return self.fetchall() if _LEGACY_FETCH_SIZE else []
        if not self._rows:
            return []
        if (
            self.row_factory is not None
            or self._converters
            or self._invalid_text
            or self.connection.text_factory is not str
        ):
            return list(islice(self, n))
        return self._fetch_rows(n)

    def fetchall(self) -> list[Any]:
        self._check_open()
        if not self._rows:
            return []
        if (
            self.row_factory is not None
            or self._converters
            or self._invalid_text
            or self.connection.text_factory is not str
        ):
            return list(self)
        return self._fetch_rows(0)

    def close(self) -> None:
        self._check_open(closing=True)
        self._closed = True
        if self._result_key is not None:
            self._finish_rows()
        self._metadata = None
        self._converters.clear()
        self._invalid_text.clear()
        if self._rows:
            self._rows = []

    def __iter__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class _RustSqliteDbapiConnection:
    row_factory: Any = None

    def __init__(
        self, session: RustSqliteSession, *, detect_types: int = _DEFAULT_DETECT_TYPES
    ) -> None:
        self._session = session
        self._detect_types = detect_types
        self.text_factory: Any = str
        self._converter_conn: Database.Connection | None = None
        self._closed = False

    def _converter_db(self) -> Database.Connection:
        if self._converter_conn is None:
            self._converter_conn = Database.connect(
                ":memory:", cached_statements=1, check_same_thread=False
            )
        return self._converter_conn

    def _convert_returning_rows(self, result: SqliteRecompiledRows) -> list[tuple[Any, ...]]:
        cursor = self.cursor()
        cursor._set_columns(result.columns)
        cursor._invalid_text = result.invalid_text
        return [cursor._convert_row(row, index) for index, row in enumerate(result.rows)]

    def _converter_bytes(self, value: Any) -> bytes:
        if isinstance(value, bytes):
            return value
        if isinstance(value, float):
            return self._converter_db().execute(
                "SELECT CAST(? AS BLOB)", (_UnadaptedFloat(value),)
            ).fetchone()[0]
        return str(value).encode()

    def _check_open(self) -> None:
        if self._closed:
            raise Database.ProgrammingError("Cannot operate on a closed database.")

    def cursor(self, factory: Any = None) -> _RustSqliteDbapiCursor:
        self._check_open()
        return _RustSqliteDbapiCursor(self)

    def execute(self, sql: str, params: Any = None) -> _RustSqliteDbapiCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self) -> None:
        self._check_open()
        self._session.commit()

    def rollback(self) -> None:
        self._check_open()
        self._session.rollback()

    def close(self) -> None:
        self._session.close()
        if self._converter_conn is not None:
            self._converter_conn.close()
            self._converter_conn = None
        self._closed = True

    @property
    def in_transaction(self) -> bool:
        self._check_open()
        return self._session.in_transaction

    @property
    def isolation_level(self) -> str | None:
        return self._session.isolation_level

    @isolation_level.setter
    def isolation_level(self, level: str | None) -> None:
        self._session.isolation_level = level

    def getlimit(self, category: int) -> int:
        return self._session.getlimit(category)

    def setlimit(self, category: int, limit: int) -> int:
        return self._session.setlimit(category, limit)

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

    def set_progress_handler(self, progress_handler: Any, n: int) -> None:
        self._session.set_progress_handler(progress_handler, int(n))

    def set_authorizer(self, authorizer_callback: Any) -> None:
        self._session.set_authorizer(authorizer_callback)

    def backup(
        self,
        target: Any,
        *,
        pages: int = -1,
        progress: Any = None,
        name: str = "main",
        sleep: float = 0.25,
    ) -> None:
        sleep_ms = max(0, int(round(float(sleep) * 1000.0)))
        pages_i = int(pages)
        name_s = str(name)
        if isinstance(target, _RustSqliteDbapiConnection):
            self._session.backup_to_session(
                target._session,
                pages=pages_i,
                name=name_s,
                sleep_ms=sleep_ms,
                progress=progress,
            )
            return
        if isinstance(target, Database.Connection):
            target_path: str | None = None
            try:
                for row in target.execute("PRAGMA database_list").fetchall():
                    if len(row) >= 3 and row[1] == "main" and row[2]:
                        target_path = str(row[2])
                        break
            except Exception:
                target_path = None
            if target_path and not target.in_transaction:
                self._session.backup_to_path(
                    target_path,
                    pages=pages_i,
                    name=name_s,
                    sleep_ms=sleep_ms,
                    progress=progress,
                )
                return
            fd, tmp_path = tempfile.mkstemp(suffix=".sqlite3")
            os.close(fd)
            try:
                self._session.backup_to_path(
                    tmp_path,
                    pages=-1,
                    name=name_s,
                    sleep_ms=sleep_ms,
                    progress=None,
                )
                with closing(Database.connect(tmp_path)) as src_conn:
                    src_conn.backup(
                        target,
                        pages=pages_i,
                        progress=progress,
                        sleep=sleep,
                    )
            finally:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    p = tmp_path + suffix
                    if os.path.exists(p):
                        try:
                            os.unlink(p)
                        except OSError:
                            pass
            return
        raise TypeError("backup() argument 1 must be sqlite3.Connection")


class RustSqliteOperations(DjangoSQLiteDatabaseOperations):
    def execute_sql_flush(self, sql_list):
        if (
            DjangoSQLiteDatabaseOperations.execute_sql_flush
            is not _ORIG_DJANGO_SQLITE_EXECUTE_SQL_FLUSH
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
        if conn.connection is None:
            conn.ensure_connection()
        session = conn._stochelo_rust_session
        if session is None or session.in_transaction:
            super().execute_sql_flush(sql_list)
            return
        with conn.wrap_database_errors:
            session.exec_sql_flush_batch(list(sql_list))


def _has_custom_sqlite_factory(options: Mapping[str, Any] | None) -> bool:
    if not options:
        return False
    return options.get("factory") is not None


def _sqlite_file(name):
    from urllib.parse import unquote, urlsplit

    path = os.fsdecode(name)
    if path.startswith("file:"):
        path = unquote(urlsplit(path).path)
    return os.path.realpath(path)


def _same_database(first, second):
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _needs_stdlib(settings_dict):
    if _has_custom_sqlite_factory(settings_dict.get("OPTIONS")):
        return True
    name = settings_dict.get("NAME")
    if _SHARED_SQLITE or not name or os.fsdecode(name) == ":memory:":
        return False

    from django.db import connections

    path = _sqlite_file(name)
    for config in connections.databases.values():
        engine = config.get("ENGINE")
        if engine == "django.db.backends.sqlite3" or (
            engine == "stochelo.backends.sqlite3"
            and _has_custom_sqlite_factory(config.get("OPTIONS"))
        ):
            other = config.get("NAME")
            if other and os.fsdecode(other) != ":memory:" and _same_database(path, _sqlite_file(other)):
                return True
    return False


class DatabaseWrapper(DjangoSQLiteDatabaseWrapper):
    Database = Database
    ops_class = RustSqliteOperations
    _stochelo_is_unified_backend = True

    def __init__(self, settings_dict, alias="default"):
        self._stochelo_rust_session: RustSqliteSession | None = None
        super().__init__(settings_dict, alias=alias)

    @async_unsafe
    def connect(self):
        super().connect()
        send_parent_connection_created(self, DjangoSQLiteDatabaseWrapper)

    def get_database_version(self):
        if _needs_stdlib(self.settings_dict):
            return super().get_database_version()
        return RustSqliteSession.sqlite_version_info()

    @async_unsafe
    def get_new_connection(self, conn_params):
        if conn_params.get("factory") is not None or _needs_stdlib(self.settings_dict):
            self._stochelo_rust_session = None
            return super().get_new_connection(conn_params)
        detect_types = index(conn_params.get("detect_types", _DEFAULT_DETECT_TYPES))
        if not -(1 << 31) <= detect_types < (1 << 31):
            raise OverflowError("Python int too large to convert to C int")
        raw_db = conn_params["database"]
        db_path = os.fspath(raw_db)
        uri = bool(conn_params.get("uri", True))
        timeout_sec = conn_params.get("timeout", 5.0)
        timeout_ms = max(1, int(float(timeout_sec) * 1000))

        session = RustSqliteSession(db_path, uri=uri, timeout_ms=timeout_ms)
        if uri:
            db_lower = db_path.lower()
            if (
                db_lower.startswith("file:")
                and "mode=memory" in db_lower
                and "cache=shared" in db_lower
                and session.is_empty_schema()
            ):
                try:
                    with closing(Database.connect(db_path, uri=True)) as stdlib_conn:
                        if (
                            stdlib_conn.execute(
                                "SELECT 1 FROM sqlite_master LIMIT 1"
                            ).fetchone()
                            is not None
                        ):
                            raw = stdlib_conn.serialize()
                            session.restore_from_bytes(raw)
                except (Database.Error, AttributeError):
                    pass
        self._stochelo_rust_session = session
        conn = _RustSqliteDbapiConnection(session, detect_types=detect_types)
        _native_fns = frozenset({"UUIDV4", "UUIDV7"})
        _native_aggs = frozenset({"BIT_AND", "BIT_OR", "BIT_XOR"})

        class _RegisterProxy:
            __slots__ = ("_inner",)

            def __init__(self, inner: _RustSqliteDbapiConnection) -> None:
                self._inner = inner

            def execute(self, sql: str, params: Any = None) -> Any:
                return self._inner.execute(sql, params)

            def create_function(
                self, name: str, nargs: int, func: Any, *, deterministic: bool = False
            ) -> None:
                if name in _native_fns and nargs == 0:
                    return
                self._inner.create_function(name, nargs, func, deterministic=deterministic)

            def create_aggregate(self, name: str, nargs: int, agg_cls: Any) -> None:
                if name in _native_aggs and nargs == 1:
                    return
                self._inner.create_aggregate(name, nargs, agg_cls)

        register_functions(_RegisterProxy(conn))

        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA legacy_alter_table = OFF")
        for init_command in self.init_commands:
            if init_command := init_command.strip():
                conn.execute(init_command)
        return conn

    def create_cursor(self, name=None):
        if self._stochelo_rust_session is None:
            return super().create_cursor(name=name)
        return self.connection.cursor()

    def make_cursor(self, cursor):
        if (
            type(cursor) is _RustSqliteDbapiCursor
            and DjangoSQLiteDatabaseWrapper.make_cursor is _BASE_MAKE_CURSOR
            and CursorWrapper.__getattr__ is _CURSOR_GETATTR
        ):
            return _RustCursorWrapper(cursor, self)
        return super().make_cursor(cursor)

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
        if self._stochelo_rust_session is not None:
            return not self._stochelo_rust_session.is_closed()
        if self.connection is None:
            return False
        return super().is_usable()
