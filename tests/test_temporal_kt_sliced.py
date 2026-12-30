"""Tests for Subquery inner KT/scalar projection, temporal and
DurationField arithmetic, explicit tzinfo on Trunc/Extract, Sliced expressions,
and UUIDField pattern lookups.

Runs across four backend modes:
- Standard SQLite (`django.db.backends.sqlite3`)
- Unified SQLite (`stochelo.backends.sqlite3`)
- Standard PostgreSQL 18 (`django.db.backends.postgresql`)
- Unified PostgreSQL 18 (`stochelo.backends.postgresql`)
"""

import asyncio
import datetime
from decimal import Decimal
import os
import sqlite3
import uuid
from zoneinfo import ZoneInfo

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-temporal-kt-sliced",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError, FullResultSet
from django.db import NotSupportedError, connections, models, transaction
from django.db.models import (
    CharField,
    Count,
    DateField,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    F,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    Window,
)
from django.db.models.fields.json import KT, KeyTextTransform, KeyTransform
from django.db.models.functions import (
    Abs,
    Cast,
    Coalesce,
    Concat,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractIsoYear,
    ExtractMinute,
    ExtractYear,
    FirstValue,
    Lag,
    Lower,
    Rank,
    Round,
    Substr,
    Trunc,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMonth,
    TruncTime,
    TruncYear,
    Upper,
)
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import pytest

import stochelo


class W14Parent(models.Model):
    name = models.CharField(max_length=128)
    body = models.TextField(default="")
    code_uid = models.UUIDField(null=True)
    pat = models.CharField(max_length=64, null=True)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_parent"
        ordering = ["id"]


class W14Target(models.Model):
    parent = models.ForeignKey(W14Parent, on_delete=models.CASCADE, related_name="targets")
    position = models.IntegerField(default=0)
    label = models.CharField(max_length=64, default="")
    flag = models.BooleanField(default=False)
    snapshot = models.JSONField(null=True)
    weight = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_target"
        ordering = ["id"]


