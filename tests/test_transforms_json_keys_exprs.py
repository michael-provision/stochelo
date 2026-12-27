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
        SECRET_KEY="stochelo-tjk-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import DatabaseError, connections, models, transaction
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    DateField,
    DateTimeField,
    DecimalField,
    Exists,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    TextField,
    TimeField,
    UUIDField,
    Value,
    When,
)
from django.db.models.functions import (
    Abs,
    Cast,
    Chr,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractIsoWeekDay,
    ExtractIsoYear,
    ExtractMinute,
    ExtractMonth,
    ExtractQuarter,
    ExtractSecond,
    ExtractWeek,
    ExtractWeekDay,
    ExtractYear,
    LTrim,
    Length,
    Lower,
    Mod,
    Now,
    Power,
    RTrim,
    Repeat,
    Reverse,
    StrIndex,
    Trim,
    Trunc,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncQuarter,
    TruncSecond,
    TruncTime,
    TruncWeek,
    TruncYear,
    Upper,
)
from django.test import override_settings
from django.test.utils import register_lookup
from django.utils import timezone
import pytest

import stochelo


class TjkStatus(models.TextChoices):
    OPEN = "open", "Open"
    CLOSED = "closed", "Closed"


class TjkPriority(models.IntegerChoices):
    LOW = 1, "Low"
    HIGH = 5, "High"


class TjkCategory(models.Model):
    slug = models.CharField(max_length=64)
    launched_on = models.DateField(null=True)
    created_at = models.DateTimeField(null=True)
    meta = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_tjk_category"
        ordering = ["id"]


class TjkRecord(models.Model):
    category = models.ForeignKey(
        TjkCategory,
        null=True,
        on_delete=models.SET_NULL,
        related_name="records",
    )
    title = models.CharField(max_length=128, null=True)
    note = models.CharField(max_length=128, null=True)
    status = models.CharField(max_length=16, choices=TjkStatus.choices, default=TjkStatus.OPEN)
    priority = models.IntegerField(choices=TjkPriority.choices, default=TjkPriority.LOW)
    qty = models.IntegerField(null=True)
    divisor = models.IntegerField(null=True)
    delta = models.IntegerField(null=True)
    code_pt = models.IntegerField(null=True)
    ratio = models.FloatField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    target_year = models.IntegerField(null=True)
    event_date = models.DateField(null=True)
    event_time = models.TimeField(null=True)
    event_dt = models.DateTimeField(null=True)
    other_dt = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(null=True)
    payload = models.JSONField(null=True)
    ext_id = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_tjk_record"
        ordering = ["id"]


class TjkNaiveEvent(models.Model):
    label = models.CharField(max_length=64)
    occurred_at = models.DateTimeField(null=True)
    occurred_date = models.DateField(null=True)
    occurred_time = models.TimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_tjk_naive_event"
        ordering = ["id"]


TJK_MODELS = (TjkCategory, TjkRecord, TjkNaiveEvent)
TJK_DROP_TABLES = (
    "stochelo_tjk_record",
    "stochelo_tjk_category",
    "stochelo_tjk_naive_event",
)

U_ONE = uuid.UUID("11111111-2222-4333-8444-555555555555")
U_TWO = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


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


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in TJK_MODELS:
            ed.create_model(mdl)


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime.datetime:
    return datetime.datetime(y, m, d, hh, mm, ss, tzinfo=datetime.timezone.utc)


