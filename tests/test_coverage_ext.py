import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models
from django.db.models import (
    Avg,
    BooleanField,
    Count,
    ExpressionWrapper,
    F,
    Max,
    Min,
    Q,
    Sum,
)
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
from django.test.utils import override_settings
from hypothesis import given, settings as hyp_settings, strategies as st
import pytest

import stochelo

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


def run_oracle(payload: dict) -> dict:
    assert ORACLE_BIN.exists(), f"Lean oracle missing at {ORACLE_BIN}; run `lake build` in formal/"
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class S12Owner(models.Model):
    handle = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S12Event(models.Model):
    owner = models.ForeignKey(S12Owner, on_delete=models.CASCADE, null=True, related_name="events")
    title = models.CharField(max_length=128, null=True)
    bucket = models.CharField(max_length=32, null=True)
    event_date = models.DateField(null=True)
    event_dt = models.DateTimeField(null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    payload = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S12Place(models.Model):
    owner = models.ForeignKey(S12Owner, on_delete=models.SET_NULL, null=True, related_name="places")
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=64, default="Amsterdam")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S12Restaurant(S12Place):
    serves_hot_dogs = models.BooleanField(default=False)
    rating = models.IntegerField(default=3)

    class Meta:
        app_label = "contenttypes"
        ordering = ["s12place_ptr_id"]


class S12ItalianRestaurant(S12Restaurant):
    pasta_dishes = models.IntegerField(default=5)

    class Meta:
        app_label = "contenttypes"
        ordering = ["s12restaurant_ptr_id"]


class S12Company(models.Model):
    company_name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class S12Supplier(S12Place, S12Company):
    sku_count = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"


ALL_MODELS = [
    S12Owner,
    S12Event,
    S12Place,
    S12Restaurant,
    S12ItalianRestaurant,
    S12Company,
    S12Supplier,
]


@pytest.fixture(scope="module", autouse=True)
def setup_tables():
    with connection.schema_editor() as se:
        for m in ALL_MODELS:
            se.create_model(m)
    yield
    with connection.schema_editor() as se:
        for m in reversed(ALL_MODELS):
            se.delete_model(m)


def _reset_data():
    for m in reversed(ALL_MODELS):
        m.objects.all().delete()


def _compare_stock_vs_native(fn, *, expect_native: bool = True, expect_fallback: bool = False):
    assert not stochelo.is_installed()
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock
    if expect_native:
        assert snap.native_executions >= 1, f"expected native execution, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected fallback: {snap}"
    if expect_fallback:
        assert snap.fallback_executions >= 1, f"expected fallback, got {snap}"
    return native


