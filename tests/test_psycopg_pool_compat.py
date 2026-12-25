from __future__ import annotations

import os
import sys
import threading
import time
import types
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-psycopg-pool-compat-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import (
    DataError,
    OperationalError,
    ProgrammingError,
    connections,
    models,
    transaction,
)
from django.db.backends.postgresql.base import Cursor as DjangoPgCursor
from django.db.backends.postgresql.base import ServerBindingCursor
from django.db.backends.postgresql.psycopg_any import IsolationLevel
from django.db.models import Value
from django.db.models.functions import Coalesce
import psycopg
from psycopg.pq import ConnStatus, TransactionStatus
import pytest

from stochelo._native import RustPgSession
from stochelo.backends.postgresql.base import (
    DatabaseWrapper as StocheloPgDatabaseWrapper,
    _RustPgConnectionInfo,
    _RustPgDbapiConnection,
)
from stochelo.sync_pool import (
    SyncPgPool,
    SyncPoolConfig,
    close_sync_pools,
    reset_sync_pool_stats,
)


def _pg_dsn(*, port: str | None = None, dbname: str | None = None, connect_timeout: str | None = None) -> str:
    host = os.environ.get("PGHOST", "localhost")
    eff_port = port if port is not None else os.environ.get("PGPORT", "5432")
    eff_db = dbname if dbname is not None else POSTGRES_TEST_DATABASE
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    parts = [f"host='{host}'", f"port='{eff_port}'", f"dbname='{eff_db}'"]
    if user:
        parts.append(f"user='{user}'")
    if password:
        parts.append(f"password='{password}'")
    if connect_timeout is not None:
        parts.append(f"connect_timeout='{connect_timeout}'")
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
    conn_health_checks: bool = False,
    port: str | None = None,
    name: str | None = None,
) -> dict:
    return {
        "ENGINE": "stochelo.backends.postgresql",
        "NAME": name if name is not None else POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": port if port is not None else os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": conn_max_age,
        "CONN_HEALTH_CHECKS": conn_health_checks,
        "TIME_ZONE": None,
        "OPTIONS": dict(options or {}),
    }