def _seed_tjk_data(alias: str) -> None:
    cat_a = TjkCategory.objects.using(alias).create(
        slug="alpha",
        launched_on=datetime.date(2023, 5, 10),
        created_at=_utc(2023, 5, 10, 8, 30, 0),
        meta={"tier": "gold", "region": "na", "flags": {"beta": True}},
    )
    cat_b = TjkCategory.objects.using(alias).create(
        slug="beta",
        launched_on=datetime.date(2025, 11, 20),
        created_at=_utc(2025, 11, 20, 19, 45, 15),
        meta={"tier": "silver", "legacy": False},
    )
    cat_null = TjkCategory.objects.using(alias).create(
        slug="empty",
        launched_on=None,
        created_at=None,
        meta=None,
    )

    TjkRecord.objects.using(alias).create(
        category=cat_a,
        title="  Alpha Beta  ",
        note="needle in alpha",
        status=TjkStatus.OPEN,
        priority=TjkPriority.HIGH,
        qty=10,
        divisor=3,
        delta=-15,
        code_pt=65,
        ratio=3.5,
        amount=Decimal("12.50"),
        target_year=2024,
        event_date=datetime.date(2024, 1, 1),
        event_time=datetime.time(6, 15, 30),
        event_dt=_utc(2024, 1, 1, 6, 15, 30),
        other_dt=_utc(2024, 6, 15, 6, 15, 30),
        updated_at=_utc(2024, 1, 1, 0, 0, 0),
        payload={
            "a": 1,
            "b": None,
            "1": "one",
            "a.b": "dot",
            'x"y': "quote",
            "k space": "ws",
            "meta": {"author": "ada", "tags": ["orm", "sql"]},
            "items": [{"id": 10, "name": "first"}],
        },
        ext_id=U_ONE,
    )
    TjkRecord.objects.using(alias).create(
        category=cat_a,
        title="  gamma  ",
        note="beta needle",
        status=TjkStatus.CLOSED,
        priority=TjkPriority.LOW,
        qty=7,
        divisor=2,
        delta=4,
        code_pt=66,
        ratio=2.25,
        amount=Decimal("5.25"),
        target_year=2025,
        event_date=datetime.date(2024, 12, 30),
        event_time=datetime.time(14, 45, 5),
        event_dt=_utc(2024, 12, 30, 14, 45, 5),
        other_dt=_utc(2025, 12, 30, 14, 45, 5),
        updated_at=_utc(2024, 12, 30, 0, 0, 0),
        payload={
            "a": 2,
            "c": 3,
            "meta": {"author": "linus"},
            "items": [{"id": 20}],
        },
        ext_id=U_TWO,
    )
    TjkRecord.objects.using(alias).create(
        category=cat_b,
        title="Delta",
        note="no match",
        status=TjkStatus.OPEN,
        priority=TjkPriority.HIGH,
        qty=9,
        divisor=4,
        delta=-3,
        code_pt=97,
        ratio=4.0,
        amount=Decimal("9.00"),
        target_year=2025,
        event_date=datetime.date(2025, 4, 18),
        event_time=datetime.time(21, 5, 45),
        event_dt=_utc(2025, 4, 18, 21, 5, 45),
        other_dt=_utc(2025, 4, 18, 21, 5, 45),
        updated_at=_utc(2025, 4, 18, 0, 0, 0),
        payload=["a", "b"],
        ext_id=None,
    )
    TjkRecord.objects.using(alias).create(
        category=cat_b,
        title="Epsilon Future",
        note="future row",
        status=TjkStatus.OPEN,
        priority=TjkPriority.LOW,
        qty=5,
        divisor=2,
        delta=20,
        code_pt=90,
        ratio=1.5,
        amount=Decimal("2.50"),
        target_year=2099,
        event_date=datetime.date(2099, 8, 22),
        event_time=datetime.time(11, 20, 0),
        event_dt=_utc(2099, 8, 22, 11, 20, 0),
        other_dt=_utc(2025, 8, 22, 11, 20, 0),
        updated_at=_utc(2099, 8, 22, 0, 0, 0),
        payload="scalar-string",
        ext_id=None,
    )
    TjkRecord.objects.using(alias).create(
        category=cat_null,
        title=None,
        note=None,
        status=TjkStatus.CLOSED,
        priority=TjkPriority.LOW,
        qty=None,
        divisor=None,
        delta=None,
        code_pt=None,
        ratio=None,
        amount=None,
        target_year=None,
        event_date=None,
        event_time=None,
        event_dt=None,
        other_dt=None,
        updated_at=None,
        payload=None,
        ext_id=None,
    )
    TjkRecord.objects.using(alias).create(
        category=None,
        title="  Omega  ",
        note="omega end",
        status=TjkStatus.OPEN,
        priority=TjkPriority.HIGH,
        qty=12,
        divisor=5,
        delta=-25,
        code_pt=67,
        ratio=5.5,
        amount=Decimal("15.00"),
        target_year=2023,
        event_date=datetime.date(2023, 7, 4),
        event_time=datetime.time(0, 30, 10),
        event_dt=_utc(2023, 7, 4, 0, 30, 10),
        other_dt=_utc(2023, 7, 4, 0, 30, 10),
        updated_at=_utc(2023, 7, 4, 0, 0, 0),
        payload={"b": 100, "z": 200, "meta": {}},
        ext_id=None,
    )

    with override_settings(USE_TZ=False):
        TjkNaiveEvent.objects.using(alias).create(
            label="n1",
            occurred_at=datetime.datetime(2024, 3, 15, 9, 30, 45),
            occurred_date=datetime.date(2024, 3, 15),
            occurred_time=datetime.time(9, 30, 45),
        )
        TjkNaiveEvent.objects.using(alias).create(
            label="n2",
            occurred_at=datetime.datetime(2025, 10, 1, 18, 5, 10),
            occurred_date=datetime.date(2025, 10, 1),
            occurred_time=datetime.time(18, 5, 10),
        )
        TjkNaiveEvent.objects.using(alias).create(
            label="n_null",
            occurred_at=None,
            occurred_date=None,
            occurred_time=None,
        )


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    _seed_tjk_data(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "tjk_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    _seed_tjk_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _pg_base_cfg(engine: str) -> dict:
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


@pytest.fixture(scope="module")
def pg_db():
    alias = "tjk_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in TJK_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        _seed_tjk_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in TJK_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "tjk_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        conn.ensure_connection()
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"Unified PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_parity(
    fn,
    *,
    use_direct_wire: bool = False,
    check_wire_zero_fallbacks: bool = True,
    stock_fn=None,
):
    stock = stock_fn() if stock_fn is not None else fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected ORM fallback: {snap}"
    assert snap.native_executions > 0
    if use_direct_wire and check_wire_zero_fallbacks:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions > 0
    return native, snap, wire_snap


def _assert_parity_allow_fallback(fn, *, use_direct_wire: bool = False):
    stock = fn()
    with stochelo.patch_django():
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
    assert native == stock
    return native


# =============================================================================
# Feature 1: JSONField has_keys & has_any_keys
# =============================================================================