def test_datetime_lookups_and_extracts_sqlite():
    _reset_data()
    o1 = S12Owner.objects.create(handle="alice")
    o2 = S12Owner.objects.create(handle="bob")
    S12Event.objects.bulk_create(
        [
            S12Event(
                owner=o1,
                title="Launch",
                bucket="a",
                event_date=datetime.date(2023, 3, 15),
                event_dt=datetime.datetime(2023, 3, 15, 8, 15, 30),
                amount=Decimal("10.00"),
            ),
            S12Event(
                owner=o1,
                title="Midyear",
                bucket="a",
                event_date=datetime.date(2024, 6, 20),
                event_dt=datetime.datetime(2024, 6, 20, 14, 45, 5),
                amount=Decimal("25.50"),
            ),
            S12Event(
                owner=o2,
                title="YearEnd",
                bucket="b",
                event_date=datetime.date(2025, 12, 31),
                event_dt=datetime.datetime(2025, 12, 31, 23, 59, 59),
                amount=Decimal("100.00"),
            ),
            S12Event(
                owner=o2,
                title="Missing",
                bucket="b",
                event_date=None,
                event_dt=None,
                amount=None,
            ),
        ]
    )

    queries = [
        lambda: list(S12Event.objects.filter(event_date__year=2024).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__gt=2023).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__gte=2024).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__lt=2025).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__lte=2024).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__in=[2023, 2025]).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__year__range=(2023, 2024)).values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(event_date__year=2024).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__month=6).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_date__day__gte=20).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__year=2024).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__hour__gte=14).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__minute__in=[15, 59]).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__second__lte=30).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__date=datetime.date(2024, 6, 20)).values_list("title", flat=True)),
        lambda: list(
            S12Event.objects.filter(
                event_dt__date__range=(datetime.date(2023, 1, 1), datetime.date(2024, 12, 31))
            ).values_list("title", flat=True)
        ),
        lambda: list(S12Event.objects.exclude(event_dt__hour=14).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(event_dt__year__isnull=True).values_list("title", flat=True)),
        lambda: list(
            S12Event.objects.annotate(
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
        lambda: list(
            S12Event.objects.annotate(y=ExtractYear("event_dt"))
            .filter(y__gte=2024)
            .order_by("-y")
            .values_list("title", "y")
        ),
        lambda: list(S12Event.objects.filter(event_date__year__in=[]).values_list("id", flat=True)),
    ]
    for q in queries:
        _compare_stock_vs_native(q, expect_native=True)

    # USE_TZ=True: both DateField and DateTimeField lookups run natively.
    with override_settings(USE_TZ=True):
        _compare_stock_vs_native(
            lambda: list(S12Event.objects.filter(event_date__year=2024).values_list("title", flat=True)),
            expect_native=True,
        )
        _compare_stock_vs_native(
            lambda: list(S12Event.objects.filter(event_dt__hour=14).values_list("title", flat=True)),
            expect_native=True,
        )


def test_regex_and_iregex_sqlite():
    _reset_data()
    S12Event.objects.bulk_create(
        [
            S12Event(title="Alpha-01"),
            S12Event(title="alpha-02"),
            S12Event(title="Beta_99"),
            S12Event(title="gamma"),
            S12Event(title=None),
        ]
    )

    for q in [
        lambda: list(S12Event.objects.filter(title__regex=r"^Alpha-\d+$").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(title__iregex=r"^alpha-\d+$").values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(title__regex=r"^Alpha").values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(title__iregex=r"^(alpha|beta)").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(title__regex="").values_list("title", flat=True)),
    ]:
        _compare_stock_vs_native(q, expect_native=True)


def test_jsonfield_key_path_has_key_and_null_semantics_sqlite():
    _reset_data()
    S12Event.objects.bulk_create(
        [
            S12Event(title="r1", payload={"k": 1, "nested": {"x": "hi", "n": 10}, "arr": ["a", "b"], "flag": True}),
            S12Event(title="r2", payload={"k": 2, "nested": {"x": "bye", "n": 25}, "arr": ["c"], "flag": False}),
            S12Event(title="r3", payload={"k": None, "nested": {"x": None}, "arr": []}),
            S12Event(title="r4", payload={"other": 99}),
            S12Event(title="r5", payload=None),
        ]
    )

    for q in [
        lambda: list(S12Event.objects.filter(payload__k=1).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__k=None).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__k__isnull=True).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__k__isnull=False).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__has_key="k").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__nested__has_key="n").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__nested__x="hi").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__nested__x=None).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__nested__n__gt=15).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__arr__0="a").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__arr__1="b").values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__flag=True).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__flag=False).values_list("title", flat=True)),
        lambda: list(S12Event.objects.filter(payload__k__in=[1, 2]).values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(payload__k=1).values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(payload__k=None).values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(payload__k__isnull=True).values_list("title", flat=True)),
        lambda: list(S12Event.objects.exclude(payload__has_key="k").values_list("title", flat=True)),
    ]:
        _compare_stock_vs_native(q, expect_native=True)


