import asyncio
import datetime
from decimal import Decimal
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pg-prod-hardening",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import ImproperlyConfigured
from django.db import DataError, OperationalError, connections, models, transaction
from django.db.models import Avg, Count, Sum
import pytest

import stochelo
from stochelo._native import (
    RustPgSession,
    async_wire_close_pools,
    async_wire_exec_values_list,
    wire_close_connections,
    wire_exec_values_list,
)
from stochelo.backends.postgresql.base import _normalize_pg_host_and_port
from stochelo.wire import (
    direct_driver,
    resolve_pg_dsn,
    resolve_pg_prepare_threshold,
)


class W15Order(models.Model):
    code = models.CharField(max_length=64, unique=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    qty = models.IntegerField(default=1)
    active = models.BooleanField(default=True)
    tag_uid = models.UUIDField(default=uuid.uuid4)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_order"
        ordering = ["id"]


W15_TABLES = ["stochelo_w15_order", "stochelo_w15_execmany"]
W15_BASE_ALIAS = "w15_pg_base"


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
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _pg_cfg(
    engine: str = "stochelo.backends.postgresql",
    *,
    options: dict | None = None,
    host: str | None = None,
    port: str | None = None,
    conn_max_age: int | None = 0,
    conn_health_checks: bool = False,
) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost") if host is None else host,
        "PORT": os.environ.get("PGPORT", "5432") if port is None else port,
        "CONN_MAX_AGE": conn_max_age,
        "CONN_HEALTH_CHECKS": conn_health_checks,
        "OPTIONS": dict(options) if options is not None else {},
    }


def _drop_tables(alias: str) -> None:
    with connections[alias].cursor() as cur:
        for tbl in W15_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _count_prepared(alias: str) -> int:
    with connections[alias].cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_prepared_statements")
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


@pytest.fixture(scope="module")
def pg_ready():
    stochelo.install()
    _register_alias(W15_BASE_ALIAS, _pg_cfg("stochelo.backends.postgresql"))
    try:
        with connections[W15_BASE_ALIAS].cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
    except Exception as exc:
        _unregister_alias(W15_BASE_ALIAS)
        pytest.skip(f"PostgreSQL not reachable: {exc}")

    _drop_tables(W15_BASE_ALIAS)
    with connections[W15_BASE_ALIAS].schema_editor() as editor:
        editor.create_model(W15Order)
    yield W15_BASE_ALIAS
    _drop_tables(W15_BASE_ALIAS)
    _unregister_alias(W15_BASE_ALIAS)
    wire_close_connections()
    async_wire_close_pools()


def _seed_orders(alias: str) -> None:
    with connections[alias].cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w15_order" RESTART IDENTITY CASCADE')
    base_dt = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    W15Order.objects.using(alias).bulk_create(
        [
            W15Order(
                code="ORD-1",
                amount=Decimal("10.50"),
                qty=2,
                active=True,
                created_at=base_dt,
            ),
            W15Order(
                code="ORD-2",
                amount=Decimal("25.00"),
                qty=5,
                active=True,
                created_at=base_dt + datetime.timedelta(hours=1),
            ),
            W15Order(
                code="ORD-3",
                amount=Decimal("5.25"),
                qty=1,
                active=False,
                created_at=base_dt + datetime.timedelta(hours=2),
            ),
        ]
    )