def _run_json_has_keys_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    is_pg = connections[alias].vendor == "postgresql"

    def run_native_json_keys():
        qs = TjkRecord.objects.using(alias)
        return (
            # Top-level has_keys (including key with JSON null value)
            list(qs.filter(payload__has_keys=["a", "b"]).values_list("id", flat=True)),
            # Top-level has_any_keys
            list(qs.filter(payload__has_any_keys=["c", "z"]).values_list("id", flat=True)),
            list(qs.filter(payload__has_any_keys=["missing1", "missing2"]).values_list("id", flat=True)),
            # Non-string (integer) keys coerced via str(k)
            list(qs.filter(payload__has_keys=[1, "a"]).values_list("id", flat=True)),
            list(qs.filter(payload__has_any_keys=[1, "c"]).values_list("id", flat=True)),
            # Special characters in keys (dots, quotes, spaces)
            list(qs.filter(payload__has_keys=["a.b", "k space"]).values_list("id", flat=True)),
            list(qs.filter(payload__has_keys=["a.b", 'x"y', "k space"]).values_list("id", flat=True)),
            list(qs.filter(payload__has_any_keys=['x"y', "nope"]).values_list("id", flat=True)),
            # Nested object path
            list(qs.filter(payload__meta__has_keys=["author", "tags"]).values_list("id", flat=True)),
            list(qs.filter(payload__meta__has_any_keys=["author", "none"]).values_list("id", flat=True)),
            # Array-indexed nested object
            list(qs.filter(payload__items__0__has_keys=["id", "name"]).values_list("id", flat=True)),
            list(qs.filter(payload__items__0__has_any_keys=["name", "other"]).values_list("id", flat=True)),
            # Negation (~Q and exclude) with NULL, scalar, and array JSON values (3VL check)
            list(qs.exclude(payload__has_keys=["a", "b"]).values_list("id", flat=True)),
            list(qs.filter(~Q(payload__has_any_keys=["a", "z"])).values_list("id", flat=True)),
            list(qs.exclude(payload__meta__has_keys=["author"]).values_list("id", flat=True)),
            # Joined FK JSONField (including nullable FK and NULL meta)
            list(qs.filter(category__meta__has_keys=["tier", "region"]).values_list("id", flat=True)),
            list(qs.filter(category__meta__has_any_keys=["legacy", "region"]).values_list("id", flat=True)),
            list(qs.exclude(category__meta__has_keys=["tier", "region"]).values_list("id", flat=True)),
            # Combined Q with OR / AND
            list(
                qs.filter(Q(payload__has_keys=["a", "b"]) | Q(payload__has_keys=["b", "z"])).values_list(
                    "id", flat=True
                )
            ),
            # Single-element list and tuple
            list(qs.filter(payload__has_keys=("b",)).values_list("id", flat=True)),
            list(qs.filter(payload__has_any_keys=("z",)).values_list("id", flat=True)),
        )

    res, _, _ = _assert_parity(run_native_json_keys, use_direct_wire=use_direct_wire)
    # Sanity checks: NULL row must be excluded from positive has_keys and kept in negated exclude
    null_id = TjkRecord.objects.using(alias).get(payload__isnull=True).id
    assert null_id not in res[0]
    assert null_id in res[12]
    assert null_id in res[13]
    assert null_id in res[17]
    assert len(res[5]) == 1

    # Empty key list edge case: matches stock Django behavior on both backends
    if is_pg:
        _assert_parity_allow_fallback(
            lambda: (
                list(TjkRecord.objects.using(alias).filter(payload__has_keys=[]).values_list("id", flat=True)),
                list(TjkRecord.objects.using(alias).filter(payload__has_any_keys=[]).values_list("id", flat=True)),
                list(TjkRecord.objects.using(alias).exclude(payload__has_keys=[]).values_list("id", flat=True)),
            ),
            use_direct_wire=use_direct_wire,
        )
    else:
        with pytest.raises(DatabaseError):
            list(TjkRecord.objects.using(alias).filter(payload__has_keys=[]))
        with stochelo.patch_django():
            with pytest.raises(DatabaseError):
                list(TjkRecord.objects.using(alias).filter(payload__has_keys=[]))


def test_tjk_json_has_keys_sqlite(sqlite_db):
    _run_json_has_keys_suite(sqlite_db, use_direct_wire=False)


def test_tjk_json_has_keys_sqlite_unified(sqlite_unified_db):
    _run_json_has_keys_suite(sqlite_unified_db, use_direct_wire=True)


def test_tjk_json_has_keys_pg(pg_db):
    _run_json_has_keys_suite(pg_db, use_direct_wire=False)


def test_tjk_json_has_keys_pg_unified(pg_unified_db):
    _run_json_has_keys_suite(pg_unified_db, use_direct_wire=True)


# =============================================================================
# Feature 2: Chained Transform Lookups & F/OuterRef Transform Chains
# =============================================================================


