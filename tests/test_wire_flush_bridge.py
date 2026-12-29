from contextlib import closing, contextmanager
import os
import sqlite3

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

_ACTIVE_ROUTED_DB: str | None = None


class _ScopedTestDbRouter:
    def db_for_read(self, model, **hints):
        return _ACTIVE_ROUTED_DB

    def db_for_write(self, model, **hints):
        return _ACTIVE_ROUTED_DB

    def allow_relation(self, obj1, obj2, **hints):
        return True


if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-wire-flush-bridge-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        DATABASE_ROUTERS=[_ScopedTestDbRouter()],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.management.color import no_style
from django.db import NotSupportedError, ProgrammingError, connections, models
import django.db.backends.postgresql.base  # noqa: F401
from django.db.backends.postgresql.introspection import (
    DatabaseIntrospection as DjangoPgDatabaseIntrospection,
)
from django.db.models import Exists, OuterRef
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo._native import pg_needs_client_side_binding
from stochelo.backends.postgresql.base import _parse_simple_truncate_sql


@contextmanager
def _route_db(alias: str):
    global _ACTIVE_ROUTED_DB
    prev = _ACTIVE_ROUTED_DB
    _ACTIVE_ROUTED_DB = alias
    try:
        yield
    finally:
        _ACTIVE_ROUTED_DB = prev


