from __future__ import annotations

from contextlib import closing
import gc
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
import weakref

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-flush-and-sqlite-factory-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.management.color import no_style
from django.db import NotSupportedError, connections, models, transaction
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo._native import RustSqliteSession
from stochelo.backends.postgresql.base import (
    _is_standalone_setval_sql,
    _parse_simple_truncate_sql,
    _parse_truncate_flush_sql,
)
from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection


class W20Parent(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w20_parent"
        ordering = ["id"]


class W20Child(models.Model):
    parent = models.ForeignKey(W20Parent, on_delete=models.CASCADE, related_name="children")
    code = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w20_child"
        ordering = ["id"]


class W20Item(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w20_item"
        ordering = ["id"]


ALL_MODELS = [W20Parent, W20Child, W20Item]


def _register_alias(alias: str, cfg: dict) -> None:
    full_cfg = {
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
        "USER": "",
        "PASSWORD": "",
        "HOST": "",
        "PORT": "",
        **cfg,
    }
    if alias in connections.databases:
        try:
            connections[alias].close()
        except Exception:
            pass
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _pg_settings_dict(options: dict | None = None) -> dict:
    return {
        "ENGINE": "stochelo.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "OPTIONS": dict(options or {}),
    }


def _pg_available() -> bool:
    if os.environ.get("STOCHELO_SKIP_POSTGRES") == "1":
        return False
    try:
        import psycopg

        cfg = _pg_settings_dict()
        kw: dict = {
            "host": cfg["HOST"],
            "port": cfg["PORT"],
            "dbname": cfg["NAME"],
            "connect_timeout": 2,
        }
        if cfg["USER"]:
            kw["user"] = cfg["USER"]
        if cfg["PASSWORD"]:
            kw["password"] = cfg["PASSWORD"]
        with psycopg.connect(**kw) as c:
            with c.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


def _ensure_tables(alias: str) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as ed:
        for mdl in ALL_MODELS:
            if mdl._meta.db_table not in existing:
                ed.create_model(mdl)
                existing.add(mdl._meta.db_table)


def _drop_tables_pg(alias: str) -> None:
    conn = connections[alias]
    tbls = ", ".join(f'"{m._meta.db_table}"' for m in ALL_MODELS)
    with conn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {tbls} CASCADE")


def test_sqlite_cursor_reuses_column_tuple_without_sharing_mutable_metadata():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (amount INTEGER)")
        conn.execute("INSERT INTO t VALUES (2)")
        sql = "SELECT amount FROM t WHERE amount = ?"
        cur = conn.cursor()
        seen = []
        set_columns = cur._set_columns

        def capture(columns):
            seen.append(columns)
            set_columns(columns)

        cur._set_columns = capture
        assert cur.execute(sql, (2,)).fetchall() == [(2,)]
        assert seen[0] == (("amount", "INTEGER"),)
        metadata = conn._session.dbapi_execute(sql, (2,))[1]
        metadata.clear()
        assert cur.execute(sql, (3,)).fetchall() == []
        assert seen[1] is seen[0]
        assert cur.description[0][0] == "amount"
        assert conn._session.dbapi_execute(sql, (2,))[1] == [("amount", "INTEGER")]

        conn.execute("DROP TABLE t")
        conn.execute("CREATE TABLE t (amount TEXT)")
        assert cur.execute(sql, ("2",)).fetchall() == []
        assert seen[2] == (("amount", "TEXT"),)
        assert seen[0] == (("amount", "INTEGER"),)


def test_sqlite_column_metadata_survives_statement_reuse():
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (title TEXT, score INTEGER)", None)
        sql = 'SELECT title AS "café", score, score + 1 AS calculated FROM t'
        empty, metadata, _, _ = session.dbapi_execute(sql, None)
        assert empty == []
        expected = [("café", "TEXT"), ("score", "INTEGER"), ("calculated", None)]
        assert metadata == expected
        first_pair = metadata[0]
        metadata.clear()
        session.dbapi_execute("INSERT INTO t VALUES ('First', 1)", None)
        rows, populated, _, _ = session.dbapi_execute(sql, None)
        assert rows == [("First", 1, 2)]
        assert populated == expected
        assert populated[0] is first_pair
        shorter = session.dbapi_execute('SELECT title AS "café" FROM t', None)[1]
        assert shorter == expected[:1]
        assert shorter[0] is first_pair
        extended = session.dbapi_execute('SELECT title AS "café", title AS more FROM t', None)[1]
        assert extended == [first_pair, ("more", "TEXT")]
        assert extended[0] is first_pair
        renamed = session.dbapi_execute("SELECT title, score, score + 1 AS calculated FROM t", None)
        assert renamed[1] == [("title", "TEXT"), *expected[1:]]
        assert session.dbapi_execute(sql, None)[1] == expected
        session.dbapi_execute("DROP TABLE t", None)
        session.dbapi_execute("CREATE TABLE t (title BLOB, score INTEGER)", None)
        assert session.dbapi_execute(sql, None)[1] == [("café", "BLOB"), *expected[1:]]
        assert populated == expected


@pytest.mark.parametrize("sql", ["COMMIT", "END", "ROLLBACK", "SAVEPOINT unexpected"])
def test_sqlite_executemany_cannot_change_caller_transaction(tmp_path, sql):
    path = str(tmp_path / "batch.sqlite3")
    with closing(RustSqliteSession(path)) as session, closing(sqlite3.connect(path)) as reader:
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        session.dbapi_execute("INSERT INTO t VALUES (1)", None)
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_executemany(sql, [()])
        assert session.in_transaction
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == [(1,)]
        session.rollback()
        assert reader.execute("SELECT x FROM t").fetchall() == []


@pytest.mark.parametrize("aggregate", [False, True])
def test_sqlite_callback_results_match_sqlite3(aggregate):
    from array import array
    from decimal import Decimal

    def run(conn):
        conn.execute("CREATE TABLE results (value)")
        records = []

        def scalar(arg):
            if isinstance(value, Exception):
                raise value
            return value

        class Aggregate:
            def step(self, arg):
                self.arg = arg

            def finalize(self):
                return scalar(self.arg)

        if aggregate:
            conn.create_aggregate("probe", 1, Aggregate)
        else:
            conn.create_function("probe", 1, scalar)
        for value in (
            None, True, 2**63 - 1, 2**63, 1.25, "café", b"abc", bytearray(b"ab"),
            array("B", [1, 2]), memoryview(b"abcd")[::2], Decimal("1.25"), {"key": 1},
            ValueError("private callback detail"), OverflowError(), MemoryError(),
        ):
            conn.execute("DELETE FROM results")
            error = None
            try:
                conn.execute("INSERT INTO results SELECT probe(1)")
            except (sqlite3.Error, MemoryError) as exc:
                error = type(exc), str(exc)
            rows = conn.execute("SELECT typeof(value), value FROM results").fetchall()
            records.append((error, rows))
        return records

    with (
        closing(sqlite3.connect(":memory:")) as stock,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
    ):
        assert run(native) == run(stock)


@pytest.mark.parametrize("method", ["__init__", "step"])
def test_sqlite_aggregate_callback_failure_identifies_method(method):
    class FailingAggregate:
        def __init__(self):
            if method == "__init__":
                raise ValueError("private constructor detail")

        def step(self, value):
            raise ValueError("private step detail")

        def finalize(self):
            return None

    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.create_aggregate("probe", 1, FailingAggregate)
        with pytest.raises(sqlite3.OperationalError) as exc:
            conn.execute("SELECT probe(1)").fetchall()
        assert str(exc.value) == f"user-defined aggregate's '{method}' method raised error"
        assert conn.execute("SELECT 42").fetchone() == (42,)


def test_sqlite_callback_text_is_not_silently_passed_as_bytes():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        seen = []
        conn.create_function("record_value", 1, seen.append)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT record_value(CAST(x'ff' AS TEXT))").fetchall()
        assert seen == []
        conn.execute("SELECT record_value(x'ff')").fetchall()
        assert seen == [b"\xff"]


@pytest.mark.parametrize("rows", [[], [()], iter([()])])
def test_sqlite_executemany_rejects_reads_before_calling_functions(rows):
    calls = []
    with closing(RustSqliteSession(":memory:")) as session:
        session.create_function("record_call", 0, lambda: calls.append(1))
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_executemany("WITH q AS (SELECT 1) SELECT record_call() FROM q", rows)
        assert calls == []
        assert not session.in_transaction
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        count = session.dbapi_executemany(
            "WITH q(x) AS (SELECT ?) INSERT INTO t SELECT x FROM q", [(1,), (2,)]
        )
        assert count == -1
        assert session.dbapi_execute("SELECT x FROM t ORDER BY x", None)[0] == [(1,), (2,)]


@pytest.mark.parametrize("source", ["adapter", "callback", "batch"])
def test_sqlite_busy_cursor_cannot_be_reused_to_write_rows(source):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (n INTEGER)")
        errors = []

        def inspect_cursor():
            for operation in (
                lambda: cur.execute("INSERT INTO t VALUES (8)"),
                lambda: cur.executemany("INSERT INTO t VALUES (?)", [(9,)]),
                cur.fetchone,
                cur.fetchmany,
                cur.fetchall,
                cur.close,
            ):
                try:
                    operation()
                except sqlite3.ProgrammingError as exc:
                    errors.append(str(exc))
            return conn.execute("SELECT 5").fetchone()[0]

        class Number:
            def __conform__(self, protocol):
                return inspect_cursor()

        if source == "adapter":
            cur.execute("INSERT INTO t VALUES (?)", (Number(),))
        elif source == "callback":
            conn.create_function("inspect_cursor", 0, inspect_cursor)
            cur.execute("INSERT INTO t VALUES (inspect_cursor())")
        else:
            cur.executemany("INSERT INTO t VALUES (?)", [(Number(),)])
        assert errors == ["Recursive use of cursors not allowed."] * 6
        assert cur.rowcount == 1
        assert cur.execute("SELECT n FROM t").fetchall() == [(5,)]
        with pytest.raises(sqlite3.OperationalError):
            cur.execute("SELECT * FROM missing_table")
        assert cur.execute("SELECT 42").fetchone() == (42,)


def test_sqlite_callbacks_can_query_the_same_session_without_hanging():
    script = """
import sqlite3
from stochelo._native import RustSqliteSession
from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection

session = RustSqliteSession(":memory:")
conn = _RustSqliteDbapiConnection(session)
conn.execute("CREATE TABLE t (n INTEGER)")
conn.execute("CREATE TABLE log (v INTEGER)")
conn.cursor().executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (3,)])
conn.commit()

def subtotal(n):
    return conn.execute("SELECT sum(n) FROM t WHERE n <= ?", (n,)).fetchone()[0]

class Total:
    def __init__(self):
        self.value = 0
    def step(self, n):
        self.value += subtotal(n)
    def finalize(self):
        return conn.execute("SELECT ?", (self.value,)).fetchone()[0]

def record(n):
    conn.execute("INSERT INTO log VALUES (?)", (n,))
    assert conn.in_transaction
    return n

conn.create_function("subtotal", 1, subtotal)
conn.create_function("record", 1, record)
conn.create_aggregate("total_of_sums", 1, Total)
assert conn.execute("SELECT subtotal(n) FROM t").fetchall() == [(1,), (3,), (6,)]
assert session.exec_count("SELECT total_of_sums(n) FROM t", ()) == 10
assert conn.execute("SELECT record(n) FROM t").fetchall() == [(1,), (2,), (3,)]
assert conn.execute("SELECT sum(v) FROM log").fetchone() == (6,)
conn.rollback()
assert conn.execute("SELECT count(*) FROM log").fetchone() == (0,)

def fail():
    conn.execute("SELECT * FROM missing_table")

conn.create_function("fail_nested", 0, fail)
try:
    conn.execute("SELECT fail_nested()")
except sqlite3.OperationalError as exc:
    assert "user-defined function raised exception" in str(exc)
else:
    raise AssertionError("missing nested query error")
assert conn.execute("SELECT subtotal(2)").fetchone() == (3,)
conn.close()
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)


@pytest.mark.parametrize("op", ["open", "read", "read_file", "close", "drop", "independent"])
def test_shared_sqlite_operations_release_gil_for_active_authorizer(tmp_path, op):
    script = """
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import sqlite3
import sys
from stochelo._native import RustSqliteSession
from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection

def connect(uri):
    return _RustSqliteDbapiConnection(RustSqliteSession(uri))

op = sys.argv[1]
uri = "file:open_test?mode=memory&cache=shared"
other_uri = "file:open%5Ftest?cache=shared&mode=memory"
if op == "read_file":
    uri = sys.argv[2] + "?cache=shared"
    other_uri = sys.argv[2] + "?mode=rw&cache=shared"
elif op == "independent":
    other_uri = "file:other?mode=memory&cache=shared"
conn = connect(uri)
conn.execute("CREATE TABLE item (id INTEGER PRIMARY KEY)")
pending = [] if op == "open" else [connect(other_uri)]
entered = Event()
started = Event()
finished = Event()

def authorize(action, *args):
    if action == sqlite3.SQLITE_READ:
        entered.set()
        assert started.wait(5)
        if op == "independent":
            assert finished.wait(5)
    return sqlite3.SQLITE_OK

def use_other():
    assert entered.wait(5)
    started.set()
    other = pending.pop() if pending else connect(other_uri)
    if op == "drop":
        del other
        return
    try:
        if op == "independent":
            assert other.execute("SELECT 1").fetchone() == (1,)
            finished.set()
        elif op != "close":
            assert other.execute("SELECT COUNT(*) FROM item").fetchone() == (0,)
    finally:
        other.close()

conn.set_authorizer(authorize)
with ThreadPoolExecutor(max_workers=1) as pool:
    result = pool.submit(use_other)
    assert conn.execute("SELECT id FROM item").fetchall() == []
    result.result()
conn.close()
"""
    database = (tmp_path / "shared.db").as_uri()
    subprocess.run([sys.executable, "-c", script, op, database], check=True, timeout=15)


def test_sqlite_callback_connections_release_the_gil_and_reject_unsafe_reentry():
    script = """
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import sqlite3
from stochelo._native import RustSqliteSession
from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection

conn = _RustSqliteDbapiConnection(RustSqliteSession(":memory:"))
entered = Event()
waiting = Event()

def pause():
    entered.set()
    assert waiting.wait(5)
    return 42

def query():
    assert entered.wait(5)
    waiting.set()
    return conn.execute("SELECT 7").fetchone()

conn.create_function("pause", 0, pause)
with ThreadPoolExecutor(max_workers=1) as pool:
    result = pool.submit(query)
    assert conn.execute("SELECT pause()").fetchone() == (42,)
    assert result.result() == (7,)

blocked = []
def hook(*args):
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        blocked.append(True)
    return sqlite3.SQLITE_OK

conn.set_progress_handler(hook, 1)
assert conn.execute("SELECT 2").fetchone() == (2,)
conn.set_progress_handler(None, 0)
assert blocked
blocked.clear()
conn.set_authorizer(hook)
assert conn.execute("SELECT 3").fetchone() == (3,)
conn.set_authorizer(None)
assert blocked
assert conn.execute("SELECT 4").fetchone() == (4,)
conn.close()
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)


def test_sqlite_executemany_generator_can_read_earlier_rows_on_same_connection():
    script = """
from stochelo._native import RustSqliteSession
from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection

conn = _RustSqliteDbapiConnection(RustSqliteSession(":memory:"))
conn.execute("CREATE TABLE t (x INTEGER)")

def rows():
    for _ in range(3):
        yield {"x": conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]}

cur = conn.cursor()
cur.executemany("INSERT INTO t VALUES (%(x)s)", rows())
assert cur.rowcount == 3
assert conn.execute("SELECT x FROM t ORDER BY x").fetchall() == [(0,), (1,), (2,)]
conn.rollback()
assert conn.execute("SELECT * FROM t").fetchall() == []
conn.close()
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)


def test_sqlite_executemany_generator_failure_keeps_earlier_rows_rollbackable():
    def rows():
        yield (1,)
        raise ValueError("interrupted")

    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        with pytest.raises(ValueError) as exc:
            session.dbapi_executemany("INSERT INTO t VALUES (?)", rows())
        assert str(exc.value) == "interrupted"
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == [(1,)]
        session.rollback()
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == []


def test_pg_truncate_and_setval_parsers_unit():
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b";') == (["a", "b"], False, False)
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" CASCADE;') == (["a", "b"], False, True)
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" RESTRICT;') == (["a", "b"], False, False)
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" RESTART IDENTITY;') == (
        ["a", "b"],
        True,
        False,
    )
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" RESTART IDENTITY CASCADE;') == (
        ["a", "b"],
        True,
        True,
    )
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" RESTART IDENTITY RESTRICT;') == (
        ["a", "b"],
        True,
        False,
    )
    assert _parse_truncate_flush_sql('TRUNCATE "a", "b" CONTINUE IDENTITY CASCADE;') == (
        ["a", "b"],
        False,
        True,
    )
    assert _parse_truncate_flush_sql('TRUNCATE "a""b" RESTART IDENTITY;') == (
        ['a"b'],
        True,
        False,
    )
    assert _parse_truncate_flush_sql('TRUNCATE "a" IDENTITY;') is None
    assert _parse_truncate_flush_sql('TRUNCATE "public"."a" RESTART IDENTITY;') is None
    assert _parse_truncate_flush_sql('TRUNCATE "a" RESTART IDENTITY; SELECT 1;') is None

    assert _parse_simple_truncate_sql('TRUNCATE "a", "b";') == (["a", "b"], False)
    assert _parse_simple_truncate_sql('TRUNCATE "a", "b" RESTART IDENTITY;') is None

    assert _is_standalone_setval_sql(
        "SELECT setval(pg_get_serial_sequence('\"tbl\"','id'), 1, false);"
    )
    assert _is_standalone_setval_sql(
        'SELECT setval(pg_get_serial_sequence(\'"tbl"\',\'id\'), coalesce(max("id"), 1), max("id") IS NOT null) FROM "tbl";'
    )
    assert _is_standalone_setval_sql("SELECT setval('my_seq', 1, false)")
    assert not _is_standalone_setval_sql("SELECT setval('my_seq', 1, false); DROP TABLE x;")
    assert not _is_standalone_setval_sql("SELECT setval('my_seq', 1, false) -- comment")
    assert not _is_standalone_setval_sql("DELETE FROM \"tbl\";")
    assert not _is_standalone_setval_sql("SELECT 1;")


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
@pytest.mark.parametrize("prepare_threshold", [0, None])
def test_pg_smart_reset_sequences_flush_edge_cases(prepare_threshold):
    alias = f"w20_pg_reset_{prepare_threshold}"
    _register_alias(alias, _pg_settings_dict(options={"prepare_threshold": prepare_threshold}))
    conn = connections[alias]
    custom_tbl = "stochelo_w20_custom_start"
    trig_tbl = "stochelo_w20_trig_tbl"
    trig_log = "stochelo_w20_trig_log"
    manual_seq = "stochelo_w20_manual_seq"

    try:
        _drop_tables_pg(alias)
        _ensure_tables(alias)
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        tables = [m._meta.db_table for m in ALL_MODELS]

        # Warm prepared statements to ensure flush preserves them
        with conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "stochelo_w20_item" WHERE "label" = %s', ["warm"])
            assert cur.fetchall() == []
        stmts_before = session.cached_stmt_count
        if prepare_threshold is not None:
            assert stmts_before >= 1

        # 1. Insert -> flush(reset_sequences=True) -> next insert gets id=1
        i1 = W20Item.objects.using(alias).create(label="one")
        i2 = W20Item.objects.using(alias).create(label="two")
        assert (i1.id, i2.id) == (1, 2)

        epoch_before = session.ddl_epoch
        sql_list = conn.ops.sql_flush(
            no_style(), tables, reset_sequences=True, allow_cascade=False
        )
        conn.ops.execute_sql_flush(sql_list)
        assert W20Item.objects.using(alias).count() == 0
        assert session.ddl_epoch == epoch_before
        if prepare_threshold is not None:
            assert session.cached_stmt_count >= stmts_before
        i3 = W20Item.objects.using(alias).create(label="after-flush")
        assert i3.id == 1

        # 2. Insert -> delete (table is EMPTY, sequence STILL advanced!) -> flush -> id=1
        i4 = W20Item.objects.using(alias).create(label="deleted-row")
        assert i4.id == 2
        W20Item.objects.using(alias).all().delete()
        assert W20Item.objects.using(alias).count() == 0
        conn.ops.execute_sql_flush(sql_list)
        assert session.ddl_epoch == epoch_before
        i5 = W20Item.objects.using(alias).create(label="after-delete-flush")
        assert i5.id == 1

        # Clean up via flush and verify 3. Insert -> rollback (table EMPTY, sequence advanced!) -> flush -> id=1
        conn.ops.execute_sql_flush(sql_list)
        assert W20Item.objects.using(alias).count() == 0
        try:
            with transaction.atomic(using=alias):
                W20Item.objects.using(alias).create(label="rolled-back")
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        assert W20Item.objects.using(alias).count() == 0
        conn.ops.execute_sql_flush(sql_list)
        i6 = W20Item.objects.using(alias).create(label="after-rollback-flush")
        assert i6.id == 1

        # 4. Explicit setval(..., 50, false) where is_called=false AND last_value != start_value
        conn.ops.execute_sql_flush(sql_list)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT setval(pg_get_serial_sequence('\"stochelo_w20_item\"', 'id'), 50, false)"
            )
        conn.ops.execute_sql_flush(sql_list)
        i7 = W20Item.objects.using(alias).create(label="after-uncalled-setval")
        assert i7.id == 1

        # 5. Clean no-op flush (empty tables + untouched sequences)
        conn.ops.execute_sql_flush(sql_list)
        _, _, table_seqs = conn.ops._get_delete_safe_flush_meta(session)
        item_seqs = list(table_seqs[W20Item._meta.db_table])
        nonempty_flags, adv_flags = session.check_flush_state(tables, item_seqs)
        assert nonempty_flags == [False, False, False]
        assert adv_flags == [False]
        assert session.check_advanced_sequences(item_seqs) == [False]
        conn.ops.execute_sql_flush(sql_list)
        assert W20Item.objects.using(alias).create(label="after-noop").id == 1

        # 6. FK CASCADE reset_sequences=True and non-CASCADE external FK NotSupportedError
        conn.ops.execute_sql_flush(sql_list)
        p = W20Parent.objects.using(alias).create(name="p1")
        c = W20Child.objects.using(alias).create(parent=p, code="c1")
        assert (p.id, c.id) == (1, 1)
        with pytest.raises(NotSupportedError):
            conn.ops.execute_sql_flush([f'TRUNCATE "{W20Parent._meta.db_table}" RESTART IDENTITY;'])
        assert W20Parent.objects.using(alias).count() == 1
        conn.ops.execute_sql_flush(
            [f'TRUNCATE "{W20Parent._meta.db_table}" RESTART IDENTITY CASCADE;']
        )
        assert W20Parent.objects.using(alias).count() == 0
        assert W20Child.objects.using(alias).count() == 0
        p2 = W20Parent.objects.using(alias).create(name="p2")
        c2 = W20Child.objects.using(alias).create(parent=p2, code="c2")
        assert (p2.id, c2.id) == (1, 1)

        # 7. Custom START WITH (positive + negative descending) & GENERATED ALWAYS AS IDENTITY
        with conn.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{custom_tbl}" CASCADE')
            cur.execute(
                f"""
                CREATE TABLE "{custom_tbl}" (
                    id integer GENERATED ALWAYS AS IDENTITY (START WITH 100 INCREMENT BY 5) PRIMARY KEY,
                    neg integer GENERATED BY DEFAULT AS IDENTITY (START WITH -10 INCREMENT BY -1 MINVALUE -1000 MAXVALUE -1),
                    val text
                )
                """
            )
            cur.execute(f'INSERT INTO "{custom_tbl}" (val) VALUES (%s) RETURNING id, neg', ["a"])
            assert cur.fetchone() == (100, -10)
            cur.execute(f'INSERT INTO "{custom_tbl}" (val) VALUES (%s) RETURNING id, neg', ["b"])
            assert cur.fetchone() == (105, -11)
            cur.execute(f'DELETE FROM "{custom_tbl}"')

        conn.ops.execute_sql_flush([f'TRUNCATE "{custom_tbl}" RESTART IDENTITY;'])
        with conn.cursor() as cur:
            cur.execute(f'INSERT INTO "{custom_tbl}" (val) VALUES (%s) RETURNING id, neg', ["c"])
            assert cur.fetchone() == (100, -10)

        # Verify ALTER SEQUENCE ... START WITH bumps ddl_epoch and updates metadata
        epoch_custom = session.ddl_epoch
        with conn.cursor() as cur:
            cur.execute(f'ALTER SEQUENCE "{custom_tbl}_id_seq" RESTART')
        assert session.ddl_epoch == epoch_custom
        with conn.cursor() as cur:
            cur.execute(f'ALTER SEQUENCE "{custom_tbl}_id_seq" START WITH 250')
        assert session.ddl_epoch > epoch_custom
        conn.ops.execute_sql_flush([f'TRUNCATE "{custom_tbl}" RESTART IDENTITY;'])
        with conn.cursor() as cur:
            cur.execute(f'INSERT INTO "{custom_tbl}" (val) VALUES (%s) RETURNING id, neg', ["d"])
            assert cur.fetchone() == (250, -10)

        # 8. Standalone trailing SELECT setval(...) alongside TRUNCATE ... RESTART IDENTITY
        with conn.cursor() as cur:
            cur.execute(f'DROP SEQUENCE IF EXISTS "{manual_seq}"')
            cur.execute(f'CREATE SEQUENCE "{manual_seq}" START WITH 1')
            cur.execute(f"SELECT nextval('{manual_seq}')")
            assert cur.fetchone()[0] == 1
            cur.execute(f"SELECT nextval('{manual_seq}')")
            assert cur.fetchone()[0] == 2
        W20Item.objects.using(alias).create(label="with-manual-seq")
        conn.ops.execute_sql_flush(
            [
                f'TRUNCATE "{W20Item._meta.db_table}" RESTART IDENTITY;',
                f"SELECT setval('{manual_seq}', 1, false);",
            ]
        )
        assert W20Item.objects.using(alias).create(label="reset-both").id == 1
        with conn.cursor() as cur:
            cur.execute(f"SELECT nextval('{manual_seq}')")
            assert cur.fetchone()[0] == 1

        # 9. Non-delete-safe table (triggers) falls back to stock TRUNCATE ... RESTART IDENTITY
        with conn.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{trig_tbl}", "{trig_log}" CASCADE')
            cur.execute(f'CREATE TABLE "{trig_log}" (event text NOT NULL)')
            cur.execute(f'CREATE TABLE "{trig_tbl}" (id serial PRIMARY KEY, val text)')
            cur.execute(
                f"""
                CREATE OR REPLACE FUNCTION stochelo_w20_log_trig()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO "{trig_log}" (event) VALUES (TG_OP);
                    RETURN NULL;
                END;
                $$
                """
            )
            cur.execute(
                f"""
                CREATE TRIGGER w20_on_truncate
                AFTER TRUNCATE ON "{trig_tbl}"
                FOR EACH STATEMENT
                EXECUTE FUNCTION stochelo_w20_log_trig()
                """
            )
            cur.execute(f'INSERT INTO "{trig_tbl}" (val) VALUES (%s) RETURNING id', ["r1"])
            assert cur.fetchone() == (1,)

        conn.ops.execute_sql_flush([f'TRUNCATE "{trig_tbl}" RESTART IDENTITY;'])
        with conn.cursor() as cur:
            cur.execute(f'SELECT event FROM "{trig_log}"')
            assert cur.fetchall() == [("TRUNCATE",)]
            cur.execute(f'INSERT INTO "{trig_tbl}" (val) VALUES (%s) RETURNING id', ["r2"])
            assert cur.fetchone() == (1,)

        # 10. Debug/logged mode falls back to TRUNCATE ... RESTART IDENTITY
        W20Item.objects.using(alias).create(label="dbg")
        with CaptureQueriesContext(conn) as ctx:
            conn.ops.execute_sql_flush(
                [f'TRUNCATE "{W20Item._meta.db_table}" RESTART IDENTITY;']
            )
        assert any("TRUNCATE" in q["sql"] and "RESTART IDENTITY" in q["sql"] for q in ctx.captured_queries)
        assert W20Item.objects.using(alias).create(label="after-dbg").id == 1

        # 11. Direct ALTER SEQUENCE ... RESTART inside tx does not bump ddl_epoch on rollback
        epoch_tx = session.ddl_epoch
        with transaction.atomic(using=alias):
            with conn.cursor() as cur:
                cur.execute(f'ALTER SEQUENCE "{W20Item._meta.db_table}_id_seq" RESTART')
                cur.execute("SELECT 1")
        assert session.ddl_epoch == epoch_tx
    finally:
        with conn.cursor() as cur:
            cur.execute(
                f'DROP TABLE IF EXISTS "{custom_tbl}", "{trig_tbl}", "{trig_log}" CASCADE'
            )
            cur.execute(f'DROP SEQUENCE IF EXISTS "{manual_seq}"')
            cur.execute("DROP FUNCTION IF EXISTS stochelo_w20_log_trig()")
        _drop_tables_pg(alias)
        _unregister_alias(alias)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_200_table_reset_sequences_flush_benchmark():
    alias = "w20_pg_bench_200"
    _register_alias(alias, _pg_settings_dict())
    conn = connections[alias]
    num_tables = 200
    tables = [f"stochelo_w20_b200_{i:03d}" for i in range(num_tables)]

    try:
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        with conn.cursor() as cur:
            cur.execute(
                "DROP TABLE IF EXISTS " + ", ".join(f'"{t}"' for t in tables) + " CASCADE"
            )
            for i, tbl in enumerate(tables):
                if i == 0:
                    cur.execute(f'CREATE TABLE "{tbl}" (id bigserial PRIMARY KEY, name text)')
                else:
                    prev = tables[i - 1] if i % 10 != 0 else tables[0]
                    cur.execute(
                        f'CREATE TABLE "{tbl}" ('
                        f"id bigserial PRIMARY KEY, "
                        f'parent_id bigint REFERENCES "{prev}"(id) DEFERRABLE INITIALLY DEFERRED, '
                        f"name text)"
                    )

        sql_list = conn.ops.sql_flush(
            no_style(), tables, reset_sequences=True, allow_cascade=True
        )

        def _seed_five() -> None:
            with conn.cursor() as cur:
                cur.execute(
                    f'INSERT INTO "{tables[0]}" (name) VALUES (%s) RETURNING id', ["root"]
                )
                root_id = cur.fetchone()[0]
                for j in range(1, 5):
                    cur.execute(
                        f'INSERT INTO "{tables[j]}" (parent_id, name) VALUES (%s, %s)',
                        [root_id, f"child-{j}"],
                    )
                # Also advance table 5 sequence via insert + delete (empty table, advanced seq)
                cur.execute(
                    f'INSERT INTO "{tables[5]}" (parent_id, name) VALUES (%s, %s)',
                    [root_id, "ephemeral"],
                )
                cur.execute(f'DELETE FROM "{tables[5]}"')

        # Warm up both paths once
        _seed_five()
        session.exec_sql_flush_batch(list(sql_list))
        _seed_five()
        conn.ops.execute_sql_flush(sql_list)

        # Verify correctness of smart flush on all 6 touched tables
        with conn.cursor() as cur:
            for j in range(6):
                cur.execute(f'SELECT count(*) FROM "{tables[j]}"')
                assert cur.fetchone()[0] == 0
            cur.execute(f'INSERT INTO "{tables[0]}" (name) VALUES (%s) RETURNING id', ["v0"])
            rid = cur.fetchone()[0]
            assert rid == 1
            for j in range(1, 6):
                cur.execute(
                    f'INSERT INTO "{tables[j]}" (parent_id, name) VALUES (%s, %s) RETURNING id',
                    [rid, f"v{j}"],
                )
                assert cur.fetchone()[0] == 1
        conn.ops.execute_sql_flush(sql_list)

        # Benchmark baseline (full 200-table TRUNCATE ... RESTART IDENTITY CASCADE)
        iterations = 5
        stock_times: list[float] = []
        for _ in range(iterations):
            _seed_five()
            t0 = time.perf_counter()
            session.exec_sql_flush_batch(list(sql_list))
            stock_times.append((time.perf_counter() - t0) * 1000.0)

        # Benchmark smart flush (selective DELETE + ALTER SEQUENCE RESTART)
        epoch_before = session.ddl_epoch
        stmts_before = session.cached_stmt_count
        smart_times: list[float] = []
        for _ in range(iterations):
            _seed_five()
            t0 = time.perf_counter()
            conn.ops.execute_sql_flush(sql_list)
            smart_times.append((time.perf_counter() - t0) * 1000.0)
        assert session.ddl_epoch == epoch_before
        assert session.cached_stmt_count >= stmts_before

        # Benchmark clean no-op flush
        noop_times: list[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            conn.ops.execute_sql_flush(sql_list)
            noop_times.append((time.perf_counter() - t0) * 1000.0)

        stock_med = sorted(stock_times)[iterations // 2]
        smart_med = sorted(smart_times)[iterations // 2]
        noop_med = sorted(noop_times)[iterations // 2]
        speedup = stock_med / smart_med if smart_med > 0 else float("inf")
        noop_speedup = stock_med / noop_med if noop_med > 0 else float("inf")
        print(
            f"\n[PG 200-table reset_sequences=True flush] "
            f"truncate={stock_med:.2f}ms smart={smart_med:.2f}ms ({speedup:.1f}x) "
            f"noop={noop_med:.2f}ms ({noop_speedup:.1f}x)"
        )
        assert smart_med < stock_med
        assert noop_med < stock_med
    finally:
        with conn.cursor() as cur:
            cur.execute(
                "DROP TABLE IF EXISTS " + ", ".join(f'"{t}"' for t in tables) + " CASCADE"
            )
        _unregister_alias(alias)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT/*trace*/ INTO t VALUES (2)",
        "/* trace */ DELETE/*tag*/FROM t",
        "UPDATE--tag\n t SET x = 2",
        'UPDATE"t" SET x = 2',
        "REPLACE/*tag*/INTO t VALUES (2)",
    ],
)
def test_sqlite_write_keyword_boundaries_preserve_rollback(tmp_path, sql):
    path = str(tmp_path / "writes.sqlite3")
    with closing(RustSqliteSession(path)) as session, closing(sqlite3.connect(path)) as reader:
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        session.dbapi_execute("INSERT INTO t VALUES (1)", None)
        session.commit()
        _, _, count, _ = session.dbapi_execute(sql, None)
        assert session.in_transaction
        assert count == 1
        assert session.dbapi_execute("SELECT x FROM t", None)[0] != [(1,)]
        session.rollback()
        assert reader.execute("SELECT x FROM t").fetchall() == [(1,)]


@pytest.mark.parametrize("method", ["execute", "executemany", "generator"])
@pytest.mark.parametrize(
    "markers, params",
    [
        (":x, :x", (7,)),
        ("$x, @y", [7, 8]),
        ("?1, :x", range(2)),
        ("?1, ?2", (7, 8)),
        (":x, @y", {"x": 7, "y": 8}),
        (":x, :y", (7,)),
    ],
)
def test_sqlite_named_sequence_bindings(method, markers, params):
    from stochelo.backends.sqlite3.base import _RustSqliteDbapiConnection

    def run(conn, action):
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (x, y)")
        sql = f"INSERT INTO t VALUES ({markers})"
        error = None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter(action, DeprecationWarning)
            try:
                if method == "execute":
                    cur.execute(sql, params)
                else:
                    rows = [params, params]
                    cur.executemany(sql, iter(rows) if method == "generator" else rows)
            except (sqlite3.ProgrammingError, DeprecationWarning) as exc:
                error = type(exc), str(exc)
        rows = conn.execute("SELECT x, y FROM t ORDER BY rowid").fetchall()
        return error, [(w.category, str(w.message)) for w in caught], rows, conn.in_transaction

    for action in ("always", "error"):
        with (
            closing(sqlite3.connect(":memory:")) as stock,
            closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
        ):
            assert run(native, action) == run(stock, action)


@pytest.mark.parametrize(
    "operation, sql, params, error",
    [
        ("execute", "SELECT * FROM missing", (), sqlite3.OperationalError),
        ("execute", "SELECT ?, ?", (1,), sqlite3.ProgrammingError),
        ("execute", "INSERT INTO t VALUES (?)", (1,), sqlite3.IntegrityError),
        ("executemany", "INSERT INTO t VALUES (?)", [(4,), (1,)], sqlite3.IntegrityError),
        ("executemany", "SELECT ?", [(1,)], sqlite3.ProgrammingError),
    ],
)
def test_sqlite_failed_execution_clears_previous_results(operation, sql, params, error):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        cur.execute("INSERT INTO t VALUES (1), (2), (3)")
        conn.commit()
        cur.execute("SELECT id FROM t ORDER BY id")
        assert cur.fetchone() == (1,)
        with pytest.raises(error):
            getattr(cur, operation)(sql, params)
        assert cur.description is None
        assert cur.rowcount == -1
        assert cur.fetchone() is None
        assert cur.fetchmany(2) == []
        assert cur.fetchall() == []
        assert cur.lastrowid == 3
        conn.rollback()
        cur.execute("SELECT COUNT(*) FROM t")
        assert cur.fetchall() == [(3,)]


@pytest.mark.parametrize("stock_reader", [True, False])
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("fallback", [True, False])
def test_mixed_sqlite_aliases_respect_read_locks(tmp_path, monkeypatch, stock_reader, explicit, fallback):
    from django.db import OperationalError

    if fallback:
        monkeypatch.setattr("stochelo.backends.sqlite3.base._SHARED_SQLITE", False)
        monkeypatch.setattr("stochelo.wire._SHARED_SQLITE", False)

    path = tmp_path / "two aliases.sqlite3"
    stock, unified = "w20_lock_std", "w20_lock_uni"
    reader, writer = (stock, unified) if stock_reader else (unified, stock)
    for alias, engine, name in (
        (stock, "django.db.backends.sqlite3", path.as_uri() if explicit else str(path)),
        (unified, "stochelo.backends.sqlite3", path),
    ):
        _register_alias(alias, {"ENGINE": engine, "NAME": name, "OPTIONS": {"timeout": 0.01}})
    try:
        with connections[writer].schema_editor() as editor:
            editor.create_model(W20Item)
        rows = W20Item.objects.using(writer)
        rows.bulk_create([W20Item(label="one"), W20Item(label="two")])
        with connections[reader].cursor() as cursor:
            if explicit:
                cursor.execute("BEGIN")
            cursor.execute("SELECT label FROM stochelo_w20_item ORDER BY id")
            if explicit:
                cursor.fetchall()
            try:
                with stochelo.patch_django(), stochelo.direct_driver():
                    with pytest.raises(OperationalError, match="database is locked"):
                        rows.update(label="blocked")
            finally:
                if explicit:
                    cursor.execute("ROLLBACK")
        if fallback or not stochelo._SHARED_SQLITE:
            assert isinstance(connections[unified].connection, sqlite3.Connection)
        else:
            assert isinstance(connections[unified].connection, _RustSqliteDbapiConnection)
        assert list(rows.values_list("label", flat=True)) == ["one", "two"]
        assert rows.update(label="after") == 2
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(reader)
        _unregister_alias(writer)


def test_sqlite_session_with_extension_loading_disabled():
    script = """
import sqlite3
import sys
from contextlib import closing

def reject_extension(event, args):
    if event == "sqlite3.load_extension":
        raise PermissionError("extensions disabled")

sys.addaudithook(reject_extension)
import stochelo
from stochelo._native import RustSqliteSession

assert not stochelo._SHARED_SQLITE
with closing(RustSqliteSession(":memory:")) as session:
    assert session.dbapi_execute("SELECT 6 * 7", ())[0] == [(42,)]
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_sqlite_mixed_fetches_preserve_interleaved_results():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        sql = "SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4"
        a, b, c = (conn.execute(sql) for _ in range(3))
        assert a.fetchone() == (1,)
        block = b.fetchmany(1)
        assert next(c) == (1,)
        assert b.fetchone() == (2,)
        assert block == [(1,)]
        assert a.fetchmany(2) == [(2,), (3,)]
        c.close()
        assert next(b) == (3,)
        assert a.fetchall() == [(4,)]
        assert b.fetchall() == [(4,)]
        assert a.fetchone() is None
        assert b.fetchone() is None


@pytest.mark.parametrize("method", ["fetchone", "fetchmany", "fetchall"])
def test_sqlite_fetch_wraps_delayed_errors(tmp_path, method):
    from django.db import OperationalError

    alias = "w20_fetch_error"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(tmp_path / "step.db")})
    try:
        conn = connections[alias]
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 UNION ALL SELECT abs(-9223372036854775808)")
            with pytest.raises(OperationalError, match="integer overflow") as exc:
                getattr(cursor, method)()
            assert isinstance(exc.value.__cause__, sqlite3.OperationalError)
            assert cursor.fetchall() == []
            cursor.execute("SELECT 7")
            assert cursor.fetchone() == (7,)
    finally:
        _unregister_alias(alias)