def test_pgbouncer_prepare_threshold_none_creates_zero_prepared_statements(pg_ready):
    alias = "w15_pg_pgbouncer"
    stock_alias = "w15_pg_stock_pgbouncer"
    _register_alias(
        alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            options={"prepare_threshold": None},
        ),
    )
    _register_alias(
        stock_alias,
        _pg_cfg(
            "django.db.backends.postgresql",
            options={"prepare_threshold": None},
        ),
    )
    try:
        _seed_orders(pg_ready)
        base_dt = datetime.datetime(2026, 6, 2, 8, 30, 0, tzinfo=datetime.timezone.utc)

        with direct_driver():
            # Ensure fresh connection starts with 0 prepared statements
            assert _count_prepared(alias) == 0

            # ORM reads: filter, get, count, exists, aggregate, values, values_list
            active_rows = list(W15Order.objects.using(alias).filter(active=True).order_by("code"))
            assert [r.code for r in active_rows] == ["ORD-1", "ORD-2"]

            one = W15Order.objects.using(alias).get(code="ORD-2")
            assert one.qty == 5
            assert one.amount == Decimal("25.00")

            assert W15Order.objects.using(alias).filter(qty__gte=2).count() == 2
            assert W15Order.objects.using(alias).filter(code="ORD-3").exists() is True
            assert W15Order.objects.using(alias).filter(code="NOPE").exists() is False

            agg = W15Order.objects.using(alias).aggregate(
                total_qty=Sum("qty"),
                total_amt=Sum("amount"),
                avg_qty=Avg("qty"),
                n=Count("id"),
            )
            assert agg["total_qty"] == 8
            assert agg["total_amt"] == Decimal("40.75")
            assert agg["n"] == 3

            vals = list(
                W15Order.objects.using(alias)
                .filter(active=True)
                .order_by("code")
                .values("code", "qty")
            )
            assert vals == [{"code": "ORD-1", "qty": 2}, {"code": "ORD-2", "qty": 5}]

            vlist = list(
                W15Order.objects.using(alias)
                .order_by("code")
                .values_list("code", flat=True)
            )
            assert vlist == ["ORD-1", "ORD-2", "ORD-3"]

            # ORM writes: create, save, update, bulk_create, delete
            created = W15Order.objects.using(alias).create(
                code="ORD-4",
                amount=Decimal("99.95"),
                qty=4,
                active=True,
                created_at=base_dt,
            )
            assert created.pk is not None

            created.qty = 9
            created.save(using=alias)
            assert W15Order.objects.using(alias).get(pk=created.pk).qty == 9

            updated = W15Order.objects.using(alias).filter(code="ORD-4").update(active=False)
            assert updated == 1

            bulk = W15Order.objects.using(alias).bulk_create(
                [
                    W15Order(
                        code="ORD-5",
                        amount=Decimal("12.00"),
                        qty=3,
                        active=True,
                        created_at=base_dt,
                    ),
                    W15Order(
                        code="ORD-6",
                        amount=Decimal("18.00"),
                        qty=6,
                        active=True,
                        created_at=base_dt,
                    ),
                ]
            )
            assert len(bulk) == 2

            deleted_cnt, _ = W15Order.objects.using(alias).filter(
                code__in=["ORD-4", "ORD-5", "ORD-6"]
            ).delete()
            assert deleted_cnt == 3

            # Raw DBAPI cursor execute (parameterized + parameterless) & executemany
            with connections[alias].cursor() as cur:
                cur.execute(
                    'SELECT code, qty FROM "stochelo_w15_order" WHERE qty >= %s ORDER BY code',
                    [2],
                )
                assert cur.fetchall() == [("ORD-1", 2), ("ORD-2", 5)]

                cur.execute('SELECT count(*) FROM "stochelo_w15_order"')
                assert cur.fetchone() == (3,)

                cur.execute('DROP TABLE IF EXISTS "stochelo_w15_execmany"')
                cur.execute('CREATE TABLE "stochelo_w15_execmany" (k TEXT, v INTEGER)')
                cur.executemany(
                    'INSERT INTO "stochelo_w15_execmany" (k, v) VALUES (%s, %s)',
                    [("a", 1), ("b", 2), ("c", 3)],
                )
                cur.execute('SELECT count(*) FROM "stochelo_w15_execmany"')
                assert cur.fetchone() == (3,)

            # Transaction + savepoint path also stays at 0 named prepared statements
            with transaction.atomic(using=alias):
                W15Order.objects.using(alias).filter(code="ORD-1").update(qty=11)
                assert W15Order.objects.using(alias).get(code="ORD-1").qty == 11
                transaction.set_rollback(True, using=alias)

            assert _count_prepared(alias) == 0

            # Async wire pool (alist, acount, aexists) with prepare_threshold=None
            async def _run_async_checks():
                rows = await stochelo.alist(
                    W15Order.objects.using(alias).filter(active=True).order_by("code")
                )
                cnt = await W15Order.objects.using(alias).filter(active=True).acount()
                ex = await W15Order.objects.using(alias).filter(code="ORD-2").aexists()
                return [r.code for r in rows], cnt, ex

            codes, cnt, ex = asyncio.run(_run_async_checks())
            assert codes == ["ORD-1", "ORD-2"]
            assert cnt == 2
            assert ex is True

            # Verify the async pool connection itself has 0 prepared statements
            dsn, err = resolve_pg_dsn(connections[alias].settings_dict)
            assert err is None and dsn is not None
            async_prep = async_wire_exec_values_list(
                dsn,
                "SELECT count(*) FROM pg_prepared_statements",
                (),
                bytes([2]),
                True,
                None,
            )
            assert async_prep == [0]

            # Verify wire_exec (PgConnEntry) with prepare_threshold=None also has 0 prepared statements
            stock_rows = list(
                W15Order.objects.using(stock_alias).filter(active=True).order_by("code")
            )
            assert [r.code for r in stock_rows] == ["ORD-1", "ORD-2"]
            wire_prep = wire_exec_values_list(
                "postgresql",
                dsn,
                "SELECT count(*) FROM pg_prepared_statements",
                (),
                bytes([2]),
                True,
                None,
            )
            assert wire_prep == [0]

            # Final sync check: still strictly 0
            assert _count_prepared(alias) == 0
    finally:
        _unregister_alias(alias)
        _unregister_alias(stock_alias)


