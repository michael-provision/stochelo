from __future__ import annotations

import gc
import os
import sqlite3
import tempfile
from unittest.mock import patch
import weakref

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-wave21-compat-hooks-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.management.color import no_style
from django.db import DatabaseError, connections, models
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.backends.postgresql.base import (
    DatabaseWrapper as DjangoPgDatabaseWrapper,
)
from django.db.backends.postgresql.operations import (
    DatabaseOperations as DjangoPgDatabaseOperations,
)
from django.db.backends.signals import connection_created
from django.db.backends.sqlite3.base import (
    DatabaseWrapper as DjangoSQLiteDatabaseWrapper,
)
from django.db.backends.sqlite3.operations import (
    DatabaseOperations as DjangoSQLiteDatabaseOperations,
)
import pytest

import stochelo
from stochelo.backends.postgresql.base import (
    DatabaseWrapper as StocheloPgDatabaseWrapper,
    RustPgOperations,
)
from stochelo.backends.sqlite3.base import (
    DatabaseWrapper as StocheloSQLiteDatabaseWrapper,
)


class W21Item(models.Model):
    label = models.CharField(max_length=64)
    note = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w21_item"
        ordering = ["id"]


class W21Tag(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w21_tag"
        ordering = ["id"]


ALL_MODELS = [W21Item, W21Tag]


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


def _filter_user_auth_events(
    events: list[tuple[int, str | None, str | None, str | None, str | None]],
) -> list[tuple[int, str | None, str | None, str | None, str | None]]:
    internal_tables = {
        "sqlite_master",
        "sqlite_temp_master",
        "sqlite_schema",
        "sqlite_temp_schema",
        "sqlite_stat1",
        "sqlite_stat4",
    }
    return [
        ev
        for ev in events
        if ev[1] not in internal_tables
    ]


def test_sqlite_set_authorizer_action_parity_with_stdlib():
    alias = "w21_sq_auth_parity"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    stdlib_conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        st_conn = connections[alias]
        st_conn.ensure_connection()
        raw_st = st_conn.connection
        raw_st.isolation_level = None

        statements = [
            ("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)", None),
            ("ALTER TABLE t ADD COLUMN y INTEGER", None),
            ("CREATE INDEX idx_t ON t(x)", None),
            ("CREATE VIEW v AS SELECT id, x FROM t", None),
            ("CREATE TRIGGER trg AFTER INSERT ON t BEGIN SELECT 1; END", None),
            ("INSERT INTO t (x, y) VALUES (?, ?)", ("a", 1)),
            ("UPDATE t SET x = ? WHERE id = ?", ("b", 1)),
            ("SELECT x, lower(x) FROM t", None),
            ("SELECT x FROM v", None),
            ("DELETE FROM t WHERE id = 1", None),
            ("PRAGMA table_info(t)", None),
            ("PRAGMA user_version = 7", None),
            ("REINDEX idx_t", None),
            ("BEGIN", None),
            ("SAVEPOINT sp1", None),
            ("ROLLBACK TO sp1", None),
            ("RELEASE sp1", None),
            ("COMMIT", None),
            ("BEGIN", None),
            ("ROLLBACK", None),
            ("DROP TRIGGER trg", None),
            ("DROP VIEW v", None),
            ("DROP INDEX idx_t", None),
            ("DROP TABLE t", None),
            ("CREATE TEMP TABLE tt (a INT)", None),
            ("CREATE INDEX temp.idx_tt ON tt(a)", None),
            ("CREATE TEMP VIEW tv AS SELECT a FROM tt", None),
            ("CREATE TEMP TRIGGER ttrg AFTER INSERT ON tt BEGIN SELECT 1; END", None),
            ("DROP TRIGGER ttrg", None),
            ("DROP VIEW tv", None),
            ("DROP INDEX temp.idx_tt", None),
            ("DROP TABLE tt", None),
            ("ATTACH DATABASE ':memory:' AS aux", None),
            ("DETACH DATABASE aux", None),
            (
                "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n < 2) SELECT n FROM c",
                None,
            ),
        ]

        stdlib_events: list[tuple[int, str | None, str | None, str | None, str | None]] = []
        stochelo_events: list[tuple[int, str | None, str | None, str | None, str | None]] = []

        def _rec_stdlib(action, arg1, arg2, db, trig):
            stdlib_events.append((action, arg1, arg2, db, trig))
            return sqlite3.SQLITE_OK

        def _rec_stochelo(action, arg1, arg2, db, trig):
            stochelo_events.append((action, arg1, arg2, db, trig))
            return sqlite3.SQLITE_OK

        stdlib_conn.set_authorizer(_rec_stdlib)
        raw_st.set_authorizer(_rec_stochelo)

        for sql, params in statements:
            stdlib_events.clear()
            stochelo_events.clear()
            if params is None:
                stdlib_conn.execute(sql)
                raw_st._session.dbapi_execute(sql, None)
            else:
                stdlib_conn.execute(sql, params)
                raw_st._session.dbapi_execute(sql, params)
            assert _filter_user_auth_events(stochelo_events) == _filter_user_auth_events(
                stdlib_events
            ), f"authorizer mismatch on SQL: {sql}"

        raw_st.set_authorizer(None)
    finally:
        stdlib_conn.close()
        _unregister_alias(alias)


def test_sqlite_set_authorizer_direct_wire_orm_writes_reads_and_expiry():
    alias = "w21_sq_auth_wire"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            conn = connections[alias]
            conn.ensure_connection()
            _ensure_tables(alias)

            # Warm prepared statements BEFORE installing set_authorizer
            warm = W21Item.objects.using(alias).create(label="warm", note="n0")
            W21Item.objects.using(alias).filter(pk=warm.pk).update(label="warm2")
            assert list(W21Item.objects.using(alias).values_list("label", flat=True)) == ["warm2"]
            assert W21Item.objects.using(alias).count() == 1
            assert W21Item.objects.using(alias).exists() is True
            W21Item.objects.using(alias).filter(pk=warm.pk).delete()

            events: list[tuple[int, str | None, str | None, str | None, str | None]] = []

            def _track(action, arg1, arg2, db_name, accessor):
                events.append((action, arg1, arg2, db_name, accessor))
                return sqlite3.SQLITE_OK

            stochelo.reset_wire_telemetry()
            conn.connection.set_authorizer(_track)

            # 1. Direct-wire INSERT triggers SQLITE_INSERT even though statement was warmed before
            item = W21Item.objects.using(alias).create(label="first", note="hello")
            assert any(
                e[0] == sqlite3.SQLITE_INSERT and e[1] == W21Item._meta.db_table
                for e in events
            )
            assert stochelo.get_wire_telemetry().direct_wire_executions >= 1

            # 2. Second identical INSERT without re-calling set_authorizer reuses cached statement
            events.clear()
            item2 = W21Item.objects.using(alias).create(label="second", note="world")
            assert events == []

            # 3. Calling set_authorizer again expires cached statements so identical INSERT fires again
            conn.connection.set_authorizer(_track)
            item3 = W21Item.objects.using(alias).create(label="third", note="again")
            assert any(
                e[0] == sqlite3.SQLITE_INSERT and e[1] == W21Item._meta.db_table
                for e in events
            )

            # 4. Direct-wire UPDATE triggers SQLITE_UPDATE with exact table and column
            events.clear()
            W21Item.objects.using(alias).filter(pk=item.pk).update(label="updated")
            assert any(
                e[0] == sqlite3.SQLITE_UPDATE
                and e[1] == W21Item._meta.db_table
                and e[2] == "label"
                for e in events
            )

            # 5. Direct-wire reads trigger SQLITE_SELECT and SQLITE_READ
            events.clear()
            rows = list(W21Item.objects.using(alias).order_by("id"))
            assert len(rows) == 3
            assert any(e[0] == sqlite3.SQLITE_SELECT for e in events)
            assert any(
                e[0] == sqlite3.SQLITE_READ
                and e[1] == W21Item._meta.db_table
                and e[2] == "label"
                for e in events
            )

            # 6. Direct-wire DELETE triggers SQLITE_DELETE with exact table name
            events.clear()
            W21Item.objects.using(alias).filter(pk=item2.pk).delete()
            assert any(
                e[0] == sqlite3.SQLITE_DELETE and e[1] == W21Item._meta.db_table
                for e in events
            )

            # 7. Clearing authorizer with None stops callbacks and expires cache
            events.clear()
            conn.connection.set_authorizer(None)
            W21Item.objects.using(alias).filter(pk=item3.pk).delete()
            W21Item.objects.using(alias).create(label="untracked")
            assert events == []
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_sqlite_set_authorizer_deny_ignore_errors_and_detached_flush():
    alias = "w21_sq_auth_policy"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            conn = connections[alias]
            conn.ensure_connection()
            _ensure_tables(alias)
            item = W21Item.objects.using(alias).create(label="visible", note="secret")

            # 1. SQLITE_DENY on direct-wire read raises DatabaseError without double-invoking
            deny_read_calls = 0

            def _deny_select(action, arg1, arg2, db_name, accessor):
                nonlocal deny_read_calls
                if action == sqlite3.SQLITE_SELECT:
                    deny_read_calls += 1
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.connection.set_authorizer(_deny_select)
            with pytest.raises(DatabaseError):
                list(W21Item.objects.using(alias).all())
            assert deny_read_calls == 1

            # Also verify DBAPI cursor raises sqlite3.DatabaseError (not only OperationalError)
            with pytest.raises(sqlite3.DatabaseError):
                conn.connection.execute("SELECT 1")

            # 2. SQLITE_DENY on direct-wire write raises DatabaseError
            def _deny_insert(action, arg1, arg2, db_name, accessor):
                if action == sqlite3.SQLITE_INSERT and arg1 == W21Item._meta.db_table:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.connection.set_authorizer(_deny_insert)
            with pytest.raises(DatabaseError):
                W21Item.objects.using(alias).create(label="blocked")

            # 3. SQLITE_IGNORE on READ column redacts column to None on direct wire
            def _ignore_note(action, arg1, arg2, db_name, accessor):
                if (
                    action == sqlite3.SQLITE_READ
                    and arg1 == W21Item._meta.db_table
                    and arg2 == "note"
                ):
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            conn.connection.set_authorizer(_ignore_note)
            got = list(W21Item.objects.using(alias).values_list("label", "note"))
            assert got == [("visible", None)]
            hydrated = W21Item.objects.using(alias).get(pk=item.pk)
            assert hydrated.label == "visible"
            assert hydrated.note is None

            # 4. SQLITE_IGNORE on SELECT returns an empty result set without error
            def _ignore_select(action, arg1, arg2, db_name, accessor):
                if action == sqlite3.SQLITE_SELECT:
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            conn.connection.set_authorizer(_ignore_select)
            assert list(W21Item.objects.using(alias).all()) == []
            assert W21Item.objects.using(alias).count() == 0
            conn.connection.set_authorizer(None)
            assert W21Item.objects.using(alias).filter(pk=item.pk).count() == 1

            # 5. Callback raising an exception maps cleanly to SQLITE_DENY
            def _boom(action, arg1, arg2, db_name, accessor):
                raise RuntimeError("authorizer error")

            conn.connection.set_authorizer(_boom)
            with pytest.raises(DatabaseError):
                W21Item.objects.using(alias).count()

            # 6. Invalid return value maps cleanly to SQLITE_DENY
            def _bad_return(action, arg1, arg2, db_name, accessor):
                return "not-an-int"

            conn.connection.set_authorizer(_bad_return)
            with pytest.raises(DatabaseError):
                W21Item.objects.using(alias).count()

            # 7. Authorizer works safely inside py.detach (execute_sql_flush fast batch path)
            flush_events: list[tuple[int, str | None]] = []

            def _track_flush(action, arg1, arg2, db_name, accessor):
                flush_events.append((action, arg1))
                return sqlite3.SQLITE_OK

            conn.connection.set_authorizer(_track_flush)
            tables = [m._meta.db_table for m in ALL_MODELS]
            flush_sql = conn.ops.sql_flush(no_style(), tables, reset_sequences=True)
            conn.ops.execute_sql_flush(flush_sql)
            assert any(
                act == sqlite3.SQLITE_DELETE and tbl == W21Item._meta.db_table
                for act, tbl in flush_events
            )
            conn.connection.set_authorizer(None)
            assert W21Item.objects.using(alias).count() == 0
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_sqlite_execute_sql_flush_honors_monkey_patch_and_restores():
    alias = "w21_sq_flush_patch"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    orig_sq_flush = DjangoSQLiteDatabaseOperations.__dict__.get("execute_sql_flush")
    orig_base_flush = BaseDatabaseOperations.execute_sql_flush
    orig_sq_sql_flush = DjangoSQLiteDatabaseOperations.sql_flush
    try:
        conn = connections[alias]
        conn.ensure_connection()
        _ensure_tables(alias)
        tables = [m._meta.db_table for m in ALL_MODELS]

        # 1. Wrapper monkey-patch on DjangoSQLiteDatabaseOperations delegating back to original
        W21Item.objects.using(alias).create(label="a")
        seen_sql: list[list[str]] = []
        orig_method = DjangoSQLiteDatabaseOperations.execute_sql_flush

        def _wrapped_flush(self, sql_list):
            seen_sql.append(list(sql_list))
            return orig_method(self, sql_list)

        DjangoSQLiteDatabaseOperations.execute_sql_flush = _wrapped_flush
        flush_sql = conn.ops.sql_flush(no_style(), tables, reset_sequences=True)
        conn.ops.execute_sql_flush(flush_sql)
        assert len(seen_sql) == 1
        assert seen_sql[0] == list(flush_sql)
        assert W21Item.objects.using(alias).count() == 0

        # Empty sql_list still invokes monkey-patched parent method
        conn.ops.execute_sql_flush([])
        assert len(seen_sql) == 2
        assert seen_sql[1] == []

        # 2. Replacement monkey-patch that skips execution prevents Stochelo fast flush
        W21Item.objects.using(alias).create(label="kept")
        skipped: list[list[str]] = []

        def _noop_flush(self, sql_list):
            skipped.append(list(sql_list))

        DjangoSQLiteDatabaseOperations.execute_sql_flush = _noop_flush
        conn.ops.execute_sql_flush(flush_sql)
        assert len(skipped) == 1
        assert W21Item.objects.using(alias).count() == 1

        # Restore DjangoSQLiteDatabaseOperations.execute_sql_flush
        if orig_sq_flush is None:
            delattr(DjangoSQLiteDatabaseOperations, "execute_sql_flush")
        else:
            DjangoSQLiteDatabaseOperations.execute_sql_flush = orig_sq_flush

        # 3. unittest.mock.patch.object works (both plain mock and autospec=True)
        with patch.object(DjangoSQLiteDatabaseOperations, "execute_sql_flush") as mock_flush:
            conn.ops.execute_sql_flush(flush_sql)
            mock_flush.assert_called_once_with(flush_sql)
        assert W21Item.objects.using(alias).count() == 1

        with patch.object(
            DjangoSQLiteDatabaseOperations, "execute_sql_flush", autospec=True
        ) as mock_auto:
            conn.ops.execute_sql_flush(flush_sql)
            mock_auto.assert_called_once_with(conn.ops, flush_sql)

        # 4. Monkey-patch on BaseDatabaseOperations.execute_sql_flush is also honored
        base_seen: list[list[str]] = []

        def _base_wrapped(self, sql_list):
            base_seen.append(list(sql_list))
            return orig_base_flush(self, sql_list)

        BaseDatabaseOperations.execute_sql_flush = _base_wrapped
        conn.ops.execute_sql_flush(flush_sql)
        assert len(base_seen) == 1
        assert W21Item.objects.using(alias).count() == 0
        BaseDatabaseOperations.execute_sql_flush = orig_base_flush

        # 5. Monkey-patch on DjangoSQLiteDatabaseOperations.sql_flush works via inheritance
        sql_flush_called = False

        def _custom_sql_flush(self, style, tables_arg, *, reset_sequences=False, allow_cascade=False):
            nonlocal sql_flush_called
            sql_flush_called = True
            return orig_sq_sql_flush(
                self,
                style,
                tables_arg,
                reset_sequences=reset_sequences,
                allow_cascade=allow_cascade,
            )

        DjangoSQLiteDatabaseOperations.sql_flush = _custom_sql_flush
        _ = conn.ops.sql_flush(no_style(), tables, reset_sequences=False)
        assert sql_flush_called is True
        DjangoSQLiteDatabaseOperations.sql_flush = orig_sq_sql_flush

        # 6. After restoring, Stochelo's fast flush path is active again
        W21Item.objects.using(alias).create(label="fast-flush-check")
        fast_batch_calls: list[list[str]] = []
        session = conn._stochelo_rust_session
        assert session is not None

        class _SessionProxy:
            def __init__(self, inner):
                self._inner = inner

            @property
            def in_transaction(self):
                return self._inner.in_transaction

            def exec_sql_flush_batch(self, batch):
                fast_batch_calls.append(list(batch))
                return self._inner.exec_sql_flush_batch(batch)

        conn._stochelo_rust_session = _SessionProxy(session)
        try:
            conn.ops.execute_sql_flush(flush_sql)
        finally:
            conn._stochelo_rust_session = session
        assert len(fast_batch_calls) == 1
        assert W21Item.objects.using(alias).count() == 0
    finally:
        if orig_sq_flush is None:
            if "execute_sql_flush" in DjangoSQLiteDatabaseOperations.__dict__:
                delattr(DjangoSQLiteDatabaseOperations, "execute_sql_flush")
        else:
            DjangoSQLiteDatabaseOperations.execute_sql_flush = orig_sq_flush
        BaseDatabaseOperations.execute_sql_flush = orig_base_flush
        DjangoSQLiteDatabaseOperations.sql_flush = orig_sq_sql_flush
        _unregister_alias(alias)


def test_pg_execute_sql_flush_monkey_patch_unit():
    ops = RustPgOperations(connection=None)
    orig_pg_flush = DjangoPgDatabaseOperations.__dict__.get("execute_sql_flush")
    orig_pg_sql_flush = DjangoPgDatabaseOperations.sql_flush
    try:
        seen: list[tuple[object, list[str]]] = []

        def _custom_pg_flush(self, sql_list):
            seen.append((self, list(sql_list)))
            return "patched-pg"

        DjangoPgDatabaseOperations.execute_sql_flush = _custom_pg_flush
        res = ops.execute_sql_flush(['TRUNCATE "stochelo_w21_item";'])
        assert res == "patched-pg"
        assert seen == [(ops, ['TRUNCATE "stochelo_w21_item";'])]

        if orig_pg_flush is None:
            delattr(DjangoPgDatabaseOperations, "execute_sql_flush")
        else:
            DjangoPgDatabaseOperations.execute_sql_flush = orig_pg_flush

        with patch.object(
            DjangoPgDatabaseOperations, "execute_sql_flush", return_value="mock-pg"
        ) as mock_flush:
            assert ops.execute_sql_flush(['TRUNCATE "t";']) == "mock-pg"
            mock_flush.assert_called_once_with(['TRUNCATE "t";'])

        assert RustPgOperations.sql_flush is orig_pg_sql_flush
    finally:
        if orig_pg_flush is None:
            if "execute_sql_flush" in DjangoPgDatabaseOperations.__dict__:
                delattr(DjangoPgDatabaseOperations, "execute_sql_flush")
        else:
            DjangoPgDatabaseOperations.execute_sql_flush = orig_pg_flush
        DjangoPgDatabaseOperations.sql_flush = orig_pg_sql_flush


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_execute_sql_flush_honors_monkey_patch_and_restores_live():
    alias = "w21_pg_flush_patch"
    _register_alias(alias, _pg_settings_dict())
    conn = connections[alias]
    orig_pg_flush = DjangoPgDatabaseOperations.__dict__.get("execute_sql_flush")
    try:
        _drop_tables_pg(alias)
        _ensure_tables(alias)
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        assert session is not None
        tables = [m._meta.db_table for m in ALL_MODELS]

        # 1. Monkey-patch delegating back to original runs the patch and flushes data
        W21Item.objects.using(alias).create(label="pg-one")
        seen_sql: list[list[str]] = []
        orig_method = DjangoPgDatabaseOperations.execute_sql_flush

        def _wrapped_pg_flush(self, sql_list):
            seen_sql.append(list(sql_list))
            return orig_method(self, sql_list)

        DjangoPgDatabaseOperations.execute_sql_flush = _wrapped_pg_flush
        flush_sql = conn.ops.sql_flush(no_style(), tables, reset_sequences=True)
        conn.ops.execute_sql_flush(flush_sql)
        assert len(seen_sql) == 1
        assert seen_sql[0] == list(flush_sql)
        assert W21Item.objects.using(alias).count() == 0

        # 2. Restoring re-enables Stochelo's smart fast flush (preserves ddl_epoch & stmt cache)
        if orig_pg_flush is None:
            delattr(DjangoPgDatabaseOperations, "execute_sql_flush")
        else:
            DjangoPgDatabaseOperations.execute_sql_flush = orig_pg_flush

        with conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "stochelo_w21_item" WHERE "label" = %s', ["warm"])
            assert cur.fetchall() == []
        stmts_before = session.cached_stmt_count
        epoch_before = session.ddl_epoch

        W21Item.objects.using(alias).create(label="pg-two")
        conn.ops.execute_sql_flush(flush_sql)
        assert W21Item.objects.using(alias).count() == 0
        assert session.ddl_epoch == epoch_before
        assert session.cached_stmt_count >= stmts_before
        assert W21Item.objects.using(alias).create(label="pg-reset").id == 1
    finally:
        if orig_pg_flush is None:
            if "execute_sql_flush" in DjangoPgDatabaseOperations.__dict__:
                delattr(DjangoPgDatabaseOperations, "execute_sql_flush")
        else:
            DjangoPgDatabaseOperations.execute_sql_flush = orig_pg_flush
        _drop_tables_pg(alias)
        _unregister_alias(alias)


def test_sqlite_connection_created_signal_forwarding_single_fire():
    td = tempfile.TemporaryDirectory(prefix="stochelo_w21_sq_sig_")
    db_path = os.path.join(td.name, "sig_test.sqlite3")
    alias = "w21_sq_sig"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": db_path,
        },
    )

    any_events: list[tuple[type, object]] = []
    stochelo_events: list[tuple[type, object]] = []
    django_events: list[tuple[type, object]] = []
    weak_fn_events: list[object] = []
    weak_method_events: list[object] = []
    async_events: list[tuple[type, object]] = []

    def _on_any(sender, connection, **kwargs):
        if connection.alias == alias:
            any_events.append((sender, connection))

    def _on_stochelo(sender, connection, **kwargs):
        if connection.alias == alias:
            stochelo_events.append((sender, connection))

    def _on_django(sender, connection, **kwargs):
        if connection.alias == alias:
            django_events.append((sender, connection))

    def _on_weak(sender, connection, **kwargs):
        if connection.alias == alias:
            weak_fn_events.append(connection)

    class _Listener:
        def on_conn(self, sender, connection, **kwargs):
            if connection.alias == alias:
                weak_method_events.append(connection)

    async def _on_async(sender, connection, **kwargs):
        if connection.alias == alias:
            async_events.append((sender, connection))

    listener = _Listener()
    listener_ref = weakref.ref(listener)

    connection_created.connect(_on_any, sender=None, weak=False)
    connection_created.connect(_on_stochelo, sender=StocheloSQLiteDatabaseWrapper, weak=False)
    connection_created.connect(_on_django, sender=DjangoSQLiteDatabaseWrapper, weak=False)
    connection_created.connect(_on_weak, sender=DjangoSQLiteDatabaseWrapper, weak=True)
    connection_created.connect(listener.on_conn, sender=DjangoSQLiteDatabaseWrapper, weak=True)
    connection_created.connect(_on_async, sender=DjangoSQLiteDatabaseWrapper, weak=False)

    try:
        conn = connections[alias]
        conn.ensure_connection()

        assert any_events == [(StocheloSQLiteDatabaseWrapper, conn)]
        assert stochelo_events == [(StocheloSQLiteDatabaseWrapper, conn)]
        assert django_events == [(DjangoSQLiteDatabaseWrapper, conn)]
        assert weak_fn_events == [conn]
        assert weak_method_events == [conn]
        assert async_events == [(DjangoSQLiteDatabaseWrapper, conn)]

        # Disconnect parent-sender receiver and GC weak bound-method listener, then reconnect
        assert connection_created.disconnect(_on_django, sender=DjangoSQLiteDatabaseWrapper) is True
        del listener
        gc.collect()
        assert listener_ref() is None

        conn.close()
        any_events.clear()
        stochelo_events.clear()
        django_events.clear()
        weak_fn_events.clear()
        weak_method_events.clear()
        async_events.clear()

        conn.ensure_connection()
        assert len(any_events) == 1
        assert len(stochelo_events) == 1
        assert django_events == []
        assert len(weak_fn_events) == 1
        assert weak_method_events == []
        assert len(async_events) == 1
    finally:
        connection_created.disconnect(_on_any, sender=None)
        connection_created.disconnect(_on_stochelo, sender=StocheloSQLiteDatabaseWrapper)
        connection_created.disconnect(_on_django, sender=DjangoSQLiteDatabaseWrapper)
        connection_created.disconnect(_on_weak, sender=DjangoSQLiteDatabaseWrapper)
        connection_created.disconnect(_on_async, sender=DjangoSQLiteDatabaseWrapper)
        _unregister_alias(alias)
        td.cleanup()