def test_sqlite_fetch_honors_custom_error_wrappers(tmp_path, monkeypatch):
    from django.db.utils import DatabaseErrorWrapper

    calls = []

    class RecordingErrors(DatabaseErrorWrapper):
        def __call__(self, func):
            calls.append(func.__name__)
            return super().__call__(func)

    alias = "w20_fetch_decorator"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(tmp_path / "hooks.db")})
    try:
        conn = connections[alias]
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3")
            monkeypatch.setattr(conn, "wrap_database_errors", RecordingErrors(conn))
            assert cursor.fetchone() == (1,)
            assert cursor.fetchmany(size=1) == [(2,)]
            assert cursor.fetchall() == [(3,)]
            assert calls == ["fetchone", "fetchmany", "fetchall"]
    finally:
        _unregister_alias(alias)


def test_sqlite_cursor_inherits_the_row_factory_when_created():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        old = conn.cursor()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        conn.row_factory = None
        assert old.row_factory is None
        assert cur.row_factory is sqlite3.Row
        assert conn.cursor().row_factory is None
        cur.execute('SELECT 1 AS ID, 2 AS "na""mé", 3 AS ID, NULL AS ""')
        row = cur.fetchone()
        assert type(row) is sqlite3.Row
        assert row.keys() == ["ID", 'na"mé', "ID", ""]
        assert row["id"] == 1
        assert tuple(row) == (1, 2, 3, None)
        cur.execute("SELECT 4 AS next_column")
        assert cur.fetchone()["next_column"] == 4