def _run_chained_transforms_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    def run_native_datetime_transforms():
        qs = TjkRecord.objects.using(alias)
        return (
            # DateTimeField & DateField year / iso_year comparison & set lookups
            list(qs.filter(event_dt__year__gte=2024).values_list("id", flat=True)),
            list(qs.filter(event_dt__year__lt=2025).values_list("id", flat=True)),
            list(qs.filter(event_dt__year__in=[2024, 2025]).values_list("id", flat=True)),
            list(qs.filter(event_dt__year__range=(2023, 2025)).values_list("id", flat=True)),
            list(qs.filter(event_date__year__gt=2024).values_list("id", flat=True)),
            list(qs.filter(event_date__year__lte=2024).values_list("id", flat=True)),
            # 2024-12-30 is ISO year 2025!
            list(qs.filter(event_dt__iso_year=2025).values_list("id", flat=True)),
            list(qs.filter(event_dt__iso_year__gte=2025).values_list("id", flat=True)),
            list(qs.filter(event_date__iso_year__in=[2024, 2025]).values_list("id", flat=True)),
            # Quarter, month, week, day, week_day, iso_week_day, hour, minute, second
            list(qs.filter(event_dt__quarter=2).values_list("id", flat=True)),
            list(qs.filter(event_dt__quarter__in=[1, 3]).values_list("id", flat=True)),
            list(qs.filter(event_dt__month__gt=3).values_list("id", flat=True)),
            list(qs.filter(event_dt__week__gte=1).values_list("id", flat=True)),
            list(qs.filter(event_dt__day__lte=18).values_list("id", flat=True)),
            list(qs.filter(event_dt__week_day__in=[2, 3, 6]).values_list("id", flat=True)),
            list(qs.filter(event_dt__iso_week_day__lte=3).values_list("id", flat=True)),
            list(qs.filter(event_dt__hour__gte=10).values_list("id", flat=True)),
            list(qs.filter(event_dt__minute__lt=30).values_list("id", flat=True)),
            list(qs.filter(event_dt__second__gte=10).values_list("id", flat=True)),
            # TimeField transforms
            list(qs.filter(event_time__hour__gte=11).values_list("id", flat=True)),
            list(qs.filter(event_time__minute__in=[15, 20, 30]).values_list("id", flat=True)),
            list(qs.filter(event_time__second__gt=10).values_list("id", flat=True)),
            # __date and __time transforms with comparisons, range, in, and chaining (__date__year__gte)
            list(qs.filter(event_dt__date__gte=datetime.date(2024, 12, 30)).values_list("id", flat=True)),
            list(qs.filter(event_dt__date__lt=datetime.date(2025, 1, 1)).values_list("id", flat=True)),
            list(
                qs.filter(
                    event_dt__date__range=(datetime.date(2024, 1, 1), datetime.date(2025, 12, 31))
                ).values_list("id", flat=True)
            ),
            list(
                qs.filter(
                    event_dt__date__in=[datetime.date(2024, 1, 1), datetime.date(2025, 4, 18)]
                ).values_list("id", flat=True)
            ),
            list(qs.filter(event_dt__time__gte=datetime.time(11, 0, 0)).values_list("id", flat=True)),
            list(qs.filter(event_dt__date__year__gte=2025).values_list("id", flat=True)),
            list(qs.filter(event_dt__date__quarter__in=[1, 2]).values_list("id", flat=True)),
            # isnull on transform
            list(qs.filter(event_dt__year__isnull=True).values_list("id", flat=True)),
            list(qs.filter(event_dt__year__isnull=False).values_list("id", flat=True)),
            # Negation (~Q / exclude) on nullable DateTimeField / DateField (3VL NULL parity)
            list(qs.filter(~Q(event_dt__year__gte=2025)).values_list("id", flat=True)),
            list(qs.exclude(event_dt__date__gte=datetime.date(2025, 1, 1)).values_list("id", flat=True)),
            list(qs.exclude(event_dt__quarter__in=[1, 2]).values_list("id", flat=True)),
            # Joined FK transform lookups (including nullable FK)
            list(qs.filter(category__launched_on__year__gte=2024).values_list("id", flat=True)),
            list(qs.filter(category__created_at__date__lt=datetime.date(2024, 1, 1)).values_list("id", flat=True)),
            list(qs.exclude(category__launched_on__year__gte=2024).values_list("id", flat=True)),
            # Expression RHS + F("field__transform") + OuterRef("field__transform")
            list(qs.filter(event_dt__year=F("target_year")).values_list("id", flat=True)),
            list(qs.filter(event_dt__year=F("other_dt__year")).values_list("id", flat=True)),
            list(
                qs.filter(
                    Exists(
                        TjkRecord.objects.using(alias).filter(
                            event_date__year=OuterRef("event_dt__year"),
                            status=TjkStatus.OPEN,
                        )
                    )
                ).values_list("id", flat=True)
            ),
            list(
                qs.annotate(ev_yr=F("event_dt__year"), cat_yr=F("category__launched_on__year"))
                .values_list("id", "ev_yr", "cat_yr")
            ),
        )

    res, _, _ = _assert_parity(run_native_datetime_transforms, use_direct_wire=use_direct_wire)
    null_id = TjkRecord.objects.using(alias).get(event_dt__isnull=True).id
    assert null_id in res[31]  # ~Q(event_dt__year__gte=2025) retains NULL row
    assert null_id in res[32]  # exclude(event_dt__date__gte=...) retains NULL row
    assert null_id in res[33]  # exclude(event_dt__quarter__in=...) retains NULL row

    # Registered string & math transforms (single-step, multi-step chains, annotations, negation)
    def run_registered_transforms():
        qs = TjkRecord.objects.using(alias)
        with (
            register_lookup(models.CharField, Lower, Upper, Length, Trim, LTrim, RTrim, Reverse),
            register_lookup(models.IntegerField, Abs, Chr),
        ):
            return (
                list(qs.filter(title__lower="delta").values_list("id", flat=True)),
                list(qs.filter(title__lower__in=["delta", "epsilon future"]).values_list("id", flat=True)),
                list(qs.filter(title__lower__startswith="eps").values_list("id", flat=True)),
                list(qs.filter(title__upper__contains="BETA").values_list("id", flat=True)),
                list(qs.filter(title__upper__endswith="FUTURE").values_list("id", flat=True)),
                list(qs.filter(title__lower__iexact="DELTA").values_list("id", flat=True)),
                list(qs.filter(title__lower__regex=r"^delta$").values_list("id", flat=True)),
                list(qs.filter(title__length__gt=7).values_list("id", flat=True)),
                list(qs.filter(title__trim="gamma").values_list("id", flat=True)),
                list(qs.filter(title__ltrim__startswith="Alpha").values_list("id", flat=True)),
                list(qs.filter(title__rtrim__endswith="Omega").values_list("id", flat=True)),
                list(qs.filter(title__reverse="atleD").values_list("id", flat=True)),
                list(qs.filter(title__trim__lower__startswith="alpha").values_list("id", flat=True)),
                list(qs.filter(title__trim__reverse__length__gte=6).values_list("id", flat=True)),
                list(qs.exclude(title__trim__lower="gamma").values_list("id", flat=True)),
                list(qs.filter(delta__abs__gte=15).values_list("id", flat=True)),
                list(qs.exclude(delta__abs__lt=10).values_list("id", flat=True)),
                list(qs.filter(code_pt__chr="A").values_list("id", flat=True)),
                list(qs.filter(code_pt__chr__in=["A", "B", "a"]).values_list("id", flat=True)),
                # Text lookup and transform chain on annotated expression
                list(
                    qs.annotate(trimmed=Trim("title"))
                    .filter(trimmed__lower__startswith="gam")
                    .values_list("id", flat=True)
                ),
                list(
                    qs.annotate(low_title=Lower("title"))
                    .filter(low_title__contains="future")
                    .values_list("id", flat=True)
                ),
            )

    reg_res, _, _ = _assert_parity(run_registered_transforms, use_direct_wire=use_direct_wire)
    assert null_id in reg_res[14]  # exclude(title__trim__lower="gamma") retains NULL title row
    assert null_id in reg_res[16]  # exclude(delta__abs__lt=10) retains NULL delta row

    # USE_TZ=False mode on naive DateTimeField/DateField/TimeField
    def run_naive_use_tz_false():
        with override_settings(USE_TZ=False):
            qs = TjkNaiveEvent.objects.using(alias)
            return (
                list(qs.filter(occurred_at__year__gte=2025).values_list("label", flat=True)),
                list(qs.filter(occurred_at__date__lte=datetime.date(2024, 12, 31)).values_list("label", flat=True)),
                list(qs.filter(occurred_at__time__gte=datetime.time(12, 0, 0)).values_list("label", flat=True)),
                list(qs.exclude(occurred_at__year=2025).values_list("label", flat=True)),
            )

    naive_res, _, _ = _assert_parity(run_naive_use_tz_false, use_direct_wire=use_direct_wire)
    assert naive_res[0] == ["n2"]
    assert naive_res[1] == ["n1"]
    assert naive_res[2] == ["n2"]
    assert naive_res[3] == ["n1", "n_null"]


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
def test_string_enum_filters_target_the_same_rows_as_django(request, fixture):
    from enum import Enum

    class State(str, Enum):
        ACTIVE = "active_100%"

    alias = request.getfixturevalue(fixture)
    rows = TjkRecord.objects.using(alias)
    value = State.ACTIVE
    with transaction.atomic(using=alias):
        for title in (value.value, str(value), "activeX100s"):
            rows.create(title=title, payload={"state": title})
        rows.create(payload={"other": value.value})
        rows.create(payload=None)

        def selected():
            return [
                list(query.values_list("pk", flat=True))
                for query in (
                    rows.filter(title=value),
                    rows.filter(title__in=[value]),
                    rows.filter(title__range=(value, value)),
                    rows.alias(lower=Lower("title")).filter(lower=value),
                    rows.filter(title__iexact=value),
                    rows.filter(title__contains=value),
                    rows.filter(payload__state__iexact=value),
                    rows.exclude(payload__state__iexact=value),
                )
            ]

        expected = selected()
        with stochelo.patch_django(), stochelo.direct_driver():
            assert selected() == expected
            assert rows.filter(title=value).update(note="matched") == 1
        assert list(rows.filter(note="matched").values_list("title", flat=True)) == [value.value]
        transaction.set_rollback(True, using=alias)


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
@pytest.mark.parametrize("lookup", ["event_dt__year__in", "category__created_at__date__year__in"])
@pytest.mark.parametrize("years", [[2025, None], [None]])
def test_excluded_transform_membership_updates_matching_rows(request, fixture, lookup, years):
    alias = request.getfixturevalue(fixture)
    rows = TjkRecord.objects.using(alias)
    condition = Q(**{lookup: years})
    expected = list(rows.exclude(condition).values_list("pk", flat=True))
    positive = list(rows.filter(condition).values_list("pk", flat=True))
    with transaction.atomic(using=alias):
        with stochelo.patch_django(), stochelo.direct_driver():
            assert list(rows.exclude(~condition).values_list("pk", flat=True)) == positive
            assert rows.exclude(condition).update(title="changed") == len(expected)
        assert list(rows.filter(title="changed").values_list("pk", flat=True)) == expected
        transaction.set_rollback(True, using=alias)


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
@pytest.mark.parametrize(
    "field, threshold",
    [
        ("event_dt__year", 2024.5),
        ("event_dt__date__iso_year", 2025.5),
        ("category__created_at__year", 2023.5),
    ],
)
def test_year_alias_updates_match_django(request, fixture, field, threshold):
    alias = request.getfixturevalue(fixture)
    rows = TjkRecord.objects.using(alias)
    expected = list(
        rows.alias(y=F(field)).filter(y__gte=threshold).values_list("pk", flat=True)
    )
    with transaction.atomic(using=alias):
        with stochelo.patch_django(), stochelo.direct_driver():
            selected = rows.alias(y=F(field)).filter(y__gte=threshold)
            assert list(selected.values_list("pk", flat=True)) == expected
            assert selected.update(title="changed") == len(expected)
        assert list(rows.filter(title="changed").values_list("pk", flat=True)) == expected
        transaction.set_rollback(True, using=alias)


