import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import datetime
import json
import os
import sqlite3
import tempfile
import threading
from unittest.mock import patch
import uuid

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
        SECRET_KEY="stochelo-wave18-prod-fixes-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        DATABASE_ROUTERS=[_ScopedTestDbRouter()],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import OperationalError, connections, models, transaction
from django.db.models import Prefetch
from django.utils import timezone
import pytest

import stochelo
from stochelo.backends.postgresql.base import _needs_pg_client_side_binding


@contextmanager
def _route_db(alias: str):
    global _ACTIVE_ROUTED_DB
    prev = _ACTIVE_ROUTED_DB
    _ACTIVE_ROUTED_DB = alias
    try:
        yield
    finally:
        _ACTIVE_ROUTED_DB = prev


class W18Source(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_source"
        ordering = ["id"]


class W18Node(models.Model):
    name = models.CharField(max_length=64)
    sources = models.ManyToManyField(W18Source, related_name="nodes", blank=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_node"
        ordering = ["id"]


class W18Note(models.Model):
    node = models.ForeignKey(W18Node, on_delete=models.CASCADE, related_name="notes")
    body = models.CharField(max_length=128)
    cited_nodes = models.ManyToManyField(W18Node, related_name="cited_by_notes", blank=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_note"
        ordering = ["id"]


class W18CyclicManagerA(models.Manager):
    def get_queryset(self):
        return super().get_queryset().prefetch_related("b_items")


class W18CyclicManagerB(models.Manager):
    def get_queryset(self):
        return super().get_queryset().prefetch_related("a_parent")


class W18CyclicA(models.Model):
    title = models.CharField(max_length=64)
    objects = W18CyclicManagerA()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_cyclic_a"
        ordering = ["id"]


class W18CyclicB(models.Model):
    a_parent = models.ForeignKey(W18CyclicA, on_delete=models.CASCADE, related_name="b_items")
    title = models.CharField(max_length=64)
    objects = W18CyclicManagerB()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_cyclic_b"
        ordering = ["id"]


class W18TimedRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_timed_record"


class W18LockTarget(models.Model):
    code = models.CharField(max_length=32, unique=True)
    counter = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_lock_target"


class W18LockDetail(models.Model):
    target = models.OneToOneField(
        W18LockTarget, on_delete=models.CASCADE, related_name="detail"
    )
    status = models.CharField(max_length=32, default="open")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w18_lock_detail"


ALL_MODELS = [
    W18Source,
    W18Node,
    W18Note,
    W18CyclicA,
    W18CyclicB,
    W18TimedRecord,
    W18LockTarget,
    W18LockDetail,
]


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


def _pg_settings_dict() -> dict:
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
        "OPTIONS": {},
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


def _configure_unified_pg(alias: str) -> None:
    cfg = _pg_settings_dict()
    if alias in connections.databases:
        connections[alias].close()
    connections.databases[alias] = cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _build_depth4_prefetch_queryset(alias: str):
    sources_qs = W18Source.objects.using(alias).all().order_by("id")
    nested_cited_qs = (
        W18Node.objects.using(alias)
        .only("id")
        .prefetch_related(
            Prefetch("sources", queryset=sources_qs, to_attr="prefetched_sources")
        )
    )
    nested_notes_qs = (
        W18Note.objects.using(alias)
        .only("id", "node_id")
        .order_by("id")
        .prefetch_related(
            Prefetch(
                "cited_nodes",
                queryset=nested_cited_qs,
                to_attr="prefetched_cited",
            )
        )
    )
    cited_qs = (
        W18Node.objects.using(alias)
        .only("id")
        .prefetch_related(
            Prefetch("sources", queryset=sources_qs, to_attr="prefetched_sources"),
            Prefetch("notes", queryset=nested_notes_qs, to_attr="prefetched_notes"),
        )
    )
    top_notes_qs = (
        W18Note.objects.using(alias)
        .order_by("id")
        .prefetch_related(
            Prefetch("cited_nodes", queryset=cited_qs, to_attr="prefetched_cited")
        )
    )
    return (
        W18Node.objects.using(alias)
        .order_by("id")
        .prefetch_related(
            Prefetch("notes", queryset=top_notes_qs, to_attr="prefetched_notes"),
            Prefetch("sources", queryset=sources_qs, to_attr="prefetched_sources"),
        )
    )


def _extract_flattened_source_labels(nodes: list[W18Node]) -> list[tuple[str, list[str]]]:
    out = []
    for node in nodes:
        labels: list[str] = []
        seen: set[int] = set()
        for src in getattr(node, "prefetched_sources", []):
            if src.id not in seen:
                seen.add(src.id)
                labels.append(src.label)
        for note in getattr(node, "prefetched_notes", []):
            for cited in getattr(note, "prefetched_cited", []):
                for src in getattr(cited, "prefetched_sources", []):
                    if src.id not in seen:
                        seen.add(src.id)
                        labels.append(src.label)
                for nested_note in getattr(cited, "prefetched_notes", []):
                    for nested_cited in getattr(nested_note, "prefetched_cited", []):
                        for src in getattr(nested_cited, "prefetched_sources", []):
                            if src.id not in seen:
                                seen.add(src.id)
                                labels.append(src.label)
        out.append((node.name, labels))
    return out


def _seed_nested_graph(alias: str) -> None:
    s_direct = W18Source.objects.using(alias).create(label="direct-src")
    s_nested = W18Source.objects.using(alias).create(label="nested-src")
    s_root = W18Source.objects.using(alias).create(label="root-src")

    leaf = W18Node.objects.using(alias).create(name="leaf")
    leaf.sources.add(s_nested)

    mid = W18Node.objects.using(alias).create(name="mid")
    mid.sources.add(s_direct)
    mid_note = W18Note.objects.using(alias).create(node=mid, body="cites leaf")
    mid_note.cited_nodes.add(leaf)

    root = W18Node.objects.using(alias).create(name="root")
    root.sources.add(s_root)
    root_note = W18Note.objects.using(alias).create(node=root, body="cites mid")
    root_note.cited_nodes.add(mid)


def test_nested_explicit_prefetch_reusing_edges_sqlite():
    alias = "w18_sqlite_nested"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)
    _seed_nested_graph(alias)

    stochelo.uninstall()
    with _route_db(alias):
        stock_rows = list(_build_depth4_prefetch_queryset(alias))
        stock_result = _extract_flattened_source_labels(stock_rows)

    stochelo.install()
    stochelo.enable_direct_driver()
    stochelo.reset_telemetry()
    try:
        with _route_db(alias):
            native_rows = list(_build_depth4_prefetch_queryset(alias))
            native_result = _extract_flattened_source_labels(native_rows)
        assert native_result == stock_result
        root_entry = dict(native_result)["root"]
        assert root_entry == ["root-src", "direct-src", "nested-src"]
        tel = stochelo.get_telemetry()
        assert tel.fallback_executions == 0
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_auto_manager_cyclic_prefetch_still_terminates_sqlite():
    alias = "w18_sqlite_cyclic"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    a = W18CyclicA.objects.using(alias).create(title="parent")
    W18CyclicB.objects.using(alias).create(a_parent=a, title="child-1")
    W18CyclicB.objects.using(alias).create(a_parent=a, title="child-2")

    stochelo.install()
    stochelo.enable_direct_driver()
    try:
        with _route_db(alias):
            rows = list(W18CyclicA.objects.using(alias).all())
        assert len(rows) == 1
        assert [b.title for b in rows[0].b_items.all()] == ["child-1", "child-2"]
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_bulk_create_auto_now_add_strictly_monotonic_and_respects_frozen_clock():
    alias = "w18_sqlite_bulk_ts"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    stochelo.install()
    stochelo.enable_direct_driver()
    try:
        with _route_db(alias):
            before = timezone.now()
            created = W18TimedRecord.objects.using(alias).bulk_create(
                [W18TimedRecord(label=f"item-{i}") for i in range(80)]
            )
            after = timezone.now()

            assert created[0].created_at >= before
            assert created[-1].created_at <= after
            assert created[-1].updated_at <= after
            for prev, nxt in zip(created, created[1:]):
                assert prev.created_at < nxt.created_at
                assert prev.updated_at < nxt.updated_at

            ordered_pks = list(
                W18TimedRecord.objects.using(alias)
                .order_by("created_at", "id")
                .values_list("id", flat=True)
            )
            assert ordered_pks == [obj.pk for obj in created]

            fixed_dt = datetime.datetime(2025, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
            with patch("django.utils.timezone.now", return_value=fixed_dt):
                frozen_objs = W18TimedRecord.objects.using(alias).bulk_create(
                    [W18TimedRecord(label=f"frozen-{i}") for i in range(10)]
                )
            assert all(obj.created_at == fixed_dt for obj in frozen_objs)
            assert all(obj.updated_at == fixed_dt for obj in frozen_objs)
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_sqlite_backup_to_file_memory_and_session():
    alias = "w18_sqlite_backup_src"
    dst_alias = "w18_sqlite_backup_dst"
    _configure_unified_sqlite(alias)
    _configure_unified_sqlite(dst_alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    W18Source.objects.using(alias).create(label="alpha")
    W18Source.objects.using(alias).create(label="beta")

    conn = connections[alias]
    dst_conn = connections[dst_alias]
    dst_conn.ensure_connection()

    progress_calls: list[tuple[int, int, int]] = []

    def _on_progress(status: int, remaining: int, total: int) -> None:
        progress_calls.append((status, remaining, total))

    with tempfile.TemporaryDirectory() as tmpdir:
        file_path = os.path.join(tmpdir, "copied.sqlite3")
        with closing(sqlite3.connect(file_path)) as file_db:
            conn.connection.backup(file_db, pages=1, progress=_on_progress)
            rows = file_db.execute(
                f'SELECT label FROM "{W18Source._meta.db_table}" ORDER BY id'
            ).fetchall()
            assert rows == [("alpha",), ("beta",)]
        assert progress_calls and progress_calls[-1][1] == 0

        with closing(sqlite3.connect(":memory:")) as mem_db:
            conn.connection.backup(mem_db)
            rows = mem_db.execute(
                f'SELECT label FROM "{W18Source._meta.db_table}" ORDER BY id'
            ).fetchall()
            assert rows == [("alpha",), ("beta",)]

        conn.connection.backup(dst_conn.connection)
        assert list(
            W18Source.objects.using(dst_alias).order_by("id").values_list("label", flat=True)
        ) == ["alpha", "beta"]

        with pytest.raises(sqlite3.OperationalError):
            conn.connection.backup(conn.connection)

        with pytest.raises(TypeError):
            conn.connection.backup("not-a-connection")

    connections[alias].close()
    connections[dst_alias].close()


def test_sqlite_set_progress_handler_observes_and_interrupts():
    alias = "w18_sqlite_progress"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    W18Source.objects.using(alias).bulk_create(
        [W18Source(label=f"row-{i}") for i in range(150)]
    )

    stochelo.install()
    stochelo.enable_direct_driver()
    conn = connections[alias]
    conn.ensure_connection()
    try:
        calls = 0

        def _observer():
            nonlocal calls
            calls += 1
            return 0

        conn.connection.set_progress_handler(_observer, 5)
        try:
            with _route_db(alias):
                labels = list(W18Source.objects.using(alias).values_list("label", flat=True))
            assert len(labels) == 150
            assert calls > 0
        finally:
            conn.connection.set_progress_handler(None, 0)

        interrupt_calls = 0

        def _interrupt():
            nonlocal interrupt_calls
            interrupt_calls += 1
            return 1

        stochelo.reset_telemetry()
        conn.connection.set_progress_handler(_interrupt, 1)
        try:
            with pytest.raises(OperationalError, match="interrupted"):
                with _route_db(alias):
                    list(W18Source.objects.using(alias).all())
            assert interrupt_calls == 1
        finally:
            conn.connection.set_progress_handler(None, 0)

        with _route_db(alias):
            assert W18Source.objects.using(alias).count() == 150
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_mocked_vendor_mismatch_does_not_crash_wire_tz_or_exec():
    alias = "w18_sqlite_mock_vendor"
    _configure_unified_sqlite(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    rec = W18TimedRecord.objects.using(alias).create(label="mock-vendor-row")
    conn = connections[alias]
    conn.ensure_connection()

    stochelo.install()
    stochelo.enable_direct_driver()
    try:
        from django.db.models import Case, IntegerField, Sum, Value, When

        with patch.object(conn, "vendor", "postgresql"):
            with _route_db(alias):
                got = W18TimedRecord.objects.using(alias).get(pk=rec.pk)
                agg_rows = list(
                    W18TimedRecord.objects.using(alias)
                    .values("label")
                    .annotate(
                        total=Sum(Value(1)),
                        matched=Sum(
                            Case(
                                When(label="mock-vendor-row", then=Value(1)),
                                default=Value(0),
                                output_field=IntegerField(),
                            )
                        ),
                    )
                )
            assert got.label == "mock-vendor-row"
            assert agg_rows == [
                {"label": "mock-vendor-row", "total": 1, "matched": 1}
            ]
    finally:
        stochelo.uninstall()
        connections[alias].close()


def test_pg_client_side_binding_classifier_unit():
    assert _needs_pg_client_side_binding("CREATE FUNCTION pg_temp.f() AS $$ BEGIN END; $$")
    assert _needs_pg_client_side_binding("/* comment */ EXPLAIN (FORMAT JSON) EXECUTE q (%s)")
    assert _needs_pg_client_side_binding("-- line\nDO $$ BEGIN PERFORM %s; END; $$")
    assert _needs_pg_client_side_binding("SELECT 1; SELECT %s")
    assert not _needs_pg_client_side_binding('SELECT "id" FROM "tbl" WHERE "x" = %s')
    assert not _needs_pg_client_side_binding("SELECT '$100' AS price WHERE id = %s")


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_select_for_update_nowait_nested_atomic_preserves_55p03():
    alias = "w18_pg_lock_main"
    holder_alias = "w18_pg_lock_holder"
    _configure_unified_pg(alias)
    _configure_unified_pg(holder_alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    target = W18LockTarget.objects.using(alias).create(code="doc-1", counter=1)
    W18LockDetail.objects.using(alias).create(target=target, status="active")

    locked_event = threading.Event()
    release_event = threading.Event()

    def _hold_locks():
        try:
            with transaction.atomic(using=holder_alias):
                W18LockTarget.objects.using(holder_alias).select_for_update().get(pk=target.pk)
                W18LockDetail.objects.using(holder_alias).select_for_update().get(target=target)
                locked_event.set()
                release_event.wait(timeout=10)
        finally:
            connections[holder_alias].close()

    stochelo.install()
    stochelo.enable_direct_driver()
    stochelo.reset_telemetry()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_hold_locks)
            assert locked_event.wait(timeout=5)
            try:
                with transaction.atomic(using=alias):
                    for model, lookup in (
                        (W18LockTarget, {"pk": target.pk}),
                        (W18LockDetail, {"target": target}),
                    ):
                        with pytest.raises(OperationalError) as exc_info:
                            with transaction.atomic(using=alias):
                                model.objects.using(alias).select_for_update(nowait=True).get(
                                    **lookup
                                )
                        cause = exc_info.value.__cause__
                        assert getattr(cause, "sqlstate", None) == "55P03"
                    assert W18LockTarget.objects.using(alias).filter(pk=target.pk).count() == 1
            finally:
                release_event.set()
                fut.result(timeout=10)

        wire_tel = stochelo.get_wire_telemetry()
        assert wire_tel.fallback_reasons.get("wire_exec_fallback", 0) == 0
    finally:
        stochelo.uninstall()
        connections[alias].close()
        connections[holder_alias].close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_utility_ddl_and_explain_execute_with_params():
    alias = "w18_pg_utility"
    _configure_unified_pg(alias)
    _ensure_tables(alias)
    _clear_tables(alias)

    rec = W18TimedRecord.objects.using(alias).create(label="indexed-row")
    target = W18LockTarget.objects.using(alias).create(code="trig-1", counter=0)

    conn = connections[alias]
    try:
        with transaction.atomic(using=alias):
            with conn.cursor() as cur:
                cur.execute(
                    f'PREPARE w18_record_lookup AS SELECT "id" FROM "{W18TimedRecord._meta.db_table}" '
                    'WHERE "id" = $1 AND "label" = $2'
                )
                cur.execute(
                    "EXPLAIN (FORMAT JSON) EXECUTE w18_record_lookup (%s, %s)",
                    [rec.pk, "indexed-row"],
                )
                plan = cur.fetchone()[0]
                assert "Plan" in json.dumps(plan)
                cur.execute("DEALLOCATE w18_record_lookup")

        with pytest.raises(OperationalError) as trig_exc:
            with transaction.atomic(using=alias):
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE FUNCTION pg_temp.w18_fail_commit()
                        RETURNS trigger LANGUAGE plpgsql AS $$
                        BEGIN
                            RAISE EXCEPTION 'simulated deadlock' USING ERRCODE = %s;
                        END;
                        $$
                        """,
                        ["40P01"],
                    )
                    cur.execute(
                        f"""
                        CREATE CONSTRAINT TRIGGER w18_fail_commit_trig
                        AFTER UPDATE ON "{W18LockTarget._meta.db_table}"
                        DEFERRABLE INITIALLY DEFERRED
                        FOR EACH ROW
                        EXECUTE FUNCTION pg_temp.w18_fail_commit()
                        """
                    )
                W18LockTarget.objects.using(alias).filter(pk=target.pk).update(counter=2)
        assert getattr(trig_exc.value.__cause__, "sqlstate", None) == "40P01"
    finally:
        connections[alias].close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
def test_pg_nested_explicit_prefetch_sync_pipelined_and_async():
    alias = "w18_pg_nested"
    _configure_unified_pg(alias)
    _ensure_tables(alias)
    _clear_tables(alias)
    _seed_nested_graph(alias)

    stochelo.uninstall()
    with _route_db(alias):
        stock_result = _extract_flattened_source_labels(
            list(_build_depth4_prefetch_queryset(alias))
        )

    stochelo.install()
    stochelo.enable_direct_driver()
    stochelo.reset_telemetry()
    try:
        with _route_db(alias):
            sync_result = _extract_flattened_source_labels(
                list(_build_depth4_prefetch_queryset(alias))
            )
        assert sync_result == stock_result
        assert dict(sync_result)["root"] == ["root-src", "direct-src", "nested-src"]
        tel = stochelo.get_telemetry()
        assert tel.fallback_executions == 0

        async def _run_async():
            return [obj async for obj in _build_depth4_prefetch_queryset(alias)]

        with _route_db(alias):
            async_rows = asyncio.run(_run_async())
            async_result = _extract_flattened_source_labels(async_rows)
        assert async_result == stock_result

        async def _run_abulk():
            return await W18TimedRecord.objects.using(alias).abulk_create(
                [W18TimedRecord(label=f"async-{i}") for i in range(30)]
            )

        with _route_db(alias):
            async_created = asyncio.run(_run_abulk())
        for prev, nxt in zip(async_created, async_created[1:]):
            assert prev.created_at < nxt.created_at
    finally:
        stochelo.uninstall()
        connections[alias].close()