@pytest.mark.parametrize("fetch", ["one", "many", "all", "iter"])
def test_sqlite_row_factory_sees_converted_rows_and_live_counts(fetch):
    def read(conn):
        events = []

        def factory(cursor, row):
            events.append((cursor is cur, cursor.rowcount, row))
            return None if len(events) == 1 else row[0]

        conn.text_factory = bytes
        conn.execute("CREATE TABLE words (word TEXT)")
        cur = conn.execute("INSERT INTO words VALUES ('one'), ('two') RETURNING word")
        cur.row_factory = factory
        if fetch == "one":
            result = [cur.fetchone(), cur.fetchone()]
        elif fetch == "many":
            result = cur.fetchmany(2)
        elif fetch == "all":
            result = cur.fetchall()
        else:
            result = list(cur)
        return result, events, cur.rowcount

    with (
        closing(sqlite3.connect(":memory:")) as stock,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
    ):
        assert read(native) == read(stock)


def test_sqlite_failed_row_factory_consumes_only_the_current_row():
    def fail(cursor, row):
        raise ValueError(row[0])

    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.row_factory = fail
        cur = conn.execute("SELECT 1 UNION ALL SELECT 2")
        with pytest.raises(ValueError, match="1"):
            cur.fetchall()
        cur.row_factory = None
        assert cur.fetchall() == [(2,)]


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
@pytest.mark.parametrize("reopen", [False, True])
def test_sqlite_orm_honors_connection_row_factories(tmp_path, engine, reopen):
    from django.db.backends.signals import connection_created

    alias = "w20_factory_results"
    _register_alias(alias, {"ENGINE": engine, "NAME": tmp_path / "factory.db"})
    conn = connections[alias]

    def configure(connection, **kwargs):
        if connection.alias == alias:
            connection.connection.row_factory = sqlite3.Row

    def uppercase(cursor, row):
        return tuple(value.upper() if isinstance(value, str) else value for value in row)

    try:
        with conn.schema_editor() as editor:
            editor.create_model(W20Item)
        if reopen:
            conn.close()
            connection_created.connect(configure)
        else:
            configure(conn)
        with stochelo.patch_django(), stochelo.direct_driver():
            items = W20Item.objects.using(alias)
            stochelo.reset_telemetry()
            created = items.bulk_create([W20Item(label="one"), W20Item(label="two")])
            assert [item.pk for item in created] == [1, 2]
            reason = "connection_created_hook" if reopen else "sqlite_row_factory"
            assert stochelo.get_telemetry().fallback_reasons == {reason: 1}
            stochelo.reset_telemetry()
            assert [item.label for item in items] == ["one", "two"]
            assert stochelo.get_telemetry().fallback_reasons == {"sqlite_row_factory": 1}
            conn.connection.row_factory = uppercase
            assert items.get(pk=1).label == "ONE"
            assert list(items.values_list("label", flat=True)) == ["ONE", "TWO"]
            conn.connection.row_factory = None
            assert list(items.values_list("label", flat=True)) == ["one", "two"]
    finally:
        connection_created.disconnect(configure)
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize(
    ("options", "reason"),
    [({}, "connection_created_hook"), ({"factory": sqlite3.Connection}, "sqlite_connection_factory")],
)
@pytest.mark.parametrize("combined", [False, True])
def test_sqlite_connection_hook_only_defers_the_first_read(tmp_path, options, reason, combined):
    from django.db.backends.signals import connection_created

    alias = "w20_hook"
    _register_alias(
        alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": tmp_path / "hook.db", "OPTIONS": options},
    )
    conn = connections[alias]
    opened = []

    def observe(connection, **kwargs):
        opened.append(connection.alias)

    try:
        with conn.schema_editor() as editor:
            editor.create_model(W20Item)
        W20Item.objects.using(alias).create(label="one")
        conn.close()
        connection_created.connect(observe)
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            items = W20Item.objects.using(alias).order_by()
            query = items.union(items) if combined else items
            assert not opened
            assert query.exists()
            assert items.exists()
            assert opened == [alias]
            stats = stochelo.get_telemetry()
            assert stats.fallback_reasons == {reason: 1}
            assert stats.native_executions == 1
    finally:
        connection_created.disconnect(observe)
        _unregister_alias(alias)