@pytest.mark.parametrize(
    "options, threshold",
    [
        ({"server_side_binding": True}, None),
        ({"server_side_binding": True, "prepare_threshold": 0}, 0),
        ({"server_side_binding": True, "prepare_threshold": 3}, 3),
        ({"server_side_binding": False}, 0),
    ],
)
def test_server_binding_respects_django_prepare_default(pg_ready, options, threshold):
    alias = "w15_pg_server_binding"
    _register_alias(alias, _pg_cfg(options=options))
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            for _ in range(8):
                cur.execute(
                    "UPDATE stochelo_w15_order SET code=%s WHERE id=%s", ["warm", -1]
                )
                assert cur.rowcount == 0
            if threshold is None:
                with pytest.raises(DataError):
                    cur.execute(
                        "UPDATE stochelo_w15_order SET code=%s WHERE id=%s", ["x" * 65, -1]
                    )
            for _ in range(5):
                cur.execute("SELECT qty FROM stochelo_w15_order WHERE id=%s", [-1])
                assert cur.fetchone() is None
            cur.execute(
                "SELECT count(*) FROM pg_prepared_statements "
                "WHERE statement LIKE 'SELECT qty FROM stochelo_w15_order%'"
            )
            assert cur.fetchone() == (int(threshold is not None),)
        assert resolve_pg_prepare_threshold(conn.settings_dict) == (threshold, None)
    finally:
        _unregister_alias(alias)