class W14Schedule(models.Model):
    label = models.CharField(max_length=64)
    start = models.DateTimeField(null=True)
    end = models.DateTimeField(null=True)
    day_start = models.DateField(null=True)
    day_end = models.DateField(null=True)
    clock_start = models.TimeField(null=True)
    clock_end = models.TimeField(null=True)
    estimated_time = models.DurationField(null=True)
    bonus_time = models.DurationField(null=True)
    factor_int = models.IntegerField(null=True)
    factor_float = models.FloatField(null=True)
    factor_dec = models.DecimalField(max_digits=8, decimal_places=2, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_schedule"
        ordering = ["id"]


W14_MODELS = (W14Parent, W14Target, W14Schedule)
W14_TABLES = tuple(m._meta.db_table for m in W14_MODELS)

U_A = uuid.UUID("550e8400-e29b-41d4-a716-446655440000")
U_B = uuid.UUID("abcdef12-3456-4789-9abc-def012345678")
U_C = uuid.UUID("00112233-4455-4677-8899-aabbccddeeff")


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


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _check_pg_available() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


PG_AVAILABLE = _check_pg_available()


def _clear_tables(alias: str) -> None:
    conn = connections[alias]
    if conn.vendor == "postgresql":
        tables = ", ".join(conn.ops.quote_name(m._meta.db_table) for m in W14_MODELS)
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE")
    else:
        for m in reversed(W14_MODELS):
            m.objects.using(alias).all().delete()


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("w14_sqlite") / "w14.sqlite3")
    _register_alias("w14_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias("w14_sq_uni", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    conn = connections["w14_sq_stock"]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in W14_MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)
    yield ("w14_sq_stock", "w14_sq_uni")
    for alias in ("w14_sq_stock", "w14_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    _register_alias("w14_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("w14_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["w14_pg_stock"]
    with conn.cursor() as cur:
        for tbl in reversed(W14_TABLES):
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with conn.schema_editor() as editor:
        for model in W14_MODELS:
            editor.create_model(model)
    yield ("w14_pg_stock", "w14_pg_uni")
    try:
        with connections["w14_pg_stock"].cursor() as cur:
            for tbl in reversed(W14_TABLES):
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        for alias in ("w14_pg_stock", "w14_pg_uni"):
            try:
                connections[alias].close()
            except Exception:
                pass


def _assert_equal(a, b):
    if isinstance(a, tuple) and isinstance(b, tuple):
        assert len(a) == len(b), f"tuple len mismatch: {a!r} vs {b!r}"
        for x, y in zip(a, b):
            _assert_equal(x, y)
        return
    if isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b), f"list len mismatch: {a!r} vs {b!r}"
        for x, y in zip(a, b):
            _assert_equal(x, y)
        return
    if isinstance(a, dict) and isinstance(b, dict):
        assert a.keys() == b.keys(), f"dict keys mismatch: {a.keys()} vs {b.keys()}"
        for k in a:
            _assert_equal(a[k], b[k])
        return
    assert type(a) is type(b), f"type mismatch: {type(a)!r} ({a!r}) vs {type(b)!r} ({b!r})"
    if isinstance(a, datetime.datetime):
        assert a == b
        assert (a.tzinfo is None) == (b.tzinfo is None)
        if a.tzinfo is not None:
            assert a.utcoffset() == b.utcoffset()
    elif isinstance(a, float):
        assert a == pytest.approx(b, rel=1e-9, abs=1e-9)
    else:
        assert a == b


def _compare_pair(
    stock_alias: str,
    test_alias: str,
    query_fn,
    *,
    expect_native: bool = True,
    expect_direct_wire: bool = False,
    expect_direct_wire_exec: bool = True,
):
    assert not stochelo.is_installed()
    stock = query_fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if expect_direct_wire:
            with stochelo.direct_driver():
                native = query_fn(test_alias)
        else:
            native = query_fn(test_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    _assert_equal(native, stock)
    if expect_native:
        assert snap.native_executions >= 1, f"expected native execution on {test_alias}, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected fallback on {test_alias}: {snap}"
    if expect_direct_wire:
        assert wire_snap.direct_wire_fallbacks == 0, (
            f"unexpected wire fallback on {test_alias}: {wire_snap}"
        )
        if expect_direct_wire_exec:
            assert wire_snap.direct_wire_executions >= 1, (
                f"expected direct wire execution on {test_alias}: {wire_snap}"
            )
    return native


# =============================================================================
# 1. Subquery projecting inner KT / KeyTransform / KeyTextTransform / scalars
# =============================================================================


def _seed_subquery_kt_data(alias: str) -> None:
    _clear_tables(alias)
    long_text = "A" * 350
    p1 = W14Parent.objects.using(alias).create(
        name="Alpha-One", body="alpha body text", score=10, pat="Alpha"
    )
    p2 = W14Parent.objects.using(alias).create(
        name="Beta-Two", body="beta body text", score=25, pat="Beta"
    )
    p3 = W14Parent.objects.using(alias).create(
        name="Gamma-Empty", body="gamma body text", score=40, pat="Gamma"
    )
    p4 = W14Parent.objects.using(alias).create(
        name="Delta-NullJson", body="delta body text", score=15, pat="Delta"
    )
    W14Target.objects.using(alias).bulk_create(
        [
            W14Target(
                parent=p1,
                position=2,
                label="second",
                flag=False,
                weight=20,
                snapshot={"text": "later item", "meta": {"note": "n2"}, "count": 2},
            ),
            W14Target(
                parent=p1,
                position=1,
                label="FirstOne",
                flag=True,
                weight=5,
                snapshot={"text": long_text, "meta": {"note": "top-note"}, "count": 7},
            ),
            W14Target(
                parent=p2,
                position=1,
                label="BetaTarget",
                flag=False,
                weight=12,
                snapshot={"text": "short summary", "meta": {"note": "beta-note"}, "count": 3},
            ),
            W14Target(
                parent=p2,
                position=3,
                label="BetaLast",
                flag=True,
                weight=30,
                snapshot={"text": "tail", "meta": {"note": "tail-note"}, "count": 9},
            ),
            W14Target(
                parent=p4,
                position=1,
                label="NoJson",
                flag=True,
                weight=15,
                snapshot=None,
            ),
        ]
    )


def _run_subquery_kt_suite(stock_alias: str, test_alias: str, *, is_unified: bool) -> None:
    _seed_subquery_kt_data(stock_alias)

    def make_primary_qs(a: str):
        first_target = (
            W14Target.objects.using(a)
            .filter(parent=OuterRef("pk"))
            .annotate(summary_text=KT("snapshot__text"))
            .order_by("position", "id")
        )
        return (
            W14Parent.objects.using(a)
            .annotate(
                target_count=Count("targets"),
                target_text=Substr(Subquery(first_target.values("summary_text")[:1]), 1, 300),
            )
            .order_by("id")
        )

    queries = [
        # Exact target pattern: list(), count(), values(), only(), defer()
        lambda a: [(p.id, p.name, p.target_count, p.target_text) for p in make_primary_qs(a)],
        lambda a: make_primary_qs(a).count(),
        lambda a: list(make_primary_qs(a).values("id", "name", "target_count", "target_text")),
        lambda a: [
            (p.id, p.name, p.target_count, p.target_text, sorted(p.get_deferred_fields()))
            for p in make_primary_qs(a).only("id", "name")
        ],
        lambda a: make_primary_qs(a).only("id", "name").count(),
        lambda a: [
            (p.id, p.name, p.target_count, p.target_text, sorted(p.get_deferred_fields()))
            for p in make_primary_qs(a).defer("body")
        ],
        # Standalone Subquery(inner.annotate(alias=KT(...)).values("alias")[:1])
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                note=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(n=KT("snapshot__meta__note"))
                    .order_by("position", "id")
                    .values("n")[:1]
                )
            )
            .values_list("name", "note")
            .order_by("id")
        ),
        # Coalesce wrapping Subquery with KT
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                note=Coalesce(
                    Subquery(
                        W14Target.objects.using(a)
                        .filter(parent=OuterRef("pk"))
                        .annotate(n=KT("snapshot__meta__note"))
                        .order_by("position", "id")
                        .values("n")[:1]
                    ),
                    Value("none"),
                    output_field=TextField(),
                )
            )
            .values_list("name", "note")
            .order_by("id")
        ),
        # KeyTextTransform (default and explicit output_field) + KeyTransform
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                ktt_default=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(t=KeyTextTransform("text", "snapshot"))
                    .order_by("position", "id")
                    .values("t")[:1]
                ),
                ktt_explicit=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(t=KeyTextTransform("text", "snapshot", output_field=TextField()))
                    .order_by("position", "id")
                    .values("t")[:1]
                ),
                kt_meta=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(m=KeyTransform("meta", "snapshot"))
                    .order_by("position", "id")
                    .values("m")[:1]
                ),
            )
            .values_list("name", "ktt_default", "ktt_explicit", "kt_meta")
            .order_by("id")
        ),
        # General inner scalar annotations (Lower, arithmetic, Coalesce)
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                first_lower=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(lbl=Lower(F("label")))
                    .order_by("position", "id")
                    .values("lbl")[:1]
                ),
                first_doubled=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(w2=F("weight") * 2 + 1)
                    .order_by("position", "id")
                    .values("w2")[:1]
                ),
                first_text_or_label=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(
                        txt=Coalesce(KT("snapshot__text"), F("label"), output_field=TextField())
                    )
                    .order_by("position", "id")
                    .values("txt")[:1]
                ),
            )
            .values_list("name", "first_lower", "first_doubled", "first_text_or_label")
            .order_by("id")
        ),
        # Boolean Subquery in filter() and exclude()
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(
                Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .order_by("position", "id")
                    .values("flag")[:1]
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .exclude(
                Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .order_by("position", "id")
                    .values("flag")[:1]
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        # Subquery on RHS of text and range lookups (test_lookups_subquery pattern)
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(
                name__icontains=Subquery(
                    W14Parent.objects.using(a)
                    .filter(pk=OuterRef("pk"))
                    .values("pat")[:1]
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(
                score__range=(
                    Subquery(
                        W14Target.objects.using(a)
                        .filter(parent=OuterRef("pk"))
                        .order_by("position", "id")
                        .values("weight")[:1]
                    ),
                    30,
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .exclude(
                score__range=(
                    Subquery(
                        W14Target.objects.using(a)
                        .filter(parent=OuterRef("pk"))
                        .order_by("position", "id")
                        .values("weight")[:1]
                    ),
                    30,
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
    ]

    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True, expect_direct_wire=is_unified)

    # iterator(chunk_size=...) streams natively via chunked cursor
    iter_queries = [
        lambda a: [
            (p.id, p.name, p.target_count, p.target_text)
            for p in make_primary_qs(a).iterator(chunk_size=2)
        ],
        lambda a: [
            (p.id, p.name, p.target_count, p.target_text)
            for p in make_primary_qs(a).only("id", "name").iterator(chunk_size=2)
        ],
    ]
    for q in iter_queries:
        _compare_pair(
            stock_alias,
            test_alias,
            q,
            expect_native=True,
            expect_direct_wire=is_unified,
            expect_direct_wire_exec=False,
        )


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
def test_json_alias_respects_lookup_names_before_updates(env, request):
    from django.db import NotSupportedError

    stock, unified = request.getfixturevalue(env)
    _clear_tables(stock)
    parent = W14Parent.objects.using(stock).create(name="parent")
    rows = W14Target.objects.using(stock)
    rows.create(parent=parent, label="match", snapshot={"key": {"nested": {"x": 1}}})
    rows.create(
        parent=parent,
        label="literal",
        snapshot={"key": {"nested": {"contains": {"x": 1}}, "isnull": None}},
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        qs = W14Target.objects.using(unified).alias(payload=F("snapshot__key"))
        with pytest.raises(ValueError):
            qs.filter(payload__isnull=None).update(weight=7)
        assert qs.get(payload__nested__contains__exact={"x": 1}).label == "literal"
        matches = qs.filter(payload__nested__contains={"x": 1})
        if connections[stock].vendor == "sqlite":
            with pytest.raises(NotSupportedError):
                matches.update(weight=3)
        else:
            assert matches.update(weight=3) == 1
    expected = 0 if connections[stock].vendor == "sqlite" else 3
    assert list(rows.values_list("weight", flat=True)) == [expected, 0]


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
def test_json_annotation_in_deduplicates_before_encoding(env, request):
    stock, unified = request.getfixturevalue(env)
    _clear_tables(stock)
    parent = W14Parent.objects.using(stock).create(name="parent")
    rows = W14Target.objects.using(stock)
    rows.create(parent=parent, label="flag", snapshot={"key": True})
    rows.create(parent=parent, label="number", snapshot={"key": 1})

    def labels(alias, values):
        qs = W14Target.objects.using(alias).annotate(payload=F("snapshot__key"))
        return list(qs.filter(payload__in=iter(values)).values_list("label", flat=True))

    for values in ([True, 1], [1, True], [True, 1, {}]):
        expected = labels(stock, values)
        with stochelo.patch_django(), stochelo.direct_driver():
            assert labels(unified, values) == expected


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize(
    "lookup",
    [
        {"key": "1"},
        pytest.param(
            {"key__in": ["0x1", "+2"]},
            marks=pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 42), reason="SQLite JSON5"),
        ),
        {"key": None},
        {"key__in": ["1", "2"]},
        {"key__gt": "1"},
        {"key__gt": Value("1")},
    ],
)
def test_key_text_lookup_preparation_before_update(env, lookup, request):
    stock, unified = request.getfixturevalue(env)
    _clear_tables(stock)
    parent = W14Parent.objects.using(stock).create(name="parent")
    rows = W14Target.objects.using(stock)
    for item in (1, "1", 2, "2", "0x1", "+2", "abc", "null", None):
        rows.create(parent=parent, snapshot={"value": item})
    rows.create(parent=parent, snapshot={})

    def matches(alias):
        return W14Target.objects.using(alias).alias(key=KT("snapshot__value")).filter(**lookup)

    expected = list(matches(stock).values_list("pk", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert matches(unified).update(weight=1) == len(expected)
        assert list(matches(unified).values_list("pk", flat=True)) == expected
        assert stochelo.get_telemetry().fallback_executions == 0
    assert list(rows.filter(weight=1).values_list("pk", flat=True)) == expected


@pytest.mark.parametrize("text", ["abc", '東京 "quoted" \\ \n🚲'])
def test_key_text_plain_string_remains_usable_on_sqlite(sqlite_aliases, text):
    stock, unified = sqlite_aliases
    _clear_tables(stock)
    parent = W14Parent.objects.using(stock).create(name="parent")
    target = W14Target.objects.using(stock).create(parent=parent, snapshot={"value": text})
    with stochelo.patch_django(), stochelo.direct_driver():
        qs = W14Target.objects.using(unified).annotate(key=KT("snapshot__value"))
        assert qs.get(key=text).pk == target.pk
        assert list(qs.filter(key__in=[text, "1"]).values_list("pk", flat=True)) == [target.pk]


def test_subquery_kt_and_lookups_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_subquery_kt_suite(stock_alias, stock_alias, is_unified=False)
    _run_subquery_kt_suite(stock_alias, uni_alias, is_unified=True)


def test_subquery_kt_and_lookups_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_subquery_kt_suite(stock_alias, stock_alias, is_unified=False)
    _run_subquery_kt_suite(stock_alias, uni_alias, is_unified=True)


# =============================================================================
# 2. Temporal and DurationField arithmetic (+, -, *, /)
# =============================================================================


def _seed_schedule_data(alias: str) -> None:
    _clear_tables(alias)
    utc = datetime.timezone.utc
    W14Schedule.objects.using(alias).bulk_create(
        [
            W14Schedule(
                label="s1",
                start=datetime.datetime(2025, 3, 10, 8, 0, 0, tzinfo=utc),
                end=datetime.datetime(2025, 3, 12, 14, 30, 0, tzinfo=utc),
                day_start=datetime.date(2025, 3, 10),
                day_end=datetime.date(2025, 3, 15),
                clock_start=datetime.time(8, 15, 0),
                clock_end=datetime.time(11, 45, 30),
                estimated_time=datetime.timedelta(hours=2, minutes=30),
                bonus_time=datetime.timedelta(minutes=45),
                factor_int=3,
                factor_float=1.5,
                factor_dec=Decimal("0.50"),
            ),
            W14Schedule(
                label="s2",
                start=datetime.datetime(2025, 6, 1, 22, 15, 30, 250000, tzinfo=utc),
                end=datetime.datetime(2025, 6, 2, 1, 15, 30, 750000, tzinfo=utc),
                day_start=datetime.date(2025, 6, 1),
                day_end=datetime.date(2025, 6, 4),
                clock_start=datetime.time(14, 0, 0),
                clock_end=datetime.time(16, 30, 0),
                estimated_time=datetime.timedelta(days=1, hours=4),
                bonus_time=datetime.timedelta(hours=1),
                factor_int=2,
                factor_float=2.0,
                factor_dec=Decimal("2.00"),
            ),
            W14Schedule(
                label="s3_nulls",
                start=None,
                end=datetime.datetime(2025, 7, 1, 12, 0, 0, tzinfo=utc),
                day_start=None,
                day_end=datetime.date(2025, 7, 1),
                clock_start=None,
                clock_end=datetime.time(9, 0, 0),
                estimated_time=None,
                bonus_time=datetime.timedelta(minutes=30),
                factor_int=None,
                factor_float=None,
                factor_dec=None,
            ),
        ]
    )


def _run_temporal_duration_suite(stock_alias: str, test_alias: str, *, is_unified: bool) -> None:
    _seed_schedule_data(stock_alias)
    delta_2d = datetime.timedelta(days=2)
    delta_90m = datetime.timedelta(hours=1, minutes=30)
    delta_5h = datetime.timedelta(hours=5)

    queries = [
        # DateTime +/- timedelta (both operand orders) and DateTime +/- DurationField
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                dt_plus_lit=F("start") + delta_90m,
                lit_plus_dt=delta_90m + F("start"),
                dt_minus_lit=F("end") - delta_2d,
                dt_plus_dur=F("start") + F("estimated_time"),
                dur_plus_dt=F("estimated_time") + F("start"),
                dt_minus_dur=F("end") - F("estimated_time"),
            )
            .values_list(
                "label",
                "dt_plus_lit",
                "lit_plus_dt",
                "dt_minus_lit",
                "dt_plus_dur",
                "dur_plus_dt",
                "dt_minus_dur",
            )
            .order_by("id")
        ),
        # Date +/- timedelta (both orders) and Date +/- DurationField
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                d_plus=F("day_start") + delta_2d,
                lit_plus_d=delta_2d + F("day_start"),
                d_minus=F("day_end") - delta_2d,
                d_plus_dur=ExpressionWrapper(
                    F("day_start") + F("estimated_time"), output_field=DateField()
                ),
            )
            .values_list("label", "d_plus", "lit_plus_d", "d_minus", "d_plus_dur")
            .order_by("id")
        ),
        # DateTime - DateTime, Date - Date, Time - Time -> DurationField
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                dt_diff=F("end") - F("start"),
                d_diff=F("day_end") - F("day_start"),
                t_diff=F("clock_end") - F("clock_start"),
            )
            .values_list("label", "dt_diff", "d_diff", "t_diff")
            .order_by("id")
        ),
        # DurationField +/- DurationField / timedelta, and * / scalars (int, float, Decimal, F)
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                dur_add=F("estimated_time") + F("bonus_time"),
                dur_sub=F("estimated_time") - F("bonus_time"),
                dur_add_lit=F("estimated_time") + delta_5h,
                lit_sub_dur=delta_2d - F("estimated_time"),
                dur_mul_i=ExpressionWrapper(F("estimated_time") * 2, output_field=DurationField()),
                i_mul_dur=ExpressionWrapper(3 * F("bonus_time"), output_field=DurationField()),
                dur_mul_f=ExpressionWrapper(F("estimated_time") * 1.5, output_field=DurationField()),
                f_mul_dur=ExpressionWrapper(0.5 * F("estimated_time"), output_field=DurationField()),
                dur_mul_d=ExpressionWrapper(
                    F("estimated_time") * Decimal("0.5"), output_field=DurationField()
                ),
                dur_div_i=ExpressionWrapper(F("estimated_time") / 2, output_field=DurationField()),
                dur_div_f=ExpressionWrapper(F("estimated_time") / 0.5, output_field=DurationField()),
                dur_mul_col=ExpressionWrapper(
                    F("estimated_time") * F("factor_int"), output_field=DurationField()
                ),
                col_mul_dur=ExpressionWrapper(
                    F("factor_float") * F("estimated_time"), output_field=DurationField()
                ),
                dur_div_col=ExpressionWrapper(
                    F("estimated_time") / F("factor_int"), output_field=DurationField()
                ),
            )
            .values_list(
                "label",
                "dur_add",
                "dur_sub",
                "dur_add_lit",
                "lit_sub_dur",
                "dur_mul_i",
                "i_mul_dur",
                "dur_mul_f",
                "f_mul_dur",
                "dur_mul_d",
                "dur_div_i",
                "dur_div_f",
                "dur_mul_col",
                "col_mul_dur",
                "dur_div_col",
            )
            .order_by("id")
        ),
        # NULL propagation with typed Value(None, output_field=DurationField())
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                null_add=F("start") + Value(None, output_field=DurationField()),
                null_mul=ExpressionWrapper(
                    F("estimated_time") * Value(None, output_field=IntegerField()),
                    output_field=DurationField(),
                ),
            )
            .values_list("label", "null_add", "null_mul")
            .order_by("id")
        ),
        # filter() and exclude() with temporal/duration expressions (including NULL rows)
        lambda a: list(
            W14Schedule.objects.using(a)
            .filter(end__gt=F("start") + delta_2d)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Schedule.objects.using(a)
            .exclude(end__gt=F("start") + delta_2d)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Schedule.objects.using(a)
            .filter(day_end__gt=F("day_start") + delta_2d)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Schedule.objects.using(a)
            .filter(start__gt=F("day_start") + delta_5h)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(span=F("end") - F("start"))
            .filter(span__gte=datetime.timedelta(days=1))
            .values_list("label", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(
                doubled=ExpressionWrapper(F("estimated_time") * 2, output_field=DurationField())
            )
            .exclude(doubled__gt=datetime.timedelta(hours=10))
            .values_list("label", flat=True)
            .order_by("id")
        ),
    ]

    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True, expect_direct_wire=is_unified)

    # Unwrapped DurationField * int in annotate() must preserve Django's FieldError
    with stochelo.patch_django():
        with pytest.raises(FieldError):
            list(W14Schedule.objects.using(test_alias).annotate(bad=F("estimated_time") * 2))

    # update() with temporal/duration expressions (direct and annotated)
    def run_updates(a: str):
        _seed_schedule_data(a)
        n1 = W14Schedule.objects.using(a).update(
            start=F("start") + delta_90m,
            end=F("end") - delta_5h,
            estimated_time=F("estimated_time") * 2,
        )
        n2 = (
            W14Schedule.objects.using(a)
            .annotate(shifted_day=F("day_start") + delta_2d)
            .filter(label="s1")
            .update(day_start=F("shifted_day"))
        )
        rows = list(
            W14Schedule.objects.using(a)
            .values_list("label", "start", "end", "day_start", "estimated_time")
            .order_by("id")
        )
        return (n1, n2, rows)

    assert not stochelo.is_installed()
    stock_upd = run_updates(stock_alias)
    _seed_schedule_data(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        n1 = W14Schedule.objects.using(test_alias).update(
            start=F("start") + delta_90m,
            end=F("end") - delta_5h,
            estimated_time=F("estimated_time") * 2,
        )
        n2 = (
            W14Schedule.objects.using(test_alias)
            .annotate(shifted_day=F("day_start") + delta_2d)
            .filter(label="s1")
            .update(day_start=F("shifted_day"))
        )
        snap = stochelo.get_telemetry()
    native_rows = list(
        W14Schedule.objects.using(stock_alias)
        .values_list("label", "start", "end", "day_start", "estimated_time")
        .order_by("id")
    )
    _assert_equal((n1, n2, native_rows), stock_upd)
    assert snap.native_executions == 2, f"expected 2 native updates on {test_alias}, got {snap}"
    assert snap.fallback_executions == 0, f"unexpected fallback on updates on {test_alias}: {snap}"


def test_sqlite_fractional_cast_stays_in_original_second(sqlite_aliases):
    stock, unified = sqlite_aliases
    _clear_tables(stock)
    start = datetime.datetime(2025, 11, 2, 8, 59, 57, 999998, tzinfo=datetime.timezone.utc)
    W14Schedule.objects.using(stock).create(
        label="boundary", start=start, estimated_time=datetime.timedelta(microseconds=-2000001)
    )
    expected = start.replace(second=55, microsecond=999000)

    with stochelo.patch_django(), stochelo.direct_driver():
        shifted = F("start") + F("estimated_time")
        rows = W14Schedule.objects.using(unified).annotate(
            stamp=Cast(shifted, models.DateTimeField()),
            clock=Cast(shifted, models.TimeField()),
        )
        assert rows.values_list("stamp", "clock").get() == (expected, expected.time())
        assert rows.aggregate(first=models.Min("stamp"), last=models.Max("clock")) == {
            "first": expected,
            "last": expected.time(),
        }


@pytest.mark.parametrize("engine", [0, 1])
def test_postgres_async_duration_aggregates(pg_aliases, engine):
    standard = pg_aliases[0]
    alias = pg_aliases[engine]
    _seed_schedule_data(standard)
    fallback = datetime.timedelta(microseconds=-3)
    metrics = {
        "first": models.Min("span"),
        "last": models.Max("estimated_time", default=fallback),
        "total": models.Sum("estimated_time", distinct=True),
        "mean": models.Avg("span", filter=Q(factor_int__gte=2), default=fallback),
        "typed": models.Sum(Cast("estimated_time", DurationField())),
    }

    def rows(db):
        return W14Schedule.objects.using(db).annotate(span=F("end") - F("start")).order_by("id")

    def windows(db):
        return rows(db).annotate(
            rolling=Window(models.Avg("estimated_time"), order_by="id")
        ).values_list("rolling", flat=True)

    baseline = rows(standard)
    expected = [
        baseline.aggregate(**metrics),
        baseline[1:].aggregate(**metrics),
        baseline.filter(start=None).aggregate(**metrics),
        baseline.none().aggregate(**metrics),
    ]
    rolling = list(windows(standard))

    async def fetch():
        async with stochelo.aatomic(using=alias):
            query = rows(alias)
            for selected, result in zip(
                [query, query[1:], query.filter(start=None), query.none()], expected
            ):
                assert await selected.aaggregate(**metrics) == result
            assert [value async for value in windows(alias)] == rolling

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        asyncio.run(fetch())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


def test_sqlite_duration_aggregates(sqlite_aliases):
    standard = sqlite_aliases[0]
    _seed_schedule_data(standard)

    def grouped(alias):
        rows = W14Schedule.objects.using(alias).values("factor_int").annotate(
            total=models.Sum("estimated_time", default=datetime.timedelta(microseconds=-3)),
            mean=models.Avg(Cast("bonus_time", DurationField())),
            shortest=models.Min(F("end") - F("start")),
            longest=models.Max("estimated_time"),
        )
        return list(rows.order_by("factor_int"))

    expected = grouped(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            stochelo.reset_telemetry()
            assert grouped(alias) == expected
            assert stochelo.get_telemetry().fallback_executions == 0


def test_temporal_and_duration_arithmetic_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_temporal_duration_suite(stock_alias, stock_alias, is_unified=False)
    _run_temporal_duration_suite(stock_alias, uni_alias, is_unified=True)


def test_temporal_and_duration_arithmetic_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_temporal_duration_suite(stock_alias, stock_alias, is_unified=False)
    _run_temporal_duration_suite(stock_alias, uni_alias, is_unified=True)


# =============================================================================
# 3. Trunc(..., tzinfo=...) and Extract(..., tzinfo=...) with explicit tzinfo
# =============================================================================


def _seed_tz_data(alias: str) -> None:
    _clear_tables(alias)
    utc = datetime.timezone.utc
    W14Schedule.objects.using(alias).bulk_create(
        [
            W14Schedule(
                label="summer_melb",
                start=datetime.datetime(2025, 1, 15, 13, 45, 22, tzinfo=utc),
                day_start=datetime.date(2025, 1, 15),
            ),
            W14Schedule(
                label="winter_melb",
                start=datetime.datetime(2025, 7, 15, 23, 30, 5, tzinfo=utc),
                day_start=datetime.date(2025, 7, 15),
            ),
            W14Schedule(
                label="year_boundary",
                start=datetime.datetime(2024, 12, 31, 18, 15, 0, tzinfo=utc),
                day_start=datetime.date(2024, 12, 31),
            ),
            W14Schedule(
                label="null_dt",
                start=None,
                day_start=None,
            ),
        ]
    )


def _run_tzinfo_trunc_extract_suite(stock_alias: str, test_alias: str, *, is_unified: bool) -> None:
    _seed_tz_data(stock_alias)
    tz_cases = [
        ZoneInfo("Australia/Melbourne"),
        ZoneInfo("America/Los_Angeles"),
        ZoneInfo("Asia/Ust-Nera"),
        ZoneInfo("Etc/GMT+10"),
        datetime.timezone.utc,
        datetime.timezone(datetime.timedelta(hours=5, minutes=30)),
        datetime.timezone(datetime.timedelta(hours=-4)),
    ]

    for tz in tz_cases:
        _compare_pair(
            stock_alias,
            test_alias,
            lambda a, tz=tz: list(
                W14Schedule.objects.using(a)
                .annotate(
                    t_yr=TruncYear("start", tzinfo=tz),
                    t_mo=TruncMonth("start", tzinfo=tz),
                    t_dy=TruncDay("start", tzinfo=tz),
                    t_hr=TruncHour("start", tzinfo=tz),
                    t_min=Trunc("start", "minute", tzinfo=tz),
                    t_date=TruncDate("start", tzinfo=tz),
                    t_time=TruncTime("start", tzinfo=tz),
                    e_yr=ExtractYear("start", tzinfo=tz),
                    e_iyr=ExtractIsoYear("start", tzinfo=tz),
                    e_dy=ExtractDay("start", tzinfo=tz),
                    e_hr=ExtractHour("start", tzinfo=tz),
                    e_min=ExtractMinute("start", tzinfo=tz),
                    e_wd=Extract("start", "week_day", tzinfo=tz),
                )
                .values_list(
                    "label",
                    "t_yr",
                    "t_mo",
                    "t_dy",
                    "t_hr",
                    "t_min",
                    "t_date",
                    "t_time",
                    "e_yr",
                    "e_iyr",
                    "e_dy",
                    "e_hr",
                    "e_min",
                    "e_wd",
                )
                .order_by("id")
            ),
            expect_native=True,
            expect_direct_wire=is_unified,
        )

    # Filter and exclude on explicit-tzinfo Trunc / Extract annotations
    melb = ZoneInfo("Australia/Melbourne")
    la = ZoneInfo("America/Los_Angeles")
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(melb_yr=Extract("start", "year", tzinfo=melb))
            .filter(melb_yr=2025)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        expect_native=True,
        expect_direct_wire=is_unified,
    )
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(melb_hr=ExtractHour("start", tzinfo=melb))
            .filter(melb_hr=5)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        expect_native=True,
        expect_direct_wire=is_unified,
    )
    # ExtractYear with explicit tzinfo filtered by direct literal preserves Django YearLookup parity
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(melb_yr=ExtractYear("start", tzinfo=melb))
            .filter(melb_yr=2025)
            .values_list("label", flat=True)
            .order_by("id")
        ),
        expect_native=False,
        expect_direct_wire=False,
    )
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(
            W14Schedule.objects.using(a)
            .annotate(la_day=TruncDate("start", tzinfo=la))
            .exclude(la_day=datetime.date(2024, 12, 31))
            .values_list("label", flat=True)
            .order_by("id")
        ),
        expect_native=True,
        expect_direct_wire=is_unified,
    )

    # Dynamic timezone.override reusing the same QuerySet definition
    def run_dynamic_override(a: str):
        base_qs = (
            W14Schedule.objects.using(a)
            .annotate(hr=ExtractHour("start"), day=TruncDay("start"))
            .values_list("label", "hr", "day")
            .order_by("id")
        )
        with timezone.override("Australia/Melbourne"):
            r_melb = list(base_qs)
        with timezone.override("America/Los_Angeles"):
            r_la = list(base_qs)
        return (r_melb, r_la)

    _compare_pair(
        stock_alias,
        test_alias,
        run_dynamic_override,
        expect_native=True,
        expect_direct_wire=is_unified,
    )

    # Non-DateTimeField with tzinfo must preserve Django's ValueError
    with stochelo.patch_django():
        with pytest.raises(ValueError, match="tzinfo can only be used with DateTimeField"):
            list(W14Schedule.objects.using(test_alias).annotate(x=Trunc("day_start", "day", tzinfo=melb)))
        with pytest.raises(ValueError, match="tzinfo can only be used with DateTimeField"):
            list(W14Schedule.objects.using(test_alias).annotate(x=TruncDay("day_start", tzinfo=melb)))
        with pytest.raises(ValueError, match="tzinfo can only be used with DateTimeField"):
            list(W14Schedule.objects.using(test_alias).annotate(x=ExtractYear("day_start", tzinfo=melb)))
        with pytest.raises(ValueError):
            list(W14Schedule.objects.using(test_alias).annotate(x=ExtractHour("day_start", tzinfo=melb)))


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup", ["year", "iso_year"])
def test_year_bounds_follow_execution_timezone(env, lookup, request):
    standard, native = request.getfixturevalue(env)

    def boundary(year):
        if lookup == "iso_year":
            start = datetime.datetime.fromisocalendar(year, 1, 1)
        else:
            start = datetime.datetime(year, 1, 1)
        return start.replace(hour=2, tzinfo=datetime.timezone.utc)

    def scenario(alias):
        _clear_tables(alias)
        rows = W14Schedule.objects.using(alias)
        rows.bulk_create(
            [
                W14Schedule(label="early", start=boundary(2021)),
                W14Schedule(label="late", start=boundary(2022)),
            ]
        )
        with timezone.override("UTC"):
            selected = rows.filter(**{f"start__{lookup}": 2021})
            assert list(selected.values_list("label", flat=True)) == ["early"]
        with timezone.override("America/Toronto"):
            assert list(selected.values_list("label", flat=True)) == ["late"]
            both = rows.filter(start__year=2021, start__iso_year=2021)
            assert list(both.values_list("label", flat=True)) == (["late"] if lookup == "year" else [])
            assert selected.update(factor_int=1) == 1
            assert rows.get(factor_int=1).label == "late"
            assert selected.delete()[0] == 1
            assert rows.get().label == "early"

    scenario(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("extract", [ExtractYear, ExtractIsoYear])
def test_year_annotation_validates_bounds_before_update(env, extract, request):
    standard, native = request.getfixturevalue(env)

    def scenario(alias):
        _seed_tz_data(alias)
        rows = W14Schedule.objects.using(alias)
        years = rows.alias(yr=extract("start"))
        with pytest.raises(ValueError):
            years.filter(yr__gt=0).update(factor_int=1)
        assert not rows.filter(factor_int=1).exists()
        with pytest.raises(ValueError):
            rows.annotate(yr=extract("day_start")).filter(yr="10000").count()
        assert years.filter(yr__gte=2025.5).count() == years.filter(yr__gte=2025).count()
        assert years.filter(yr__lt=2025.5).count() == years.filter(yr__lt=2025).count()

    scenario(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("source", ["day_start", "start"])
def test_truncated_date_preserves_sql_type_in_expressions(env, source, request):
    standard, native = request.getfixturevalue(env)
    _seed_tz_data(standard)

    def scenario(alias):
        dates = W14Schedule.objects.using(alias).annotate(
            period=TruncMonth(source, output_field=DateField())
        )
        rows = list(dates.order_by("id").values_list("period", flat=True))
        assert all(type(d) is datetime.date or d is None for d in rows)
        bounds = dates.aggregate(first=models.Min("period"), last=models.Max("period"))
        text = dates.alias(rendered=Cast("period", CharField()))
        with transaction.atomic(using=alias):
            changed = text.filter(rendered__contains=":").update(factor_int=88)
            transaction.set_rollback(True, using=alias)
        return changed, bounds, rows

    expected = scenario(standard)
    with stochelo.patch_django():
        assert scenario(standard) == expected
        with stochelo.direct_driver():
            assert scenario(native) == expected


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("mode", ["sync", "async", "atomic"])
def test_direct_queries_use_each_database_timezone(pg_aliases, engine, mode):
    standard, _ = pg_aliases
    _seed_tz_data(standard)
    local = "w14_pg_local"
    _register_alias(local, {**_pg_cfg(engine), "TIME_ZONE": "Asia/Kathmandu"})

    def dates(alias):
        return (
            W14Schedule.objects.using(alias)
            .annotate(
                day=Cast("start", DateField()),
                year=TruncYear(TruncHour("start")),
            )
            .order_by("id")
            .values_list("day", "year")
        )

    async def read(alias):
        if mode == "atomic":
            async with stochelo.aatomic(using=alias):
                return [day async for day in dates(alias)]
        return [day async for day in dates(alias)]

    try:
        expected = {alias: list(dates(alias)) for alias in (standard, local)}
        assert expected[standard] != expected[local]
        with stochelo.patch_django(), stochelo.direct_driver():
            for alias in (standard, local, standard, local):
                rows = list(dates(alias)) if mode == "sync" else asyncio.run(read(alias))
                _assert_equal(rows, expected[alias])
    finally:
        connections[local].close()
        del connections[local]
        connections.databases.pop(local, None)


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("use_tz, db_zone", [(True, "America/Los_Angeles"), (True, None), (False, None)])
def test_pg_datetime_in_async_transaction(pg_aliases, engine, use_tz, db_zone):
    standard, _ = pg_aliases
    _seed_tz_data(standard)
    instant = datetime.datetime(2025, 11, 2, 9, 30, tzinfo=datetime.timezone.utc)
    event = W14Schedule.objects.using(standard).create(label="fold", start=instant)
    alias = "w14_pg_datetime"
    _register_alias(alias, {**_pg_cfg(engine), "TIME_ZONE": db_zone})
    metrics = {"first": models.Min("start"), "last": models.Max("midnight"), "rows": Count("pk")}

    def rows():
        return W14Schedule.objects.using(alias).annotate(midnight=Cast("day_start", DateTimeField()))

    async def read():
        async with stochelo.aatomic(using=alias):
            query = rows()
            await query.filter(pk=event.pk).aupdate(label="pending")
            current = await query.aget(label="pending")
            _assert_equal(current.start, expected[-1][0])
            values = [row async for row in query.values_list("start", "midnight")]
            _assert_equal(values, expected)
            _assert_equal(await query.aaggregate(**metrics), expected_metrics)
            raise RuntimeError("rollback")

    try:
        with override_settings(USE_TZ=use_tz, TIME_ZONE="America/Los_Angeles"), timezone.override("Asia/Tokyo"):
            expected = list(rows().values_list("start", "midnight"))
            expected_metrics = rows().aggregate(**metrics)
            with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError) as exc:
                asyncio.run(read())
            assert str(exc.value) == "rollback"
            assert rows().get(pk=event.pk).label == "fold"
    finally:
        connections[alias].close()
        del connections[alias]
        connections.databases.pop(alias, None)


@pytest.mark.parametrize(
    "shape",
    [
        "window",
        "filtered",
        "subquery",
        "group",
        "slice",
        "distinct",
        "distinct_group",
        "group_alias",
        "distinct_alias",
        "replace_group",
        "replace_window",
        "replace_slice",
        "wrapped_slice",
        "wrapped_group",
        "wrapped_duration",
        "wrapped_auto",
        "wrapped_window",
        "wrapped_distinct",
        "wrapped_empty",
    ],
)
def test_async_aggregate_over_subquery(pg_aliases, shape):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def query(alias):
        rows = W14Schedule.objects.using(alias).order_by()
        if shape == "wrapped_slice":
            selected = rows.filter(factor_int__gte=2).order_by("id")[:2]
            return selected, {
                "total": Coalesce(models.Sum(F("factor_int") + 4), 11) + 7,
                "rows": Count("*"),
            }
        if shape == "wrapped_duration":
            selected = rows.order_by("id")[:2]
            return selected, {"span": models.Max("start") - models.Min("start")}
        if shape == "wrapped_auto":
            grouped = rows.values("factor_int").annotate(item=models.Sum("id"))
            return grouped, {"magnitude": Abs(models.Sum("item"))}
        if shape == "wrapped_group":
            groups = rows.values("factor_int").annotate(item=Count("id")).filter(item__gt=0)
            return groups, {"spread": models.Max("item") - models.Min("item")}
        if shape == "wrapped_window":
            ranked = rows.annotate(item=Window(Lag("factor_int"), order_by="id"))
            return ranked.filter(item__gt=0), {"last": Coalesce(models.Max("item"), 9)}
        if shape == "wrapped_distinct":
            selected = rows.values("factor_int").distinct()
            return selected, {"total": Count("factor_int") + 2}
        if shape == "wrapped_empty":
            return rows.order_by("id")[:0], {"total": Count("*") + 5}
        if shape == "window":
            return rows.annotate(item=Window(Lag("start"), order_by="id")), {"first": models.Min("item")}
        if shape == "filtered":
            ranked = rows.annotate(item=Window(Lag("factor_int"), order_by="id"))
            return ranked.filter(item__gte=2), {"total": models.Sum(F("item") + 1)}
        if shape == "subquery":
            previous = rows.filter(pk__lt=OuterRef("pk")).order_by("-pk").values("start")[:1]
            return rows.annotate(item=Subquery(previous)), {"last": models.Max("item")}
        if shape == "group":
            grouped = rows.values("factor_int").annotate(item=Count("start")).filter(item__gt=0)
            return grouped, {"total": models.Sum("item", filter=Q(factor_int__gt=1), default=9)}
        if shape == "slice":
            return rows.order_by("id")[1:3], {"total": models.Sum("factor_dec", default=Decimal("3.50"))}
        if shape == "group_alias":
            grouped = rows.values("factor_int").annotate(item=Count("id"))
            return grouped, {"total": models.Sum("item"), "factor_int": models.Max("factor_int")}
        if shape == "replace_group":
            grouped = rows.values("factor_int").annotate(item=Count("id")).filter(item__gt=0)
            return grouped, {"item": Count("factor_int")}
        if shape == "replace_window":
            ranked = rows.annotate(item=Window(Lag("factor_int"), order_by="id")).values("item")
            return ranked, {"item": Count("id")}
        if shape == "replace_slice":
            sliced = rows.annotate(item=F("factor_int") + 1).order_by("id")[1:]
            return sliced, {"item": models.Max("factor_dec")}
        if shape == "distinct_alias":
            grouped = rows.annotate(item=Window(Count("id"))).values("factor_int", "item")
            return grouped.distinct(), {"factor_int": Count("*")}
        if shape == "distinct_group":
            grouped = rows.annotate(item=Count("id")).values("item").order_by("id").distinct()
            return grouped, {"rows": Count("*")}
        return rows.values("factor_int").distinct(), {"rows": Count("*"), "total": models.Sum("factor_int")}

    stock, metrics = query(standard)
    before = stock.aggregate(**metrics)
    if shape in {"distinct_group", "distinct_alias"}:
        expected = {next(iter(metrics)): len(stock)}
    else:
        expected = before

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows, expressions = query(alias)
            stochelo.reset_async_wire_telemetry()
            _assert_equal(await rows.aaggregate(**expressions), expected)
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 1
            if shape == "slice":
                await W14Schedule.objects.using(alias).filter(label="s2").aupdate(factor_dec=Decimal("9.25"))
                _assert_equal(await rows.aaggregate(**expressions), {"total": Decimal("9.25")})
            raise RuntimeError("rollback")

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            with pytest.raises(RuntimeError) as exc:
                asyncio.run(read(alias))
            assert str(exc.value) == "rollback"
    _assert_equal(stock.aggregate(**metrics), before)


@pytest.mark.parametrize(
    "predicate",
    [
        Q(previous=3) | Q(factor_int__isnull=True),
        ~(Q(previous=3) | Q(factor_int=3)),
        ~(Q(previous=2) & Q(factor_int__lt=3)),
        ~(~(Q(previous=3) & Q(factor_int__lte=2)) | ~(Q(label="s2") & Q(previous=3))),
        Q(previous=3) | Q(factor_int__gt=F("factor_float") + 1),
        Q(previous=2) | Q(start__month=3),
        Q(previous=2) | Q(factor_int__gte=Coalesce("factor_int", 0)),
    ],
)
def test_window_filter_mixed_columns(pg_aliases, predicate):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def rows(alias):
        return (
            W14Schedule.objects.using(alias)
            .annotate(previous=Window(Lag("factor_int"), order_by="id"))
            .filter(predicate)
            .order_by("id")
        )

    expected = list(rows(standard).values_list("label", flat=True))
    summary = rows(standard).aggregate(total=models.Sum("previous"))

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            stochelo.reset_async_wire_telemetry()
            labels = rows(alias).values_list("label", flat=True)
            assert [label async for label in labels] == expected
            assert await rows(alias).acount() == len(expected)
            assert await rows(alias).aaggregate(total=models.Sum("previous")) == summary
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 3

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize("distinct_first", [False, True])
def test_distinct_window_selection(pg_aliases, distinct_first):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def rows(alias):
        events = W14Schedule.objects.using(alias).annotate(size=Window(Count("id")))
        if distinct_first:
            events = events.distinct()
        values = events.filter(size__gt=1).values_list("size", flat=True)
        return values if distinct_first else values.distinct()

    expected = rows(standard).order_by()
    ordered = rows(standard).order_by("id")[1:]
    expected_values = list(expected)
    ordered_values = list(ordered)
    assert expected_values == [3]
    assert ordered_values == [3, 3]
    total = rows(standard).order_by().aggregate(total=models.Sum("size"))

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            values = rows(alias).order_by()
            sliced = values.order_by("id")[1:]
            stochelo.reset_async_wire_telemetry()
            assert await values.acount() == len(expected_values)
            assert await sliced.acount() == len(ordered_values)
            assert await sliced.aexists() == bool(ordered_values)
            assert await values.aaggregate(total=models.Sum("size")) == total
            assert [v async for v in values] == expected_values
            assert [v async for v in sliced] == ordered_values
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 6

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


def test_distinct_window_hidden_columns(sqlite_aliases):
    standard, native = sqlite_aliases
    _seed_schedule_data(standard)

    def rows(alias):
        events = W14Schedule.objects.using(alias).order_by()
        return (
            events.annotate(previous=Window(Lag("factor_int"), order_by="id"), marker=Value(1))
            .filter(previous__gt=0)
            .values_list("marker", flat=True)
            .distinct()
        )

    expected = list(rows(standard))
    assert expected == [1, 1]
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert rows(native).count() == len(expected)
        assert list(rows(native)) == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_window_filter_excludes_empty_list(sqlite_aliases):
    standard, native = sqlite_aliases
    _seed_schedule_data(standard)

    def labels(alias):
        rows = W14Schedule.objects.using(alias).annotate(
            previous=Window(Lag("factor_int"), order_by="id")
        )
        return list(rows.exclude(previous__in=[]).values_list("label", flat=True))

    with pytest.raises(FullResultSet):
        labels(standard)
    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(FullResultSet):
        labels(native)


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("subquery", [False, True])
def test_resolved_aggregate_regroups_values_after_uninstall(request, env, subquery):
    standard, native = request.getfixturevalue(env)
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def scores(alias):
        rows = W14Schedule.objects.using(alias)
        selected = rows.filter(label__in=["s1", "s2"])
        if subquery:
            selected = rows.filter(pk__in=selected.values("pk"))
        return (
            selected.annotate(n=Count("id"), hits=Count("id", filter=Q(label="s1")))
            .values("factor_int", "n", "hits")
            .annotate(score=F("n") + F("hits"))
            .values_list("factor_int", "score")
        )

    expected = list(scores(standard))
    assert expected == [(3, 3)]
    with stochelo.patch_django(), stochelo.direct_driver():
        pending = scores(native)
        assert pending._native_plan is not None
        eager = list(pending.all())
    assert list(pending) == expected
    assert eager == expected


def test_grouped_values_projection_in_transaction(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def query(alias):
        grouped = W14Schedule.objects.using(alias).values("factor_int").annotate(n=Count("id"))
        return grouped.values_list("id", "n")

    stock = query(standard)
    expected = list(stock.order_by("id"))
    assert stock.count() == 3
    assert len(list(stock[2:])) == 1
    assert stock.distinct()[2:].exists()
    assert stock.values("factor_int", "n").count() == 2

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            projected = query(alias)
            assert [item async for item in projected.order_by("id")] == expected
            assert await projected.acount() == 3
            assert await projected[2:].aexists()
            assert not await projected[3:].aexists()
            assert await projected.distinct()[2:].aexists()
            assert await projected.values("factor_int", "n").acount() == 2
            assert await projected.aaggregate(total=models.Sum("n")) == {"total": 3}

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("key, value", [("factor_int", 3), ("bucket", 1)])
def test_subqueries_in_aggregate_filters_do_not_replay_grouping(request, env, key, value, monkeypatch):
    import stochelo.patch as patch

    standard, native = request.getfixturevalue(env)
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def source(alias):
        rows = W14Schedule.objects.using(alias)
        matches = rows.filter(pk=OuterRef("pk"), label="s1")
        rows = rows.annotate(matched=models.Exists(matches))
        if key == "bucket":
            rows = rows.annotate(
                bucket=models.Case(models.When(factor_int=3, then=Value(1)), default=Value(0))
            )
        return rows.values(key)

    def group(rows):
        return rows.annotate(
            total=Count("id"),
            hits=Count("id", filter=Q(matched=True)),
            amount=Coalesce(models.Sum("factor_int", filter=Q(matched=True)), Value(0)),
        ).order_by(key)

    expected = list(group(source(standard)))
    assert {key: value, "total": 2, "hits": 1, "amount": 3} in expected
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = source(native)
        built = []
        original = patch._build_django_query_from_native

        def observe(qs, **kwargs):
            built.append(qs.model)
            return original(qs, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(patch, "_build_django_query_from_native", observe)
            grouped = group(rows)
            assert grouped._native_plan is not None
            assert list(grouped) == expected
            assert not built
        assert list(grouped.all()) == expected


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
def test_where_subquery_does_not_replay_grouping(request, env, monkeypatch):
    import stochelo.patch as patch

    standard, native = request.getfixturevalue(env)
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def grouped(alias):
        rows = W14Schedule.objects.using(alias)
        matches = rows.filter(label__in=["s1", "s2"]).values("pk")
        return rows.filter(pk__in=matches).values("factor_int").annotate(n=Count("id"))

    def project(qs):
        return qs.filter(n__gt=1).values("n", "factor_int")

    expected = list(project(grouped(standard)))
    assert expected == [{"n": 2, "factor_int": 3}]
    with stochelo.patch_django(), stochelo.direct_driver():
        source = grouped(native)
        built = []
        original = patch._build_django_query_from_native

        def observe(qs, **kwargs):
            built.append(qs.model)
            return original(qs, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(patch, "_build_django_query_from_native", observe)
            result = project(source)
            assert result._native_plan is not None
            assert result._native_plan.has_subquery()
            assert list(result) == expected
            assert not built
        assert list(source.filter(n__gt=1).values_list("n", flat=True)) == [2]


@pytest.mark.parametrize("env", ["sqlite_aliases", "pg_aliases"])
def test_correlated_group_projection(request, env):
    standard, native = request.getfixturevalue(env)
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def read(alias):
        rows = W14Schedule.objects.using(alias)
        inner = rows.filter(pk=OuterRef("pk")).values("factor_int")[:1]
        grouped = rows.values("factor_int").annotate(n=Count("id"))
        projected = grouped.annotate(value=Subquery(inner))
        return (
            sorted(row["n"] for row in projected.all()),
            projected[2:].exists(),
            projected.values("factor_int", "n").count(),
            grouped.filter(n__lte=Subquery(inner)).count(),
            grouped.filter(n__lte=F("factor_int") + Subquery(inner)).count(),
            grouped.filter(n__lte=Subquery(inner) + 1).count(),
        )

    expected = read(standard)
    assert expected == ([1, 1, 1], False, 2, 2, 1, 1)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert read(native) == expected


def test_correlated_group_having_in_transaction(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = W14Schedule.objects.using(alias)
            inner = rows.filter(pk=OuterRef("pk")).values("factor_int")[:1]
            grouped = rows.values("factor_int").annotate(n=Count("id"))
            assert await grouped.filter(n__lte=Subquery(inner)).acount() == 2
            assert await grouped.filter(n__lte=F("factor_int") + Subquery(inner)).acount() == 1
            assert not await grouped.annotate(value=Subquery(inner))[2:].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


def test_outer_reference_group_in_inner_query(sqlite_aliases):
    standard, native = sqlite_aliases
    _seed_schedule_data(standard)

    def exists(alias):
        rows = W14Schedule.objects.using(alias)
        inner = rows.annotate(outer=OuterRef("pk")).values("outer").annotate(n=Count("id"))
        return rows.filter(pk__in=Subquery(inner.values("id"))).exists()

    assert exists(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert exists(native)


@pytest.mark.parametrize(
    "condition, exclude",
    [
        (Q(n__gte=2) | Q(label="s2"), False),
        (~(Q(n__gte=2) & Q(label="s2")), False),
        (Q(n__lt=2, label="s1"), True),
        (Q(n__gt=F("id")), False),
        (Q(n__gte=2) | Q(label__in=[]), False),
        (Q(factor_int__gte=F("n")), False),
        (Q(factor_int__lt=F("n") + 2), True),
        (Q(id__lte=Count("id")) | Q(factor_int__isnull=True), False),
        (Q(factor_dec__gte=F("n")), False),
        (Q(n__gt=F("factor_dec")), False),
    ],
)
def test_mixed_having_group_columns(pg_aliases, condition, exclude):
    standard, native = pg_aliases
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def rows(alias):
        grouped = W14Schedule.objects.using(alias).values("factor_int").annotate(n=Count("id"))
        result = grouped.exclude(condition) if exclude else grouped.filter(condition)
        return result.order_by("factor_int", "n")

    expected = rows(standard)
    total = expected.aggregate(total=models.Sum("n"))
    values = list(expected)

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            grouped = rows(alias)
            assert await grouped.acount() == len(values)
            assert await grouped.aexists() == bool(values)
            assert await grouped.aaggregate(total=models.Sum("n")) == total
            assert [item async for item in grouped] == values

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize(
    "condition",
    [
        Q(factor_dec__lt=F("factor_int")),
        Q(factor_int=F("factor_dec")),
        ~Q(factor_float__gte=F("factor_dec")),
        Q(factor_dec__gte=F("factor_float")),
    ],
)
def test_decimal_field_comparison_in_transaction(pg_aliases, condition):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def labels(alias):
        rows = W14Schedule.objects.using(alias).filter(condition)
        return rows.order_by("label").values_list("label", flat=True)

    expected = list(labels(standard))

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert await labels(alias).acount() == len(expected)
            assert [label async for label in labels(alias)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


def test_regroup_preserves_having_columns(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)
    W14Schedule.objects.using(standard).filter(label="s2").update(factor_int=3)

    def rows(alias):
        grouped = W14Schedule.objects.using(alias).values("day_start").annotate(n=Count("id"))
        filtered = grouped.filter(Q(n__gte=1) | Q(day_start__isnull=True))
        return filtered.values("factor_int").annotate(first=models.Min("id")).order_by("first")

    expected = list(rows(standard))
    assert len(expected) == 3

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert await rows(alias).acount() == len(expected)
            assert [item async for item in rows(alias)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            asyncio.run(read(alias))


def test_replaced_annotation_used_for_ordering(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def rows(alias):
        return W14Schedule.objects.using(alias).annotate(item=Count("id")).order_by("item")[:2]

    expected = {"item": len(rows(standard))}
    assert expected == {"item": 2}
    with stochelo.patch_django(), stochelo.direct_driver():
        assert rows(native).aggregate(item=Count("id")) == expected
        assert asyncio.run(rows(native).aaggregate(item=Count("id"))) == expected


def test_aggregate_over_hidden_grouping_key(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)

    def masked(alias):
        rows = W14Schedule.objects.using(alias).order_by()
        return rows.values("factor_int").annotate(item=Count("id")).values("item")

    rows = W14Schedule.objects.using(standard).order_by()
    rows.filter(factor_int__isnull=True).update(factor_int=3)
    keys = rows.values_list("factor_int", flat=True).distinct()
    expected = {"total": sum(keys)}
    assert expected == {"total": 5}
    with stochelo.patch_django(), stochelo.direct_driver():
        assert masked(native).aggregate(total=models.Sum("factor_int")) == expected
        assert asyncio.run(masked(native).aaggregate(total=models.Sum("factor_int"))) == expected


def test_sliced_async_aggregate_preserves_field_errors(pg_aliases):
    standard, native = pg_aliases
    _seed_schedule_data(standard)
    metrics = {"factor_int": models.Max("id"), "total": models.Sum("factor_int")}
    with pytest.raises(FieldError) as stock:
        W14Schedule.objects.using(standard).all()[:2].aggregate(**metrics)
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(FieldError) as patched:
            asyncio.run(W14Schedule.objects.using(native).all()[:2].aaggregate(**metrics))
    assert str(patched.value) == str(stock.value)


def test_truncated_date_in_async_aggregates(pg_aliases):
    standard, native = pg_aliases
    _seed_tz_data(standard)

    def dates(alias):
        return W14Schedule.objects.using(alias).annotate(
            month=TruncMonth("day_start"),
            local_day=TruncDay("start", output_field=DateField()),
        )

    metrics = {
        "first": models.Min("month"),
        "last": models.Max("local_day"),
        "ordinary": models.Min("day_start"),
    }
    expected = dates(standard).aggregate(**metrics)
    expected_rows = list(dates(standard).order_by("id").values_list("month", "local_day"))

    async def fetch():
        async with stochelo.aatomic(using=native):
            query = dates(native)
            _assert_equal(await query.aaggregate(**metrics), expected)
            rows = [row async for row in query.order_by("id").values_list("month", "local_day")]
            _assert_equal(rows, expected_rows)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(fetch())


@pytest.mark.parametrize(
    "expression",
    [
        Window(models.Sum(ExtractHour("estimated_time")), order_by="id"),
        Window(FirstValue(ExtractHour("estimated_time")), order_by="id"),
        Window(Lag("factor_int", default=ExtractHour("estimated_time")), order_by="id"),
        Window(Rank(), partition_by=[Round("factor_float", -1)], order_by="id"),
        Window(Rank(), order_by=[Round("factor_float", -1)]),
    ],
)
def test_sqlite_window_expression_validation(sqlite_aliases, expression):
    def rows(alias):
        return list(W14Schedule.objects.using(alias).annotate(result=expression))

    with pytest.raises(ValueError) as expected:
        rows(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            with pytest.raises(ValueError) as actual:
                rows(alias)
            assert str(actual.value) == str(expected.value)


@pytest.mark.parametrize(
    "total",
    [
        models.Sum(ExtractHour("estimated_time"), default=3),
        Coalesce(models.Sum(Round("factor_int", -1)), Value(5)),
        Count("id", filter=Q(factor_int__lt=Round("factor_int", -1))),
    ],
)
def test_empty_sqlite_aggregate_expression_validation(sqlite_aliases, total):
    def totals(alias):
        schedules = W14Schedule.objects.using(alias)
        return schedules.none().aggregate(result=total)

    with pytest.raises(ValueError) as expected:
        totals(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            with CaptureQueriesContext(connections[alias]) as queries:
                with pytest.raises(ValueError) as actual:
                    totals(alias)
                assert str(actual.value) == str(expected.value)
                empty = W14Schedule.objects.using(alias).filter(pk__in=[])
                assert empty.aggregate(result=models.Sum("factor_int", default=3)) == {"result": 3}
            assert len(queries) == 0


@pytest.mark.parametrize("empty_lookup", [True, False])
def test_sqlite_empty_filter_compilation_order(sqlite_aliases, empty_lookup):
    def empty(qs):
        return qs.filter(pk__in=[]) if empty_lookup else qs.none()

    def scenario(alias):
        schedules = W14Schedule.objects.using(alias)
        rounded = Round("factor_int", -1)
        invalid = schedules.filter(factor_int__lt=rounded)
        with pytest.raises(ValueError) as exc:
            empty(invalid).aggregate(total=models.Sum("factor_int"))
        skipped = empty(schedules).filter(factor_int__lt=rounded)
        return (
            str(exc.value),
            skipped.count(),
            skipped.exists(),
            list(skipped),
            skipped.aggregate(total=models.Sum("factor_int", default=2)),
            empty(schedules.order_by(rounded)).aggregate(total=Count("pk")),
        )

    expected = scenario(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            with CaptureQueriesContext(connections[alias]) as queries:
                assert scenario(alias) == expected
            assert len(queries) == 0


def test_sqlite_empty_lookup_precedes_later_keyword(sqlite_aliases):
    def rows(alias):
        return list(W14Target.objects.using(alias).filter(snapshot__contains={"a": 1}, pk__in=[]))

    assert rows(sqlite_aliases[0]) == []
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            assert rows(alias) == []


def test_sqlite_sliced_count_validates_selected_annotation(sqlite_aliases):
    def count(alias):
        rows = W14Schedule.objects.using(alias).annotate(rounded=Round("factor_int", -1))
        return rows[:2].count()

    with pytest.raises(ValueError) as expected:
        count(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            with pytest.raises(ValueError) as actual:
                count(alias)
            assert str(actual.value) == str(expected.value)


def test_sqlite_count_exists_ignore_unused_expressions(sqlite_aliases):
    _seed_schedule_data(sqlite_aliases[0])

    def scenario(alias):
        rows = W14Schedule.objects.using(alias)
        invalid = Round("factor_int", -1)
        projected = rows.values(rounded=invalid)
        ordered = rows.order_by(invalid)
        return (
            projected.count(),
            projected[:2].exists(),
            ordered.count(),
            ordered[:2].exists(),
            projected.none().count(),
            ordered.none().exists(),
        )

    expected = scenario(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            stochelo.reset_telemetry()
            assert scenario(alias) == expected
            assert stochelo.get_telemetry().fallback_executions == 0


def test_sqlite_count_exists_distinguish_grouping_expressions(sqlite_aliases):
    _seed_schedule_data(sqlite_aliases[0])

    def scenario(alias):
        rows = W14Schedule.objects.using(alias)
        invalid = Round("factor_int", -1)
        grouped = rows.annotate(total=models.Sum(invalid))
        windowed = rows.annotate(total=Window(models.Sum(invalid)))
        kept = rows.annotate(rounded=invalid, total=Count("pk"))
        with pytest.raises(ValueError) as exc:
            kept.exists()
        return grouped.count(), grouped.exists(), windowed[:2].count(), str(exc.value)

    expected = scenario(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            assert scenario(alias) == expected
            stochelo.reset_telemetry()
            rows = W14Schedule.objects.using(alias).annotate(total=Count("id"))
            assert rows.count() == expected[0]
            assert rows.exists()
            assert stochelo.get_telemetry().fallback_executions == 0


def test_sqlite_window_filter_validation(sqlite_aliases):
    def rows(alias):
        count = Count("id", filter=Q(snapshot__contains={"a": 1}))
        return list(W14Target.objects.using(alias).annotate(result=Window(count)))

    with pytest.raises(NotSupportedError) as expected:
        rows(sqlite_aliases[0])
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in sqlite_aliases:
            with pytest.raises(NotSupportedError) as actual:
                rows(alias)
            assert str(actual.value) == str(expected.value)


def test_trunc_extract_tzinfo_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_tzinfo_trunc_extract_suite(stock_alias, stock_alias, is_unified=False)
    _run_tzinfo_trunc_extract_suite(stock_alias, uni_alias, is_unified=True)


def test_trunc_extract_tzinfo_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_tzinfo_trunc_extract_suite(stock_alias, stock_alias, is_unified=False)
    _run_tzinfo_trunc_extract_suite(stock_alias, uni_alias, is_unified=True)


# =============================================================================
# 4. Sliced expressions (F("name")[:3], Expression[start:stop])
# =============================================================================


def _seed_sliced_data(alias: str) -> None:
    _clear_tables(alias)
    p1 = W14Parent.objects.using(alias).create(name="abcdefghij", body="0123456789xyz", score=1)
    p2 = W14Parent.objects.using(alias).create(name="Short", body="hello world", score=2)
    p3 = W14Parent.objects.using(alias).create(name="WXYZ1234", body="trailing", score=3)
    W14Target.objects.using(alias).create(parent=p1, position=1, label="abc_match")
    W14Target.objects.using(alias).create(parent=p2, position=1, label="Sho_match")
    W14Target.objects.using(alias).create(parent=p3, position=1, label="other")


def _run_sliced_suite(stock_alias: str, test_alias: str, *, is_unified: bool) -> None:
    _seed_sliced_data(stock_alias)

    queries = [
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                lo=Lower(F("name")),
                up_sub=Upper(Substr(F("name"), 2, 5)),
            )
            .annotate(
                s_prefix=F("name")[:3],
                s_suffix=F("name")[3:],
                s_mid=F("name")[2:5],
                s_all=F("name")[:],
                s_idx0=F("name")[0],
                s_idx4=F("name")[4],
                s_empty=F("name")[2:2],
                s_oob=F("name")[50:60],
                s_nested1=F("name")[:6][:4],
                s_nested2=F("name")[1:][:3],
                s_nested3=F("name")[1:8][2:5],
                s_text=F("body")[:6],
                s_lower=F("lo")[:4],
                s_upper_sub=F("up_sub")[:3],
            )
            .values_list(
                "name",
                "s_prefix",
                "s_suffix",
                "s_mid",
                "s_all",
                "s_idx0",
                "s_idx4",
                "s_empty",
                "s_oob",
                "s_nested1",
                "s_nested2",
                "s_nested3",
                "s_text",
                "s_lower",
                "s_upper_sub",
            )
            .order_by("id")
        ),
        # filter() and exclude() with Sliced
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(pref=F("name")[:3])
            .filter(pref="abc")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(name__startswith=F("name")[:2])
            .values_list("name", flat=True)
            .order_by("id")
        ),
        # Sliced annotation inside Subquery and exclude()
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(
                first_lbl_prefix=Subquery(
                    W14Target.objects.using(a)
                    .filter(parent=OuterRef("pk"))
                    .annotate(p=F("label")[:3])
                    .order_by("position", "id")
                    .values("p")[:1]
                )
            )
            .values_list("name", "first_lbl_prefix")
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .annotate(pref=F("name")[:3])
            .exclude(pref="abc")
            .values_list("name", flat=True)
            .order_by("id")
        ),
    ]

    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True, expect_direct_wire=is_unified)

    # update() and Model.save(update_fields=...) with Sliced expressions
    def run_write_flow(a: str):
        _seed_sliced_data(a)
        upd_count = (
            W14Parent.objects.using(a)
            .filter(score=1)
            .update(name=F("name")[:4], body=F("body")[2:8])
        )
        obj = W14Parent.objects.using(a).get(score=2)
        obj.name = F("name")[:3]
        obj.save(update_fields=["name"])
        obj.refresh_from_db(using=a)
        all_rows = list(
            W14Parent.objects.using(a).values_list("score", "name", "body").order_by("score")
        )
        return (upd_count, obj.name, all_rows)

    assert not stochelo.is_installed()
    stock_res = run_write_flow(stock_alias)

    _seed_sliced_data(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        upd_count = (
            W14Parent.objects.using(test_alias)
            .filter(score=1)
            .update(name=F("name")[:4], body=F("body")[2:8])
        )
        obj = W14Parent.objects.using(test_alias).get(score=2)
        obj.name = F("name")[:3]
        obj.save(update_fields=["name"])
        saved_name_after_save = obj.name
        obj.refresh_from_db(using=test_alias)
        snap = stochelo.get_telemetry()
    native_rows = list(
        W14Parent.objects.using(stock_alias).values_list("score", "name", "body").order_by("score")
    )
    _assert_equal((upd_count, obj.name, native_rows), stock_res)
    if connections[test_alias].features.can_return_columns_from_insert:
        assert saved_name_after_save == "Sho"
    assert snap.native_executions >= 3, f"expected native executions on {test_alias}, got {snap}"
    assert snap.fallback_executions == 0, f"unexpected fallback on sliced writes on {test_alias}: {snap}"

    # Invalid slice bounds must raise Django's ValueError
    with stochelo.patch_django():
        with pytest.raises(ValueError):
            _ = F("name")[-1:]
        with pytest.raises(ValueError):
            _ = F("name")[0:4:2]
        with pytest.raises(ValueError):
            _ = F("name")[5:2]
        with pytest.raises(ValueError):
            _ = F("name")[-2]


def test_sliced_expressions_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_sliced_suite(stock_alias, stock_alias, is_unified=False)
    _run_sliced_suite(stock_alias, uni_alias, is_unified=True)


def test_sliced_expressions_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_sliced_suite(stock_alias, stock_alias, is_unified=False)
    _run_sliced_suite(stock_alias, uni_alias, is_unified=True)


# =============================================================================
# 5. UUIDField hyphenless and hyphenated pattern lookups
# =============================================================================


def _seed_uuid_data(alias: str) -> None:
    _clear_tables(alias)
    W14Parent.objects.using(alias).bulk_create(
        [
            W14Parent(name="u_a", code_uid=U_A, pat="550e8400-e29b", score=1),
            W14Parent(name="u_b", code_uid=U_B, pat="34564789", score=2),
            W14Parent(name="u_c", code_uid=U_C, pat="AABBCCDDEEFF", score=3),
            W14Parent(name="u_null", code_uid=None, pat="550e8400", score=4),
        ]
    )


def _run_uuid_lookup_suite(stock_alias: str, test_alias: str, *, is_unified: bool) -> None:
    _seed_uuid_data(stock_alias)

    queries = [
        # Literal hyphenated and hyphenless lookups
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__iexact=str(U_A).upper())
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__iexact=U_A.hex.upper())
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__contains="550e8400-e29b")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__contains="550e8400e29b")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__icontains="E29B-41D4")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__icontains="E29B41D4")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__startswith="abcdef12-3456")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__istartswith="ABCDEF123456")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__endswith="8899-aabbccddeeff")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__iendswith="8899AABBCCDDEEFF")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__regex=r"^550e8400.*440000$")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__iregex=r"^ABCDEF12.*5678$")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        # Expression RHS on UUIDField (F, Concat, Subquery)
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__contains=F("pat"))
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__icontains=F("pat"))
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(code_uid__iendswith=F("pat"))
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(
                code_uid__startswith=Concat(Value("550e8400"), Value("-e29b"), output_field=CharField())
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .filter(
                code_uid__icontains=Subquery(
                    W14Parent.objects.using(a).filter(score=1).values("pat")[:1]
                )
            )
            .values_list("name", flat=True)
            .order_by("id")
        ),
        # exclude() 3VL with NULL code_uid row
        lambda a: list(
            W14Parent.objects.using(a)
            .exclude(code_uid__icontains="550e8400-e29b")
            .values_list("name", flat=True)
            .order_by("id")
        ),
        lambda a: list(
            W14Parent.objects.using(a)
            .exclude(code_uid__icontains=F("pat"))
            .values_list("name", flat=True)
            .order_by("id")
        ),
    ]

    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True, expect_direct_wire=is_unified)


def test_uuid_pattern_lookups_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_uuid_lookup_suite(stock_alias, stock_alias, is_unified=False)
    _run_uuid_lookup_suite(stock_alias, uni_alias, is_unified=True)


def test_uuid_pattern_lookups_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_uuid_lookup_suite(stock_alias, stock_alias, is_unified=False)
    _run_uuid_lookup_suite(stock_alias, uni_alias, is_unified=True)
