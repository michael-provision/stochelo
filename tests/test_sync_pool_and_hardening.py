from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-sync-pool-and-hardening-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, OperationalError, connections, models, transaction
import psycopg
import pytest

import stochelo
from stochelo._native import RustPgSession
from stochelo.backends.postgresql.base import (
    DatabaseWrapper as StocheloPgDatabaseWrapper,
)
from stochelo.sync_pool import (
    SyncPgPool,
    SyncPoolConfig,
    close_sync_pools,
    get_sync_pool_stats,
    reset_sync_pool_stats,
)


def _pg_dsn() -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    parts = [f"host='{host}'", f"port='{port}'", f"dbname='{POSTGRES_TEST_DATABASE}'"]
    if user:
        parts.append(f"user='{user}'")
    if password:
        parts.append(f"password='{password}'")
    return " ".join(parts)


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(_pg_dsn(), connect_timeout=2, autocommit=True)
        conn.close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _pg_available(),
    reason="PostgreSQL test database is not reachable",
)


def _pg_settings_dict(
    *,
    options: dict | None = None,
    conn_max_age: int = 0,
    engine: str = "stochelo.backends.postgresql",
) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": conn_max_age,
        "CONN_HEALTH_CHECKS": False,
        "TIME_ZONE": None,
        "OPTIONS": dict(options or {}),
    }


def _register_alias(
    alias: str,
    *,
    options: dict | None = None,
    conn_max_age: int = 0,
    engine: str = "stochelo.backends.postgresql",
) -> None:
    if alias in connections.databases:
        try:
            connections[alias].close()
        except Exception:
            pass
    close_sync_pools(alias=alias)
    connections.databases[alias] = _pg_settings_dict(
        options=options,
        conn_max_age=conn_max_age,
        engine=engine,
    )
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn.close()
            if hasattr(conn, "close_pool"):
                conn.close_pool()
    except Exception:
        pass
    close_sync_pools(alias=alias)
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _raw_pg_connect() -> psycopg.Connection:
    return psycopg.connect(_pg_dsn(), autocommit=True)


class W22CustomModel(models.Model):
    email = models.TextField(null=True)
    mood = models.TextField(null=True)
    pair = models.TextField(null=True)
    qty = models.IntegerField(null=True)
    pt = models.TextField(null=True)
    mac = models.TextField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_custom_orm"
        managed = False


class W22DomainEnumModel(models.Model):
    email = models.TextField(null=True)
    mood = models.TextField(null=True)
    qty = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_domain_enum_orm"
        managed = False


class W22SoakRow(models.Model):
    worker = models.IntegerField()
    seq = models.IntegerField()
    note = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_soak_row"
        managed = False


class _RecordingSubclassWrapper(StocheloPgDatabaseWrapper):
    hook_new_conn_calls = 0
    hook_close_calls = 0

    def get_new_connection(self, conn_params):
        type(self).hook_new_conn_calls += 1
        return super().get_new_connection(conn_params)

    def close(self):
        type(self).hook_close_calls += 1
        return super().close()


