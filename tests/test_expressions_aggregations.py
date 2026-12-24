import datetime
from decimal import Decimal

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.core.exceptions import FieldError, ValidationError
from django.db import connection, models, transaction
from django.db.models import Avg, Case, Count, F, Max, Min, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.expressions import OutputFieldIsNoneError
from django.db.models.functions import Coalesce
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo import StocheloManager


class Team(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, null=True)
    multiplier = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Metric(models.Model):
    label = models.CharField(max_length=64)
    tag = models.CharField(max_length=32, null=True)
    score = models.IntegerField(null=True)
    bonus = models.IntegerField(null=True)
    base = models.IntegerField(default=10)
    weight = models.FloatField(null=True)
    active = models.BooleanField(default=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    recorded_on = models.DateField(null=True)
    team = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, related_name="metrics")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class OptInMetric(models.Model):
    tag = models.CharField(max_length=32)
    score = models.IntegerField(null=True)
    base = models.IntegerField(default=0)

    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def create_expr_agg_tables():
    with connection.schema_editor() as editor:
        editor.create_model(Team)
        editor.create_model(Metric)
        editor.create_model(OptInMetric)

    t1 = Team.objects.create(name="Core", region="NA", multiplier=2)
    t2 = Team.objects.create(name="Infra", region=None, multiplier=3)

    Metric.objects.bulk_create(
        [
            Metric(
                label="m1",
                tag="a",
                score=10,
                bonus=10,
                base=5,
                weight=1.5,
                active=True,
                amount=Decimal("10.00"),
                recorded_on=datetime.date(2026, 1, 1),
                team=t1,
            ),
            Metric(
                label="m2",
                tag="a",
                score=20,
                bonus=5,
                base=8,
                weight=2.5,
                active=True,
                amount=Decimal("20.00"),
                recorded_on=datetime.date(2026, 1, 2),
                team=t1,
            ),
            Metric(
                label="m3",
                tag="b",
                score=None,
                bonus=5,
                base=10,
                weight=None,
                active=False,
                amount=None,
                recorded_on=datetime.date(2026, 1, 3),
                team=t2,
            ),
            Metric(
                label="m4",
                tag="b",
                score=30,
                bonus=None,
                base=12,
                weight=4.0,
                active=True,
                amount=Decimal("30.00"),
                recorded_on=datetime.date(2026, 1, 4),
                team=t2,
            ),
            Metric(
                label="m5",
                tag=None,
                score=None,
                bonus=None,
                base=20,
                weight=3.0,
                active=False,
                amount=Decimal("5.00"),
                recorded_on=None,
                team=None,
            ),
            Metric(
                label="m6",
                tag="c",
                score=15,
                bonus=15,
                base=3,
                weight=2.0,
                active=True,
                amount=Decimal("15.00"),
                recorded_on=datetime.date(2026, 1, 6),
                team=t1,
            ),
        ]
    )
    OptInMetric.objects.bulk_create(
        [
            OptInMetric(tag="x", score=10, base=1),
            OptInMetric(tag="x", score=30, base=2),
            OptInMetric(tag="y", score=None, base=5),
        ]
    )


def test_boolean_value_rejects_invalid_integers_on_evaluation():
    with stochelo.patch_django():
        invalid = Value(-1, output_field=models.BooleanField())
        rows = Metric.objects.annotate(flag=invalid).values_list("flag", flat=True)
        with pytest.raises(ValidationError):
            list(rows)


def test_boolean_bulk_update_rejects_invalid_integers():
    item = Metric.objects.filter(active=False).first()
    item.active = 2
    with stochelo.patch_django(), pytest.raises(ValidationError), transaction.atomic():
        Metric.objects.bulk_update([item], ["active"])
    item.refresh_from_db()
    assert item.active is False


