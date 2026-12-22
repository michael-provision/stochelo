import datetime
from decimal import Decimal

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": POSTGRES_TEST_DATABASE,
                "HOST": "localhost",
                "PORT": "5432",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models, transaction
from django.db.models import Avg, BooleanField, ExpressionWrapper, Max, Min, Q, Sum
from django.db.models.functions import (
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractMinute,
    ExtractMonth,
    ExtractSecond,
    ExtractYear,
    TruncDate,
)
import pytest

import stochelo


class S12PgOwner(models.Model):
    handle = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_owners"
        ordering = ["id"]


class S12PgEvent(models.Model):
    owner = models.ForeignKey(S12PgOwner, on_delete=models.CASCADE, null=True, related_name="pg_events")
    title = models.CharField(max_length=128, null=True)
    bucket = models.CharField(max_length=32, null=True)
    event_date = models.DateField(null=True)
    event_dt = models.DateTimeField(null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    payload = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_events"
        ordering = ["id"]


class S12PgPlace(models.Model):
    owner = models.ForeignKey(S12PgOwner, on_delete=models.SET_NULL, null=True, related_name="pg_places")
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=64, default="Amsterdam")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_places"
        ordering = ["id"]


class S12PgRestaurant(S12PgPlace):
    serves_hot_dogs = models.BooleanField(default=False)
    rating = models.IntegerField(default=3)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_restaurants"
        ordering = ["s12pgplace_ptr_id"]


class S12PgItalianRestaurant(S12PgRestaurant):
    pasta_dishes = models.IntegerField(default=5)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_italian_restaurants"
        ordering = ["s12pgrestaurant_ptr_id"]


PG_MODELS = [
    S12PgOwner,
    S12PgEvent,
    S12PgPlace,
    S12PgRestaurant,
    S12PgItalianRestaurant,
]
PG_TABLES = [m._meta.db_table for m in PG_MODELS]


def _drop_tables():
    with connection.cursor() as cursor:
        for tbl in reversed(PG_TABLES):
            cursor.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(scope="module", autouse=True)
def setup_pg_tables():
    _drop_tables()
    try:
        with connection.schema_editor() as se:
            for m in PG_MODELS:
                se.create_model(m)
        yield
    finally:
        _drop_tables()


def _compare_pg(fn, *, expect_native: bool = True):
    assert not stochelo.is_installed()
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock
    if expect_native:
        assert snap.native_executions >= 1, f"expected native PG execution, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected PG fallback: {snap}"
    return native


def test_pg_datetime_regex_json_exprwrapper_decimal_having():
    S12PgEvent.objects.all().delete()
    S12PgOwner.objects.all().delete()
    o1 = S12PgOwner.objects.create(handle="pg_alice")
    o2 = S12PgOwner.objects.create(handle="pg_bob")
    S12PgEvent.objects.bulk_create(
        [
            S12PgEvent(
                owner=o1,
                title="Alpha-01",
                bucket="a",
                event_date=datetime.date(2023, 3, 15),
                event_dt=datetime.datetime(2023, 3, 15, 8, 15, 30, 500000),
                amount=Decimal("9.50"),
                payload={"k": 1, "nested": {"x": "hi", "n": 10}, "arr": ["a", "b"], "flag": True},
            ),
            S12PgEvent(
                owner=o1,
                title="alpha-02",
                bucket="a",
                event_date=datetime.date(2024, 6, 20),
                event_dt=datetime.datetime(2024, 6, 20, 14, 45, 5, 123456),
                amount=Decimal("25.50"),
                payload={"k": 2, "nested": {"x": "bye", "n": 25}, "arr": ["c"], "flag": False},
            ),
            S12PgEvent(
                owner=o2,
                title="Beta_99",
                bucket="b",
                event_date=datetime.date(2025, 12, 31),
                event_dt=datetime.datetime(2025, 12, 31, 23, 59, 59),
                amount=Decimal("100.00"),
                payload={"k": None, "nested": {"x": None}, "arr": []},
            ),
            S12PgEvent(
                owner=o2,
                title=None,
                bucket="b",
                event_date=None,
                event_dt=None,
                amount=None,
                payload={"other": 99},
            ),
            S12PgEvent(
                owner=o2,
                title="Gamma",
                bucket="c",
                event_date=None,
                event_dt=None,
                amount=Decimal("5.00"),
                payload=None,
            ),
        ]
    )

    for q in [
        # Date / DateTime lookups & extracts (including fractional-second truncation on PG)
        lambda: list(S12PgEvent.objects.filter(event_date__year=2024).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(event_date__year__in=[2023, 2025]).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(event_date__month=6).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(event_dt__hour__gte=14).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(event_dt__second=30).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(event_dt__date=datetime.date(2024, 6, 20)).values_list("title", flat=True)),
        lambda: list(
            S12PgEvent.objects.annotate(
                y=ExtractYear("event_date"),
                m=ExtractMonth("event_date"),
                d=ExtractDay("event_date"),
                h=ExtractHour("event_dt"),
                mi=ExtractMinute("event_dt"),
                s=ExtractSecond("event_dt"),
                td=TruncDate("event_dt"),
                ey=Extract("event_dt", "year"),
            ).values_list("title", "y", "m", "d", "h", "mi", "s", "td", "ey")
        ),
        # Regex / IRegex (~ / ~*)
        lambda: list(S12PgEvent.objects.filter(title__regex=r"^Alpha-\d+$").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(title__iregex=r"^alpha-\d+$").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.exclude(title__iregex=r"^alpha").values_list("title", flat=True)),
        # JSONField path / has_key / isnull / exact=None
        lambda: list(S12PgEvent.objects.filter(payload__k=1).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__k=None).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__k__isnull=True).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__k__isnull=False).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__has_key="k").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__nested__has_key="n").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__nested__x="hi").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__nested__n__gt=15).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__arr__0="a").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__arr__1="b").values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.filter(payload__flag=True).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.exclude(payload__k=1).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.exclude(payload__k=None).values_list("title", flat=True)),
        lambda: list(S12PgEvent.objects.exclude(payload__has_key="k").values_list("title", flat=True)),
        # ExpressionWrapper(Q) & Decimal HAVING
        lambda: list(
            S12PgEvent.objects.annotate(
                is_a=ExpressionWrapper(Q(bucket="a"), output_field=BooleanField()),
                not_alpha=ExpressionWrapper(~Q(title="Alpha-01"), output_field=BooleanField()),
            ).values_list("id", "is_a", "not_alpha")
        ),
        lambda: list(
            S12PgEvent.objects.values("bucket")
            .annotate(total=Sum("amount"), avg_a=Avg("amount"), min_a=Min("amount"), max_a=Max("amount"))
            .filter(total__gt=Decimal("30.00"))
            .order_by("bucket")
        ),
    ]:
        _compare_pg(q, expect_native=True)