def test_prepare_threshold_positive_transitions_and_discard_all_resets(pg_ready):
    alias = "w15_pg_thresh3"
    _register_alias(
        alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            options={"prepare_threshold": 3},
        ),
    )
    try:
        _seed_orders(pg_ready)
        with direct_driver():
            def _count_target_prepared() -> int:
                # Query via a non-cached simple_query path or fresh SQL text per check
                # so the probe itself never reaches threshold 3
                with connections[alias].cursor() as cur:
                    cur.execute(
                        "SELECT count(*) FROM pg_prepared_statements "
                        "WHERE statement LIKE '%stochelo_w15_order%'"
                    )
                    return int(cur.fetchone()[0])

            # Calls 1, 2, 3 execute unnamed -> 0 named prepared statements
            for call_num in range(1, 4):
                cnt = W15Order.objects.using(alias).filter(active=True).count()
                assert cnt == 2
                assert _count_target_prepared() == 0, f"unexpected prepare on call {call_num}"

            # Call 4 reaches hits == 3 >= threshold 3 -> switches to named prepare
            assert W15Order.objects.using(alias).filter(active=True).count() == 2
            assert _count_target_prepared() >= 1

            # DISCARD ALL clears both server-side and client-side statement caches + hit counts
            with connections[alias].cursor() as cur:
                cur.execute("DISCARD ALL")

            # Use a distinct comment tag so this check query itself stays below threshold
            with connections[alias].cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_prepared_statements /* after_discard */")
                assert cur.fetchone() == (0,)

            # Next 3 calls stay unnamed again, and 4th re-prepares cleanly
            for call_num in range(1, 4):
                assert W15Order.objects.using(alias).filter(active=True).count() == 2
                with connections[alias].cursor() as cur:
                    cur.execute(
                        f"SELECT count(*) FROM pg_prepared_statements "
                        f"WHERE statement LIKE '%stochelo_w15_order%' /* post_{call_num} */"
                    )
                    assert cur.fetchone() == (0,)

            assert W15Order.objects.using(alias).filter(active=True).count() == 2
            with connections[alias].cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM pg_prepared_statements "
                    "WHERE statement LIKE '%stochelo_w15_order%' /* post_4 */"
                )
                assert cur.fetchone()[0] >= 1

            # DEALLOCATE ALL also clears cache safely and subsequent query succeeds
            with connections[alias].cursor() as cur:
                cur.execute("DEALLOCATE ALL")
            assert W15Order.objects.using(alias).filter(active=True).count() == 2
    finally:
        _unregister_alias(alias)


def test_invalid_prepare_threshold_rejected(pg_ready):
    for bad_val in (-1, "3", True):
        alias = f"w15_pg_bad_pt_{type(bad_val).__name__}"
        _register_alias(
            alias,
            _pg_cfg("stochelo.backends.postgresql", options={"prepare_threshold": bad_val}),
        )
        try:
            with pytest.raises(ImproperlyConfigured):
                connections[alias].ensure_connection()
            _, err = resolve_pg_prepare_threshold(connections[alias].settings_dict)
            assert err == "invalid_prepare_threshold"
        finally:
            _unregister_alias(alias)


def test_production_connection_options_and_env_fallbacks(pg_ready, monkeypatch):
    alias = "w15_pg_opts"
    _register_alias(
        alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            options={
                "connect_timeout": 5,
                "application_name": "stochelo_w15_app",
                "options": "-c statement_timeout=15000",
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
                "target_session_attrs": "read-write",
            },
        ),
    )
    try:
        with connections[alias].cursor() as cur:
            cur.execute("SHOW application_name")
            assert cur.fetchone() == ("stochelo_w15_app",)
            cur.execute("SHOW statement_timeout")
            assert cur.fetchone() == ("15s",)

        # Verify resolve_pg_dsn forwards all options including keepalives=0 and env fallbacks
        dsn, err = resolve_pg_dsn(connections[alias].settings_dict)
        assert err is None and dsn is not None
        assert "connect_timeout='5'" in dsn
        assert "application_name='stochelo_w15_app'" in dsn
        assert "options='-c statement_timeout=15000'" in dsn
        assert "keepalives='1'" in dsn
        assert "keepalives_idle='30'" in dsn
        assert "keepalives_interval='10'" in dsn
        assert "keepalives_count='3'" in dsn
        assert "target_session_attrs='read-write'" in dsn
        assert "prepare_threshold" not in dsn

        # Zero keepalives must be preserved (not dropped as falsy)
        zero_ka_cfg = _pg_cfg("stochelo.backends.postgresql", options={"keepalives": 0})
        dsn_zero, err_zero = resolve_pg_dsn(zero_ka_cfg)
        assert err_zero is None and dsn_zero is not None
        assert "keepalives='0'" in dsn_zero

        # PG* env fallbacks
        monkeypatch.setenv("PGSSLMODE", "prefer")
        monkeypatch.setenv("PGAPPNAME", "env_app_name")
        monkeypatch.setenv("PGCONNECT_TIMEOUT", "7")
        env_dsn, env_err = resolve_pg_dsn(_pg_cfg("stochelo.backends.postgresql"))
        assert env_err is None and env_dsn is not None
        assert "sslmode='prefer'" in env_dsn
        assert "application_name='env_app_name'" in env_dsn
        assert "connect_timeout='7'" in env_dsn
    finally:
        _unregister_alias(alias)