def _register_alias(
    alias: str,
    *,
    options: dict | None = None,
    conn_max_age: int = 0,
    conn_health_checks: bool = False,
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
        conn_health_checks=conn_health_checks,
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


class W23FailoverItem(models.Model):
    label = models.CharField(max_length=64)
    counter = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_failover_item"
        managed = False


class W23ReporterRow(models.Model):
    first_name = models.CharField(max_length=30, default="")
    last_name = models.CharField(max_length=30, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_reporter_row"
        managed = False


class W23PersonRow(models.Model):
    first_name = models.CharField(max_length=20)
    last_name = models.CharField(max_length=20)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_person_row"
        managed = False


def test_sync_pool_psycopg_pool_facade_properties_open_getconn_putconn_and_context():
    cfg = SyncPoolConfig(
        min_size=2,
        max_size=4,
        timeout=5.0,
        max_lifetime=120.0,
        max_idle=60.0,
        max_waiting=3,
        name="stochelo-primary-pool",
    )
    pool = SyncPgPool(
        alias="w23_facade",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=cfg,
    )
    other_pool = SyncPgPool(
        alias="w23_other",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=2),
    )
    try:
        assert pool.timeout == 5.0
        assert pool.min_size == 2
        assert pool.max_size == 4
        assert pool.max_lifetime == 120.0
        assert pool.max_idle == 60.0
        assert pool.max_waiting == 3
        assert pool.name == "stochelo-primary-pool"
        assert pool.closed is False

        pool.open()
        stats_after_open = pool.get_stats()
        assert stats_after_open["pool_min"] == 2
        assert stats_after_open["pool_max"] == 4
        assert stats_after_open["pool_size"] == 2
        assert stats_after_open["pool_available"] == 2
        assert stats_after_open["creates"] == 2
        assert stats_after_open["connections_num"] == 2
        assert stats_after_open["connections_errors"] == 0

        # Calling open() again is idempotent when min_size sessions already exist.
        pool.open(wait=True, timeout=5.0)
        assert pool.get_stats()["creates"] == 2
        assert pool.get_stats()["pool_available"] == 2

        conn = pool.getconn(timeout=2.0)
        assert isinstance(conn, _RustPgDbapiConnection)
        assert conn._pool is pool
        assert conn.broken is False
        assert conn.closed is False
        assert isinstance(conn.info, _RustPgConnectionInfo)
        assert conn.info.status == ConnStatus.OK
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert conn.info.vendor == "PostgreSQL"
        assert conn.info.encoding == "utf-8"
        assert conn.info.server_version >= 140000
        assert conn.info.backend_pid > 0

        with conn.cursor() as cur:
            cur.execute("SELECT 40 + 2, pg_backend_pid()")
            val, pid = cur.fetchone()
            assert val == 42
            assert pid == conn.info.backend_pid

        stats_checked_out = pool.get_stats()
        assert stats_checked_out["active"] == 1
        assert stats_checked_out["pool_available"] == 1
        assert stats_checked_out["pool_size"] == 2
        assert stats_checked_out["requests_num"] == 1

        # Returning to the wrong pool raises ValueError without closing conn.
        with pytest.raises(ValueError, match="does not belong"):
            other_pool.putconn(conn)
        assert conn.closed is False

        # putconn() followed by duplicate putconn() and close() must not double-release.
        pool.putconn(conn)
        assert conn.closed is True
        assert conn.broken is True
        assert conn.info.status == ConnStatus.BAD
        assert conn.info.transaction_status == TransactionStatus.UNKNOWN
        releases_after_first = pool.get_stats()["releases"]
        assert releases_after_first == 1

        # Re-check out the same underlying session, then call stale handle putconn/close.
        conn_reused = pool.getconn(timeout=2.0)
        assert conn_reused.info.backend_pid == pid
        pool.putconn(conn)
        conn.close()
        assert pool.get_stats()["releases"] == releases_after_first
        assert pool.get_stats()["active"] == 1
        assert conn_reused.closed is False

        # Close via conn.close(), then call putconn() -> still single release.
        conn_reused.close()
        pool.putconn(conn_reused)
        assert pool.get_stats()["releases"] == releases_after_first + 1
        assert pool.get_stats()["active"] == 0
        assert pool.get_stats()["pool_available"] == 2

        # Context manager checkout and automatic return.
        with pool.connection(timeout=2.0) as ctx_conn:
            assert ctx_conn._pool is pool
            assert ctx_conn.info.status == ConnStatus.OK
            with ctx_conn.cursor() as cur:
                cur.execute("SELECT 123")
                assert cur.fetchone() == (123,)
        assert ctx_conn.closed is True
        assert pool.get_stats()["active"] == 0
        assert pool.get_stats()["pool_available"] == 2

        # Raw RustPgSession acquired via acquire() is also accepted by putconn().
        raw_sess = pool.acquire(timeout=2.0)
        assert isinstance(raw_sess, RustPgSession)
        pool.putconn(raw_sess)
        assert pool.get_stats()["active"] == 0
        assert pool.get_stats()["pool_available"] == 2

        pool.close()
        assert pool.closed is True
        assert pool.get_stats()["pool_size"] == 0
        assert pool.get_stats()["pool_available"] == 0

        with pytest.raises(psycopg.OperationalError, match="closed"):
            pool.open()
        with pytest.raises(psycopg.OperationalError, match="closed"):
            pool.getconn(timeout=0.5)
        with pytest.raises(psycopg.OperationalError, match="closed"):
            pool.check()
    finally:
        pool.close()
        other_pool.close()


@pytest.mark.parametrize("health_checks", [True, False])
def test_custom_pool_check_retries_rejected_sessions_and_checks_reuse(health_checks):
    checked = []
    pids = []

    class Check:
        __hash__ = None

        def __call__(self, conn):
            checked.append(conn)
            pids.append(conn.execute("SELECT pg_backend_pid()").fetchone()[0])
            if len(checked) == 1:
                raise psycopg.OperationalError("reject this connection")
            if len(checked) == 3:
                conn.close()

    check = Check()
    options = {"pool": {"min_size": 0, "max_size": 1, "timeout": 2.0, "check": check}}
    wrapper = StocheloPgDatabaseWrapper(
        _pg_settings_dict(options=options, conn_health_checks=health_checks),
        alias="custom_pool_check",
    )
    try:
        pool = wrapper.pool
        assert pool._check is check
        with wrapper.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            assert cur.fetchone() == (pids[1],)
        assert wrapper.connection is checked[1]
        assert checked[0].closed
        assert pids[0] != pids[1]
        wrapper.close()
        pool.check()
        assert len(checked) == 2
        with pool.connection() as conn:
            assert conn is checked[3]
            assert checked[2].closed
            assert pids[1] == pids[2] != pids[3] == conn.info.backend_pid
        raw = pool.acquire()
        try:
            assert pids[4] == pids[3]
            assert checked[4].closed
        finally:
            pool.release(raw)
        assert pool.get_stats()["active"] == 0
        assert pool.get_stats()["discards"] == 2
        assert pool.get_stats()["requests_num"] == 3
        assert options["pool"]["check"] is check
    finally:
        wrapper.close()
        wrapper.close_pool()


def test_custom_pool_check_timeout_and_interruption_release_the_only_slot():
    attempts = []
    error = psycopg.OperationalError("unhealthy")

    def check(conn):
        attempts.append(conn)
        if error:
            raise error

    options = {"pool": {"min_size": 0, "max_size": 1, "check": check}}
    wrapper = StocheloPgDatabaseWrapper(
        _pg_settings_dict(options=options), alias="pool_check_failed"
    )
    try:
        pool = wrapper.pool
        with pytest.raises(psycopg.OperationalError, match="timed out"):
            pool.getconn(timeout=0.1)
        assert attempts and all(conn.closed for conn in attempts)
        assert pool.get_stats()["total"] == 0
        assert pool.get_stats()["timeouts"] == 1
        error = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            pool.getconn()
        assert attempts[-1].closed
        assert pool.get_stats()["total"] == 0
        error = None
        with pool.connection() as conn:
            assert conn is attempts[-1]
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        wrapper.close_pool()


def test_explicit_none_disables_default_pool_check():
    cfg = _pg_settings_dict(options={"pool": {"check": None}}, conn_health_checks=True)
    wrapper = StocheloPgDatabaseWrapper(cfg, alias="pool_disabled_check")
    try:
        assert wrapper.pool._check is None
        assert cfg["OPTIONS"]["pool"] == {"check": None}
    finally:
        wrapper.close_pool()


def test_pool_connection_commits_only_on_success():
    pool = SyncPgPool(
        alias="pool_transaction",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        with pool.connection() as conn, conn.cursor() as cursor:
            pid = conn.info.backend_pid
            cursor.execute("CREATE TEMP TABLE pool_tx (id int UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        with pool.connection() as conn, conn.cursor() as cursor:
            conn.autocommit = False
            cursor.execute("INSERT INTO pool_tx VALUES (1)")
        with pytest.raises(RuntimeError, match="abort"):
            with pool.connection() as conn, conn.cursor() as cursor:
                conn.autocommit = False
                cursor.execute("INSERT INTO pool_tx VALUES (2)")
                raise RuntimeError("abort")
        with pool.connection() as conn, conn.cursor() as cursor:
            conn.autocommit = False
            cursor.execute("INSERT INTO pool_tx VALUES (3)")
            conn.rollback()
        with pytest.raises(psycopg.errors.UniqueViolation):
            with pool.connection() as conn, conn.cursor() as cursor:
                conn.autocommit = False
                cursor.execute("INSERT INTO pool_tx VALUES (4), (4)")
        with pool.connection() as conn, conn.cursor() as cursor:
            assert conn.info.backend_pid == pid
            assert conn.autocommit
            cursor.execute("SELECT id FROM pool_tx")
            assert cursor.fetchall() == [(1,)]
        assert pool.get_stats()["active"] == 0
    finally:
        pool.close()


def test_sync_pool_timeout_pooltimeout_connections_errors_and_pop_stats(monkeypatch):
    # 1. Timeout raises OperationalError normally, and PoolTimeout when psycopg_pool is present.
    pool = SyncPgPool(
        alias="w23_timeout",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1, timeout=0.08),
    )
    try:
        held = pool.getconn(timeout=2.0)
        try:
            with pytest.raises(psycopg.OperationalError, match="timed out"):
                pool.getconn(timeout=0.06)

            fake_mod = types.ModuleType("psycopg_pool")

            class FakePoolTimeout(psycopg.OperationalError):
                pass

            fake_mod.PoolTimeout = FakePoolTimeout
            monkeypatch.setitem(sys.modules, "psycopg_pool", fake_mod)

            with pytest.raises(FakePoolTimeout, match="timed out") as exc_info:
                pool.getconn(timeout=0.06)
            assert isinstance(exc_info.value, psycopg.OperationalError)
        finally:
            pool.putconn(held)

        stats = pool.get_stats()
        assert stats["timeouts"] == 2
        assert stats["requests_errors"] == 2
        assert stats["requests_queued"] >= 2
        assert stats["requests_num"] == 3
        assert stats["active"] == 0
        assert stats["pool_available"] == 1

        popped = pool.pop_stats()
        assert popped["timeouts"] == 2
        assert popped["requests_errors"] == 2
        assert popped["requests_num"] == 3
        assert popped["pool_size"] == 1
        assert popped["pool_available"] == 1

        after_pop = pool.get_stats()
        assert after_pop["timeouts"] == 0
        assert after_pop["requests_errors"] == 0
        assert after_pop["requests_num"] == 0
        assert after_pop["requests_queued"] == 0
        assert after_pop["acquires"] == 0
        assert after_pop["releases"] == 0
        assert after_pop["creates"] == 0
        assert after_pop["connections_num"] == 0
        assert after_pop["connections_errors"] == 0
        assert after_pop["pool_size"] == 1
        assert after_pop["pool_available"] == 1
    finally:
        pool.close()

    # 2. Bad DSN increments connections_errors without leaking active slots.
    bad_pool = SyncPgPool(
        alias="w23_bad_dsn",
        dsn=_pg_dsn(port="1", dbname="nonexistent_w23_db", connect_timeout="1"),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=1, max_size=2, timeout=1.0),
    )
    try:
        # open(wait=False) records the error in connections_errors without raising.
        bad_pool.open(wait=False, timeout=2.0)
        s1 = bad_pool.get_stats()
        assert s1["connections_errors"] >= 1
        assert s1["connections_num"] >= 1
        assert s1["active"] == 0

        # getconn() increments connections_errors and requests_errors and raises OperationalError.
        with pytest.raises(psycopg.OperationalError):
            bad_pool.getconn(timeout=1.0)
        s2 = bad_pool.get_stats()
        assert s2["connections_errors"] == s1["connections_errors"] + 1
        assert s2["requests_errors"] >= 1
        assert s2["active"] == 0

        # open(wait=True) raises OperationalError and increments connections_errors again.
        with pytest.raises(psycopg.OperationalError):
            bad_pool.open(wait=True, timeout=2.0)
        s3 = bad_pool.get_stats()
        assert s3["connections_errors"] == s2["connections_errors"] + 1
        assert s3["active"] == 0
    finally:
        bad_pool.close()

    # 3. Concurrent waiter increments requests_waiting and requests_queued cleanly.
    wait_pool = SyncPgPool(
        alias="w23_wait_stats",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1, timeout=3.0),
    )
    try:
        held = wait_pool.getconn(timeout=2.0)
        got_val: list[int] = []
        wait_err: list[BaseException] = []

        def waiter():
            try:
                with wait_pool.connection(timeout=3.0) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 77")
                        got_val.append(cur.fetchone()[0])
            except BaseException as exc:
                wait_err.append(exc)

        t = threading.Thread(target=waiter)
        t.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if wait_pool.get_stats()["requests_waiting"] >= 1:
                break
            time.sleep(0.01)
        assert wait_pool.get_stats()["requests_waiting"] == 1
        wait_pool.putconn(held)
        t.join(timeout=3.0)
        assert not wait_err
        assert got_val == [77]
        final_stats = wait_pool.get_stats()
        assert final_stats["requests_waiting"] == 0
        assert final_stats["requests_queued"] >= 1
        assert final_stats["active"] == 0
        assert final_stats["pool_available"] == 1
    finally:
        wait_pool.close()


