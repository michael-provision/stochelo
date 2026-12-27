from functools import wraps
from typing import Any

from psycopg import DataError, ServerCursor, postgres, pq
from psycopg._queries import PostgresQuery
from psycopg.adapt import AdaptersMap, PyFormat
from psycopg.pq import Format
from psycopg.types import numeric
from psycopg.types.numeric import Int2, Int4


if hasattr(PostgresQuery, "validate_and_reorder_params"):
    validate_and_reorder_params = PostgresQuery.validate_and_reorder_params
else:
    from psycopg._queries import _validate_and_reorder_params as validate_and_reorder_params


_INT2 = postgres.types["int2"]
_INT4 = postgres.types["int4"]


def reject_integer_truncation(value: Any, oid: int | None = None) -> None:
    """Some binary dumpers silently narrow signed integers instead of rejecting them."""
    if isinstance(value, Int2) and oid in (None, _INT2.oid, _INT2.array_oid):
        if not -32768 <= value <= 32767:
            raise DataError("smallint out of range")
    elif isinstance(value, Int4) and oid in (None, _INT4.oid, _INT4.array_oid):
        if not -2147483648 <= value <= 2147483647:
            raise DataError("integer out of range")
    elif isinstance(value, list) and oid in (_INT2.array_oid, _INT4.array_oid):
        for item in value:
            reject_integer_truncation(item, oid)


def _narrows_integers() -> bool:
    if pq.__impl__ == "python":
        return False
    defaults = AdaptersMap(types=postgres.types)
    numeric.register_default_adapters(defaults)
    for cls, bound in ((Int2, 32768), (Int4, 2147483648)):
        dumper = defaults.get_dumper(cls, PyFormat.BINARY)
        try:
            dumper(cls).dump(cls(bound))
        except (DataError, OverflowError):
            continue
        return True
    return False


class _CheckedQuery(PostgresQuery):
    def dump(self, vars):
        if vars is None:
            return super().dump(vars)
        params = validate_and_reorder_params(self._parts, vars, self._order)
        self.params = self._tx.dump_sequence(params, self._want_formats)
        self.types = self._tx.types or ()
        self.formats = self._tx.formats
        for value, fmt, oid in zip(params, self.formats or (), self.types, strict=True):
            if fmt == Format.BINARY:
                reject_integer_truncation(value, oid)


ServerQuery = _CheckedQuery if _narrows_integers() else PostgresQuery


def _convert_query(self, query, params=None):
    statement = ServerQuery(self._tx)
    statement.convert(query, params)
    return statement


class _CheckedServerCursor(ServerCursor):
    __slots__ = ()
    _convert_query = _convert_query


def guard_server_cursor(cursor, backend):
    """Guard Django fallbacks, including Psycopg 3.1 cursors without a query class hook."""
    if ServerQuery is PostgresQuery:
        return None
    if hasattr(cursor, "_query_cls"):
        if cursor._query_cls is not PostgresQuery:
            return None
        name, replacement = "_query_cls", ServerQuery
    else:
        name, replacement = "_convert_query", _convert_query
    if name in vars(cursor):
        return None
    setattr(cursor, name, replacement)

    create = backend.create_cursor

    @wraps(create)
    def create_cursor(self, name=None):
        connection = self.connection
        if (
            not name
            or getattr(connection, "cursor_factory", None) is not cursor
            or getattr(connection, "server_cursor_factory", None) is not ServerCursor
        ):
            return create(self, name=name)
        connection.server_cursor_factory = _CheckedServerCursor
        try:
            return create(self, name=name)
        finally:
            connection.server_cursor_factory = ServerCursor

    backend.create_cursor = create_cursor

    def restore():
        if backend.create_cursor is create_cursor:
            backend.create_cursor = create
        if vars(cursor).get(name) is replacement:
            delattr(cursor, name)

    return restore