def test_concrete_mti_reads_and_safe_write_fallback_sqlite():
    _reset_data()
    o1 = S12Owner.objects.create(handle="chef1")
    o2 = S12Owner.objects.create(handle="chef2")
    S12Restaurant.objects.create(owner=o1, name="Joe's", city="Rotterdam", serves_hot_dogs=True, rating=4)
    S12Restaurant.objects.create(owner=o2, name="Bistro", city="Utrecht", serves_hot_dogs=False, rating=5)
    S12ItalianRestaurant.objects.create(
        owner=o1, name="Trattoria", city="Amsterdam", serves_hot_dogs=False, rating=5, pasta_dishes=14
    )
    S12ItalianRestaurant.objects.create(
        owner=o2, name="Osteria", city="Haarlem", serves_hot_dogs=True, rating=4, pasta_dishes=8
    )

    def _hydrate_rest(qs):
        return [
            (type(r).__name__, r.id, r.s12place_ptr_id, r.name, r.city, r.serves_hot_dogs, r.rating)
            for r in qs
        ]

    def _hydrate_ital(qs):
        return [
            (
                type(r).__name__,
                r.id,
                r.s12place_ptr_id,
                r.s12restaurant_ptr_id,
                r.name,
                r.city,
                r.serves_hot_dogs,
                r.rating,
                r.pasta_dishes,
            )
            for r in qs
        ]

    for q in [
        lambda: _hydrate_rest(S12Restaurant.objects.all()),
        lambda: _hydrate_rest(S12Restaurant.objects.filter(city="Amsterdam")),
        lambda: _hydrate_rest(S12Restaurant.objects.filter(serves_hot_dogs=True).order_by("-name")),
        lambda: _hydrate_rest(S12Restaurant.objects.exclude(city="Utrecht").order_by("name")),
        lambda: _hydrate_rest(S12Restaurant.objects.filter(owner__handle="chef1")),
        lambda: list(S12Restaurant.objects.values("name", "serves_hot_dogs").order_by("name")),
        lambda: S12Restaurant.objects.filter(rating__gte=4).count(),
        lambda: S12Restaurant.objects.filter(name="Trattoria").exists(),
        lambda: _hydrate_ital(S12ItalianRestaurant.objects.all()),
        lambda: _hydrate_ital(S12ItalianRestaurant.objects.filter(city="Amsterdam", pasta_dishes__gte=10)),
        lambda: _hydrate_ital(S12ItalianRestaurant.objects.exclude(serves_hot_dogs=True)),
        lambda: S12ItalianRestaurant.objects.filter(owner__handle="chef2").count(),
        lambda: list(S12ItalianRestaurant.objects.values_list("name", "rating", "pasta_dishes").order_by("-pasta_dishes")),
    ]:
        _compare_stock_vs_native(q, expect_native=True)

    # Multiple concrete parents (diamond/multi-inheritance) falls back cleanly.
    S12Supplier.objects.create(name="SupA", company_name="CoA", sku_count=12)
    _compare_stock_vs_native(
        lambda: list(S12Supplier.objects.values_list("name", "company_name", "sku_count")),
        expect_native=False,
        expect_fallback=True,
    )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        created = S12Restaurant.objects.create(name="NewSpot", city="Delft", serves_hot_dogs=True, rating=3)
        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 1
        assert snap.fallback_executions == 0
        assert S12Place.objects.filter(pk=created.pk, name="NewSpot").exists()
        stochelo.reset_telemetry()
        sup_created = S12Supplier.objects.create(name="SupB", company_name="CoB", sku_count=4)
        assert stochelo.get_telemetry().fallback_executions >= 1
        assert sup_created.pk is not None
        stochelo.reset_telemetry()
        updated = S12Restaurant.objects.filter(pk=created.pk).update(rating=5)
        assert updated == 1
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0

    pk = created.pk
    assert S12Restaurant.objects.get(pk=pk).rating == 5
    with stochelo.patch_django():
        created.delete()
    assert not S12Place.objects.filter(pk=pk).exists()


def test_selected_aggregate_order_survives_reprojection_and_reordering():
    _reset_data()
    S12Event.objects.bulk_create(
        [
            S12Event(bucket="x", amount=Decimal("1.00")),
            S12Event(bucket="y", amount=Decimal("3.00")),
            S12Event(bucket="x", amount=Decimal("4.00")),
        ]
    )

    def rows():
        grouped = S12Event.objects.values("bucket").annotate(total=Sum("amount"))
        ranked = grouped.order_by("-total")
        return (
            list(ranked),
            list(ranked.order_by("total")),
            list(ranked.values_list("bucket", flat=True)),
            list(grouped.values("bucket").order_by("-total")),
            list(ranked.order_by("-bucket")),
            list(grouped.order_by("bucket")),
        )

    _compare_stock_vs_native(rows)