def test_unix_domain_socket_connection_and_path_normalization(pg_ready):
    # Pure normalization checks
    assert _normalize_pg_host_and_port("/var/run/postgresql/", "") == (
        "/var/run/postgresql",
        os.environ.get("PGPORT") or "5432",
    )
    assert _normalize_pg_host_and_port("/tmp/.s.PGSQL.5433", "") == ("/tmp", "5433")
    assert _normalize_pg_host_and_port("/cloudsql/proj:region:inst", "5432") == (
        "/cloudsql/proj:region:inst",
        "5432",
    )

    with connections[pg_ready].cursor() as cur:
        cur.execute("SHOW unix_socket_directories")
        raw_dirs = cur.fetchone()[0]
        cur.execute("SHOW port")
        pg_port = str(cur.fetchone()[0])

    socket_dir = None
    for cand in (d.strip() for d in raw_dirs.split(",") if d.strip()):
        sock_file = os.path.join(cand, f".s.PGSQL.{pg_port}")
        if os.path.exists(sock_file):
            socket_dir = cand
            break

    if socket_dir is None:
        pytest.skip(f"No local PostgreSQL Unix socket accessible under {raw_dirs!r}")

    sock_file = os.path.join(socket_dir, f".s.PGSQL.{pg_port}")
    dir_alias = "w15_pg_unix_dir"
    file_alias = "w15_pg_unix_file"
    _register_alias(
        dir_alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            host=socket_dir,
            port=pg_port,
            options={"sslmode": "prefer"},
        ),
    )
    _register_alias(
        file_alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            host=sock_file,
            port="",
            options={"sslmode": "require"},
        ),
    )
    try:
        _seed_orders(pg_ready)
        with direct_driver():
            with connections[dir_alias].cursor() as cur:
                cur.execute("SELECT inet_client_addr()")
                # Unix domain socket connections have NULL inet_client_addr()
                assert cur.fetchone() == (None,)
            assert W15Order.objects.using(dir_alias).count() == 3

            with connections[file_alias].cursor() as cur:
                cur.execute("SELECT inet_client_addr()")
                assert cur.fetchone() == (None,)
            assert W15Order.objects.using(file_alias).filter(active=True).count() == 2

            # Async wire pool also connects over Unix domain socket
            rows = asyncio.run(
                stochelo.alist(W15Order.objects.using(dir_alias).order_by("code"))
            )
            assert [r.code for r in rows] == ["ORD-1", "ORD-2", "ORD-3"]
    finally:
        _unregister_alias(dir_alias)
        _unregister_alias(file_alias)


