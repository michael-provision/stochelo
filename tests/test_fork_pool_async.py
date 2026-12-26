import asyncio
import datetime
import json
import os
import select
import sqlite3
import sys
import time

from asgiref.sync import async_to_sync, sync_to_async
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-fork-pool-async",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import Prefetch, QuerySet
from django.test.utils import CaptureQueriesContext
import psycopg
import pytest

import stochelo
from stochelo._native import (
    RustPgSession,
    RustSqliteSession,
    async_wire_exec_values_list,
    async_wire_exec_write,
    wire_exec_values_list,
)
from stochelo.apps import apply_stochelo_settings, parse_stochelo_settings
from stochelo.async_wire import _await_tx_op, _tx_begin
from stochelo.wire import direct_driver, resolve_pg_dsn


class W16Author(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_author"
        ordering = ["id"]


class W16Article(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=128)
    score = models.IntegerField(default=0)
    published_at = models.DateTimeField()
    author = models.ForeignKey(
        W16Author, on_delete=models.CASCADE, related_name="articles"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_article"
        ordering = ["id"]
        get_latest_by = "published_at"


class W16NoLatest(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_nolatest"
        ordering = ["id"]


class W16CustomQuerySet(QuerySet):
    fetch_all_calls = 0
    in_bulk_calls = 0
    contains_calls = 0
    earliest_calls = 0
    latest_calls = 0

    def _fetch_all(self):
        W16CustomQuerySet.fetch_all_calls += 1
        return super()._fetch_all()

    def in_bulk(self, id_list=None, *, field_name="pk"):
        W16CustomQuerySet.in_bulk_calls += 1
        return super().in_bulk(id_list=id_list, field_name=field_name)

    def contains(self, obj):
        W16CustomQuerySet.contains_calls += 1
        return super().contains(obj)

    def earliest(self, *fields):
        W16CustomQuerySet.earliest_calls += 1
        return super().earliest(*fields)

    def latest(self, *fields):
        W16CustomQuerySet.latest_calls += 1
        return super().latest(*fields)


class W16CustomModel(models.Model):
    code = models.CharField(max_length=64, unique=True)
    rank = models.IntegerField(default=0)

    objects = W16CustomQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_custom"
        ordering = ["id"]
        get_latest_by = "rank"


W16_MODELS = [W16Author, W16Article, W16NoLatest, W16CustomModel]
W16_TABLES_DROP_ORDER = [
    "stochelo_w16_article",
    "stochelo_w16_author",
    "stochelo_w16_nolatest",
    "stochelo_w16_custom",
]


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
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn.close()
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _pg_cfg(
    engine: str = "stochelo.backends.postgresql",
    *,
    options: dict | None = None,
) -> dict:
    cfg: dict = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "OPTIONS": dict(options) if options is not None else {},
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _seed_articles(alias: str) -> dict:
    base_dt = datetime.datetime(2026, 1, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    a1 = W16Author.objects.using(alias).create(name="Ada")
    a2 = W16Author.objects.using(alias).create(name="Grace")
    art1 = W16Article.objects.using(alias).create(
        slug="alpha",
        title="Alpha Notes",
        score=10,
        published_at=base_dt,
        author=a1,
    )
    art2 = W16Article.objects.using(alias).create(
        slug="beta",
        title="Beta Guide",
        score=30,
        published_at=base_dt + datetime.timedelta(hours=2),
        author=a1,
    )
    art3 = W16Article.objects.using(alias).create(
        slug="gamma",
        title="Gamma Paper",
        score=20,
        published_at=base_dt + datetime.timedelta(hours=1),
        author=a2,
    )
    nl1 = W16NoLatest.objects.using(alias).create(label="one")
    nl2 = W16NoLatest.objects.using(alias).create(label="two")
    c1 = W16CustomModel.objects.using(alias).create(code="c1", rank=1)
    c2 = W16CustomModel.objects.using(alias).create(code="c2", rank=2)
    return {
        "authors": [a1, a2],
        "articles": [art1, art2, art3],
        "nolatest": [nl1, nl2],
        "custom": [c1, c2],
    }


def _run_in_forked_children(count: int, fn, timeout_secs: float = 20.0) -> list[dict]:
    children: list[tuple[int, int]] = []
    for idx in range(count):
        r_fd, w_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r_fd)
            payload: dict
            try:
                payload = {"ok": True, "pid": os.getpid(), "data": fn(idx)}
            except BaseException as exc:
                import traceback

                payload = {
                    "ok": False,
                    "pid": os.getpid(),
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(),
                }
            raw = json.dumps(payload).encode("utf-8")
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(w_fd, view[written:])
            os.close(w_fd)
            os._exit(0)
        os.close(w_fd)
        children.append((pid, r_fd))

    results: list[dict] = []
    deadline = time.monotonic() + timeout_secs
    for pid, r_fd in children:
        chunks: list[bytes] = []
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([r_fd], [], [], remaining)
            if not ready:
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
                os.waitpid(pid, 0)
                os.close(r_fd)
                pytest.fail(f"Forked child {pid} timed out after {timeout_secs}s")
            data = os.read(r_fd, 65536)
            if not data:
                break
            chunks.append(data)
        os.close(r_fd)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, (
            f"Forked child {pid} exited abnormally: status={status}"
        )
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
        assert parsed["ok"], f"Forked child {pid} failed: {parsed.get('error')}\n{parsed.get('traceback')}"
        results.append(parsed)
    return results


@pytest.fixture(scope="module")
def sqlite_setup(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w16") / "w16_async.sqlite3"
    uni_alias = "w16_sqlite_uni"
    std_alias = "w16_sqlite_std"
    _register_alias(std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)})
    conn = connections[std_alias]
    with conn.schema_editor() as editor:
        for mdl in W16_MODELS:
            editor.create_model(mdl)
    seeded = _seed_articles(std_alias)
    try:
        yield uni_alias, std_alias, str(db_file), seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        _unregister_alias(std_alias)


@pytest.fixture(scope="module")
def pg_setup():
    uni_alias = "w16_pg_uni"
    std_alias = "w16_pg_std"
    pgb_alias = "w16_pg_pgbouncer"
    _register_alias(uni_alias, _pg_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
            for tbl in W16_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    with conn.schema_editor() as editor:
        for mdl in W16_MODELS:
            editor.create_model(mdl)
    seeded = _seed_articles(uni_alias)

    _register_alias(std_alias, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(
        pgb_alias,
        _pg_cfg("stochelo.backends.postgresql", options={"prepare_threshold": None}),
    )
    try:
        yield uni_alias, std_alias, pgb_alias, seeded
    finally:
        stochelo.configure_async_pool()
        stochelo.reset_pool_stats()
        stochelo.close_direct_connections()
        try:
            with connections[uni_alias].cursor() as cur:
                for tbl in W16_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(pgb_alias)
            _unregister_alias(std_alias)
            _unregister_alias(uni_alias)


def test_stochelo_settings_async_pool_options_and_validation():
    defaults = parse_stochelo_settings({})
    assert defaults["ASYNC_POOL_MAX_SIZE"] == 16
    assert defaults["ASYNC_POOL_IDLE_TIMEOUT"] == 300.0
    assert defaults["ASYNC_POOL_MAX_LIFETIME"] == 3600.0
    assert defaults["ASYNC_POOL_ACQUIRE_TIMEOUT"] == 30.0

    parsed = parse_stochelo_settings(
        {
            "ASYNC_POOL_MAX_SIZE": 8,
            "ASYNC_POOL_IDLE_TIMEOUT": None,
            "ASYNC_POOL_MAX_LIFETIME": 600,
            "ASYNC_POOL_ACQUIRE_TIMEOUT": 5.5,
        }
    )
    assert parsed["ASYNC_POOL_MAX_SIZE"] == 8
    assert parsed["ASYNC_POOL_IDLE_TIMEOUT"] is None
    assert parsed["ASYNC_POOL_MAX_LIFETIME"] == 600.0
    assert parsed["ASYNC_POOL_ACQUIRE_TIMEOUT"] == 5.5

    for bad in (0, -2, True, False, "4", 2.5):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"ASYNC_POOL_MAX_SIZE": bad})
        with pytest.raises(ValueError):
            stochelo.configure_async_pool(max_size=bad)

    for key in (
        "ASYNC_POOL_IDLE_TIMEOUT",
        "ASYNC_POOL_MAX_LIFETIME",
        "ASYNC_POOL_ACQUIRE_TIMEOUT",
    ):
        for bad_t in (0, -1.0, float("nan"), float("inf"), float("-inf"), True, "10"):
            with pytest.raises(ValueError):
                parse_stochelo_settings({key: bad_t})

    for bad_t in (0, -0.5, float("nan"), float("inf"), False, "5"):
        with pytest.raises(ValueError):
            stochelo.configure_async_pool(idle_timeout_secs=bad_t)
        with pytest.raises(ValueError):
            stochelo.configure_async_pool(max_lifetime_secs=bad_t)
        with pytest.raises(ValueError):
            stochelo.configure_async_pool(acquire_timeout_secs=bad_t)

    try:
        apply_stochelo_settings(
            {
                "ENABLED": True,
                "DIRECT_DRIVER": False,
                "ASYNC_POOL_MAX_SIZE": 6,
                "ASYNC_POOL_IDLE_TIMEOUT": 45.0,
                "ASYNC_POOL_MAX_LIFETIME": 120.0,
                "ASYNC_POOL_ACQUIRE_TIMEOUT": 3.0,
            }
        )
        stats = stochelo.get_pool_stats()
        assert stats.max_size == 6
        assert stats.in_use_connections == 0
    finally:
        stochelo.configure_async_pool()
        stochelo.reset_pool_stats()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork unavailable on this platform")
def test_sqlite_prefork_safety_unified_and_wire_pool(sqlite_setup):
    uni_alias, std_alias, db_path, _seeded = sqlite_setup
    stochelo.install()
    parent_pid = os.getpid()

    with direct_driver():
        # Populate unified RustSqliteSession, stock sqlite3 connection, and WIRE_POOL before fork.
        pre_uni = list(W16Author.objects.using(uni_alias).values_list("name", flat=True))
        assert pre_uni == ["Ada", "Grace"]
        pre_wire = wire_exec_values_list(
            "sqlite", db_path, "SELECT name FROM stochelo_w16_author ORDER BY id", (), b"\x00", True
        )
        assert pre_wire == ["Ada", "Grace"]
        direct_sess = RustSqliteSession(db_path, uri=False, timeout_ms=5000)
        assert direct_sess.owner_pid == parent_pid
        rows, _, _, _ = direct_sess.dbapi_execute("SELECT COUNT(*) FROM stochelo_w16_author", None)
        assert rows == [(2,)]

        def child_work(idx: int) -> dict:
            child_pid = os.getpid()
            assert child_pid != parent_pid

            # Inherited raw RustSqliteSession must refuse execution with OperationalError
            # and mark itself closed without closing parent's handle.
            assert direct_sess.is_closed() is True
            with pytest.raises(sqlite3.OperationalError, match="forked child PID"):
                direct_sess.dbapi_execute("SELECT 1", None)

            # Django connection on stochelo.backends.sqlite3 must seamlessly reconnect.
            names_uni = list(W16Author.objects.using(uni_alias).values_list("name", flat=True))
            assert "Ada" in names_uni and "Grace" in names_uni

            # WIRE_POOL must reset and execute cleanly in child.
            names_wire = wire_exec_values_list(
                "sqlite",
                db_path,
                "SELECT name FROM stochelo_w16_author ORDER BY id",
                (),
                b"\x00",
                True,
            )
            assert "Ada" in names_wire

            # Stock Django sqlite3 alias also works cleanly.
            cnt_std = W16Author.objects.using(std_alias).count()
            assert cnt_std >= 2
            return {"idx": idx, "child_pid": child_pid, "uni_count": len(names_uni)}

        child_results = _run_in_forked_children(2, child_work)
        assert len(child_results) == 2
        assert len({r["data"]["child_pid"] for r in child_results} | {parent_pid}) == 3

        # Parent handles remain 100% healthy after children finish.
        assert direct_sess.is_closed() is False
        rows_after, _, _, _ = direct_sess.dbapi_execute(
            "SELECT COUNT(*) FROM stochelo_w16_author", None
        )
        assert rows_after == [(2,)]
        direct_sess.close()

        post_uni = list(W16Author.objects.using(uni_alias).values_list("name", flat=True))
        assert post_uni == ["Ada", "Grace"]
        post_wire = wire_exec_values_list(
            "sqlite", db_path, "SELECT name FROM stochelo_w16_author ORDER BY id", (), b"\x00", True
        )
        assert post_wire == ["Ada", "Grace"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork unavailable on this platform")
def test_postgres_prefork_safety_sync_wire_and_async_pool(pg_setup):
    uni_alias, std_alias, _pgb_alias, seeded = pg_setup
    stochelo.install()
    parent_pid = os.getpid()
    dsn, dsn_err = resolve_pg_dsn(connections[uni_alias].settings_dict)
    assert dsn_err is None and dsn is not None

    with direct_driver():
        # 1. Open and warm unified RustPgSession on Django wrapper.
        with connections[uni_alias].cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            parent_uni_backend_pid = cur.fetchone()[0]
        assert list(W16Article.objects.using(uni_alias).values_list("slug", flat=True)) == [
            "alpha",
            "beta",
            "gamma",
        ]

        # 2. Hold an explicit standalone RustPgSession across fork.
        direct_sess = RustPgSession(dsn)
        assert direct_sess.owner_pid == parent_pid
        sess_rows, _, _ = direct_sess.dbapi_execute("SELECT pg_backend_pid()", None)
        parent_direct_backend_pid = sess_rows[0][0]

        # 3. Populate WIRE_POOL (sync postgres::Client pool).
        wire_rows = wire_exec_values_list(
            "postgresql", dsn, "SELECT pg_backend_pid()", (), b"\x00", True
        )
        assert wire_rows is not None and len(wire_rows) == 1
        parent_wire_backend_pid = wire_rows[0]

        # 4. Populate ASYNC_PG_RUNTIME + ASYNC_PG_POOLS before fork.
        async def _parent_async_warmup() -> tuple[int, list[str]]:
            assert await sync_to_async(os.getpid)() == parent_pid
            async_pids = await asyncio.get_running_loop().run_in_executor(
                None,
                async_wire_exec_values_list,
                dsn,
                "SELECT pg_backend_pid()",
                (),
                b"\x00",
                True,
                0,
            )
            slugs = [
                a.slug
                async for a in W16Article.objects.using(uni_alias).order_by("slug")
            ]
            return int(async_pids[0]), slugs

        parent_async_backend_pid, parent_slugs = asyncio.run(_parent_async_warmup())
        assert parent_slugs == ["alpha", "beta", "gamma"]

        def child_work(idx: int) -> dict:
            child_pid = os.getpid()
            assert child_pid != parent_pid

            # Inherited standalone RustPgSession must discard inherited socket without
            # sending Terminate to parent and refuse execution with OperationalError.
            import psycopg

            assert direct_sess.is_closed() is True
            assert direct_sess.is_usable() is False
            with pytest.raises(psycopg.OperationalError, match="forked child PID"):
                direct_sess.dbapi_execute("SELECT 1", None)

            # Sync ORM on stochelo.backends.postgresql must reconnect with a fresh PG backend.
            with connections[uni_alias].cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                child_uni_backend_pid = int(cur.fetchone()[0])
            assert child_uni_backend_pid != parent_uni_backend_pid
            sync_slugs = list(
                W16Article.objects.using(uni_alias).order_by("slug").values_list("slug", flat=True)
            )
            assert sync_slugs == ["alpha", "beta", "gamma"]

            # Direct WIRE_POOL must reconnect with a fresh PG backend.
            child_wire_rows = wire_exec_values_list(
                "postgresql", dsn, "SELECT pg_backend_pid()", (), b"\x00", True
            )
            assert child_wire_rows is not None and len(child_wire_rows) == 1
            child_wire_backend_pid = int(child_wire_rows[0])
            assert child_wire_backend_pid != parent_wire_backend_pid

            # Stock Django alias also reconnects cleanly without terminating parent.
            assert W16Article.objects.using(std_alias).count() == 3

            # Async Tokio runtime + async PG pool must rebuild cleanly and execute all async ops.
            async def _child_async_ops() -> tuple[int, list[str], bool, str, str, dict[str, str]]:
                stochelo.reset_async_wire_telemetry()
                pid_rows = await asyncio.get_running_loop().run_in_executor(
                    None,
                    async_wire_exec_values_list,
                    dsn,
                    "SELECT pg_backend_pid()",
                    (),
                    b"\x00",
                    True,
                    0,
                )
                child_async_pid = int(pid_rows[0])
                iter_slugs = [
                    a.slug
                    async for a in W16Article.objects.using(uni_alias).order_by("slug")
                ]
                has_alpha = await W16Article.objects.using(uni_alias).acontains(
                    seeded["articles"][0]
                )
                earliest = await W16Article.objects.using(uni_alias).aearliest()
                latest = await W16Article.objects.using(uni_alias).alatest()
                bulk_map = await W16Article.objects.using(uni_alias).ain_bulk(
                    ["alpha", "gamma"], field_name="slug"
                )
                tel = stochelo.get_async_wire_telemetry()
                assert tel.async_wire_executions >= 5
                assert tel.async_wire_fallbacks == 0
                return (
                    child_async_pid,
                    iter_slugs,
                    has_alpha,
                    earliest.slug,
                    latest.slug,
                    {k: v.title for k, v in bulk_map.items()},
                )

            (
                child_async_backend_pid,
                iter_slugs,
                has_alpha,
                earliest_slug,
                latest_slug,
                bulk_titles,
            ) = asyncio.run(_child_async_ops())
            assert child_async_backend_pid != parent_async_backend_pid
            assert iter_slugs == ["alpha", "beta", "gamma"]
            assert has_alpha is True
            assert earliest_slug == "alpha"
            assert latest_slug == "beta"
            assert bulk_titles == {"alpha": "Alpha Notes", "gamma": "Gamma Paper"}

            return {
                "idx": idx,
                "child_pid": child_pid,
                "uni_backend_pid": child_uni_backend_pid,
                "wire_backend_pid": child_wire_backend_pid,
                "async_backend_pid": child_async_backend_pid,
            }

        child_results = _run_in_forked_children(2, child_work, timeout_secs=25.0)
        assert len(child_results) == 2

        # Parent's existing sockets MUST still be alive with the EXACT SAME pg_backend_pid!
        assert direct_sess.is_closed() is False
        assert direct_sess.is_usable() is True
        after_direct_rows, _, _ = direct_sess.dbapi_execute("SELECT pg_backend_pid()", None)
        assert after_direct_rows[0][0] == parent_direct_backend_pid
        direct_sess.close()

        with connections[uni_alias].cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            assert cur.fetchone()[0] == parent_uni_backend_pid
        assert list(
            W16Article.objects.using(uni_alias).order_by("slug").values_list("slug", flat=True)
        ) == ["alpha", "beta", "gamma"]

        after_wire_rows = wire_exec_values_list(
            "postgresql", dsn, "SELECT pg_backend_pid()", (), b"\x00", True
        )
        assert after_wire_rows == [parent_wire_backend_pid]

        async def _parent_async_postcheck() -> list[str]:
            return [
                a.slug
                async for a in W16Article.objects.using(uni_alias).order_by("slug")
            ]

        assert asyncio.run(_parent_async_postcheck()) == ["alpha", "beta", "gamma"]

        # Distinct backend PIDs across parent and children.
        uni_pids = {parent_uni_backend_pid} | {
            r["data"]["uni_backend_pid"] for r in child_results
        }
        assert len(uni_pids) == 3
        async_pids = {parent_async_backend_pid} | {
            r["data"]["async_backend_pid"] for r in child_results
        }
        assert len(async_pids) == 3


@pytest.mark.parametrize("returning", [False, True])
def test_unnamed_write_lost_commit_response_is_not_replayed(pg_setup, returning):
    cfg = _pg_cfg(options={"sslmode": "disable"})
    if cfg["HOST"] not in ("localhost", "127.0.0.1", "::1"):
        pytest.skip("The lost response test needs a local PostgreSQL server")
    label = f"lost-response-{returning}"

    async def forward_requests(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def drop_insert_response(client_reader, client_writer):
        server_reader, server_writer = await asyncio.open_connection(cfg["HOST"], int(cfg["PORT"]))
        sender = asyncio.create_task(forward_requests(client_reader, server_writer))
        inserted = False
        try:
            while True:
                header = await server_reader.readexactly(5)
                payload = await server_reader.readexactly(int.from_bytes(header[1:], "big") - 4)
                if header[:1] == b"C" and payload == b"INSERT 0 1\x00":
                    inserted = True
                if inserted:
                    if header[:1] == b"Z":
                        return
                    continue
                client_writer.write(header + payload)
                await client_writer.drain()
        finally:
            sender.cancel()
            client_writer.close()
            server_writer.close()
            await asyncio.gather(sender, return_exceptions=True)

    async def _run():
        async with await asyncio.start_server(drop_insert_response, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            dsn, error = resolve_pg_dsn({**cfg, "HOST": "127.0.0.1", "PORT": str(port)})
            assert error is None
            sql = "INSERT INTO stochelo_w16_nolatest (label) VALUES (%s)"
            if returning:
                sql += " RETURNING id"
            with pytest.raises(psycopg.OperationalError):
                await asyncio.to_thread(async_wire_exec_write, dsn, sql, (label,), returning, None)

    rows = W16NoLatest.objects.using(pg_setup[1]).filter(label=label)
    try:
        asyncio.run(_run())
        assert rows.count() == 1
    finally:
        rows.delete()


@pytest.mark.parametrize("cleanup", ["open", "closed", "close_in_callback"])
def test_postgres_sync_session_finalized_by_async_worker(pg_setup, monkeypatch, cleanup):
    dsn, reason = resolve_pg_dsn(connections[pg_setup[0]].settings_dict)
    assert reason is None
    sessions = [RustPgSession(dsn)]
    if cleanup == "closed":
        sessions[0].close()
    errors = []

    async def exercise():
        loop = asyncio.get_running_loop()
        schedule = loop.call_soon_threadsafe

        def release_session(*args, **kwargs):
            try:
                if cleanup == "close_in_callback":
                    sessions[0].close()
            except BaseException as exc:
                errors.append(str(exc))
            finally:
                sessions.clear()
                schedule(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sys, "unraisablehook", lambda exc: errors.append(str(exc.exc_value)))
            patch.setattr(loop, "call_soon_threadsafe", release_session)
            tx = await _tx_begin(dsn, None, None)
        await _await_tx_op(tx, "rollback_async")

    asyncio.run(exercise())
    assert not sessions
    assert not errors


def test_async_pool_lifecycle_idle_lifetime_evictions_and_acquire_timeout(pg_setup):
    uni_alias, _std_alias, _pgb_alias, _seeded = pg_setup
    stochelo.install()
    dsn, dsn_err = resolve_pg_dsn(connections[uni_alias].settings_dict)
    assert dsn_err is None and dsn is not None

    try:
        # 1. Idle timeout eviction test.
        stochelo.configure_async_pool(
            max_size=2,
            idle_timeout_secs=0.2,
            max_lifetime_secs=5.0,
            acquire_timeout_secs=2.0,
        )
        stochelo.reset_pool_stats()

        init_stats = stochelo.get_pool_stats()
        assert init_stats.max_size == 2
        assert init_stats.idle_connections == 0
        assert init_stats.in_use_connections == 0
        assert init_stats.total_connects == 0
        assert init_stats.total_checkouts == 0
        assert init_stats.total_idle_evictions == 0
        assert init_stats.total_lifetime_evictions == 0
        assert init_stats.total_acquire_timeouts == 0

        async def _test_idle_eviction() -> None:
            with direct_driver():
                c1 = await W16Article.objects.using(uni_alias).acount()
                assert c1 == 3
                s1 = stochelo.get_pool_stats()
                assert s1.total_connects == 1
                assert s1.total_checkouts == 1
                assert s1.idle_connections == 1
                assert s1.in_use_connections == 0

                # Immediate second query reuses the pooled connection.
                c2 = await W16Article.objects.using(uni_alias).acount()
                assert c2 == 3
                s2 = stochelo.get_pool_stats()
                assert s2.total_connects == 1
                assert s2.total_checkouts == 2
                assert s2.total_idle_evictions == 0

                # Sleep past idle_timeout_secs=0.2, well below max_lifetime_secs=5.0.
                await asyncio.sleep(0.28)
                c3 = await W16Article.objects.using(uni_alias).acount()
                assert c3 == 3
                s3 = stochelo.get_pool_stats()
                assert s3.total_idle_evictions >= 1
                assert s3.total_connects >= 2
                assert s3.total_checkouts == 3
                assert s3.in_use_connections == 0

        asyncio.run(_test_idle_eviction())

        # 2. Max lifetime eviction test (keep idle duration short so only max_lifetime triggers).
        stochelo.configure_async_pool(
            max_size=2,
            idle_timeout_secs=10.0,
            max_lifetime_secs=0.35,
            acquire_timeout_secs=2.0,
        )
        stochelo.reset_pool_stats()

        async def _test_lifetime_eviction() -> None:
            with direct_driver():
                deadline = time.monotonic() + 0.55
                while time.monotonic() < deadline:
                    assert await W16Article.objects.using(uni_alias).acount() == 3
                    await asyncio.sleep(0.08)
                s = stochelo.get_pool_stats()
                assert s.total_lifetime_evictions >= 1
                assert s.total_idle_evictions == 0
                assert s.total_connects >= 2
                assert s.in_use_connections == 0

        asyncio.run(_test_lifetime_eviction())

        # 3. Concurrency cap (max_size=2) and acquire_timeout_secs=0.15 test.
        stochelo.configure_async_pool(
            max_size=2,
            idle_timeout_secs=30.0,
            max_lifetime_secs=60.0,
            acquire_timeout_secs=0.15,
        )
        stochelo.reset_pool_stats()

        async def _test_acquire_timeout() -> None:
            loop = asyncio.get_running_loop()

            def _slow_query() -> list:
                res = async_wire_exec_values_list(
                    dsn,
                    "SELECT pg_sleep(0.45), 1",
                    (),
                    b"\x00\x02",
                    False,
                    0,
                )
                return res

            outcomes = await asyncio.gather(
                loop.run_in_executor(None, _slow_query),
                loop.run_in_executor(None, _slow_query),
                loop.run_in_executor(None, _slow_query),
                return_exceptions=True,
            )
            successes = [o for o in outcomes if not isinstance(o, BaseException)]
            timeouts = [o for o in outcomes if isinstance(o, TimeoutError)]
            assert len(successes) == 2, f"Expected 2 successes under max_size=2, got {outcomes!r}"
            assert len(timeouts) == 1, f"Expected 1 TimeoutError, got {outcomes!r}"
            assert "timed out" in str(timeouts[0])

            stats = stochelo.get_pool_stats()
            assert stats.max_size == 2
            assert stats.total_acquire_timeouts >= 1
            assert stats.in_use_connections == 0
            assert stats.idle_connections <= 2
            assert stats.total_connects == 2

        asyncio.run(_test_acquire_timeout())
    finally:
        stochelo.configure_async_pool()
        stochelo.reset_pool_stats()


def _exercise_six_async_methods(alias: str, seeded: dict) -> dict:
    async def _run() -> dict:
        arts = seeded["articles"]
        out: dict = {}

        # 1. __aiter__ (models, values, values_list, flat, select_related, cached, empty)
        qs_cached = W16Article.objects.using(alias).order_by("slug")
        iter1 = [a.slug async for a in qs_cached]
        assert qs_cached._result_cache is not None
        iter2 = [a.slug async for a in qs_cached]
        out["aiter_models"] = iter1
        out["aiter_cached"] = iter2

        out["aiter_values"] = [
            row
            async for row in W16Article.objects.using(alias)
            .order_by("slug")
            .values("slug", "score")
        ]
        out["aiter_vlist"] = [
            row
            async for row in W16Article.objects.using(alias)
            .order_by("slug")
            .values_list("slug", "score")
        ]
        out["aiter_flat"] = [
            s
            async for s in W16Article.objects.using(alias)
            .order_by("slug")
            .values_list("slug", flat=True)
        ]
        sr_pairs = [
            (a.slug, a.author.name)
            async for a in W16Article.objects.using(alias)
            .select_related("author")
            .order_by("slug")
        ]
        out["aiter_select_related"] = sr_pairs
        out["aiter_empty"] = [
            a.slug async for a in W16Article.objects.using(alias).filter(score=9999)
        ]

        # 2. aiterator() (default, chunk_size, does not cache, prefetch_related, error cases)
        qs_it = W16Article.objects.using(alias).order_by("slug")
        out["aiterator_default"] = [a.slug async for a in qs_it.aiterator()]
        assert qs_it._result_cache is None
        out["aiterator_chunk2"] = [a.slug async for a in qs_it.aiterator(chunk_size=2)]
        out["aiterator_values"] = [
            r
            async for r in W16Article.objects.using(alias)
            .order_by("slug")
            .values("slug")
            .aiterator(chunk_size=1)
        ]
        for bad_chunk in (0, -5):
            with pytest.raises(ValueError, match="strictly positive"):
                async for _ in W16Article.objects.using(alias).aiterator(chunk_size=bad_chunk):
                    pass
        pf_res = []
        async for author in (
            W16Author.objects.using(alias)
            .prefetch_related(Prefetch("articles", queryset=W16Article.objects.using(alias).order_by("slug")))
            .order_by("name")
            .aiterator()
        ):
            pf_res.append((author.name, [a.slug for a in author.articles.all()]))
        out["aiterator_prefetch"] = pf_res

        # 3. ain_bulk() (all, id_list, empty, generator, unique field_name, errors)
        all_bulk = await W16Article.objects.using(alias).ain_bulk()
        out["ain_bulk_all"] = sorted((k, v.slug) for k, v in all_bulk.items())
        sub_bulk = await W16Article.objects.using(alias).ain_bulk([arts[0].pk, arts[2].pk])
        out["ain_bulk_subset"] = sorted((k, v.slug) for k, v in sub_bulk.items())
        gen_bulk = await W16Article.objects.using(alias).ain_bulk(
            (a.pk for a in [arts[1]])
        )
        out["ain_bulk_gen"] = sorted((k, v.slug) for k, v in gen_bulk.items())
        out["ain_bulk_empty"] = await W16Article.objects.using(alias).ain_bulk([])
        slug_bulk = await W16Article.objects.using(alias).ain_bulk(
            ["gamma", "alpha"], field_name="slug"
        )
        out["ain_bulk_slug"] = sorted((k, v.title) for k, v in slug_bulk.items())

        with pytest.raises(ValueError, match="must be a unique field"):
            await W16Article.objects.using(alias).ain_bulk(field_name="title")
        with pytest.raises(TypeError, match="limit"):
            await W16Article.objects.using(alias)[:1].ain_bulk()
        if django.VERSION < (6, 1):
            with pytest.raises(TypeError, match="values"):
                await W16Article.objects.using(alias).values("slug").ain_bulk()

        # 4. aearliest() and 5. alatest()
        out["aearliest_default"] = (await W16Article.objects.using(alias).aearliest()).slug
        out["alatest_default"] = (await W16Article.objects.using(alias).alatest()).slug
        out["aearliest_score"] = (await W16Article.objects.using(alias).aearliest("score")).slug
        out["alatest_score"] = (await W16Article.objects.using(alias).alatest("score")).slug
        out["aearliest_neg_score"] = (
            await W16Article.objects.using(alias).aearliest("-score")
        ).slug
        out["alatest_neg_score"] = (
            await W16Article.objects.using(alias).alatest("-score")
        ).slug
        out["aearliest_reversed"] = (
            await W16Article.objects.using(alias).reverse().aearliest("score")
        ).slug
        out["alatest_reversed"] = (
            await W16Article.objects.using(alias).reverse().alatest("score")
        ).slug

        with pytest.raises(W16Article.DoesNotExist):
            await W16Article.objects.using(alias).filter(score=9999).aearliest()
        with pytest.raises(W16Article.DoesNotExist):
            await W16Article.objects.using(alias).filter(score=9999).alatest()
        with pytest.raises(ValueError, match="get_latest_by"):
            await W16NoLatest.objects.using(alias).aearliest()
        with pytest.raises(ValueError, match="get_latest_by"):
            await W16NoLatest.objects.using(alias).alatest()
        with pytest.raises(TypeError, match="slice"):
            await W16Article.objects.using(alias)[:1].aearliest("score")
        with pytest.raises(TypeError, match="slice"):
            await W16Article.objects.using(alias)[:1].alatest("score")

        # 6. acontains()
        out["acontains_hit"] = await W16Article.objects.using(alias).acontains(arts[0])
        out["acontains_miss_filter"] = await W16Article.objects.using(alias).filter(
            score__gt=15
        ).acontains(arts[0])
        out["acontains_miss_pk"] = await W16Article.objects.using(alias).acontains(
            W16Article(
                id=999999,
                slug="missing",
                title="Missing",
                score=0,
                published_at=arts[0].published_at,
                author=seeded["authors"][0],
            )
        )
        out["acontains_wrong_model"] = await W16Article.objects.using(alias).acontains(
            seeded["authors"][0]
        )
        # Cached _result_cache hit/miss
        out["acontains_cached_hit"] = await qs_cached.acontains(arts[1])
        out["acontains_cached_miss"] = await qs_cached.acontains(
            W16Article(
                id=888888,
                slug="absent",
                title="Absent",
                score=0,
                published_at=arts[0].published_at,
                author=seeded["authors"][0],
            )
        )

        with pytest.raises(TypeError, match="model instance"):
            await W16Article.objects.using(alias).acontains("not-a-model")
        with pytest.raises(ValueError, match="unsaved"):
            await W16Article.objects.using(alias).acontains(
                W16Article(
                    slug="unsaved",
                    title="Unsaved",
                    score=1,
                    published_at=arts[0].published_at,
                    author=seeded["authors"][0],
                )
            )
        with pytest.raises(TypeError, match="values"):
            await W16Article.objects.using(alias).values("slug").acontains(arts[0])

        return out

    return asyncio.run(_run())


def test_six_async_methods_equivalence_sqlite(sqlite_setup):
    uni_alias, std_alias, _db_path, seeded = sqlite_setup

    stochelo.uninstall()
    stock_out = _exercise_six_async_methods(std_alias, seeded)

    stochelo.install()
    with direct_driver():
        native_out = _exercise_six_async_methods(uni_alias, seeded)

    assert native_out == stock_out


def test_six_async_methods_equivalence_and_native_pool_postgres(pg_setup):
    uni_alias, std_alias, pgb_alias, seeded = pg_setup

    stochelo.uninstall()
    stock_out = _exercise_six_async_methods(std_alias, seeded)

    stochelo.install()
    with direct_driver():
        native_out = _exercise_six_async_methods(uni_alias, seeded)
        assert native_out == stock_out

        # Verify pure native tokio-postgres pool execution with zero fallbacks
        # across both default (prepared) and PgBouncer (prepare_threshold=None) aliases.
        for alias in (uni_alias, pgb_alias):
            async def _verify_zero_fallbacks(db_alias: str) -> None:
                stochelo.reset_async_wire_telemetry()
                arts = seeded["articles"]

                a_iter = [a.slug async for a in W16Article.objects.using(db_alias).order_by("slug")]
                assert a_iter == ["alpha", "beta", "gamma"]

                a_it = [
                    a.slug
                    async for a in W16Article.objects.using(db_alias)
                    .order_by("slug")
                    .aiterator(chunk_size=2)
                ]
                assert a_it == ["alpha", "beta", "gamma"]

                bulk = await W16Article.objects.using(db_alias).ain_bulk(
                    ["alpha", "beta"], field_name="slug"
                )
                assert sorted(bulk.keys()) == ["alpha", "beta"]

                e = await W16Article.objects.using(db_alias).aearliest()
                assert e.slug == "alpha"

                l = await W16Article.objects.using(db_alias).alatest()
                assert l.slug == "beta"

                c_true = await W16Article.objects.using(db_alias).acontains(arts[0])
                c_false = await W16Article.objects.using(db_alias).filter(score__gt=50).acontains(
                    arts[0]
                )
                assert c_true is True
                assert c_false is False

                # Reverse FK _known_related_objects works over async wire.
                author0 = await W16Author.objects.using(db_alias).aget(
                    pk=seeded["authors"][0].pk
                )
                rel_arts = [a async for a in author0.articles.using(db_alias).order_by("slug")]
                assert [a.slug for a in rel_arts] == ["alpha", "beta"]
                assert all(a._state.fields_cache.get("author") is author0 for a in rel_arts)

                tel = stochelo.get_async_wire_telemetry()
                assert tel.async_wire_executions >= 9
                assert tel.async_wire_fallbacks == 0, f"Unexpected fallbacks: {tel.fallback_reasons}"

            asyncio.run(_verify_zero_fallbacks(alias))


def test_six_async_methods_concurrent_gather_and_guards_postgres(pg_setup):
    uni_alias, _std_alias, _pgb_alias, seeded = pg_setup
    stochelo.install()
    arts = seeded["articles"]

    with direct_driver():
        # Concurrent asyncio.gather across all 6 methods on tokio-postgres pool.
        async def _run_concurrent() -> None:
            stochelo.reset_async_wire_telemetry()

            async def _collect_aiter() -> list[str]:
                return [a.slug async for a in W16Article.objects.using(uni_alias).order_by("slug")]

            async def _collect_aiterator() -> list[str]:
                return [
                    a.slug
                    async for a in W16Article.objects.using(uni_alias)
                    .order_by("slug")
                    .aiterator(chunk_size=1)
                ]

            results = await asyncio.gather(
                _collect_aiter(),
                _collect_aiterator(),
                W16Article.objects.using(uni_alias).ain_bulk(field_name="slug"),
                W16Article.objects.using(uni_alias).aearliest("score"),
                W16Article.objects.using(uni_alias).alatest("score"),
                W16Article.objects.using(uni_alias).acontains(arts[1]),
                _collect_aiter(),
                W16Article.objects.using(uni_alias).acontains(arts[2]),
            )
            assert results[0] == ["alpha", "beta", "gamma"]
            assert results[1] == ["alpha", "beta", "gamma"]
            assert sorted(results[2].keys()) == ["alpha", "beta", "gamma"]
            assert results[3].slug == "alpha"
            assert results[4].slug == "beta"
            assert results[5] is True
            assert results[6] == ["alpha", "beta", "gamma"]
            assert results[7] is True

            tel = stochelo.get_async_wire_telemetry()
            assert tel.async_wire_executions == 8
            assert tel.async_wire_fallbacks == 0

        asyncio.run(_run_concurrent())

        # Inside transaction.atomic(), uncommitted row must be visible via Django fallback.
        with transaction.atomic(using=uni_alias):
            tmp_art = W16Article.objects.using(uni_alias).create(
                slug="tx-temp",
                title="Temp In Atomic",
                score=999,
                published_at=arts[0].published_at + datetime.timedelta(days=5),
                author=seeded["authors"][0],
            )

            async def _inside_atomic() -> tuple[list[str], bool, str]:
                slugs = [
                    a.slug async for a in W16Article.objects.using(uni_alias).order_by("slug")
                ]
                present = await W16Article.objects.using(uni_alias).acontains(tmp_art)
                latest_obj = await W16Article.objects.using(uni_alias).alatest("score")
                return slugs, present, latest_obj.slug

            tx_slugs, tx_present, tx_latest = async_to_sync(_inside_atomic)()
            assert "tx-temp" in tx_slugs
            assert tx_present is True
            assert tx_latest == "tx-temp"
            transaction.set_rollback(True, using=uni_alias)

        assert not W16Article.objects.using(uni_alias).filter(slug="tx-temp").exists()

        # Inside CaptureQueriesContext, queries must be captured via Django fallback.
        with CaptureQueriesContext(connections[uni_alias]) as ctx:
            async def _captured() -> tuple[list[str], bool]:
                slugs = [a.slug async for a in W16Article.objects.using(uni_alias)]
                has_a = await W16Article.objects.using(uni_alias).acontains(arts[0])
                return slugs, has_a

            cap_slugs, cap_has = async_to_sync(_captured)()
            assert len(cap_slugs) == 3
            assert cap_has is True
        assert len(ctx.captured_queries) >= 2

        # Custom QuerySet overrides must invoke the custom subclass methods.
        W16CustomQuerySet.fetch_all_calls = 0
        W16CustomQuerySet.in_bulk_calls = 0
        W16CustomQuerySet.contains_calls = 0
        W16CustomQuerySet.earliest_calls = 0
        W16CustomQuerySet.latest_calls = 0

        async def _custom_overrides() -> None:
            c1 = seeded["custom"][0]
            items = [x.code async for x in W16CustomModel.objects.using(uni_alias)]
            assert items == ["c1", "c2"]
            bulk = await W16CustomModel.objects.using(uni_alias).ain_bulk(field_name="code")
            assert sorted(bulk.keys()) == ["c1", "c2"]
            assert await W16CustomModel.objects.using(uni_alias).acontains(c1) is True
            assert (await W16CustomModel.objects.using(uni_alias).aearliest()).code == "c1"
            assert (await W16CustomModel.objects.using(uni_alias).alatest()).code == "c2"

        asyncio.run(_custom_overrides())
        assert W16CustomQuerySet.fetch_all_calls >= 1
        assert W16CustomQuerySet.in_bulk_calls >= 1
        assert W16CustomQuerySet.contains_calls >= 1
        assert W16CustomQuerySet.earliest_calls >= 1
        assert W16CustomQuerySet.latest_calls >= 1