def test_iterator_chunk_size_expr_wrapper_q_and_decimal_having_sqlite():
    _reset_data()
    o1 = S12Owner.objects.create(handle="owner1")
    S12Event.objects.bulk_create(
        [
            S12Event(owner=o1, title=f"ev-{i}", bucket=f"b{i % 3}", amount=Decimal(f"{i * 15}.50"))
            for i in range(1, 16)
        ]
        + [S12Event(owner=o1, title=None, bucket="b0", amount=None)]
    )

    # iterator() validation errors match Django
    with stochelo.patch_django():
        with pytest.raises(ValueError, match="Chunk size must be strictly positive."):
            S12Event.objects.iterator(chunk_size=0)
        with pytest.raises(ValueError, match="Chunk size must be strictly positive."):
            S12Event.objects.iterator(chunk_size=-5)
        with pytest.raises(ValueError, match="chunk_size must be provided"):
            S12Owner.objects.prefetch_related("events").iterator()

    for q in [
        lambda: [(e.id, e.title) for e in S12Event.objects.order_by("id").iterator(chunk_size=4)],
        lambda: list(S12Event.objects.order_by("id").values("id", "bucket").iterator(chunk_size=5)),
        lambda: list(S12Event.objects.order_by("id").values_list("title", flat=True).iterator(chunk_size=3)),
        lambda: [
            (r.id, r.bucket)
            for r in S12Event.objects.order_by("id").values_list("id", "bucket", named=True).iterator(chunk_size=6)
        ],
        lambda: [
            (o.handle, [e.title for e in o.events.all()])
            for o in S12Owner.objects.prefetch_related("events").iterator(chunk_size=2)
        ],
        lambda: list(S12Event.objects.none().iterator(chunk_size=4)),
        lambda: list(
            S12Event.objects.annotate(
                is_b0=ExpressionWrapper(Q(bucket="b0"), output_field=BooleanField()),
                not_ev1=ExpressionWrapper(~Q(title="ev-1"), output_field=BooleanField()),
                always_on=ExpressionWrapper(Q(), output_field=BooleanField()),
            ).values_list("id", "is_b0", "not_ev1", "always_on")
        ),
        lambda: list(
            S12Event.objects.values("bucket")
            .annotate(total=Sum("amount"), avg_a=Avg("amount"), min_a=Min("amount"), max_a=Max("amount"))
            .filter(total__gt=Decimal("500.00"))
            .order_by("bucket")
        ),
        lambda: list(
            S12Event.objects.values("bucket")
            .annotate(total=Sum("amount", default=Decimal("0.00")))
            .exclude(total__lt=Decimal("600.00"))
            .order_by("bucket")
        ),
    ]:
        _compare_stock_vs_native(q, expect_native=True)