def test_sqlite_end_to_end_signal_authorizer_and_flush_hook_integration():
    alias = "w21_sq_e2e_hooks"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    touched_tables: set[str] = set()
    flushed_batches: list[list[str]] = []
    orig_sq_flush = DjangoSQLiteDatabaseOperations.__dict__.get("execute_sql_flush")
    orig_method = DjangoSQLiteDatabaseOperations.execute_sql_flush

    def _track_writes(action, arg1, arg2, db_name, accessor):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) and arg1:
            touched_tables.add(arg1)
        return sqlite3.SQLITE_OK

    def _install_authorizer(sender, connection, **kwargs):
        if connection.alias == alias:
            connection.connection.set_authorizer(_track_writes)

    def _selective_flush(self, sql_list):
        if self.connection.alias == alias:
            filtered = [
                stmt
                for stmt in sql_list
                if any(f'"{tbl}"' in stmt for tbl in touched_tables)
            ]
            flushed_batches.append(filtered)
            return orig_method(self, filtered)
        return orig_method(self, sql_list)

    connection_created.connect(
        _install_authorizer, sender=DjangoSQLiteDatabaseWrapper, weak=False
    )
    DjangoSQLiteDatabaseOperations.execute_sql_flush = _selective_flush
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            conn = connections[alias]
            conn.ensure_connection()
            _ensure_tables(alias)
            touched_tables.clear()

            # Re-install authorizer to simulate per-test reset before direct-wire write
            conn.connection.set_authorizer(_track_writes)
            W21Item.objects.using(alias).create(label="only-item-touched")
            assert W21Item._meta.db_table in touched_tables
            assert W21Tag._meta.db_table not in touched_tables

            tables = [m._meta.db_table for m in ALL_MODELS]
            flush_sql = conn.ops.sql_flush(no_style(), tables, reset_sequences=False)
            conn.ops.execute_sql_flush(flush_sql)
            assert len(flushed_batches) == 1
            assert any(W21Item._meta.db_table in s for s in flushed_batches[0])
            assert not any(W21Tag._meta.db_table in s for s in flushed_batches[0])
            assert W21Item.objects.using(alias).count() == 0
    finally:
        connection_created.disconnect(
            _install_authorizer, sender=DjangoSQLiteDatabaseWrapper
        )
        if orig_sq_flush is None:
            if "execute_sql_flush" in DjangoSQLiteDatabaseOperations.__dict__:
                delattr(DjangoSQLiteDatabaseOperations, "execute_sql_flush")
        else:
            DjangoSQLiteDatabaseOperations.execute_sql_flush = orig_sq_flush
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_connection_created_signal_forwarding_single_fire():
    alias = "w21_pg_sig"
    _register_alias(alias, _pg_settings_dict())

    any_events: list[tuple[type, object]] = []
    stochelo_events: list[tuple[type, object]] = []
    django_events: list[tuple[type, object]] = []
    weak_fn_events: list[object] = []
    weak_method_events: list[object] = []
    async_events: list[tuple[type, object]] = []

    def _on_any(sender, connection, **kwargs):
        if connection.alias == alias:
            any_events.append((sender, connection))

    def _on_stochelo(sender, connection, **kwargs):
        if connection.alias == alias:
            stochelo_events.append((sender, connection))

    def _on_django(sender, connection, **kwargs):
        if connection.alias == alias:
            django_events.append((sender, connection))

    def _on_weak(sender, connection, **kwargs):
        if connection.alias == alias:
            weak_fn_events.append(connection)

    class _Listener:
        def on_conn(self, sender, connection, **kwargs):
            if connection.alias == alias:
                weak_method_events.append(connection)

    async def _on_async(sender, connection, **kwargs):
        if connection.alias == alias:
            async_events.append((sender, connection))

    listener = _Listener()
    listener_ref = weakref.ref(listener)

    connection_created.connect(_on_any, sender=None, weak=False)
    connection_created.connect(_on_stochelo, sender=StocheloPgDatabaseWrapper, weak=False)
    connection_created.connect(_on_django, sender=DjangoPgDatabaseWrapper, weak=False)
    connection_created.connect(_on_weak, sender=DjangoPgDatabaseWrapper, weak=True)
    connection_created.connect(listener.on_conn, sender=DjangoPgDatabaseWrapper, weak=True)
    connection_created.connect(_on_async, sender=DjangoPgDatabaseWrapper, weak=False)

    try:
        conn = connections[alias]
        conn.ensure_connection()

        assert any_events == [(StocheloPgDatabaseWrapper, conn)]
        assert stochelo_events == [(StocheloPgDatabaseWrapper, conn)]
        assert django_events == [(DjangoPgDatabaseWrapper, conn)]
        assert weak_fn_events == [conn]
        assert weak_method_events == [conn]
        assert async_events == [(DjangoPgDatabaseWrapper, conn)]

        assert connection_created.disconnect(_on_django, sender=DjangoPgDatabaseWrapper) is True
        del listener
        gc.collect()
        assert listener_ref() is None

        conn.close()
        any_events.clear()
        stochelo_events.clear()
        django_events.clear()
        weak_fn_events.clear()
        weak_method_events.clear()
        async_events.clear()

        conn.ensure_connection()
        assert len(any_events) == 1
        assert len(stochelo_events) == 1
        assert django_events == []
        assert len(weak_fn_events) == 1
        assert weak_method_events == []
        assert len(async_events) == 1
    finally:
        connection_created.disconnect(_on_any, sender=None)
        connection_created.disconnect(_on_stochelo, sender=StocheloPgDatabaseWrapper)
        connection_created.disconnect(_on_django, sender=DjangoPgDatabaseWrapper)
        connection_created.disconnect(_on_weak, sender=DjangoPgDatabaseWrapper)
        connection_created.disconnect(_on_async, sender=DjangoPgDatabaseWrapper)
        _unregister_alias(alias)