def test_sync_pool_benchmark_200_request_cycles_before_and_after():
    unpooled_alias = "w22_bench_unpooled"
    pooled_alias = "w22_bench_pooled"
    cycles = 200
    _register_alias(unpooled_alias, options={}, conn_max_age=0)
    _register_alias(
        pooled_alias,
        options={"pool": {"min_size": 2, "max_size": 8}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        # Warm 1 cycle on each alias so module imports and DNS resolution are excluded.
        for alias in (unpooled_alias, pooled_alias):
            conn = connections[alias]
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone() == (1,)
            conn.close()

        reset_sync_pool_stats()

        t0 = time.perf_counter()
        unpooled_conn = connections[unpooled_alias]
        for i in range(cycles):
            with unpooled_conn.cursor() as cur:
                cur.execute("SELECT %s::int", [i])
                assert cur.fetchone() == (i,)
            assert getattr(unpooled_conn.connection, "_pooled", False) is False
            unpooled_conn.close()
        unpooled_elapsed = time.perf_counter() - t0

        t1 = time.perf_counter()
        pooled_conn = connections[pooled_alias]
        seen_pids: set[int] = set()
        for i in range(cycles):
            with pooled_conn.cursor() as cur:
                cur.execute("SELECT %s::int, pg_backend_pid()", [i])
                val, pid = cur.fetchone()
                assert val == i
                seen_pids.add(pid)
            assert getattr(pooled_conn.connection, "_pooled", False) is True
            pooled_conn.close()
        pooled_elapsed = time.perf_counter() - t1

        stats = get_sync_pool_stats(alias=pooled_alias)
        speedup = unpooled_elapsed / max(pooled_elapsed, 1e-9)
        print(
            f"\n[Sync Pool Benchmark 200 cycles] unpooled={unpooled_elapsed * 1000:.1f}ms "
            f"pooled={pooled_elapsed * 1000:.1f}ms speedup={speedup:.2f}x "
            f"stats={stats}"
        )

        assert len(seen_pids) == 1
        assert stats["acquires"] == cycles
        assert stats["releases"] == cycles
        assert stats["creates"] == 0  # warm connection reused across all 200 cycles
        assert stats["active"] == 0
        assert stats["idle"] == 1
        assert stats["total"] == 1
        assert stats["timeouts"] == 0
        assert stats["pid"] == os.getpid()
        assert pooled_elapsed < unpooled_elapsed * 0.5, (
            f"expected pooled ({pooled_elapsed:.3f}s) to be at least 2x faster than "
            f"unpooled ({unpooled_elapsed:.3f}s)"
        )
    finally:
        _unregister_alias(unpooled_alias)
        _unregister_alias(pooled_alias)


def test_sync_pool_multithreaded_soak_16_threads_x_50_cycles():
    alias = "w22_soak"
    _register_alias(
        alias,
        options={"pool": {"min_size": 2, "max_size": 4, "timeout": 15.0}},
        conn_max_age=0,
    )
    setup_conn = _raw_pg_connect()
    try:
        setup_conn.execute("DROP TABLE IF EXISTS stochelo_w22_soak_row")
        setup_conn.execute(
            """
            CREATE TABLE stochelo_w22_soak_row (
                id serial PRIMARY KEY,
                worker int NOT NULL,
                seq int NOT NULL,
                note text NOT NULL
            )
            """
        )
        reset_sync_pool_stats()

        max_observed_total = 0
        max_observed_active = 0
        peak_lock = threading.Lock()
        errors: list[BaseException] = []

        def worker_fn(worker_id: int) -> int:
            nonlocal max_observed_total, max_observed_active
            committed = 0
            try:
                conn = connections[alias]
                for seq in range(50):
                    # Interleave committed writes, rolled-back writes, and read checks.
                    should_rollback = (seq % 2) == 1
                    try:
                        with transaction.atomic(using=alias):
                            with conn.cursor() as cur:
                                cur.execute(
                                    "INSERT INTO stochelo_w22_soak_row (worker, seq, note) VALUES (%s, %s, %s)",
                                    [worker_id, seq, "rollback" if should_rollback else "commit"],
                                )
                            snap = get_sync_pool_stats(alias=alias)
                            with peak_lock:
                                max_observed_total = max(max_observed_total, snap["total"])
                                max_observed_active = max(max_observed_active, snap["active"])
                            if should_rollback:
                                raise ValueError("intentional rollback")
                        committed += 1
                    except ValueError:
                        pass
                    finally:
                        conn.close()

                    # Verify rolled-back rows never bleed into subsequent requests.
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT count(*) FROM stochelo_w22_soak_row WHERE worker = %s AND note = 'rollback'",
                            [worker_id],
                        )
                        assert cur.fetchone() == (0,)
                    conn.close()
            except BaseException as exc:
                errors.append(exc)
            finally:
                try:
                    connections[alias].close()
                except Exception:
                    pass
            return committed

        with ThreadPoolExecutor(max_workers=16) as ex:
            futures = [ex.submit(worker_fn, wid) for wid in range(16)]
            total_committed = sum(f.result() for f in futures)

        assert not errors, f"soak errors: {errors!r}"
        assert total_committed == 16 * 25

        with setup_conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM stochelo_w22_soak_row WHERE note = 'commit'")
            assert cur.fetchone() == (16 * 25,)
            cur.execute("SELECT count(*) FROM stochelo_w22_soak_row WHERE note = 'rollback'")
            assert cur.fetchone() == (0,)

        stats = get_sync_pool_stats(alias=alias)
        print(
            f"\n[Sync Pool Soak 16x50] peak_total={max_observed_total} "
            f"peak_active={max_observed_active} stats={stats}"
        )
        assert max_observed_total <= 4
        assert max_observed_active <= 4
        assert stats["total"] <= 4
        assert stats["active"] == 0
        assert stats["waiters"] == 0
        assert stats["timeouts"] == 0
        assert stats["acquires"] == 16 * 100
        assert stats["releases"] == 16 * 100
        assert stats["creates"] <= 4

        connections[alias].close_pool()
        drained = get_sync_pool_stats(alias=alias)
        assert drained["active"] == 0
        assert drained["idle"] == 0
        assert drained["total"] == 0
    finally:
        _unregister_alias(alias)
        setup_conn.execute("DROP TABLE IF EXISTS stochelo_w22_soak_row")
        setup_conn.close()


def test_sync_pool_exhaustion_timeout_and_max_waiting():
    alias_timeout = "w22_exhaust_timeout"
    _register_alias(
        alias_timeout,
        options={"pool": {"min_size": 0, "max_size": 1, "timeout": 0.12}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        holder_ready = threading.Event()
        release_holder = threading.Event()
        holder_err: list[BaseException] = []

        def holder():
            try:
                conn = connections[alias_timeout]
                conn.ensure_connection()
                holder_ready.set()
                release_holder.wait(timeout=5.0)
            except BaseException as exc:
                holder_err.append(exc)
            finally:
                try:
                    connections[alias_timeout].close()
                except Exception:
                    pass

        t = threading.Thread(target=holder)
        t.start()
        assert holder_ready.wait(timeout=5.0)

        t0 = time.monotonic()
        with pytest.raises(OperationalError, match="timed out"):
            connections[alias_timeout].ensure_connection()
        elapsed = time.monotonic() - t0
        assert 0.08 <= elapsed <= 1.5

        stats = get_sync_pool_stats(alias=alias_timeout)
        assert stats["timeouts"] >= 1
        assert stats["active"] == 1

        release_holder.set()
        t.join(timeout=5.0)
        assert not holder_err

        # Pool is immediately usable again after holder releases.
        with connections[alias_timeout].cursor() as cur:
            cur.execute("SELECT 7")
            assert cur.fetchone() == (7,)
        connections[alias_timeout].close()
    finally:
        _unregister_alias(alias_timeout)

    # max_waiting=1: 1 holder + 1 waiter queued -> 3rd thread fails fast immediately.
    alias_mw = "w22_max_waiting"
    _register_alias(
        alias_mw,
        options={"pool": {"min_size": 0, "max_size": 1, "timeout": 3.0, "max_waiting": 1}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        holder_ready = threading.Event()
        release_holder = threading.Event()
        waiter_result: list[int] = []
        waiter_err: list[BaseException] = []

        def holder_fn():
            conn = connections[alias_mw]
            conn.ensure_connection()
            holder_ready.set()
            release_holder.wait(timeout=5.0)
            conn.close()

        def waiter_fn():
            try:
                conn = connections[alias_mw]
                with conn.cursor() as cur:
                    cur.execute("SELECT 99")
                    waiter_result.append(cur.fetchone()[0])
                conn.close()
            except BaseException as exc:
                waiter_err.append(exc)

        t_hold = threading.Thread(target=holder_fn)
        t_hold.start()
        assert holder_ready.wait(timeout=5.0)

        t_wait = threading.Thread(target=waiter_fn)
        t_wait.start()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if get_sync_pool_stats(alias=alias_mw)["waiters"] >= 1:
                break
            time.sleep(0.01)
        assert get_sync_pool_stats(alias=alias_mw)["waiters"] == 1

        t_rej0 = time.monotonic()
        with pytest.raises(OperationalError, match="wait queue full"):
            connections[alias_mw].ensure_connection()
        rej_elapsed = time.monotonic() - t_rej0
        assert rej_elapsed < 0.5, f"expected immediate rejection, took {rej_elapsed:.3f}s"

        release_holder.set()
        t_hold.join(timeout=5.0)
        t_wait.join(timeout=5.0)
        assert not waiter_err
        assert waiter_result == [99]
    finally:
        _unregister_alias(alias_mw)


def test_sync_pool_config_validation_and_dirty_tx_rollback():
    alias_true = "w22_pool_true"
    _register_alias(alias_true, options={"pool": True}, conn_max_age=0)
    try:
        conn = connections[alias_true]
        assert conn.pool is not None
        assert conn.pool.min_size == 4
        assert conn.pool.max_size == 16
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
        conn.close()
    finally:
        _unregister_alias(alias_true)

    alias_ignored = "w22_pool_ignored_opts"
    _register_alias(
        alias_ignored,
        options={"pool": {"min_size": 1, "max_size": 4, "num_workers": 3, "open": True}},
        conn_max_age=0,
    )
    try:
        conn = connections[alias_ignored]
        with conn.cursor() as cur:
            cur.execute("SELECT 2")
            assert cur.fetchone() == (2,)
        conn.close()
    finally:
        _unregister_alias(alias_ignored)

    alias_bad_age = "w22_bad_conn_max_age"
    _register_alias(alias_bad_age, options={"pool": True}, conn_max_age=60)
    try:
        with pytest.raises(ImproperlyConfigured, match="persistent connections"):
            connections[alias_bad_age].ensure_connection()
    finally:
        _unregister_alias(alias_bad_age)

    for idx, bad_opts in enumerate(
        [
            {"pool": {"min_size": 8, "max_size": 4}},
            {"pool": {"max_size": 0}},
            {"pool": {"timeout": -1}},
            {"pool": {"unknown_key": 1}},
            {"max_prepared_statements": -5},
            {"max_prepared_statements": True},
        ]
    ):
        bad_alias = f"w22_bad_cfg_{idx}"
        _register_alias(bad_alias, options=bad_opts, conn_max_age=0)
        try:
            with pytest.raises(ImproperlyConfigured):
                connections[bad_alias].ensure_connection()
        finally:
            _unregister_alias(bad_alias)

    # Dirty uncommitted + aborted transaction on release is rolled back before reuse.
    alias_dirty = "w22_dirty_tx"
    _register_alias(alias_dirty, options={"pool": {"min_size": 0, "max_size": 1}}, conn_max_age=0)
    setup_conn = _raw_pg_connect()
    try:
        setup_conn.execute("DROP TABLE IF EXISTS stochelo_w22_dirty")
        setup_conn.execute("CREATE TABLE stochelo_w22_dirty (id int PRIMARY KEY)")

        conn = connections[alias_dirty]
        conn.ensure_connection()
        conn.connection.autocommit = False
        with conn.cursor() as cur:
            cur.execute("INSERT INTO stochelo_w22_dirty (id) VALUES (101)")
            assert conn.connection.in_transaction is True
        # Force an aborted tx state and close without committing or rolling back.
        with pytest.raises(DatabaseError):
            with conn.cursor() as cur:
                cur.execute("SELECT 1 / 0")
        conn.close()

        # Next checkout gets a clean usable connection and uncommitted row was rolled back.
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM stochelo_w22_dirty")
            assert cur.fetchone() == (0,)
        conn.close()
    finally:
        _unregister_alias(alias_dirty)
        setup_conn.execute("DROP TABLE IF EXISTS stochelo_w22_dirty")
        setup_conn.close()


def test_sync_pool_max_lifetime_and_max_idle_eviction():
    # max_lifetime eviction
    alias_lt = "w22_evict_lifetime"
    _register_alias(
        alias_lt,
        options={"pool": {"min_size": 0, "max_size": 2, "max_lifetime": 0.15, "max_idle": 60.0}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        conn = connections[alias_lt]
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid1 = cur.fetchone()[0]
        conn.close()

        time.sleep(0.22)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid2 = cur.fetchone()[0]
        conn.close()

        stats = get_sync_pool_stats(alias=alias_lt)
        assert pid2 != pid1
        assert stats["discards"] >= 1
        assert stats["creates"] >= 2
    finally:
        _unregister_alias(alias_lt)

    # max_idle eviction
    alias_idle = "w22_evict_idle"
    _register_alias(
        alias_idle,
        options={"pool": {"min_size": 0, "max_size": 2, "max_lifetime": 60.0, "max_idle": 0.15}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        conn = connections[alias_idle]
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid1 = cur.fetchone()[0]
        conn.close()

        time.sleep(0.22)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid2 = cur.fetchone()[0]
        conn.close()

        stats = get_sync_pool_stats(alias=alias_idle)
        assert pid2 != pid1
        assert stats["discards"] >= 1
        assert stats["creates"] >= 2
    finally:
        _unregister_alias(alias_idle)


def test_disconnect_pg_terminate_backend_and_timeouts_hardening():
    alias_pool = "w22_hardening_pool"
    alias_plain = "w22_hardening_plain"
    _register_alias(
        alias_pool,
        options={"pool": {"min_size": 0, "max_size": 2}},
        conn_max_age=0,
    )
    _register_alias(alias_plain, options={}, conn_max_age=0)
    admin = _raw_pg_connect()
    try:
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_lock_tbl")
        admin.execute("CREATE TABLE stochelo_w22_lock_tbl (id int PRIMARY KEY, val text)")
        admin.execute("INSERT INTO stochelo_w22_lock_tbl VALUES (1, 'init')")

        # 1. pg_terminate_backend on an idle pooled connection -> transparent discard + fresh session.
        reset_sync_pool_stats()
        pconn = connections[alias_pool]
        with pconn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            idle_pid = cur.fetchone()[0]
        pconn.close()

        admin.execute("SELECT pg_terminate_backend(%s)", (idle_pid,))
        time.sleep(0.05)

        with pconn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            fresh_pid = cur.fetchone()[0]
        pconn.close()
        assert fresh_pid != idle_pid
        assert get_sync_pool_stats(alias=alias_pool)["discards"] >= 1

        # 2. pg_terminate_backend mid-request -> AdminShutdown (57P01), broken state, clean recovery.
        with pconn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            active_pid = cur.fetchone()[0]
            admin.execute("SELECT pg_terminate_backend(%s)", (active_pid,))
            time.sleep(0.05)
            with pytest.raises(OperationalError) as exc_info:
                cur.execute("SELECT 1")
            cause = exc_info.value.__cause__
            assert isinstance(cause, (psycopg.errors.AdminShutdown, psycopg.OperationalError))
            if isinstance(cause, psycopg.errors.AdminShutdown):
                assert cause.sqlstate == "57P01"
        assert pconn._stochelo_rust_session.is_closed() is True
        assert pconn.is_usable() is False
        pconn.close()

        # Next request acquires a clean working connection from the pool.
        with pconn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), 123")
            new_pid, val = cur.fetchone()
        pconn.close()
        assert new_pid != active_pid
        assert val == 123

        # 3. statement_timeout (57014 -> QueryCanceled) outside and inside atomic().
        plain = connections[alias_plain]
        with plain.cursor() as cur:
            cur.execute("SET statement_timeout = '50ms'")
            with pytest.raises(DatabaseError) as exc_info:
                cur.execute("SELECT pg_sleep(1)")
            assert isinstance(exc_info.value.__cause__, psycopg.errors.QueryCanceled)
            assert exc_info.value.__cause__.sqlstate == "57014"
            assert plain.is_usable() is True
            cur.execute("RESET statement_timeout")
            cur.execute("SELECT 42")
            assert cur.fetchone() == (42,)

        # Inside atomic() with nested savepoint recovery:
        with transaction.atomic(using=alias_plain):
            with plain.cursor() as cur:
                cur.execute("INSERT INTO stochelo_w22_lock_tbl VALUES (2, 'kept')")
            with pytest.raises(DatabaseError) as exc_info:
                with transaction.atomic(using=alias_plain):
                    with plain.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout = '50ms'")
                        cur.execute("SELECT pg_sleep(1)")
            assert isinstance(exc_info.value.__cause__, psycopg.errors.QueryCanceled)
            assert exc_info.value.__cause__.sqlstate == "57014"
            with plain.cursor() as cur:
                cur.execute("SELECT val FROM stochelo_w22_lock_tbl WHERE id = 2")
                assert cur.fetchone() == ("kept",)
        plain.close()

        # 4. lock_timeout (55P03 -> LockNotAvailable).
        locker = psycopg.connect(_pg_dsn(), autocommit=False)
        try:
            locker.execute("SELECT * FROM stochelo_w22_lock_tbl WHERE id = 1 FOR UPDATE").fetchone()
            with pytest.raises(OperationalError) as exc_info:
                with transaction.atomic(using=alias_plain):
                    with plain.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '50ms'")
                        cur.execute("SELECT * FROM stochelo_w22_lock_tbl WHERE id = 1 FOR UPDATE")
            assert isinstance(exc_info.value.__cause__, psycopg.errors.LockNotAvailable)
            assert exc_info.value.__cause__.sqlstate == "55P03"
            assert plain.is_usable() is True
            with plain.cursor() as cur:
                cur.execute("SELECT 77")
                assert cur.fetchone() == (77,)
        finally:
            locker.rollback()
            locker.close()
            plain.close()

        # 5. idle_in_transaction_session_timeout (25P03 -> IdleInTransactionSessionTimeout).
        with pytest.raises(DatabaseError) as exc_info:
            with transaction.atomic(using=alias_pool):
                with pconn.cursor() as cur:
                    cur.execute("SET LOCAL idle_in_transaction_session_timeout = '80ms'")
                    cur.execute("SELECT 1")
                time.sleep(0.25)
                with pconn.cursor() as cur:
                    cur.execute("SELECT 2")
        cause = exc_info.value.__cause__
        assert isinstance(
            cause,
            (psycopg.errors.IdleInTransactionSessionTimeout, psycopg.OperationalError),
        )
        if isinstance(cause, psycopg.errors.IdleInTransactionSessionTimeout):
            assert cause.sqlstate == "25P03"
        assert pconn.is_usable() is False
        pconn.close()

        # Pool cleanly replaces the terminated connection on the next request.
        with pconn.cursor() as cur:
            cur.execute("SELECT 88")
            assert cur.fetchone() == (88,)
        pconn.close()
    finally:
        _unregister_alias(alias_pool)
        _unregister_alias(alias_plain)
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_lock_tbl")
        admin.close()


def test_bounded_prepared_statement_lru_cache_and_deallocate_on_live_pg():
    # Direct RustPgSession test: 600 distinct shapes capped at 64.
    sess = RustPgSession(_pg_dsn(), max_prepared_statements=64, prepare_threshold=0)
    sess.autocommit = True
    try:
        assert sess.max_prepared_statements == 64
        # Prime one hot query and touch it repeatedly across eviction waves.
        hot_sql = "SELECT 999999 AS hot_col, %s::int AS p"
        rows, _, _ = sess.dbapi_execute(hot_sql, [1])
        assert rows == [(999999, 1)]

        for i in range(600):
            if i % 30 == 0:
                rows, _, _ = sess.dbapi_execute(hot_sql, [i])
                assert rows == [(999999, i)]
            rows, _, _ = sess.dbapi_execute(f"SELECT {i} AS q_{i}, %s::int AS p", [i])
            assert rows == [(i, i)]

        rows, _, _ = sess.dbapi_execute("SELECT count(*) FROM pg_prepared_statements", None)
        pg_count = rows[0][0]
        client_count = sess.prepared_statement_count()
        print(f"\n[Prepared LRU 600/64] pg_prepared_statements={pg_count} client={client_count}")
        assert pg_count <= 64
        assert client_count <= 64

        # Verify hot query stayed cached in pg_prepared_statements due to LRU refresh.
        hot_rows, _, _ = sess.dbapi_execute(
            "SELECT count(*) FROM pg_prepared_statements WHERE statement LIKE %s",
            ["%hot_col%"],
        )
        assert hot_rows[0][0] == 1

        # Dynamically shrink to 16 and verify server-side pg_prepared_statements shrinks.
        sess.set_max_prepared_statements(16)
        assert sess.max_prepared_statements == 16
        rows, _, _ = sess.dbapi_execute("SELECT count(*) FROM pg_prepared_statements", None)
        assert rows[0][0] <= 16
        assert sess.prepared_statement_count() <= 16

        # Setting 0 disables caching and deallocates all cached prepared statements.
        sess.set_max_prepared_statements(0)
        assert sess.max_prepared_statements == 0
        rows, _, _ = sess.dbapi_execute("SELECT count(*) FROM pg_prepared_statements", None)
        assert rows[0][0] == 0
        assert sess.prepared_statement_count() == 0
    finally:
        sess.close()

    # Django DatabaseWrapper pooled + unpooled test: 500 distinct queries capped at 32.
    alias = "w22_lru_django"
    _register_alias(
        alias,
        options={"pool": {"min_size": 1, "max_size": 2, "max_prepared_statements": 32}},
        conn_max_age=0,
    )
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            for i in range(500):
                cur.execute(f"SELECT {i} AS d_{i}, %s::int AS p", [i])
                assert cur.fetchone() == (i, i)
            cur.execute("SELECT count(*) FROM pg_prepared_statements")
            pg_count = cur.fetchone()[0]
            client_count = conn._stochelo_rust_session.prepared_statement_count()
        print(f"[Django Prepared LRU 500/32] pg_prepared_statements={pg_count} client={client_count}")
        assert pg_count <= 32
        assert client_count <= 32
        conn.close()
    finally:
        _unregister_alias(alias)


def test_custom_pg_extension_oids_domains_enums_composites_and_orm_direct_wire():
    alias = "w22_custom_oids"
    _register_alias(alias, options={"pool": {"min_size": 1, "max_size": 4}}, conn_max_age=0)
    admin = _raw_pg_connect()
    installed_exts: set[str] = set()
    try:
        for ext in ("citext", "ltree", "vector", "cube", "isn"):
            try:
                admin.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")
                installed_exts.add(ext)
            except Exception:
                pass

        admin.execute("DROP TABLE IF EXISTS stochelo_w22_custom_ext")
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_custom_orm")
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_domain_enum_orm")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_mood CASCADE")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_pair CASCADE")
        admin.execute("DROP DOMAIN IF EXISTS stochelo_w22_email CASCADE")
        admin.execute("DROP DOMAIN IF EXISTS stochelo_w22_pos_int CASCADE")

        admin.execute("CREATE DOMAIN stochelo_w22_email AS text CHECK (VALUE LIKE '%@%')")
        admin.execute("CREATE DOMAIN stochelo_w22_pos_int AS integer CHECK (VALUE > 0)")
        admin.execute("CREATE TYPE stochelo_w22_mood AS ENUM ('happy', 'calm', 'focused')")
        admin.execute("CREATE TYPE stochelo_w22_pair AS (k text, v int)")

        col_defs = [
            "id serial PRIMARY KEY",
            "email stochelo_w22_email",
            "qty stochelo_w22_pos_int",
            "mood stochelo_w22_mood",
            "pair stochelo_w22_pair",
            "pt point",
            "mac macaddr",
            "bits varbit",
            "price money",
        ]
        col_names = ["email", "qty", "mood", "pair", "pt", "mac", "bits", "price"]
        insert_vals: list[object] = [
            "o'brien@example.com",
            42,
            "focused",
            "(alpha,7)",
            "(1.5,2.5)",
            "08:00:2b:01:02:03",
            "10110",
            "$12.34",
        ]
        if "citext" in installed_exts:
            col_defs.append("ci citext")
            col_names.append("ci")
            insert_vals.append("Mixed'Case\\Val")
        if "ltree" in installed_exts:
            col_defs.append("path ltree")
            col_names.append("path")
            insert_vals.append("Top.Science.Astronomy")
        if "vector" in installed_exts:
            col_defs.append("emb vector(3)")
            col_names.append("emb")
            insert_vals.append("[1,2,3]")
        if "cube" in installed_exts:
            col_defs.append("box cube")
            col_names.append("box")
            insert_vals.append("(1,2),(3,4)")
        if "isn" in installed_exts:
            col_defs.append("book isbn")
            col_names.append("book")
            insert_vals.append("0-393-04002-X")

        admin.execute(f"CREATE TABLE stochelo_w22_custom_ext ({', '.join(col_defs)})")

        cols_sql = ", ".join(col_names)
        placeholders = ", ".join(["%s"] * len(col_names))

        for pt in (0, None):
            sess = RustPgSession(_pg_dsn(), prepare_threshold=pt)
            sess.autocommit = True
            try:
                ret_rows, _, _ = sess.dbapi_execute(
                    f"INSERT INTO stochelo_w22_custom_ext ({cols_sql}) VALUES ({placeholders}) "
                    f"RETURNING id, {cols_sql}",
                    insert_vals,
                )
                rid = ret_rows[0][0]
                psy_row = admin.execute(
                    f"SELECT id, {cols_sql} FROM stochelo_w22_custom_ext WHERE id = %s",
                    (rid,),
                ).fetchone()
                sel_rows, _, _ = sess.dbapi_execute(
                    f"SELECT id, {cols_sql} FROM stochelo_w22_custom_ext WHERE id = %s",
                    [rid],
                )
                assert ret_rows[0] == psy_row
                assert sel_rows[0] == psy_row

                upd_rows, _, _ = sess.dbapi_execute(
                    "UPDATE stochelo_w22_custom_ext SET email = %s, mood = %s, pair = %s "
                    "WHERE id = %s RETURNING email, mood, pair",
                    ["updated@example.org", "happy", "(beta,9)", rid],
                )
                assert upd_rows == [("updated@example.org", "happy", "(beta,9)")]

                null_rows, _, _ = sess.dbapi_execute(
                    f"INSERT INTO stochelo_w22_custom_ext (email) VALUES (NULL) RETURNING {cols_sql}",
                    None,
                )
                assert null_rows == [(None,) * len(col_names)]
            finally:
                sess.close()

        # Verify Django ORM + stochelo.direct_driver() on custom tables.
        admin.execute(
            """
            CREATE TABLE stochelo_w22_custom_orm (
                id serial PRIMARY KEY,
                email stochelo_w22_email,
                mood stochelo_w22_mood,
                pair stochelo_w22_pair,
                qty stochelo_w22_pos_int,
                pt point,
                mac macaddr
            )
            """
        )
        admin.execute(
            """
            CREATE TABLE stochelo_w22_domain_enum_orm (
                id serial PRIMARY KEY,
                email stochelo_w22_email,
                mood stochelo_w22_mood,
                qty stochelo_w22_pos_int
            )
            """
        )
        stochelo.patch_django()
        with stochelo.direct_driver():
            obj = W22CustomModel.objects.using(alias).create(
                email="orm@example.com",
                mood="focused",
                pair="(orm,5)",
                qty=11,
                pt="(3,4)",
                mac="08:00:2b:01:02:03",
            )
            fetched = W22CustomModel.objects.using(alias).get(pk=obj.pk)
            assert (fetched.email, fetched.mood, fetched.pair, fetched.qty, fetched.pt, fetched.mac) == (
                "orm@example.com",
                "focused",
                "(orm,5)",
                11,
                "(3,4)",
                "08:00:2b:01:02:03",
            )
            W22CustomModel.objects.using(alias).filter(pk=obj.pk).update(mood="calm", qty=12)
            vals = list(
                W22CustomModel.objects.using(alias)
                .filter(pk=obj.pk)
                .values_list("mood", "qty", "pair")
            )
            assert vals == [("calm", 12, "(orm,5)")]

            de = W22DomainEnumModel.objects.using(alias).create(
                email="dom@example.com",
                mood="happy",
                qty=7,
            )
            de_got = W22DomainEnumModel.objects.using(alias).get(pk=de.pk)
            assert (de_got.email, de_got.mood, de_got.qty) == ("dom@example.com", "happy", 7)
            assert type(de_got.qty) is int
    finally:
        _unregister_alias(alias)
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_custom_ext")
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_custom_orm")
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_domain_enum_orm")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_mood CASCADE")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_pair CASCADE")
        admin.execute("DROP DOMAIN IF EXISTS stochelo_w22_email CASCADE")
        admin.execute("DROP DOMAIN IF EXISTS stochelo_w22_pos_int CASCADE")
        admin.close()


@pytest.mark.parametrize(
    "engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"]
)
def test_failed_shadow_native_read_keeps_the_transaction_usable(engine, monkeypatch):
    alias = "w22_shadow_atomic"
    _register_alias(alias, engine=engine)

    def fail_in_database(*args, **kwargs):
        with connections[alias].cursor() as cursor:
            cursor.execute("SELECT no_such_column")

    try:
        with connections[alias].cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS "stochelo_w22_soak_row" CASCADE')
        with connections[alias].schema_editor() as editor:
            editor.create_model(W22SoakRow)
        rows = W22SoakRow.objects.using(alias)
        with stochelo.patch_django():
            for executor in (
                "_execute_native_fetch",
                "_execute_native_count",
                "_execute_native_exists",
                "_execute_native_aggregate",
                "execute_combinator_fetch",
                "execute_combinator_count",
                "execute_combinator_exists",
            ):
                monkeypatch.setattr(stochelo.patch, executor, fail_in_database)
            stochelo.reset_shadow_telemetry()
            with stochelo.shadow_check(sample_rate=1.0), transaction.atomic(using=alias):
                assert list(rows.all()) == []
                assert rows.count() == 0
                assert rows.exists() is False
                assert rows.aggregate(n=models.Count("pk")) == {"n": 0}
                assert list(rows.all().union(rows.all())) == []
                assert rows.all().union(rows.all()).count() == 0
                assert rows.all().union(rows.all()).exists() is False
            assert stochelo.get_shadow_telemetry().native_errors == 7
    finally:
        with connections[alias].cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS "stochelo_w22_soak_row" CASCADE')
        _unregister_alias(alias)


def test_subclassing_database_wrapper_with_pool_and_direct_wire():
    alias = "w22_subclass_pool"
    _RecordingSubclassWrapper.hook_new_conn_calls = 0
    _RecordingSubclassWrapper.hook_close_calls = 0
    close_sync_pools(alias=alias)
    reset_sync_pool_stats()

    cfg = _pg_settings_dict(options={"pool": {"min_size": 1, "max_size": 4}}, conn_max_age=0)
    wrapper = _RecordingSubclassWrapper(cfg, alias=alias)
    admin = _raw_pg_connect()
    try:
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_domain_enum_orm")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_sub_mood CASCADE")
        admin.execute("CREATE TYPE stochelo_w22_sub_mood AS ENUM ('alpha', 'beta')")
        admin.execute(
            """
            CREATE TABLE stochelo_w22_domain_enum_orm (
                id serial PRIMARY KEY,
                email text,
                mood stochelo_w22_sub_mood,
                qty int
            )
            """
        )

        # Register the custom wrapper instance on Django's connection handler.
        connections.databases[alias] = cfg
        setattr(connections._connections, alias, wrapper)

        stochelo.patch_django()
        pids: set[int] = set()
        with stochelo.direct_driver():
            for i in range(5):
                row = W22DomainEnumModel.objects.using(alias).create(
                    email=f"u{i}@example.com",
                    mood="alpha" if i % 2 == 0 else "beta",
                    qty=i + 1,
                )
                got = W22DomainEnumModel.objects.using(alias).get(pk=row.pk)
                assert got.qty == i + 1
                with wrapper.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid()")
                    pids.add(cur.fetchone()[0])
                wrapper.close()

        stats = get_sync_pool_stats(alias=alias)
        assert _RecordingSubclassWrapper.hook_new_conn_calls == 5
        assert _RecordingSubclassWrapper.hook_close_calls == 5
        assert len(pids) == 1
        assert stats["creates"] == 1
        assert stats["acquires"] == 5
        assert stats["releases"] == 5
        assert stats["active"] == 0
        assert stats["idle"] == 1
    finally:
        wrapper.close()
        wrapper.close_pool()
        _unregister_alias(alias)
        admin.execute("DROP TABLE IF EXISTS stochelo_w22_domain_enum_orm")
        admin.execute("DROP TYPE IF EXISTS stochelo_w22_sub_mood CASCADE")
        admin.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is unavailable on this platform")
def test_sync_pool_fork_safety_parent_and_child_isolated():
    alias = f"w22_fork_{uuid.uuid4().hex[:8]}"
    _register_alias(
        alias,
        options={"pool": {"min_size": 1, "max_size": 4}},
        conn_max_age=0,
    )
    reset_sync_pool_stats()
    try:
        parent_conn = connections[alias]
        with parent_conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            parent_pg_pid = cur.fetchone()[0]
        parent_conn.close()

        pre_stats = get_sync_pool_stats(alias=alias)
        assert pre_stats["pid"] == os.getpid()
        assert pre_stats["idle"] == 1
        assert pre_stats["active"] == 0

        r_fd, w_fd = os.pipe()
        child_pid = os.fork()
        if child_pid == 0:
            os.close(r_fd)
            code = 0
            msg = ""
            try:
                child_stats_before = get_sync_pool_stats(alias=alias)
                assert child_stats_before["pid"] == os.getpid()
                assert child_stats_before["idle"] == 0
                assert child_stats_before["active"] == 0
                assert child_stats_before["total"] == 0

                child_conn = connections[alias]
                with child_conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid(), 1234")
                    child_pg_pid, val = cur.fetchone()
                assert val == 1234
                assert child_pg_pid != parent_pg_pid
                child_conn.close()

                child_stats_after = get_sync_pool_stats(alias=alias)
                assert child_stats_after["pid"] == os.getpid()
                assert child_stats_after["creates"] == 1
                assert child_stats_after["idle"] == 1
                child_conn.close_pool()
                msg = f"ok:{child_pg_pid}"
            except BaseException as exc:
                code = 1
                msg = f"err:{type(exc).__name__}:{exc}"
            finally:
                try:
                    os.write(w_fd, msg.encode("utf-8"))
                    os.close(w_fd)
                except Exception:
                    pass
                os._exit(code)

        os.close(w_fd)
        raw_out = b""
        while True:
            chunk = os.read(r_fd, 4096)
            if not chunk:
                break
            raw_out += chunk
        os.close(r_fd)
        _, wait_status = os.waitpid(child_pid, 0)
        decoded = raw_out.decode("utf-8", errors="replace")
        assert os.WIFEXITED(wait_status) and os.WEXITSTATUS(wait_status) == 0, (
            f"child failed (status={wait_status}): {decoded}"
        )
        assert decoded.startswith("ok:")

        # Parent's existing pooled connection must still be untouched and usable.
        with parent_conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), 5678")
            parent_pg_pid_after, val_after = cur.fetchone()
        parent_conn.close()
        assert parent_pg_pid_after == parent_pg_pid
        assert val_after == 5678
    finally:
        _unregister_alias(alias)


class _InterruptedByTimeLimit(BaseException):
    pass


class _InterruptingSession:
    def __init__(self, interrupted_method: str) -> None:
        self.interrupted_method = interrupted_method
        self.closed = False

    def _interrupt_if_selected(self, method: str) -> None:
        if method == self.interrupted_method:
            raise _InterruptedByTimeLimit

    def is_closed(self) -> bool:
        return self.closed

    def is_usable(self) -> bool:
        self._interrupt_if_selected("is_usable")
        return True

    def reset_for_pool(self) -> bool:
        self._interrupt_if_selected("reset_for_pool")
        return True

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("interrupted_step", ["connect", "is_usable", "reset_for_pool"])
def test_interrupted_pool_operations_do_not_leak_slots(interrupted_step, monkeypatch):
    pool = SyncPgPool(
        alias="w22_interrupt",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=None,
        config=SyncPoolConfig(min_size=0, max_size=1, timeout=0.2),
    )
    session = _InterruptingSession(interrupted_step)

    def create_session():
        if interrupted_step == "connect":
            raise _InterruptedByTimeLimit
        return session

    with monkeypatch.context() as patched:
        patched.setattr(pool, "_create_session", create_session)
        with pytest.raises(_InterruptedByTimeLimit):
            pool.release(pool.acquire())
            pool.acquire()

    assert pool.get_stats()["total"] == 0
    assert session.closed is (interrupted_step != "connect")
    live_session = pool.acquire()
    pool.release(live_session)
    pool.close()