@hyp_settings(max_examples=55, deadline=None)
@given(
    rows=st.lists(
        st.one_of(
            st.none(),
            st.tuples(
                st.integers(min_value=2000, max_value=2030),
                st.integers(min_value=1, max_value=12),
                st.integers(min_value=1, max_value=28),
                st.integers(min_value=0, max_value=23),
                st.integers(min_value=0, max_value=59),
                st.integers(min_value=0, max_value=59),
            ),
        ),
        min_size=1,
        max_size=8,
    ),
    chunk_size=st.integers(min_value=1, max_value=5),
    json_vals=st.lists(
        st.one_of(
            st.none(),
            st.just({"a": {"b": 1}, "k": None}),
            st.just({"a": {"b": 2}, "k": 5}),
            st.just({"other": 1}),
            st.just({"a": {"c": 3}}),
        ),
        min_size=1,
        max_size=6,
    ),
    target_k=st.sampled_from([None, 5]),
    mti_pairs=st.lists(
        st.tuples(st.sampled_from(["Amsterdam", "Utrecht", "Delft"]), st.booleans(), st.integers(min_value=1, max_value=5)),
        min_size=1,
        max_size=6,
    ),
    flag_target=st.sampled_from(["b0", "b1", "b2"]),
)
def test_three_way_lean_oracle_hypothesis_fuzz(rows, chunk_size, json_vals, target_k, mti_pairs, flag_target):
    _reset_data()

    # 1) Date/Time extracts + chunked iterator streaming + ExpressionWrapper(Q)
    dt_oracle_rows = []
    ev_objs = []
    q_oracle_rows = []
    for idx, tup in enumerate(rows):
        bkt = f"b{idx % 3}" if idx % 2 == 0 else None
        if tup is None:
            ev_objs.append(S12Event(title=f"e{idx}", bucket=bkt, event_date=None, event_dt=None))
            dt_oracle_rows.append(None)
        else:
            y, m, d, h, mi, s = tup
            ev_objs.append(
                S12Event(
                    title=f"e{idx}",
                    bucket=bkt,
                    event_date=datetime.date(y, m, d),
                    event_dt=datetime.datetime(y, m, d, h, mi, s),
                )
            )
            dt_oracle_rows.append({"year": y, "month": m, "day": d, "hour": h, "minute": mi, "second": s})
        q_oracle_rows.append({"bucket": bkt})
    S12Event.objects.bulk_create(ev_objs)

    dt_oracle = run_oracle({"op": "coverage_ext", "subop": "datetime", "rows": dt_oracle_rows})
    chunk_oracle = run_oracle(
        {
            "op": "coverage_ext",
            "subop": "chunk_stream",
            "chunk_size": chunk_size,
            "items": [i for i in range(len(rows))],
        }
    )
    ew_oracle = run_oracle(
        {
            "op": "coverage_ext",
            "subop": "expr_wrapper_q",
            "table": "events",
            "columns": [{"name": "bucket", "nullable": True}],
            "filter": {"kind": "atom", "col": "bucket", "op": "exact", "value": flag_target},
            "rows": q_oracle_rows,
        }
    )

    dt_res = _compare_stock_vs_native(
        lambda: [
            {
                "year": r[0],
                "month": r[1],
                "day": r[2],
                "hour": r[3],
                "minute": r[4],
                "second": r[5],
                "trunc_date": (
                    {"year": r[6].year, "month": r[6].month, "day": r[6].day} if r[6] is not None else None
                ),
            }
            for r in S12Event.objects.order_by("id")
            .annotate(
                y=ExtractYear("event_dt"),
                m=ExtractMonth("event_dt"),
                d=ExtractDay("event_dt"),
                h=ExtractHour("event_dt"),
                mi=ExtractMinute("event_dt"),
                s=ExtractSecond("event_dt"),
                td=TruncDate("event_dt"),
            )
            .values_list("y", "m", "d", "h", "mi", "s", "td")
        ]
    )
    assert dt_res == dt_oracle["rows"]

    iter_titles = _compare_stock_vs_native(
        lambda: [e.title for e in S12Event.objects.order_by("id").iterator(chunk_size=chunk_size)]
    )
    assert len(iter_titles) == len(chunk_oracle["flattened"])
    assert chunk_oracle["equiv"] is True

    ew_flags = _compare_stock_vs_native(
        lambda: list(
            S12Event.objects.order_by("id")
            .annotate(
                f=ExpressionWrapper(Q(bucket=flag_target), output_field=BooleanField()),
                nf=ExpressionWrapper(~Q(bucket=flag_target), output_field=BooleanField()),
            )
            .values_list("f", "nf")
        )
    )
    assert [x[0] for x in ew_flags] == ew_oracle["flags"]
    assert [x[1] for x in ew_flags] == ew_oracle["neg_flags"]

    # 2) JSONField path traversal + NULL vs missing key + path associativity
    S12Event.objects.all().delete()
    json_docs = []
    for idx, doc in enumerate(json_vals, start=1):
        ev = S12Event.objects.create(title=f"j{idx}", payload=doc)
        json_docs.append({"id": ev.id, "doc": doc})
    j_oracle = run_oracle(
        {
            "op": "coverage_ext",
            "subop": "json_path",
            "path": ["k"],
            "path_prefix": ["a"],
            "path_suffix": ["b"],
            "has_key": "k",
            "target": target_k,
            "docs": json_docs,
        }
    )
    assert j_oracle["assoc_ok"] is True
    j_exact = _compare_stock_vs_native(
        lambda: list(S12Event.objects.filter(payload__k=target_k).order_by("id").values_list("id", flat=True))
    )
    j_isnull = _compare_stock_vs_native(
        lambda: list(S12Event.objects.filter(payload__k__isnull=True).order_by("id").values_list("id", flat=True))
    )
    j_haskey = _compare_stock_vs_native(
        lambda: list(S12Event.objects.filter(payload__has_key="k").order_by("id").values_list("id", flat=True))
    )
    assert j_exact == j_oracle["exact_ids"]
    assert j_isnull == j_oracle["isnull_ids"]
    assert j_haskey == j_oracle["has_key_ids"]

    # 3) MTI auto-parent INNER JOIN bijection
    parents_oracle = []
    children_oracle = []
    for idx, (city, hot_dogs, rating) in enumerate(mti_pairs):
        r = S12Restaurant.objects.create(name=f"R{idx}", city=city, serves_hot_dogs=hot_dogs, rating=rating)
        parents_oracle.append({"pk": r.id, "vals": {"id": r.id, "city": city}})
        children_oracle.append(
            {"parent_ptr": r.s12place_ptr_id, "vals": {"serves_hot_dogs": hot_dogs, "rating": rating}}
        )
    mti_oracle = run_oracle(
        {
            "op": "coverage_ext",
            "subop": "mti_join",
            "parents": parents_oracle,
            "children": children_oracle,
            "filter": {"kind": "atom", "col": "city", "op": "exact", "value": "Amsterdam"},
            "select_cols": ["id", "city", "serves_hot_dogs", "rating"],
        }
    )
    assert mti_oracle["joined_count"] == mti_oracle["child_count"]
    mti_res = _compare_stock_vs_native(
        lambda: [
            [r.id, r.city, r.serves_hot_dogs, r.rating]
            for r in S12Restaurant.objects.filter(city="Amsterdam").order_by("s12place_ptr_id")
        ]
    )
    assert mti_res == mti_oracle["rows"]