def test_conn_health_checks_and_is_usable_auto_reconnect(pg_ready):
    alias = "w15_pg_health"
    _register_alias(
        alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            conn_max_age=60,
            conn_health_checks=True,
        ),
    )
    try:
        _seed_orders(pg_ready)
        conn = connections[alias]

        # Closed connection is not usable
        assert conn.is_usable() is False

        with direct_driver():
            assert W15Order.objects.using(alias).count() == 3
            assert conn.is_usable() is True
            assert conn._stochelo_rust_session is not None
            assert conn._stochelo_rust_session.is_usable() is True

            with conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                old_pid = int(cur.fetchone()[0])

            # Terminate the backend from a separate connection
            with connections[pg_ready].cursor() as killer:
                killer.execute("SELECT pg_terminate_backend(%s)", [old_pid])
                assert killer.fetchone() == (True,)

            # is_usable() detects the terminated backend cleanly
            assert conn.is_usable() is False

            # Simulate Django request boundary: marks health_check_done = False
            conn.close_if_unusable_or_obsolete()
            assert conn.health_check_done is False

            # Next ORM query on the direct Rust fast path must health-check, close,
            # reconnect transparently, and return the expected result
            assert W15Order.objects.using(alias).filter(active=True).count() == 2
            assert conn.is_usable() is True

            with conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                new_pid = int(cur.fetchone()[0])
            assert new_pid != old_pid

            # Explicit close renders session unusable
            conn.close()
            assert conn.is_usable() is False

            # Aborted transaction renders session unusable until rolled back
            with transaction.atomic(using=alias):
                with pytest.raises(Exception):
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1 / 0")
                assert conn.is_usable() is False
            assert conn.is_usable() is True
    finally:
        _unregister_alias(alias)


def test_tls_sslmode_validation_and_no_silent_downgrade(pg_ready):
    with connections[pg_ready].cursor() as cur:
        cur.execute("SHOW ssl")
        server_ssl = str(cur.fetchone()[0]).lower()

    # Plaintext-capable modes connect cleanly
    for mode in ("disable", "allow", "prefer"):
        alias = f"w15_pg_ssl_{mode}"
        _register_alias(
            alias,
            _pg_cfg(
                "stochelo.backends.postgresql",
                host="localhost",
                options={"sslmode": mode},
            ),
        )
        try:
            with connections[alias].cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone() == (1,)
        finally:
            _unregister_alias(alias)

    # Invalid sslmode is rejected cleanly
    bad_alias = "w15_pg_ssl_invalid"
    _register_alias(
        bad_alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            host="localhost",
            options={"sslmode": "totally-invalid"},
        ),
    )
    try:
        with pytest.raises(OperationalError, match="invalid sslmode"):
            connections[bad_alias].ensure_connection()
    finally:
        _unregister_alias(bad_alias)

    # Incomplete client cert/key pair rejected cleanly
    half_cert_alias = "w15_pg_ssl_halfcert"
    _register_alias(
        half_cert_alias,
        _pg_cfg(
            "stochelo.backends.postgresql",
            host="localhost",
            options={"sslmode": "require", "sslcert": "/nonexistent/client.pem"},
        ),
    )
    try:
        with pytest.raises(OperationalError, match="sslcert and sslkey"):
            connections[half_cert_alias].ensure_connection()
    finally:
        _unregister_alias(half_cert_alias)

    # Strict TLS modes must NEVER silently downgrade when server has ssl=off
    if server_ssl == "off":
        for strict_mode in ("require", "verify-ca", "verify-full"):
            strict_alias = f"w15_pg_ssl_{strict_mode.replace('-', '_')}"
            _register_alias(
                strict_alias,
                _pg_cfg(
                    "stochelo.backends.postgresql",
                    host="localhost",
                    options={"sslmode": strict_mode},
                ),
            )
            try:
                with pytest.raises(OperationalError):
                    connections[strict_alias].ensure_connection()
            finally:
                _unregister_alias(strict_alias)

    # Direct RustPgSession rejects invalid sslmode as well
    with pytest.raises(Exception, match="invalid sslmode"):
        RustPgSession(
            f"host='localhost' port='5432' dbname='{POSTGRES_TEST_DATABASE}' sslmode='bogus'"
        )