def test_sqlite_empty_statement_resets_results_without_updating_lastrowid():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO t VALUES (1)")
        cur = conn.cursor()
        cur.execute(" -- comment")
        assert cur.lastrowid is None
        cur.execute("SELECT id FROM t")
        assert cur.lastrowid == 1
        conn.execute("INSERT INTO t VALUES (2)")
        cur.execute(" ; /* comment */ ;")
        assert cur.description is None
        assert cur.rowcount == -1
        assert cur.lastrowid == 1
        assert cur.fetchall() == []
        with pytest.raises(sqlite3.ProgrammingError):
            cur.execute("", (1,))
        cur.execute("; INSERT INTO t VALUES (3)")
        assert cur.lastrowid == 3


def test_sqlite_closed_connection_invalidates_buffered_cursors():
    conn = _RustSqliteDbapiConnection(RustSqliteSession(":memory:"))
    cur = conn.execute("SELECT 1 UNION ALL SELECT 2")
    assert cur.fetchone() == (1,)
    conn.close()
    for operation in (
        cur.fetchone,
        cur.fetchmany,
        cur.fetchall,
        lambda: next(cur),
        lambda: cur.execute("SELECT 3"),
        cur.close,
        conn.cursor,
        conn.commit,
        conn.rollback,
        lambda: conn.in_transaction,
    ):
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            operation()
    conn.close()


