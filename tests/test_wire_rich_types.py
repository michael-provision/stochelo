import asyncio
import datetime
from decimal import Decimal
import json
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import Avg, Count, Max, Min, Sum, Value
from django.db.models.functions import Coalesce
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init
from django.test import override_settings
from django.utils import timezone
import pytest

import stochelo
from stochelo._native import wire_exec_values_list
from stochelo.schema import JoinEdge, get_native_schema
from stochelo.wire import COERCE_BYTES, COERCE_STR, try_execute_wire_select


class WrtCustomJsonDecoder(json.JSONDecoder):
    def decode(self, s, *args, **kwargs):
        val = super().decode(s, *args, **kwargs)
        if isinstance(val, dict):
            val["_decoded_by_custom"] = True
        return val


class WrtAccount(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)
    opened_on = models.DateField(null=True)
    balance = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    meta = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_account"
        ordering = ["name"]


class WrtLedgerEntry(models.Model):
    account = models.ForeignKey(WrtAccount, on_delete=models.CASCADE, null=True)
    label = models.CharField(max_length=64)
    ext_uuid = models.UUIDField(null=True)
    recorded_at = models.DateTimeField(null=True)
    posted_on = models.DateField(null=True)
    cutoff_time = models.TimeField(null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    rate = models.DecimalField(max_digits=16, decimal_places=6, null=True)
    whole_units = models.DecimalField(max_digits=10, decimal_places=0, null=True)
    payload = models.JSONField(null=True)
    raw_blob = models.BinaryField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_ledger"
        ordering = ["id"]


class WrtCustomJsonRecord(models.Model):
    label = models.CharField(max_length=64)
    custom_payload = models.JSONField(decoder=WrtCustomJsonDecoder, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_custom_json"
        ordering = ["id"]


class WrtCustomInitItem(models.Model):
    note = models.CharField(max_length=64)
    uid = models.UUIDField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.init_called = True

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_custom_init"
        ordering = ["id"]


class WrtCustomFromDbItem(models.Model):
    account = models.ForeignKey(WrtAccount, on_delete=models.CASCADE, null=True)
    note = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)

    @classmethod
    def from_db(cls, db, field_names, values):
        inst = super().from_db(db, field_names, values)
        inst.loaded_from_db_fields = tuple(field_names)
        return inst

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_custom_from_db"
        ordering = ["id"]


class WrtSignalItem(models.Model):
    label = models.CharField(max_length=64)
    uid = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_signal_item"
        ordering = ["id"]


class WrtUtcEvent(models.Model):
    label = models.CharField(max_length=64)
    happened_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_wrt_utc_event"
        ordering = ["id"]


WRT_MODELS = [
    WrtAccount,
    WrtLedgerEntry,
    WrtCustomJsonRecord,
    WrtCustomInitItem,
    WrtCustomFromDbItem,
    WrtSignalItem,
]

WRT_DROP_ORDER = [
    "stochelo_wrt_custom_from_db",
    "stochelo_wrt_custom_init",
    "stochelo_wrt_custom_json",
    "stochelo_wrt_signal_item",
    "stochelo_wrt_ledger",
    "stochelo_wrt_account",
    "stochelo_wrt_utc_event",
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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn._close()
            conn.connection = None
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _seed_wrt_data(alias: str) -> dict:
    a1 = WrtAccount.objects.using(alias).create(
        id=uuid.UUID("aaaaaaaa-1111-2222-3333-444444444444"),
        name="Alpha",
        opened_on=datetime.date(1999, 12, 31),
        balance=Decimal("1000.00"),
        meta={"tier": "gold", "limits": [10, 20]},
    )
    a2 = WrtAccount.objects.using(alias).create(
        id=uuid.UUID("bbbbbbbb-1111-2222-3333-444444444444"),
        name="Beta",
        opened_on=None,
        balance=Decimal("-25.50"),
        meta=None,
    )

    e1 = WrtLedgerEntry.objects.using(alias).create(
        account=a1,
        label="E1",
        ext_uuid=uuid.UUID("11111111-2222-3333-4444-555555555555"),
        recorded_at=datetime.datetime(2026, 5, 1, 14, 30, 45, 123456),
        posted_on=datetime.date(2026, 5, 1),
        cutoff_time=datetime.time(14, 30, 45, 123456),
        amount=Decimal("10.00"),
        rate=Decimal("0.000123"),
        whole_units=Decimal("7"),
        payload={"nested": {"flag": True, "vals": [1, 2.5, None, "ok"]}},
        raw_blob=b"\x00\x01hello\xff",
        active=True,
    )
    e2 = WrtLedgerEntry.objects.using(alias).create(
        account=a2,
        label="E2",
        ext_uuid=uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa"),
        recorded_at=datetime.datetime(1999, 12, 31, 23, 59, 59, 500000),
        posted_on=datetime.date(2000, 2, 29),
        cutoff_time=datetime.time(9, 5, 0),
        amount=Decimal("-42.75"),
        rate=Decimal("123456.789012"),
        whole_units=Decimal("-3"),
        payload="plain_json_string",
        raw_blob=b"",
        active=False,
    )
    e3 = WrtLedgerEntry.objects.using(alias).create(
        account=None,
        label="E3_nulls",
        ext_uuid=None,
        recorded_at=None,
        posted_on=None,
        cutoff_time=None,
        amount=None,
        rate=None,
        whole_units=None,
        payload=None,
        raw_blob=None,
        active=True,
    )
    e4 = WrtLedgerEntry.objects.using(alias).create(
        account=a1,
        label="E4_json_scalar",
        ext_uuid=uuid.UUID("cccccccc-dddd-eeee-ffff-000000000000"),
        recorded_at=datetime.datetime(2026, 1, 2, 0, 0, 0),
        posted_on=datetime.date(2026, 1, 2),
        cutoff_time=datetime.time(0, 0, 0),
        amount=Decimal("0.10"),
        rate=Decimal("0.000000"),
        whole_units=Decimal("0"),
        payload=[1, "two", False, None],
        raw_blob=b"binary-data",
        active=True,
    )

    cj = WrtCustomJsonRecord.objects.using(alias).create(
        label="CJ1",
        custom_payload={"raw": 1},
    )
    ci = WrtCustomInitItem.objects.using(alias).create(
        note="CI1",
        uid=uuid.UUID("12345678-1234-5678-1234-567812345678"),
        amount=Decimal("19.95"),
    )
    cf = WrtCustomFromDbItem.objects.using(alias).create(
        account=a1,
        note="CF1",
        amount=Decimal("88.00"),
    )
    si = WrtSignalItem.objects.using(alias).create(
        label="SI1",
        uid=uuid.UUID("99999999-8888-7777-6666-555555555555"),
    )
    return {
        "accounts": [a1, a2],
        "entries": [e1, e2, e3, e4],
        "custom_json": cj,
        "custom_init": ci,
        "custom_from_db": cf,
        "signal_item": si,
    }


def _make_sqlite_fixture(alias: str, engine: str, db_name: str):
    _register_alias(alias, {"ENGINE": engine, "NAME": db_name})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in WRT_MODELS:
            ed.create_model(mdl)
    seeded = _seed_wrt_data(alias)
    return alias, seeded


def _pg_settings(engine: str) -> dict:
    cfg = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _make_pg_fixture(alias: str, engine: str):
    _register_alias(alias, _pg_settings(engine))
    conn = connections[alias]
    try:
        with conn.cursor() as cur:
            for tbl in WRT_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception:
        _unregister_alias(alias)
        raise
    with conn.schema_editor() as ed:
        for mdl in WRT_MODELS:
            ed.create_model(mdl)
    seeded = _seed_wrt_data(alias)
    return alias, seeded


def _teardown_pg_fixture(alias: str):
    stochelo.close_direct_connections()
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in WRT_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def sqlite_file_db(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_wrt_sq") / "wrt.sqlite3"
    alias, seeded = _make_sqlite_fixture(
        "wrt_sqlite_file", "django.db.backends.sqlite3", str(db_file)
    )
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias, seeded = _make_sqlite_fixture(
        "wrt_sqlite_unified", "stochelo.backends.sqlite3", ":memory:"
    )
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_stock_db():
    try:
        alias, seeded = _make_pg_fixture("wrt_pg_stock", "django.db.backends.postgresql")
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias, seeded
    finally:
        _teardown_pg_fixture(alias)


@pytest.fixture(scope="module")
def pg_unified_db():
    try:
        alias, seeded = _make_pg_fixture("wrt_pg_unified", "stochelo.backends.postgresql")
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias, seeded
    finally:
        _teardown_pg_fixture(alias)


def _snapshot_entry(e: WrtLedgerEntry) -> tuple:
    return (
        e.id,
        e.account_id,
        type(e.account_id).__name__,
        e.label,
        e.ext_uuid,
        type(e.ext_uuid).__name__,
        e.recorded_at,
        type(e.recorded_at).__name__,
        e.posted_on,
        type(e.posted_on).__name__,
        e.cutoff_time,
        type(e.cutoff_time).__name__,
        e.amount,
        str(e.amount) if e.amount is not None else None,
        e.amount.as_tuple() if e.amount is not None else None,
        e.rate,
        str(e.rate) if e.rate is not None else None,
        e.whole_units,
        str(e.whole_units) if e.whole_units is not None else None,
        e.payload,
        type(e.payload).__name__,
        bytes(e.raw_blob) if e.raw_blob is not None else None,
        type(e.raw_blob).__name__,
        e.active,
        type(e.active).__name__,
    )


def _assert_rich_wire_suite(alias: str, seeded: dict) -> None:
    a1 = seeded["accounts"][0]
    u1 = seeded["entries"][0].ext_uuid

    def run_queries():
        all_entries = [_snapshot_entry(e) for e in WrtLedgerEntry.objects.using(alias).order_by("id")]
        by_uuid = [e.label for e in WrtLedgerEntry.objects.using(alias).filter(ext_uuid=u1)]
        by_fk_uuid = [
            e.label for e in WrtLedgerEntry.objects.using(alias).filter(account=a1).order_by("id")
        ]
        by_dt = [
            e.label
            for e in WrtLedgerEntry.objects.using(alias)
            .filter(recorded_at__gte=datetime.datetime(2026, 1, 1, 0, 0, 0))
            .order_by("id")
        ]
        by_date = [
            e.label
            for e in WrtLedgerEntry.objects.using(alias).filter(
                posted_on=datetime.date(2000, 2, 29)
            )
        ]
        by_time = [
            e.label
            for e in WrtLedgerEntry.objects.using(alias)
            .filter(cutoff_time__lte=datetime.time(10, 0, 0))
            .order_by("id")
        ]
        by_dec = [
            e.label
            for e in WrtLedgerEntry.objects.using(alias)
            .filter(amount__gte=Decimal("0.10"))
            .order_by("id")
        ]
        by_dec_in = [
            e.label
            for e in WrtLedgerEntry.objects.using(alias)
            .filter(amount__in=[Decimal("10.00"), Decimal("-42.75")])
            .order_by("id")
        ]

        cnt_dec = WrtLedgerEntry.objects.using(alias).filter(amount__gte=Decimal("0.00")).count()
        cnt_uuid = WrtLedgerEntry.objects.using(alias).filter(account_id=a1.id).count()
        ex_dt = (
            WrtLedgerEntry.objects.using(alias)
            .filter(recorded_at=datetime.datetime(1999, 12, 31, 23, 59, 59, 500000))
            .exists()
        )
        ex_date_false = (
            WrtLedgerEntry.objects.using(alias)
            .filter(posted_on=datetime.date(2030, 1, 1))
            .exists()
        )

        vals = list(
            WrtLedgerEntry.objects.using(alias)
            .order_by("id")
            .values(
                "label",
                "ext_uuid",
                "recorded_at",
                "posted_on",
                "cutoff_time",
                "amount",
                "payload",
                "raw_blob",
                "account__name",
                "account__balance",
            )
        )
        vlist = list(
            WrtLedgerEntry.objects.using(alias)
            .order_by("id")
            .values_list("ext_uuid", "amount", "posted_on", "cutoff_time", "raw_blob")
        )
        flat_uuid = list(
            WrtLedgerEntry.objects.using(alias).order_by("id").values_list("ext_uuid", flat=True)
        )
        flat_json = list(
            WrtLedgerEntry.objects.using(alias).order_by("id").values_list("payload", flat=True)
        )

        agg = WrtLedgerEntry.objects.using(alias).aggregate(
            n=Count("id"),
            sum_amt=Sum("amount"),
            avg_amt=Avg("amount"),
            min_amt=Min("amount"),
            max_amt=Max("amount"),
            min_date=Min("posted_on"),
            max_dt=Max("recorded_at"),
            min_time=Min("cutoff_time"),
        )
        agg_empty = (
            WrtLedgerEntry.objects.using(alias)
            .filter(amount__gt=Decimal("99999.00"))
            .aggregate(
                sum_def=Sum("amount", default=Decimal("0.00")),
                min_date=Min("posted_on"),
                max_dt=Max("recorded_at"),
            )
        )

        sr_rows = [
            (
                e.label,
                e.amount,
                e.account.name if e.account_id is not None else None,
                e.account.balance if e.account_id is not None else None,
                e.account.meta if e.account_id is not None else None,
            )
            for e in WrtLedgerEntry.objects.using(alias)
            .select_related("account")
            .order_by("id")
        ]

        ann_rows = [
            (e.label, e.amount, e.safe_amount)
            for e in WrtLedgerEntry.objects.using(alias)
            .annotate(safe_amount=Coalesce("amount", Value(Decimal("0.00"))))
            .order_by("id")
        ]

        return {
            "all_entries": all_entries,
            "by_uuid": by_uuid,
            "by_fk_uuid": by_fk_uuid,
            "by_dt": by_dt,
            "by_date": by_date,
            "by_time": by_time,
            "by_dec": by_dec,
            "by_dec_in": by_dec_in,
            "cnt_dec": cnt_dec,
            "cnt_uuid": cnt_uuid,
            "ex_dt": ex_dt,
            "ex_date_false": ex_date_false,
            "vals": vals,
            "vlist": vlist,
            "flat_uuid": flat_uuid,
            "flat_json": flat_json,
            "agg": agg,
            "agg_empty": agg_empty,
            "sr_rows": sr_rows,
            "ann_rows": ann_rows,
        }

    stock_out = run_queries()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        wire_out = run_queries()
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert wire_out == stock_out
    assert snap.fallback_executions == 0, snap
    assert wsnap.direct_wire_fallbacks == 0, wsnap
    assert wsnap.direct_wire_executions == 20, wsnap


def test_rich_types_direct_wire_sqlite_file(sqlite_file_db):
    alias, seeded = sqlite_file_db
    _assert_rich_wire_suite(alias, seeded)


def test_rich_types_direct_wire_sqlite_unified(sqlite_unified_db):
    alias, seeded = sqlite_unified_db
    _assert_rich_wire_suite(alias, seeded)


def test_rich_types_direct_wire_pg_stock(pg_stock_db):
    alias, seeded = pg_stock_db
    _assert_rich_wire_suite(alias, seeded)


def test_rich_types_direct_wire_pg_unified(pg_unified_db):
    alias, seeded = pg_unified_db
    _assert_rich_wire_suite(alias, seeded)


@override_settings(USE_TZ=False, TIME_ZONE="UTC")
def test_naive_wire_results_follow_session_timezone(pg_unified_db):
    alias, _ = pg_unified_db
    rows = WrtLedgerEntry.objects.using(alias)
    utc = datetime.datetime(2026, 1, 15, 17)
    with transaction.atomic(using=alias):
        entry = rows.create(label="session-timezone", recorded_at=utc)
        selected = rows.filter(pk=entry.pk)
        with stochelo.patch_django(), stochelo.direct_driver():
            for zone, expected in (
                ("UTC", utc),
                ("America/Toronto", utc.replace(hour=12)),
                ("Asia/Kathmandu", utc.replace(hour=22, minute=45)),
                ("UTC", utc),
            ):
                with connections[alias].cursor() as cursor:
                    cursor.execute("SELECT set_config('TimeZone', %s, true)", [zone])
                assert selected.get().recorded_at == expected
                assert selected.values_list("recorded_at", flat=True).get() == expected
                assert selected.annotate(latest=Max("recorded_at")).get().latest == expected
        transaction.set_rollback(True, using=alias)


@pytest.mark.parametrize("server_binding", [False, True])
def test_array_aggregate_defaults_follow_field_preparation(pg_unified_db, monkeypatch, server_binding):
    from django.contrib.postgres.aggregates import ArrayAgg
    from django.contrib.postgres.fields import ArrayField

    alias, _ = pg_unified_db
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = WrtLedgerEntry.objects.using(alias).filter(label="array-default")
    documents = [{"qty": 1}, ["null", False], "true", None]
    aggregates = {
        "ids": ArrayAgg("pk", default=[1.9, None, -2.9]),
        "amounts": ArrayAgg(
            models.Case(models.When(active=True, then="amount")),
            default=[Decimal("12.345")],
        ),
        "docs": ArrayAgg("payload", default=documents),
    }
    expected = {"ids": [1, None, -2], "amounts": [Decimal("12.35")], "docs": documents}

    async def read():
        async with stochelo.aatomic(using=alias):
            assert await rows.aaggregate(**aggregates) == expected
            assert await rows.none().aaggregate(ids=ArrayAgg("pk", default=(1.9,))) == {"ids": (1.9,)}
            with pytest.raises(ValueError):
                await rows.none().aaggregate(ids=ArrayAgg("pk", default=["invalid"]))
            await rows.acreate(label="array-default")
            grouped = rows.values("label").annotate(
                docs=ArrayAgg("payload", filter=models.Q(pk__lt=0), default=documents)
            )
            assert (await grouped.aget())["docs"] == documents
            incompatible = Value(["x"], output_field=ArrayField(models.TextField()))
            with pytest.raises(django.db.ProgrammingError):
                async with stochelo.aatomic(using=alias):
                    await rows.aaggregate(ids=ArrayAgg("pk", default=incompatible))
            assert (await rows.adelete())[0] == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        assert rows.aggregate(**aggregates) == expected
        asyncio.run(read())


def test_array_aggregate_keeps_transaction_annotations(pg_unified_db):
    from django.contrib.postgres.aggregates import ArrayAgg

    alias, _ = pg_unified_db
    rows = WrtLedgerEntry.objects.using(alias).filter(label="array-annotations")
    selected = models.Case(models.When(active=True, then="payload"))
    data = [{"value": 1}, ["null", True]]

    async def read():
        async with stochelo.aatomic(using=alias):
            for payload in data:
                await rows.acreate(label="array-annotations", payload=payload)
            tagged = rows.annotate(chosen=selected)
            result = await tagged.aaggregate(docs=ArrayAgg("chosen", order_by="pk"))
            assert result == {"docs": data}
            grouped = rows.values("label").annotate(docs=ArrayAgg(selected, order_by="-pk"))
            assert (await grouped.aget())["docs"] == list(reversed(data))
            running = rows.annotate(docs=models.Window(ArrayAgg("payload"), order_by="pk"))
            assert [r.docs async for r in running.order_by("pk")] == [data[:1], data]
            assert (await rows.adelete())[0] == 2

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


@override_settings(USE_TZ=False, TIME_ZONE="UTC")
def test_async_aggregate_follows_transaction_timezone(pg_unified_db):
    from asgiref.sync import async_to_sync

    alias, _ = pg_unified_db
    rows = WrtLedgerEntry.objects.using(alias).filter(label="async-session-timezone")

    async def bounds():
        return await rows.aaggregate(first=Min("recorded_at"), last=Max("recorded_at"))

    with transaction.atomic(using=alias):
        for month, hour in ((1, 17), (7, 16)):
            rows.create(label="async-session-timezone", recorded_at=datetime.datetime(2026, month, 15, hour))
        with connections[alias].cursor() as cursor:
            cursor.execute("SET LOCAL TIME ZONE 'America/Toronto'")
        with stochelo.patch_django(), stochelo.direct_driver():
            assert async_to_sync(bounds)() == {
                "first": datetime.datetime(2026, 1, 15, 12),
                "last": datetime.datetime(2026, 7, 15, 12),
            }
        transaction.set_rollback(True, using=alias)


def test_async_binary_array_aggregation(pg_unified_db):
    from django.contrib.postgres.aggregates import ArrayAgg

    alias, _ = pg_unified_db
    rows = WrtLedgerEntry.objects.using(alias).filter(label="binary-aggregation")
    data = [b"\x00\xff", None, b""]

    async def read():
        async with stochelo.aatomic(using=alias):
            for blob in data:
                await rows.acreate(label="binary-aggregation", raw_blob=blob)
            blobs = ArrayAgg("raw_blob", order_by="pk")
            assert await rows.aaggregate(blobs=blobs) == {"blobs": data}
            grouped = rows.values("label").annotate(blobs=blobs)
            assert (await grouped.aget())["blobs"] == data
            assert (await rows.adelete())[0] == len(data)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def _assert_deferred_fields_on_wire(alias: str) -> None:
    def run_deferred():
        only_objs = list(
            WrtLedgerEntry.objects.using(alias).only("label", "amount").order_by("id")
        )
        only_snap = [
            (o.id, o.label, o.amount, str(o.amount) if o.amount is not None else None, o.get_deferred_fields())
            for o in only_objs
        ]
        # Lazy refresh of deferred rich fields
        refreshed = (only_objs[0].ext_uuid, only_objs[0].payload, only_objs[0].raw_blob)

        defer_objs = list(
            WrtLedgerEntry.objects.using(alias).defer("payload", "raw_blob").order_by("id")
        )
        defer_snap = [
            (o.id, o.label, o.ext_uuid, o.recorded_at, o.get_deferred_fields())
            for o in defer_objs
        ]

        sr_only = list(
            WrtLedgerEntry.objects.using(alias)
            .select_related("account")
            .only("label", "amount", "account__name", "account__balance")
            .order_by("id")
        )
        sr_only_snap = [
            (
                o.id,
                o.label,
                o.amount,
                o.get_deferred_fields(),
                o._state.fields_cache["account"].name
                if o._state.fields_cache.get("account") is not None
                else None,
                o._state.fields_cache["account"].balance
                if o._state.fields_cache.get("account") is not None
                else None,
                o._state.fields_cache["account"].get_deferred_fields()
                if o._state.fields_cache.get("account") is not None
                else None,
            )
            for o in sr_only
        ]

        sr_defer = list(
            WrtLedgerEntry.objects.using(alias)
            .select_related("account")
            .defer("raw_blob", "account__meta")
            .order_by("id")
        )
        sr_defer_snap = [
            (
                o.id,
                o.get_deferred_fields(),
                o._state.fields_cache["account"].get_deferred_fields()
                if o._state.fields_cache.get("account") is not None
                else None,
            )
            for o in sr_defer
        ]

        return only_snap, refreshed, defer_snap, sr_only_snap, sr_defer_snap

    stock_out = run_deferred()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_out = run_deferred()
        wsnap = stochelo.get_wire_telemetry()

    assert wire_out == stock_out
    assert wsnap.direct_wire_fallbacks == 0, wsnap
    assert wsnap.direct_wire_executions >= 4, wsnap


def test_deferred_fields_on_direct_wire_all_backends(
    sqlite_file_db, sqlite_unified_db, pg_stock_db, pg_unified_db
):
    for alias, _ in (sqlite_file_db, sqlite_unified_db, pg_stock_db, pg_unified_db):
        _assert_deferred_fields_on_wire(alias)


def test_sqlite_timezone_for_bound_datetimes_and_returned_columns(monkeypatch):
    import stochelo.wire as wire

    alias = "wrt_sqlite_bound_tz"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    try:
        with override_settings(USE_TZ=True, TIME_ZONE="UTC"), timezone.override("UTC"):
            with connections[alias].schema_editor() as editor:
                editor.create_model(WrtUtcEvent)
            events = WrtUtcEvent.objects.using(alias)
            dt = datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
            row = events.create(label="test", happened_at=dt)
            calls = []
            original = wire._sqlite_tz_is_utc

            def track_timezone(*args, **kwargs):
                calls.append(1)
                return original(*args, **kwargs)

            monkeypatch.setattr(wire, "_sqlite_tz_is_utc", track_timezone)
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_wire_telemetry()
                events = WrtUtcEvent.objects.using(alias)
                assert events.get(pk=row.pk).happened_at == dt
                assert events.filter(pk=row.pk).count() == 1
                assert events.filter(pk=row.pk).exists()
                assert list(events.values_list("happened_at", flat=True)) == [dt]
                assert not calls

                offset = datetime.timezone(datetime.timedelta(hours=-5))
                local = events.filter(happened_at=dt.astimezone(offset))
                assert local.count() == 1
                assert local.exists()
                assert list(local.values_list("label", flat=True)) == ["test"]
                assert calls
                assert stochelo.get_wire_telemetry().direct_wire_executions == 7
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_sqlite_converter_decline_is_local_to_each_read(sqlite_unified_db, monkeypatch):
    import stochelo.wire as wire

    alias, data = sqlite_unified_db
    manager = WrtLedgerEntry.objects.db_manager(alias)
    event, _, blank, _ = data["entries"]
    dt = event.recorded_at.replace(tzinfo=datetime.timezone.utc)
    calls = []
    original = wire._wire_tz_cache_key

    def track_timezone(connection):
        calls.append(connection.alias)
        return original(connection)

    monkeypatch.setattr(wire, "_wire_tz_cache_key", track_timezone)
    with (
        override_settings(USE_TZ=True, TIME_ZONE="UTC"),
        timezone.override("America/Toronto"),
        stochelo.patch_django(),
        stochelo.direct_driver(),
    ):
        events = manager.all()
        stochelo.reset_wire_telemetry()
        assert manager.get(pk=event.pk).recorded_at == dt
        assert events.get(pk=blank.pk).recorded_at is None
        assert events.filter(label=event.label).get(pk=event.pk).recorded_at == dt
        assert events.values_list("recorded_at", flat=True).get(pk=event.pk) == dt
        assert events.values("recorded_at").get(pk=blank.pk) == {"recorded_at": None}
        joined = events.select_related("account").get(pk=event.pk)
        assert joined.recorded_at == dt
        assert joined.account.name == event.account.name
        with pytest.raises(WrtLedgerEntry.DoesNotExist):
            manager.get(pk=-1)
        assert calls == [alias] * 7
        assert list(events.filter(pk__in=[])) == []
        assert list(events.none().values_list("recorded_at")) == []
        snapshot = stochelo.get_wire_telemetry()
        assert snapshot.direct_wire_executions == 0
        assert snapshot.fallback_reasons == {"non_primitive_or_converter": 7}

        with timezone.override("UTC"):
            assert manager.get(pk=event.pk).recorded_at == dt
            assert events.values_list("recorded_at", flat=True).get(pk=blank.pk) is None
            snapshot = stochelo.get_wire_telemetry()
            assert snapshot.direct_wire_executions == 2
            assert snapshot.direct_wire_fallbacks == 7


def test_use_tz_naive_utc_non_utc_fallback_and_cache_invalidation(tmp_path):
    sq_alias = "wrt_tz_sqlite"
    db_file = tmp_path / "wrt_tz.sqlite3"
    _register_alias(
        sq_alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)},
    )
    try:
        conn = connections[sq_alias]
        with conn.schema_editor() as ed:
            ed.create_model(WrtUtcEvent)

        naive_dt = datetime.datetime(2026, 6, 15, 10, 20, 30, 654321)
        WrtUtcEvent.objects.using(sq_alias).create(label="ev1", happened_at=naive_dt)
        WrtUtcEvent.objects.using(sq_alias).create(label="ev2", happened_at=None)

        with stochelo.patch_django(), stochelo.direct_driver():
            # 1. USE_TZ=False: naive datetimes directly on Rust wire
            with override_settings(USE_TZ=False):
                stochelo.reset_wire_telemetry()
                rows_naive = list(WrtUtcEvent.objects.using(sq_alias).order_by("id"))
                wsnap_naive = stochelo.get_wire_telemetry()
                assert rows_naive[0].happened_at == naive_dt
                assert timezone.is_naive(rows_naive[0].happened_at)
                assert rows_naive[1].happened_at is None
                assert wsnap_naive.direct_wire_executions == 1
                assert wsnap_naive.direct_wire_fallbacks == 0

            # 2. Switch to USE_TZ=True + UTC: cache MUST NOT return stale naive coercion
            with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
                with timezone.override("UTC"):
                    stochelo.reset_wire_telemetry()
                    rows_utc = list(WrtUtcEvent.objects.using(sq_alias).order_by("id"))
                    wsnap_utc = stochelo.get_wire_telemetry()
                    assert rows_utc[0].happened_at == naive_dt.replace(
                        tzinfo=datetime.timezone.utc
                    )
                    assert rows_utc[0].happened_at.tzinfo == datetime.timezone.utc
                    assert rows_utc[1].happened_at is None
                    assert wsnap_utc.direct_wire_executions == 1
                    assert wsnap_utc.direct_wire_fallbacks == 0

                # 3. Non-UTC active timezone override MUST fall back cleanly
                with timezone.override("America/New_York"):
                    stochelo.reset_wire_telemetry()
                    rows_ny = list(WrtUtcEvent.objects.using(sq_alias).order_by("id"))
                    wsnap_ny = stochelo.get_wire_telemetry()
                    assert rows_ny[0].happened_at == naive_dt.replace(
                        tzinfo=datetime.timezone.utc
                    )
                    assert wsnap_ny.direct_wire_executions == 0
                    assert wsnap_ny.fallback_reasons.get("non_primitive_or_converter") == 1

                # 4. Returning to UTC immediately resumes direct wire
                with timezone.override("UTC"):
                    stochelo.reset_wire_telemetry()
                    rows_utc2 = list(WrtUtcEvent.objects.using(sq_alias).order_by("id"))
                    wsnap_utc2 = stochelo.get_wire_telemetry()
                    assert rows_utc2[0].happened_at.tzinfo == datetime.timezone.utc
                    assert wsnap_utc2.direct_wire_executions == 1
                    assert wsnap_utc2.direct_wire_fallbacks == 0
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(sq_alias)


@pytest.mark.parametrize(
    "sql",
    ["SET LOCAL TIME\nZONE 'America/Toronto'", "SELECT pg_temp.choose_zone()"],
)
@override_settings(USE_TZ=False, TIME_ZONE="UTC")
def test_bulk_create_uses_server_timezone(pg_unified_db, sql):
    alias, _ = pg_unified_db
    conn = connections[alias]
    value = datetime.datetime(2026, 1, 15, 12)
    rows = WrtLedgerEntry.objects.using(alias)
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        with conn.cursor() as cursor:
            cursor.execute(
                "CREATE FUNCTION pg_temp.choose_zone() RETURNS text LANGUAGE SQL AS "
                "$$ SELECT set_config('TimeZone', 'America/Toronto', true) $$"
            )
            cursor.execute(sql)
        rows.bulk_create(
            [WrtLedgerEntry(label=f"local-{i}", recorded_at=value) for i in range(10)]
        )
        assert rows.filter(label__startswith="local-", recorded_at=value).count() == 10
        assert conn._stochelo_rust_session.tz_is_utc is False
        transaction.set_rollback(True, using=alias)
    assert conn._stochelo_rust_session.tz_is_utc is True


def test_pg_use_tz_utc_and_non_utc_direct_reads():
    pg_alias = "wrt_tz_pg"
    try:
        _register_alias(pg_alias, _pg_settings("stochelo.backends.postgresql"))
        conn = connections[pg_alias]
        try:
            with conn.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_wrt_utc_event" CASCADE')
        except Exception as exc:
            pytest.skip(f"PostgreSQL unavailable: {exc}")
        with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
            with conn.schema_editor() as ed:
                ed.create_model(WrtUtcEvent)
            aware_dt = datetime.datetime(
                2026, 8, 10, 18, 45, 12, 345678, tzinfo=datetime.timezone.utc
            )
            WrtUtcEvent.objects.using(pg_alias).create(label="pg_utc", happened_at=aware_dt)

            with stochelo.patch_django(), stochelo.direct_driver():
                with timezone.override("UTC"):
                    stochelo.reset_wire_telemetry()
                    got = WrtUtcEvent.objects.using(pg_alias).get(happened_at=aware_dt)
                    wsnap = stochelo.get_wire_telemetry()
                    assert got.label == "pg_utc"
                    assert got.happened_at == aware_dt
                    assert got.happened_at.tzinfo == datetime.timezone.utc
                    assert wsnap.direct_wire_executions == 1
                    assert wsnap.direct_wire_fallbacks == 0

                with timezone.override("Asia/Tokyo"):
                    stochelo.reset_wire_telemetry()
                    got_tokyo = WrtUtcEvent.objects.using(pg_alias).get(label="pg_utc")
                    wsnap_tokyo = stochelo.get_wire_telemetry()
                    assert got_tokyo.happened_at == aware_dt
                    assert got_tokyo.happened_at.tzinfo == datetime.timezone.utc
                    assert wsnap_tokyo.direct_wire_executions == 1
                    assert wsnap_tokyo.direct_wire_fallbacks == 0

        with override_settings(USE_TZ=False, TIME_ZONE="America/New_York"):
            conn.close()
            stock_ny = WrtUtcEvent.objects.using(pg_alias).get(label="pg_utc").happened_at
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_wire_telemetry()
                wire_ny = WrtUtcEvent.objects.using(pg_alias).get(label="pg_utc").happened_at
                wsnap_ny = stochelo.get_wire_telemetry()
                assert wire_ny == stock_ny
                assert timezone.is_naive(wire_ny)
                assert wire_ny.hour == 14
                assert wsnap_ny.direct_wire_executions == 1
                assert wsnap_ny.direct_wire_fallbacks == 0
    except Exception as exc:
        if "connection" in str(exc).lower() or "could not connect" in str(exc).lower():
            pytest.skip(f"PostgreSQL unavailable: {exc}")
        raise
    finally:
        try:
            if pg_alias in connections.databases:
                with connections[pg_alias].cursor() as cur:
                    cur.execute('DROP TABLE IF EXISTS "stochelo_wrt_utc_event" CASCADE')
        except Exception:
            pass
        stochelo.close_direct_connections()
        _unregister_alias(pg_alias)


def test_custom_json_decoder_falls_back_cleanly(sqlite_file_db, pg_stock_db):
    for alias, _ in (sqlite_file_db, pg_stock_db):
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            rows = list(WrtCustomJsonRecord.objects.using(alias).order_by("id"))
            wsnap = stochelo.get_wire_telemetry()
            assert rows[0].custom_payload == {"raw": 1, "_decoded_by_custom": True}
            assert wsnap.direct_wire_executions == 0
            assert wsnap.fallback_reasons.get("non_primitive_or_converter") == 1

            # Projecting only the standard CharField column still executes on wire
            stochelo.reset_wire_telemetry()
            labels = list(
                WrtCustomJsonRecord.objects.using(alias).values_list("label", flat=True)
            )
            wsnap2 = stochelo.get_wire_telemetry()
            assert labels == ["CJ1"]
            assert wsnap2.direct_wire_executions == 1
            assert wsnap2.direct_wire_fallbacks == 0


def test_custom_init_from_db_and_signals_on_direct_wire(sqlite_unified_db, pg_unified_db):
    for alias, seeded in (sqlite_unified_db, pg_unified_db):
        conn = connections[alias]
        with stochelo.direct_driver():
            # 1. Custom __init__ model (full row + deferred projection)
            ci_schema = get_native_schema(WrtCustomInitItem)
            assert ci_schema is not None
            qs_ci = WrtCustomInitItem.objects.using(alias).all()
            sql_full = (
                f'SELECT "{ci_schema.table}"."id", "{ci_schema.table}"."note", '
                f'"{ci_schema.table}"."uid", "{ci_schema.table}"."amount" '
                f'FROM "{ci_schema.table}" ORDER BY "{ci_schema.table}"."id" ASC'
            )
            stochelo.reset_wire_telemetry()
            ok, res = try_execute_wire_select(
                qs_ci, conn, ci_schema, ModelIterable, sql_full, (), (), {}, (), []
            )
            assert ok is True and len(res) == 1
            assert res[0].init_called is True
            assert res[0].note == "CI1"
            assert res[0].uid == uuid.UUID("12345678-1234-5678-1234-567812345678")
            assert res[0].amount == Decimal("19.95")
            assert res[0].get_deferred_fields() == set()
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
            assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

            # Deferred only("note") on custom __init__
            qs_ci_only = WrtCustomInitItem.objects.using(alias).only("note")
            qs_ci_only._native_deferred = (frozenset({"note"}), False)
            sql_def = (
                f'SELECT "{ci_schema.table}"."id", "{ci_schema.table}"."note" '
                f'FROM "{ci_schema.table}" ORDER BY "{ci_schema.table}"."id" ASC'
            )
            exec_def = (("col", (None, "id")), ("col", (None, "note")))
            stochelo.reset_wire_telemetry()
            ok_d, res_d = try_execute_wire_select(
                qs_ci_only, conn, ci_schema, ModelIterable, sql_def, (), exec_def, {}, (), []
            )
            assert ok_d is True and len(res_d) == 1
            assert res_d[0].init_called is True
            assert res_d[0].note == "CI1"
            assert res_d[0].get_deferred_fields() == {"uid", "amount"}
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
            assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

            # 2. Custom from_db with select_related
            cf_schema = get_native_schema(WrtCustomFromDbItem)
            acc_schema = get_native_schema(WrtAccount)
            assert cf_schema is not None and acc_schema is not None
            edge = JoinEdge(
                join_key="j_acc",
                parent_join_key=None,
                left_col="account_id",
                target_schema=acc_schema,
                right_col="id",
                nullable=True,
                is_multi_valued=False,
                cache_name="account",
                reverse_cache_name=None,
            )
            exec_sr = tuple(
                [("col", (None, s.column)) for s in cf_schema.concrete_fields]
                + [("col", ("j_acc", s.column)) for s in acc_schema.concrete_fields]
            )
            rel_offsets = [
                ("j_acc", edge, len(cf_schema.concrete_fields), None, acc_schema.concrete_fields)
            ]
            sql_sr = (
                f'SELECT "t0"."id", "t0"."account_id", "t0"."note", "t0"."amount", '
                f'"t1"."id", "t1"."name", "t1"."opened_on", "t1"."balance", "t1"."meta" '
                f'FROM "{cf_schema.table}" AS "t0" '
                f'LEFT OUTER JOIN "{acc_schema.table}" AS "t1" ON ("t0"."account_id" = "t1"."id")'
            )
            qs_cf = WrtCustomFromDbItem.objects.using(alias).select_related("account")
            stochelo.reset_wire_telemetry()
            ok_cf, res_cf = try_execute_wire_select(
                qs_cf,
                conn,
                cf_schema,
                ModelIterable,
                sql_sr,
                (),
                exec_sr,
                {"j_acc": edge},
                (),
                rel_offsets,
            )
            assert ok_cf is True and len(res_cf) == 1
            assert res_cf[0].loaded_from_db_fields == cf_schema.attnames
            assert res_cf[0].amount == Decimal("88.00")
            assert res_cf[0]._state.fields_cache["account"].name == "Alpha"
            assert res_cf[0]._state.fields_cache["account"].balance == Decimal("1000.00")
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
            assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

            # 3. pre_init and post_init signal receivers fire via from_db on direct wire
            sig_schema = get_native_schema(WrtSignalItem)
            assert sig_schema is not None
            events: list[str] = []

            def on_pre_init(sender, args, **kwargs):
                events.append(f"pre:{len(args)}")

            def on_post_init(sender, instance, **kwargs):
                events.append(f"post:{instance.label}")

            pre_init.connect(on_pre_init, sender=WrtSignalItem)
            post_init.connect(on_post_init, sender=WrtSignalItem)
            try:
                qs_sig = WrtSignalItem.objects.using(alias).all()
                sql_sig = (
                    f'SELECT "{sig_schema.table}"."id", "{sig_schema.table}"."label", '
                    f'"{sig_schema.table}"."uid" FROM "{sig_schema.table}"'
                )
                stochelo.reset_wire_telemetry()
                ok_s, res_s = try_execute_wire_select(
                    qs_sig, conn, sig_schema, ModelIterable, sql_sig, (), (), {}, (), []
                )
                assert ok_s is True and len(res_s) == 1
                assert res_s[0].uid == seeded["signal_item"].uid
                assert events == ["pre:3", "post:SI1"]
                assert stochelo.get_wire_telemetry().direct_wire_executions == 1
                assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0
            finally:
                pre_init.disconnect(on_pre_init, sender=WrtSignalItem)
                post_init.disconnect(on_post_init, sender=WrtSignalItem)


def test_unified_wire_writes_with_rich_params(sqlite_unified_db, pg_unified_db):
    for alias, seeded in (sqlite_unified_db, pg_unified_db):
        a1 = seeded["accounts"][0]
        acc_uid = uuid.UUID("eeeeeeee-1111-2222-3333-444444444444")
        new_uid = uuid.UUID("dddddddd-1111-2222-3333-444444444444")
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            created_acc = WrtAccount.objects.using(alias).create(
                id=acc_uid,
                name="WireAcc",
                opened_on=datetime.date(2026, 9, 1),
                balance=Decimal("250.00"),
                meta={"written": True},
            )
            try:
                assert created_acc.pk == acc_uid
                assert stochelo.get_wire_telemetry().direct_wire_executions == 1
                assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0
                updated_acc = (
                    WrtAccount.objects.using(alias)
                    .filter(id=acc_uid)
                    .update(balance=Decimal("300.50"))
                )
                assert updated_acc == 1
                assert stochelo.get_wire_telemetry().direct_wire_executions == 2
                fetched_acc = WrtAccount.objects.using(alias).get(id=acc_uid)
                assert fetched_acc.balance == Decimal("300.50")
                assert fetched_acc.meta == {"written": True}
                wsnap_acc = stochelo.get_wire_telemetry()
                assert wsnap_acc.direct_wire_fallbacks == 0, wsnap_acc
                assert wsnap_acc.direct_wire_executions == 3, wsnap_acc
                deleted_acc, _ = WrtAccount.objects.using(alias).filter(id=acc_uid).delete()
                assert deleted_acc == 1
            finally:
                WrtAccount.objects.using(alias).filter(id=acc_uid).delete()

        # Also test update/get/delete on WrtLedgerEntry with rich params
        created = WrtLedgerEntry.objects.using(alias).create(
            account=a1,
            label="WIRE_CREATED",
            ext_uuid=new_uid,
            recorded_at=datetime.datetime(2026, 9, 1, 8, 0, 0),
            posted_on=datetime.date(2026, 9, 1),
            cutoff_time=datetime.time(8, 0, 0),
            amount=Decimal("55.25"),
            rate=Decimal("1.250000"),
            whole_units=Decimal("12"),
            payload={"written": True},
            raw_blob=b"\xaa\xbb",
            active=True,
        )
        try:
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_wire_telemetry()
                updated = (
                    WrtLedgerEntry.objects.using(alias)
                    .filter(ext_uuid=new_uid)
                    .update(amount=Decimal("77.50"))
                )
                assert updated == 1
                fetched = WrtLedgerEntry.objects.using(alias).get(pk=created.pk)
                assert fetched.amount == Decimal("77.50")
                assert fetched.payload == {"written": True}
                assert fetched.raw_blob == b"\xaa\xbb"
                deleted_cnt, _ = (
                    WrtLedgerEntry.objects.using(alias).filter(ext_uuid=new_uid).delete()
                )
                assert deleted_cnt == 1
                wsnap = stochelo.get_wire_telemetry()
                assert wsnap.direct_wire_fallbacks == 0, wsnap
                assert wsnap.direct_wire_executions == 3, wsnap

                # Verify INSERT ... RETURNING drains to SQLITE_DONE / raises IntegrityError on FK violation
                from django.db import IntegrityError

                unsaved_acc = WrtAccount(
                    id=uuid.UUID("ffffffff-1111-2222-3333-444444444444"),
                    name="Unsaved",
                )
                with pytest.raises(IntegrityError):
                    WrtCustomFromDbItem.objects.using(alias).create(
                        account=unsaved_acc,
                        note="orphan",
                        amount=Decimal("1.00"),
                    )
        finally:
            WrtLedgerEntry.objects.using(alias).filter(pk=created.pk).delete()


def test_binary_wire_param_binding_bytes_bytearray_memoryview(sqlite_file_db, pg_stock_db):
    from stochelo.wire import resolve_pg_dsn

    for alias, _ in (sqlite_file_db, pg_stock_db):
        conn = connections[alias]
        vendor = conn.vendor
        if vendor == "sqlite":
            target = str(conn.settings_dict["NAME"])
        else:
            target, err = resolve_pg_dsn(conn.settings_dict)
            assert err is None and target is not None
        sql = 'SELECT "label", "raw_blob" FROM "stochelo_wrt_ledger" WHERE "raw_blob" = %s'
        coercions = bytes([COERCE_STR, COERCE_BYTES])
        raw = b"\x00\x01hello\xff"
        for param in (raw, bytearray(raw), memoryview(raw)):
            rows = wire_exec_values_list(vendor, target, sql, (param,), coercions, False)
            assert rows == [("E1", raw)]


def test_async_update_uuid_foreign_key(pg_unified_db):
    alias, seeded = pg_unified_db
    first, second = seeded["accounts"]
    entry = seeded["entries"][0]

    class Rollback(Exception):
        pass

    async def update():
        async with stochelo.aatomic(using=alias):
            rows = WrtLedgerEntry.objects.using(alias).filter(pk=entry.pk)
            assert await rows.aupdate(account_id=first) == 1
            assert (await rows.aget()).account_id == first.pk
            assert await rows.aupdate(account=second) == 1
            assert (await rows.aget()).account_id == second.pk
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        asyncio.run(update())
    assert WrtLedgerEntry.objects.using(alias).get(pk=entry.pk).account_id == entry.account_id


def test_async_pg_wire_rich_types_and_resolved_params(pg_unified_db):
    alias, seeded = pg_unified_db
    u1 = seeded["entries"][0].ext_uuid

    async def run_async():
        got = await WrtLedgerEntry.objects.using(alias).aget(ext_uuid=u1)
        cnt = await WrtLedgerEntry.objects.using(alias).filter(
            amount__gte=Decimal("0.10")
        ).acount()
        ex = await WrtLedgerEntry.objects.using(alias).filter(
            posted_on=datetime.date(2000, 2, 29)
        ).aexists()
        listed = await stochelo.alist(
            WrtLedgerEntry.objects.using(alias).order_by("id")
        )
        return got.label, got.amount, got.raw_blob, cnt, ex, [e.ext_uuid for e in listed]

    stock_res = asyncio.run(run_async())

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        wire_res = asyncio.run(run_async())
        asnap = stochelo.get_async_wire_telemetry()

    assert wire_res == stock_res
    assert asnap.async_wire_fallbacks == 0, asnap
    assert asnap.async_wire_executions == 4, asnap