def test_f_value_arithmetic_and_coalesce_filters_and_excludes():
    queries = [
        lambda: list(Metric.objects.filter(score=F("bonus")).values_list("label", flat=True)),
        lambda: list(Metric.objects.exclude(score=F("bonus")).values_list("label", flat=True)),
        lambda: list(Metric.objects.filter(score__gt=F("bonus")).values_list("label", flat=True)),
        lambda: list(Metric.objects.exclude(score__gt=F("bonus")).values_list("label", flat=True)),
        lambda: list(Metric.objects.filter(score__gte=F("base") * 2).values_list("label", flat=True)),
        lambda: list(Metric.objects.exclude(base=F("base") + 0).values_list("label", flat=True)),
        lambda: list(
            Metric.objects.filter(score=Coalesce("bonus", Value(30))).values_list("label", flat=True)
        ),
        lambda: list(
            Metric.objects.exclude(score=Coalesce("bonus", Value(30))).values_list("label", flat=True)
        ),
        lambda: list(
            Metric.objects.filter(score__gt=F("team__multiplier") * 5).values_list("label", flat=True)
        ),
        lambda: list(
            Metric.objects.filter(Q(score=F("bonus")) | Q(base__gte=20)).values_list("label", flat=True)
        ),
    ]

    for fn in queries:
        stock = fn()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = fn()
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0


def test_scalar_annotations_on_models_select_related_and_values():
    def build_model_ann():
        return list(
            Metric.objects.annotate(
                total=F("base") + Value(10),
                safe_score=Coalesce("score", Value(0)),
                doubled=F("score") * 2,
                scaled=F("base") * F("team__multiplier"),
                is_on=Coalesce("active", Value(False)),
            )
            .filter(safe_score__gte=10)
            .order_by("-safe_score", "id")
        )

    stock_objs = build_model_ann()
    stock_tuples = [
        (o.label, o.total, o.safe_score, o.doubled, o.scaled, o.is_on, type(o.is_on))
        for o in stock_objs
    ]

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_objs = build_model_ann()
        snap = stochelo.get_telemetry()
    nat_tuples = [
        (o.label, o.total, o.safe_score, o.doubled, o.scaled, o.is_on, type(o.is_on))
        for o in nat_objs
    ]
    assert nat_tuples == stock_tuples
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0

    # Chained scalar annotations + select_related single-query hydration
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            rows = list(
                Metric.objects.select_related("team")
                .annotate(a=F("base") + 1)
                .annotate(b=F("a") * 3)
                .order_by("id")
            )
            extracted = [(r.label, r.a, r.b, r.team.name if r.team else None) for r in rows]
        assert len(ctx) == 1
        assert extracted[0] == ("m1", 6, 18, "Core")
        assert extracted[4] == ("m5", 21, 63, None)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

    # annotate + values / values_list / flat values_list
    stock_v = list(Metric.objects.annotate(d=F("base") * 2).values("label", "d").order_by("d"))
    stock_v_all = list(Metric.objects.annotate(d=F("base") * 2).values().order_by("id"))
    stock_vl = list(
        Metric.objects.annotate(d=F("base") * 2).order_by("id").values_list("d", flat=True)
    )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_v = list(Metric.objects.annotate(d=F("base") * 2).values("label", "d").order_by("d"))
        nat_v_all = list(Metric.objects.annotate(d=F("base") * 2).values().order_by("id"))
        nat_vl = list(
            Metric.objects.annotate(d=F("base") * 2).order_by("id").values_list("d", flat=True)
        )
        snap = stochelo.get_telemetry()

    assert nat_v == stock_v
    assert nat_v_all == stock_v_all
    assert nat_vl == stock_vl
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