def test_sqlite_fetch_batches_do_not_share_the_lookahead_row():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.execute(
            "WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n + 1 FROM seq WHERE n < 12) "
            "SELECT n FROM seq"
        )
        first = cur.fetchmany(4)
        assert first == [(1,), (2,), (3,), (4,)]
        first.clear()
        assert cur.fetchone() == (5,)
        second = cur.fetchmany(3)
        assert cur.fetchall() == [(9,), (10,), (11,), (12,)]
        assert second == [(6,), (7,), (8,)]
        assert cur.fetchall() == []


@pytest.mark.parametrize("size", [0, -1, 2, None, 1.5, 2**65, 2**65 + 3])
@pytest.mark.parametrize("default", [False, True])
def test_sqlite_fetch_size_preserves_remaining_rows(size, default):
    def read(conn):
        cur = conn.execute("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3")
        try:
            if default:
                cur.arraysize = 2
                cur.arraysize = size
                value = cur.fetchmany()
            else:
                value = cur.fetchmany(size)
        except (ValueError, TypeError, OverflowError) as exc:
            value = type(exc)
        return value, cur.arraysize, cur.fetchmany(), cur.fetchall()

    with (
        closing(sqlite3.connect(":memory:")) as stock,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
    ):
        assert read(native) == read(stock)


@pytest.mark.parametrize("generator", [False, True])
@pytest.mark.parametrize(
    "sql, rows",
    [
        ("INSERT INTO t VALUES (?) RETURNING x", [(3,)]),
        ("INSERT INTO t VALUES (?) RETURNING x", [(3,), (4,)]),
        ("UPDATE t SET x=x+:n RETURNING x", [{"n": 2}]),
        ("DELETE FROM t WHERE x=? RETURNING x", [(8,), (2,)]),
        ("DELETE FROM t WHERE x=? RETURNING x", [(8,), (9,)]),
        ("UPDATE t SET x=x+1 RETURNING x", [(), ()]),
        ("INSERT INTO t VALUES (?) RETURNING x", []),
        ("INSERT INTO t VALUES (?) RETURNING x", [(3,), ()]),
        ("INSERT INTO t VALUES (:x) RETURNING x", [{"x": 3}, {}]),
        ("INSERT INTO t VALUES (?) RETURNING x", [(3,), (object(),)]),
        ("INSERT INTO t VALUES (4) RETURNING x", [()] * 5),
        ("WITH c AS (SELECT 1) DELETE FROM t WHERE x=? RETURNING x", []),
    ],
)
def test_sqlite_executemany_returning_matches_sqlite3(sql, rows, generator):
    def write(conn):
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (x INTEGER)")
        cur.execute("INSERT INTO t VALUES (1), (2)")
        conn.commit()
        error = None
        try:
            cur.executemany(sql, iter(rows) if generator else rows)
        except sqlite3.Error as exc:
            error = type(exc), str(exc)
        result = cur.description, cur.rowcount, cur.fetchone(), cur.fetchall(), cur.rowcount, cur.lastrowid
        stored = conn.execute("SELECT x FROM t ORDER BY x").fetchall()
        conn.rollback()
        assert conn.execute("SELECT x FROM t ORDER BY x").fetchall() == [(1,), (2,)]
        return error, result, stored

    with (
        closing(sqlite3.connect(":memory:")) as stock,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
    ):
        assert write(native) == write(stock)


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("INSERT INTO t VALUES (?)", 1),
        ("UPDATE t SET x=? WHERE 0", 0),
        ("INSERT INTO t VALUES (?) RETURNING x", 0),
    ],
)
@pytest.mark.parametrize("stop", ["commit", "error", "done"])
def test_sqlite_batch_generator_sees_progress(sql, expected, stop):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.execute("CREATE TABLE t (x INTEGER)")
        returning = "RETURNING" in sql

        def rows():
            yield (1,)
            assert cur.rowcount == expected
            assert bool(cur.description) == returning
            if stop == "commit":
                if returning:
                    with pytest.raises(sqlite3.OperationalError, match="statements in progress"):
                        conn.commit()
                else:
                    conn.commit()
            if stop == "error":
                raise ValueError("empty input")
            yield (2,)

        if returning or stop == "error":
            with pytest.raises(ValueError if stop == "error" else sqlite3.InterfaceError):
                cur.executemany(sql, rows())
            assert cur.rowcount == -1
            assert bool(cur.description) == returning
            assert cur.fetchall() == []
        else:
            cur.executemany(sql, rows())
            assert cur.rowcount == 2 * expected
        conn.rollback()
        saved = [(1,), (2,)] if stop == "commit" and expected else []
        assert conn.execute("SELECT x FROM t").fetchall() == saved


@pytest.mark.parametrize("generator", [False, True])
def test_sqlite_batch_returning_waits_for_final_fetch(tmp_path, generator):
    path = str(tmp_path / "batch.sqlite3")
    with (
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as writer,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as reader,
    ):
        writer.isolation_level = None
        writer.execute("CREATE TABLE t (x INTEGER)")
        cur = writer.cursor()
        params = [(3,)]
        cur.executemany("INSERT INTO t VALUES (?) RETURNING x", iter(params) if generator else params)
        assert cur.lastrowid is None
        assert reader.execute("SELECT x FROM t").fetchall() == []
        assert cur.fetchall() == [(3,)]
        assert cur.rowcount == 1
        assert reader.execute("SELECT x FROM t").fetchall() == [(3,)]


@pytest.mark.parametrize(
    "query",
    [
        "SELECT observe(1) UNION ALL SELECT observe(2) UNION ALL SELECT observe(3)",
        "WITH data(x) AS (VALUES (1), (2), (3)) SELECT observe(x) FROM data",
        "; -- leading statement\nVALUES (observe(1)), (observe(2)), (observe(3))",
        "\ufeffSELECT observe(1) UNION ALL SELECT observe(2) UNION ALL SELECT observe(3)",
    ],
)
def test_sqlite_read_cursor_evaluates_one_row_ahead(query):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        calls = []

        def observe(x):
            calls.append(x)
            return x

        conn.create_function("observe", 1, observe)
        cur = conn.execute(query)
        assert calls == [1]
        assert cur.fetchmany(1) == [(1,)]
        assert calls == [1, 2]
        with pytest.raises(sqlite3.OperationalError) as exc:
            conn.create_function("observe", 1, str)
        assert str(exc.value) == "Error creating function"
        cur.close()
        assert calls == [1, 2]
        conn.create_function("observe", 1, str)
        assert conn.execute(query).fetchall() == [("1",), ("2",), ("3",)]


@pytest.mark.parametrize("fetch", ["fetchone", "fetchmany", "fetchall"])
def test_sqlite_read_cursor_reports_errors_during_fetch(fetch):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.execute("SELECT 1 UNION ALL SELECT abs(-9223372036854775808)")
        with pytest.raises(sqlite3.OperationalError, match="integer overflow"):
            getattr(cur, fetch)()
        assert cur.fetchall() == []
        assert cur.execute("SELECT 7").fetchone() == (7,)


@pytest.mark.parametrize("query", ["SELECT x FROM t", "PRAGMA table_info(t)"])
@pytest.mark.parametrize("finish", ["fetch", "close", "reuse", "discard"])
def test_sqlite_read_cursor_holds_lock_until_finished(tmp_path, query, finish):
    path = str(tmp_path / "active-read.sqlite3")
    with (
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as reader,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path, timeout_ms=0))) as writer,
    ):
        writer.isolation_level = None
        writer.execute("CREATE TABLE t (x INTEGER)")
        writer.execute("INSERT INTO t VALUES (1)")
        cur = reader.execute(query)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            writer.execute("INSERT INTO t VALUES (2)")
        if finish == "fetch":
            assert len(cur.fetchall()) == 1
        elif finish == "close":
            cur.close()
        elif finish == "reuse":
            assert cur.execute("SELECT 7").fetchone() == (7,)
        else:
            del cur
            gc.collect()
        writer.execute("INSERT INTO t VALUES (2)")
        assert reader.execute("SELECT x FROM t ORDER BY x").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("finish", ["fetchone", "fetchall", "close", "execute", "discard"])
def test_sqlite_autocommit_waits_for_unread_returning_rows(tmp_path, finish):
    path = str(tmp_path / "autocommit.sqlite3")
    with (
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as conn,
        closing(sqlite3.connect(path)) as reader,
    ):
        conn.isolation_level = None
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        cur = conn.execute("INSERT INTO t VALUES (1), (2) RETURNING id")
        assert cur.fetchone() == (1,)
        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM t").fetchone() == (2,)
        assert reader.execute("SELECT count(*) FROM t").fetchone() == (0,)
        if finish == "fetchone":
            assert cur.fetchone() == (2,)
            assert cur.rowcount == 2
        elif finish == "fetchall":
            assert cur.fetchall() == [(2,)]
        elif finish == "close":
            cur.close()
        elif finish == "execute":
            assert cur.execute("SELECT 1").fetchone() == (1,)
        else:
            del cur
            gc.collect()
        assert reader.execute("SELECT count(*) FROM t").fetchone() == (2,)


@pytest.mark.parametrize("command", ["commit", "COMMIT", "RELEASE s", "SAVEPOINT nested"])
def test_sqlite_transaction_control_with_two_open_returning_cursors(command):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("SAVEPOINT s")
        sql = "INSERT INTO t VALUES (?) RETURNING x"
        first = conn.execute(sql, (1,))
        second = conn.execute(sql, (2,))
        assert first.fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="statements in progress"):
            if command == "commit":
                conn.commit()
            else:
                conn.execute(command)
        assert conn.in_transaction
        assert second.fetchone() == (2,)
        conn.rollback()
        assert conn.execute("SELECT x FROM t").fetchall() == []


@pytest.mark.parametrize("fetch", ["fetchall", "fetchmany"])
def test_sqlite_open_returning_retry_after_decode_error(fetch):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x TEXT)")
        cur = conn.execute(
            "INSERT INTO t VALUES ('one'), ('two'), (CAST(x'ff' AS TEXT)), ('four') RETURNING x"
        )
        assert cur.fetchmany(1) == [("one",)]
        with pytest.raises(sqlite3.OperationalError, match="Could not decode"):
            cur.fetchall() if fetch == "fetchall" else cur.fetchmany(2)
        with pytest.raises(sqlite3.OperationalError, match="statements in progress"):
            conn.commit()
        conn.text_factory = bytes
        assert cur.fetchall() == [(b"\xff",), (b"four",)]
        assert cur.rowcount == 4
        conn.commit()