class W19Parent(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_parent"
        ordering = ["id"]


class W19Child(models.Model):
    parent = models.ForeignKey(W19Parent, on_delete=models.CASCADE, related_name="children")
    code = models.CharField(max_length=64)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_child"
        ordering = ["id"]


class W19Orphan(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_orphan"
        ordering = ["id"]


ALL_MODELS = [W19Parent, W19Child, W19Orphan]


def _configure_unified_sqlite(alias: str, name: str = ":memory:") -> None:
    cfg = {
        "ENGINE": "stochelo.backends.sqlite3",
        "NAME": name,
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
    }
    if alias in connections.databases:
        connections[alias].close()
    connections.databases[alias] = cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _pg_settings_dict(options: dict | None = None) -> dict:
    return {
        "ENGINE": "stochelo.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": dict(options or {}),
        "TIME_ZONE": None,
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


def _configure_unified_pg(alias: str, options: dict | None = None) -> None:
    cfg = _pg_settings_dict(options=options)
    if alias in connections.databases:
        connections[alias].close()
    connections.databases[alias] = cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _ensure_tables(alias: str) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as ed:
        for model in ALL_MODELS:
            if model._meta.db_table not in existing:
                ed.create_model(model)
                existing.add(model._meta.db_table)


def _clear_tables(alias: str) -> None:
    for model in reversed(ALL_MODELS):
        model._base_manager.using(alias).all().delete()


def test_sqlite_shared_memory_interop_bridge():
    uri = "file:test_w19_shm_bridge?mode=memory&cache=shared"
    alias1 = "w19_sqlite_shm_1"
    alias2 = "w19_sqlite_shm_2"

    with closing(sqlite3.connect(uri, uri=True)) as stdlib_conn:
        stdlib_conn.execute(
            "CREATE TABLE shm_items (id INTEGER PRIMARY KEY, label TEXT NOT NULL)"
        )
        stdlib_conn.executemany(
            "INSERT INTO shm_items (id, label) VALUES (?, ?)",
            [(1, "alpha"), (2, "beta")],
        )
        stdlib_conn.commit()

        _configure_unified_sqlite(alias1, name=uri)
        _configure_unified_sqlite(alias2, name=uri)
        try:
            conn1 = connections[alias1]
            with conn1.cursor() as cur:
                cur.execute("SELECT id, label FROM shm_items ORDER BY id")
                assert cur.fetchall() == [(1, "alpha"), (2, "beta")]
                cur.execute("INSERT INTO shm_items (id, label) VALUES (3, 'gamma')")

            conn2 = connections[alias2]
            with conn2.cursor() as cur:
                cur.execute("SELECT id, label FROM shm_items ORDER BY id")
                assert cur.fetchall() == [(1, "alpha"), (2, "beta"), (3, "gamma")]
        finally:
            connections[alias1].close()
            connections[alias2].close()


def test_sqlite_shared_memory_empty_stays_empty():
    uri = "file:test_w19_shm_empty?mode=memory&cache=shared"
    alias = "w19_sqlite_shm_empty"
    _configure_unified_sqlite(alias, name=uri)
    try:
        conn = connections[alias]
        conn.ensure_connection()
        assert conn._stochelo_rust_session.is_empty_schema() is True
    finally:
        connections[alias].close()


def test_sqlite_execute_sql_flush_batch_and_debug_fallback():
    alias = "w19_sqlite_flush"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)
    try:
        p = W19Parent.objects.using(alias).create(name="p1")
        W19Child.objects.using(alias).create(parent=p, code="c1", score=10)
        W19Orphan.objects.using(alias).create(label="o1")

        conn = connections[alias]
        tables = [m._meta.db_table for m in ALL_MODELS]
        sql_list = conn.ops.sql_flush(no_style(), tables, reset_sequences=False)
        with conn.constraint_checks_disabled():
            conn.ops.execute_sql_flush(sql_list)
        assert W19Parent.objects.using(alias).count() == 0
        assert W19Child.objects.using(alias).count() == 0
        assert W19Orphan.objects.using(alias).count() == 0

        W19Orphan.objects.using(alias).create(label="o2")
        with CaptureQueriesContext(conn) as ctx:
            with conn.constraint_checks_disabled():
                conn.ops.execute_sql_flush(sql_list)
        assert any("DELETE FROM" in q["sql"] for q in ctx.captured_queries)
        assert W19Orphan.objects.using(alias).count() == 0
    finally:
        connections[alias].close()


def test_not_exists_sql_parity_sqlite():
    alias = "w19_sqlite_not_exists"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    p1 = W19Parent.objects.using(alias).create(name="has_high")
    p2 = W19Parent.objects.using(alias).create(name="only_low")
    p3 = W19Parent.objects.using(alias).create(name="no_children")
    W19Child.objects.using(alias).create(parent=p1, code="hi", score=100)
    W19Child.objects.using(alias).create(parent=p2, code="lo", score=5)

    def _run_queries():
        non_empty_subq = W19Child.objects.using(alias).filter(
            parent=OuterRef("pk"), score__gte=50
        )
        non_empty_res = list(
            W19Parent.objects.using(alias)
            .filter(~Exists(non_empty_subq))
            .order_by("id")
            .values_list("name", flat=True)
        )
        empty_subq = W19Child.objects.using(alias).none()
        empty_res = list(
            W19Parent.objects.using(alias)
            .filter(~Exists(empty_subq))
            .order_by("id")
            .values_list("name", flat=True)
        )
        empty_in_subq = W19Child.objects.using(alias).filter(
            parent=OuterRef("pk"), id__in=[]
        )
        empty_in_res = list(
            W19Parent.objects.using(alias)
            .filter(~Exists(empty_in_subq))
            .order_by("id")
            .values_list("name", flat=True)
        )
        return non_empty_res, empty_res, empty_in_res

    stochelo.uninstall()
    with _route_db(alias):
        stock_non_empty, stock_empty, stock_empty_in = _run_queries()

    stochelo.install()
    stochelo.enable_direct_driver()
    try:
        conn = connections[alias]
        with _route_db(alias), CaptureQueriesContext(conn) as ctx:
            native_non_empty, native_empty, native_empty_in = _run_queries()

        assert native_non_empty == stock_non_empty == ["only_low", "no_children"]
        assert native_empty == stock_empty == ["has_high", "only_low", "no_children"]
        assert native_empty_in == stock_empty_in == ["has_high", "only_low", "no_children"]
        assert p3.name == "no_children"

        sqls = [q["sql"] for q in ctx.captured_queries]
        assert any("NOT EXISTS(" in s for s in sqls), sqls
        assert all("NOT (EXISTS(" not in s for s in sqls), sqls
        assert all("NOT 1 = 0" not in s for s in sqls), sqls
        assert len(sqls) == 3
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_rust_pg_client_side_binding_and_truncate_parser_unit():
    assert pg_needs_client_side_binding("CREATE FUNCTION pg_temp.f() AS $$ BEGIN END; $$")
    assert pg_needs_client_side_binding("/* comment */ EXPLAIN (FORMAT JSON) EXECUTE q (%s)")
    assert pg_needs_client_side_binding("-- line\nDO $$ BEGIN PERFORM %s; END; $$")
    assert pg_needs_client_side_binding("SELECT 1; SELECT %s")
    assert pg_needs_client_side_binding("SELECT $body$hello$body$")
    assert not pg_needs_client_side_binding('SELECT "id" FROM "tbl" WHERE "x" = %s')
    assert not pg_needs_client_side_binding("SELECT '$100' AS price WHERE id = %s")
    assert not pg_needs_client_side_binding("SELECT 1; -- trailing comment")

    assert _parse_simple_truncate_sql('TRUNCATE "a", "b";') == (["a", "b"], False)
    assert _parse_simple_truncate_sql('TRUNCATE "a", "b" CASCADE;') == (["a", "b"], True)
    assert _parse_simple_truncate_sql('TRUNCATE "a""b";') == (['a"b'], False)
    assert _parse_simple_truncate_sql('TRUNCATE "a", "b" RESTART IDENTITY;') is None
    assert _parse_simple_truncate_sql('TRUNCATE "a", "b" RESTART IDENTITY CASCADE;') is None
    assert _parse_simple_truncate_sql('TRUNCATE "public"."a";') is None
    assert _parse_simple_truncate_sql('TRUNCATE "a"; SELECT 1;') is None


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_clear_stmts_preservation_and_ddl_invalidation():
    alias = "w19_pg_clear_stmts"
    _configure_unified_pg(alias)
    _ensure_tables(alias)
    _clear_tables(alias)
    try:
        conn = connections[alias]
        conn.ensure_connection()
        session = conn._stochelo_rust_session

        with conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "stochelo_w19_orphan" WHERE "label" = %s', ["warm"])
            assert cur.fetchall() == []
            cur.execute('SELECT "id" FROM "stochelo_w19_parent" WHERE "name" = %s', ["warm"])
            assert cur.fetchall() == []

        warmed = session.cached_stmt_count
        assert warmed >= 2

        with conn.cursor() as cur:
            cur.execute(
                'BEGIN; LOCK TABLE "stochelo_w19_orphan" IN ACCESS EXCLUSIVE MODE; '
                'SET CONSTRAINTS ALL DEFERRED; '
                'DELETE FROM "stochelo_w19_orphan"; COMMIT;'
            )
            cur.execute('DELETE FROM "stochelo_w19_child"; DELETE FROM "stochelo_w19_parent";')
            cur.execute('TRUNCATE "stochelo_w19_orphan";')
            assert cur.rowcount == -1
            assert cur.description is None

        assert session.cached_stmt_count == warmed

        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE w19_temp_ddl (id int)")
            assert cur.rowcount == -1
            assert cur.description is None
            cur.execute("SELECT 1; ALTER TABLE w19_temp_ddl ADD COLUMN note text;")

        assert session.cached_stmt_count == 0

        with conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "stochelo_w19_orphan" WHERE "label" = %s', ["warm2"])
        assert session.cached_stmt_count >= 1

        with conn.cursor() as cur:
            cur.execute("BEGIN; DROP TABLE w19_temp_ddl; COMMIT;")
        assert session.cached_stmt_count == 0
    finally:
        connections[alias].close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_smart_flush_and_fallbacks():
    alias = "w19_pg_flush"
    _configure_unified_pg(alias)
    _ensure_tables(alias)
    _clear_tables(alias)
    conn = connections[alias]
    conn.ensure_connection()
    session = conn._stochelo_rust_session
    tables = [m._meta.db_table for m in ALL_MODELS]
    trig_table = "stochelo_w19_trig_tbl"
    trig_log = "stochelo_w19_trig_log"

    try:
        with conn.cursor() as cur:
            cur.execute('SELECT "id" FROM "stochelo_w19_orphan" WHERE "label" = %s', ["keep"])
        stmts_before = session.cached_stmt_count
        assert stmts_before >= 1

        p = W19Parent.objects.using(alias).create(name="parent-1")
        W19Child.objects.using(alias).create(parent=p, code="child-1", score=42)

        epoch_before = session.ddl_epoch
        sql_list = conn.ops.sql_flush(
            no_style(), tables, reset_sequences=False, allow_cascade=False
        )
        conn.ops.execute_sql_flush(sql_list)
        assert W19Parent.objects.using(alias).count() == 0
        assert W19Child.objects.using(alias).count() == 0
        assert W19Orphan.objects.using(alias).count() == 0
        assert session.cached_stmt_count >= stmts_before
        assert session.ddl_epoch == epoch_before

        conn.ops.execute_sql_flush(sql_list)
        assert W19Parent.objects.using(alias).count() == 0

        p2 = W19Parent.objects.using(alias).create(name="parent-2")
        W19Child.objects.using(alias).create(parent=p2, code="child-2", score=7)
        with pytest.raises(NotSupportedError):
            conn.ops.execute_sql_flush([f'TRUNCATE "{W19Parent._meta.db_table}";'])
        assert W19Parent.objects.using(alias).count() == 1

        conn.ops.execute_sql_flush([f'TRUNCATE "{W19Parent._meta.db_table}" CASCADE;'])
        assert W19Parent.objects.using(alias).count() == 0
        assert W19Child.objects.using(alias).count() == 0

        o1 = W19Orphan.objects.using(alias).create(label="seq-1")
        o2 = W19Orphan.objects.using(alias).create(label="seq-2")
        assert o2.id > o1.id
        reset_sql = conn.ops.sql_flush(
            no_style(), [W19Orphan._meta.db_table], reset_sequences=True, allow_cascade=False
        )
        conn.ops.execute_sql_flush(reset_sql)
        assert W19Orphan.objects.using(alias).count() == 0
        o3 = W19Orphan.objects.using(alias).create(label="seq-reset")
        assert o3.id == 1

        with conn.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{trig_table}", "{trig_log}" CASCADE')
            cur.execute(f'CREATE TABLE "{trig_log}" (event text NOT NULL)')
            cur.execute(f'CREATE TABLE "{trig_table}" (id serial PRIMARY KEY, val text)')
            cur.execute(
                f"""
                CREATE OR REPLACE FUNCTION stochelo_w19_log_trig()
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
                CREATE TRIGGER w19_on_truncate
                AFTER TRUNCATE ON "{trig_table}"
                FOR EACH STATEMENT
                EXECUTE FUNCTION stochelo_w19_log_trig()
                """
            )
            cur.execute(
                f"""
                CREATE TRIGGER w19_on_delete
                AFTER DELETE ON "{trig_table}"
                FOR EACH ROW
                EXECUTE FUNCTION stochelo_w19_log_trig()
                """
            )
            cur.execute(f'INSERT INTO "{trig_table}" (val) VALUES (%s)', ["row1"])

        conn.ops.execute_sql_flush([f'TRUNCATE "{trig_table}";'])
        with conn.cursor() as cur:
            cur.execute(f'SELECT count(*) FROM "{trig_table}"')
            assert cur.fetchone()[0] == 0
            cur.execute(f'SELECT event FROM "{trig_log}"')
            assert cur.fetchall() == [("TRUNCATE",)]

        W19Orphan.objects.using(alias).create(label="debug-check")
        with CaptureQueriesContext(conn) as ctx:
            conn.ops.execute_sql_flush([f'TRUNCATE "{W19Orphan._meta.db_table}";'])
        assert any("TRUNCATE" in q["sql"] for q in ctx.captured_queries)
        assert W19Orphan.objects.using(alias).count() == 0

        with pytest.raises(ProgrammingError):
            with conn.wrap_database_errors:
                session.exec_sql_flush_batch(['DELETE FROM "stochelo_w19_no_such_table"'])
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{trig_table}", "{trig_log}" CASCADE')
            cur.execute("DROP FUNCTION IF EXISTS stochelo_w19_log_trig()")
        connections[alias].close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
def test_pg18_column_nullability_stays_out_of_constraints(engine):
    alias = f"pg18_constraints_{engine.split('.')[0]}"
    _configure_unified_pg(alias)
    connections.databases[alias]["ENGINE"] = engine
    conn = connections[alias]
    table = "stochelo_pg18_constraints"
    original = DjangoPgDatabaseIntrospection.get_constraints

    def constraints():
        with conn.cursor() as cursor:
            return conn.introspection.get_constraints(cursor, table)

    try:
        if conn.pg_version < 180000:
            pytest.skip("PostgreSQL 18 stores NOT NULL in pg_constraint")
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TEMP TABLE "{table}" (
                    id integer PRIMARY KEY,
                    code text CONSTRAINT required_code NOT NULL UNIQUE,
                    score integer,
                    span int4range,
                    CONSTRAINT score_not_null CHECK (score >= 0),
                    CONSTRAINT no_overlap EXCLUDE USING gist (span WITH &&)
                )
                """
            )

        baseline = constraints()
        with stochelo.patch_django():
            result = constraints()
            assert set(result) == {
                f"{table}_pkey",
                f"{table}_code_key",
                "score_not_null",
                "no_overlap",
            }
            assert result["score_not_null"]["check"]
            assert result["no_overlap"]["columns"] == ["span"]
            with CaptureQueriesContext(conn) as queries:
                assert constraints() == result
            assert len(queries) == 2
            with conn.cursor() as cursor:
                fields = conn.introspection.get_table_description(cursor, table)
            assert not next(field for field in fields if field.name == "code").null_ok
            stochelo.set_enabled(False)
            try:
                assert constraints() == baseline
            finally:
                stochelo.set_enabled(True)

        assert DjangoPgDatabaseIntrospection.get_constraints is original
        assert constraints() == baseline
    finally:
        conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
@pytest.mark.parametrize("prepare_threshold", [0, None])
def test_pg_introspect_constraints_and_table_names_parity(prepare_threshold):
    alias = f"w19_pg_introspect_{prepare_threshold}"
    _configure_unified_pg(alias, options={"prepare_threshold": prepare_threshold})
    conn = connections[alias]
    parent_tbl = "stochelo_w19_intr_parent"
    tbl = "stochelo_w19_intr_child"
    view_name = "stochelo_w19_intr_view"

    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP VIEW IF EXISTS "{view_name}"')
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}", "{parent_tbl}" CASCADE')
            cur.execute(
                f'CREATE TABLE "{parent_tbl}" (id serial PRIMARY KEY, slug text UNIQUE NOT NULL)'
            )
            cur.execute(
                f"""
                CREATE TABLE "{tbl}" (
                    id serial PRIMARY KEY,
                    parent_id integer NOT NULL REFERENCES "{parent_tbl}" (id) DEFERRABLE INITIALLY DEFERRED,
                    code text NOT NULL,
                    label text NOT NULL,
                    score integer NOT NULL,
                    CONSTRAINT w19_intr_code_uniq UNIQUE (code),
                    CONSTRAINT w19_intr_pair_uniq UNIQUE (parent_id, label),
                    CONSTRAINT w19_intr_score_chk CHECK (score >= 0)
                )
                """
            )
            cur.execute(f'CREATE INDEX w19_intr_code_idx ON "{tbl}" (code)')
            cur.execute(f'CREATE INDEX w19_intr_score_desc_idx ON "{tbl}" (score DESC)')
            cur.execute(f'CREATE INDEX w19_intr_expr_idx ON "{tbl}" (LOWER(code))')
            cur.execute(
                f'CREATE INDEX w19_intr_fill_idx ON "{tbl}" (label) WITH (fillfactor = 70)'
            )
            cur.execute(f'CREATE INDEX w19_intr_custom_btree ON "{tbl}" (label)')
            cur.execute(f'CREATE INDEX w19_intr_hash_idx ON "{tbl}" USING hash (code)')
            cur.execute(f'CREATE VIEW "{view_name}" AS SELECT id, code FROM "{tbl}"')

        stock_introspection = DjangoPgDatabaseIntrospection(conn)
        with conn.cursor() as cur:
            native_constraints = conn.introspection.get_constraints(cur, tbl)
            stock_constraints = stock_introspection.get_constraints(cur, tbl)
            assert native_constraints == stock_constraints

            native_constraints_warm = conn.introspection.get_constraints(cur, tbl)
            assert native_constraints_warm == stock_constraints

            assert native_constraints[f"{tbl}_pkey"]["primary_key"] is True
            assert native_constraints["w19_intr_code_uniq"]["unique"] is True
            assert native_constraints["w19_intr_score_chk"]["check"] is True
            assert native_constraints["w19_intr_code_idx"]["type"] == "idx"
            assert native_constraints["w19_intr_score_desc_idx"]["orders"] == ["DESC"]
            assert native_constraints["w19_intr_expr_idx"]["columns"] == []
            assert native_constraints["w19_intr_expr_idx"]["definition"] is not None
            assert native_constraints["w19_intr_fill_idx"]["options"] == ["fillfactor=70"]
            assert native_constraints["w19_intr_fill_idx"]["type"] == "btree"
            assert native_constraints["w19_intr_custom_btree"]["type"] == "btree"
            assert native_constraints["w19_intr_hash_idx"]["type"] == "hash"
            assert native_constraints["w19_intr_hash_idx"]["orders"] == []

            native_empty = conn.introspection.get_constraints(cur, "stochelo_w19_missing_tbl")
            stock_empty = stock_introspection.get_constraints(cur, "stochelo_w19_missing_tbl")
            assert native_empty == stock_empty == {}

            native_list = sorted(conn.introspection.get_table_list(cur))
            stock_list = sorted(stock_introspection.get_table_list(cur))
            assert native_list == stock_list

        assert conn.introspection.table_names(include_views=False) == (
            stock_introspection.table_names(include_views=False)
        )
        assert conn.introspection.table_names(include_views=True) == (
            stock_introspection.table_names(include_views=True)
        )
        assert tbl in conn.introspection.table_names(include_views=False)
        assert view_name not in conn.introspection.table_names(include_views=False)
        assert view_name in conn.introspection.table_names(include_views=True)
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP VIEW IF EXISTS "{view_name}"')
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}", "{parent_tbl}" CASCADE')
        connections[alias].close()
