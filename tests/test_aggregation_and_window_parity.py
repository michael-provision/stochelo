"""Parity tests for extended native aggregates (StdDev, Variance, AnyValue,
standard aggregate Func), Random, Extract over DurationField, and window
expressions across SQLite and live PostgreSQL 18.
"""

import asyncio
import datetime
from decimal import Decimal
import math
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-agg-window-parity",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import DatabaseError, NotSupportedError, connections, models, transaction
from django.db.models import (
    Aggregate,
    Avg,
    Case,
    Count,
    DecimalField,
    Exists,
    F,
    FloatField,
    Func,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    RowRange,
    StdDev,
    Subquery,
    Sum,
    Value,
    ValueRange,
    Variance,
    When,
    Window,
    WindowFrameExclusion,
)
from django.db.models.functions import (
    Cast,
    Coalesce,
    DenseRank,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractMinute,
    ExtractSecond,
    FirstValue,
    Greatest,
    Lag,
    LastValue,
    Lead,
    Lower,
    Now,
    Random,
    Rank,
    RowNumber,
    TruncDate,
)
from django.db.models.lookups import Exact
import pytest

try:
    from django.db.models.aggregates import AnyValue
except ImportError:
    AnyValue = None

import stochelo


class AwpPublisher(models.Model):
    name = models.CharField(max_length=64)
    base_offset = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_awp_publisher"
        ordering = ["id"]


class AwpBook(models.Model):
    publisher = models.ForeignKey(
        AwpPublisher, on_delete=models.CASCADE, related_name="books"
    )
    title = models.CharField(max_length=64)
    pages = models.IntegerField()
    rating = models.FloatField()
    price = models.DecimalField(max_digits=8, decimal_places=2)
    bonus = models.IntegerField(null=True)
    active = models.BooleanField(default=True)
    pubdate = models.DateField()
    published_at = models.DateTimeField()
    release_time = models.TimeField()
    token = models.UUIDField()
    elapsed = models.DurationField()
    meta = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_awp_book"
        ordering = ["id"]


class AwpReview(models.Model):
    book = models.ForeignKey(AwpBook, on_delete=models.CASCADE, related_name="reviews")
    score = models.FloatField()
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_awp_review"
        ordering = ["id"]


class CustomPyAggregate(Aggregate):
    function = "SUM"
    name = "CustomPyAggregate"

    def as_sql(self, compiler, connection, **extra_context):
        sql, params = super().as_sql(compiler, connection, **extra_context)
        return f"({sql} + 1)", params


class CustomStdDev(StdDev):
    def as_sql(self, compiler, connection, **extra_context):
        sql, params = super().as_sql(compiler, connection, **extra_context)
        return f"COALESCE({sql}, 0.0)", params


class CustomAggFunc(Func):
    function = "COUNT"
    contains_aggregate = True

    def as_sql(self, compiler, connection, **extra_context):
        sql, params = super().as_sql(compiler, connection, **extra_context)
        return f"({sql} + 2)", params


ALL_MODELS = (AwpPublisher, AwpBook, AwpReview)
ALL_TABLES = tuple(m._meta.db_table for m in ALL_MODELS)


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
        connections[alias].close()
    except Exception:
        pass
    try:
        del connections._connections.__dict__[alias]
    except Exception:
        pass


def _drop_tables(alias: str, is_pg: bool) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in reversed(ALL_TABLES):
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}"{suffix}')


def _seed_data(alias: str) -> dict:
    p1 = AwpPublisher.objects.using(alias).create(name="North Press", base_offset=10)
    p2 = AwpPublisher.objects.using(alias).create(name="South House", base_offset=20)
    p3 = AwpPublisher.objects.using(alias).create(name="Empty Ink", base_offset=30)

    b1 = AwpBook.objects.using(alias).create(
        publisher=p1,
        title="Compilers",
        pages=200,
        rating=4.5,
        price=Decimal("25.00"),
        bonus=10,
        active=True,
        pubdate=datetime.date(2020, 5, 10),
        published_at=datetime.datetime(2020, 5, 10, 9, 30, 15),
        release_time=datetime.time(9, 30, 15),
        token=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        elapsed=datetime.timedelta(days=365, hours=23, minutes=39, seconds=59, microseconds=999802),
        meta={"tier": "gold", "ed": 1},
    )
    b2 = AwpBook.objects.using(alias).create(
        publisher=p1,
        title="Databases",
        pages=400,
        rating=3.5,
        price=Decimal("45.50"),
        bonus=None,
        active=True,
        pubdate=datetime.date(2022, 8, 20),
        published_at=datetime.datetime(2022, 8, 20, 14, 15, 45),
        release_time=datetime.time(14, 15, 45),
        token=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        elapsed=datetime.timedelta(days=12, hours=4, minutes=5, seconds=6, microseconds=123456),
        meta={"tier": "silver", "ed": 2},
    )
    b3 = AwpBook.objects.using(alias).create(
        publisher=p1,
        title="Networks",
        pages=600,
        rating=5.0,
        price=Decimal("60.25"),
        bonus=30,
        active=False,
        pubdate=datetime.date(2024, 1, 15),
        published_at=datetime.datetime(2024, 1, 15, 18, 0, 0),
        release_time=datetime.time(18, 0, 0),
        token=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        elapsed=datetime.timedelta(days=-366, seconds=1200, microseconds=198),
        meta=None,
    )
    b4 = AwpBook.objects.using(alias).create(
        publisher=p2,
        title="Algorithms",
        pages=350,
        rating=4.0,
        price=Decimal("32.00"),
        bonus=15,
        active=True,
        pubdate=datetime.date(2021, 11, 3),
        published_at=datetime.datetime(2021, 11, 3, 12, 45, 30),
        release_time=datetime.time(12, 45, 30),
        token=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        elapsed=datetime.timedelta(days=250, hours=1, minutes=2, seconds=3),
        meta={"tier": "bronze", "ed": 1},
    )
    b5 = AwpBook.objects.using(alias).create(
        publisher=p2,
        title="Data Structures",
        pages=450,
        rating=4.2,
        price=Decimal("38.00"),
        bonus=25,
        active=True,
        pubdate=datetime.date(2021, 11, 3),
        published_at=datetime.datetime(2021, 11, 3, 12, 45, 30),
        release_time=datetime.time(12, 45, 30),
        token=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        elapsed=datetime.timedelta(days=250, hours=1, minutes=2, seconds=3),
        meta={"tier": "bronze", "ed": 1},
    )

    AwpReview.objects.using(alias).create(book=b1, score=5.0, verified=True)
    AwpReview.objects.using(alias).create(book=b1, score=4.0, verified=False)
    AwpReview.objects.using(alias).create(book=b2, score=3.0, verified=True)
    AwpReview.objects.using(alias).create(book=b4, score=4.5, verified=True)
    AwpReview.objects.using(alias).create(book=b5, score=4.8, verified=True)

    return {"publishers": (p1, p2, p3), "books": (b1, b2, b3, b4, b5)}


@pytest.fixture(scope="module")
def sqlite_env(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("awp_sqlite") / "awp.sqlite3")
    stock_alias = "awp_sqlite_stock"
    uni_alias = "awp_sqlite_uni"
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    _drop_tables(stock_alias, is_pg=False)
    with connections[stock_alias].schema_editor() as se:
        for m in ALL_MODELS:
            se.create_model(m)
    seed = _seed_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


@pytest.fixture(scope="module")
def pg_env():
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    stock_alias = "awp_pg_stock"
    uni_alias = "awp_pg_uni"
    base_cfg = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": host,
        "PORT": port,
        "USER": user,
        "PASSWORD": password,
    }
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.postgresql", **base_cfg})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.postgresql", **base_cfg})
    try:
        connections[stock_alias].ensure_connection()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    _drop_tables(stock_alias, is_pg=True)
    with connections[stock_alias].schema_editor() as se:
        for m in ALL_MODELS:
            se.create_model(m)
    seed = _seed_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        _drop_tables(stock_alias, is_pg=True)
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


def _values_close(a, b, rel_tol=1e-9, abs_tol=1e-6) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, Decimal) and isinstance(b, Decimal):
        return abs(a - b) <= Decimal("0.000001")
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=rel_tol, abs_tol=abs_tol)
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_values_close(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_values_close(x, y) for x, y in zip(a, b))
    return a == b