def test_sqlite_open_returning_rolls_back_atomic_block_on_commit_error(tmp_path):
    from django.db import OperationalError

    alias = "w20_unread_returning"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(tmp_path / "rows.db")})
    conn = connections[alias]
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE t (x INTEGER)")
            with pytest.raises(OperationalError, match="statements in progress"):
                with transaction.atomic(using=alias):
                    cur.execute("INSERT INTO t VALUES (%(x)s) RETURNING x", {"x": 1})
            assert cur.fetchall() == [(1,)]
            cur.execute("SELECT x FROM t")
            assert cur.fetchall() == []
    finally:
        _unregister_alias(alias)


def test_sqlite_open_returning_preserves_count_on_failed_autocommit(tmp_path):
    path = str(tmp_path / "locked.sqlite3")
    with (
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path, timeout_ms=0))) as writer,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path, timeout_ms=0))) as reader,
    ):
        writer.isolation_level = None
        writer.execute("CREATE TABLE t (x INTEGER)")
        reader.execute("BEGIN")
        assert reader.execute("SELECT x FROM t").fetchall() == []
        cur = writer.execute("INSERT INTO t VALUES (1), (2) RETURNING x")
        assert cur.fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            cur.fetchall()
        assert cur.rowcount == 0
        reader.rollback()
        assert cur.fetchall() == []
        assert reader.execute("SELECT x FROM t").fetchall() == []


@pytest.mark.parametrize("hook", ["authorizer", "progress"])
def test_sqlite_open_returning_released_inside_hook(tmp_path, hook):
    path = str(tmp_path / "cursor_release.db")
    with (
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as conn,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as reader,
    ):
        conn.isolation_level = None
        conn.execute("CREATE TABLE t (x INTEGER)")
        held = [conn.execute("INSERT INTO t VALUES (1) RETURNING x")]

        def release(*args):
            held.clear()
            return sqlite3.SQLITE_OK

        if hook == "progress":
            conn.set_progress_handler(release, 1)
        else:
            conn.set_authorizer(release)
        assert conn.execute("SELECT 1").fetchall() == [(1,)]
        assert not held
        assert reader.execute("SELECT x FROM t").fetchall() == [(1,)]


@pytest.mark.parametrize("fetch", ["fetchone", "fetchmany", "fetchall", "__next__"])
def test_sqlite_returning_metadata_follows_fetch_progress(fetch):
    def read(conn):
        cur = conn.cursor()
        cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        results = [(cur.rowcount, cur.lastrowid)]
        for sql in (
            "INSERT INTO t VALUES (1), (2), (3) RETURNING id",
            "UPDATE t SET id=id+10 RETURNING id",
            "DELETE FROM t RETURNING id",
            "SELECT 1",
        ):
            cur.execute(sql)
            results.append((cur.rowcount, cur.lastrowid))
            for _ in range(3):
                if fetch == "__next__":
                    row = next(cur, None)
                elif fetch == "fetchmany":
                    row = cur.fetchmany(2)
                else:
                    row = getattr(cur, fetch)()
                results.append((row, cur.rowcount, cur.lastrowid))
        return results

    with (
        closing(sqlite3.connect(":memory:")) as stock,
        closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as native,
    ):
        assert read(native) == read(stock)


@pytest.mark.parametrize(
    "pragma",
    [
        "PRAGMA foreign_key_check",
        'PRAGMA foreign_key_check("t")',
        "PRAGMA table_xinfo(t)",
        "/*tag*/ pragma foreign_keys;",
    ],
)
def test_sqlite_metadata_checks_keep_cached_statements(pragma):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        selects = []

        def observe(action, *args):
            if action == sqlite3.SQLITE_SELECT:
                selects.append(action)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(observe)
        sql = "SELECT x FROM t"
        assert conn.execute(sql).fetchall() == []
        conn.execute(pragma).fetchall()
        conn.execute("INSERT INTO t VALUES (42)")
        assert conn.execute(sql).fetchall() == [(42,)]
        assert selects == [sqlite3.SQLITE_SELECT]


@pytest.mark.parametrize("condition, expected", [("1", 3), ("0", 0)])
def test_sqlite_count_changes_rowcount_after_fetch(condition, expected):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1), (2), (3)")
        sql = f"UPDATE t SET x = x + 1 WHERE {condition}"
        assert conn.execute(sql).rowcount == expected
        conn.execute("PRAGMA count_changes = ON")
        cur = conn.execute(sql)
        assert cur.rowcount == 0
        assert cur.fetchall() == [(expected,)]
        assert cur.rowcount == expected
        conn.execute("PRAGMA count_changes = OFF")
        cur = conn.execute(sql)
        assert cur.description is None
        assert cur.rowcount == expected


def test_sqlite_returning_on_view_counts_direct_changes_only():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1), (2)")
        conn.execute("CREATE VIEW v AS SELECT x FROM t")
        conn.execute("CREATE TRIGGER d INSTEAD OF DELETE ON v BEGIN DELETE FROM t WHERE x = old.x; END")
        cur = conn.execute("DELETE FROM v RETURNING x")
        assert sorted(cur.fetchall()) == [(1,), (2,)]
        assert cur.rowcount == 0
        assert conn.execute("SELECT x FROM t").fetchall() == []


def test_sqlite_direct_writes_with_count_changes_execute_once(tmp_path):
    alias = "w20_count_changes"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(tmp_path / "count.db")})
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(W20Item)
        items = W20Item.objects.using(alias)
        items.create(label="old")
        with conn.cursor() as cursor:
            cursor.execute("PRAGMA count_changes = ON")
        with stochelo.patch_django(), stochelo.direct_driver():
            assert items.update(id=models.F("id") + 1) == 0
            assert list(items.values_list("pk", flat=True)) == [2]
            assert items.delete() == (0, {})
            assert not items.exists()
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("isolation", ["IMMEDIATE", None])
def test_sqlite_tagged_executemany_respects_isolation_level(isolation):
    with closing(RustSqliteSession(":memory:")) as session:
        session.isolation_level = isolation
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        count = session.dbapi_executemany("INSERT/*tag*/INTO t VALUES (?)", [(1,), (2,)])
        assert count == 2
        assert session.in_transaction == (isolation is not None)
        session.rollback()
        expected = [(1,), (2,)] if isolation is None else []
        assert session.dbapi_execute("SELECT x FROM t ORDER BY x", None)[0] == expected


@pytest.mark.parametrize("method", ["execute", "executemany", "exec_write", "exec_write_returning"])
@pytest.mark.parametrize("sql", ["INSERT INTO missing VALUES (1)", "UPDATE t SET x = missing"])
def test_sqlite_prepare_errors_never_take_the_write_lock(tmp_path, method, sql):
    path = str(tmp_path / "prepare.sqlite3")
    with (
        closing(RustSqliteSession(path)) as session,
        closing(RustSqliteSession(path, timeout_ms=0)) as other,
    ):
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        session.isolation_level = "IMMEDIATE"
        with pytest.raises(sqlite3.OperationalError):
            if method == "execute":
                session.dbapi_execute(sql, None)
            elif method == "executemany":
                session.dbapi_executemany(sql, [()])
            elif method == "exec_write":
                session.exec_write(sql, ())
            else:
                session.exec_write_returning(sql, (), b"")
        assert not session.in_transaction
        other.dbapi_execute("INSERT INTO t VALUES (7)", None)
        other.commit()
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == [(7,)]


def test_sqlite_prepare_errors_keep_caller_transaction_and_binding_errors_still_begin():
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x INTEGER)", None)
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_execute("INSERT INTO t VALUES (?)", ())
        assert session.in_transaction
        session.dbapi_execute("INSERT INTO t VALUES (1)", None)
        with pytest.raises(sqlite3.OperationalError):
            session.dbapi_execute("INSERT INTO missing VALUES (1)", None)
        assert session.in_transaction
        session.rollback()
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == []


def test_sqlite_closed_session_rejects_statements_before_preparing():
    session = RustSqliteSession(":memory:")
    session.close()
    with pytest.raises(sqlite3.ProgrammingError):
        session.dbapi_execute("SELECT 1", None)
    with pytest.raises(sqlite3.ProgrammingError):
        session.dbapi_executemany("DELETE FROM t", [()])


class _TrackedSqliteConnection(sqlite3.Connection):
    created_instances: int = 0
    cursor_calls: int = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).created_instances += 1
        self.custom_marker = "w20_custom_factory"

    def cursor(self, *args, **kwargs):
        type(self).cursor_calls += 1
        return super().cursor(*args, **kwargs)


@pytest.mark.parametrize("use_file", [False, True])
def test_sqlite_custom_factory_delegates_to_stdlib_and_supports_full_lifecycle(use_file):
    _TrackedSqliteConnection.created_instances = 0
    _TrackedSqliteConnection.cursor_calls = 0

    td = tempfile.TemporaryDirectory(prefix="stochelo_w20_sq_factory_") if use_file else None
    db_name = os.path.join(td.name, "factory_test.sqlite3") if td is not None else ":memory:"
    alias = f"w20_sq_factory_{'file' if use_file else 'mem'}"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": db_name,
            "OPTIONS": {"factory": _TrackedSqliteConnection},
        },
    )

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            conn = connections[alias]
            conn.ensure_connection()

            assert isinstance(conn.connection, _TrackedSqliteConnection)
            assert conn.connection.custom_marker == "w20_custom_factory"
            assert conn._stochelo_rust_session is None
            assert conn.is_usable() is True
            assert conn.get_database_version() == sqlite3.sqlite_version_info
            assert _TrackedSqliteConnection.created_instances == 1

            conn_ref = weakref.ref(conn.connection)
            assert conn_ref() is conn.connection

            # Schema creation, ORM writes, reads, transactions, savepoints, and flush
            _ensure_tables(alias)
            p = W20Parent.objects.using(alias).create(name="parent-factory")
            c = W20Child.objects.using(alias).create(parent=p, code="child-factory")
            assert p.pk is not None and c.pk is not None

            p.name = "parent-updated"
            p.save(using=alias)
            assert list(
                W20Parent.objects.using(alias).filter(pk=p.pk).values_list("name", flat=True)
            ) == ["parent-updated"]
            assert W20Child.objects.using(alias).filter(parent=p).count() == 1

            # Verify wire never bypassed the custom factory subclass
            snap = stochelo.get_wire_telemetry()
            assert snap.direct_wire_executions == 0
            assert snap.fallback_reasons.get("sqlite_custom_factory", 0) >= 1

            # Atomic + savepoint rollback on custom connection
            with transaction.atomic(using=alias):
                W20Item.objects.using(alias).create(label="outer-keep")
                try:
                    with transaction.atomic(using=alias):
                        W20Item.objects.using(alias).create(label="inner-drop")
                        raise ValueError("rollback inner")
                except ValueError:
                    pass
            assert list(
                W20Item.objects.using(alias).values_list("label", flat=True)
            ) == ["outer-keep"]

            # copy() returns a wrapper whose connection also uses the custom factory
            copied = conn.copy()
            try:
                copied.ensure_connection()
                assert isinstance(copied.connection, _TrackedSqliteConnection)
                assert copied._stochelo_rust_session is None
                assert copied.is_usable() is True
                with copied.cursor() as cur:
                    cur.execute("SELECT %s + %s", [2, 3])
                    assert cur.fetchone() == (5,)
            finally:
                if use_file:
                    copied.close()
                    assert copied.is_usable() is False
                else:
                    # Django intentionally ignores close() on :memory: SQLite databases.
                    copied.close()
                    assert copied.is_usable() is True
                    copied._close()
                    copied.connection = None
                    assert copied.is_usable() is False

            # Flush + teardown
            tables = [m._meta.db_table for m in ALL_MODELS]
            flush_sql = conn.ops.sql_flush(no_style(), tables, reset_sequences=True)
            with conn.constraint_checks_disabled():
                conn.ops.execute_sql_flush(flush_sql)
            assert W20Parent.objects.using(alias).count() == 0
            assert W20Child.objects.using(alias).count() == 0
            assert W20Item.objects.using(alias).count() == 0
            assert _TrackedSqliteConnection.cursor_calls >= 5

            if use_file:
                conn.close()
            else:
                conn._close()
                conn.connection = None
            assert conn.is_usable() is False
            gc.collect()
            assert conn_ref() is None
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
        if td is not None:
            td.cleanup()