def test_aggregate_metrics_filters_defaults_joins_and_empty_short_circuit():
    def run_aggs():
        r1 = Metric.objects.aggregate(
            Count("id"),
            total_rows=Count("*"),
            non_null_scores=Count("score"),
            distinct_tags=Count("tag", distinct=True),
            active_count=Count("id", filter=Q(active=True)),
            sum_score=Sum("score"),
            sum_expr=Sum(F("base") * 2),
            sum_filtered_def=Sum("score", filter=Q(tag="missing"), default=0),
            min_score=Min("score"),
            max_score=Max("score"),
            avg_score=Avg("score"),
            avg_empty_def=Avg("score", filter=Q(tag="missing"), default=0),
        )
        r2 = Metric.objects.filter(team__name="Core").aggregate(
            n=Count("id"),
            s=Sum("score"),
            a=Avg("score"),
        )
        r3 = Metric.objects.annotate(d=F("base") * 2).aggregate(sum_d=Sum("d"))
        r4 = Metric.objects.filter(tag="missing").aggregate(
            c=Count("id"),
            s=Sum("score"),
            s_def=Sum("score", default=0),
            a=Avg("score"),
            a_def=Avg("score", default=0),
        )
        r5 = Metric.objects.none().aggregate(
            c=Count("id"),
            s=Sum("score"),
            s_def=Sum("score", default=0),
            a_def=Avg("score", default=0),
        )
        r6 = Metric.objects.aggregate()
        return r1, r2, r3, r4, r5, r6

    stock = run_aggs()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_aggs()
        snap = stochelo.get_telemetry()

        with CaptureQueriesContext(connection) as ctx:
            empty_res = Metric.objects.none().aggregate(
                c=Count("id"),
                s=Sum("score", default=0),
                m=Max("score"),
            )
            empty_empty = Metric.objects.aggregate()
        assert len(ctx) == 0
        assert empty_res == {"c": 0, "s": 0, "m": None}
        assert empty_empty == {}

    assert native == stock
    assert type(native[0]["avg_score"]) is float
    assert type(native[0]["sum_score"]) is int
    assert type(native[3]["a_def"]) is float
    assert snap.native_executions == 6
    assert snap.native_empty_short_circuits == 2
    assert snap.fallback_executions == 0


def test_group_by_having_ordering_count_and_exists():
    def run_grouped():
        q1 = list(
            Metric.objects.values("tag")
            .annotate(
                n=Count("id"),
                non_null=Count("score"),
                total_base=Sum("base"),
                avg_base=Avg("base"),
                hi=Max("score"),
            )
            .order_by("-total_base", "tag")
        )
        q2 = list(
            Metric.objects.values("tag")
            .annotate(n=Count("id"), total_base=Sum("base"))
            .filter(active=True, n__gte=2)
            .order_by("-n")
        )
        q3 = list(
            Metric.objects.values("tag")
            .annotate(n=Count("id"))
            .exclude(n=1)
            .order_by("tag")
        )
        q4 = list(
            Metric.objects.values_list("tag")
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .order_by("tag")
        )
        q5 = list(
            Metric.objects.values_list("tag", flat=True)
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .order_by("tag")
        )
        c1 = Metric.objects.values("tag").annotate(n=Count("id")).filter(n__gt=1).count()
        e1 = Metric.objects.values("tag").annotate(n=Count("id")).filter(n__gt=1).exists()
        e2 = Metric.objects.values("tag").annotate(n=Count("id")).filter(n__gt=99).exists()
        return q1, q2, q3, q4, q5, c1, e1, e2

    stock = run_grouped()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_grouped()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert snap.native_executions == 8
    assert snap.fallback_executions == 0


def test_native_update_with_expressions_and_coalesce():
    try:
        with transaction.atomic():
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                updated = Metric.objects.filter(tag="a").update(
                    base=F("base") + Value(10),
                    score=Coalesce("score", Value(0)) * 2,
                )
                assert updated == 2
                rows = list(
                    Metric.objects.filter(tag="a").order_by("id").values_list("label", "base", "score")
                )
                assert rows == [("m1", 15, 20), ("m2", 18, 40)]

                updated2 = Metric.objects.filter(label="m3").update(
                    score=Coalesce("score", "bonus", Value(99))
                )
                assert updated2 == 1
                assert Metric.objects.get(label="m3").score == 5

                snap = stochelo.get_telemetry()
                assert snap.native_executions == 4
                assert snap.fallback_executions == 0
            raise RuntimeError("rollback_update_test")
    except RuntimeError:
        pass