def _assert_parity(fn, stock_alias: str, native_alias: str, *, expect_native: bool = True):
    assert not stochelo.is_installed()
    stock_res = fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_res = fn(native_alias)
        snap = stochelo.get_telemetry()
    assert _values_close(native_res, stock_res), f"native={native_res!r} != stock={stock_res!r}"
    if expect_native:
        assert snap.fallback_executions == 0, (
            f"Expected 0 fallbacks, got {snap.fallback_executions}: {snap.fallback_reasons}"
        )
        assert snap.native_executions >= 1
    else:
        assert snap.fallback_executions >= 1
    return native_res


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_decimal_subclasses_use_the_field_value_in_filters_and_defaults(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    class Price(Decimal):
        def is_finite(self):
            raise AssertionError("DecimalField validates a normalized Decimal")

    price = Price("25.00")

    def read(alias):
        books = AwpBook.objects.using(alias)
        return (
            books.filter(price=price).count(),
            books.filter(price__in=[price]).count(),
            books.filter(price__range=(price, price)).count(),
            books.alias(cost=F("price") + 0).filter(cost=price).count(),
            books.aggregate(value=Max("price", filter=Q(price=price))),
            books.filter(pages=-1).aggregate(value=Max("price", default=price)),
        )

    result = _assert_parity(read, stock, unified)
    assert result == (1, 1, 1, 1, {"value": Decimal("25.00")}, {"value": Decimal("25.00")})


def _run_stddev_variance_suite(
    stock_alias: str, native_alias: str, *, is_pg: bool
) -> None:
    for agg_cls in (StdDev, Variance):
        for field in ("pages", "rating", "price"):
            for sample in (False, True):
                _assert_parity(
                    lambda a, c=agg_cls, f=field, s=sample: AwpBook.objects.using(a).aggregate(
                        c(f, sample=s)
                    ),
                    stock_alias,
                    native_alias,
                )

    for agg_cls in (StdDev, Variance):
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(
                val=c("pages", filter=Q(active=True))
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(
                val=c("pages", filter=~Q(title="Networks"))
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(val=c("pages", filter=Q())),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(
                val=c("pages", filter=Q(pk__in=[]))
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(
                val=c(
                    "pages",
                    filter=Exists(
                        AwpReview.objects.using(a).filter(book=OuterRef("pk"), verified=True)
                    ),
                )
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a)
            .filter(pages__gt=10000)
            .aggregate(
                unset=c("pages"),
                zero=c("pages", default=0),
                num=c("pages", default=21),
                dec_default=c("pages", default=Decimal("4.5")),
                expr_def=c("pages", default=Value(5) * Value(7)),
                price_def=c("price", default=Decimal("1.25")),
                price_int_def=c("price", default=0),
                price_float_def=c("price", default=2.5),
                price_expr_def=c("price", default=Value(3) + Value(4)),
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a, c=agg_cls: AwpBook.objects.using(a).aggregate(
                compound=c(F("pages") * 2),
                cased=c(Case(When(active=True, then=F("pages")), default=Value(0))),
                coalesced=c(Coalesce("bonus", Value(5))),
                scaled=c("pages") * Value(2.0),
                wrapped=Coalesce(c("pages", sample=True, filter=Q(pages__gt=10000)), Value(99.0)),
                as_dec=c("pages", output_field=DecimalField()),
                as_flt=c("price", output_field=FloatField()),
                as_int=c("pages", output_field=IntegerField()),
                agg_def=c("pages", filter=Q(pages__gt=10000), default=Avg("pages")),
            ),
            stock_alias,
            native_alias,
        )

    def _pub_qs(alias: str):
        qs = AwpPublisher.objects.using(alias)
        if not is_pg:
            qs = qs.filter(books__isnull=False)
        return qs

    _assert_parity(
        lambda a: list(
            _pub_qs(a)
            .annotate(
                sd_pop=StdDev("books__pages"),
                sd_samp=StdDev("books__pages", sample=True, default=Value(-1.0)),
                var_pop=Variance("books__price", default=Decimal("0.00")),
                sd_offset=StdDev("books__pages", sample=True, default=F("base_offset")),
                sd_filtered=StdDev(
                    "books__pages",
                    filter=Q(books__reviews__verified=True),
                    default=0,
                ),
            )
            .order_by("id")
            .values("name", "sd_pop", "sd_samp", "var_pop", "sd_offset", "sd_filtered")
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            _pub_qs(a)
            .annotate(sd=StdDev("books__pages"))
            .filter(sd__gt=10.0)
            .order_by("-sd")
            .values_list("name", "sd")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            _pub_qs(a)
            .annotate(sd=StdDev("books__pages"))
            .filter(sd__gt=10.0)
            .order_by("name")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            AwpPublisher.objects.using(a)
            .annotate(
                sub_sd=Subquery(
                    AwpBook.objects.using(a)
                    .filter(publisher=OuterRef("pk"))
                    .values("publisher")
                    .annotate(sd=StdDev("pages"))
                    .values("sd")[:1]
                )
            )
            .order_by("id")
            .values("name", "sub_sd")
        ),
        stock_alias,
        native_alias,
    )


def _run_any_value_suite(stock_alias: str, native_alias: str) -> None:
    if AnyValue is None:
        pytest.skip("AnyValue requires Django 6.0+")
    if not connections[stock_alias].features.supports_any_value:
        return

    from django.db.models.expressions import RawSQL

    _assert_parity(
        lambda a: AwpBook.objects.using(a).filter(title="Algorithms").aggregate(
            sample=AnyValue(RawSQL("pages", [], output_field=models.TextField()))
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            AwpBook.objects.using(a)
            .filter(title="Algorithms")
            .values("publisher_id")
            .annotate(
                av_int=AnyValue("pages"),
                av_flt=AnyValue("rating"),
                av_dec=AnyValue("price"),
                av_str=AnyValue("title"),
                av_bool=AnyValue("active"),
                av_date=AnyValue("pubdate"),
                av_dt=AnyValue("published_at"),
                av_time=AnyValue("release_time"),
                av_uuid=AnyValue("token"),
                av_dur=AnyValue("elapsed"),
                av_json=AnyValue("meta"),
            )
            .values(
                "av_int",
                "av_flt",
                "av_dec",
                "av_str",
                "av_bool",
                "av_date",
                "av_dt",
                "av_time",
                "av_uuid",
                "av_dur",
                "av_json",
            )
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            AwpBook.objects.using(a)
            .values(bucket=Greatest("pages", 400))
            .annotate(pub_year=AnyValue("pubdate__year"))
            .filter(bucket=600)
            .values_list("pub_year", flat=True)
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            AwpBook.objects.using(a)
            .values(bucket=Greatest("pages", 500))
            .annotate(
                rev_cnt=Count("reviews"),
                pages_per_review=AnyValue("bucket")
                / Cast(Coalesce("rev_cnt", Value(1)) + Value(1), FloatField()),
            )
            .values_list("pages_per_review", flat=True)
            .order_by("pages_per_review")
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            AwpPublisher.objects.using(a)
            .annotate(
                av_title=AnyValue(
                    "books__title",
                    filter=Q(books__rating__gte=4.8),
                    default="none",
                ),
                av_date=AnyValue(
                    "books__pubdate",
                    filter=Q(books__rating__gte=9.0),
                    default=datetime.date(2000, 1, 1),
                ),
                av_expr_date=AnyValue(
                    "books__pubdate",
                    filter=Q(books__rating__gte=9.0),
                    default=TruncDate(Now()),
                ),
                av_json=AnyValue(
                    "books__meta",
                    filter=Q(books__rating__gte=9.0),
                    default={"empty": True},
                ),
            )
            .order_by("id")
            .values("name", "av_title", "av_date", "av_expr_date", "av_json")
        ),
        stock_alias,
        native_alias,
    )

    _assert_parity(
        lambda a: list(
            AwpBook.objects.using(a)
            .values("publisher_id")
            .annotate(
                av_exists=AnyValue(
                    "pages",
                    filter=Exists(
                        AwpReview.objects.using(a).filter(
                            book=OuterRef("pk"), verified=True
                        )
                    ),
                    default=0,
                ),
            )
            .filter(publisher__name="South House", title="Algorithms")
            .values("publisher_id", "av_exists")
        ),
        stock_alias,
        native_alias,
    )


def _run_agg_func_and_random_suite(stock_alias: str, native_alias: str) -> None:
    def _make_raw_count():
        expr = Func("books", function="COUNT")
        expr.contains_aggregate = True
        return expr

    def _make_raw_max():
        expr = Func("pages", function="MAX")
        expr.contains_aggregate = True
        return expr

    _assert_parity(
        lambda a: AwpPublisher.objects.using(a).aggregate(
            total_books=_make_raw_count(),
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: AwpPublisher.objects.using(a).none().aggregate(
            sum_off=Sum("base_offset"),
            total_books=_make_raw_count(),
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: AwpBook.objects.using(a).aggregate(max_p=_make_raw_max()),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            AwpPublisher.objects.using(a)
            .annotate(cnt=_make_raw_count())
            .order_by("id")
            .values_list("name", "cnt")
        ),
        stock_alias,
        native_alias,
        expect_native=False,
    )

    assert not stochelo.is_installed()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        rows = list(
            AwpBook.objects.using(native_alias)
            .annotate(rnd=Random())
            .values_list("title", "rnd")
        )
        snap = stochelo.get_telemetry()
    assert len(rows) == 5
    assert snap.fallback_executions == 0, snap.fallback_reasons
    assert snap.native_executions >= 1
    for _title, val in rows:
        assert isinstance(val, float)
        assert 0.0 <= val < 1.0


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("projected", [False, True])
def test_random_annotation_preserves_aggregate_groups(request, env, projected):
    stock, unified, _ = request.getfixturevalue(env)

    def rows(alias):
        publishers = AwpPublisher.objects.using(alias).annotate(rnd=Random())
        if projected:
            publishers = publishers.values("name", "rnd")
        return publishers.annotate(n=Count("books")).order_by("rnd")

    def snapshot(objects):
        data = [row if projected else vars(row) for row in objects]
        assert all(0 <= row["rnd"] < 1 for row in data)
        return sorted((row["name"], row["n"]) for row in data)

    expected = snapshot(rows(stock))
    assert [count for _, count in expected] == [0, 3, 2]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert snapshot(await stochelo.alist(rows(unified))) == expected
            assert await rows(unified).acount() == len(expected)
            assert not await rows(unified)[len(expected):].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(rows(unified)) == expected
        assert rows(unified).count() == len(expected)
        if env == "pg_env":
            asyncio.run(verify())


def test_random_annotation_preserves_aggregate_groups_without_columns(pg_env):
    stock, unified, _ = pg_env

    def rows(alias):
        return (
            AwpPublisher.objects.using(alias)
            .order_by()
            .values(rnd=Random())
            .annotate(n=Count("books"))
            .filter(n__gt=0)
        )

    assert rows(stock).count() == 1

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await rows(unified).acount() == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        assert rows(unified).count() == 1
        asyncio.run(verify())


def _run_window_suite(stock_alias: str, native_alias: str) -> None:
    _assert_parity(
        lambda a: list(
            AwpBook.objects.using(a)
            .annotate(
                rn=Window(
                    RowNumber(),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                ),
                rk=Window(
                    Rank(),
                    partition_by=[F("publisher_id")],
                    order_by=[F("rating").desc()],
                ),
                drk=Window(
                    DenseRank(),
                    partition_by=[Lower("publisher__name")],
                    order_by=[F("pages").asc()],
                ),
                prev_pages=Window(
                    Lag("pages", 1, default=0),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                ),
                next_pages=Window(
                    Lead("pages", 1, default=-1),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                ),
                first_title=Window(
                    FirstValue("title"),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                ),
                last_title=Window(
                    LastValue("title"),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                    frame=RowRange(start=None, end=None),
                ),
                rolling_sum=Window(
                    Sum("pages"),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                    frame=RowRange(start=-1, end=0),
                ),
                range_avg=Window(
                    Avg("pages"),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                    frame=ValueRange(start=None, end=0),
                ),
                excl_sum=Window(
                    Sum("pages"),
                    partition_by=[F("publisher_id")],
                    order_by=[F("pages").asc()],
                    frame=RowRange(
                        start=None,
                        end=None,
                        exclusion=WindowFrameExclusion.CURRENT_ROW,
                    ),
                ),
            )
            .order_by("id")
            .values(
                "title",
                "rn",
                "rk",
                "drk",
                "prev_pages",
                "next_pages",
                "first_title",
                "last_title",
                "rolling_sum",
                "range_avg",
                "excl_sum",
            )
        ),
        stock_alias,
        native_alias,
    )


def _run_fallback_and_error_suite(stock_alias: str, native_alias: str) -> None:
    _assert_parity(
        lambda a: AwpBook.objects.using(a).aggregate(custom=CustomPyAggregate("pages")),
        stock_alias,
        native_alias,
        expect_native=False,
    )
    _assert_parity(
        lambda a: AwpBook.objects.using(a).aggregate(custom=CustomStdDev("pages")),
        stock_alias,
        native_alias,
        expect_native=False,
    )
    _assert_parity(
        lambda a: AwpBook.objects.using(a).aggregate(custom=CustomAggFunc("pages")),
        stock_alias,
        native_alias,
        expect_native=False,
    )

    def _make_inst_override_func():
        f = Func("pages", function="COUNT")
        f.contains_aggregate = True
        f.as_sql = lambda compiler, connection, **kw: ("(COUNT(pages) + 3)", ())
        return f

    _assert_parity(
        lambda a: AwpBook.objects.using(a).aggregate(custom=_make_inst_override_func()),
        stock_alias,
        native_alias,
        expect_native=False,
    )

    def _assert_same_error(fn, expected_exc):
        assert not stochelo.is_installed()
        with pytest.raises(expected_exc):
            fn(stock_alias)
        with stochelo.patch_django():
            with pytest.raises(expected_exc):
                fn(native_alias)

    _assert_same_error(
        lambda a: list(AwpBook.objects.using(a).annotate(bad=StdDev(Sum("pages")))),
        FieldError,
    )
    _assert_same_error(
        lambda a: AwpBook.objects.using(a).aggregate(bad=StdDev(Sum("pages"))),
        DatabaseError,
    )
    _assert_same_error(
        lambda a: list(AwpBook.objects.using(a).filter(pages=StdDev("pages"))),
        DatabaseError,
    )
    _assert_same_error(
        lambda a: list(
            AwpBook.objects.using(a).annotate(bad=Extract("elapsed", "year"))
        ),
        ValueError,
    )


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_projected_distinct_combined_exists(pg_env, operation):
    stock, unified, seed = pg_env

    def query(alias):
        rows = AwpReview.objects.using(alias).order_by()
        left = rows.filter(score__gte=4).distinct()
        right = rows.filter(score__lt=5)
        return getattr(left, operation)(right).values_list("pk", flat=True).order_by("pk")

    expected = [bool(query(stock)[offset:]) for offset in (1, 20)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = query(unified)
            for offset, result in zip((1, 20), expected, strict=True):
                assert await rows[offset:].aexists() is result
            if operation == "union":
                count = await rows.acount()
                assert not await rows[count:].aexists()
                with pytest.raises(RuntimeError, match="roll back"):
                    async with stochelo.aatomic(using=unified):
                        await AwpReview.objects.using(unified).acreate(book_id=seed["books"][0].pk, score=7)
                        assert await rows[count:].aexists()
                        raise RuntimeError("roll back")
                assert not await rows[count:].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_distinct_aggregate_with_parameterized_ordering(pg_env):
    stock, unified, _ = pg_env

    def query(alias):
        publishers = AwpPublisher.objects.using(alias)
        return publishers.order_by(F("base_offset") + 3).distinct()[:1]

    def metric(alias):
        offsets = AwpPublisher.objects.using(alias).filter(name="pending").order_by().values("base_offset")
        return Count("base_offset", filter=Q(base_offset__in=offsets))

    expected = query(stock).aggregate(n=metric(stock))
    assert expected == {"n": 0}

    class Rollback(Exception):
        pass

    async def verify():
        assert await query(unified).aaggregate(n=metric(unified)) == expected
        rows = AwpPublisher.objects.using(unified)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=unified):
                await rows.acreate(name="pending", base_offset=-1000)
                assert await query(unified).aaggregate(n=metric(unified)) == {"n": 1}
                raise Rollback
        assert await query(unified).aaggregate(n=metric(unified)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("shape", ["slice", "distinct", "group"])
def test_async_empty_aggregate_filter_in_subquery(pg_env, shape):
    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias)
        if shape == "slice":
            return books.order_by("pk")[:2]
        if shape == "distinct":
            return books.distinct()
        return books.annotate(peak=Max("pages"))

    def metrics():
        return {
            "empty": {
                "matches": Count("pk", filter=Q(pk__in=[]), output_field=FloatField()),
                "total": Sum("pages"),
            },
            "predicate": {
                "matches": Count("pk", filter=Q(Exists(AwpBook.objects.none()))),
                "total": Sum("pages"),
            },
            "unmatched": {
                "matches": Count("pk", filter=Q(pages__lt=0), output_field=FloatField()),
                "total": Sum("pages"),
            },
            "default": {
                "matches": Sum("pages", filter=Q(pk__in=[]), default=5),
                "total": Sum("pages"),
            },
        }

    expected = {k: query(stock).aggregate(**v) for k, v in metrics().items()}
    assert expected["empty"] == {"matches": 0, "total": None}
    assert expected["unmatched"]["total"] > 0
    assert expected["default"]["total"] > 0

    async def verify():
        async with stochelo.aatomic(using=unified):
            for key, exprs in metrics().items():
                result = await query(unified).aaggregate(**exprs)
                assert result == expected[key]
                assert type(result["matches"]) is type(expected[key]["matches"])

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_combined_implicit_projection(request, env, operation):
    stock, unified, _ = request.getfixturevalue(env)

    def combined(alias, related):
        books = AwpBook.objects.using(alias).order_by()
        branch = books.select_related("publisher") if related else books.only("title")
        return getattr(branch, operation)(branch.filter(pages__gte=350)).order_by("pk")

    def projections(alias):
        rows = combined(alias, True)
        return rows.values(), rows.values_list(), rows[:2].values_list(named=True)

    expected = [list(rows) for rows in projections(stock)]
    assert len(expected[1][0]) > len(expected[0][0])

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(projections(unified), expected, strict=True):
                assert await stochelo.alist(rows) == result
            deferred = combined(unified, False)
            with pytest.raises(IndexError):
                await stochelo.alist(deferred.values())
            assert await stochelo.alist(deferred.none().values()) == []
            assert await stochelo.alist(deferred.values_list("pk", flat=True)) == keys

    with pytest.raises(IndexError):
        list(combined(stock, False).values())
    keys = list(combined(stock, False).values_list("pk", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(rows) for rows in projections(unified)] == expected
        with pytest.raises(IndexError):
            list(combined(unified, False).values())
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_empty_filter_in_having_preserves_matched_groups(request, env):
    stock, unified, seed = request.getfixturevalue(env)
    keys = [book.pk for book in seed["books"]]

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by("pk").values("pk")
        never = Q(pk__in=[]) & Q(active=True)
        counts = books.annotate(matches=Count("pk", filter=never))
        totals = books.annotate(total=Sum("price", filter=never))
        yield counts.filter(matches=0)
        yield counts.exclude(matches=0)
        yield counts.filter(matches__in=[0, 1])
        yield counts.filter(Q(matches__range=(0, 1)) | Q(pk=keys[-1]))
        yield totals.filter(total__isnull=True)
        yield totals.exclude(total=0)
        yield counts.alias(adjusted=F("matches") + 1).filter(adjusted=1)
        yield books.annotate(n=Count("pk", filter=Q(pages__gt=2**40))).filter(n=0)
        yield books.annotate(n=Count("pk", filter=Q(pages__lt=0))).filter(n=0)
        yield books.annotate(n=Sum("pages", filter=never, default=0)).filter(n=0)

    def selected(alias):
        return [q.values_list("pk", flat=True) for q in queries(alias)]

    expected = [list(q) for q in selected(stock)]
    assert expected[:4] == [[], keys, [], [keys[-1]]]
    assert expected[-2:] == [keys, keys]

    async def verify():
        async with stochelo.aatomic(using=unified):
            queries = selected(unified)
            for rows, pks in zip(queries, expected, strict=True):
                assert [pk async for pk in rows] == pks
                assert await rows.all().acount() == len(pks)
                assert await rows.all().aexists() is bool(pks)
            reviews = AwpReview.objects.using(unified)
            assert await reviews.acount() > 0
            assert await reviews.filter(book_id__in=queries[0]).aupdate(verified=False) == 0
            assert await reviews.filter(book_id__in=queries[2]).adelete() == (0, {})

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(q) for q in selected(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_expressions_wrapping_empty_filtered_aggregates(request, env):
    stock, unified, seed = request.getfixturevalue(env)
    never = Q(pk__in=[])
    first = seed["books"][0].pk

    def grouped(alias):
        return (
            AwpBook.objects.using(alias)
            .order_by("pk")
            .values("pk")
            .annotate(
                value=Case(When(pk=first, then=Count("pk", filter=never)), default=Value(7)),
                count=Count("pk", filter=never),
                maximum=Greatest(Count("pk", filter=never) + 1, Value(3)),
            )
            .annotate(adjusted=F("count") + 1)
        )

    fields = ("value", "adjusted", "maximum")
    expected = list(grouped(stock).values_list(*fields))
    assert expected == [(7, 0, 0)] * len(seed["books"])

    async def verify():
        async with stochelo.aatomic(using=unified):
            grouped_books = grouped(unified)
            pairs = grouped_books.values_list(*fields)
            assert [row async for row in pairs] == expected
            selected = grouped_books.filter(value=0).values("pk")
            reviews = AwpReview.objects.using(unified).filter(book_id__in=selected)
            assert await reviews.aupdate(verified=False) == 0
            assert await reviews.adelete() == (0, {})

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(grouped(unified).values_list(*fields)) == expected
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_wrapped_empty_filter_totals(request, env):
    from django.db.models.expressions import RawSQL
    from django.db.models.functions import Abs

    stock, unified, seed = request.getfixturevalue(env)
    never = Q(pk__in=[])

    def query(alias, empty):
        books = AwpBook.objects.using(alias)
        return books.filter(pages__lt=0) if empty else books.all()

    def expressions():
        matches = Count("pk", filter=never)
        missing = RawSQL("missing_column", [], output_field=IntegerField())
        return {
            "adjusted": matches + 1,
            "absolute": Abs(matches + 2),
            "wrapped": Abs(models.ExpressionWrapper(matches, output_field=IntegerField())) + 6,
            "fallback": Abs(Coalesce(Value(55), matches + 3)) + 1,
            "unused": Abs(Sum(missing, filter=never)),
            "published": Count("pk", filter=Q(pages__gt=0)),
        }

    expected = [query(stock, empty).aggregate(**expressions()) for empty in (False, True)]
    assert expected[0] == {
        "adjusted": 0,
        "absolute": 0,
        "wrapped": 0,
        "fallback": 56,
        "unused": None,
        "published": len(seed["books"]),
    }
    assert expected[1] == {**expected[0], "published": 0}

    async def verify():
        async with stochelo.aatomic(using=unified):
            for empty, totals in zip((False, True), expected):
                assert await query(unified, empty).aaggregate(**expressions()) == totals
            assert await query(unified, False).aaggregate(n=Count("pk", filter=never) + 1) == {"n": 0}

    with stochelo.patch_django(), stochelo.direct_driver():
        for empty, totals in zip((False, True), expected):
            assert query(unified, empty).aggregate(**expressions()) == totals
        assert query(unified, False).aggregate(n=Count("pk", filter=never) + 1) == {"n": 0}
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_empty_aggregate_filter_skips_its_argument(request, env):
    from django.db.models.expressions import RawSQL

    stock, unified, _ = request.getfixturevalue(env)

    def metrics(alias):
        books = AwpBook.objects.using(alias)
        never = Q(pk__in=[]) & Q(active=True)
        unused = RawSQL("missing_column + %s", [42], output_field=IntegerField())
        mixed = books.aggregate(
            skipped=Min(unused, filter=never),
            fallback=Sum(unused, filter=never, default=7),
            total=Sum("pages", filter=Q(pages__gt=1)),
        )
        counts = []
        for query in (books.all(), books.filter(pages__lt=0)):
            value = query.aggregate(n=Count("pages", filter=never, output_field=FloatField()))["n"]
            counts.append((type(value), value))
        return mixed, counts

    expected = metrics(stock)
    assert expected[0]["total"] > 0
    assert expected[1] == [(float, 0.0), (int, 0)]
    with stochelo.patch_django(), stochelo.direct_driver():
        for _ in range(2):
            assert metrics(unified) == expected


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("bound", [2**40, 2**80])
def test_negated_out_of_range_aggregate(request, env, bound):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        for condition in (~Q(pages__lt=bound), ~Q(pages__gte=-bound), ~Q(bonus__lt=bound)):
            yield books.filter(condition), {"n": Count("pk", output_field=FloatField())}
            yield books.order_by("pk")[:3], {
                "n": Count("pk", filter=condition, output_field=FloatField()),
                "total": Sum("pages"),
            }

    def results(alias):
        return [qs.aggregate(**exprs) for qs, exprs in queries(alias)]

    expected = results(stock)
    assert expected[-2]["n"] == 1

    def compare(actual):
        assert actual == expected
        assert [type(r["n"]) for r in actual] == [type(r["n"]) for r in expected]

    async def verify():
        async with stochelo.aatomic(using=unified):
            compare([await qs.aaggregate(**exprs) for qs, exprs in queries(unified)])

    with stochelo.patch_django(), stochelo.direct_driver():
        compare(results(unified))
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("shape", ["plain", "grouped", "nested", "sliced"])
def test_combined_unselected_ordering(request, env, shape):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        left = books.values("title")
        right = books.filter(pages__lt=400).values("title")
        if shape == "grouped":
            left = left.annotate(n=Count("pk"))
            right = right.annotate(n=Count("pk"))
        rows = left.union(right).order_by("pk")
        if shape == "nested":
            return rows.intersection(right)
        if shape == "sliced":
            return right.difference(rows[:2])
        return rows

    def outcome(call):
        try:
            return call()
        except DatabaseError as exc:
            return type(exc), str(exc)

    items = queries(stock)
    expected = [outcome(fn) for fn in (lambda: list(items), items.count, items.exists)]
    assert expected[0][0] == DatabaseError
    reordered = list(items.order_by("title")) if shape in ("plain", "grouped") else None

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = queries(unified)
            for call, result in zip(
                (lambda: stochelo.alist(rows), rows.acount, rows.aexists), expected, strict=True
            ):
                try:
                    actual = await call()
                except DatabaseError as exc:
                    actual = type(exc), str(exc)
                assert actual == result
            if reordered is not None:
                assert await stochelo.alist(rows.order_by("title")) == reordered

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = queries(unified)
        assert [outcome(fn) for fn in (lambda: list(rows), rows.count, rows.exists)] == expected
        if env == "pg_env":
            asyncio.run(verify())


def _requested_values(rows):
    """Compare only the fields requested from Django, ignoring leaked sort columns."""
    width = len(rows._fields or rows.model._meta.concrete_fields)
    return [row[:width] if isinstance(row, tuple) else row for row in rows]


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_project_sliced_set_operation(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        left = books.filter(pages__lte=450)
        right = books.filter(pages__gte=350)
        combined = getattr(left, operation)(right).order_by("pages", "pk")
        return (
            combined[:2].values("title", "pk"),
            combined.reverse()[1:3].values_list("pk", flat=True),
            combined[1:4][:1].values_list("title", "pages", named=True),
            combined[2:2].values("pk"),
        )

    expected = [(rows.count(), bool(rows), _requested_values(rows)) for rows in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, (count, exists, result) in zip(queries(unified), expected, strict=True):
                assert await rows.acount() == count
                assert await rows.aexists() == exists
                assert await stochelo.alist(rows) == result

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(rows.count(), rows.exists(), list(rows)) for rows in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("instance", [False, True])
def test_nested_cascade_inside_transaction(pg_env, instance):
    stock, unified, seed = pg_env
    pk = seed["publishers"][0].pk

    def remaining(alias):
        return [
            model.objects.using(alias).order_by("pk").values_list("pk", flat=True)
            for model in (AwpPublisher, AwpBook, AwpReview)
        ]

    before = [list(qs) for qs in remaining(stock)]
    with transaction.atomic(using=stock):
        expected = AwpPublisher.objects.using(stock).filter(pk=pk).delete()
        after = [list(qs) for qs in remaining(stock)]
        transaction.set_rollback(True, using=stock)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                rows = AwpPublisher.objects.using(unified).filter(pk=pk)
                if instance:
                    publisher = await rows.aget()
                    assert await publisher.adelete(using=unified) == expected
                    assert publisher.pk is None
                else:
                    assert await rows.filter(books__isnull=False).adelete() == expected
                assert [await stochelo.alist(qs) for qs in remaining(unified)] == after
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert [list(qs) for qs in remaining(stock)] == before


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_related_alias_keeps_original_values(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def pages(alias, minimum):
        publishers = AwpPublisher.objects.using(alias).alias(original=F("books__pages"))
        adjusted = publishers.annotate(adjusted=F("original") + 10)
        rows = adjusted.filter(books__title="Compilers", adjusted__gte=minimum)
        return rows.order_by("adjusted").values_list("adjusted", flat=True)

    expected = list(pages(stock, 0))
    assert expected == [210, 410, 610]
    assert pages(stock, 300).count() == 2

    async def read():
        async with stochelo.aatomic(using=native):
            assert [value async for value in pages(native, 0)] == expected
            assert await pages(native, 300).acount() == 2

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(pages(native, 0)) == expected
        assert pages(native, 300).count() == 2
        if env == "pg_env":
            asyncio.run(read())


def test_joined_json_alias_delete_ignores_sql_null(pg_env):
    stock, native, _ = pg_env

    def selected(alias):
        rows = AwpPublisher.objects.using(alias).alias(data=F("books__meta"))
        return rows.filter(Q(data=None) | Q(books__title="Algorithms"))

    expected = set(selected(stock).values_list("name", flat=True))
    assert expected == {"South House"}

    async def delete():
        async with stochelo.aatomic(using=native):
            _, deleted = await selected(native).adelete()
            assert deleted["contenttypes.AwpPublisher"] == 1
            remaining = AwpPublisher.objects.using(native).order_by("name")
            assert [row.name async for row in remaining] == ["Empty Ink", "North Press"]
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(RuntimeError, match="roll back"):
            asyncio.run(delete())


def test_nested_cascade_rolls_back_partial_delete(pg_env):
    stock, unified, _ = pg_env
    before = list(AwpReview.objects.using(stock).order_by("pk").values_list("pk", flat=True))

    def block_parent(execute, sql, params, many, context):
        if sql.startswith('DELETE FROM "stochelo_awp_book"'):
            raise ValueError("blocked book delete")
        return execute(sql, params, many, context)

    async def verify():
        async with stochelo.aatomic(using=unified):
            async with stochelo.aatomic(using=unified):
                with connections[unified].execute_wrapper(block_parent):
                    with pytest.raises(ValueError, match="blocked book delete"):
                        await AwpPublisher.objects.using(unified).adelete()
                with pytest.raises(transaction.TransactionManagementError):
                    await AwpReview.objects.using(unified).acount()
            reviews = AwpReview.objects.using(unified).order_by("pk").values_list("pk", flat=True)
            assert await stochelo.alist(reviews) == before

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("cross_alias", [False, True])
@pytest.mark.parametrize("mode", ["sqlite", "postgres", "async"])
@pytest.mark.parametrize("method", ["create", "get_or_create", "update_or_create"])
def test_create_respects_relation_routing(request, monkeypatch, mode, method, cross_alias):
    from django.db import router

    stock, unified, data = request.getfixturevalue("sqlite_env" if mode == "sqlite" else "pg_env")
    source = stock if cross_alias else unified
    book = AwpBook.objects.using(source).get(pk=data["books"][0].pk)
    rows = AwpReview.objects.using(unified)
    saved = AwpReview.objects.using(stock).filter(pk=91)
    calls = []

    class Policy:
        allowed = False

        def allow_relation(self, related, instance, **hints):
            calls.append((related, instance._state.db))
            return self.allowed

    policy = Policy()
    monkeypatch.setattr(router, "routers", [policy])
    values = {"book": book, "score": 6.25}
    kwargs = values if method == "create" else {"defaults": values}

    async def insert():
        async with stochelo.aatomic(using=unified):
            return await getattr(rows, "a" + method)(pk=91, **kwargs)

    def create():
        if mode == "async":
            return asyncio.run(insert())
        return getattr(rows, method)(pk=91, **kwargs)

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            with pytest.raises(ValueError, match="router prevents"):
                create()
            assert not saved.exists()
            policy.allowed = True
            result = create()
            row = result if method == "create" else result[0]
            assert row.book is book
            assert row._state.db == unified
        assert calls == [(book, source), (book, source)]
        assert saved.get().book_id == book.pk
    finally:
        saved.delete()


def test_nested_cascade_respects_descendant_delete_signals(pg_env):
    _, unified, _ = pg_env

    def listener(**kwargs):
        pytest.fail("unexpected delete")

    async def verify():
        async with stochelo.aatomic(using=unified):
            with pytest.raises(NotSupportedError):
                await AwpPublisher.objects.using(unified).adelete()

    models.signals.pre_delete.connect(listener, sender=AwpReview)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(verify())
    finally:
        models.signals.pre_delete.disconnect(listener, sender=AwpReview)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("update", [False, True])
def test_one_shot_related_upsert(request, env, update):
    stock, unified, _ = request.getfixturevalue(env)

    def options():
        return {"books__pages__in": iter([200]), "defaults": {"base_offset": 17}}

    def snapshot(result):
        obj, created = result
        return obj.pk, obj.name, obj.base_offset, created

    def rows(alias):
        return AwpPublisher.objects.using(alias).order_by("pk").values_list("name", "base_offset")

    def sync(alias):
        with transaction.atomic(using=alias):
            qs = AwpPublisher.objects.using(alias)
            result = qs.update_or_create(**options()) if update else qs.get_or_create(**options())
            state = snapshot(result), list(rows(alias))
            transaction.set_rollback(True, using=alias)
            return state

    before = list(rows(stock))
    expected = sync(stock)
    assert expected[0][-1] is False
    assert len(expected[1]) == len(before)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                qs = AwpPublisher.objects.using(unified)
                if update:
                    result = await qs.aupdate_or_create(**options())
                else:
                    result = await qs.aget_or_create(**options())
                assert (snapshot(result), await stochelo.alist(rows(unified))) == expected
                with pytest.raises(AwpPublisher.MultipleObjectsReturned):
                    await qs.filter(books__isnull=False).aget_or_create(**options())
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        assert sync(unified) == expected
        if env == "pg_env":
            asyncio.run(verify())
    assert list(rows(stock)) == before


def _publishers_by_pages(alias, key="original"):
    publishers = AwpPublisher.objects.using(alias).annotate(original=F("books__pages"))
    return publishers.order_by(key, "pk").filter(books__pages__in=[350, 600])


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_filter_preserves_order_by_related_annotation(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def pages(alias):
        return list(_publishers_by_pages(alias).values_list("original", flat=True))

    assert pages(stock) == [200, 350, 400, 450, 600]
    assert _publishers_by_pages(stock, "books__pages").first().name == "South House"
    with stochelo.patch_django(), stochelo.direct_driver():
        assert _publishers_by_pages(native, "books__pages").first().name == "South House"
        assert _publishers_by_pages(native).first().name == "North Press"
        assert pages(native) == [200, 350, 400, 450, 600]


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_correlated_subquery_preserves_related_annotation_order(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def selected(alias):
        first = _publishers_by_pages(alias).filter(base_offset__lte=OuterRef("base_offset"))
        return AwpPublisher.objects.using(alias).filter(pk__in=first.values("pk")[:1])

    assert selected(stock).get().name == "North Press"
    with stochelo.patch_django(), stochelo.direct_driver():
        assert selected(native).get().name == "North Press"


def test_update_preserves_related_annotation_order(pg_env):
    stock, native, _ = pg_env
    assert _publishers_by_pages(stock).first().name == "North Press"

    async def update():
        async with stochelo.aatomic(using=native):
            first = _publishers_by_pages(native).values("pk")[:1]
            publishers = AwpPublisher.objects.using(native)
            assert await publishers.filter(pk__in=first).aupdate(base_offset=99) == 1
            assert (await publishers.aget(base_offset=99)).name == "North Press"
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(update())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_by_projected_related_column(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def pages(alias, key):
        rows = AwpPublisher.objects.using(alias).values("name", "books__pages")
        rows = rows.order_by(key, "pk").filter(books__pages__in=[350, 600])
        return [row["books__pages"] for row in rows]

    expected = pages(stock, "books__pages")
    assert expected == [200, 350, 400, 450, 600]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert pages(native, "books__pages") == expected
        assert pages(native, F("books__pages").desc(nulls_last=True)) == expected[::-1]


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_ordered_projection_with_outer_reference(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def adjusted_pages(alias):
        publishers = AwpPublisher.objects.using(alias)
        inner = publishers.filter(books__title="Compilers").annotate(
            adjusted=F("books__pages") + OuterRef("base_offset")
        )
        first = inner.values("adjusted").order_by("books__pages").filter(books__title="Networks")
        rows = publishers.annotate(pages=Subquery(first[:1])).order_by("base_offset")
        return list(rows.values_list("pages", flat=True))

    expected = adjusted_pages(stock)
    assert expected == [210, 220, 230]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert adjusted_pages(native) == expected


def test_update_from_ordered_related_projection(pg_env):
    stock, native, _ = pg_env

    def selected(alias):
        rows = AwpPublisher.objects.using(alias).values_list("books__pages", flat=True)
        first = rows.filter(books__pages__in=[350, 600]).order_by("books__pages", "pk")[:1]
        return AwpBook.objects.using(alias).filter(pages__in=first)

    assert selected(stock).get().title == "Compilers"

    async def update():
        async with stochelo.aatomic(using=native):
            assert await selected(native).aupdate(pages=99) == 1
            assert (await AwpBook.objects.using(native).aget(pages=99)).title == "Compilers"
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(update())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_by_repeated_related_expression(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def names(alias, *, selected):
        publishers = AwpPublisher.objects.using(alias)
        adjusted = F("books__pages") + 10
        project = publishers.annotate if selected else publishers.alias
        rows = project(adjusted=adjusted)
        rows = rows.order_by(F("books__pages") + 10, "pk").filter(books__pages__in=[350, 600])
        return [row.name for row in rows]

    north, south = "North Press", "South House"
    expected = names(stock, selected=True)
    assert expected == [north, south, north, south, north]
    hidden = names(stock, selected=False)
    assert hidden == [south, south, north, north, north]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert names(native, selected=True) == expected
        assert names(native, selected=False) == hidden


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_by_promoted_related_expression(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def rows(alias):
        publishers = AwpPublisher.objects.using(alias).alias(n=Coalesce("books__pages", 0))
        publishers = publishers.annotate(n=F("n")).filter(books__pages__in=[200, 450])
        return publishers.order_by(Coalesce("books__pages", 0).desc(), "pk")

    expected = rows(stock).first()
    assert expected.name == "North Press" and expected.n == 600
    assert rows(stock).annotate(latest=Coalesce("books__pages", 0)).first().name == "South House"
    with stochelo.patch_django(), stochelo.direct_driver():
        first = rows(native).first()
        assert (first.name, first.n) == (expected.name, expected.n)
        assert rows(native).annotate(latest=Coalesce("books__pages", 0)).first().name == "South House"


@pytest.mark.parametrize("distinct_first", [False, True])
def test_duplicate_related_expressions_follow_projection_order(pg_env, distinct_first):
    stock, native, _ = pg_env

    def pairs(alias, keys):
        publishers = AwpPublisher.objects.using(alias)
        rows = publishers.annotate(original=F("books__pages") + 1).filter(books__active=True)
        rows = rows.annotate(current=F("books__pages") + 1).values("pk", *keys)
        if distinct_first:
            rows = rows.distinct("pk")
        rows = rows.order_by("pk", F("books__pages") + 1, "-original", "-current")
        if not distinct_first:
            rows = rows.distinct("pk")
        return [(row["original"], row["current"]) for row in rows]

    keys = ("original", "current")
    expected = pairs(stock, keys)
    swapped = pairs(stock, keys[::-1])
    assert expected != swapped
    with stochelo.patch_django(), stochelo.direct_driver():
        assert pairs(native, keys) == expected
        assert pairs(native, keys[::-1]) == swapped


def test_aggregation_and_window_parity_sqlite(sqlite_env):
    stock_alias, uni_alias, _ = sqlite_env
    for native_alias in (stock_alias, uni_alias):
        _run_stddev_variance_suite(stock_alias, native_alias, is_pg=False)
        _run_any_value_suite(stock_alias, native_alias)
        _run_agg_func_and_random_suite(stock_alias, native_alias)
        _run_window_suite(stock_alias, native_alias)
        _run_fallback_and_error_suite(stock_alias, native_alias)

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(
                ValueError, match="Extract requires native DurationField database support."
            ):
                list(
                    AwpBook.objects.using(native_alias).annotate(
                        sec=Extract("elapsed", "second")
                    )
                )
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_project_nested_set_operations(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        first = books.filter(pages__lt=400).union(books.filter(pages__gt=400))
        last = books.filter(pages__gte=350)
        nested = getattr(first, operation)(last)
        return (
            nested.order_by("pk").values("title", "pk"),
            nested.values_list("pk", flat=True).order_by("-pk"),
            nested.order_by("publisher__name", "pk").values_list("publisher__name", "pk"),
            getattr(last, operation)(first).order_by("pk")[:2].values_list("pk", named=True),
        )

    expected = [(q.count(), q.exists(), list(q)) for q in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, (count, exists, result) in zip(queries(unified), expected, strict=True):
                assert await rows.acount() == count
                assert await rows.aexists() == exists
                assert await stochelo.alist(rows) == result

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(q.count(), q.exists(), list(q)) for q in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.skipif(AnyValue is None, reason="AnyValue requires Django 6.0+")
def test_unsupported_any_value_respects_postgres_query_shape(pg_env, monkeypatch):
    stock, unified, _ = pg_env
    message = "ANY_VALUE is not supported on this database backend"
    for alias in (stock, unified):
        monkeypatch.setattr(type(connections[alias].features), "supports_any_value", False)

    def verify(alias):
        books = AwpBook.objects.using(alias)
        titles = books.values("id").annotate(sample=AnyValue("title"))
        filtered = books.values("id").alias(
            sample=AnyValue("pages", filter=Q(active=True))
        ).filter(sample__gt=0)
        with transaction.atomic(using=alias):
            with pytest.raises(NotSupportedError, match=message):
                books.aggregate(rating=AnyValue("rating"))
            with pytest.raises(NotSupportedError, match=message):
                list(titles.iterator())
            with pytest.raises(NotSupportedError, match=message):
                nested = books.annotate(sample=Subquery(titles.values("sample")[:1]))
                list(nested.iterator(chunk_size=1))
            with pytest.raises(NotSupportedError, match=message):
                list(titles.union(titles))
            with pytest.raises(NotSupportedError, match=message):
                filtered.exists()
            assert titles.count() == books.count() > 0
            assert titles.distinct().exists()
            assert not filtered.none().exists()
        with transaction.atomic(using=alias):
            with pytest.raises(NotSupportedError, match=message):
                books.filter(id__in=filtered.values("id")).update(pages=0)
            assert transaction.get_rollback(using=alias)

    verify(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        verify(stock)
        verify(unified)


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("expression", [False, True])
def test_bulk_update_validates_retained_filter_functions(pg_env, monkeypatch, use_async, expression):
    _, alias, _ = pg_env
    monkeypatch.setattr(type(connections[alias].features), "supports_any_value", False)
    books = AwpBook.objects.using(alias)
    book = books.first()
    original = book.pages
    book.pages = F("pages") + 1 if expression else original + 1

    async def verify(ids):
        async with stochelo.aatomic(using=alias):
            await books.filter(pk=book.pk).aupdate(pages=0)
            assert await books.none().filter(id__in=ids).abulk_update([book], ["pages"]) == 0
            with pytest.raises(NotSupportedError, match="ANY_VALUE"):
                await books.filter(id__in=ids).none().abulk_update([book], ["pages"])
            with pytest.raises(transaction.TransactionManagementError):
                await books.acount()

    with stochelo.patch_django(), stochelo.direct_driver():
        ids = books.values("id").annotate(sample=AnyValue("pages")).values("sample")
        if use_async:
            asyncio.run(verify(ids))
        else:
            with transaction.atomic(using=alias):
                books.filter(pk=book.pk).update(pages=0)
                unsaved = AwpBook(pk=book.pk, publisher=AwpPublisher())
                with pytest.raises(ValueError, match="unsaved related object"):
                    books.filter(id__in=ids).bulk_update([unsaved], ["publisher"])
                assert books.none().filter(id__in=ids).bulk_update([book], ["pages"]) == 0
                with pytest.raises(NotSupportedError, match="ANY_VALUE"):
                    books.filter(id__in=ids).none().bulk_update([book], ["pages"])
                assert transaction.get_rollback(using=alias)
    assert books.get(pk=book.pk).pages == original


@pytest.mark.parametrize("raw", [False, True])
def test_async_truncated_aggregate_dates(pg_env, raw):
    from zoneinfo import ZoneInfo

    from django.db.models.expressions import RawSQL
    from django.db.models.functions import TruncDay, TruncMonth
    from django.test import override_settings

    stock, unified, _ = pg_env
    zone = ZoneInfo("America/Toronto")

    def metrics():
        return {
            "day": TruncDay(Max("published_at"), tzinfo=zone),
            "month": TruncMonth(Max("pubdate")),
            "total": Sum(RawSQL("%s", [1], output_field=IntegerField())) if raw else Count("pk"),
        }

    async def verify(expected):
        async with stochelo.aatomic(using=unified):
            books = AwpBook.objects.using(unified)
            actual = await books.aaggregate(**metrics())
            assert actual == expected
            assert actual["day"].tzinfo == zone
            assert type(actual["month"]) is datetime.date
            empty = await books.filter(pages__lt=0).aaggregate(**metrics())
            assert empty == {"day": None, "month": None, "total": None if raw else 0}

    with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
        expected = AwpBook.objects.using(stock).aggregate(**metrics())
        assert expected["day"].hour == 0
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(verify(expected))


@pytest.mark.parametrize("shape", ["all", "slice", "empty", "none"])
def test_async_terminal_aggregate_fields(pg_env, shape):
    from django.db.models.expressions import RawSQL

    stock, unified, _ = pg_env

    def books(alias):
        qs = AwpBook.objects.using(alias)
        if shape == "slice":
            return qs.order_by("pk")[:2]
        if shape == "empty":
            return qs.filter(pages__lt=0)
        if shape == "none":
            return qs.none()
        return qs

    def metrics():
        return {
            "total": Sum("pages", output_field=models.TextField()),
            "number": Count("pk", output_field=models.BooleanField()),
            "average": Avg("price", default=Value("0")),
            "skipped": Sum("title", filter=Q(pk__in=[]), default=7, output_field=IntegerField()),
        }

    expected = books(stock).aggregate(**metrics())
    raw = books(stock).aggregate(total=Sum(RawSQL("2::integer", [])))

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = books(unified)
            result = await qs.aaggregate(**metrics())
            assert result == expected
            assert all(type(result[k]) is type(v) for k, v in expected.items())
            total = await qs.aaggregate(total=Sum(RawSQL("2::integer", [])))
            assert total == raw
            assert type(total["total"]) is type(raw["total"])

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("project", [False, True])
def test_combined_explain_with_related_ordering(request, env, project, monkeypatch):
    import json

    stock, unified, _ = request.getfixturevalue(env)
    monkeypatch.setattr(AwpBook._meta, "ordering", ["publisher"])

    def explain(alias):
        books = AwpBook.objects.using(alias).order_by()
        if project:
            books = books.values()
        combined = books.filter(pages__lt=400).union(books.filter(pages__gte=400))
        if env == "pg_env":
            plan = json.loads(combined.explain(format="json", costs=False))[0]["Plan"]
            assert "Total Cost" not in plan
            result = plan["Node Type"]
        else:
            result = bool(combined.explain())
        assert combined._result_cache is None
        return result

    expected = explain(stock)
    assert expected
    with stochelo.patch_django(), stochelo.direct_driver():
        assert explain(unified) == expected


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_deferred_fields(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        for branch, ordering in (
            (books.only("title"), "-pk"),
            (books.only("publisher", "price", "meta", "pubdate"), "price"),
            (books.defer("title", "publisher_id", "rating"), "-pages"),
        ):
            combined = getattr(branch, operation)(branch.filter(pages__gte=350))
            yield combined.order_by(ordering, "pk")

    def snapshot(rows):
        return [
            (row.pk, row.get_deferred_fields(), {k: v for k, v in vars(row).items() if k != "_state"})
            for row in rows
        ]

    expected = [snapshot(rows) for rows in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(queries(unified), expected, strict=True):
                assert await rows.acount() == len(result)
                assert await rows.aexists() == bool(result)
                assert snapshot(await stochelo.alist(rows)) == result
            titles, priced, _ = queries(unified)
            projected = titles.order_by("-pages", "pk").values_list("pk", flat=True)
            assert await stochelo.alist(projected) == expected_keys
            assert await priced[:2].acount() == len(expected[1][:2])

    titles, priced, _ = queries(stock)
    expected_keys = list(titles.order_by("-pages", "pk").values_list("pk", flat=True))
    if django.VERSION < (6, 1):
        with pytest.raises(TypeError):
            priced[:2].count()

    with stochelo.patch_django(), stochelo.direct_driver():
        _, priced, _ = queries(unified)
        assert priced[:2].count() == len(expected[1][:2])
        assert [snapshot(rows) for rows in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_reuse_combined_projection(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        left = books.filter(pages__lt=450)
        right = books.filter(pages__gt=250)
        fields = ("pk", "publisher__name")
        projected = getattr(left.values(*fields), operation)(right.values_list(*fields))
        combined = getattr(left, operation)(right).order_by("pk")
        return (
            projected.order_by("-pk").values_list(*fields, named=True),
            projected.values_list(*fields).values(*fields).order_by("pk"),
            combined.values("pk")[:2].values_list("pk", flat=True),
            combined.values(*fields).values_list("pk", flat=True),
            combined.values("pk").order_by("pages", "pk").values_list("pk"),
        )

    expected = [(q.count(), q.exists(), _requested_values(q)) for q in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, (count, exists, result) in zip(queries(unified), expected, strict=True):
                assert await rows.acount() == count
                assert await rows.aexists() == exists
                assert await stochelo.alist(rows) == result
            named = await stochelo.alist(queries(unified)[0])
            assert named[0]._fields == ("pk", "publisher__name")

    with stochelo.patch_django(), stochelo.direct_driver():
        books = AwpBook.objects.using(unified).order_by().annotate(total=F("pages") + 1)
        masked = getattr(books, operation)(books).values("pk")
        with pytest.raises(FieldError):
            masked.values_list("pk", "total")
        assert [(q.count(), q.exists(), list(q)) for q in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_related_filter_keeps_original_aggregate_join(request, env):
    stock, native, _ = request.getfixturevalue(env)

    def publishers(alias):
        return AwpPublisher.objects.using(alias).annotate(
            total=Sum("books__pages"),
            inactive=Count("books", filter=Q(books__active=False)),
        ).filter(books__title="Compilers")

    expected = list(publishers(stock).values_list("name", "total", "inactive"))
    assert expected == [("North Press", 1200, 1)]

    async def read():
        async with stochelo.aatomic(using=native):
            rows = publishers(native).filter(total__gte=1000)
            assert await rows.aexists()
            assert await rows.acount() == 1
            assert [(p.name, p.total, p.inactive) async for p in rows] == expected
            _, deleted = await rows.adelete()
            assert deleted["contenttypes.AwpPublisher"] == 1
            assert deleted["contenttypes.AwpBook"] == 3
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = publishers(native)
        assert list(rows.values_list("name", "total", "inactive")) == expected
        assert rows.filter(total__gte=1000).count() == 1
        if env == "pg_env":
            with pytest.raises(RuntimeError, match="roll back"):
                asyncio.run(read())
    assert list(publishers(stock).values_list("name", "total", "inactive")) == expected


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_reverse_join_predicates_in_conditional_expressions(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        higher = Q(rating__lt=F("reviews__score"))
        flag = Case(When(~Q(reviews__verified=True), then=1), default=0)
        return (
            books.annotate(flag=flag).values_list("id", "flag").order_by("id", "flag"),
            books.annotate(flag=Case(When(~higher, then=1), default=0))
            .values_list("id", "flag").order_by("id", "flag"),
            books.annotate(n=Count("reviews", filter=higher)).values_list("id", "n").order_by("id"),
        )

    expected = [list(qs) for qs in queries(stock)]
    assert expected[0][0][0] == expected[0][1][0]
    assert [flag for _, flag in expected[0][:2]] == [0, 1]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == len(rows)
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_empty_reads_prepare_only_retained_literals(request, env):
    stock, unified, _ = request.getfixturevalue(env)
    calls = []

    class Pages(int):
        def __int__(self):
            calls.append(self)
            raise ValueError("invalid pages")

    literal = Value(Pages(7), output_field=IntegerField())

    def read(alias):
        empty = AwpBook.objects.using(alias).filter(pk__in=[])
        selected = empty.annotate(n=literal)
        calls.clear()
        assert list(selected.values("pk")) == []
        assert selected.count() == 0
        assert not selected.exists()
        assert calls == []
        with pytest.raises(ValueError):
            list(selected.values_list("n", flat=True))
        with pytest.raises(ValueError):
            list(selected.iterator())
        with pytest.raises(ValueError):
            selected.distinct().count()
        with pytest.raises(ValueError):
            empty.order_by(literal).first()
        with pytest.raises(ValueError):
            empty.aggregate(n=Max(literal))
        assert calls == [7] * 5

    read(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        read(unified)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_union_uses_django_literal_preparation_order(request, env):
    stock, unified, _ = request.getfixturevalue(env)
    calls = []

    class Pages(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    def combined(alias):
        books = AwpBook.objects.using(alias).order_by()
        values = books.values_list(Value(Pages(42), output_field=IntegerField()), flat=True)
        return values.filter(pk__in=[]).union(values).order_by()

    expected = list(combined(stock))
    expected_calls = list(calls)
    assert set(expected) == {45}

    async def read():
        async with stochelo.aatomic(using=unified):
            assert await stochelo.alist(combined(unified)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        calls.clear()
        assert list(combined(unified)) == expected
        assert calls == expected_calls
        if env == "pg_env":
            calls.clear()
            asyncio.run(read())
            assert calls == expected_calls


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_case_prepares_only_reachable_results(request, env):
    stock, unified, _ = request.getfixturevalue(env)
    calls = []

    class Pages(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    def value(n):
        return Value(Pages(n), output_field=IntegerField())

    expression = Case(
        When(pk__in=[], then=value(10)),
        When(pages__lt=0, then=0),
        When(~Q(pk__in=[]), then=value(20)),
        When(active=True, then=value(30)),
        default=value(40),
    )
    expected = list(AwpBook.objects.using(stock).annotate(n=expression).values_list("n", flat=True))
    assert expected and set(expected) == {21}
    assert calls == [20]

    async def write():
        async with stochelo.aatomic(using=unified):
            rows = AwpBook.objects.using(unified)
            assert await rows.aupdate(pages=expression) == len(expected)
            assert await stochelo.alist(rows.values_list("pages", flat=True)) == expected
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        calls.clear()
        with transaction.atomic(using=unified):
            rows = AwpBook.objects.using(unified)
            assert rows.update(pages=expression) == len(expected)
            assert list(rows.values_list("pages", flat=True)) == expected
            assert calls == [20]
            transaction.set_rollback(True, using=unified)
        if env == "pg_env":
            calls.clear()
            with pytest.raises(RuntimeError, match="roll back"):
                asyncio.run(write())
            assert calls == [20]


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("matches", [True, False])
def test_collapsed_case_casts_selected_literal(request, env, matches):
    stock, unified, _ = request.getfixturevalue(env)

    def expressions():
        price = Value(Decimal("1.256"), output_field=DecimalField(max_digits=4, decimal_places=1))
        text = Value("abcdef", output_field=models.CharField(max_length=3))
        predicate = ~Q(pk__in=[]) if matches else Q(pk__in=[])
        return {
            key: Case(When(predicate, then=value if matches else None), default=None if matches else value)
            for key, value in (("price", price), ("title", text))
        }

    def query(alias):
        values = expressions()
        rows = AwpBook.objects.using(alias).annotate(amount=values["price"], label=values["title"])
        return rows.values_list("amount", "label")

    expected = list(query(stock))
    if env == "pg_env":
        assert set(expected) == {(Decimal("1.3"), "abc")}

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(query(unified)) == expected
        if env == "pg_env":
            with transaction.atomic(using=unified):
                rows = AwpBook.objects.using(unified)
                assert rows.update(**expressions()) == len(expected)
                assert list(rows.values_list("price", "title")) == expected
                transaction.set_rollback(True, using=unified)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_case_with_reverse_joins(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        score = Case(
            When(reviews__verified=True, then=F("reviews__score")),
            default=Value(0.0),
        )
        fallback = Case(When(active=True, then="rating"), default="reviews__score")
        rows = books.annotate(k=score)
        return (
            rows.values_list("id", "k").order_by("id", "k"),
            rows.filter(reviews__score__gt=4).values_list("id", "k").order_by("id", "k"),
            books.annotate(k=Sum(score)).values("id", "k").order_by("id"),
            books.annotate(k=fallback).values("k").annotate(n=Count("reviews")).order_by("k"),
        )

    def results(alias):
        return [(qs.count(), list(qs)) for qs in queries(alias)]

    expected = results(stock)
    assert expected[0][0] == 6
    assert [score for _, score in expected[0][1]].count(0.0) == 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results(unified) == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_hidden_ordering_across_review_groups(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        ranked = (
            books.alias(rank=F("reviews__score") * F("rating"))
            .annotate(n=Count("reviews"))
            .values_list("id", "n")
            .order_by("rank", "id", "n")
        )
        return ranked, ranked[2:6], ranked.values_list("id", named=True)

    expected = [(len(rows), rows) for rows in map(list, queries(stock))]
    assert all(len(row) == 2 for row in expected[0][1])

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await stochelo.alist(qs) == rows
                assert [item async for item in qs.aiterator(chunk_size=2)] == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        for qs, (count, rows) in zip(queries(unified), expected, strict=True):
            assert qs.count() == count
            assert list(qs.iterator(chunk_size=2)) == rows
            assert list(qs) == rows
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_by_projected_out_aggregate(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        ranked = books.annotate(
            n=Count("reviews", filter=Q(reviews__verified=True)),
            total=Sum("reviews__id") + 2,
        ).order_by("-n", F("total").asc(nulls_last=True), "pk")
        top = ranked.values_list("pk", flat=True)
        groups = books.values("publisher_id").annotate(n=Count("reviews"))
        return (
            top,
            ranked.values("pk", "total"),
            ranked.values("pk", "n").values_list("pk").reverse()[1:4],
            groups.order_by("-n", "publisher_id").values_list("publisher_id", flat=True),
            books.filter(pk__in=top[:2]).order_by("pk").values_list("pk", flat=True),
            ranked.values("pk").annotate(n=Max("pages")).values_list("pk", flat=True),
            ranked.values_list("pk", "n", "total"),
        )

    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]
    assert expected[0][2] == [row[0] for row in expected[-1][2]]
    assert expected[0][2] != expected[-2][2]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), qs.exists(), list(qs)) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("backend", [0, 1])
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
def test_async_writes_see_pending_groups_in_exists(pg_env, backend, operation):
    alias = pg_env[backend]
    reviews = AwpReview.objects.using(alias).order_by("pk")
    original = list(reviews.values_list("pk", "score", "verified"))
    keys = [pk for pk, _, _ in original[:2]]

    async def verify():
        with pytest.raises(RuntimeError, match="roll back grouped write"):
            async with stochelo.aatomic(using=alias):
                scores = (
                    AwpBook.objects.using(alias).filter(pk=OuterRef("book_id")).order_by()
                    .annotate(n=Count("reviews")).values("pk", adjusted=F("reviews__score") + 1)
                )
                repeated = reviews.filter(Exists(scores.filter(n__gt=1)))
                assert not await repeated.aexists()
                assert await reviews.filter(pk=keys[1]).aupdate(score=original[0][1]) == 1
                assert await stochelo.alist(repeated.values_list("pk", flat=True)) == keys
                if operation == "update":
                    changed = await repeated.aupdate(verified=False)
                elif operation == "bulk":
                    items = [AwpReview(pk=pk, verified=False) for pk, _, _ in original]
                    changed = await repeated.abulk_update(items, ["verified"], batch_size=2)
                else:
                    changed = (await repeated.adelete())[0]
                assert changed == 2
                assert await stochelo.alist(reviews.values_list("pk", "verified")) == [
                    (pk, False if pk in keys else verified)
                    for pk, _, verified in original if operation != "delete" or pk not in keys
                ]
                raise RuntimeError("roll back grouped write")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert list(reviews.values_list("pk", "score", "verified")) == original


def test_conditional_having_subquery_in_async_transaction(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = (
            AwpBook.objects.using(alias).filter(publisher_id=OuterRef("pk"))
            .annotate(score=F("reviews__score") + 1, n=Count("reviews"))
        )
        totals = books.values("n").filter(Q(score__gte=5) | Q(n__gt=1)).order_by("-n")
        publishers = AwpPublisher.objects.using(alias).order_by("pk")
        return (
            publishers.annotate(total=Subquery(totals[:1])).values("pk", "total"),
            publishers.annotate(found=Exists(totals[1:])).values_list("found", flat=True),
            publishers.filter(pk__in=totals[:1]).values_list("pk", named=True),
        )

    def results():
        return [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]

    expected = results()
    with transaction.atomic(using=stock):
        AwpReview.objects.using(stock).update(score=0)
        pending = results()
        transaction.set_rollback(True, using=stock)
    assert all(before != after for before, after in zip(expected, pending, strict=True))

    async def compare(reference):
        for qs, (count, exists, rows) in zip(queries(unified), reference, strict=True):
            assert await qs.acount() == count
            assert await qs.aexists() == exists
            assert [item async for item in qs.aiterator(chunk_size=2)] == rows

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpReview.objects.using(unified).aupdate(score=0)
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("grouped", [False, True])
def test_random_order_shorthand_in_async_transaction(pg_env, grouped):
    stock, unified, _ = pg_env

    def rows(alias):
        books = AwpBook.objects.using(alias).filter(pages__gt=0)
        if grouped:
            books = books.values("publisher_id").annotate(n=Count("pk"))
            return books.order_by("?").values_list("n", flat=True)
        return books.order_by("?").values_list("pages", flat=True)

    expected = sorted(rows(stock))
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).filter(pages=200).update(pages=0)
        pending = sorted(rows(stock))
        transaction.set_rollback(True, using=stock)
    assert pending != expected

    async def compare(reference):
        assert await rows(unified).acount() == len(reference)
        assert await rows(unified).aexists()
        assert sorted(await stochelo.alist(rows(unified))) == reference
        assert sorted([v async for v in rows(unified).aiterator(chunk_size=2)]) == reference

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpBook.objects.using(unified).filter(pages=200).aupdate(pages=0)
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        _, sql, _ = rows(unified)._native_plan.compile_select("postgresql")
        assert "ORDER BY RANDOM()" in sql
        asyncio.run(verify())


def test_hidden_subquery_ordering_in_async_transaction(pg_env):
    stock, unified, data = pg_env
    book_id = data["books"][2].pk

    def queries(alias):
        reviews = AwpReview.objects.using(alias).filter(book_id=OuterRef("pk"))
        books = AwpBook.objects.using(alias)
        return (
            books.annotate(key=Exists(reviews)).values("key")
            .annotate(n=Count("reviews")).order_by("-key", "n")
            .values_list("n", flat=True),
            books.annotate(key=Subquery(reviews.order_by("-score").values("score")[:1]))
            .values("key").annotate(n=Count("reviews")).order_by("-key", "n")
            .values("n"),
        )

    def results():
        return [
            (len(qs), qs.exists(), qs.aggregate(total=Sum("n")), list(qs))
            for qs in queries(stock)
        ]

    expected = results()
    with transaction.atomic(using=stock):
        AwpReview.objects.using(stock).create(book_id=book_id, score=3.0)
        pending = results()
        transaction.set_rollback(True, using=stock)
    assert expected[0][-1] != pending[0][-1]

    async def compare(reference):
        for qs, (count, exists, totals, rows) in zip(queries(unified), reference, strict=True):
            assert await qs.acount() == count
            assert await qs.aexists() == exists
            assert await qs.aaggregate(total=Sum("n")) == totals
            assert await qs.afirst() == rows[0]
            assert [row async for row in qs.aiterator(chunk_size=2)] == rows
            assert await stochelo.alist(qs) == rows

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpReview.objects.using(unified).acreate(book_id=book_id, score=3.0)
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_group_by_hidden_order_expression(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        totals = books.values("active").annotate(n=Count("reviews"))
        return (
            totals.order_by(F("pages") % 200, "active", "n").values_list("n", "active", named=True),
            totals.order_by((F("reviews__score") * 2).desc(nulls_last=True), "active", "n"),
            books.order_by(F("pages") - F("id"), "active")
            .values("active").annotate(n=Count("reviews"))[1:4],
            books.alias(rank=Coalesce("bonus", 0))
            .values("active").annotate(n=Count("reviews"))
            .order_by("-rank", "active").values("n").distinct(),
        )

    def results(alias):
        return [(qs.count(), qs.exists(), list(qs)) for qs in queries(alias)]

    expected = [(len(rows), bool(rows), rows) for rows in map(list, queries(stock))]
    assert len(expected[1][2]) > 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results(unified) == expected
        if env == "pg_env":
            asyncio.run(verify())


def test_one_shot_range_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def lookups(alias):
        books = AwpBook.objects.using(alias)
        return (
            books.filter(pages__range=iter([200, 350])),
            books.exclude(Q(pages__range=(p for p in (300, 450))) | Q(active=False)),
            books.annotate(
                band=Case(When(pages__range=iter((300, 450)), then=1), default=0)
            ).filter(band=1),
        )

    expected = [list(qs.order_by("pk").values_list("pk", flat=True)) for qs in lookups(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, ids in zip(lookups(unified), expected, strict=True):
                assert await qs.acount() == len(ids)
                assert await qs.aexists() == bool(ids)
                assert await stochelo.alist(qs.order_by("pk").values_list("pk", flat=True)) == ids

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_raw_sql_references_joined_table(request, env):
    from django.db.models.expressions import RawSQL

    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        score = RawSQL(
            '"stochelo_awp_publisher"."base_offset" + %s', [7], output_field=IntegerField()
        )
        return (
            books.select_related("publisher").annotate(score=score).order_by("pk"),
            books.filter(publisher__base_offset__gt=0)
            .order_by(score, "pk")
            .values_list("title", flat=True),
        )

    def snapshot(rows):
        return [(book.title, book.publisher.base_offset, book.score) for book in rows]

    books, titles = queries(stock)
    expected = snapshot(books), list(titles)
    assert len(expected[0]) == 5

    async def verify():
        async with stochelo.aatomic(using=unified):
            books, titles = queries(unified)
            assert snapshot(await stochelo.alist(books)) == expected[0]
            assert [title async for title in titles.aiterator(chunk_size=2)] == expected[1]
            assert await titles.acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        books, titles = queries(unified)
        assert snapshot(books) == expected[0]
        assert list(titles) == expected[1]
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_raw_sql_joined_filter_get(request, env):
    from django.db.models.expressions import RawSQL

    stock, unified, data = request.getfixturevalue(env)
    sample = data["books"][0]

    def books(alias):
        return AwpBook.objects.using(alias).filter(
            RawSQL(
                '"stochelo_awp_publisher"."base_offset" > %s',
                [0],
                output_field=models.BooleanField(),
            ),
            publisher__base_offset__gt=0,
        )

    assert books(stock).get(pk=sample.pk) == sample

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await books(unified).acontains(sample)
            assert await books(unified).aget(pk=sample.pk) == sample
            with pytest.raises(TypeError, match="slice"):
                await books(unified)[:1].acontains(sample)

    with stochelo.patch_django(), stochelo.direct_driver():
        assert books(unified).get(pk=sample.pk) == sample
        if env == "pg_env":
            asyncio.run(verify())


def _books_with_publisher_offset(alias):
    from django.db.models.expressions import RawSQL

    return AwpBook.objects.using(alias).filter(
        RawSQL(
            '"stochelo_awp_publisher"."base_offset" < %s',
            [15],
            output_field=models.BooleanField(),
        ),
        publisher__base_offset__gt=0,
    )


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_joined_raw_sql_delete(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def delete(alias):
        with transaction.atomic(using=alias):
            result = _books_with_publisher_offset(alias).delete()
            remaining = AwpBook.objects.using(alias).count()
            transaction.set_rollback(True, using=alias)
        return result, remaining

    expected = delete(stock)
    assert expected[0][0] == 6
    assert expected[1] == 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    assert await _books_with_publisher_offset(unified).adelete() == expected[0]
                    assert await AwpBook.objects.using(unified).acount() == expected[1]
                    raise RuntimeError("undo")
            assert await _books_with_publisher_offset(unified).acount() == 3

    with stochelo.patch_django(), stochelo.direct_driver():
        assert delete(unified) == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_upsert_lookup_adds_raw_sql_join(request, env):
    from django.db.models.expressions import RawSQL

    stock, unified, data = request.getfixturevalue(env)
    sample = data["books"][0]

    def lookup():
        return {
            "pk": sample.pk,
            "publisher__base_offset__gt": 0,
            "pages__lt": RawSQL(
                '"stochelo_awp_publisher"."base_offset" + %s', [300], output_field=IntegerField()
            ),
        }

    def verify(alias):
        books = AwpBook.objects.using(alias)
        with transaction.atomic(using=alias):
            assert books.get_or_create(**lookup()) == (sample, False)
            obj, created = books.update_or_create(defaults={"bonus": 84}, **lookup())
            assert (obj.pk, obj.bonus, created) == (sample.pk, 84, False)
            transaction.set_rollback(True, using=alias)

    async def verify_async():
        books = AwpBook.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    assert await books.aget_or_create(**lookup()) == (sample, False)
                    obj, created = await books.aupdate_or_create(defaults={"bonus": 84}, **lookup())
                    assert (obj.pk, obj.bonus, created) == (sample.pk, 84, False)
                    raise RuntimeError("undo")
            assert (await books.aget(pk=sample.pk)).bonus == sample.bonus

    verify(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        verify(unified)
        if env == "pg_env":
            asyncio.run(verify_async())


def test_joined_raw_sql_async_upsert(pg_env):
    _, unified, data = pg_env
    sample = data["books"][0]

    async def verify():
        books = _books_with_publisher_offset(unified)
        async with stochelo.aatomic(using=unified):
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    obj, created = await books.aget_or_create(pk=sample.pk)
                    assert (obj.pk, created) == (sample.pk, False)
                    obj, created = await books.aupdate_or_create(
                        pk=sample.pk, defaults={"bonus": 87}
                    )
                    assert (obj.pk, obj.bonus, created) == (sample.pk, 87, False)
                    raise RuntimeError("undo")
            assert (await books.aget(pk=sample.pk)).bonus == sample.bonus

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_terminal_aggregate_conversion_errors(pg_env):
    stock, unified, _ = pg_env
    books = AwpBook.objects.using(stock)
    with pytest.raises(ValueError):
        books.aggregate(low=Min("title", output_field=IntegerField()))
    with pytest.raises(ValueError):
        books.none().aggregate(total=Sum("pages", default="bad"))

    async def verify():
        qs = AwpBook.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            with pytest.raises(ValueError):
                await qs.aaggregate(low=Min("title", output_field=IntegerField()))
            with pytest.raises(ValueError):
                await qs.none().aaggregate(total=Sum("pages", default="bad"))
            assert await qs.acount() > 0

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("kind", ["key", "selected", "related"])
def test_combined_foreign_key_ordering(request, env, kind, monkeypatch):
    stock, unified, _ = request.getfixturevalue(env)
    monkeypatch.setattr(AwpPublisher._meta, "ordering", ["-name"])
    field = "publisher__name" if kind == "related" else "publisher"
    monkeypatch.setattr(AwpBook._meta, "ordering", [field, "-pk"])

    def combine(alias):
        books = AwpBook.objects.using(alias).order_by()
        if kind == "key":
            books = books.values("publisher__pk", "pk")
        elif kind == "selected":
            books = books.values("publisher", "pk")
        else:
            books = books.values("publisher__name", "pk")
        return books.filter(pages__lte=400).union(books.filter(pages__gt=400))

    expected = list(combine(stock).order_by(field, "-pk"))
    if django.VERSION >= (6, 1):
        assert list(combine(stock)) == expected

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = combine(unified)
            assert await stochelo.alist(rows.order_by(field, "-pk")) == expected
            if django.VERSION >= (6, 1):
                assert await rows[:2].acount() == 2
                assert await stochelo.alist(rows) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(combine(unified).order_by(field, "-pk")) == expected
        if django.VERSION >= (6, 1):
            assert list(combine(unified)) == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_distinct_hidden_ordering(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias)
        ids = books.values_list("publisher_id", flat=True).order_by("pages", "id").distinct()
        totals = (
            books.annotate(n=Count("reviews")).values("publisher_id")
            .order_by("-n", "id").distinct()
        )
        other = ids.filter(active=True)
        return (
            getattr(ids[1:4], operation)(other[:3]).order_by("publisher_id"),
            getattr(totals[:4], operation)(totals[1:]).order_by("publisher_id")[1:],
            ids.union(other, all=True).order_by("publisher_id"),
        )

    def results(alias):
        return [(qs.count(), qs.exists(), list(qs)) for qs in queries(alias)]

    expected = results(stock)
    assert expected[-1][0] > 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results(unified) == expected
        asyncio.run(verify())


def test_repeated_prefetch_on_sync_session(pg_env):
    stock, unified, _ = pg_env

    def reviews(alias):
        books = AwpBook.objects.using(alias).only("title")
        return AwpReview.objects.using(alias).prefetch_related(
            "book", models.Prefetch("book", queryset=books)
        )

    cached = reviews(stock).select_related("book").get(score=5)

    async def verify():
        rows = reviews(unified)
        assert await stochelo.alist(rows.filter(score=-1)) == []
        hit = await rows.select_related("book").aget(score=5)
        assert hit.book.pages == cached.book.pages
        assert hit.book.get_deferred_fields() == cached.book.get_deferred_fields()
        with pytest.raises(ValueError, match="already seen"):
            await stochelo.alist(rows)

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        asyncio.run(verify())


def test_repeated_prefetch_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def rows(alias):
        books = AwpBook.objects.using(alias).only("title")
        return AwpReview.objects.using(alias).prefetch_related(
            "book", models.Prefetch("book", queryset=books)
        )

    with pytest.raises(ValueError) as expected:
        list(rows(stock))
    cached = rows(stock).select_related("book").get(score=5)

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = rows(unified)
            assert await stochelo.alist(qs.filter(score=-1)) == []
            with pytest.raises(AwpReview.DoesNotExist):
                await qs.aget(score=-1)
            with pytest.raises(ValueError) as actual:
                await stochelo.alist(qs)
            assert str(actual.value) == str(expected.value)
            hit = await qs.select_related("book").aget(score=5)
            assert hit.book.pages == cached.book.pages
            assert hit.book.get_deferred_fields() == cached.book.get_deferred_fields()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_grouped_windows_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def ranked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=[F("n").desc(), F("pk").asc()]))
            .filter(pos__lte=3)
            .order_by("pos")
        )

    def groups(alias):
        return (
            AwpBook.objects.using(alias)
            .values("publisher_id")
            .annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=[F("n").desc(), F("publisher_id").asc()]))
            .filter(pos__lte=2)
            .order_by("pos")
        )

    def snapshot(rows):
        return [(row.pk, row.publisher.name, row.n, row.pos) for row in rows]

    expected = snapshot(ranked(stock).select_related("publisher"))
    expected_groups = list(groups(stock))
    assert len(expected) == 3

    async def verify():
        async with stochelo.aatomic(using=unified):
            top = ranked(unified)
            assert await top.acount() == len(expected)
            assert await top.aexists()
            assert await top.aaggregate(total=Sum("pos")) == {"total": 6}
            assert snapshot(await stochelo.alist(top.select_related("publisher"))) == expected
            batch = top.prefetch_related("publisher").aiterator(chunk_size=2)
            assert snapshot([row async for row in batch]) == expected
            assert await stochelo.alist(groups(unified)) == expected_groups
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    await AwpReview.objects.using(unified).acreate(book_id=expected[0][0], score=7)
                    assert (await ranked(unified).afirst()).n == expected[0][2] + 1
                    raise RuntimeError("roll back")
            assert (await ranked(unified).afirst()).n == expected[0][2]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_prefetch_deferred_key_inside_transaction(pg_env):
    stock, unified, seed = pg_env
    replacement = seed["books"][1].pk

    def reviews(alias):
        return AwpReview.objects.using(alias).order_by("pk")

    def rows(alias):
        return reviews(alias).only("score").prefetch_related("book__publisher")

    def snapshot(objects):
        return [(o.book_id, o.book.title, o.book.publisher.name, o.get_deferred_fields()) for o in objects]

    before = snapshot(rows(stock))
    with transaction.atomic(using=stock):
        reviews(stock).filter(score=5).update(book_id=replacement)
        expected = snapshot(rows(stock))
        transaction.set_rollback(True, using=stock)
    assert expected != before

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                await reviews(unified).filter(score=5).aupdate(book_id=replacement)
                qs = rows(unified)
                assert snapshot(await stochelo.alist(qs)) == expected
                batch = qs.aiterator(chunk_size=2)
                assert snapshot([obj async for obj in batch]) == expected
                if hasattr(models, "FETCH_RAISE"):
                    from django.core.exceptions import FieldFetchBlocked

                    with pytest.raises(FieldFetchBlocked):
                        await qs.fetch_mode(models.FETCH_RAISE).aget(score=5)
                    assert snapshot(await stochelo.alist(qs.fetch_mode(models.FETCH_PEERS))) == expected
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert snapshot(rows(stock)) == before


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_prefetch_alias_order(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def rows(alias, reverse):
        alias_lookup = models.Prefetch("book", to_attr="chosen")
        lookups = (alias_lookup, "chosen__publisher")
        qs = AwpReview.objects.using(alias).order_by("pk")
        return qs.prefetch_related(*(lookups[::-1] if reverse else lookups))

    def snapshot(qs):
        return [(obj.chosen.title, obj.chosen.publisher.name) for obj in qs]

    expected = snapshot(rows(stock, False))
    with pytest.raises(AttributeError) as error:
        list(rows(stock, True))

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(rows(unified, False)) == expected
        assert list(rows(unified, True).filter(score=-1)) == []
        with pytest.raises(AttributeError) as actual:
            list(rows(unified, True))
        assert str(actual.value) == str(error.value)
        if hasattr(models, "FETCH_RAISE"):
            with pytest.raises(AttributeError):
                list(rows(unified, True).only("score").fetch_mode(models.FETCH_RAISE))


def test_locked_window_rejects_autocommit(pg_env):
    stock, unified, _ = pg_env

    def locked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(pos=Window(RowNumber(), order_by="pk"))
            .filter(pos__lte=3)
            .select_for_update()
        )

    with pytest.raises(transaction.TransactionManagementError) as expected:
        locked(stock).get(pages=200)

    async def verify():
        with pytest.raises(transaction.TransactionManagementError) as got:
            await locked(unified).aget(pages=200)
        assert got.value.args == expected.value.args
        with pytest.raises(transaction.TransactionManagementError) as streamed:
            _ = [row async for row in locked(unified).aiterator(chunk_size=1)]
        assert streamed.value.args == expected.value.args
        assert await AwpBook.objects.using(unified).filter(pages=200).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_sliced_group_iterator_on_parent_session(pg_env):
    from asgiref.sync import async_to_sync

    stock, unified, _ = pg_env

    def groups(alias):
        return (
            AwpBook.objects.using(alias)
            .values("pages")
            .annotate(n=Count("pk"))
            .filter(n__gte=1)
            .order_by("pages")
            .values_list("n", "pages", "n")[1:]
        )

    before = list(groups(stock))
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).filter(pages=400).update(pages=401)
        expected = list(groups(stock))
        transaction.set_rollback(True, using=stock)
    assert before != expected

    async def read():
        return [row async for row in groups(unified).aiterator(chunk_size=2)]

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        AwpBook.objects.using(unified).filter(pages=400).update(pages=401)
        assert async_to_sync(read)() == expected
        transaction.set_rollback(True, using=unified)
    assert list(groups(stock)) == before


@pytest.mark.parametrize("locked", [False, True])
def test_compiled_reads_on_sync_session(pg_env, locked):
    stock, unified, _ = pg_env

    def rows(alias):
        books = AwpBook.objects.using(alias)
        if locked:
            return (
                books.annotate(pos=Window(RowNumber(), order_by="pk"))
                .filter(pos__lte=3)
                .select_for_update()
            )
        return (
            books.values("publisher_id")
            .annotate(total=Sum("pages"))
            .order_by("publisher_id")
            .values("total", publisher_key=F("publisher_id"))
        )

    def snapshot():
        qs = rows(stock)
        return qs.count(), qs.aggregate(total=Sum("pages")) if locked else list(qs)

    with transaction.atomic(using=stock):
        before = snapshot()
        AwpBook.objects.using(stock).filter(pages=200).update(pages=201)
        pending = snapshot()
        transaction.set_rollback(True, using=stock)
    assert before != pending

    async def verify():
        qs = rows(unified)
        assert await qs.acount() == pending[0]
        result = await qs.aaggregate(total=Sum("pages")) if locked else await stochelo.alist(qs)
        assert result == pending[1]

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        AwpBook.objects.using(unified).filter(pages=200).update(pages=201)
        asyncio.run(verify())
        transaction.set_rollback(True, using=unified)
    with transaction.atomic(using=stock):
        assert snapshot() == before


def test_grouped_projection_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by("id")
        groups = books.values("publisher_id").annotate(n=Count("reviews")).order_by("publisher_id")
        return (
            groups.values("n", publisher_key=F("publisher_id")),
            groups.values_list("n", F("publisher__name"), named=True),
            groups.values_list("n", "n")[1:],
            books.annotate(n=Count("reviews")).values_list(F("n") + F("pages"), flat=True),
        )

    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]
    assert all(rows for _, _, rows in expected)

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                actual = await stochelo.alist(qs)
                assert actual == rows
                if hasattr(rows[0], "_fields"):
                    assert actual[0]._fields == rows[0]._fields

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def _bulk_update_selected_books(rows, books):
    selected = [book.pk for book in rows]
    assert len(selected) == 2
    targets = AwpBook.objects.using(rows.db).filter(pk__in=selected)
    return targets.bulk_update(books, ["bonus"], batch_size=3)


@pytest.mark.parametrize("batch_size", [None, 2])
def test_ranked_bulk_update_reserves_parameters_for_the_filter(sqlite_env, batch_size):
    import sqlite3

    stock, _, _ = sqlite_env
    books = AwpBook.objects.using(stock)
    batch = list(books.order_by("pages", "id"))
    expected = {book.pk for book in batch[:2]}
    keys = [book.pk for book in batch]
    keys.extend(range(len(keys) - 45, 0))
    for book in batch:
        book.pages = 10000
    batch.append(AwpBook(pk=batch[0].pk, pages=20000))
    with transaction.atomic(using=stock), stochelo.patch_django():
        connection = connections[stock].connection
        limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
        previous = connection.setlimit(limit, 48)
        try:
            ranked = books.filter(id__in=keys).annotate(
                pos=Window(RowNumber(), order_by=["pages", "id"])
            ).filter(pos__lte=2)
            count = ranked.bulk_update(batch, ["pages"], batch_size=batch_size)
            assert count == (2 if batch_size is None else 3)
            assert set(books.filter(pages__gte=10000).values_list("id", flat=True)) == expected
            assert books.get(id=batch[0].pk).pages == (10000 if batch_size is None else 20000)
        finally:
            connection.setlimit(limit, previous)
        transaction.set_rollback(True, using=stock)


def _ranked_batch_with_duplicate_keys(books, first, second):
    keys = [first, second, *range(-34, 0)]
    ranked = books.filter(pk__in=keys).annotate(
        pos=Window(RowNumber(), order_by=["pages", "id"])
    ).filter(pos__lte=2)
    ids = [first, second, *range(-10, 0), first, second]
    return ranked, [AwpBook(pk=key, pages=10000 + i) for i, key in enumerate(ids)]


@pytest.mark.parametrize(
    "size, count, values",
    [(None, 2, [10000, 10001]), (12, 4, [10012, 10013]), (13, 3, [10000, 10013])],
)
def test_ranked_bulk_update_keeps_duplicate_keys_in_their_original_batch(sqlite_env, size, count, values):
    import sqlite3

    stock, _, _ = sqlite_env
    books = AwpBook.objects.using(stock)
    keys = list(books.order_by("id").values_list("id", flat=True)[:2])
    with transaction.atomic(using=stock), stochelo.patch_django():
        connection = connections[stock].connection
        limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
        previous = connection.setlimit(limit, 48)
        try:
            ranked, batch = _ranked_batch_with_duplicate_keys(books, *keys)
            assert ranked.bulk_update(batch, ["pages"], batch_size=size) == count
            assert list(books.filter(pk__in=keys).order_by("id").values_list("pages", flat=True)) == values
        finally:
            connection.setlimit(limit, previous)
        transaction.set_rollback(True, using=stock)


@pytest.mark.parametrize("ranked", [False, True])
@pytest.mark.parametrize("expression", ["predicate", "subquery", "iterator"])
def test_async_bulk_update_resolves_boolean_assignments(pg_env, ranked, expression):
    stock, unified, _ = pg_env
    original = list(AwpBook.objects.using(stock).order_by("id").values_list("id", "active")[:3])
    keys = [pk for pk, _ in original]
    predicate = Q(pk__range=(keys[1], keys[2]))

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                books = AwpBook.objects.using(unified)
                value = predicate
                if expression == "subquery":
                    value = books.filter(pk=OuterRef("pk")).annotate(matches=predicate).values("matches")[:1]
                elif expression == "iterator":
                    value = Q(pk__range=iter(keys[1:]))
                items = [AwpBook(id=pk, active=value) for pk in keys]
                rows = books.alias(pos=Window(RowNumber(), order_by="id")).filter(pos__lte=2) if ranked else books
                assert await rows.abulk_update(items, ["active"]) == (2 if ranked else 3)
                flags = books.order_by("id").values_list("active", flat=True)[:3]
                assert await stochelo.alist(flags) == [False, True, original[2][1] if ranked else True]
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert list(AwpBook.objects.using(stock).order_by("id").values_list("id", "active")[:3]) == original


def test_ranked_async_bulk_update_keeps_duplicate_keys_in_their_original_batch(pg_env, monkeypatch):
    stock, unified, _ = pg_env
    keys = list(AwpBook.objects.using(stock).order_by("id").values_list("id", flat=True)[:2])
    monkeypatch.setattr(type(connections[unified].features), "max_query_params", 48)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                books = AwpBook.objects.using(unified)
                ranked, batch = _ranked_batch_with_duplicate_keys(books, *keys)
                assert await ranked.abulk_update(batch, ["pages"], batch_size=13) == 3
                pages = books.filter(pk__in=keys).order_by("id").values_list("pages", flat=True)
                assert await stochelo.alist(pages) == [10000, 10013]
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize(
    "branch", ["predicate", "condition", "result", "default", "cast", "func", "lookup", "child", "rhs"],
)
@pytest.mark.parametrize("batch_size", [None, 1])
def test_ranked_bulk_update_preserves_one_shot_predicates(sqlite_env, branch, batch_size):
    stock, _, _ = sqlite_env
    books = AwpBook.objects.using(stock)
    keys = list(books.order_by("id").values_list("id", flat=True)[:3])
    value = Q(pk__in=iter(keys[:2])) | Q(pk=keys[2])
    if branch == "condition":
        value = Case(When(value, then=Value(True)), default=Value(False))
    elif branch == "result":
        value = Case(When(pk__gt=0, then=value), default=Value(False))
    elif branch == "default":
        value = Case(When(pk=keys[2], then=Value(False)), default=value)
    elif branch == "cast":
        value = Cast(value, models.BooleanField())
    elif branch == "func":
        value = Func(value, Value(False), function="COALESCE", output_field=models.BooleanField())
    elif branch == "lookup":
        value = Exact(Cast(value, models.BooleanField()), Value(True))
    elif branch == "child":
        value = Q(Cast(value, models.BooleanField()))
    elif branch == "rhs":
        value = Q(active=~value)
    items = [AwpBook(pk=pk, active=value) for pk in keys]
    with transaction.atomic(using=stock), stochelo.patch_django():
        books.filter(pk__in=keys).update(active=False)
        ranked = books.alias(pos=Window(RowNumber(), order_by="id")).filter(pos__lte=2)
        assert ranked.bulk_update(items, ["active"], batch_size=batch_size) == 2
        assert list(books.order_by("id").values_list("active", flat=True)[:3]) == [True, True, False]
        assert all(item.active is value for item in items)
        transaction.set_rollback(True, using=stock)


@pytest.mark.parametrize("parameters, count", [(36, 3), (14, 10)])
@pytest.mark.parametrize(
    "field, expression", [("bonus", Coalesce("bonus", 0) + 7), ("active", Q(pages__range=(300, 500)))]
)
def test_ranked_bulk_update_counts_parameters_in_assigned_expressions(
    sqlite_env, parameters, count, field, expression,
):
    import sqlite3

    stock, _, _ = sqlite_env
    books = AwpBook.objects.using(stock)
    original = list(books.order_by("id").values_list("id", field, expression)[:3])
    keys = [pk for pk, _, _ in original] + list(range(len(original) - parameters, 0))
    items = [AwpBook(pk=pk, **{field: expression}) for pk in keys[:count]]
    with transaction.atomic(using=stock), stochelo.patch_django():
        connection = connections[stock].connection
        limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
        previous = connection.setlimit(limit, 48)
        try:
            ranked = books.filter(pk__in=keys).alias(pos=Window(RowNumber(), order_by="id")).filter(pos__lte=2)
            assert ranked.bulk_update(items, [field]) == 2
            expected = [value for _, _, value in original[:2]] + [original[2][1]]
            assert list(books.order_by("id").values_list(field, flat=True)[:3]) == expected
        finally:
            connection.setlimit(limit, previous)
        transaction.set_rollback(True, using=stock)


@pytest.mark.parametrize("bulk", [False, True])
def test_ranked_update_inside_transaction(pg_env, bulk):
    stock, unified, _ = pg_env

    def ranked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=[F("n").desc(), F("pk").asc()]))
            .filter(pos__lte=2)
        )

    def result(alias):
        return AwpBook.objects.using(alias).order_by("pk").values_list("pk", "bonus")

    before = list(result(stock))
    books = list(AwpBook.objects.using(stock).order_by("pk"))
    for book in books:
        book.bonus = book.pages + 2
    with transaction.atomic(using=stock):
        rows = ranked(stock)
        if bulk:
            expected = _bulk_update_selected_books(rows, books)
        else:
            expected = rows.update(bonus=F("pages") + 2)
        after = list(result(stock))
        transaction.set_rollback(True, using=stock)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                rows = ranked(unified)
                if bulk:
                    count = await rows.abulk_update(books, ["bonus"], batch_size=3)
                else:
                    assert await stochelo.alist(rows)
                    count = await rows.aupdate(bonus=F("pages") + 2)
                    assert rows._result_cache is None
                assert count == expected
                assert await stochelo.alist(result(unified)) == after
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert list(result(stock)) == before


@pytest.mark.parametrize("shape", ["first", "second", "distinct", "window"])
def test_ranked_related_prefetch_inside_transaction(pg_env, shape):
    stock, unified, seed = pg_env
    changed = seed["books"][0].pk

    def rows(alias):
        books = AwpBook.objects.using(alias).order_by("-pages", "pk")
        if shape == "first":
            books = books[:1]
        elif shape == "second":
            books = books.only("title")[1:2]
        elif shape == "distinct":
            books = books.order_by("publisher_id", "-pages", "pk").distinct("publisher_id")
        else:
            books = books.annotate(
                pos=Window(RowNumber(), partition_by=F("publisher_id"), order_by=F("pages").desc())
            ).filter(pos=1)
        return AwpPublisher.objects.using(alias).order_by("pk").prefetch_related(
            models.Prefetch("books", queryset=books, to_attr="chosen")
        )

    def snapshot(publishers):
        return [
            (p.pk, [(b.publisher_id, b.title, b.get_deferred_fields()) for b in p.chosen])
            for p in publishers
        ]

    before = snapshot(rows(stock))
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).filter(pk=changed).update(pages=999)
        expected = snapshot(rows(stock))
        transaction.set_rollback(True, using=stock)
    assert before != expected

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                await AwpBook.objects.using(unified).filter(pk=changed).aupdate(pages=999)
                qs = rows(unified)
                assert snapshot(await stochelo.alist(qs)) == expected
                assert snapshot([obj async for obj in qs.aiterator(chunk_size=2)]) == expected
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert snapshot(rows(stock)) == before


@pytest.mark.parametrize("invalid", [False, True])
def test_asave_field_iterator_on_expression_fallback(pg_env, invalid):
    from django.db.models.functions import Floor

    stock, unified, data = pg_env
    original = data["publishers"][0]
    publishers = AwpPublisher.objects.using(stock)

    def verify(alias):
        row = publishers.get(pk=original.pk)
        row.name = "unselected"
        row.base_offset = F("missing") if invalid else Floor(F("base_offset") * 1.25)
        try:
            save = row.asave(using=alias, update_fields=iter(["base_offset"]))
            if invalid:
                with pytest.raises(FieldError):
                    asyncio.run(save)
            else:
                asyncio.run(save)
            saved = publishers.get(pk=original.pk)
            assert saved.name == original.name
            assert saved.base_offset == (original.base_offset if invalid else 12)
        finally:
            publishers.filter(pk=original.pk).update(
                name=original.name, base_offset=original.base_offset
            )

    verify(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        verify(unified)


@pytest.mark.parametrize("mode", ["sync", "async", "transaction"])
def test_exhausted_update_fields_does_not_insert(pg_env, mode):
    from contextlib import nullcontext

    stock, unified, _ = pg_env
    rows = AwpPublisher.objects.using(stock).filter(name="unintended insert")

    def verify(alias):
        obj = AwpPublisher(name="unintended insert")

        async def save():
            scope = stochelo.aatomic(using=alias) if mode == "transaction" else nullcontext()
            async with scope:
                with pytest.raises(AssertionError):
                    await obj.asave(using=alias, update_fields=iter(()))
                await obj.asave(using=alias, update_fields=[])

        if mode == "sync":
            with pytest.raises(AssertionError):
                obj.save(using=alias, update_fields=iter(()))
            obj.save(using=alias, update_fields=[])
        else:
            asyncio.run(save())
        assert obj.pk is None
        assert obj._state.adding
        assert not rows.exists()

    try:
        if mode != "transaction":
            verify(stock)
        with stochelo.patch_django(), stochelo.direct_driver():
            verify(unified)
    finally:
        rows.delete()


@pytest.mark.parametrize("allowed", [False, True])
def test_async_upsert_assigns_relation_before_next_default(pg_env, monkeypatch, allowed):
    from django.db import router

    stock, unified, data = pg_env
    first, second = data["books"][:2]
    reviews = AwpReview.objects.using(stock)
    original = reviews.filter(book=first).first()
    book = AwpBook.objects.using(unified).get(pk=second.pk)
    calls = []

    class Policy:
        def allow_relation(self, related, instance, **hints):
            calls.append("router")
            return allowed

    def score():
        calls.append("score")
        return 6.25 if calls[0] == "router" else 93.25

    async def update():
        async with stochelo.aatomic(using=unified):
            return await AwpReview.objects.using(unified).aupdate_or_create(
                pk=original.pk, defaults={"book": book, "score": score}
            )

    monkeypatch.setattr(router, "routers", [Policy()])
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            if allowed:
                row, created = asyncio.run(update())
                assert not created and row.score == 6.25
            else:
                with pytest.raises(ValueError, match="router prevents"):
                    asyncio.run(update())
        assert calls == (["router", "score"] if allowed else ["router"])
        saved = reviews.get(pk=original.pk)
        expected = (second.pk, 6.25) if allowed else (first.pk, original.score)
        assert (saved.book_id, saved.score) == expected
    finally:
        reviews.filter(pk=original.pk).update(book_id=first.pk, score=original.score)


def test_locked_window_totals_in_async_transaction(pg_env):
    stock, unified, _ = pg_env

    def ranked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(pos=Window(RowNumber(), order_by="pk"))
            .filter(pos__lte=3)
            .select_for_update()
        )

    with transaction.atomic(using=stock):
        expected = ranked(stock).aggregate(total=Sum("pages"))
    assert expected == {"total": 1200}

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await ranked(unified).acount() == 3
            assert await ranked(unified).aaggregate(total=Sum("pages")) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_locked_distinct_exists_keeps_postgres_error(pg_env):
    _, unified, _ = pg_env

    async def verify():
        with pytest.raises(NotSupportedError) as caught:
            async with stochelo.aatomic(using=unified):
                await AwpBook.objects.using(unified).distinct().select_for_update().aexists()
        assert caught.value.__cause__.sqlstate == "0A000"

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_locked_related_fields_validate_after_empty_query(pg_env):
    _, unified, _ = pg_env

    async def verify():
        async with stochelo.aatomic(using=unified):
            books = AwpBook.objects.using(unified).select_related("publisher")
            locked = books.select_for_update(of=("missing",))
            assert await stochelo.alist(locked.none()) == []
            with pytest.raises(FieldError, match="missing"):
                await stochelo.alist(locked)
            assert await books.acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_ranked_update_preserves_postgres_lock_error(pg_env):
    _, unified, _ = pg_env

    async def verify():
        with pytest.raises(NotSupportedError) as caught:
            async with stochelo.aatomic(using=unified):
                await (
                    AwpBook.objects.using(unified)
                    .annotate(n=Count("reviews"))
                    .annotate(pos=Window(RowNumber(), order_by=F("n").desc()))
                    .filter(pos=1)
                    .select_for_update()
                    .aupdate(bonus=1)
                )
        assert caught.value.__cause__.sqlstate == "0A000"

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("method", ["update", "bulk_update", "delete"])
def test_ranked_writes_on_sync_session(pg_env, method):
    stock, unified, _ = pg_env

    def ranked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=[F("n").desc(), F("pk").asc()]))
            .filter(pos__lte=2)
        )

    def snapshot(alias):
        return AwpBook.objects.using(alias).order_by("pk").values_list("pk", "bonus")

    books = list(AwpBook.objects.using(stock).order_by("pk"))
    for book in books:
        book.bonus = book.pages + 1
    before = list(snapshot(stock))
    with transaction.atomic(using=stock):
        rows = ranked(stock)
        if method == "delete":
            expected = rows.delete()
        elif method == "bulk_update":
            expected = _bulk_update_selected_books(rows, books)
        else:
            expected = rows.update(bonus=F("pages") + 1)
        pending = list(snapshot(stock))
        transaction.set_rollback(True, using=stock)
    assert pending != before

    async def write():
        rows = ranked(unified)
        if method == "delete":
            actual = await rows.adelete()
        elif method == "bulk_update":
            actual = await rows.abulk_update(books, ["bonus"], batch_size=3)
        else:
            actual = await rows.aupdate(bonus=F("pages") + 1)
        assert actual == expected
        assert await stochelo.alist(snapshot(unified)) == pending

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        asyncio.run(write())
        transaction.set_rollback(True, using=unified)
    assert list(snapshot(stock)) == before


def test_window_delete_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def ranked(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=[F("n").desc(), F("pk").asc()]))
            .filter(pos__lte=2)
            .select_for_update()
        )

    def ids(alias):
        return AwpBook.objects.using(alias).order_by("pk").values_list("pk", flat=True)

    before = list(ids(stock))
    with transaction.atomic(using=stock):
        expected = ranked(stock).delete()
        after = list(ids(stock))
        transaction.set_rollback(True, using=stock)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                rows = ranked(unified)
                with pytest.raises(TypeError, match="distinct"):
                    await rows.distinct("pk").adelete()
                with pytest.raises(TypeError, match="limit"):
                    await rows[:1].adelete()
                assert await rows.adelete() == expected
                assert await stochelo.alist(ids(unified)) == after
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert list(ids(stock)) == before


def test_retained_upsert_lookups_inside_transaction(pg_env):
    stock, unified, seed = pg_env
    book = seed["books"][0].pk

    def ranked(alias):
        return (
            AwpReview.objects.using(alias)
            .annotate(n=Count("book"))
            .annotate(pos=Window(RowNumber(), order_by=F("score").desc()))
            .filter(pos=1)
            .prefetch_related("book")
        )

    def snapshot(result):
        obj, created = result
        return created, obj.score, obj.n, obj.pos, obj.book.title

    with transaction.atomic(using=stock):
        AwpReview.objects.using(stock).filter(score=5).update(score=8)
        expected = snapshot(ranked(stock).get_or_create())
        transaction.set_rollback(True, using=stock)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                reviews = AwpReview.objects.using(unified)
                filtered = reviews.annotate(
                    known=models.FilteredRelation("book", condition=Q(book__pages__gt=10))
                ).filter(known__pages__gt=30)
                obj, created = await filtered.aupdate_or_create(score=5, defaults={"score": 8})
                assert not created and obj.book_id == book
                assert snapshot(await ranked(unified).aget_or_create()) == expected
                with pytest.raises(NotSupportedError) as error:
                    await ranked(unified).aupdate_or_create(defaults={"score": 9})
                assert error.value.__cause__.sqlstate == "0A000"
                combined = reviews.filter(score=8).order_by().union(reviews.filter(score=99).order_by())
                hit, created = await combined.aget_or_create()
                assert not created and hit.pk == obj.pk
                with pytest.raises(NotSupportedError, match="after union"):
                    await combined.aget_or_create(score=8)
                with pytest.raises(FieldError):
                    await reviews.select_related("missing").aget_or_create(score=8)
                with pytest.raises(NotSupportedError, match="separate connection"):
                    await reviews.extra(where=["1=1"]).aget_or_create(score=8)
                assert (await reviews.aget(pk=obj.pk)).score == 8
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert not AwpReview.objects.using(stock).filter(score=8).exists()


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("custom_router", [False, True])
def test_async_upsert_respects_relation_routing(pg_env, monkeypatch, atomic, custom_router):
    from django.db import router

    stock, unified, data = pg_env
    first, second = data["books"][:2]
    reviews = AwpReview.objects.using(stock)
    original = reviews.filter(book=first).first()
    book = AwpBook.objects.using(unified).get(pk=second.pk) if custom_router else second
    calls = []

    class BlockChange:
        def allow_relation(self, related, instance, **hints):
            calls.append((related.pk, instance.pk, instance.score))
            return False

    monkeypatch.setattr(router, "routers", [BlockChange()] if custom_router else [])

    async def verify():
        rows = AwpReview.objects.using(unified)
        with pytest.raises(ValueError, match="router prevents"):
            await rows.aupdate_or_create(
                pk=original.pk, defaults={"score": 6.25, "book": book}
            )
        saved = await rows.aget(pk=original.pk)
        assert (saved.book_id, saved.score) == (first.pk, original.score)

    async def run():
        if atomic:
            async with stochelo.aatomic(using=unified):
                await verify()
        else:
            await verify()

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(run())
        if custom_router:
            assert calls == [(second.pk, original.pk, 6.25)]
    finally:
        reviews.filter(pk=original.pk).update(book_id=first.pk, score=original.score)


def test_projected_get_or_create_inside_transaction(pg_env):
    stock, unified, seed = pg_env

    def publishers(alias):
        return AwpPublisher.objects.using(alias).annotate(total=Count("books")).prefetch_related("books")

    def reviews(alias):
        return AwpReview.objects.using(alias).select_related("book").only("score", "book__title")

    def snapshot(result):
        obj, created = result
        return created, obj.total, sorted(book.pages for book in obj.books.all())

    def related(result):
        obj, created = result
        return created, obj.get_deferred_fields(), obj.book.title, obj.book.get_deferred_fields()

    expected = snapshot(publishers(stock).get_or_create(name="North Press"))
    expected_review = related(reviews(stock).get_or_create(score=5))
    pk = seed["publishers"][0].pk

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                rows = publishers(unified)
                assert snapshot(await rows.aget_or_create(name="North Press")) == expected
                assert related(await reviews(unified).aget_or_create(score=5)) == expected_review
                names = rows.values_list("name", flat=True)
                assert await names.aget_or_create(pk=pk) == ("North Press", False)
                with pytest.raises(AwpPublisher.MultipleObjectsReturned):
                    await rows.aget_or_create(total__gt=0)
                obj, created = await rows.aget_or_create(name="Pending")
                assert created and not hasattr(obj, "total")
                assert snapshot(await rows.aget_or_create(name="Pending")) == (False, 0, [])
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert not publishers(stock).filter(name="Pending").exists()


@pytest.mark.parametrize("mode", ["sqlite", "postgres", "async"])
def test_bulk_write_preserves_assigned_relations(request, monkeypatch, mode):
    from django.db import router

    stock, unified, data = request.getfixturevalue("sqlite_env" if mode == "sqlite" else "pg_env")
    first, second = data["books"][:2]
    monkeypatch.setattr(router, "routers", [])
    rows = AwpReview.objects.using(unified)
    saved = AwpReview.objects.using(stock).filter(pk=92)
    original = AwpReview(pk=92, book=first, score=6.25)
    replacement = AwpReview(pk=92, book=second, score=8.5)
    assert original._state.db == replacement._state.db == stock

    async def write():
        async with stochelo.aatomic(using=unified):
            await rows.abulk_create([original])
            assert (await rows.aget(pk=92)).book_id == first.pk
            assert await rows.abulk_update([replacement], ["book"]) == 1

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            if mode == "async":
                asyncio.run(write())
            else:
                rows.bulk_create([original])
                assert saved.get().book_id == first.pk
                assert rows.bulk_update([replacement], ["book"]) == 1
        assert original._state.db == unified
        assert replacement._state.db == stock
        assert replacement.book is second
        assert saved.values_list("book_id", "score").get() == (second.pk, 6.25)
    finally:
        saved.delete()


@pytest.mark.parametrize("method", ["save", "partial", "update_or_create"])
@pytest.mark.parametrize("subquery", [False, True])
def test_async_save_resolves_boolean_assignments(pg_env, method, subquery):
    stock, unified, _ = pg_env
    original = AwpBook.objects.using(stock).order_by("id").values_list("id", "pages", "active").first()
    pk, pages, _ = original

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                books = AwpBook.objects.using(unified)
                assert await books.filter(pk=pk).aupdate(pages=pages + 1, active=False) == 1
                value = Q(pages=pages + 1)
                if subquery:
                    value = books.filter(pk=OuterRef("pk")).annotate(matches=value).values("matches")[:1]
                if method == "update_or_create":
                    book, created = await books.aupdate_or_create(pk=pk, defaults={"active": value})
                    assert not created
                else:
                    book = await books.aget(pk=pk)
                    book.active = value
                    await book.asave(update_fields=["active"] if method == "partial" else None)
                assert book.active is True
                assert await books.filter(pk=pk, active=True).aexists()
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert AwpBook.objects.using(stock).values_list("id", "pages", "active").get(pk=pk) == original


def test_projected_update_or_create_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def rows(alias):
        return (
            AwpPublisher.objects.using(alias)
            .annotate(offset_before=F("base_offset"))
            .prefetch_related("books")
        )

    def snapshot(result):
        obj, created = result
        return created, obj.offset_before, obj.base_offset, sorted(book.pages for book in obj.books.all())

    with transaction.atomic(using=stock):
        expected = snapshot(rows(stock).update_or_create(name="North Press", defaults={"base_offset": 17}))
        transaction.set_rollback(True, using=stock)

    calls = []

    def offset():
        calls.append(True)
        return 17

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                qs = rows(unified)
                defaults = {"base_offset": offset}
                assert snapshot(await qs.aupdate_or_create(name="North Press", defaults=defaults)) == expected
                assert await qs.filter(base_offset=17).aexists()
                obj, created = await qs.aupdate_or_create(
                    name="New", defaults=defaults, create_defaults={"base_offset": 23}
                )
                assert created and obj.base_offset == 23
                with pytest.raises(AwpPublisher.MultipleObjectsReturned):
                    await qs.aupdate_or_create(offset_before__gte=17, defaults=defaults)
                with pytest.raises(NotSupportedError) as error:
                    await qs.distinct().aupdate_or_create(name="New", defaults=defaults)
                assert error.value.__cause__.sqlstate == "0A000"
                assert calls == [True]
                assert (await qs.aget(pk=obj.pk)).base_offset == 23
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert rows(stock).get(name="North Press").base_offset == 10
    assert not rows(stock).filter(name="New").exists()


def test_annotated_delete_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def books(alias):
        return AwpBook.objects.using(alias).annotate(n=Count("reviews")).filter(n__gte=2)

    def reviews(alias):
        return AwpReview.objects.using(alias).alias(adjusted=F("score") + 1).filter(adjusted__lt=5)

    def remaining(alias):
        return [
            model.objects.using(alias).order_by("pk").values_list("pk", flat=True)
            for model in (AwpBook, AwpReview)
        ]

    before = [list(qs) for qs in remaining(stock)]
    with transaction.atomic(using=stock):
        deleted_reviews = reviews(stock).delete()
        deleted_books = books(stock).delete()
        after = [list(qs) for qs in remaining(stock)]
        transaction.set_rollback(True, using=stock)

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                assert await reviews(unified).none().adelete() == (0, {})
                assert await reviews(unified).adelete() == deleted_reviews
                selected = books(unified).prefetch_related("reviews")
                assert await stochelo.alist(selected)
                assert await selected.adelete() == deleted_books
                assert selected._result_cache is None
                assert [await stochelo.alist(qs) for qs in remaining(unified)] == after
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert [list(qs) for qs in remaining(stock)] == before


@pytest.mark.parametrize(
    "lookup, error",
    [("missing", AttributeError), ("book__missing", AttributeError), ("score", ValueError), ("pk", ValueError)],
)
def test_async_prefetch_validates_returned_rows(pg_env, lookup, error):
    stock, unified, _ = pg_env

    def rows(alias):
        return AwpReview.objects.using(alias).only("score").prefetch_related(lookup)

    with pytest.raises(error) as expected:
        list(rows(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = rows(unified)
            assert await stochelo.alist(qs.filter(score=-1)) == []
            with pytest.raises(AwpReview.DoesNotExist):
                await qs.aget(score=-1)
            with pytest.raises(error) as actual:
                await stochelo.alist(qs)
            assert str(actual.value) == str(expected.value)
            assert await qs.acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_prefetch_field_destinations(pg_env):
    stock, unified, _ = pg_env

    def rows(alias, target):
        return AwpReview.objects.using(alias).prefetch_related(models.Prefetch("book", to_attr=target))

    def snapshot(obj):
        return obj.score, obj.book.title, obj.get_deferred_fields()

    expected = snapshot(rows(stock, "score").only("id").get(pk=1))
    with pytest.raises(ValueError) as conflict:
        rows(stock, "book").get(pk=1)

    async def verify():
        async with stochelo.aatomic(using=unified):
            existing = rows(unified, "score").only("id")
            assert snapshot(await existing.aget(pk=1)) == expected
            same = rows(unified, "book")
            with pytest.raises(ValueError) as error:
                await same.aget(pk=1)
            assert str(error.value) == str(conflict.value)
            assert await stochelo.alist(same.filter(pk=-1)) == []
            hit = await same.select_related("book").aget(pk=1)
            assert hit.book.title == expected[1]
            reverse = AwpPublisher.objects.using(unified).only("id").prefetch_related(
                models.Prefetch("books", to_attr="name")
            )
            assert (await reverse.aget(pk=1)).name == "North Press"

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("group_first", [False, True])
def test_grouped_page_exists_keeps_projected_columns(request, env, group_first):
    stock, unified, _ = request.getfixturevalue(env)

    def groups(alias):
        books = AwpBook.objects.using(alias).order_by("pk")
        if group_first:
            books = books.values("publisher_id")
        return books.annotate(n=Count("reviews"))

    def pages(alias):
        rows = groups(alias)
        scores = rows.values_list("pk", "reviews__score")
        keys = rows.values_list("pk")
        return (
            scores[5:], keys[5:], scores[6:], scores[5:6],
            scores.filter(n__gt=1), keys.filter(n__gt=1),
        )

    expected = [bool(list(qs)) for qs in pages(stock)]
    assert expected == [True, False, False, True, False, True]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await qs.aexists() for qs in pages(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [qs.exists() for qs in pages(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("having", [False, True])
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
def test_grouped_exists_writes_keep_projected_columns(request, env, having, operation):
    stock, unified, _ = request.getfixturevalue(env)
    original = list(AwpBook.objects.using(stock).order_by("pk").values_list("pk", "title"))
    expected = [] if having else [original[0][0]]

    def matches(books):
        scores = (
            books.filter(pk=OuterRef("pk")).order_by("pk")
            .annotate(n=Count("reviews")).values_list("pk", "reviews__score")
        )
        return Exists(scores.filter(n__gt=1) if having else scores[1:])

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        books = AwpBook.objects.using(unified).order_by("pk")
        targets = books.filter(matches(books))
        if operation == "update":
            changed = targets.update(title="revised")
        elif operation == "bulk":
            items = [AwpBook(pk=pk, title="revised") for pk, _ in original]
            changed = targets.bulk_update(items, ["title"], batch_size=2)
        else:
            changed = targets.delete()[1].get(AwpBook._meta.label, 0)
        assert changed == len(expected)
        assert list(books.values_list("pk", "title")) == [
            (pk, "revised" if pk in expected else title)
            for pk, title in original if operation != "delete" or pk not in expected
        ]
        transaction.set_rollback(True, using=unified)
    assert list(AwpBook.objects.using(stock).order_by("pk").values_list("pk", "title")) == original


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("project", [False, True])
def test_grouped_exists_keeps_selected_scalar_expressions(request, env, project):
    stock, unified, _ = request.getfixturevalue(env)

    def groups(alias):
        publishers = AwpPublisher.objects.using(alias).order_by("pk")
        rows = publishers.annotate(n=Count("books")).annotate(key=-Random())
        if project:
            return rows.values("pk", "n", "key")
        return rows

    expected = len(list(groups(stock)))
    assert expected == 6
    assert groups(stock)[3:].exists()
    assert groups(stock).values("n")[3:].exists() is project

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await groups(unified)[3:].aexists()
            assert not await groups(unified)[expected:].aexists()
            assert await groups(unified).values("n")[3:].aexists() is project

    with stochelo.patch_django(), stochelo.direct_driver():
        assert groups(unified).count() == expected
        assert groups(unified)[3:].exists()
        assert not groups(unified)[expected:].exists()
        assert groups(unified).values("n")[3:].exists() is project
        if env == "pg_env":
            asyncio.run(verify())


def test_grouped_subquery_ordering_inside_transaction(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        reviews = AwpReview.objects.using(alias).filter(book_id=OuterRef("pk")).order_by("-score")
        best = Subquery(reviews.values("score")[:1])
        totals = books.values("active").annotate(n=Count("reviews"))
        return (
            totals.order_by(Exists(reviews).desc(), "active", "n"),
            totals.order_by(best.asc(nulls_last=True), "active", "n").values("n")[1:3],
            books.order_by(Exists(reviews), "active", "pk")
            .values("active").annotate(n=Count("reviews")).values_list("n", flat=True),
        )

    expected = [(len(rows), bool(rows), rows) for rows in map(list, queries(stock))]
    assert all(rows for _, _, rows in expected)

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("raw", [False, True])
def test_correlated_exists_keeps_scalar_group_keys(request, env, raw):
    from django.db.models.expressions import RawSQL

    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        publishers = AwpPublisher.objects.using(alias).order_by("name")
        key = RawSQL("RANDOM()", []) if raw else -Random()
        per_book = (
            publishers.filter(pk=OuterRef("pk"))
            .annotate(n=Count("books"), group_key=key)
            .values("n", "group_key")
        )
        second = Exists(per_book[1:])
        return (
            publishers.annotate(multiple=second).values_list("multiple", flat=True),
            publishers.filter(second).values_list("name", flat=True),
        )

    expected = [list(qs) for qs in queries(stock)]
    assert expected == [[False, True, True], ["North Press", "South House"]]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await stochelo.alist(qs) for qs in queries(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


def test_combined_foreign_key_hidden_ordering(pg_env, monkeypatch):
    stock, unified, _ = pg_env
    monkeypatch.setattr(AwpPublisher._meta, "ordering", ["-name"])

    def books(alias):
        rows = AwpBook.objects.using(alias).order_by()
        return rows.filter(pages__lte=400).union(rows.filter(pages__gt=400))

    expected = list(books(stock).order_by("publisher", "pk"))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = books(unified)
            assert await stochelo.alist(rows.order_by("publisher", "pk")) == expected
            titles = AwpBook.objects.using(unified).order_by().values("title")
            hidden = titles.union(titles.all()).order_by("publisher")
            with pytest.raises(DatabaseError, match="ORDER BY term"):
                await stochelo.alist(hidden)
            assert await hidden.acount() == len(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_change_combined_projection_inside_transaction(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        rows = AwpBook.objects.using(alias).order_by().values("id", "publisher_id")
        combined = getattr(rows, operation)(rows.filter(pages__gt=350)).order_by("id")
        return (
            combined.values("publisher_id", "id"),
            combined.values_list("id", flat=True),
            combined.values_list("publisher_id", "id", named=True)[1:3],
        )

    books = AwpBook.objects.using(stock).order_by().values("id", "publisher_id")
    selected = list(getattr(books, operation)(books.filter(pages__gt=350)).order_by("id"))
    assert len(selected) > 1
    expected = (
        selected,
        [row["id"] for row in selected],
        [(row["publisher_id"], row["id"]) for row in selected[1:3]],
    )

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == len(rows)
                assert await qs.aexists() == bool(rows)
                assert await qs.aaggregate(n=Count("*")) == {"n": len(rows)}
                assert [item async for item in qs.aiterator(chunk_size=2)] == rows
            names = await stochelo.alist(queries(unified)[-1])
            assert names[0]._fields == ("publisher_id", "id")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_select_related(pg_env, operation):
    stock, unified, _ = pg_env

    def query(alias):
        reviews = AwpReview.objects.using(alias).order_by().select_related("book__publisher")
        return getattr(reviews, operation)(reviews.filter(score__gte=4)).order_by("pk")

    def snapshot(rows):
        return [
            (r.pk, r.book.title, r.book.meta, r.book.price, r.book.publisher.name)
            for r in rows
        ]

    expected = snapshot(query(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = query(unified)
            assert await rows.acount() == len(expected)
            assert snapshot([r async for r in rows.aiterator(chunk_size=1)]) == expected
            assert snapshot(await stochelo.alist(rows)) == expected
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    await AwpPublisher.objects.using(unified).aupdate(name="pending")
                    first = await query(unified).afirst()
                    assert first.book.publisher.name == "pending"
                    raise RuntimeError("roll back")
            assert snapshot([await query(unified).afirst()]) == expected[:1]

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = list(query(unified))
        assert all("book" in r._state.fields_cache for r in rows)
        assert all("publisher" in r.book._state.fields_cache for r in rows)
        assert snapshot(rows) == expected
        asyncio.run(verify())


@pytest.mark.parametrize("shape", ["all", "slice", "empty", "none"])
def test_async_decimal_aggregate_output(pg_env, shape):
    stock, unified, _ = pg_env

    def books(alias):
        qs = AwpBook.objects.using(alias)
        if shape == "slice":
            return qs.order_by("pk")[:3]
        if shape == "none":
            return qs.none()
        if shape == "empty":
            return qs.filter(pages__lt=0)
        return qs

    def aggregates():
        decimal = DecimalField(max_digits=12, decimal_places=2)
        return {
            "total": Sum("price", output_field=decimal, default=0),
            "average": Avg("rating", output_field=decimal),
            "minimum": Min("pages", output_field=decimal),
            "maximum": Max("price", output_field=decimal),
            "count": Count("pk", output_field=decimal, filter=Q(active=True)),
        }

    expected = books(stock).aggregate(**aggregates())

    async def verify():
        async with stochelo.aatomic(using=unified):
            result = await books(unified).aaggregate(**aggregates())
            assert result == expected
            assert all(type(result[k]) is type(v) for k, v in expected.items())

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(AnyValue is None, reason="AnyValue requires Django 6.0+")
@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_deferred_combined_annotation_ordering(pg_env, operation):
    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias).order_by()
        branch = books.only("title").annotate(
            size=F("pages") + 1, imprint=F("publisher__name"), released=F("pubdate")
        )
        combined = getattr(branch, operation)(branch.filter(pages__gte=350))
        return combined.order_by("-size", "imprint", "pk")

    def snapshot(rows):
        return [
            (b.pk, b.title, b.size, b.imprint, b.released, b.get_deferred_fields())
            for b in rows
        ]

    expected = snapshot(query(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = query(unified)
            assert await rows.acount() == len(expected)
            assert snapshot(await stochelo.alist(rows)) == expected
            assert snapshot([await query(unified).afirst()]) == expected[:1]

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(query(unified)) == expected
        asyncio.run(verify())


def test_unsupported_any_value_in_async_transaction(pg_env, monkeypatch):
    _, unified, _ = pg_env
    monkeypatch.setattr(type(connections[unified].features), "supports_any_value", False)

    async def verify():
        books = AwpBook.objects.using(unified)
        titles = books.values("id").annotate(sample=AnyValue("title"))
        async with stochelo.aatomic(using=unified):
            with pytest.raises(NotSupportedError, match="ANY_VALUE is not supported"):
                await books.aaggregate(rating=AnyValue("rating"))
            with pytest.raises(NotSupportedError, match="ANY_VALUE is not supported"):
                await titles.union(titles).acount()
            assert await titles.acount() == await books.acount() > 0
            assert await titles.aaggregate(n=Count("*")) == {"n": await books.acount()}
            annotated = books.annotate(sample=AnyValue("pages"))
            assert await annotated.aaggregate(total=Sum("pages")) == await books.aaggregate(total=Sum("pages"))
            with pytest.raises(NotSupportedError, match="ANY_VALUE is not supported"):
                await annotated.aaggregate(total=Sum("sample"))
            assert await titles.distinct().aexists()
        async with stochelo.aatomic(using=unified):
            ids = books.values("id").annotate(sample=AnyValue("pages")).values("sample")
            with pytest.raises(NotSupportedError, match="ANY_VALUE is not supported"):
                await books.filter(id__in=ids).aupdate(pages=0)
            with pytest.raises(transaction.TransactionManagementError):
                await books.acount()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Default ordering on combined queries")
@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("kind", ["models", "values", "tuples", "named", "projected"])
def test_combined_hidden_related_column(request, env, kind, monkeypatch):
    stock, unified, _ = request.getfixturevalue(env)
    monkeypatch.setattr(AwpBook._meta, "ordering", ["-publisher__name", "pk"])

    def combine(alias):
        books = AwpBook.objects.using(alias).order_by()
        if kind == "values":
            books = books.values()
        elif kind in ("tuples", "named"):
            books = books.values_list(named=kind == "named")
        rows = books.filter(pages__lt=500).union(books.filter(pages__gte=400))
        if kind == "projected":
            rows = rows.values("active")
        return rows.reverse()[1:4]

    expected = _requested_values(combine(stock))
    assert len(expected) == combine(stock).count() == 3

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = combine(unified)
            assert await rows.acount() == len(expected)
            assert await stochelo.alist(rows) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert combine(unified).count() == len(expected)
        assert list(combine(unified)) == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_model_aggregates(request, env, operation):
    stock, unified, _ = request.getfixturevalue(env)

    def query(alias, *, clear=True):
        books = AwpBook.objects.using(alias)
        if clear:
            books = books.order_by()
        branch = books.annotate(
            total=Count("reviews"), best=Max("reviews__score"), amount=Sum("price")
        )
        subset = branch.filter(total__gt=0)
        return getattr(branch, operation)(subset).order_by("-total", "pk")

    def snapshot(rows):
        return [(b.pk, b.total, b.best, b.amount) for b in rows]

    expected = snapshot(query(stock))
    projected = query(stock).values_list("pk", flat=True)
    expected_count = projected.count()
    expected_keys = list(projected)

    def default_count(alias):
        if env == "sqlite_env" and django.VERSION < (6, 1):
            with pytest.raises(DatabaseError, match="ORDER BY"):
                query(alias, clear=False).count()
            return None
        return query(alias, clear=False).count()

    expected_default = default_count(stock)

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = query(unified)
            assert await rows.acount() == len(expected)
            assert await rows.aexists() == bool(expected)
            assert snapshot(await stochelo.alist(rows)) == expected
            ids = query(unified).values_list("pk", flat=True)
            assert await ids.acount() == expected_count
            assert await stochelo.alist(ids) == expected_keys
            assert await query(unified, clear=False).acount() == expected_default

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(query(unified)) == expected
        assert default_count(unified) == expected_default
        assert query(unified).values_list("pk", flat=True).count() == expected_count
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_combined_projection_retains_distinctness_with_empty_branch(request, env):
    stock, unified, _ = request.getfixturevalue(env)
    rows = list(AwpBook.objects.using(stock).values_list("publisher_id", flat=True))
    unique = sorted(set(rows))
    assert len(rows) > len(unique)

    with stochelo.patch_django(), stochelo.direct_driver():
        publishers = AwpBook.objects.using(unified).order_by().values_list("publisher_id", flat=True)
        empty = publishers.filter(pk__in=[])
        for combined in (
            publishers.union(empty),
            empty.union(publishers),
            publishers.difference(empty),
        ):
            ordered = combined.order_by("publisher_id")
            assert ordered.count() == len(unique)
            assert list(ordered[1:]) == unique[1:]
            assert list(ordered) == unique
        assert sorted(publishers.union(empty, all=True).order_by()) == sorted(rows)


def test_async_combined_aggregate_expressions(pg_env):
    from django.db.models.functions import Abs, JSONArray, JSONObject

    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias).filter(active=True).order_by()
        return books.filter(pages__lte=400).union(books.filter(pages__gte=400))

    def expressions():
        return {
            "summary": JSONObject(total=Count("*"), values=JSONArray(Abs(Count("*") - 9))),
            "adjusted": models.ExpressionWrapper(Count("*") + 1, output_field=IntegerField()),
        }

    expected = query(stock).aggregate(**expressions())
    assert expected["summary"]["total"] > 0

    class Rollback(Exception):
        pass

    class CustomAbs(Abs):
        pass

    async def verify():
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=unified):
                rows = query(unified)
                assert await rows.aaggregate(**expressions()) == expected
                await AwpBook.objects.using(unified).filter(active=True).aupdate(active=False)
                assert await rows.aaggregate(**expressions()) == {
                    "summary": {"total": 0, "values": [9]},
                    "adjusted": 1,
                }
                with pytest.raises(NotSupportedError):
                    await rows.aaggregate(value=CustomAbs(Count("*")))
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert query(stock).aggregate(**expressions()) == expected


@pytest.mark.parametrize("shape", ["slice", "distinct", "group"])
def test_async_raw_aggregate_column_visibility(pg_env, shape):
    from django.db import ProgrammingError
    from django.db.models.expressions import RawSQL

    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias)
        if shape == "slice":
            return books.order_by("pk")[:2]
        if shape == "distinct":
            return books.distinct()
        return books.annotate(total=Count("reviews"))

    def count(column):
        return Count(RawSQL(column, [], output_field=IntegerField()))

    with pytest.raises(ProgrammingError) as expected:
        query(stock).aggregate(result=count("pages"))
    mixed = query(stock).aggregate(peak=Max("pages"), result=count("__col1"))
    selected = AwpBook.objects.using(stock).values("pages").distinct().aggregate(result=count("pages"))

    async def verify():
        async with stochelo.aatomic(using=unified):
            with pytest.raises(ProgrammingError) as actual:
                async with stochelo.aatomic(using=unified):
                    await query(unified).aaggregate(result=count("pages"))
            assert actual.value.__cause__.sqlstate == expected.value.__cause__.sqlstate == "42703"
            assert await query(unified).aaggregate(peak=Max("pages"), result=count("__col1")) == mixed
            values = AwpBook.objects.using(unified).values("pages").distinct()
            assert await values.aaggregate(result=count("pages")) == selected
            ids = await stochelo.alist(values.values_list("id", flat=True))
            filtered = Count(RawSQL("1", []), filter=Q(pk__in=iter(ids)))
            assert await values.aaggregate(result=filtered) == {"result": len(ids)}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_project_after_combined_annotation_sort(pg_env, operation):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by().annotate(rank=F("pages") + 1)
        rows = getattr(books, operation)(books.filter(pages__gte=350))
        ordered = rows.order_by("-rank", "pk")
        return (
            ordered.values("title", "pk"),
            ordered.values_list("pk", flat=True)[:2],
            rows.order_by(F("rank").desc(), "pk").values_list("title", "pk"),
            ordered.values_list("pk", flat=True).order_by("pk"),
        )

    expected = [(q.count(), q.exists(), _requested_values(q)) for q in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, (count, exists, result) in zip(queries(unified), expected, strict=True):
                assert await rows.acount() == count
                assert await rows.aexists() == exists
                assert await stochelo.alist(rows) == result

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(q.count(), q.exists(), list(q)) for q in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_replaced_correlated_ordering(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def selected(alias):
        books = AwpBook.objects.using(alias).filter(publisher_id=OuterRef("pk"))
        ranked = books.alias(rank=F("pages")).order_by("rank", "pk")
        counts = books.alias(rank=Count("reviews")).order_by(F("rank").desc(), "pk")
        return (
            AwpPublisher.objects.using(alias)
            .annotate(
                shortest=Subquery(ranked.values("pk")[:1]),
                longest=Subquery(ranked.alias(rank=-F("pages")).values("pk")[:1]),
                by_max=Subquery(counts.annotate(rank=Max("pages")).values("pk")[:1]),
            )
            .order_by("pk")
            .values_list("shortest", "longest", "by_max")
        )

    expected = list(selected(stock))
    assert expected[0][0] != expected[0][1] == expected[0][2]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await stochelo.alist(selected(unified)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(selected(unified)) == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("shape", ["slice", "distinct", "group", "values", "empty"])
def test_async_joined_aggregate_subquery(pg_env, shape):
    stock, unified, _ = pg_env

    def books(alias):
        qs = AwpBook.objects.using(alias)
        if shape == "slice":
            return qs.order_by("pk", "reviews__pk")[1:4]
        if shape == "distinct":
            return qs.filter(reviews__score__gte=3).distinct()
        if shape == "group":
            return qs.annotate(n=Count("reviews")).filter(n__gt=0)
        if shape == "values":
            return qs.values("publisher__name").distinct()
        return qs.none().distinct()

    def metrics():
        return {
            "total": Sum("publisher__base_offset"),
            "verified": Count("reviews", filter=Q(reviews__verified=True)),
            "high": Max("reviews__score"),
        }

    expected = books(stock).aggregate(**metrics())
    with transaction.atomic(using=stock):
        AwpPublisher.objects.using(stock).update(base_offset=99)
        pending = books(stock).aggregate(**metrics())
        transaction.set_rollback(True, using=stock)

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await books(unified).aaggregate(**metrics()) == expected
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpPublisher.objects.using(unified).aupdate(base_offset=99)
                    assert await books(unified).aaggregate(**metrics()) == pending
                    raise RuntimeError("undo")
            assert await books(unified).aaggregate(**metrics()) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_prefetch(pg_env, operation):
    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias).order_by()
        left = books.prefetch_related("publisher", "reviews")
        right = books.filter(pages__gte=350).prefetch_related("missing")
        return getattr(left, operation)(right).order_by("pk")

    def snapshot(rows):
        return [
            (book.pk, book.publisher.name, tuple(review.score for review in book.reviews.all()))
            for book in rows
        ]

    expected = snapshot(query(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = query(unified)
            assert await rows.acount() == len(expected)
            assert await rows.aexists() == bool(expected)
            assert snapshot([row async for row in rows.aiterator(chunk_size=1)]) == expected
            assert snapshot(await stochelo.alist(rows)) == expected
            assert rows._prefetch_done
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    await AwpReview.objects.using(unified).acreate(book_id=expected[0][0], score=9)
                    first = await query(unified).afirst()
                    assert snapshot([first])[0][-1] == (*expected[0][-1], 9)
                    raise RuntimeError("roll back")
            assert snapshot(await stochelo.alist(query(unified))) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = query(unified)
        fetched = list(rows)
        assert rows._prefetch_done
        assert snapshot(fetched) == expected
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_correlated_review_count_after_projection(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).filter(publisher_id=OuterRef("pk"))
        scores = books.annotate(score=F("reviews__score"), n=Count("reviews"))
        metrics = books.annotate(metric=F("reviews__score") + Avg("rating"), n=Count("reviews"))
        publishers = AwpPublisher.objects.using(alias).order_by("pk")
        for inner in (
            scores.values("n"),
            scores.values("score", "n").values("n"),
            metrics.filter(metric__gte=0).values("n"),
            metrics.values("n").filter(metric__gte=0),
        ):
            first_count = Subquery(inner.order_by("pk", "-n")[:1])
            yield publishers.annotate(reviews=first_count).values_list("pk", "reviews")

    expected = [list(qs) for qs in queries(stock)]
    assert expected[0][0][1] == 2
    assert expected[1][0][1] == 1
    assert expected[2] == expected[3]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_projected_model_review_groups(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        scores = books.annotate(score=F("reviews__score"), n=Count("reviews"))
        weighted = books.annotate(weight=F("reviews__score") * F("rating"), n=Count("reviews"))
        mixed = books.annotate(metric=F("reviews__score") + Avg("rating"), n=Count("reviews"))
        return (
            scores.values("id", "n").order_by("id", "n"),
            weighted.values_list("id", "n").order_by("id", "n"),
            scores.values("id", "score", "n").values("id", "n").order_by("id", "n"),
            scores.filter(Q(score__gte=0) | Q(n__gte=0)).values("id", "n").order_by("id", "n"),
            mixed.filter(metric__gt=0).values("id", "n").order_by("id", "n"),
            mixed.values("id", "n").filter(metric__gt=0).order_by("id", "n"),
        )

    expected = [(qs.count(), list(qs)) for qs in queries(stock)]
    assert expected[0][1][0]["n"] == 2
    assert expected[0][0] < expected[2][0]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), list(qs)) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_grouped_joined_projection(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        grouped = books.values("publisher_id").annotate(n=Count("pk"))
        reviewed = books.annotate(n=Count("reviews"))
        return (
            grouped.values("publisher__name", "n").order_by("publisher__name"),
            grouped.values_list("reviews__verified", "publisher_id", "n")
            .order_by("reviews__verified", "publisher_id", "n"),
            reviewed.values_list("reviews__score", flat=True).order_by("reviews__score")[1:4],
            reviewed.filter(n__gt=0).values("publisher__name").order_by("publisher__name").distinct(),
        )

    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]
    assert any(verified is None for verified, _, _ in expected[1][2])

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), qs.exists(), list(qs)) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_grouped_subquery_hidden_ordering(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        ranked = (
            books.alias(rank=F("reviews__score") * F("rating"))
            .annotate(n=Count("reviews"))
            .values_list("id")
            .order_by("rank", "id", "n")
        )
        yield books.filter(pk__in=ranked[:3]).order_by("pk").values_list("id", flat=True)
        yield books.annotate(first_id=Subquery(ranked[:1])).order_by("pk").values("first_id")
        if env == "pg_env":
            yield ranked[:3].union(ranked[:3], all=True).order_by("id")
            distinct = ranked.distinct()[1:4]
            yield distinct.union(distinct, all=True).order_by("id")

    expected = [(qs.count(), qs.exists(), _requested_values(qs)) for qs in queries(stock)]
    assert expected[0][2]
    if env == "pg_env":
        assert len(expected[2][2][0]) == 1
        assert all(len(row) == 1 for row in expected[3][2])

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), qs.exists(), list(qs)) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("path", ["reviews__score", "reviews__book_id", "publisher"])
def test_reverse_default_ordering(request, env, path, monkeypatch):
    stock, unified, _ = request.getfixturevalue(env)
    chained = path == "publisher"
    if chained:
        monkeypatch.setattr(AwpPublisher._meta, "ordering", ["books__title", "pk"])
    monkeypatch.setattr(AwpBook._meta, "ordering", [path, "id"])

    def queries(alias):
        books = AwpBook.objects.using(alias)
        return (
            books.values_list("publisher_id").annotate(n=Count("pk")),
            books.values_list("id", flat=True),
            books[5:],
        )

    def results(alias):
        grouped, ids, tail = queries(alias)
        return sorted(grouped), ids.count(), list(ids), tail.exists()

    groups, ordered_ids, _ = queries(stock)
    expected_groups = sorted(groups)
    expected_ids = list(ordered_ids)
    assert [n for _, n in expected_groups] == ([9, 4] if chained else [4, 2])
    assert len(expected_ids) == (13 if chained else 6)

    async def verify():
        async with stochelo.aatomic(using=unified):
            grouped, ids, tail = queries(unified)
            assert sorted(await stochelo.alist(grouped)) == expected_groups
            assert await ids.acount() == len(expected_ids)
            assert await stochelo.alist(ids) == expected_ids
            assert await tail.aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results(unified) == (expected_groups, len(expected_ids), expected_ids, True)
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_sliced_window_exists_preserves_related_ordering(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        ranked = (
            AwpBook.objects.using(alias)
            .annotate(pos=Window(RowNumber(), order_by=F("id").asc()))
            .filter(pos__gte=2)
        )
        return (
            ranked.order_by("publisher__name")[3:],
            ranked.order_by("-reviews__score")[4:],
            ranked.order_by("-reviews__score")[5:],
            ranked.values("active").order_by(F("reviews__score") + 1)[1:3],
        )

    expected = [bool(qs) for qs in queries(stock)]
    assert expected == [True, True, False, True]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await qs.aexists() for qs in queries(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [qs.exists() for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_sliced_exists_preserves_grouping(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        same_book = books.filter(pk=OuterRef("pk")).order_by("reviews__score")
        by_publisher = (
            books.filter(publisher_id=OuterRef("publisher_id"))
            .values("publisher_id").annotate(n=Count("reviews"))
        )
        ordered = books.order_by("pk")
        return (
            ordered.annotate(
                another=Exists(same_book[1:]),
                second_group=Exists(by_publisher.order_by("pk")[1:]),
                second_score=Exists(by_publisher.order_by(F("reviews__score") + 1)[1:]),
            ).values_list("another", "second_group", "second_score"),
            ordered.filter(Exists(same_book[1:])).values_list("pk", flat=True),
            ordered.filter(~Exists(by_publisher.order_by("-n")[1:])).values_list("pk", flat=True),
            ordered.filter(Exists(books.order_by("reviews__score")[1:])).values_list("pk", flat=True),
        )

    expected = [list(qs) for qs in queries(stock)]
    books = AwpBook.objects.using(stock)
    expected[1] = []
    for index, book in enumerate(books.order_by("pk")):
        has_another = bool(books.filter(pk=book.pk).order_by("reviews__score")[1:])
        if has_another:
            expected[1].append(book.pk)
        peers = books.filter(publisher_id=book.publisher_id)
        groups = peers.values("publisher_id").annotate(n=Count("reviews"))
        expected[0][index] = (
            has_another,
            bool(groups.order_by("pk")[1:]),
            bool(groups.order_by(F("reviews__score") + 1)[1:]),
        )
    assert expected[0] == [(True, True, True)] + [(False, True, True)] * 4
    assert expected[1] == [books.order_by("pk").first().pk]
    assert expected[2] == expected[3]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await stochelo.alist(qs) for qs in queries(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_sliced_distinct_exists_subquery(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        peers = books.filter(publisher_id=OuterRef("publisher_id")).order_by("-pages")
        groups = peers.values("publisher_id").distinct()
        scored = books.annotate(score=F("reviews__score")).distinct()
        shadowed = books.annotate(a=F("reviews__score")).values("a").distinct()
        outer = books.order_by("pk")
        return (
            outer.annotate(
                second=Exists(groups[1:]),
                sixth=Exists(scored[5:]),
                displaced=Exists(shadowed[1:]),
            ).values_list("second", "sixth", "displaced"),
            outer.filter(Exists(groups[1:])).values_list("pk", flat=True),
            outer.filter(~Exists(peers.values("pk").distinct()[2:])).values("pk"),
        )

    books = AwpBook.objects.using(stock)
    sixth = bool(books.annotate(score=F("reviews__score")).distinct()[5:])
    displaced = bool(books.annotate(a=F("reviews__score")).values("a").distinct()[1:])
    expected = [[], [], []]
    for book in books.order_by("pk"):
        peers = books.filter(publisher_id=book.publisher_id).order_by("-pages")
        second = bool(peers.values("publisher_id").distinct()[1:])
        expected[0].append((second, sixth, displaced))
        if second:
            expected[1].append(book.pk)
        if not peers.values("pk").distinct()[2:]:
            expected[2].append({"pk": book.pk})
    assert expected[0] == [(True, True, True)] * 5
    assert len(expected[2]) == 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("hidden", [False, True])
def test_async_aggregate_replaces_grouping_alias(pg_env, hidden):
    stock, unified, _ = pg_env

    def publishers(alias):
        rows = AwpPublisher.objects.using(alias).order_by()
        if hidden:
            return rows.alias(n=Count("books"))
        return rows.annotate(n=Count("books"))

    selected = list(publishers(stock))
    expected = {"n": len(selected), "total": sum(row.base_offset for row in selected)}
    assert expected == {"n": 3, "total": 60}

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = publishers(unified)
            assert await rows.aaggregate(n=Count("*"), total=Sum("base_offset")) == expected
            assert await rows.aaggregate(other=Count("*")) == {"other": 3}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_joined_aggregate_validation(pg_env):
    stock, unified, _ = pg_env

    def books(alias):
        return AwpBook.objects.using(alias).annotate(n=Count("reviews")).order_by("n", "pk")[:2]

    selected = [row.pk for row in books(stock)]
    expected = AwpReview.objects.using(stock).filter(book_id__in=selected).aggregate(n=Max("score"))
    with pytest.raises(NotImplementedError) as distinct:
        AwpBook.objects.using(stock).distinct("pk").aggregate(n=Count("reviews"))

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await books(unified).aaggregate(n=Max("reviews__score")) == expected
            with pytest.raises(NotImplementedError) as unsupported:
                await AwpBook.objects.using(unified).distinct("pk").aaggregate(n=Count("reviews"))
            assert str(unsupported.value) == str(distinct.value)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("shape", ["all", "slice", "group", "empty", "none"])
def test_async_aggregate_alias_expressions(pg_env, shape):
    stock, unified, _ = pg_env

    def books(alias):
        qs = AwpBook.objects.using(alias)
        if shape == "slice":
            return qs.order_by("pk")[:2]
        if shape == "group":
            return qs.values("publisher").annotate(n=Count("pk"))
        if shape == "empty":
            return qs.filter(pages__lt=0)
        if shape == "none":
            return qs.none()
        return qs

    def metrics():
        return {
            "total": Sum("pages", default=Value("0", output_field=IntegerField())),
            "extra": F("total") + 1,
            "adjusted": F("extra") * 2,
            "score": Avg("rating", filter=Q(active=True)),
            "doubled": F("score") * 2,
            "positive": Case(When(total__gt=0, then=F("total")), default=Value(0)),
        }

    expected = books(stock).aggregate(**metrics())

    async def verify():
        async with stochelo.aatomic(using=unified):
            result = await books(unified).aaggregate(**metrics())
            assert result == expected
            assert all(type(result[k]) is type(v) for k, v in expected.items())
            if shape == "all":
                with pytest.raises(RuntimeError, match="undo"):
                    async with stochelo.aatomic(using=unified):
                        await books(unified).aupdate(pages=1)
                        changed = await books(unified).aaggregate(**metrics())
                        assert changed["extra"] == await books(unified).acount() + 1
                        raise RuntimeError("undo")
                assert await books(unified).aaggregate(**metrics()) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_joined_ordering(pg_env, operation):
    stock, unified, seed = pg_env

    def queries(alias):
        reviews = AwpReview.objects.using(alias).order_by()
        left = reviews.filter(score__gte=4)
        right = reviews.filter(score__lt=5)
        combined = getattr(left, operation)(right)
        keys = reviews.values("book__publisher_id", "pk")
        return (
            combined.values("score", "pk").order_by("-book__publisher__name", "pk"),
            combined.order_by(F("book__pages").desc(), "pk").values_list("score"),
            getattr(keys, operation)(keys.all()).order_by("book__publisher__pk", "pk"),
        )

    expected = [_requested_values(rows) for rows in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(rows) == result
            reviews = AwpReview.objects.using(unified).order_by()
            with pytest.raises(FieldError):
                reviews.union(reviews.all()).order_by("missing")
            invalid = reviews.union(reviews.all()).order_by(F("missing").desc())
            assert await invalid.acount() == await reviews.acount()
            with pytest.raises(FieldError):
                await stochelo.alist(invalid)
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    pending = await reviews.acreate(book_id=seed["books"][0].pk, score=6)
                    rows = reviews.union(reviews.all()).values_list("pk", flat=True)
                    assert await rows.order_by("book__publisher__name", "-score").afirst() == pending.pk
                    raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_project_fields_after_ungrouped_aggregate(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        totals = (
            AwpBook.objects.using(alias)
            .annotate(reviews_count=Count("reviews")).values("reviews_count")
            .annotate(high=Max("rating"))
        )
        return (
            totals.values("active").order_by("active"),
            totals.filter(high__gt=0).values_list("publisher__name", flat=True)
            .order_by("publisher__name"),
            totals.annotate(inc=F("pages") + 1).values_list("inc", named=True)
            .order_by("inc")[1:3],
        )

    def results():
        return [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]

    expected = results()
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).update(active=False)
        pending = results()
        transaction.set_rollback(True, using=stock)
    assert expected[0] != pending[0]

    async def compare(reference):
        for qs, (count, exists, rows) in zip(queries(unified), reference, strict=True):
            assert await qs.acount() == count
            assert await qs.aexists() == exists
            assert await qs.afirst() == rows[0]
            assert await stochelo.alist(qs) == rows

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpBook.objects.using(unified).aupdate(active=False)
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("combined", [False, True])
def test_async_bulk_lookup_inside_transaction(pg_env, combined):
    stock, unified, seed = pg_env
    changed = seed["books"][0].pk

    def rows(alias):
        qs = AwpBook.objects.using(alias).order_by()
        if combined:
            return qs.filter(pk=changed).union(qs.exclude(pk=changed)).order_by("pk")
        return (
            qs.annotate(n=Count("reviews"))
            .annotate(pos=Window(RowNumber(), order_by=F("pages").desc()))
            .filter(pos__lte=2)
            .order_by("pk")
        )

    def snapshot(data):
        return [(key, obj.title, obj.pages, getattr(obj, "pos", None)) for key, obj in data.items()]

    before = snapshot(rows(stock).in_bulk())
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).filter(pk=changed).update(pages=999)
        qs = rows(stock)
        expected = snapshot(qs.in_bulk())
        if django.VERSION >= (6, 1):
            expected_values = qs.values("title", "pages").in_bulk()
        transaction.set_rollback(True, using=stock)
    assert before != expected

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                await AwpBook.objects.using(unified).filter(pk=changed).aupdate(pages=999)
                qs = rows(unified)
                assert snapshot(await qs.ain_bulk()) == expected
                assert await qs.ain_bulk([]) == {}
                if combined:
                    with pytest.raises(NotSupportedError):
                        await qs.ain_bulk([changed])
                else:
                    assert list(await qs.ain_bulk(iter([changed]))) == [changed]
                projected = qs.values("title", "pages")
                if django.VERSION >= (6, 1):
                    assert await projected.ain_bulk() == expected_values
                else:
                    with pytest.raises(TypeError):
                        await projected.ain_bulk()
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert snapshot(rows(stock).in_bulk()) == before


def test_grouped_subquery_on_transaction_connection(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        publishers = AwpPublisher.objects.using(alias).order_by("name")
        books = (
            AwpBook.objects.using(alias)
            .filter(publisher_id=OuterRef("pk"), pages__gt=0)
            .values("publisher_id")
            .annotate(n=Count("pk"))
            .order_by(-Random())
        )
        annotated = publishers.annotate(second=Subquery(books.values("n")[1:2]))
        multiple = publishers.filter(pk__in=Subquery(books.values("publisher_id")[1:]))
        return annotated, multiple.values_list("name", flat=True)

    def snapshot(alias):
        annotated, names = queries(alias)
        return [p.second for p in annotated], list(names)

    expected = snapshot(stock)
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).filter(pages=450).update(pages=0)
        pending = snapshot(stock)
        transaction.set_rollback(True, using=stock)
    assert pending != expected

    async def compare(result):
        annotated, names = queries(unified)
        assert [p.second async for p in annotated.aiterator(chunk_size=2)] == result[0]
        assert await names.acount() == len(result[1])
        assert await stochelo.alist(names) == result[1]

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpBook.objects.using(unified).filter(pages=450).aupdate(pages=0)
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_ungrouped_aggregate_row_methods(pg_env):
    stock, unified, _ = pg_env

    def totals(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(n=Count("reviews"))
            .values_list("n", named=True)
            .annotate(high=Max("price"))
            .order_by("-high")
        )

    expected = totals(stock).get(n__gte=0)

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = totals(unified)
            assert await qs.aget(n__gte=0) == expected
            assert await qs.afirst() == expected
            assert await qs.alast() == expected
            assert await qs.aearliest("n") == expected
            assert await qs.alatest("high") == expected
            assert await qs.none().afirst() is None
            with pytest.raises(AwpBook.DoesNotExist):
                await qs.aget(n__lt=0)
            with pytest.raises(TypeError):
                await qs[:1].alatest("high")
            if django.VERSION >= (6, 1):
                assert await qs.order_by().alast() == expected
            else:
                with pytest.raises(TypeError):
                    await qs.order_by().alast()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_uncorrelated_subquery_grouping(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        reviews = AwpReview.objects.using(alias).order_by("pk")
        books = AwpBook.objects.using(alias).order_by()
        for key in (Exists(reviews), Subquery(reviews.values("score")[:1]), Value(1)):
            for qs in (books, books.filter(pk__lt=0)):
                totals = qs.annotate(k=key).values("k").annotate(n=Count("reviews"))
                yield totals.values("k", "n")
                yield totals.values_list("n", flat=True)

    def results(alias):
        return [
            (qs.count(), qs.exists(), list(qs))
            for qs in queries(alias)
        ]

    expected = [(len(rows), bool(rows), rows) for rows in map(list, queries(stock))]
    assert expected[3][2] == [0]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results(unified) == expected
        if env == "pg_env":
            asyncio.run(verify())


def test_ungrouped_aggregate_projection(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        totals = books.annotate(n=Count("reviews")).values("n").annotate(high=Max("price"))
        return (
            totals.order_by("n"),
            totals.filter(n__gt=0).values_list("high", "n", named=True),
            totals.values_list("high", flat=True),
            totals.values("n").distinct(),
            totals.values().order_by("pk"),
            totals[1:],
            totals.none(),
        )

    def results():
        return [(len(rows), bool(rows), rows) for rows in map(list, queries(stock))]

    expected = results()
    with transaction.atomic(using=stock):
        AwpBook.objects.using(stock).update(price=Decimal("99.25"))
        pending = results()
        transaction.set_rollback(True, using=stock)
    assert expected[0] != pending[0]

    async def compare(reference):
        for qs, (count, exists, rows) in zip(queries(unified), reference, strict=True):
            assert await qs.acount() == count
            assert await qs.aexists() == exists
            assert await stochelo.alist(qs) == rows
            assert [row async for row in qs.aiterator(chunk_size=1)] == rows

    async def verify():
        async with stochelo.aatomic(using=unified):
            await compare(expected)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpBook.objects.using(unified).aupdate(price=Decimal("99.25"))
                    await compare(pending)
                    raise RuntimeError("undo")
            await compare(expected)

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_sliced_distinct_exists_preserves_annotation_a(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        scored = books.annotate(a=F("reviews__score"))
        return (
            scored.values("a").distinct()[1:],
            scored.values_list("a", "publisher_id").distinct()[2:],
            scored.distinct()[5:],
            books.annotate(a=Count("reviews")).values("a").distinct()[1:],
            books.annotate(score=F("reviews__score")).values("score").distinct()[1:],
        )

    expected = [bool(qs) for qs in queries(stock)]
    assert expected == [True] * 5

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await qs.aexists() for qs in queries(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [qs.exists() for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


def test_union_exists_preserves_branch_annotation_a(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        scored = books.annotate(a=F("reviews__score"))
        values = scored.values("a").distinct()[1:]
        models = scored.distinct()[5:]
        grouped = scored.values_list("publisher_id", "a").distinct()[2:]
        scores = books.annotate(score=F("reviews__score")).values("score").distinct()[1:]
        return (
            values.union(values),
            models.union(models, all=True),
            grouped.union(grouped).order_by().union(grouped),
            scores.union(scores),
        )

    expected = [bool(qs.order_by()) for qs in queries(stock)]
    assert expected == [True, True, True, True]

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [await qs.aexists() for qs in queries(unified)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [qs.exists() for qs in queries(unified)] == expected
        asyncio.run(verify())


def test_aggregate_over_ungrouped_annotations(pg_env):
    stock, unified, _ = pg_env

    def totals(alias):
        return (
            AwpBook.objects.using(alias).order_by()
            .annotate(n=Count("reviews")).values("n").annotate(high=Max("price"))
        )

    def expressions():
        return {"total": Sum("n"), "peak": Max("high"), "rows": Count("*")}

    expected = totals(stock).aggregate(**expressions())
    empty = totals(stock).none().aggregate(**expressions())
    sliced = totals(stock)[:1].aggregate(Count("n"))

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = totals(unified)
            assert await qs.aaggregate(**expressions()) == expected
            assert await qs.none().aaggregate(**expressions()) == empty
            assert await qs[:1].aaggregate(Count("n")) == sliced
            assert await qs.aaggregate() == {}
            with pytest.raises(TypeError, match="Complex aggregates require an alias"):
                await qs.aaggregate(Count("*"))
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await AwpBook.objects.using(unified).aupdate(price=Decimal("99.25"))
                    assert await qs.aaggregate(peak=Max("high")) == {"peak": Decimal("99.25")}
                    raise RuntimeError("undo")
            assert await qs.aaggregate(**expressions()) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_before_hiding_group_key(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        return (
            books.annotate(rank=F("pages") - F("id"))
            .values("publisher_id", "rank")
            .annotate(n=Count("reviews"))
            .order_by("-rank", "n")
            .values("publisher_id", "n"),
            books.annotate(rank=F("reviews__score") * F("rating"), n=Count("reviews"))
            .order_by(F("rank").asc(), "id", "n")
            .values_list("id", "n")[1:4],
        )

    def reviewed(alias):
        reviews = AwpReview.objects.using(alias).filter(book_id=OuterRef("pk"))
        return (
            AwpBook.objects.using(alias).annotate(reviewed=Exists(reviews))
            .values("reviewed").annotate(n=Count("reviews"))
            .order_by("-reviewed", "n").values_list("n", flat=True)
        )

    expected = [(qs.count(), list(qs)) for qs in queries(stock)]
    expected_counts = list(reviewed(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), list(qs)) for qs in queries(unified)] == expected
        assert list(reviewed(unified)) == expected_counts
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("shape", ["order", "constant", "hidden", "projected"])
def test_distinct_on_exists_projection(pg_env, shape):
    stock, unified, _ = pg_env

    def rows(alias, *, ordered=True):
        books = AwpBook.objects.using(alias)
        books = books.order_by("title") if ordered else books.order_by()
        if shape == "order":
            return books.distinct("publisher_id")[1:]
        if shape == "constant":
            return books.order_by().annotate(a=F("publisher_id")).distinct("a")[1:]
        annotated = books.annotate(score=F("pages") + 1).distinct("score")
        return annotated if shape == "hidden" else annotated.values("title")

    if shape == "projected":
        with pytest.raises(FieldError, match="score"):
            list(rows(stock))
    else:
        assert list(rows(stock, ordered=False))

    def verify(alias):
        query = rows(alias)
        if shape != "projected":
            assert query.exists()
            return
        with pytest.raises(FieldError, match="score"):
            query.exists()
        with pytest.raises(FieldError, match="score"):
            query.count()
        with pytest.raises(FieldError, match="score"):
            list(query)
        with pytest.raises(FieldError, match="score"):
            list(query.iterator(chunk_size=2))

    async def verify_async():
        async with stochelo.aatomic(using=unified):
            query = rows(unified)
            if shape != "projected":
                assert await query.aexists()
            else:
                with pytest.raises(FieldError, match="score"):
                    await query.aexists()
                with pytest.raises(FieldError, match="score"):
                    await query.acount()
                with pytest.raises(FieldError, match="score"):
                    await stochelo.alist(query)
                with pytest.raises(FieldError, match="score"):
                    await query.none().alast()
            assert await AwpBook.objects.using(unified).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        verify(unified)
        asyncio.run(verify_async())


def test_distinct_annotation_keeps_its_original_join(pg_env):
    stock, native, _ = pg_env

    def pages(alias):
        rows = AwpPublisher.objects.using(alias).annotate(original=F("books__pages"))
        return rows.distinct("original").filter(books__title="Compilers").order_by()

    expected = [row.original for row in pages(stock).order_by("original")]
    assert expected == [200, 400, 600]
    assert pages(stock).count() == 3

    async def read():
        async with stochelo.aatomic(using=native):
            assert await pages(native).acount() == 3
            assert [row.original async for row in pages(native).order_by("original")] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert pages(native).count() == 3
        assert [row.original for row in pages(native).order_by("original")] == expected
        asyncio.run(read())


def test_distinct_uses_replaced_annotation(pg_env):
    stock, native, _ = pg_env

    def titles(alias):
        books = AwpBook.objects.using(alias).annotate(key=F("pages"))
        grouped = books.distinct("key").annotate(key=F("publisher_id"))
        return [book.title for book in grouped.order_by("key", "pages")]

    expected = titles(stock)
    assert expected == ["Compilers", "Algorithms"]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert titles(native) == expected


def test_distinct_on_column_alias_ordering(pg_env):
    stock, unified, _ = pg_env

    def rows(alias):
        return (
            AwpBook.objects.using(alias)
            .annotate(PageAlias=F("pages"))
            .distinct("PageAlias")
            .order_by("PageAlias")
        )

    expected = [book.PageAlias for book in rows(stock)]
    assert len(expected) == len(set(expected)) > 1

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert [book.PageAlias for book in await stochelo.alist(rows(unified))] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [book.PageAlias for book in rows(unified)] == expected
        asyncio.run(verify())


def test_async_aggregate_alias_errors(pg_env):
    stock, unified, _ = pg_env
    failures = (
        (FieldError, {"total": Sum("pages"), "nested": Max("total")}),
        (FieldError, {"total": Sum("missing")}),
        (TypeError, {"total": F("pages")}),
        (TypeError, {"total": 1}),
        (ValueError, {"bad alias": Sum("pages")}),
        (ValueError, {"total": Sum("pages", default=Value("bad", output_field=IntegerField()))}),
    )
    messages = []
    for error, metrics in failures:
        with pytest.raises(error) as exc:
            AwpBook.objects.using(stock).aggregate(**metrics)
        messages.append(str(exc.value))

    async def verify():
        books = AwpBook.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            for (error, metrics), message in zip(failures, messages):
                with pytest.raises(error) as exc:
                    await books.aaggregate(**metrics)
                assert str(exc.value) == message
            with pytest.raises(NotSupportedError):
                await books.aaggregate(total=CustomPyAggregate("pages"))
            assert await books.acount() > 0

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_grouped_combined_first_last(request, env, operation):
    stock, unified, _ = request.getfixturevalue(env)

    def totals(alias):
        rows = AwpBook.objects.using(alias).order_by()
        left = rows.values("publisher").annotate(n=Count("pk"))
        right = rows.filter(pages__lt=400).values("publisher").annotate(n=Count("pk"))
        return getattr(left, operation)(right)

    expected = totals(stock)
    assert not expected.ordered
    with pytest.raises(TypeError) as first:
        expected.first()
    with pytest.raises(TypeError) as last:
        expected.last()
    ordered = list(expected.order_by("publisher", "n"))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = totals(unified)
            with pytest.raises(TypeError) as actual_first:
                await rows.afirst()
            with pytest.raises(TypeError) as actual_last:
                await rows.alast()
            assert str(actual_first.value) == str(first.value)
            assert str(actual_last.value) == str(last.value)
            assert await stochelo.alist(rows.order_by("publisher", "n")) == ordered

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = totals(unified)
        assert not rows.ordered
        with pytest.raises(TypeError) as actual_first:
            rows.first()
        with pytest.raises(TypeError) as actual_last:
            rows.last()
        assert str(actual_first.value) == str(first.value)
        assert str(actual_last.value) == str(last.value)
        assert list(rows.order_by("publisher", "n")) == ordered
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_annotated_prefetch(pg_env, operation):
    stock, unified, _ = pg_env

    def query(alias):
        books = AwpBook.objects.using(alias).order_by()
        annotated = books.annotate(size=F("pages") + 1)
        return getattr(annotated.prefetch_related("reviews"), operation)(
            annotated.filter(pages__gte=350)
        )

    def snapshot(rows):
        return [(book.pk, book.size, [r.score for r in book.reviews.all()]) for book in rows]

    rows = query(stock).order_by("pk")
    total = rows.count()
    expected = snapshot(rows[:2])
    if django.VERSION < (6, 1):
        with pytest.raises(TypeError):
            rows[:2].count()
    else:
        assert rows[:2].count() == len(expected)

    async def verify():
        async with stochelo.aatomic(using=unified):
            combined = query(unified)
            assert await combined.acount() == total
            ordered = combined.order_by("pk")[:2]
            assert await ordered.acount() == len(expected)
            assert snapshot(await stochelo.alist(ordered)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert query(unified).order_by("pk")[:2].count() == len(expected)
        asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_order_by_hidden_group_key(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        groups = (
            AwpBook.objects.using(alias)
            .annotate(rank=F("pages") - F("id"))
            .values("publisher_id", "rank")
            .annotate(n=Count("reviews"))
        )
        return (
            groups.values("publisher_id", "n").order_by("-rank", "publisher_id"),
            groups.values_list("publisher_id", "n").order_by(F("rank").asc(), "n")[1:4],
        )

    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [(qs.count(), qs.exists(), list(qs)) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_replaced_annotation_ordering(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        books = AwpBook.objects.using(alias)
        by_reviews = books.alias(rank=Count("reviews")).order_by("-rank", "pk")
        by_pages = books.annotate(rank=F("pages") + 1).order_by(F("rank").asc(), "pk")
        return (
            by_reviews.annotate(rank=Max("pages")).values_list("pk", "rank"),
            by_reviews.alias(rank=Max("pages")).values_list("pk", flat=True),
            by_pages.annotate(rank=-F("pages")).values("pk", "rank"),
            by_pages.reverse()[:3].annotate(rank=F("pk")).values_list("pk", flat=True),
            by_reviews.values_list("pk", flat=True),
        )

    expected = [list(rows) for rows in queries(stock)]
    assert expected[1] != expected[-1]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(rows) == result

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(rows) for rows in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_implicit_flat_field_after_combination(request, env):
    stock, unified, _ = request.getfixturevalue(env)

    def implicit_flat(rows):
        if django.VERSION < (6, 1):
            return rows.values_list(flat=True)
        with pytest.deprecated_call() as caught:
            result = rows.values_list(flat=True)
        assert len(caught) == 1
        return result

    def queries(alias):
        books = AwpBook.objects.using(alias).order_by()
        titles = books.only("title")
        return (
            implicit_flat(titles.union(titles).order_by("pages", "pk")[:3]),
            implicit_flat(books.intersection(books).order_by("publisher__name", "pk")),
        )

    expected = [list(rows) for rows in queries(stock)]
    fields = implicit_flat(AwpBook.objects.using(stock)).query.values_select
    assert fields == ("id",)

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(rows) == result

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(rows) for rows in queries(unified)] == expected
        assert implicit_flat(AwpBook.objects.using(unified)).query.values_select == fields
        if env == "pg_env":
            asyncio.run(verify())


def test_ordered_distinct_subquery_projects_one_column(pg_env):
    stock, unified, _ = pg_env

    def queries(alias):
        books = AwpBook.objects.using(alias)
        outer = books.order_by("pk")
        publishers = books.values("publisher_id").order_by("-pages", "pk").distinct()
        peers = (
            books.filter(publisher_id=OuterRef("publisher_id"))
            .values("pk").order_by("-reviews__score", "pk").distinct()
        )
        by_count = books.annotate(n=Count("reviews")).order_by("-n", "pk").distinct()
        return (
            outer.filter(pk__in=publishers[1:3]).values_list("pk", flat=True),
            outer.annotate(peer=Subquery(peers[1:2])).values_list("pk", "peer"),
            outer.filter(pk__in=by_count[1:3]).values_list("pk", flat=True),
            outer.filter(pk__in=books.order_by(F("pages") + 1, "pk")[1:3]).values("pk"),
        )

    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, (count, exists, rows) in zip(queries(unified), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == [rows for _, _, rows in expected]
        asyncio.run(verify())


def test_aggregation_and_window_parity_postgres(pg_env):
    stock_alias, uni_alias, _ = pg_env
    for native_alias in (stock_alias, uni_alias):
        _run_stddev_variance_suite(stock_alias, native_alias, is_pg=True)
        _run_any_value_suite(stock_alias, native_alias)
        _run_agg_func_and_random_suite(stock_alias, native_alias)
        _run_window_suite(stock_alias, native_alias)
        _run_fallback_and_error_suite(stock_alias, native_alias)

        _assert_parity(
            lambda a: list(
                AwpBook.objects.using(a)
                .annotate(
                    d_day=Extract("elapsed", "day"),
                    d_hour=Extract("elapsed", "hour"),
                    d_min=Extract("elapsed", "minute"),
                    d_sec=Extract("elapsed", "second"),
                    f_day=ExtractDay("elapsed"),
                    f_hour=ExtractHour("elapsed"),
                    f_min=ExtractMinute("elapsed"),
                    f_sec=ExtractSecond("elapsed"),
                )
                .order_by("id")
                .values(
                    "title",
                    "d_day",
                    "d_hour",
                    "d_min",
                    "d_sec",
                    "f_day",
                    "f_hour",
                    "f_min",
                    "f_sec",
                )
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a: AwpBook.objects.using(a)
            .annotate(d_day=Extract("elapsed", "day"))
            .filter(d_day__gt=200)
            .count(),
            stock_alias,
            native_alias,
        )


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_related_explicit_field_ordering(request, env, monkeypatch):
    stock, unified, _ = request.getfixturevalue(env)
    monkeypatch.setattr(AwpBook._meta, "ordering", [F("bonus").asc(nulls_last=True), "-id"])
    monkeypatch.setattr(AwpReview._meta, "ordering", ["-book", "id"])

    def queries(alias):
        reviews = AwpReview.objects.using(alias)
        return (
            reviews.values_list("id", flat=True),
            reviews.reverse().values_list("id", flat=True),
            reviews.order_by("-book", "id").values("id", "book_id"),
            reviews.order_by("book", "id").reverse().values("id", "book_id")[:3],
            reviews.order_by("book__bonus", "id").reverse().values_list("id", flat=True),
        )

    expected = [list(qs) for qs in queries(stock)]
    assert expected[1] != expected[0][::-1]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        if env == "pg_env":
            asyncio.run(verify())


def test_default_field_direction_and_null_placement(pg_env, monkeypatch):
    stock, unified, _ = pg_env
    monkeypatch.setattr(AwpBook._meta, "ordering", [F("bonus").asc(nulls_last=True), "-id"])

    def queries(alias):
        books = AwpBook.objects.using(alias)
        rows = books.values("id", "bonus")
        yield rows
        yield books.reverse().values_list("bonus", flat=True)[:2]
        yield books.order_by("id").values_list("bonus", flat=True)
        if django.VERSION >= (6, 1):
            yield rows.order_by().union(rows.filter(active=True).order_by())

    expected = [list(qs) for qs in queries(stock)]
    assert expected[0][-1]["bonus"] is None
    assert expected[1][0] is None

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        asyncio.run(verify())


def test_field_expression_default_ordering(pg_env, monkeypatch):
    stock, unified, _ = pg_env
    monkeypatch.setattr(AwpPublisher._meta, "ordering", ["-name"])
    monkeypatch.setattr(AwpBook._meta, "ordering", [F("publisher"), "-pk"])

    def queries(alias):
        books = AwpBook.objects.using(alias)
        return (
            books.values_list("id", flat=True),
            books.reverse().values("id", "publisher_id")[1:4],
            books.order_by("publisher", "pk").values_list("id", flat=True),
        )

    expected = [list(qs) for qs in queries(stock)]
    assert expected[0] != expected[-1]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(qs) for qs in queries(unified)] == expected
        asyncio.run(verify())


@pytest.mark.parametrize("ordering", [[], ["-name"]])
def test_async_nested_related_ordering(pg_env, monkeypatch, ordering):
    stock, unified, _ = pg_env
    monkeypatch.setattr(AwpPublisher._meta, "ordering", ordering)

    def queries(alias):
        reviews = AwpReview.objects.using(alias)
        key = "book__publisher"
        ordered = reviews.order_by(key, "pk")
        return (
            ordered.values_list("pk", flat=True),
            reviews.order_by("-book__publisher", "pk"),
            ordered.values(key, "pk"),
            reviews.values_list(key, "pk").order_by(key, "pk"),
            ordered.values(key, "pk").distinct(key),
            ordered.values(key, "pk").values_list("pk", flat=True),
        )

    expected = [list(qs) for qs in queries(stock)]
    if ordering:
        assert expected[0] != [row["pk"] for row in expected[2]]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