@pytest.mark.parametrize(
    "condition",
    [
        {"event_dt__year": "2024"},
        {"event_dt__month__gte": 4.5},
        {"event_dt__date__range": ("2024-01-01", "2024-12-31")},
        {"event_dt__time__in": ["06:15:30", "14:45:05"]},
    ],
)
def test_async_temporal_filters_accept_django_inputs(pg_unified_db, condition):
    rows = TjkRecord.objects.using(pg_unified_db)
    expected = list(rows.filter(**condition).order_by("pk").values_list("pk", flat=True))

    async def read():
        async with stochelo.aatomic(using=pg_unified_db):
            selected = rows.filter(**condition).order_by("pk")
            return [row.pk async for row in selected]

    with stochelo.patch_django(), stochelo.direct_driver():
        assert asyncio.run(read()) == expected


def test_async_reverse_exclusion_with_year_input(pg_unified_db):
    rows = TjkCategory.objects.using(pg_unified_db)
    expected = list(
        rows.exclude(records__event_dt__year="2024").order_by("pk").values_list("pk", flat=True)
    )

    async def read():
        async with stochelo.aatomic(using=pg_unified_db):
            selected = rows.exclude(records__event_dt__year="2024").order_by("pk")
            return [row.pk async for row in selected]

    with stochelo.patch_django(), stochelo.direct_driver():
        assert asyncio.run(read()) == expected