def test_opt_in_manager_expr_agg():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()

    agg = OptInMetric.objects.aggregate(
        n=Count("id"),
        s=Sum("score"),
        a=Avg("score"),
    )
    assert agg == {"n": 3, "s": 40, "a": 20.0}

    grouped = list(
        OptInMetric.objects.values("tag").annotate(n=Count("id"), total=Sum("base")).order_by("tag")
    )
    assert grouped == [{"tag": "x", "n": 2, "total": 3}, {"tag": "y", "n": 1, "total": 5}]

    annotated = list(
        OptInMetric.objects.annotate(safe=Coalesce("score", Value(0)) + F("base")).order_by("id")
    )
    assert [o.safe for o in annotated] == [11, 32, 5]

    snap = stochelo.get_telemetry()
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


def test_expr_agg_sound_fallbacks_preserve_django_semantics():
    with stochelo.patch_django():
        # Reverse-FK aggregate on Model QuerySet runs natively
        stochelo.reset_telemetry()
        teams = list(Team.objects.annotate(metric_count=Count("metrics")).order_by("id"))
        assert [(t.name, t.metric_count) for t in teams] == [("Core", 3), ("Infra", 2)]
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # Sum(DecimalField) and DecimalField arithmetic run natively
        stochelo.reset_telemetry()
        dec_sum = Metric.objects.aggregate(s=Sum("amount"))
        assert dec_sum == {"s": Decimal("80.00")}
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
        dec_arith = list(
            Metric.objects.filter(amount__isnull=False)
            .annotate(doubled_amt=F("amount") * 2)
            .order_by("id")
            .values_list("doubled_amt", flat=True)
        )
        assert dec_arith[0] == Decimal("20.00")
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0

        # DateField + timedelta runs natively
        stochelo.reset_telemetry()
        shifted = list(
            Metric.objects.filter(recorded_on__isnull=False)
            .annotate(next_day=F("recorded_on") + datetime.timedelta(days=1))
            .order_by("id")
        )
        assert shifted[0].next_day.replace(tzinfo=None) == datetime.datetime(2026, 1, 2, 0, 0)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # Nullable compound expression under exclude runs natively with exact Django 3VL
        stochelo.reset_telemetry()
        excl_nat = list(Metric.objects.exclude(score=F("bonus") + 0).values_list("label", flat=True))
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
    excl_stock = list(Metric.objects.exclude(score=F("bonus") + 0).values_list("label", flat=True))
    assert excl_nat == excl_stock

    # Nullable Sum under exclude in HAVING runs natively with exact Django 3VL
    stock_having_excl = list(
        Metric.objects.values("tag").annotate(s=Sum("score")).exclude(s=30).order_by("tag")
    )
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_having_excl = list(
            Metric.objects.values("tag").annotate(s=Sum("score")).exclude(s=30).order_by("tag")
        )
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
    assert nat_having_excl == stock_having_excl

    # Case/When and Subquery run natively
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        cased = list(
            Metric.objects.annotate(
                bucket=Case(When(base__gte=10, then=Value("hi")), default=Value("lo"))
            )
            .order_by("id")
            .values_list("bucket", flat=True)
        )
        assert cased == ["lo", "lo", "hi", "hi", "hi", "lo"]
        subq = Subquery(Team.objects.filter(pk=OuterRef("team_id")).values("name")[:1])
        with_subq = list(Metric.objects.annotate(tname=subq).order_by("id").values_list("tname", flat=True))
        assert with_subq[0] == "Core"
        assert with_subq[4] is None
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0

        # RawSQL executes natively with exact output
        from django.db.models.expressions import RawSQL

        stochelo.reset_telemetry()
        raw_vals = list(Metric.objects.annotate(r=RawSQL("base + 1", [])).order_by("id").values_list("r", flat=True))
        assert raw_vals[0] == 6
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # Django validation errors preserved via fallback
        with pytest.raises(OutputFieldIsNoneError):
            list(Metric.objects.annotate(bad=Value(None)))
        with pytest.raises(ValueError):
            Metric.objects.aggregate(**{'bad"alias': Count("id")})
        with pytest.raises(FieldError):
            list(Metric.objects.annotate(mixed=Coalesce("score", Value(1.5))))