@pytest.mark.parametrize("mode", ["execute", "execute_params", "executemany"])
def test_sqlite_rejects_multiple_statements_before_any_write(mode):
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x)", None)
        session.dbapi_execute("INSERT INTO t VALUES (1)", None)
        session.commit()
        sql = "INSERT INTO t VALUES (?); /* separate */ DELETE FROM t"
        with pytest.raises(sqlite3.ProgrammingError):
            if mode == "execute":
                session.dbapi_execute(sql.replace("?", "2"), None)
            elif mode == "execute_params":
                session.dbapi_execute(sql, (2,))
            else:
                session.dbapi_executemany(sql, [(2,), (3,)])
        assert not session.in_transaction
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == [(1,)]


def test_sqlite_embedded_semicolons_preserve_results_and_trigger_bodies():
    with closing(RustSqliteSession(":memory:")) as session:
        query = "SELECT ';' AS [x;y], 'a'';b' AS `a;b`; /* trailing ; */ -- ok"
        assert session.dbapi_execute(query, None)[0] == [(";", "a';b")]
        session.dbapi_execute("CREATE TABLE t (x)", None)
        session.dbapi_execute(
            "CREATE TRIGGER tr AFTER INSERT ON t BEGIN "
            "UPDATE t SET x = x + 1; UPDATE t SET x = x * 2; END;",
            None,
        )
        session.dbapi_execute("INSERT INTO t VALUES (?); -- one statement", (3,))
        assert session.dbapi_execute("SELECT x FROM t", None)[0] == [(8,)]


def test_stock_sqlite_custom_factory_bypasses_direct_wire_v1():
    td = tempfile.TemporaryDirectory(prefix="stochelo_w20_stock_sq_factory_")
    db_name = os.path.join(td.name, "stock_factory.sqlite3")
    alias = "w20_stock_sq_factory"
    _register_alias(
        alias,
        {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_name,
            "OPTIONS": {"factory": _TrackedSqliteConnection},
        },
    )
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            conn = connections[alias]
            _ensure_tables(alias)
            W20Item.objects.using(alias).create(label="stock-fac")
            assert list(
                W20Item.objects.using(alias).values_list("label", flat=True)
            ) == ["stock-fac"]
            assert isinstance(conn.connection, _TrackedSqliteConnection)
            snap = stochelo.get_wire_telemetry()
            assert snap.direct_wire_executions == 0
            assert snap.fallback_reasons.get("sqlite_custom_factory", 0) >= 1
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
        td.cleanup()


@pytest.mark.parametrize(
    "placeholders, params",
    [
        ("?, ?", None),
        ("?, ?", ()),
        ("?, ?", (1,)),
        ("?, ?", (1, 2, 3)),
        ("?, ?", {"x": 1, "y": 2}),
        (":x, :y", {"x": 1, "extra": 2}),
    ],
)
def test_sqlite_invalid_bindings_never_write_partial_rows(placeholders, params):
    with closing(RustSqliteSession(":memory:")) as session:
        session.isolation_level = None
        session.dbapi_execute("CREATE TABLE t (x, y)", None)
        sql = f"INSERT INTO t VALUES ({placeholders})"
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_execute(sql, params)
        assert session.dbapi_execute("SELECT * FROM t", None)[0] == []
        session.dbapi_execute("INSERT INTO t VALUES (?, ?)", (1, None))
        assert session.dbapi_execute("SELECT * FROM t", None)[0] == [(1, None)]


@pytest.mark.parametrize("detect_types", [0, 1, 2, 3])
def test_sqlite_column_converters_follow_django_options(monkeypatch, tmp_path, detect_types):
    monkeypatch.setitem(sqlite3.converters, "CUSTOM", lambda data: ("declared", data))
    monkeypatch.setitem(sqlite3.converters, "TAG", lambda data: ("tag", data))

    def read(engine):
        alias = "w20_sqlite_converters"
        _register_alias(alias, {
            "ENGINE": engine,
            "NAME": str(tmp_path / engine),
            "OPTIONS": {"detect_types": detect_types},
        })
        try:
            with connections[alias].cursor() as cursor:
                cursor.execute("CREATE TABLE t (flag bool, label custom(10))")
                cursor.execute("INSERT INTO t VALUES (2, 'a'), (1, ''), (0, NULL), (NULL, X'FF')")
                cursor.execute(
                    'SELECT flag, label, label AS "tagged[tAg]", label AS "other [unknown]" '
                    "FROM t ORDER BY rowid"
                )
                return cursor.description, cursor.fetchone(), cursor.fetchmany(2), cursor.fetchall()
        finally:
            _unregister_alias(alias)

    assert read("stochelo.backends.sqlite3") == read("django.db.backends.sqlite3")


@pytest.mark.parametrize(
    "query, change, columns, rows",
    [
        ("SELECT * FROM t", "ADD COLUMN label TEXT DEFAULT 'new'", ("x", "y", "label"), [(1, 2, "new")]),
        ("SELECT * FROM t", "DROP COLUMN y", ("x",), [(1,)]),
        ("SELECT * FROM t WHERE 0", "RENAME COLUMN y TO z", ("x", "z"), []),
        ("UPDATE t SET x = x + 1 RETURNING *", "ADD COLUMN z INT", ("x", "y", "z"), [(3, 2, None)]),
    ],
)
def test_sqlite_cached_query_after_external_schema_change(tmp_path, query, change, columns, rows):
    path = str(tmp_path / "schema.sqlite3")
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("CREATE TABLE t (x INT, y INT)")
        other.execute("INSERT INTO t VALUES (1, 2)")
        with closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as conn:
            conn.execute(query).fetchall()
            conn.commit()
            other.execute(f"ALTER TABLE t {change}")
            cur = conn.execute(query)
            assert tuple(col[0] for col in cur.description) == columns
            assert cur.fetchall() == rows


def test_sqlite_declared_type_after_external_schema_change(tmp_path, monkeypatch):
    monkeypatch.setitem(sqlite3.converters, "CUSTOM", bytes.upper)
    path = str(tmp_path / "type.sqlite3")
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("CREATE TABLE t (x TEXT)")
        with closing(_RustSqliteDbapiConnection(RustSqliteSession(path))) as conn:
            assert conn.execute("SELECT x FROM t").fetchall() == []
            other.execute("DROP TABLE t")
            other.execute("CREATE TABLE t (x CUSTOM)")
            other.execute("INSERT INTO t VALUES ('new')")
            assert conn.execute("SELECT x FROM t").fetchall() == [(b"NEW",)]


def test_sqlite_execute_replaces_pending_rows_when_switching_parameter_styles(monkeypatch):
    monkeypatch.setitem(sqlite3.converters, "UPPER_LABEL", bytes.upper)
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        cur = conn.cursor()
        cur.execute('SELECT %s AS "label [upper_label]" UNION ALL SELECT %s', ("a", "b"))
        assert cur.fetchone() == (b"A",)
        assert cur.execute("SELECT %(label)s", {"label": "new"}).fetchall() == [("new",)]

        cur.execute("SELECT %s UNION ALL SELECT %s", [1, 2])
        with pytest.raises(sqlite3.ProgrammingError):
            cur.execute("SELECT %s", ())
        assert cur.description is None
        assert cur.rowcount == -1
        assert cur.fetchall() == []
        assert cur.execute("SELECT %s, '100%%'", [3]).fetchall() == [(3, "100%")]


def test_sqlite_cached_description_resolves_converters_on_each_execute(monkeypatch):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (x CACHED_LABEL(8))")
        conn.execute("INSERT INTO t VALUES ('Text')")
        sql = 'SELECT x AS "label [cached_tag]" FROM t'
        first = conn.execute(sql)
        assert first.description[0][0] == "label"
        assert first.fetchall() == [("Text",)]

        monkeypatch.setitem(sqlite3.converters, "CACHED_LABEL", bytes.lower)
        declared = conn.execute(sql)
        monkeypatch.setitem(sqlite3.converters, "CACHED_TAG", bytes.upper)
        assert declared.fetchall() == [(b"text",)]
        assert conn.execute(sql).fetchall() == [(b"TEXT",)]
        monkeypatch.delitem(sqlite3.converters, "CACHED_TAG")
        assert conn.execute(sql).fetchall() == [(b"text",)]
        assert conn.execute(sql).description is first.description


def test_sqlite_column_converters_run_on_fetch_and_allow_retry(monkeypatch):
    seen = []

    def convert(data):
        seen.append(data)
        if len(seen) == 2:
            raise ValueError("retry")
        return data.upper()

    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        monkeypatch.setitem(sqlite3.converters, "CUSTOM", convert)
        cur = conn.execute('SELECT \'one\' AS "label [custom]" UNION ALL SELECT \'two\'')
        monkeypatch.delitem(sqlite3.converters, "CUSTOM")
        assert seen == []
        assert next(cur) == (b"ONE",)
        with pytest.raises(ValueError, match="retry"):
            cur.fetchall()
        assert cur.fetchone() == (b"TWO",)
        assert seen == [b"one", b"two", b"two"]
        assert cur.execute('SELECT 3 AS "n [custom]"').fetchall() == [(3,)]


def test_sqlite_float_converters_receive_sqlite_bytes(monkeypatch):
    monkeypatch.setitem(sqlite3.converters, "RAW", bytes)
    sql = 'SELECT 0.1 AS "val [raw]" UNION ALL SELECT 1.0 / 3 UNION ALL SELECT 1e20'
    with closing(sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_COLNAMES)) as reference:
        expected = reference.execute(sql).fetchall()
    monkeypatch.setitem(sqlite3.adapters, (float, sqlite3.PrepareProtocol), lambda v: "adapted")
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        assert conn.execute(sql).fetchall() == expected


@pytest.mark.parametrize("flag, error", [(None, TypeError), (1 << 32, OverflowError)])
def test_sqlite_invalid_detect_types_does_not_create_database(tmp_path, flag, error):
    alias = "w20_sqlite_invalid_detect_types"
    path = tmp_path / "bad.sqlite"
    _register_alias(alias, {
        "ENGINE": "stochelo.backends.sqlite3",
        "NAME": str(path),
        "OPTIONS": {"detect_types": flag},
    })
    try:
        with pytest.raises(error):
            connections[alias].ensure_connection()
        assert not path.exists()
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("factory", [bytes, bytearray, lambda data: data.decode("latin-1")])
def test_sqlite_text_factory_distinguishes_text_blobs_and_converters(monkeypatch, factory):
    monkeypatch.setitem(sqlite3.converters, "RAW_TEXT", lambda data: ("tagged", data))

    def read(conn):
        assert conn.text_factory is str
        cur = conn.execute(
            """SELECT 'déjà', X'FF', NULL, CAST(X'61FF' AS TEXT) AS "data [raw_text]"
               UNION ALL SELECT CAST(X'81' AS TEXT), 'two', 5, X'00'
               UNION ALL SELECT '', X'', 'three', NULL"""
        )
        conn.text_factory = factory
        return cur.fetchone(), cur.fetchmany(1), cur.fetchall()

    with closing(sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_COLNAMES)) as reference:
        expected = read(reference)
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        assert read(conn) == expected


