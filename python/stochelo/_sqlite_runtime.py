from contextlib import closing

from stochelo import _native


def _share_sqlite() -> bool:
    if not hasattr(_native, "_init_sqlite"):
        return False
    try:
        import sqlite3
    except ImportError:
        return _native._init_sqlite()

    if (
        sqlite3.sqlite_version_info >= _native._SQLITE_MIN_VERSION
        and hasattr(sqlite3, "SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION")
        and hasattr(sqlite3.Connection, "load_extension")
    ):
        try:
            with closing(sqlite3.connect(":memory:")) as db:
                db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, True)
                db.load_extension(_native.__file__, entrypoint="sqlite3_stochelo_init")
        except (sqlite3.Error, OSError, RuntimeError):
            pass
    return _native._init_sqlite()


SHARED_SQLITE = _share_sqlite()
