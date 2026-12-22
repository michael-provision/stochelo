import datetime
from decimal import Decimal
import gc
import os
import weakref

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.apps.registry import Apps
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pr18-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import IntegrityError, connections, models, transaction
from django.db.models import F, FilteredRelation, Q
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.schema import _get_relation_maps, get_native_schema
from stochelo.wire import _get_model_wire_meta_hybrid


class Pr18Account(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_account"
        ordering = ["id"]


class Pr18Batch(models.Model):
    account = models.ForeignKey(
        Pr18Account,
        on_delete=models.CASCADE,
        related_name="batches",
    )
    label = models.CharField(max_length=64)
    is_active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_batch"
        ordering = ["id"]


class Pr18Summary(models.Model):
    batch = models.ForeignKey(
        Pr18Batch,
        on_delete=models.CASCADE,
        related_name="summaries",
    )
    tag = models.CharField(max_length=32)
    received_amount = models.DecimalField(max_digits=40, decimal_places=6, null=True)
    reserve_amount = models.DecimalField(max_digits=50, decimal_places=12, null=True)
    source_ip = models.GenericIPAddressField(null=True)
    elapsed = models.DurationField(null=True)
    included = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_summary"
        ordering = ["id"]


class Pr18Ledger(models.Model):
    account = models.ForeignKey(
        Pr18Account,
        null=True,
        on_delete=models.SET_NULL,
        related_name="ledgers",
    )
    slug = models.CharField(max_length=64, unique=True)
    std_amount = models.DecimalField(max_digits=14, decimal_places=4, null=True)
    amount_40 = models.DecimalField(max_digits=40, decimal_places=6, null=True)
    amount_50 = models.DecimalField(max_digits=50, decimal_places=12, null=True)
    amount_dp35 = models.DecimalField(max_digits=60, decimal_places=35, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_ledger"
        ordering = ["id"]


class Pr18AuditEvent(models.Model):
    account = models.ForeignKey(
        Pr18Account,
        null=True,
        on_delete=models.SET_NULL,
        related_name="audit_events",
    )
    event_code = models.CharField(max_length=64, unique=True)
    client_ip = models.GenericIPAddressField(protocol="both", null=True)
    ipv4_only = models.GenericIPAddressField(protocol="IPv4", null=True)
    ipv6_unpacked = models.GenericIPAddressField(protocol="IPv6", unpack_ipv4=False, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_audit_event"
        ordering = ["id"]


class Pr18Metric(models.Model):
    account = models.ForeignKey(
        Pr18Account,
        null=True,
        on_delete=models.SET_NULL,
        related_name="metrics",
    )
    name = models.CharField(max_length=64, unique=True)
    elapsed = models.DurationField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_metric"
        ordering = ["id"]


class Pr18TxEntry(models.Model):
    key = models.CharField(max_length=64, unique=True)
    val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr18_tx_entry"
        ordering = ["id"]


PR18_MODELS = (
    Pr18Account,
    Pr18Batch,
    Pr18Summary,
    Pr18Ledger,
    Pr18AuditEvent,
    Pr18Metric,
    Pr18TxEntry,
)
PR18_DROP_TABLES = (
    "stochelo_pr18_summary",
    "stochelo_pr18_batch",
    "stochelo_pr18_ledger",
    "stochelo_pr18_audit_event",
    "stochelo_pr18_metric",
    "stochelo_pr18_tx_entry",
    "stochelo_pr18_account",
)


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


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _drop_tables(alias: str, *, is_pg: bool) -> None:
    with connections[alias].cursor() as cur:
        for tbl in PR18_DROP_TABLES:
            if is_pg:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
            else:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}"')


def _create_tables(alias: str) -> None:
    with connections[alias].schema_editor() as editor:
        for model in PR18_MODELS:
            editor.create_model(model)


def _seed_all(alias: str) -> None:
    a1 = Pr18Account.objects.using(alias).create(code="acct-1", name="Alpha")
    a2 = Pr18Account.objects.using(alias).create(code="acct-2", name="Beta")
    a3 = Pr18Account.objects.using(alias).create(code="acct-3", name="Gamma")

    b1 = Pr18Batch.objects.using(alias).create(account=a1, label="b1", is_active=True)
    b2 = Pr18Batch.objects.using(alias).create(account=a2, label="b2", is_active=True)
    Pr18Batch.objects.using(alias).create(account=a3, label="b3-inactive", is_active=False)

    Pr18Summary.objects.using(alias).create(
        batch=b1,
        tag="primary",
        received_amount=Decimal("1234567890123456789012345678901234.123456"),
        reserve_amount=Decimal("98765432109876543210987654321098765432.123456789012"),
        source_ip="192.168.1.10",
        elapsed=datetime.timedelta(days=2, seconds=3661, microseconds=123456),
        included=True,
    )
    Pr18Summary.objects.using(alias).create(
        batch=b1,
        tag="excluded",
        received_amount=Decimal("-99.500000"),
        reserve_amount=Decimal("0.000000000000"),
        source_ip="2001:db8::99",
        elapsed=datetime.timedelta(seconds=5),
        included=False,
    )
    Pr18Summary.objects.using(alias).create(
        batch=b2,
        tag="negative",
        received_amount=Decimal("-0.000001"),
        reserve_amount=Decimal("-42.000000123456"),
        source_ip="::1",
        elapsed=datetime.timedelta(days=-1, seconds=86399, microseconds=999999),
        included=True,
    )

    Pr18Ledger.objects.using(alias).bulk_create(
        [
            Pr18Ledger(
                account=a1,
                slug="big-pos",
                std_amount=Decimal("123.4500"),
                amount_40=Decimal("1234567890123456789012345678901234.123456"),
                amount_50=Decimal("98765432109876543210987654321098765432.123456789012"),
                amount_dp35=Decimal("1234567890123456789012345.12345678901234567890123456789012345"),
            ),
            Pr18Ledger(
                account=a1,
                slug="neg-small",
                std_amount=Decimal("-0.0100"),
                amount_40=Decimal("-42.123456"),
                amount_50=Decimal("-0.000000123456"),
                amount_dp35=Decimal("-0.00000000000000000000000000000000001"),
            ),
            Pr18Ledger(
                account=a2,
                slug="zeros",
                std_amount=Decimal("0.0000"),
                amount_40=Decimal("0.000000"),
                amount_50=Decimal("0.000000000000"),
                amount_dp35=Decimal("0." + "0" * 35),
            ),
            Pr18Ledger(
                account=None,
                slug="nulls",
                std_amount=None,
                amount_40=None,
                amount_50=None,
                amount_dp35=None,
            ),
        ]
    )

    Pr18AuditEvent.objects.using(alias).bulk_create(
        [
            Pr18AuditEvent(
                account=a1,
                event_code="ev-v4",
                client_ip="192.168.1.1",
                ipv4_only="10.0.0.5",
                ipv6_unpacked="::1",
            ),
            Pr18AuditEvent(
                account=a1,
                event_code="ev-v4-zero",
                client_ip="0.0.0.0",
                ipv4_only="127.0.0.1",
                ipv6_unpacked="::",
            ),
            Pr18AuditEvent(
                account=a2,
                event_code="ev-v6-std",
                client_ip="2001:db8::1",
                ipv4_only="255.255.255.255",
                ipv6_unpacked="2001:db8:0:0:1:0:0:1",
            ),
            Pr18AuditEvent(
                account=a2,
                event_code="ev-v6-mapped",
                client_ip="::ffff:192.0.2.128",
                ipv4_only=None,
                ipv6_unpacked="fe80::1ff:fe23:4567:890a",
            ),
            Pr18AuditEvent(
                account=a3,
                event_code="ev-v6-compat",
                client_ip="::192.0.2.128",
                ipv4_only=None,
                ipv6_unpacked="2001:db8:0:0:1::",
            ),
            Pr18AuditEvent(
                account=None,
                event_code="ev-null",
                client_ip=None,
                ipv4_only=None,
                ipv6_unpacked=None,
            ),
        ]
    )

    Pr18Metric.objects.using(alias).bulk_create(
        [
            Pr18Metric(
                account=a1,
                name="pos",
                elapsed=datetime.timedelta(days=2, seconds=3661, microseconds=123456),
            ),
            Pr18Metric(
                account=a1,
                name="neg-multi",
                elapsed=datetime.timedelta(days=-3, seconds=10, microseconds=5),
            ),
            Pr18Metric(
                account=a2,
                name="neg-one-us",
                elapsed=datetime.timedelta(microseconds=-1),
            ),
            Pr18Metric(
                account=a2,
                name="zero",
                elapsed=datetime.timedelta(0),
            ),
            Pr18Metric(
                account=a3,
                name="large",
                elapsed=datetime.timedelta(days=400, seconds=86399, microseconds=999999),
            ),
            Pr18Metric(
                account=None,
                name="null",
                elapsed=None,
            ),
        ]
    )


@pytest.fixture(scope="module")
def sqlite_pair(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("pr18_sqlite") / "pr18.sqlite3")
    stock_alias = "pr18_sqlite_stock"
    unified_alias = "pr18_sqlite_unified"
    _register_alias(
        stock_alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file},
    )
    _register_alias(
        unified_alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file},
    )
    _create_tables(stock_alias)
    _seed_all(stock_alias)
    try:
        yield stock_alias, unified_alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(unified_alias)
        _unregister_alias(stock_alias)