@pytest.mark.parametrize("data", [b"abc\xff", b"a\0\xff", b"\x80" * 300])
def test_sqlite_invalid_text_raises_on_fetch_and_can_be_retried(data):
    def read(conn):
        cur = conn.execute(
            """SELECT 'first' AS "naïve [unknown]" UNION ALL SELECT CAST(? AS TEXT)""", [data]
        )
        assert cur.fetchone() == ("first",)
        with pytest.raises(sqlite3.OperationalError) as exc:
            cur.fetchall()
        conn.text_factory = bytes
        assert cur.fetchone() == (data,)
        conn.text_factory = str
        assert cur.execute("SELECT 'valid', X'FF'").fetchall() == [("valid", b"\xff")]
        return str(exc.value)

    with closing(sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_COLNAMES)) as reference:
        expected = read(reference)
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        assert read(conn) == expected


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_direct_reads_follow_the_current_text_factory(tmp_path, engine):
    alias = "w20_text_factory"
    _register_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "text.sqlite3")})
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(W20Item)
        item = W20Item.objects.using(alias).create(label="sample")
        with stochelo.patch_django(), stochelo.direct_driver():
            for factory, expected in ((str, "sample"), (bytes, b"sample"), (str, "sample")):
                conn.connection.text_factory = factory
                assert W20Item.objects.using(alias).get(pk=item.pk).label == expected
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_sqlite_text_factory_changes_apply_in_column_order(monkeypatch):
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        def switch(data):
            conn.text_factory = bytes
            return data.upper()

        monkeypatch.setitem(sqlite3.converters, "SWITCH", switch)
        cur = conn.execute("""SELECT 'one', 'two' AS "v [switch]", 'three', X'80'""")
        assert cur.fetchone() == ("one", b"TWO", b"three", b"\x80")


@pytest.mark.parametrize("value", [2, "s", None, 0.5, b"b", True, bytearray(b"x")])
def test_sqlite_primitive_adapter_changes_apply_after_statement_reuse(monkeypatch, value):
    with closing(RustSqliteSession(":memory:")) as session:
        key = (type(value), sqlite3.PrepareProtocol)
        monkeypatch.delitem(sqlite3.adapters, key, raising=False)
        sql = "SELECT ?, ?"
        original = session.dbapi_execute(sql, (value, value))[0]
        assert original == [(value, value)]

        monkeypatch.setitem(sqlite3.adapters, key, lambda v: "first")
        assert session.dbapi_execute(sql, (value, value))[0] == [("first", "first")]
        monkeypatch.setitem(sqlite3.adapters, key, lambda v: "second")
        assert session.dbapi_execute(sql, [value, value])[0] == [("second", "second")]
        monkeypatch.delitem(sqlite3.adapters, key)
        assert session.dbapi_execute(sql, [value, value])[0] == original


def test_sqlite_adapters_are_checked_per_exact_type_and_batch_row(monkeypatch):
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE pairs (a, b, c, d)")
        key = (int, sqlite3.PrepareProtocol)

        def update_registry(value):
            monkeypatch.setitem(sqlite3.adapters, key, lambda number: number * 10)
            return value

        session.create_function("register_next", 1, update_registry)
        session.dbapi_executemany(
            "INSERT INTO pairs VALUES (?, ?, ?, register_next(?))",
            [(True, 2, 3, 4), (True, 5, 6, 7)],
        )
        assert session.dbapi_execute("SELECT * FROM pairs ORDER BY rowid")[0] == [
            (1, 2, 3, 4),
            (1, 50, 60, 70),
        ]
        monkeypatch.delitem(sqlite3.adapters, key)
        assert session.dbapi_execute("SELECT ?, ?", (8, 9))[0] == [(8, 9)]


def test_sqlite_bound_text_and_blob_values_keep_embedded_nuls_and_empty_values():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        sql = " /* note */ SELECT ?, ?, ?, ?"
        for params in (("é\x00猫", b"\xff\x00", "", b""), ("", b"", "ok", b"data")):
            assert conn.execute(sql, params).fetchall() == [params]


def test_sqlite_registered_adapters_preserve_storage_types(monkeypatch):
    class Amount:
        def __str__(self):
            return "display only"

    class Code(int):
        pass

    class Payload:
        def __conform__(self, protocol):
            if protocol is sqlite3.PrepareProtocol:
                return b"payload"

    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (amount, code, data)")
        monkeypatch.setitem(sqlite3.adapters, (Amount, sqlite3.PrepareProtocol), lambda v: 1275)
        monkeypatch.setitem(sqlite3.adapters, (Code, sqlite3.PrepareProtocol), lambda v: v * 100)
        session.dbapi_execute("INSERT INTO t VALUES (?, ?, ?)", (Amount(), Code(3), Payload()))
        session.dbapi_executemany(
            "INSERT INTO t VALUES (:a, :c, :p)",
            [{"a": Amount(), "c": Code(4), "p": Payload(), "unused": object()}],
        )
        assert session.dbapi_execute("SELECT * FROM t ORDER BY code")[0] == [
            (1275, 300, b"payload"),
            (1275, 400, b"payload"),
        ]


@pytest.mark.parametrize("value", [object(), {"field": 42}, [42]])
def test_sqlite_unsupported_parameters_never_become_display_text(value):
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x)")
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_execute("INSERT INTO t VALUES (?)", (value,))
        assert session.in_transaction
        assert session.dbapi_execute("SELECT * FROM t")[0] == []
        session.rollback()


def test_sqlite_adapter_failure_preserves_batch_rollback():
    class Broken:
        def __conform__(self, protocol):
            raise ValueError("cannot adapt")

    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x)")
        with pytest.raises(sqlite3.OperationalError):
            session.dbapi_execute("INSERT INTO absent VALUES (?)", (Broken(),))
        assert not session.in_transaction
        with pytest.raises(ValueError, match="cannot adapt"):
            session.dbapi_executemany("INSERT INTO t VALUES (?)", [(1,), (Broken(),), (3,)])
        assert session.dbapi_execute("SELECT * FROM t")[0] == [(1,)]
        session.rollback()
        assert session.dbapi_execute("SELECT * FROM t")[0] == []


def test_sqlite_adapters_can_query_the_same_connection():
    script = """
import sqlite3
from stochelo._native import RustSqliteSession

db = RustSqliteSession(":memory:")
db.dbapi_execute("CREATE TABLE t (x)")
sqlite3.register_adapter(int, lambda n: db.dbapi_execute("SELECT count(*) FROM t")[0][0][0] + n)
db.dbapi_execute("INSERT INTO t VALUES (?)", (5,))
db.dbapi_executemany("INSERT INTO t VALUES (?)", [(5,), (5,)])
assert db.dbapi_execute("SELECT * FROM t ORDER BY x")[0] == [(5,), (6,), (7,)]

def adapt_after_rollback(n):
    db.rollback()
    return n

sqlite3.register_adapter(int, adapt_after_rollback)
db.dbapi_executemany("INSERT INTO t VALUES (?)", [(8,), (9,)])
assert not db.in_transaction
assert db.dbapi_execute("SELECT * FROM t ORDER BY x")[0] == [(8,), (9,)]
db.close()
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)


def test_sqlite_named_bindings_use_statement_parameters():
    with closing(RustSqliteSession(":memory:")) as session:
        sql = "SELECT :x, :x, @y, $y, ?4"
        params = {"x": 3, "y": 4, "4": 5, "unused": 6}
        assert session.dbapi_execute(sql, params)[0] == [(3, 3, 4, 4, 5)]


@pytest.mark.parametrize(
    "sql, rows",
    [
        ("INSERT INTO t VALUES (?, ?)", [(1, 2), (3,)]),
        ("INSERT INTO t VALUES (:x, :y)", [{"x": 1, "y": 2}, {"x": 3}]),
    ],
)
def test_sqlite_executemany_checks_each_binding_before_writing(sql, rows):
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("CREATE TABLE t (x, y)", None)
        with pytest.raises(sqlite3.ProgrammingError):
            session.dbapi_executemany(sql, rows)
        assert session.dbapi_execute("SELECT * FROM t", None)[0] == [(1, 2)]
        session.rollback()
        assert session.dbapi_execute("SELECT * FROM t", None)[0] == []


def test_sqlite_without_factory_keeps_rust_session_and_shared_memory_bridge():
    uri = "file:test_w20_no_factory_shm?mode=memory&cache=shared"
    alias = "w20_sq_normal_shm"

    with closing(sqlite3.connect(uri, uri=True)) as stdlib_conn:
        stdlib_conn.execute("CREATE TABLE w20_shm_probe (id INTEGER PRIMARY KEY, val TEXT)")
        stdlib_conn.execute("INSERT INTO w20_shm_probe (id, val) VALUES (1, 'bridged')")
        stdlib_conn.commit()

        _register_alias(
            alias,
            {
                "ENGINE": "stochelo.backends.sqlite3",
                "NAME": uri,
            },
        )
        try:
            conn = connections[alias]
            conn.ensure_connection()
            assert isinstance(conn._stochelo_rust_session, RustSqliteSession)
            assert conn.is_usable() is True
            with conn.cursor() as cur:
                cur.execute("SELECT id, val FROM w20_shm_probe")
                assert cur.fetchall() == [(1, "bridged")]
        finally:
            _unregister_alias(alias)


def test_sqlite_enabling_autocommit_commits_pending_django_writes(tmp_path):
    alias = "w20_enable_autocommit"
    path = str(tmp_path / "autocommit.sqlite3")
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": path})
    try:
        conn = connections[alias]
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE t (x INTEGER)")
            conn.set_autocommit(False)
            cursor.execute("INSERT INTO t VALUES (1)")
            with closing(sqlite3.connect(path)) as reader:
                assert reader.execute("SELECT x FROM t").fetchall() == []
                conn.set_autocommit(True)
                assert reader.execute("SELECT x FROM t").fetchall() == [(1,)]
                with transaction.atomic(using=alias):
                    cursor.execute("INSERT INTO t VALUES (2)")
                assert reader.execute("SELECT x FROM t ORDER BY x").fetchall() == [(1,), (2,)]
    finally:
        _unregister_alias(alias)


def test_sqlite_isolation_level_validation_keeps_pending_writes_rollbackable():
    with closing(_RustSqliteDbapiConnection(RustSqliteSession(":memory:"))) as conn:
        conn.execute("CREATE TABLE t (n INTEGER)")
        for level in ("", "DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
            conn.isolation_level = level.lower()
            assert conn.isolation_level == level
        conn.execute("INSERT INTO t VALUES (1)")
        for invalid in ("BAD", " IMMEDIATE", "DEFERRED;", "EXCLUSIVE\0", 1, b"", False):
            with pytest.raises(ValueError if isinstance(invalid, str) else TypeError):
                conn.isolation_level = invalid
            assert conn.isolation_level == "EXCLUSIVE"
            assert conn.in_transaction
        conn.rollback()
        conn.execute("INSERT INTO t VALUES (2)")
        conn.rollback()
        assert conn.execute("SELECT n FROM t").fetchall() == []


def test_sqlite_isolation_level_after_close():
    conn = _RustSqliteDbapiConnection(RustSqliteSession(":memory:"))
    conn.close()
    with pytest.raises(sqlite3.ProgrammingError):
        _ = conn.isolation_level
    with pytest.raises(sqlite3.ProgrammingError):
        conn.isolation_level = None


def test_sqlite_autocommit_transition_reports_deferred_constraint_failure():
    with closing(RustSqliteSession(":memory:")) as session:
        session.dbapi_execute("PRAGMA foreign_keys = ON", None)
        session.dbapi_execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)", None)
        session.dbapi_execute(
            "CREATE TABLE child (id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)",
            None,
        )
        session.dbapi_execute("INSERT INTO child VALUES (1)", None)
        with pytest.raises(sqlite3.IntegrityError):
            session.isolation_level = None
        assert session.in_transaction
        assert session.isolation_level is None
        session.rollback()
        assert session.dbapi_execute("SELECT id FROM child", None)[0] == []
        session.dbapi_execute("BEGIN", None)
        session.dbapi_execute("INSERT INTO parent VALUES (1)", None)
        session.isolation_level = None
        assert not session.in_transaction
        assert session.dbapi_execute("SELECT id FROM parent", None)[0] == [(1,)]