def test_returned_connection_and_cursors_cannot_touch_reused_session():
    pool = SyncPgPool(
        alias="pool_reuse",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        first = pool.getconn()
        pid = first.info.backend_pid
        cursor = first.cursor()
        copy = cursor.copy("COPY (SELECT 1) TO STDOUT")
        previous = first.cursor(name="reused", withhold=True)
        previous.execute("SELECT 1")
        pool.putconn(first)

        with pool.connection() as current:
            assert current.info.backend_pid == pid
            with current.cursor(name="reused", withhold=True) as named:
                named.execute("SELECT 2")
                previous.close()
                assert named.fetchone() == (2,)

            current.autocommit = False
            with current.cursor() as active:
                active.execute("SELECT 3")
                for operation in (first.cursor, first.commit, first.rollback):
                    with pytest.raises(psycopg.OperationalError, match="connection is closed"):
                        operation()
                with pytest.raises(psycopg.OperationalError, match="connection is closed"):
                    first.autocommit = True
                with pytest.raises(psycopg.OperationalError, match="connection is closed"):
                    cursor.execute("SELECT 4")
                with pytest.raises(psycopg.OperationalError, match="connection is closed"):
                    with copy:
                        pass
                assert current.in_transaction
                assert active.fetchone() == (3,)
                current.rollback()
        assert pool.get_stats()["active"] == 0
    finally:
        pool.close()


def test_sync_pool_check_after_pg_terminate_backend_and_broken_putconn_discard():
    pool = SyncPgPool(
        alias="w23_check",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=2, max_size=4, timeout=5.0),
    )
    admin = _raw_pg_connect()
    try:
        pool.open()
        c1 = pool.getconn()
        c2 = pool.getconn()
        pid1 = c1.info.backend_pid
        pid2 = c2.info.backend_pid
        assert pid1 != pid2
        pool.putconn(c1)
        pool.putconn(c2)
        assert pool.get_stats()["pool_available"] == 2

        # Kill one idle backend and invoke pool.check().
        admin.execute("SELECT pg_terminate_backend(%s)", (pid1,))
        time.sleep(0.05)

        pool.check()
        stats = pool.get_stats()
        assert stats["discards"] >= 1
        assert stats["pool_size"] == 2
        assert stats["pool_available"] == 2

        # Both idle sessions after check() must be alive and must not include pid1.
        fresh1 = pool.getconn()
        fresh2 = pool.getconn()
        try:
            fresh_pids = {fresh1.info.backend_pid, fresh2.info.backend_pid}
            assert pid1 not in fresh_pids
            assert pid2 in fresh_pids
            for c in (fresh1, fresh2):
                with c.cursor() as cur:
                    cur.execute("SELECT 1")
                    assert cur.fetchone() == (1,)
        finally:
            pool.putconn(fresh1)
            pool.putconn(fresh2)

        # Explicitly broken connection returned via putconn() is discarded rather than recycled.
        discards_before = pool.get_stats()["discards"]
        broken_conn = pool.getconn()
        broken_pid = broken_conn.info.backend_pid
        broken_conn._broken = True
        assert broken_conn.broken is True
        assert broken_conn.info.status == ConnStatus.BAD
        pool.putconn(broken_conn)
        assert pool.get_stats()["discards"] == discards_before + 1
        assert pool.get_stats()["pool_available"] == 1

        # Next two checkouts cannot return the discarded broken_pid.
        n1 = pool.getconn()
        n2 = pool.getconn()
        try:
            assert broken_pid not in {n1.info.backend_pid, n2.info.backend_pid}
        finally:
            pool.putconn(n1)
            pool.putconn(n2)
    finally:
        pool.close()
        admin.close()