def test_tjk_chained_transforms_sqlite(sqlite_db):
    _run_chained_transforms_suite(sqlite_db, use_direct_wire=False)


def test_tjk_chained_transforms_sqlite_unified(sqlite_unified_db):
    _run_chained_transforms_suite(sqlite_unified_db, use_direct_wire=True)


def test_tjk_chained_transforms_pg(pg_db):
    _run_chained_transforms_suite(pg_db, use_direct_wire=False)


def test_tjk_chained_transforms_pg_unified(pg_unified_db):
    _run_chained_transforms_suite(pg_unified_db, use_direct_wire=True)


# =============================================================================
# Feature 3: Now(), Trunc*, Extract*, Text/Math Functions, % / **, Rich Value()
# =============================================================================


def _run_now_trunc_funcs_value_suite(
    alias: str, *, use_direct_wire: bool = False, stock_alias: str | None = None
) -> None:
    ref_alias = stock_alias or alias

    def make_trunc_and_extract(target_alias: str):
        def _run():
            qs = TjkRecord.objects.using(target_alias)
            return (
                # All 11 Extract* functions + generic Extract
                list(
                    qs.annotate(
                        e_yr=ExtractYear("event_dt"),
                        e_iyr=ExtractIsoYear("event_dt"),
                        e_q=ExtractQuarter("event_dt"),
                        e_mo=ExtractMonth("event_dt"),
                        e_wk=ExtractWeek("event_dt"),
                        e_dy=ExtractDay("event_dt"),
                        e_wd=ExtractWeekDay("event_dt"),
                        e_iwd=ExtractIsoWeekDay("event_dt"),
                        e_hr=ExtractHour("event_dt"),
                        e_mi=ExtractMinute("event_dt"),
                        e_sc=ExtractSecond("event_dt"),
                        e_gen=Extract("event_date", "quarter"),
                        e_t_hr=ExtractHour("event_time"),
                    ).values_list(
                        "id",
                        "e_yr",
                        "e_iyr",
                        "e_q",
                        "e_mo",
                        "e_wk",
                        "e_dy",
                        "e_wd",
                        "e_iwd",
                        "e_hr",
                        "e_mi",
                        "e_sc",
                        "e_gen",
                        "e_t_hr",
                    )
                ),
                # All Trunc* functions on DateTimeField
                list(
                    qs.annotate(
                        t_yr=TruncYear("event_dt"),
                        t_q=TruncQuarter("event_dt"),
                        t_mo=TruncMonth("event_dt"),
                        t_wk=TruncWeek("event_dt"),
                        t_dy=TruncDay("event_dt"),
                        t_hr=TruncHour("event_dt"),
                        t_mi=TruncMinute("event_dt"),
                        t_sc=TruncSecond("event_dt"),
                        t_dt=TruncDate("event_dt"),
                        t_tm=TruncTime("event_dt"),
                        t_gen=Trunc("event_dt", "month"),
                    ).values_list(
                        "id",
                        "t_yr",
                        "t_q",
                        "t_mo",
                        "t_wk",
                        "t_dy",
                        "t_hr",
                        "t_mi",
                        "t_sc",
                        "t_dt",
                        "t_tm",
                        "t_gen",
                    )
                ),
                # Trunc* on DateField and TimeField + output_field override
                list(
                    qs.annotate(
                        d_yr=TruncYear("event_date"),
                        d_q=TruncQuarter("event_date"),
                        d_mo=TruncMonth("event_date"),
                        d_wk=TruncWeek("event_date"),
                        d_dy=TruncDay("event_date"),
                        tm_hr=TruncHour("event_time"),
                        tm_mi=TruncMinute("event_time"),
                        tm_sc=TruncSecond("event_time"),
                        dt_as_date=TruncMonth("event_dt", output_field=DateField()),
                        dt_as_time=TruncHour("event_dt", output_field=TimeField()),
                    ).values_list(
                        "id",
                        "d_yr",
                        "d_q",
                        "d_mo",
                        "d_wk",
                        "d_dy",
                        "tm_hr",
                        "tm_mi",
                        "tm_sc",
                        "dt_as_date",
                        "dt_as_time",
                    )
                ),
                # Trunc* in filter, order_by, and GROUP BY
                list(
                    qs.annotate(mo=TruncMonth("event_date"))
                    .filter(mo__gte=datetime.date(2024, 1, 1))
                    .values("mo")
                    .annotate(cnt=Count("id"))
                    .order_by("mo")
                ),
                list(
                    qs.annotate(yr=TruncYear("event_dt"))
                    .filter(yr__isnull=False)
                    .values("yr")
                    .annotate(cnt=Count("id"))
                    .order_by("-yr")
                ),
            )
        return _run

    _assert_parity(
        make_trunc_and_extract(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_trunc_and_extract(ref_alias),
    )

    # Text & math functions + % and ** operators
    def run_native_text_math():
        qs = TjkRecord.objects.using(alias)
        return (
            list(
                qs.annotate(
                    lt=LTrim("title"),
                    rt=RTrim("title"),
                    rep=Repeat("status", 3),
                    rev=Reverse("title"),
                    idx=StrIndex("note", Value("needle")),
                    ch=Chr("code_pt"),
                    m_int=Mod("qty", "divisor"),
                    m_flt=Mod("ratio", Value(2.0)),
                    m_dec=Mod("amount", Value(Decimal("4.00"))),
                    p_int=Power("qty", Value(2)),
                    p_dec=Power("amount", Value(Decimal("2"))),
                    c_mod=F("qty") % 3,
                    c_mod_f=F("qty") % F("divisor"),
                    c_pow_int=F("qty") ** 2,
                    c_pow_flt=F("ratio") ** 2.0,
                    c_pow_dec=F("amount") ** Decimal("2"),
                ).values_list(
                    "id",
                    "lt",
                    "rt",
                    "rep",
                    "rev",
                    "idx",
                    "ch",
                    "m_int",
                    "m_flt",
                    "m_dec",
                    "p_int",
                    "p_dec",
                    "c_mod",
                    "c_mod_f",
                    "c_pow_int",
                    "c_pow_flt",
                    "c_pow_dec",
                )
            ),
            list(
                qs.annotate(idx=StrIndex("note", Value("needle")))
                .filter(idx__gt=0)
                .values_list("id", flat=True)
            ),
            list(
                qs.annotate(rem=F("qty") % 2)
                .filter(rem=1)
                .values_list("id", flat=True)
            ),
        )

    _assert_parity(run_native_text_math, use_direct_wire=use_direct_wire)

    # Mixed FloatField ** int raises FieldError identically to stock Django
    def run_mixed_pow_error():
        return list(TjkRecord.objects.using(alias).annotate(bad=F("ratio") ** 2))

    with pytest.raises(FieldError):
        run_mixed_pow_error()
    with stochelo.patch_django():
        with pytest.raises(FieldError):
            run_mixed_pow_error()

    # Now() in filter, Case/When, annotate, Cast, and update()
    def run_native_now_predicates():
        qs = TjkRecord.objects.using(alias)
        return (
            list(qs.filter(event_dt__lte=Now()).values_list("id", flat=True)),
            list(qs.filter(event_dt__gt=Now()).values_list("id", flat=True)),
            list(
                qs.annotate(
                    era=Case(
                        When(event_dt__lte=Now(), then=Value("past")),
                        When(event_dt__gt=Now(), then=Value("future")),
                        default=Value("unknown"),
                        output_field=CharField(),
                    )
                ).values_list("id", "era")
            ),
        )

    now_pred_res, _, _ = _assert_parity(run_native_now_predicates, use_direct_wire=use_direct_wire)
    assert len(now_pred_res[0]) == 4
    assert len(now_pred_res[1]) == 1

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        before = timezone.now() - datetime.timedelta(seconds=5)
        if use_direct_wire:
            with stochelo.direct_driver():
                ts_vals = list(
                    TjkRecord.objects.using(alias)
                    .annotate(ts=Now(), ts_txt=Cast(Now(), TextField()))
                    .values_list("ts", "ts_txt")
                )
        else:
            ts_vals = list(
                TjkRecord.objects.using(alias)
                .annotate(ts=Now(), ts_txt=Cast(Now(), TextField()))
                .values_list("ts", "ts_txt")
            )
        after = timezone.now() + datetime.timedelta(seconds=5)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert snap.fallback_executions == 0, f"Unexpected Now() annotate fallback: {snap}"
    if use_direct_wire:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected Now() wire fallback: {wire_snap}"
    assert len(ts_vals) == 6
    assert len({row[0] for row in ts_vals}) == 1
    for ts_val, ts_txt in ts_vals:
        assert isinstance(ts_val, datetime.datetime)
        assert before <= ts_val <= after
        assert isinstance(ts_txt, str) and len(ts_txt) >= 19

    # update(updated_at=Now()) and update with % / ** on an isolated temporary row
    tmp_row = TjkRecord.objects.using(alias).create(
        title="tmp-now-update",
        qty=17,
        divisor=5,
        updated_at=None,
    )
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            before_upd = timezone.now() - datetime.timedelta(seconds=5)
            n_upd = (
                TjkRecord.objects.using(alias)
                .filter(pk=tmp_row.pk)
                .update(updated_at=Now(), qty=F("qty") % 5)
            )
            after_upd = timezone.now() + datetime.timedelta(seconds=5)
            snap_upd = stochelo.get_telemetry()
        assert n_upd == 1
        assert snap_upd.fallback_executions == 0, f"Unexpected Now() update fallback: {snap_upd}"
        refreshed = TjkRecord.objects.using(alias).get(pk=tmp_row.pk)
        assert refreshed.qty == 2
        assert refreshed.updated_at is not None
        assert before_upd <= refreshed.updated_at <= after_upd

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            n_pow = (
                TjkRecord.objects.using(alias)
                .filter(pk=tmp_row.pk)
                .update(qty=F("qty") ** 3)
            )
            snap_pow = stochelo.get_telemetry()
        assert n_pow == 1
        assert snap_pow.fallback_executions == 0, f"Unexpected ** update fallback: {snap_pow}"
        assert TjkRecord.objects.using(alias).get(pk=tmp_row.pk).qty == 8
    finally:
        TjkRecord.objects.using(alias).filter(pk=tmp_row.pk).delete()

    # Rich Value(...) literals across types, explicit output_field, None, and TextChoices/IntegerChoices
    def make_rich_values(target_alias: str):
        def _run():
            qs = TjkRecord.objects.using(target_alias)
            return list(
                qs.annotate(
                    v_none_int=Value(None, output_field=IntegerField()),
                    v_none_str=Value(None, output_field=CharField()),
                    v_none_date=Value(None, output_field=DateField()),
                    v_none_dt=Value(None, output_field=DateTimeField()),
                    v_none_dec=Value(None, output_field=DecimalField(max_digits=8, decimal_places=2)),
                    v_none_uuid=Value(None, output_field=UUIDField()),
                    v_none_bool=Value(None, output_field=BooleanField()),
                    v_bool_t=Value(True),
                    v_bool_f=Value(False),
                    v_dec=Value(Decimal("12.34")),
                    v_date=Value(datetime.date(2025, 3, 15)),
                    v_dt=Value(_utc(2025, 3, 15, 10, 30, 0)),
                    v_time=Value(datetime.time(9, 15, 30)),
                    v_uuid=Value(U_ONE),
                    v_txt_choice=Value(TjkStatus.OPEN),
                    v_int_choice=Value(TjkPriority.HIGH),
                    v_int_as_str=Value(42, output_field=CharField()),
                    v_str_as_dec=Value("12.50", output_field=DecimalField(max_digits=8, decimal_places=2)),
                    v_int_as_flt=Value(3, output_field=FloatField()),
                    v_int_as_bool=Value(1, output_field=BooleanField()),
                ).values_list(
                    "id",
                    "v_none_int",
                    "v_none_str",
                    "v_none_date",
                    "v_none_dt",
                    "v_none_dec",
                    "v_none_uuid",
                    "v_none_bool",
                    "v_bool_t",
                    "v_bool_f",
                    "v_dec",
                    "v_date",
                    "v_dt",
                    "v_time",
                    "v_uuid",
                    "v_txt_choice",
                    "v_int_choice",
                    "v_int_as_str",
                    "v_str_as_dec",
                    "v_int_as_flt",
                    "v_int_as_bool",
                )[:2]
            )
        return _run

    val_rows, _, _ = _assert_parity(
        make_rich_values(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_rich_values(ref_alias),
    )
    assert len(val_rows) == 2
    row0 = val_rows[0]
    assert row0[8] is True
    assert row0[9] is False
    assert row0[10] == Decimal("12.34")
    assert row0[11] == datetime.date(2025, 3, 15)
    assert row0[12] == _utc(2025, 3, 15, 10, 30, 0)
    assert row0[13] == datetime.time(9, 15, 30)
    assert row0[14] == U_ONE
    assert row0[15] == "open"
    assert row0[16] == 5
    assert row0[17] == "42"
    assert row0[18] == Decimal("12.50")
    assert row0[19] == 3.0
    assert row0[20] is True


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
def test_value_subclasses_use_output_field_conversion(request, fixture):
    from enum import Enum

    class State(str, Enum):
        ACTIVE = "active"

    class Quantity(str):
        def __int__(self):
            calls.append(self)
            return 42

    class Price(int):
        def __int__(self):
            raise AssertionError("DecimalField should receive the original integer")

    alias = request.getfixturevalue(fixture)
    rows = TjkRecord.objects.using(alias)
    calls = []
    with transaction.atomic(using=alias):
        with stochelo.patch_django(), stochelo.direct_driver():
            expression = Value(Quantity("5"), output_field=IntegerField())
            selected = rows.annotate(
                state=Value(State.ACTIVE),
                number=expression,
                cost=Value(Price(17), output_field=DecimalField(max_digits=6, decimal_places=2)),
            ).values_list("state", "number", "cost")
            assert calls == []
            assert selected.first() == ("active", 42, Decimal(17))
            assert calls == ["5"]
            calls.clear()
            row = rows.first()
            assert rows.filter(pk=row.pk).update(qty=expression, title=Value(State.ACTIVE)) == 1
            assert calls == ["5"]
        assert rows.values_list("qty", "title").get(pk=row.pk) == (42, "active")
        transaction.set_rollback(True, using=alias)


def test_tjk_now_trunc_funcs_value_sqlite(sqlite_db):
    _run_now_trunc_funcs_value_suite(sqlite_db, use_direct_wire=False)


def test_tjk_now_trunc_funcs_value_sqlite_unified(sqlite_unified_db):
    _run_now_trunc_funcs_value_suite(sqlite_unified_db, use_direct_wire=True)


def test_tjk_now_trunc_funcs_value_pg(pg_db):
    _run_now_trunc_funcs_value_suite(pg_db, use_direct_wire=False)


def test_tjk_now_trunc_funcs_value_pg_unified(pg_db, pg_unified_db):
    _run_now_trunc_funcs_value_suite(pg_unified_db, use_direct_wire=True, stock_alias=pg_db)
