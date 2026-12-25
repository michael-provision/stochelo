import gc
import sys
from typing import NamedTuple

from stochelo import _native


class _CursorState(NamedTuple):
    idle_refs: int
    statement: type


def _has_statement(cursor, statement):
    return any(type(obj) is statement for obj in gc.get_referents(cursor))


def _cursor_state(cursor) -> _CursorState | None:
    if sys.implementation.name != "cpython":
        return None
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        return None
    try:
        idle_refs = sys.getrefcount(cursor.connection)
        sibling = cursor.connection.cursor()
        try:
            if sys.getrefcount(cursor.connection) != idle_refs + 1:
                return None
        finally:
            sibling.close()
        statement = type(cursor.connection("SELECT 1"))
        cursor.execute("SELECT 1")
        if not _has_statement(cursor, statement):
            return None
        cursor.fetchall()
        if _has_statement(cursor, statement):
            return None
        return _CursorState(idle_refs, statement)
    except Exception:
        return None


def _load_sqlite_api(sqlite3) -> _CursorState | None:
    cursor = sqlite3.connect(":memory:").cursor()
    try:
        cursor.connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, True)
        cursor.connection.load_extension(_native.__file__, entrypoint="sqlite3_stochelo_init")
        return _cursor_state(cursor)
    finally:
        cursor.connection.close()


def _share_sqlite() -> tuple[bool, _CursorState | None]:
    if not hasattr(_native, "_init_sqlite"):
        return False, None
    try:
        import sqlite3
    except ImportError:
        return _native._init_sqlite(), None

    state = None
    if (
        sqlite3.sqlite_version_info >= _native._SQLITE_MIN_VERSION
        and hasattr(sqlite3, "SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION")
        and hasattr(sqlite3.Connection, "load_extension")
    ):
        try:
            state = _load_sqlite_api(sqlite3)
        except (sqlite3.Error, OSError, RuntimeError):
            pass
    return _native._init_sqlite(), state


SHARED_SQLITE, _CURSOR_STATE = _share_sqlite()


def connection_has_pending_rows(conn) -> bool:
    """Only route away from an idle connection with every live cursor accounted for."""
    state = _CURSOR_STATE
    if state is None:
        return True
    extra_refs = sys.getrefcount(conn.connection) - state.idle_refs
    if not extra_refs:
        return False
    for cursor in getattr(conn, "_stochelo_sqlite_cursors", ()):
        if cursor.connection is not conn.connection:
            continue
        extra_refs -= 1
        try:
            if _has_statement(cursor, state.statement):
                return True
        except Exception:
            return True
    return extra_refs != 0