@pytest.mark.parametrize(
    "statements",
    [
        ["BEGIN; INSERT INTO borrower VALUES (2)"],
        ["; SELECT $$; COMMIT; $$; /* outer /* x */ */ START TRANSACTION"],
        ["BEGIN; SAVEPOINT s; ROLLBACK TO s"],
        ["BEGIN; COMMIT AND CHAIN"],
        ["SELECT 1; SELECT 2; -- trace\r BEGIN"],
        [r"SELECT E'it\'s'; BEGIN"],
        [
            "CREATE FUNCTION pg_temp.batch_fn() RETURNS int LANGUAGE SQL "
            "BEGIN ATOMIC SELECT 1; SELECT 2; END; BEGIN"
        ],
        ["START TRANSACTION"],
        ["BEGIN", "SAVEPOINT s", "/* trace */ ROLLBACK TO SAVEPOINT s"],
        ["BEGIN", "SAVEPOINT s", "ROLLBACK WORK TO s"],
        ["BEGIN", "COMMIT AND CHAIN"],
        ["BEGIN", "ROLLBACK TRANSACTION AND CHAIN"],
        ["BEGIN", "END WORK AND CHAIN"],
    ],
)
def test_pool_rolls_back_open_sql_transactions_on_return(statements):
    pool = SyncPgPool(
        alias="sql_tx",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        conn = pool.getconn()
        pid = conn.info.backend_pid
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE borrower (n int)")
            for statement in statements:
                cur.execute(statement)
            cur.execute("INSERT INTO borrower VALUES (1)")
            status = conn.info.transaction_status
        pool.putconn(conn)
        with pool.connection() as other:
            assert other.info.backend_pid == pid
            with other.cursor() as cur:
                cur.execute("SELECT n FROM borrower")
                assert cur.fetchall() == []
                assert status == TransactionStatus.INTRANS
                assert other.info.transaction_status == TransactionStatus.IDLE
                cur.execute("START TRANSACTION", ())
                assert other.info.transaction_status == TransactionStatus.INTRANS
                cur.execute("INSERT INTO borrower VALUES (2)")
                cur.execute("END AND NO CHAIN")
                assert other.info.transaction_status == TransactionStatus.IDLE
                cur.execute("BEGIN")
                cur.execute("INSERT INTO borrower VALUES (3)")
                with pytest.raises(psycopg.errors.SyntaxError):
                    cur.execute("COMMIT INVALID")
                assert other.info.transaction_status == TransactionStatus.INERROR
                cur.execute("ABORT")
                assert other.info.transaction_status == TransactionStatus.IDLE
                cur.execute("SELECT n FROM borrower")
                assert cur.fetchall() == [(2,)]
    finally:
        pool.close()


def test_pool_recovers_only_transactions_started_before_batch_failure():
    pool = SyncPgPool(
        alias="batch_tx",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        conn = pool.getconn()
        pid = conn.info.backend_pid
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE batch_tx (n int UNIQUE DEFERRABLE INITIALLY DEFERRED)")
            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("BEGIN; INSERT INTO batch_tx VALUES (1); SELECT 1/0; COMMIT")
            status = conn.info.transaction_status
        pool.putconn(conn)
        with pool.connection() as other, other.cursor() as cur:
            assert other.info.backend_pid == pid
            cur.execute("SELECT n FROM batch_tx")
            assert cur.fetchall() == []
            assert status == TransactionStatus.INERROR
            assert other.info.transaction_status == TransactionStatus.IDLE
            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("SELECT 1/0; BEGIN")
            assert other.info.transaction_status == TransactionStatus.IDLE
            cur.execute("BEGIN")
            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("INSERT INTO batch_tx VALUES (2); COMMIT; SELECT 1/0; BEGIN")
            assert other.info.transaction_status == TransactionStatus.IDLE
            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("BEGIN; INSERT INTO batch_tx VALUES (2); COMMIT AND CHAIN")
            assert other.info.transaction_status == TransactionStatus.IDLE
            cur.execute("BEGIN; SAVEPOINT s", ())
            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("SELECT 1/0")
            cur.execute("ROLLBACK TO s; SELECT 1")
            assert other.info.transaction_status == TransactionStatus.INTRANS
            cur.execute("SELECT 'x; COMMIT'; END")
            assert other.info.transaction_status == TransactionStatus.IDLE
            cur.execute("SELECT n FROM batch_tx")
            assert cur.fetchall() == [(2,)]
    finally:
        pool.close()


@pytest.mark.parametrize("threshold", [0, None])
def test_executemany_rolls_back_partial_work_regardless_of_sql_prefix(threshold):
    pool = SyncPgPool(
        alias="batch_prefix",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=threshold,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE prefix_rows (n int CHECK (n > 0))")
            cur.execute(
                """
                CREATE FUNCTION pg_temp.add_marker(x int) RETURNS int LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO prefix_rows VALUES (x);
                    RETURN x;
                END $$
                """
            )
            for query in (
                "INSERT/*trace*/ INTO prefix_rows VALUES (%s)",
                "/* outer /* trace */ end */ INSERT INTO prefix_rows VALUES (%s)",
                "; INSERT INTO prefix_rows VALUES (%s)",
                "WITH/*tag*/ vals AS (SELECT %s AS n) INSERT INTO prefix_rows SELECT n FROM vals",
                "SELECT pg_temp.add_marker(%s)",
            ):
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.executemany(query, [(1,), (0,)])
                assert conn.autocommit
                assert conn.info.transaction_status == TransactionStatus.IDLE
                cur.execute("SELECT n FROM prefix_rows")
                assert cur.fetchall() == [], query
            with pytest.raises(psycopg.errors.DuplicateTable):
                cur.executemany("CREATE TEMP TABLE batch_ddl (n int)", [(), ()])
            cur.execute("SELECT to_regclass('pg_temp.batch_ddl')")
            assert cur.fetchone() == (None,)
    finally:
        pool.close()


def test_executemany_transaction_controls_keep_the_callers_transaction():
    pool = SyncPgPool(
        alias="batch_controls",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        conn = pool.getconn()
        pid = conn.info.backend_pid
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE batch_controls (n int)")
            cur.executemany("START TRANSACTION", [()])
            assert conn.info.transaction_status == TransactionStatus.INTRANS
            cur.executemany("INSERT INTO batch_controls VALUES (%s)", [(1,), (2,)])
            cur.executemany("ROLLBACK AND CHAIN", [(), ()])
            assert conn.info.transaction_status == TransactionStatus.INTRANS
            cur.execute("INSERT INTO batch_controls VALUES (3)")
        pool.putconn(conn)
        with pool.connection() as other, other.cursor() as cur:
            assert other.info.backend_pid == pid
            cur.execute("SELECT n FROM batch_controls")
            assert cur.fetchall() == []
    finally:
        pool.close()


def test_transaction_status_distinguishes_client_errors_from_server_errors():
    pool = SyncPgPool(
        alias="tx_status",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        with pool.connection() as conn:
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                with pytest.raises(psycopg.DataError):
                    cur.execute("SELECT 'infinity'::date")
                    cur.fetchone()
                assert conn.info.transaction_status == TransactionStatus.INTRANS
                with pytest.raises(psycopg.DataError):
                    cur.executemany("SELECT %s::text", [("abc",), ("a\x00b",)])
                assert conn.info.transaction_status == TransactionStatus.INTRANS
                cur.execute("SELECT 2")
                assert cur.fetchone() == (2,)

                with pytest.raises(psycopg.errors.DivisionByZero):
                    with cur.copy("COPY (SELECT 1 / 0) TO STDOUT") as copy:
                        list(copy)
                assert conn.info.transaction_status == TransactionStatus.INERROR
                conn.rollback()

            with conn.cursor(name="tx_status") as cur:
                cur.execute("SELECT 1 / i FROM generate_series(0, 1) i")
                with pytest.raises(psycopg.errors.DivisionByZero):
                    cur.fetchone()
                assert conn.info.transaction_status == TransactionStatus.INERROR
                conn.rollback()
            assert conn.info.transaction_status == TransactionStatus.IDLE
    finally:
        pool.close()


@pytest.mark.parametrize("finish", [None, "COMMIT", "SELECT 42; COMMIT", "ROLLBACK; SELECT 1/0"])
def test_failed_transaction_end_restores_timezone_for_next_borrower(finish):
    pool = SyncPgPool(
        alias="failed_commit_timezone",
        dsn=_pg_dsn(),
        isolation_level=None,
        prepare_threshold=0,
        config=SyncPoolConfig(min_size=0, max_size=1),
    )
    try:
        conn = pool.getconn()
        pid = conn.info.backend_pid
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
            cur.execute("CREATE TEMP TABLE deferred_rows (n int UNIQUE DEFERRABLE INITIALLY DEFERRED)")
            cur.execute("BEGIN")
            cur.execute("SET LOCAL TIME ZONE 'America/Toronto'")
            assert conn.info.parameter_status("TimeZone") == "America/Toronto"
            cur.execute("INSERT INTO deferred_rows VALUES (1), (1)")
            error = (
                psycopg.errors.DivisionByZero
                if finish == "ROLLBACK; SELECT 1/0"
                else psycopg.errors.UniqueViolation
            )
            with pytest.raises(error):
                if finish is None:
                    conn.commit()
                else:
                    cur.execute(finish)
            assert conn.info.transaction_status == TransactionStatus.IDLE
            reported = conn.info.parameter_status("TimeZone")
        pool.putconn(conn)
        with pool.connection() as other, other.cursor() as cur:
            assert other.info.backend_pid == pid
            cur.execute("SHOW TimeZone")
            assert cur.fetchone() == ("UTC",)
            assert other.info.parameter_status("TimeZone") == reported == "UTC"
            cur.execute("SELECT n FROM deferred_rows")
            assert cur.fetchall() == []
    finally:
        pool.close()


def test_dbapi_connection_info_status_broken_and_transaction_status_transitions():
    alias = f"w23_diag_{uuid.uuid4().hex[:8]}"
    _register_alias(alias, options={"pool": {"min_size": 0, "max_size": 2}})
    admin = _raw_pg_connect()
    try:
        wrapper = connections[alias]
        wrapper.ensure_connection()
        raw_conn = wrapper.connection
        assert isinstance(raw_conn, _RustPgDbapiConnection)
        assert raw_conn._pool is wrapper.pool
        assert raw_conn.broken is False
        assert raw_conn.closed is False
        assert raw_conn.info.status == ConnStatus.OK
        assert raw_conn.info.transaction_status == TransactionStatus.IDLE
        assert raw_conn.info.vendor == "PostgreSQL"
        assert raw_conn.info.encoding == "utf-8"
        assert raw_conn.info.parameter_status("client_encoding") == "UTF8"
        assert raw_conn.info.server_version >= 140000
        pid = raw_conn.info.backend_pid
        assert pid > 0

        # IDLE -> INTRANS -> INERROR -> IDLE via rollback.
        raw_conn.autocommit = False
        with raw_conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
            assert raw_conn.info.transaction_status == TransactionStatus.INTRANS
            assert raw_conn.info.status == ConnStatus.OK

            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("SELECT 1 / 0")
            assert raw_conn.info.transaction_status == TransactionStatus.INERROR
            assert raw_conn.info.status == ConnStatus.OK
            assert raw_conn.broken is False

        raw_conn.rollback()
        assert raw_conn.info.transaction_status == TransactionStatus.IDLE

        # INTRANS -> SAVEPOINT -> INERROR -> ROLLBACK TO SAVEPOINT -> INTRANS -> COMMIT -> IDLE.
        with raw_conn.cursor() as cur:
            cur.execute("SELECT 2")
            assert raw_conn.info.transaction_status == TransactionStatus.INTRANS
            cur.execute("SAVEPOINT sp_w23")
            with pytest.raises(psycopg.errors.DivisionByZero):
                cur.execute("SELECT 1 / 0")
            assert raw_conn.info.transaction_status == TransactionStatus.INERROR
            cur.execute("ROLLBACK TO SAVEPOINT sp_w23")
            assert raw_conn.info.transaction_status == TransactionStatus.INTRANS
        raw_conn.commit()
        assert raw_conn.info.transaction_status == TransactionStatus.IDLE

        # Mid-request pg_terminate_backend transitions status to BAD and broken to True.
        raw_conn.autocommit = True
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        time.sleep(0.05)
        with pytest.raises(OperationalError):
            with wrapper.cursor() as cur:
                cur.execute("SELECT 1")
        assert raw_conn.broken is True
        assert raw_conn.closed is True
        assert raw_conn.info.status == ConnStatus.BAD
        assert raw_conn.info.transaction_status == TransactionStatus.UNKNOWN
        assert wrapper.is_usable() is False

        wrapper.close()

        # Fresh checkout after disconnect is healthy again.
        wrapper.ensure_connection()
        new_raw = wrapper.connection
        assert new_raw.info.status == ConnStatus.OK
        assert new_raw.info.transaction_status == TransactionStatus.IDLE
        assert new_raw.broken is False
        assert new_raw.info.backend_pid != pid
        wrapper.close()
        assert new_raw.info.status == ConnStatus.BAD
        assert new_raw.info.transaction_status == TransactionStatus.UNKNOWN
        assert new_raw.broken is True
    finally:
        _unregister_alias(alias)
        admin.close()


class _ResilientFailoverWrapper(StocheloPgDatabaseWrapper):
    def __init__(self, settings_dict, alias="default"):
        super().__init__(settings_dict, alias=alias)
        self.getconn_count = 0
        self.putconn_count = 0
        self.detected_broken_count = 0
        self.observed_error_counts: list[int] = []

    def get_new_connection(self, conn_params):
        pool = self.pool
        assert pool is not None
        pool.open()
        before_errs = pool.get_stats()["connections_errors"]
        try:
            conn = pool.getconn(timeout=pool.timeout)
        except Exception:
            after_errs = pool.get_stats()["connections_errors"]
            self.observed_error_counts.append(after_errs - before_errs)
            raise
        self.getconn_count += 1
        assert conn._pool is pool
        assert conn.info.status == ConnStatus.OK
        assert not conn.broken
        return conn

    def _close(self):
        conn = self.connection
        if conn is not None:
            if conn.broken or conn.info.status != ConnStatus.OK:
                self.detected_broken_count += 1
            owning_pool = getattr(conn, "_pool", None)
            if owning_pool is not None:
                owning_pool.putconn(conn)
                self.putconn_count += 1
                # Also exercise calling super()._close() to prove no double-release occurs.
                super()._close()
                return
        super()._close()


def test_custom_resilient_failover_database_wrapper_subclass_end_to_end():
    alias = f"w23_resilient_{uuid.uuid4().hex[:8]}"
    bad_alias = f"w23_resilient_bad_{uuid.uuid4().hex[:8]}"
    admin = _raw_pg_connect()
    reset_sync_pool_stats()
    try:
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_failover_item")
        admin.execute(
            """
            CREATE TABLE stochelo_w23_failover_item (
                id serial PRIMARY KEY,
                label varchar(64) NOT NULL,
                counter int NOT NULL DEFAULT 0
            )
            """
        )

        # 1. Verify connections_errors growth detection on an unreachable endpoint.
        bad_cfg = _pg_settings_dict(
            options={"pool": {"min_size": 0, "max_size": 2, "timeout": 1.0}, "connect_timeout": 1},
            port="1",
            name="nonexistent_failover_db",
        )
        bad_wrapper = _ResilientFailoverWrapper(bad_cfg, alias=bad_alias)
        try:
            with pytest.raises(OperationalError):
                bad_wrapper.ensure_connection()
            assert bad_wrapper.observed_error_counts == [1]
            assert bad_wrapper.pool.get_stats()["connections_errors"] == 1
        finally:
            bad_wrapper.close_pool()

        # 2. Healthy primary lifecycle with ORM queries, atomic() rollback, and pg_terminate_backend recovery.
        cfg = _pg_settings_dict(
            options={"pool": {"min_size": 2, "max_size": 4, "timeout": 5.0}},
            conn_health_checks=True,
        )
        wrapper = _ResilientFailoverWrapper(cfg, alias=alias)
        connections.databases[alias] = cfg
        setattr(connections._connections, alias, wrapper)

        item = W23FailoverItem.objects.using(alias).create(label="initial", counter=1)
        assert wrapper.is_usable() is True
        assert wrapper._stochelo_rust_session is wrapper.connection._session
        assert wrapper.connection.info.status == ConnStatus.OK
        assert wrapper.connection.info.transaction_status == TransactionStatus.IDLE
        first_pid = wrapper.connection.info.backend_pid
        wrapper.close()

        assert wrapper._stochelo_rust_session is None
        assert wrapper.connection is None
        assert wrapper.getconn_count == 1
        assert wrapper.putconn_count == 1
        assert wrapper.pool.get_stats()["releases"] == 1
        assert wrapper.pool.get_stats()["pool_available"] == 2

        # Atomic transaction commit + savepoint rollback work through the custom wrapper.
        with transaction.atomic(using=alias):
            W23FailoverItem.objects.using(alias).filter(pk=item.pk).update(counter=10)
            try:
                with transaction.atomic(using=alias):
                    W23FailoverItem.objects.using(alias).create(label="rolled-back", counter=99)
                    raise RuntimeError("abort nested savepoint")
            except RuntimeError:
                pass
        assert W23FailoverItem.objects.using(alias).get(pk=item.pk).counter == 10
        assert W23FailoverItem.objects.using(alias).filter(label="rolled-back").count() == 0

        # Kill active backend mid-request and verify broken detection + clean failover recovery.
        active_pid = wrapper.connection.info.backend_pid
        admin.execute("SELECT pg_terminate_backend(%s)", (active_pid,))
        time.sleep(0.05)

        with pytest.raises(OperationalError):
            list(W23FailoverItem.objects.using(alias).all())

        assert wrapper.connection.broken is True
        assert wrapper.connection.info.status == ConnStatus.BAD
        assert wrapper.is_usable() is False
        discards_before = wrapper.pool.get_stats()["discards"]
        wrapper.close()
        assert wrapper.detected_broken_count == 1
        assert wrapper.pool.get_stats()["discards"] == discards_before + 1
        assert wrapper._stochelo_rust_session is None

        # Next ORM query acquires a healthy connection and succeeds.
        fetched = W23FailoverItem.objects.using(alias).get(pk=item.pk)
        assert fetched.label == "initial"
        assert fetched.counter == 10
        assert wrapper.connection.info.backend_pid != active_pid
        assert wrapper.connection.info.status == ConnStatus.OK
        assert not wrapper.connection.broken
        wrapper.close()
        assert wrapper.pool.get_stats()["active"] == 0
    finally:
        _unregister_alias(alias)
        _unregister_alias(bad_alias)
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_failover_item")
        admin.close()


def test_bulk_create_unnest_parametrized_db_type_and_server_side_binding_regressions():
    alias = f"w23_django_parity_{uuid.uuid4().hex[:8]}"
    _register_alias(alias, options={})
    admin = _raw_pg_connect()
    try:
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_reporter_row")
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_person_row")
        admin.execute(
            """
            CREATE TABLE stochelo_w23_reporter_row (
                id serial PRIMARY KEY,
                first_name varchar(30) NOT NULL DEFAULT '',
                last_name varchar(30) NOT NULL DEFAULT ''
            )
            """
        )
        admin.execute(
            """
            CREATE TABLE stochelo_w23_person_row (
                id serial PRIMARY KEY,
                first_name varchar(20) NOT NULL,
                last_name varchar(20) NOT NULL
            )
            """
        )

        # 1. BulkCreateUnnestTests.test_parametrized_db_type:
        # Exceeding varchar(30) during multi-row bulk_create must raise DataError.
        with pytest.raises(DataError):
            W23ReporterRow.objects.using(alias).bulk_create(
                [
                    W23ReporterRow(),
                    W23ReporterRow(first_name="a" * 31),
                ]
            )
        assert W23ReporterRow.objects.using(alias).count() == 0

        # 2. ServerSideCursorsPostgres.test_server_side_binding:
        p0 = W23PersonRow.objects.using(alias).create(first_name="a", last_name="a")
        p1 = W23PersonRow.objects.using(alias).create(first_name="b", last_name="b")

        conn = connections[alias]

        def perform_iterator_query():
            qs = (
                W23PersonRow.objects.using(alias)
                .order_by(Coalesce("first_name", Value("")))
                .distinct()
                .iterator()
            )
            assert list(qs) == [p0, p1]

        conn.settings_dict["OPTIONS"] = {}
        perform_iterator_query()

        conn.settings_dict["OPTIONS"] = {"server_side_binding": False}
        perform_iterator_query()

        conn.settings_dict["OPTIONS"] = {"server_side_binding": True}
        with pytest.raises(ProgrammingError):
            perform_iterator_query()

        # 3. Connection / Cursor / Pool metadata parity checks used by Django's backends tests.
        conn.settings_dict["OPTIONS"] = {}
        conn.close()
        with conn.cursor() as cur:
            assert cur.closed is False
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
        assert cur.closed is True
        assert conn.connection.isolation_level is None
        assert conn.connection.cursor_factory is DjangoPgCursor
        assert conn.connection.info.encoding == "utf-8"
        conn.close()

        conn.settings_dict["OPTIONS"] = {
            "isolation_level": IsolationLevel.SERIALIZABLE,
            "server_side_binding": True,
        }
        conn.connect()
        assert conn.connection.isolation_level == IsolationLevel.SERIALIZABLE
        assert conn.connection.cursor_factory is ServerBindingCursor
        conn.close()

        # Health-check pool attribute parity (_check is None vs callable).
        conn.settings_dict["OPTIONS"] = {"pool": True}
        conn.settings_dict["CONN_HEALTH_CHECKS"] = False
        assert conn.pool._check is None
        conn.close_pool()

        conn.settings_dict["CONN_HEALTH_CHECKS"] = True
        assert conn.pool._check is SyncPgPool.check_connection
        conn.close_pool()
    finally:
        _unregister_alias(alias)
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_reporter_row")
        admin.execute("DROP TABLE IF EXISTS stochelo_w23_person_row")
        admin.close()


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("pooled", [False, True])
def test_pg_custom_cursor_can_reject_writes(engine, pooled):
    import stochelo

    class RejectUpdate(DjangoPgCursor):
        def execute(self, query, params=None, **kwargs):
            if str(query).startswith("UPDATE"):
                raise ValueError("updates disabled")
            return super().execute(query, params, **kwargs)

    alias = "w23_cursor_factory"
    options = {"cursor_factory": RejectUpdate}
    if pooled:
        pytest.importorskip("psycopg_pool")
        options["pool"] = {"min_size": 0, "max_size": 1, "timeout": 2}
    _register_alias(alias, options=options)
    connections.databases[alias]["ENGINE"] = engine
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(W23FailoverItem)
            assert editor.quote_value("a'b") == "'a''b'"
        with stochelo.patch_django(), stochelo.direct_driver():
            items = W23FailoverItem.objects.using(alias)
            obj = items.create(label="original")
            with pytest.raises(ValueError, match="updates disabled"):
                items.filter(pk=obj.pk).update(label="changed")
            assert conn.is_usable()
            conn.close()
            assert items.get(pk=obj.pk).label == "original"
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(W23FailoverItem)
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
def test_pg_custom_rows_survive_direct_reads_and_async_rollback(engine):
    from asgiref.sync import async_to_sync
    import stochelo

    def uppercase(cursor):
        return lambda row: tuple(value.upper() if isinstance(value, str) else value for value in row)

    alias = "w23_row_factory"
    _register_alias(alias, options={"row_factory": uppercase})
    connections.databases[alias]["ENGINE"] = engine
    conn = connections[alias]
    items = W23FailoverItem.objects.using(alias)

    async def edit():
        assert (await items.aget(pk=1)).label == "ORIGINAL"
        async with stochelo.aatomic(using=alias):
            await items.filter(pk=1).aupdate(label="new")
            assert (await items.aget(pk=1)).label == "NEW"
            raise ValueError("rollback")

    try:
        with conn.schema_editor() as editor:
            editor.create_model(W23FailoverItem)
        items.create(pk=1, label="original")
        with stochelo.patch_django(), stochelo.direct_driver():
            assert items.get(pk=1).label == "ORIGINAL"
            assert list(items.values_list("label", flat=True)) == ["ORIGINAL"]
            assert [obj.label for obj in items.iterator(chunk_size=1)] == ["ORIGINAL"]
            with pytest.raises(ValueError, match="rollback"):
                async_to_sync(edit)()
        assert items.get(pk=1).label == "ORIGINAL"
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(W23FailoverItem)
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("on_connect", [False, True])
def test_pg_direct_reads_notice_psycopg_factory_changes(on_connect):
    from django.db.backends.signals import connection_created
    import stochelo

    alias = "w23_live_factory"
    _register_alias(alias)
    connections.databases[alias]["ENGINE"] = "django.db.backends.postgresql"
    conn = connections[alias]

    def configure(connection, **kwargs):
        if connection.alias == alias:
            connection.connection.row_factory = psycopg.rows.args_row(
                lambda label: (label.upper(),)
            )

    try:
        with conn.schema_editor() as editor:
            editor.create_model(W23FailoverItem)
        items = W23FailoverItem.objects.using(alias)
        items.create(label="first")
        if on_connect:
            conn.close()
            connection_created.connect(configure)
        else:
            configure(conn)
        with stochelo.patch_django(), stochelo.direct_driver():
            assert list(items.values_list("label", flat=True)) == ["FIRST"]
            conn.connection.row_factory = psycopg.rows.tuple_row
            assert list(items.values_list("label", flat=True)) == ["first"]
    finally:
        connection_created.disconnect(configure)
        with conn.schema_editor() as editor:
            editor.delete_model(W23FailoverItem)
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("on_connect", [False, True])
@pytest.mark.parametrize("direct", [False, True])
def test_pg_live_cursor_factory_rejects_update_in_place(on_connect, direct):
    from contextlib import nullcontext

    from django.db.backends.signals import connection_created
    import stochelo

    alias = "w23_live_cursor"
    events = []

    class RejectUpdate(DjangoPgCursor):
        def execute(self, query, params=None, **kwargs):
            if str(query).startswith("UPDATE"):
                events.append(self.connection)
                raise ValueError("rejected update")
            return super().execute(query, params, **kwargs)

    def configure(connection, **kwargs):
        if connection.alias == alias:
            connection.connection.cursor_factory = RejectUpdate

    _register_alias(alias)
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(W23FailoverItem)
        if on_connect:
            conn.close()
            connection_created.connect(configure)
        with (
            stochelo.patch_django() if direct else nullcontext(),
            stochelo.direct_driver() if direct else nullcontext(),
            transaction.atomic(using=alias),
        ):
            raw = conn.connection
            items = W23FailoverItem.objects.using(alias)
            obj = items.create(label="pending")
            if not on_connect:
                configure(conn)
            with transaction.atomic(using=alias):
                with pytest.raises(ValueError, match="rejected update"):
                    items.filter(pk=obj.pk).update(label="bad")
            assert events == [raw]
            assert conn.connection is raw
            assert items.get(pk=obj.pk).label == "pending"
            raw.cursor_factory = DjangoPgCursor
            items.filter(pk=obj.pk).update(label="ok")
            assert events == [raw]
            transaction.set_rollback(True, using=alias)
        assert not W23FailoverItem.objects.using(alias).exists()
    finally:
        connection_created.disconnect(configure)
        with conn.schema_editor() as editor:
            editor.delete_model(W23FailoverItem)
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize(
    "base", [DjangoPgCursor, ServerBindingCursor, psycopg.ClientCursor, psycopg.Cursor]
)
def test_pg_live_cursor_factory_uses_selected_binding(base):
    alias = "w23_live_binding"

    class ReadTwice(base):
        def fetchone(self):
            row = super().fetchone()
            if row and isinstance(row[0], int):
                return (row[0] * 2,)
            return row

    _register_alias(alias)
    conn = connections[alias]
    try:
        conn.ensure_connection()
        raw = conn.connection
        raw.cursor_factory = ReadTwice
        assert raw.cursor_factory is ReadTwice
        with conn.cursor() as cur:
            assert isinstance(cur.cursor, ReadTwice)
            cur.execute("SELECT %s::integer", [4])
            assert cur.fetchone() == (8,)
            if issubclass(base, psycopg.ClientCursor):
                assert cur.mogrify("SELECT %s", ["it's"]) == "SELECT 'it''s'"
                cur.execute("SELECT pg_typeof(%s)::text", ["x"])
                assert cur.fetchone() == ("unknown",)
            else:
                with pytest.raises(ProgrammingError) as exc:
                    cur.execute("SELECT pg_typeof(%s)::text", ["x"])
                assert isinstance(exc.value.__cause__, psycopg.errors.IndeterminateDatatype)
    finally:
        _unregister_alias(alias)