@pytest.fixture(scope="module")
def pg_pair():
    stock_alias = "pr18_pg_stock"
    unified_alias = "pr18_pg_unified"
    _register_alias(stock_alias, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(unified_alias, _pg_cfg("stochelo.backends.postgresql"))
    try:
        connections[stock_alias].ensure_connection()
        connections[unified_alias].ensure_connection()
    except Exception as exc:
        _unregister_alias(unified_alias)
        _unregister_alias(stock_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    _drop_tables(stock_alias, is_pg=True)
    _create_tables(stock_alias)
    _seed_all(stock_alias)
    try:
        yield stock_alias, unified_alias
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_tables(stock_alias, is_pg=True)
        except Exception:
            pass
        _unregister_alias(unified_alias)
        _unregister_alias(stock_alias)


def _assert_high_prec_decimal_wire(stock_alias: str, test_alias: str) -> None:
    stock_models = [
        (r.slug, r.std_amount, r.amount_40, r.amount_50, r.amount_dp35)
        for r in Pr18Ledger.objects.using(stock_alias).order_by("id")
    ]
    stock_values = list(
        Pr18Ledger.objects.using(stock_alias)
        .values("slug", "amount_40", "amount_50", "amount_dp35")
        .order_by("id")
    )
    stock_flat = list(
        Pr18Ledger.objects.using(stock_alias)
        .order_by("id")
        .values_list("amount_40", flat=True)
    )
    stock_sr = [
        (r.slug, r.account.name if r.account else None, r.amount_40, r.amount_50)
        for r in Pr18Ledger.objects.using(stock_alias).select_related("account").order_by("id")
    ]
    stock_fr = list(
        Pr18Account.objects.using(stock_alias)
        .annotate(
            sel=FilteredRelation(
                "batches__summaries",
                condition=Q(batches__is_active=True, batches__summaries__included=True),
            )
        )
        .values("code", "sel__received_amount", "sel__reserve_amount")
        .order_by("id", "sel__id")
    )

    with stochelo.patch_django(), stochelo.direct_driver():
        for label, fn, expected in (
            (
                "models",
                lambda: [
                    (r.slug, r.std_amount, r.amount_40, r.amount_50, r.amount_dp35)
                    for r in Pr18Ledger.objects.using(test_alias).order_by("id")
                ],
                stock_models,
            ),
            (
                "values",
                lambda: list(
                    Pr18Ledger.objects.using(test_alias)
                    .values("slug", "amount_40", "amount_50", "amount_dp35")
                    .order_by("id")
                ),
                stock_values,
            ),
            (
                "values_list_flat",
                lambda: list(
                    Pr18Ledger.objects.using(test_alias)
                    .order_by("id")
                    .values_list("amount_40", flat=True)
                ),
                stock_flat,
            ),
            (
                "select_related",
                lambda: [
                    (r.slug, r.account.name if r.account else None, r.amount_40, r.amount_50)
                    for r in Pr18Ledger.objects.using(test_alias)
                    .select_related("account")
                    .order_by("id")
                ],
                stock_sr,
            ),
            (
                "filtered_relation_values",
                lambda: list(
                    Pr18Account.objects.using(test_alias)
                    .annotate(
                        sel=FilteredRelation(
                            "batches__summaries",
                            condition=Q(batches__is_active=True, batches__summaries__included=True),
                        )
                    )
                    .values("code", "sel__received_amount", "sel__reserve_amount")
                    .order_by("id", "sel__id")
                ),
                stock_fr,
            ),
        ):
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            got = fn()
            snap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
            assert got == expected, (label, test_alias, got, expected)
            assert snap.native_executions == 1 and snap.fallback_executions == 0, (label, snap)
            assert wsnap.direct_wire_executions == 1 and wsnap.direct_wire_fallbacks == 0, (
                label,
                test_alias,
                wsnap,
            )


def _assert_ip_wire(stock_alias: str, test_alias: str) -> None:
    stock_models = [
        (r.event_code, r.client_ip, r.ipv4_only, r.ipv6_unpacked)
        for r in Pr18AuditEvent.objects.using(stock_alias).order_by("id")
    ]
    stock_values = list(
        Pr18AuditEvent.objects.using(stock_alias)
        .values("event_code", "client_ip", "ipv6_unpacked")
        .order_by("id")
    )
    stock_sr = [
        (r.event_code, r.account.code if r.account else None, r.client_ip)
        for r in Pr18AuditEvent.objects.using(stock_alias).select_related("account").order_by("id")
    ]
    stock_filter_v4 = list(
        Pr18AuditEvent.objects.using(stock_alias)
        .filter(client_ip="192.168.1.1")
        .values_list("event_code", "client_ip")
    )
    stock_filter_v6 = list(
        Pr18AuditEvent.objects.using(stock_alias)
        .filter(client_ip="2001:db8::1")
        .values_list("event_code", "client_ip")
    )
    stock_fr = list(
        Pr18Account.objects.using(stock_alias)
        .annotate(
            sel=FilteredRelation(
                "batches__summaries",
                condition=Q(batches__is_active=True, batches__summaries__included=True),
            )
        )
        .values("code", "sel__source_ip")
        .order_by("id", "sel__id")
    )

    with stochelo.patch_django(), stochelo.direct_driver():
        for label, fn, expected in (
            (
                "ip_models",
                lambda: [
                    (r.event_code, r.client_ip, r.ipv4_only, r.ipv6_unpacked)
                    for r in Pr18AuditEvent.objects.using(test_alias).order_by("id")
                ],
                stock_models,
            ),
            (
                "ip_values",
                lambda: list(
                    Pr18AuditEvent.objects.using(test_alias)
                    .values("event_code", "client_ip", "ipv6_unpacked")
                    .order_by("id")
                ),
                stock_values,
            ),
            (
                "ip_select_related",
                lambda: [
                    (r.event_code, r.account.code if r.account else None, r.client_ip)
                    for r in Pr18AuditEvent.objects.using(test_alias)
                    .select_related("account")
                    .order_by("id")
                ],
                stock_sr,
            ),
            (
                "ip_filter_v4",
                lambda: list(
                    Pr18AuditEvent.objects.using(test_alias)
                    .filter(client_ip="192.168.1.1")
                    .values_list("event_code", "client_ip")
                ),
                stock_filter_v4,
            ),
            (
                "ip_filter_v6",
                lambda: list(
                    Pr18AuditEvent.objects.using(test_alias)
                    .filter(client_ip="2001:db8::1")
                    .values_list("event_code", "client_ip")
                ),
                stock_filter_v6,
            ),
            (
                "ip_filtered_relation",
                lambda: list(
                    Pr18Account.objects.using(test_alias)
                    .annotate(
                        sel=FilteredRelation(
                            "batches__summaries",
                            condition=Q(batches__is_active=True, batches__summaries__included=True),
                        )
                    )
                    .values("code", "sel__source_ip")
                    .order_by("id", "sel__id")
                ),
                stock_fr,
            ),
        ):
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            got = fn()
            snap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
            assert got == expected, (label, test_alias, got, expected)
            assert snap.native_executions == 1 and snap.fallback_executions == 0, (label, snap)
            assert wsnap.direct_wire_executions == 1 and wsnap.direct_wire_fallbacks == 0, (
                label,
                test_alias,
                wsnap,
            )


def _assert_duration_wire(stock_alias: str, test_alias: str) -> None:
    stock_models = [
        (r.name, r.elapsed)
        for r in Pr18Metric.objects.using(stock_alias).order_by("id")
    ]
    stock_values = list(
        Pr18Metric.objects.using(stock_alias)
        .values("name", "elapsed")
        .order_by("id")
    )
    stock_flat = list(
        Pr18Metric.objects.using(stock_alias)
        .order_by("id")
        .values_list("elapsed", flat=True)
    )
    stock_sr = [
        (r.name, r.account.code if r.account else None, r.elapsed)
        for r in Pr18Metric.objects.using(stock_alias).select_related("account").order_by("id")
    ]
    stock_filter = list(
        Pr18Metric.objects.using(stock_alias)
        .filter(elapsed__gte=datetime.timedelta(0))
        .order_by("id")
        .values_list("name", "elapsed")
    )
    stock_f_copy = list(
        Pr18Metric.objects.using(stock_alias)
        .annotate(dur_copy=F("elapsed"))
        .order_by("id")
        .values("name", "dur_copy")
    )
    stock_fr = list(
        Pr18Account.objects.using(stock_alias)
        .annotate(
            sel=FilteredRelation(
                "batches__summaries",
                condition=Q(batches__is_active=True, batches__summaries__included=True),
            )
        )
        .values("code", "sel__elapsed")
        .order_by("id", "sel__id")
    )

    with stochelo.patch_django(), stochelo.direct_driver():
        for label, fn, expected in (
            (
                "dur_models",
                lambda: [
                    (r.name, r.elapsed)
                    for r in Pr18Metric.objects.using(test_alias).order_by("id")
                ],
                stock_models,
            ),
            (
                "dur_values",
                lambda: list(
                    Pr18Metric.objects.using(test_alias)
                    .values("name", "elapsed")
                    .order_by("id")
                ),
                stock_values,
            ),
            (
                "dur_flat",
                lambda: list(
                    Pr18Metric.objects.using(test_alias)
                    .order_by("id")
                    .values_list("elapsed", flat=True)
                ),
                stock_flat,
            ),
            (
                "dur_select_related",
                lambda: [
                    (r.name, r.account.code if r.account else None, r.elapsed)
                    for r in Pr18Metric.objects.using(test_alias)
                    .select_related("account")
                    .order_by("id")
                ],
                stock_sr,
            ),
            (
                "dur_filter_gte",
                lambda: list(
                    Pr18Metric.objects.using(test_alias)
                    .filter(elapsed__gte=datetime.timedelta(0))
                    .order_by("id")
                    .values_list("name", "elapsed")
                ),
                stock_filter,
            ),
            (
                "dur_f_copy",
                lambda: list(
                    Pr18Metric.objects.using(test_alias)
                    .annotate(dur_copy=F("elapsed"))
                    .order_by("id")
                    .values("name", "dur_copy")
                ),
                stock_f_copy,
            ),
            (
                "dur_filtered_relation",
                lambda: list(
                    Pr18Account.objects.using(test_alias)
                    .annotate(
                        sel=FilteredRelation(
                            "batches__summaries",
                            condition=Q(batches__is_active=True, batches__summaries__included=True),
                        )
                    )
                    .values("code", "sel__elapsed")
                    .order_by("id", "sel__id")
                ),
                stock_fr,
            ),
        ):
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            got = fn()
            snap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
            assert got == expected, (label, test_alias, got, expected)
            assert snap.native_executions == 1 and snap.fallback_executions == 0, (label, snap)
            assert wsnap.direct_wire_executions == 1 and wsnap.direct_wire_fallbacks == 0, (
                label,
                test_alias,
                wsnap,
            )


def test_sqlite_stock_and_unified_high_prec_decimal_ip_duration_direct_wire(sqlite_pair):
    stock_alias, unified_alias = sqlite_pair
    for alias in (stock_alias, unified_alias):
        _assert_high_prec_decimal_wire(stock_alias, alias)
        _assert_ip_wire(stock_alias, alias)
        _assert_duration_wire(stock_alias, alias)


def test_postgres_stock_and_unified_high_prec_decimal_ip_duration_direct_wire(pg_pair):
    stock_alias, unified_alias = pg_pair
    for alias in (stock_alias, unified_alias):
        _assert_high_prec_decimal_wire(stock_alias, alias)
        _assert_ip_wire(stock_alias, alias)
        _assert_duration_wire(stock_alias, alias)


def test_postgres_unified_dbapi_inet_cidr_and_interval_parity(pg_pair):
    stock_alias, unified_alias = pg_pair
    ip_cases = [
        "0.0.0.0",
        "192.168.1.1",
        "192.168.1.0/24",
        "::",
        "::1",
        "2001:db8::1",
        "2001:db8:0:0:1:0:0:1",
        "::ffff:192.0.2.128",
        "::192.0.2.128",
        "2001:db8::/32",
    ]
    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        for ip in ip_cases:
            sc.execute("SELECT %s::inet", (ip,))
            uc.execute("SELECT %s::inet", (ip,))
            assert uc.fetchone() == sc.fetchone(), ip
        for cidr in ("192.168.1.1/32", "192.168.1.0/24", "::1/128", "2001:db8::/32"):
            sc.execute("SELECT %s::cidr", (cidr,))
            uc.execute("SELECT %s::cidr", (cidr,))
            assert uc.fetchone() == sc.fetchone(), cidr
        for iv in (
            "0 seconds",
            "1 microsecond",
            "-1 microsecond",
            "2 days 01:01:01.123456",
            "-3 days 00:00:10.000005",
            "1 month",
            "1 year",
            "-1 month",
        ):
            sc.execute("SELECT CAST(%s AS text)::interval", (iv,))
            uc.execute("SELECT CAST(%s AS text)::interval", (iv,))
            assert uc.fetchone() == sc.fetchone(), iv
        for td in (
            datetime.timedelta(0),
            datetime.timedelta(microseconds=-1),
            datetime.timedelta(days=2, seconds=3661, microseconds=123456),
            datetime.timedelta(days=-3, seconds=10, microseconds=5),
        ):
            sc.execute("SELECT %s::interval", (td,))
            uc.execute("SELECT %s::interval", (td,))
            assert uc.fetchone() == sc.fetchone(), td


def _assert_atomic_savepoint_and_error_recovery(alias: str) -> None:
    Pr18TxEntry.objects.using(alias).all().delete()
    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Nested savepoint rollback preserves outer writes and discards inner writes
        stochelo.reset_wire_telemetry()
        with transaction.atomic(using=alias):
            Pr18TxEntry.objects.using(alias).create(key="outer-1", val=10)
            assert Pr18TxEntry.objects.using(alias).get(key="outer-1").val == 10
            try:
                with transaction.atomic(using=alias):
                    Pr18TxEntry.objects.using(alias).create(key="inner-rolled-back", val=20)
                    assert Pr18TxEntry.objects.using(alias).count() == 2
                    raise RuntimeError("abort inner savepoint")
            except RuntimeError:
                pass
            assert list(
                Pr18TxEntry.objects.using(alias).order_by("key").values_list("key", "val")
            ) == [("outer-1", 10)]
            with transaction.atomic(using=alias):
                Pr18TxEntry.objects.using(alias).create(key="inner-committed", val=30)
            assert list(
                Pr18TxEntry.objects.using(alias).order_by("key").values_list("key", "val")
            ) == [("inner-committed", 30), ("outer-1", 10)]
        wsnap = stochelo.get_wire_telemetry()
        assert wsnap.direct_wire_executions >= 5
        assert wsnap.direct_wire_fallbacks == 0
        assert list(
            Pr18TxEntry.objects.using(alias).order_by("key").values_list("key", "val")
        ) == [("inner-committed", 30), ("outer-1", 10)]

        # 2. First statement inside atomic fails (unique violation): tests pipelined BEGIN error path!
        with pytest.raises(IntegrityError):
            with transaction.atomic(using=alias):
                Pr18TxEntry.objects.using(alias).create(key="outer-1", val=999)

        # Connection must be clean and usable immediately after failed atomic block
        with transaction.atomic(using=alias):
            Pr18TxEntry.objects.using(alias).create(key="after-err", val=40)
        assert Pr18TxEntry.objects.using(alias).get(key="after-err").val == 40

        # 3. Outer rollback reverts everything including committed inner savepoints
        try:
            with transaction.atomic(using=alias):
                Pr18TxEntry.objects.using(alias).create(key="will-revert-outer", val=50)
                with transaction.atomic(using=alias):
                    Pr18TxEntry.objects.using(alias).create(key="will-revert-inner", val=60)
                raise ValueError("abort outer tx")
        except ValueError:
            pass
        assert list(
            Pr18TxEntry.objects.using(alias).order_by("key").values_list("key", "val")
        ) == [("after-err", 40), ("inner-committed", 30), ("outer-1", 10)]

        # 4. Write rich types (high-prec decimal, IP, duration) inside atomic on unified backend
        with transaction.atomic(using=alias):
            ev = Pr18AuditEvent.objects.using(alias).create(
                event_code="ev-tx-write",
                client_ip="2001:db8::42",
                ipv4_only="10.20.30.40",
                ipv6_unpacked="::1",
            )
            met = Pr18Metric.objects.using(alias).create(
                name="dur-tx-write",
                elapsed=datetime.timedelta(days=-2, seconds=3600, microseconds=500),
            )
            assert Pr18AuditEvent.objects.using(alias).get(pk=ev.pk).client_ip == "2001:db8::42"
            assert Pr18Metric.objects.using(alias).get(pk=met.pk).elapsed == datetime.timedelta(
                days=-2, seconds=3600, microseconds=500
            )
            Pr18AuditEvent.objects.using(alias).filter(pk=ev.pk).delete()
            Pr18Metric.objects.using(alias).filter(pk=met.pk).delete()

    # 5. Query logging must still record control SQL (BEGIN / SAVEPOINT / RELEASE)
    with CaptureQueriesContext(connections[alias]) as ctx:
        with transaction.atomic(using=alias):
            with transaction.atomic(using=alias):
                Pr18TxEntry.objects.using(alias).filter(key="outer-1").update(val=11)
    logged_sql = " ".join(q["sql"].upper() for q in ctx.captured_queries)
    assert "SAVEPOINT" in logged_sql
    assert "RELEASE SAVEPOINT" in logged_sql

    Pr18TxEntry.objects.using(alias).all().delete()


def test_unified_sqlite_atomic_savepoints_and_ddl_cache_flush(sqlite_pair):
    _, unified_alias = sqlite_pair
    _assert_atomic_savepoint_and_error_recovery(unified_alias)

    # Also verify DDL flushes SQLite statement cache cleanly
    conn = connections[unified_alias]
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE pr18_ddl_tmp (id INTEGER PRIMARY KEY, a TEXT)")
        cur.execute("INSERT INTO pr18_ddl_tmp VALUES (1, 'x')")
        cur.execute("SELECT a FROM pr18_ddl_tmp WHERE id = %s", (1,))
        assert cur.fetchone() == ("x",)
        cur.execute("ALTER TABLE pr18_ddl_tmp ADD COLUMN b INTEGER DEFAULT 7")
        cur.execute("SELECT a, b FROM pr18_ddl_tmp WHERE id = %s", (1,))
        assert cur.fetchone() == ("x", 7)
        cur.execute("DROP TABLE pr18_ddl_tmp")


def test_unified_postgres_atomic_savepoints_pipelined_begin_and_error_recovery(pg_pair):
    _, unified_alias = pg_pair
    _assert_atomic_savepoint_and_error_recovery(unified_alias)


def test_schema_cache_gc_collects_temporary_dynamic_models():
    """Verify per-model class-local schema and relation caches hold zero module-global
    references so dynamic / migration models are fully garbage-collected."""
    alias = "pr18_gc_mem"
    _register_alias(
        alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"},
    )
    try:
        iso_apps = Apps([])

        class TempGroup(models.Model):
            name = models.CharField(max_length=32)

            class Meta:
                app_label = "pr18_gc_app"
                apps = iso_apps
                ordering = ["name"]

        class TempRecord(models.Model):
            group = models.ForeignKey(TempGroup, on_delete=models.CASCADE, related_name="records")
            amount = models.DecimalField(max_digits=40, decimal_places=6, null=True)
            ip = models.GenericIPAddressField(null=True)
            dur = models.DurationField(null=True)

            class Meta:
                app_label = "pr18_gc_app"
                apps = iso_apps
                ordering = ["group__name", "id"]

        class TempRecordProxy(TempRecord):
            class Meta:
                app_label = "pr18_gc_app"
                apps = iso_apps
                proxy = True

        # Populate schema cache, relation map cache, and hybrid wire meta cache
        g_schema = get_native_schema(TempGroup)
        r_schema = get_native_schema(TempRecord)
        p_schema = get_native_schema(TempRecordProxy)
        assert g_schema is not None and r_schema is not None and p_schema is not None
        assert r_schema is not p_schema
        assert r_schema.model is TempRecord
        assert p_schema.model is TempRecordProxy
        _get_relation_maps(g_schema)
        _get_relation_maps(r_schema)
        _get_model_wire_meta_hybrid(r_schema, connections[alias])

        with connections[alias].schema_editor() as ed:
            ed.create_model(TempGroup)
            ed.create_model(TempRecord)

        with stochelo.patch_django(), stochelo.direct_driver():
            g = TempGroup.objects.using(alias).create(name="g1")
            TempRecord.objects.using(alias).create(
                group=g,
                amount=Decimal("12345.678901"),
                ip="127.0.0.1",
                dur=datetime.timedelta(seconds=9),
            )
            rows = list(TempRecord.objects.using(alias).select_related("group").all())
            assert len(rows) == 1
            assert rows[0].ip == "127.0.0.1"
            assert rows[0].dur == datetime.timedelta(seconds=9)

        group_ref = weakref.ref(TempGroup)
        record_ref = weakref.ref(TempRecord)
        proxy_ref = weakref.ref(TempRecordProxy)

        del g, rows, g_schema, r_schema, p_schema
        del TempRecordProxy, TempRecord, TempGroup
        iso_apps.all_models.clear()
        iso_apps.clear_cache()
        del iso_apps

        for _ in range(3):
            gc.collect()

        assert group_ref() is None, "TempGroup leaked and was not garbage-collected"
        assert record_ref() is None, "TempRecord leaked and was not garbage-collected"
        assert proxy_ref() is None, "TempRecordProxy leaked and was not garbage-collected"
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