def test_pg_mti_and_server_side_cursor_iterator():
    S12PgItalianRestaurant.objects.all().delete()
    S12PgRestaurant.objects.all().delete()
    S12PgPlace.objects.all().delete()
    S12PgOwner.objects.all().delete()

    o1 = S12PgOwner.objects.create(handle="pg_chef1")
    o2 = S12PgOwner.objects.create(handle="pg_chef2")
    S12PgRestaurant.objects.create(owner=o1, name="Canal Grill", city="Amsterdam", serves_hot_dogs=True, rating=4)
    S12PgRestaurant.objects.create(owner=o2, name="Harbor Cafe", city="Rotterdam", serves_hot_dogs=False, rating=5)
    S12PgItalianRestaurant.objects.create(
        owner=o1, name="Da Luigi", city="Amsterdam", serves_hot_dogs=False, rating=5, pasta_dishes=12
    )
    S12PgItalianRestaurant.objects.create(
        owner=o2, name="Roma", city="Utrecht", serves_hot_dogs=True, rating=4, pasta_dishes=9
    )

    for q in [
        lambda: [(r.id, r.s12pgplace_ptr_id, r.name, r.city, r.serves_hot_dogs, r.rating) for r in S12PgRestaurant.objects.all()],
        lambda: [(r.name, r.rating) for r in S12PgRestaurant.objects.filter(city="Amsterdam").order_by("name")],
        lambda: [
            (r.id, r.s12pgplace_ptr_id, r.s12pgrestaurant_ptr_id, r.name, r.city, r.pasta_dishes)
            for r in S12PgItalianRestaurant.objects.filter(pasta_dishes__gte=9).order_by("-pasta_dishes")
        ],
        lambda: S12PgItalianRestaurant.objects.filter(owner__handle="pg_chef1").count(),
        lambda: S12PgRestaurant.objects.filter(name="Da Luigi").exists(),
        # Server-side cursor iterator in autocommit mode
        lambda: [(r.name, r.rating) for r in S12PgRestaurant.objects.order_by("s12pgplace_ptr_id").iterator(chunk_size=2)],
        lambda: list(S12PgRestaurant.objects.values_list("name", flat=True).order_by("name").iterator(chunk_size=2)),
    ]:
        _compare_pg(q, expect_native=True)

    # Server-side cursor iterator inside transaction.atomic()
    def _atomic_iter():
        with transaction.atomic():
            return [
                (r.name, r.pasta_dishes)
                for r in S12PgItalianRestaurant.objects.order_by("s12pgrestaurant_ptr_id").iterator(chunk_size=1)
            ]

    _compare_pg(_atomic_iter, expect_native=True)
