import pickle

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import connection, models, transaction
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, Length, Lower, NullIf, Upper
from django.test.utils import CaptureQueriesContext, isolate_apps
import pytest

import stochelo
from stochelo import StocheloManager


class S6Member(models.Model):
    name = models.CharField(max_length=64)
    nick = models.CharField(max_length=64, null=True)
    tier = models.CharField(max_length=16, null=True)
    points = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    objects = models.Manager()
    stochelo_objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S6Entry(models.Model):
    member = models.ForeignKey(S6Member, on_delete=models.CASCADE, null=True, related_name="entries")
    title = models.CharField(max_length=64)
    score = models.IntegerField(null=True)
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_adv_expr_tables():
    with connection.schema_editor() as editor:
        editor.create_model(S6Member)
        editor.create_model(S6Entry)

    m1 = S6Member.objects.create(name="Ada", nick="ace", tier="gold", points=100, active=True)
    m2 = S6Member.objects.create(name="Bob", nick=None, tier="silver", points=50, active=True)
    m3 = S6Member.objects.create(name="Cy", nick="cy", tier=None, points=None, active=False)
    m4 = S6Member.objects.create(name="Di", nick="di", tier="gold", points=0, active=True)

    S6Entry.objects.bulk_create(
        [
            S6Entry(member=m1, title="First", score=80, published=True),
            S6Entry(member=m1, title="Second", score=95, published=True),
            S6Entry(member=m2, title="Draft", score=40, published=False),
            S6Entry(member=m2, title="Live", score=None, published=True),
            S6Entry(member=m4, title="Zero", score=0, published=True),
            S6Entry(member=None, title="Orphan", score=99, published=True),
        ]
    )


def test_annotation_conflicts_follow_fields_and_projection():
    with stochelo.patch_django():
        assert S6Entry.objects.annotate(label=F("title"))._native_plan is not None
        for alias in ("member", "member_id", "title"):
            with pytest.raises(ValueError, match="conflicts with a field"):
                S6Entry.objects.alias(**{alias: Value(1)})
        with pytest.raises(ValueError, match="conflicts with a field"):
            S6Member.objects.annotate(entries=Value(2))
        projected = S6Entry.objects.values("title").annotate(member_id=Value(1))
        assert projected._native_plan is not None
        assert projected.order_by("id").first() == {"title": "First", "member_id": 1}


@isolate_apps("django.contrib.contenttypes")
def test_new_reverse_relation_invalidates_annotation_names():
    class Author(models.Model):
        class Meta:
            app_label = "contenttypes"

    with stochelo.patch_django():
        assert Author.objects.annotate(books=Value(1))._native_plan is not None

        class Book(models.Model):
            author = models.ForeignKey(Author, related_name="books", on_delete=models.CASCADE)

            class Meta:
                app_label = "contenttypes"

        with pytest.raises(ValueError, match="conflicts with a field"):
            Author.objects.annotate(books=Value(1))


def test_case_when_annotate_filter_order_and_empty_branches():
    def run():
        tiered = list(
            S6Member.objects.annotate(
                label=Case(
                    When(points__gte=80, then=Value("high")),
                    When(Q(points__gte=40) & Q(active=True), then=Value("mid")),
                    default=Value("low"),
                )
            )
            .order_by("id")
            .values_list("name", "label")
        )
        # Missing default yields NULL
        no_default = list(
            S6Member.objects.annotate(
                flag=Case(When(tier="gold", then=Value(1)))
            )
            .order_by("id")
            .values_list("name", "flag")
        )
        # Empty Case(default=...) eliminates CASE wrapper
        empty_case = list(
            S6Member.objects.annotate(const=Case(default=Value("ok")))
            .order_by("id")
            .values_list("const", flat=True)
        )
        # Negated nullable condition inside When (3VL guard inside CASE WHEN)
        neg_when = list(
            S6Member.objects.annotate(
                non_gold=Case(When(~Q(tier="gold"), then=Value("yes")), default=Value("no"))
            )
            .order_by("id")
            .values_list("name", "non_gold")
        )
        # Case with explicit FloatField output_field coercing ints -> float
        float_case = list(
            S6Member.objects.annotate(
                w=Case(When(active=True, then=Value(1)), default=Value(0), output_field=FloatField())
            )
            .order_by("id")
            .values_list("w", flat=True)
        )
        # Filter and order_by on non-nullable Case annotation (including exclude!)
        filt_case = list(
            S6Member.objects.annotate(
                rank=Case(
                    When(points__gte=80, then=Value(1)),
                    When(points__gte=40, then=Value(2)),
                    default=Value(3),
                )
            )
            .exclude(rank=3)
            .order_by("rank", "id")
            .values_list("name", "rank")
        )
        return tiered, no_default, empty_case, neg_when, float_case, filt_case

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == [("Ada", "high"), ("Bob", "mid"), ("Cy", "low"), ("Di", "low")]
    assert native[1] == [("Ada", 1), ("Bob", None), ("Cy", None), ("Di", 1)]
    assert native[2] == ["ok", "ok", "ok", "ok"]
    assert native[3] == [("Ada", "no"), ("Bob", "yes"), ("Cy", "yes"), ("Di", "no")]
    assert native[4] == [1.0, 1.0, 0.0, 1.0]
    assert all(type(v) is float for v in native[4])
    assert native[5] == [("Ada", 1), ("Bob", 2)]
    assert snap.native_executions == 6
    assert snap.fallback_executions == 0


def test_case_compiles_supported_conditions_and_replays_xor(monkeypatch):
    import stochelo.bridge as bridge

    def labels(condition):
        branch = Case(When(condition, then=Value("match")), default=Value("other"))
        rows = S6Entry.objects.annotate(label=branch).order_by("id")
        return list(rows.values_list("title", "label"))

    def matched():
        return Q(member__tier="gold") & ~Q(score__lte=10)

    def xor():
        return Q(score__isnull=True) ^ Q(published=True)

    expected = labels(matched()), labels(xor())
    original = bridge.build_native_filter
    slow = []

    def record(*args, **kwargs):
        slow.append(args[1])
        return original(*args, **kwargs)

    with stochelo.patch_django():
        monkeypatch.setattr(bridge, "build_native_filter", record)
        stochelo.reset_telemetry()
        assert labels(matched()) == expected[0]
        assert not slow
        assert labels(xor()) == expected[1]
        assert len(slow) == 1
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 2
        assert snap.fallback_executions == 0


def test_filtered_aggregate_replay_preserves_sources_and_predicate():
    source = F("entries__score")
    thresholds = [80, 95]
    predicate = Q(entries__score__in=thresholds)
    aggregate = models.Sum(source, filter=predicate)
    with stochelo.patch_django():
        qs = S6Member.objects.annotate(total=aggregate).order_by("id").values_list("total", flat=True)
        pending = qs.all()
        source.name = "points"
        thresholds.clear()
        predicate.negate()
        aggregate.source_expressions.clear()
        aggregate.filter = None
        stochelo.reset_telemetry()
        assert list(qs) == [175, None, None, None]
        assert stochelo.get_telemetry().native_executions == 1

    assert list(pending) == [175, None, None, None]


def test_aggregate_snapshots_keep_default_and_ordering_separate():
    from stochelo.bridge import has_typed_literal, snapshot_query_args

    class ScaledInt(int):
        def __int__(self):
            return 2 * super().__int__()

    fallback = Value(10)
    sort = F("points")
    expr = models.Sum("points", default=fallback)
    ordered = models.StringAgg("name", Value(","), order_by=sort.desc())
    _, saved = snapshot_query_args((), {"total": expr, "names": ordered})
    fallback.value = 40
    sort.name = "id"
    assert saved["total"].default.value == 10
    assert saved["names"].order_by.source_expressions[0].expression.name == "points"
    assert not has_typed_literal(expr)
    assert has_typed_literal(models.Sum(Value(ScaledInt(2))))
    assert has_typed_literal(models.Count("id", filter=Q(points=Value(ScaledInt(3)))))


def test_function_snapshots_preserve_custom_copy_and_nested_state(monkeypatch):
    import copy

    from stochelo.bridge import snapshot_query_args

    class CustomUpper(Upper):
        def copy(self):
            clone = super().copy()
            clone.copied = True
            return clone

    calls = []
    original = copy.copy

    def record(obj):
        if isinstance(obj, models.Func):
            calls.append(type(obj))
        return original(obj)

    expr = Concat(Upper("name"), Value("/"), CustomUpper("nick"))
    expr.convert_value = lambda *args: None
    with monkeypatch.context() as patch:
        patch.setattr(copy, "copy", record)
        _, saved = snapshot_query_args((), {"label": expr})
    assert calls == [CustomUpper]
    assert "convert_value" not in vars(saved["label"])
    pair = saved["label"].get_source_expressions()[0]
    upper, nested = pair.get_source_expressions()
    assert nested.get_source_expressions()[1].copied
    expr.get_source_expressions()[0].get_source_expressions()[0].extra["function"] = "LOWER"
    assert upper.extra == {}


def test_function_replay_ignores_later_changes_to_sources():
    field = F("name")
    upper = Upper(field)
    label = Concat(upper, Value("!"))

    with stochelo.patch_django():
        query = S6Member.objects.annotate(label=label).order_by("id").values_list("label", flat=True)
        pending = query.all()
        field.name = "nick"
        upper.source_expressions.clear()
        label.source_expressions.clear()
        stochelo.reset_telemetry()
        assert list(query) == ["ADA!", "BOB!", "CY!", "DI!"]
        assert stochelo.get_telemetry().native_executions == 1

    assert list(pending) == ["ADA!", "BOB!", "CY!", "DI!"]


def test_string_and_null_functions_lower_upper_length_nullif_concat():
    def run():
        rows = list(
            S6Member.objects.annotate(
                lo=Lower("name"),
                up=Upper("nick"),
                nlen=Length("name"),
                klen=Length("nick"),
                nz_pts=NullIf("points", Value(0)),
                same_nick=NullIf("nick", Lower("name")),
                full=Concat(Upper("name"), Value(":"), F("nick"), Value("/"), F("tier")),
            )
            .order_by("id")
            .values("name", "lo", "up", "nlen", "klen", "nz_pts", "same_nick", "full")
        )
        # Concat is proven non-null: exclude(full=...) runs natively without NULL drop
        excl_concat = list(
            S6Member.objects.annotate(full=Concat("name", Value("-"), "nick"))
            .exclude(full="Bob-")
            .order_by("id")
            .values_list("name", flat=True)
        )
        # Ordering directly by Lower("name") and Length("name").desc()
        ord_expr = list(
            S6Member.objects.order_by(Length("name").desc(), Lower("name")).values_list("name", flat=True)
        )
        # Filter on Length and Lower annotations
        filt_fn = list(
            S6Member.objects.annotate(nlen=Length("name"), lo=Lower("name"))
            .filter(nlen=3, lo="ada")
            .values_list("name", flat=True)
        )
        return rows, excl_concat, ord_expr, filt_fn

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0][0]["lo"] == "ada"
    assert native[0][0]["up"] == "ACE"
    assert native[0][1]["up"] is None
    assert native[0][1]["klen"] is None
    assert native[0][1]["full"] == "BOB:/silver"
    assert native[0][2]["same_nick"] is None  # NullIf("cy", Lower("Cy")) -> NULL
    assert native[0][3]["nz_pts"] is None  # NullIf(0, 0) -> NULL
    assert native[1] == ["Ada", "Cy", "Di"]
    assert native[3] == ["Ada"]
    assert snap.native_executions == 4
    assert snap.fallback_executions == 0


@pytest.mark.parametrize("field", [CharField, models.TextField])
def test_text_output_field_keeps_database_values(field):
    from django.db.models.expressions import RawSQL

    def read():
        value = RawSQL("points", [], output_field=field())
        label = Case(When(active=True, then=value), default=Value("other"), output_field=field())
        return list(
            S6Member.objects.annotate(
                label=label,
                wrapped=ExpressionWrapper(label, output_field=field()),
                fallback=Coalesce(value, Value("missing"), output_field=field()),
            )
            .order_by("id")
            .values_list("label", "wrapped", "fallback")
        )

    expected = read()
    assert expected == [(100, 100, 100), (50, 50, 50), ("other", "other", "missing"), (0, 0, 0)]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert read() == expected
        assert stochelo.get_telemetry().native_executions == 1


def test_already_typed_annotations_skip_python_coercion(monkeypatch):
    from stochelo import bridge

    def read():
        return list(
            S6Member.objects.annotate(
                name_len=Length("name"),
                score=NullIf("points", Value(0)),
                weighted=F("points") * 1.5,
            )
            .order_by("id")
            .values_list("name_len", "score", "weighted")
        )

    expected = read()
    calls = []
    original = bridge.coerce_output_value

    def record(value, kind, *args, **kwargs):
        calls.append(kind)
        return original(value, kind, *args, **kwargs)

    monkeypatch.setattr(bridge, "coerce_output_value", record)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        actual = read()
        assert stochelo.get_telemetry().native_executions == 1

    assert actual == expected
    assert [tuple(map(type, row)) for row in actual] == [tuple(map(type, row)) for row in expected]
    assert calls == []


def test_row_coercions_check_every_row_and_preserve_custom_conversion():
    from stochelo.bridge import apply_row_coercions

    class Adjusted(int):
        def __int__(self):
            return 12

    columns = [(0, "sum_int"), (1, "avg_float"), (2, "bool"), (3, "count")]
    rows = [(2, 3.5, False, 1), (None, None, None, 0)]
    assert apply_row_coercions(rows, columns, True) is rows
    for row in [(True, 2.5, True, 1), (1, 2, True, 1), (1, 2.0, 0, 1), (1, 2.0, False, None)]:
        actual = apply_row_coercions([*rows, row], columns, True)
        assert tuple(map(type, actual[-1])) == (int, float, bool, int)
    assert apply_row_coercions([(1,), (Adjusted(7),)], [(0, "int")], True) == [(1,), (12,)]
    with pytest.raises(ValueError):
        apply_row_coercions([(1,), ("wrong",)], [(0, "int")], True)
    with pytest.raises(IndexError):
        apply_row_coercions([(1,), ()], [(0, "int")], True)


def test_expression_wrapper_output_field_coercions():
    def run():
        vals = list(
            S6Member.objects.annotate(
                f_pts=ExpressionWrapper(F("points") + 1, output_field=FloatField()),
                i_half=ExpressionWrapper(F("points") * 1.5, output_field=IntegerField()),
                c_mix=Coalesce("points", Value(1.5), output_field=FloatField()),
            )
            .order_by("id")
            .values_list("f_pts", "i_half", "c_mix")
        )
        return vals

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == (101.0, 150, 100.0)
    assert type(native[0][0]) is float
    assert type(native[0][1]) is int
    assert type(native[0][2]) is float
    assert native[2] == (None, None, 1.5)
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0


def test_correlated_subquery_outerref_and_self_correlation():
    def run():
        top_title = Subquery(
            S6Entry.objects.filter(member_id=OuterRef("pk"), published=True)
            .order_by("-score", "id")
            .values("title")[:1]
        )
        top_score = Subquery(
            S6Entry.objects.filter(member=OuterRef("pk"), score__isnull=False)
            .order_by("-score")
            .values("score")[:1]
        )
        annotated = list(
            S6Member.objects.annotate(top_title=top_title, top_score=top_score)
            .order_by("id")
            .values_list("name", "top_title", "top_score")
        )
        # Self-correlated subquery on S6Member (tests u0 alias disambiguation!)
        higher_peer = Subquery(
            S6Member.objects.filter(tier=OuterRef("tier"), points__gt=OuterRef("points"))
            .order_by("points")
            .values("name")[:1]
        )
        self_corr = list(
            S6Member.objects.annotate(better=higher_peer)
            .order_by("id")
            .values_list("name", "better")
        )
        # Filter comparing column to correlated scalar subquery
        filter_subq = list(
            S6Member.objects.filter(
                points__gte=Subquery(
                    S6Entry.objects.filter(member_id=OuterRef("pk"))
                    .order_by("-score")
                    .values("score")[:1]
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        # Subquery over empty queryset -> NULL
        empty_subq = list(
            S6Member.objects.annotate(
                nothing=Subquery(S6Entry.objects.none().values("title")[:1])
            )
            .order_by("id")
            .values_list("nothing", flat=True)
        )
        return annotated, self_corr, filter_subq, empty_subq

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == [
        ("Ada", "Second", 95),
        ("Bob", "Live", 40),
        ("Cy", None, None),
        ("Di", "Zero", 0),
    ]
    assert native[1] == [("Ada", None), ("Bob", None), ("Cy", None), ("Di", "Ada")]
    assert native[2] == ["Ada", "Bob", "Di"]
    assert native[3] == [None, None, None, None]
    assert snap.native_executions == 4
    assert snap.fallback_executions == 0


def test_exists_and_negated_exists_in_filter_exclude_q_case_and_annotate():
    def run():
        pub_entry = S6Entry.objects.filter(member_id=OuterRef("pk"), published=True)
        hi_entry = S6Entry.objects.filter(member_id=OuterRef("pk"), score__gte=50)

        with_pub = list(S6Member.objects.filter(Exists(pub_entry)).order_by("id").values_list("name", flat=True))
        without_pub = list(S6Member.objects.filter(~Exists(pub_entry)).order_by("id").values_list("name", flat=True))
        excl_pub = list(S6Member.objects.exclude(Exists(pub_entry)).order_by("id").values_list("name", flat=True))
        q_combo = list(
            S6Member.objects.filter(Q(Exists(hi_entry)) | Q(active=False))
            .order_by("id")
            .values_list("name", flat=True)
        )
        ann_exists = list(
            S6Member.objects.annotate(has_pub=Exists(pub_entry), no_hi=~Exists(hi_entry))
            .order_by("id")
            .values_list("name", "has_pub", "no_hi")
        )
        case_exists = list(
            S6Member.objects.annotate(
                status=Case(
                    When(Exists(hi_entry), then=Value("star")),
                    When(Exists(pub_entry), then=Value("active")),
                    default=Value("quiet"),
                )
            )
            .order_by("id")
            .values_list("name", "status")
        )
        return with_pub, without_pub, excl_pub, q_combo, ann_exists, case_exists

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == ["Ada", "Bob", "Di"]
    assert native[1] == ["Cy"]
    assert native[2] == ["Cy"]
    assert native[3] == ["Ada", "Cy"]
    assert native[4] == [
        ("Ada", True, False),
        ("Bob", True, True),
        ("Cy", False, True),
        ("Di", True, True),
    ]
    assert all(type(r[1]) is bool and type(r[2]) is bool for r in native[4])
    assert native[5] == [("Ada", "star"), ("Bob", "active"), ("Cy", "quiet"), ("Di", "active")]
    assert snap.native_executions == 6
    assert snap.fallback_executions == 0


def test_empty_subquery_short_circuit_zero_sql():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            r1 = list(S6Member.objects.filter(Exists(S6Entry.objects.none())))
            r2 = S6Member.objects.filter(id__in=S6Entry.objects.none().values("member_id")).count()
            r3 = S6Member.objects.filter(Exists(S6Entry.objects.filter(id__in=[]))).exists()
        assert len(ctx) == 0
        assert r1 == []
        assert r2 == 0
        assert r3 is False
        snap = stochelo.get_telemetry()
        assert snap.native_empty_short_circuits == 3
        assert snap.fallback_executions == 0

        # Negated empty Exists / empty IN subquery matches every row
        all_names = list(S6Member.objects.filter(~Exists(S6Entry.objects.none())).order_by("id").values_list("name", flat=True))
        assert all_names == ["Ada", "Bob", "Cy", "Di"]
        all_names2 = list(S6Member.objects.exclude(id__in=S6Member.objects.none()).order_by("id").values_list("name", flat=True))
        assert all_names2 == ["Ada", "Bob", "Cy", "Di"]


def test_in_subquery_positive_and_not_in_nullability_safety():
    def run_native_cases():
        # Positive IN (SELECT non-nullable) & IN (SELECT nullable) & IN (Model QuerySet)
        r1 = list(
            S6Member.objects.filter(id__in=S6Entry.objects.filter(published=True).values("member_id"))
            .order_by("id")
            .values_list("name", flat=True)
        )
        r2 = list(
            S6Member.objects.filter(id__in=Subquery(S6Entry.objects.filter(score__gte=80).values("member_id")))
            .order_by("id")
            .values_list("name", flat=True)
        )
        r3 = list(
            S6Entry.objects.filter(member__in=S6Member.objects.filter(tier="gold"))
            .order_by("id")
            .values_list("title", flat=True)
        )
        # Negated NOT IN over NON-NULLABLE column (PK) runs natively (Lean Theorem 11!)
        r4 = list(
            S6Entry.objects.exclude(member__in=S6Member.objects.filter(tier="gold"))
            .order_by("id")
            .values_list("title", flat=True)
        )
        return r1, r2, r3, r4

    stock = run_native_cases()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_native_cases()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == ["Ada", "Bob", "Di"]
    assert native[1] == ["Ada"]
    assert native[2] == ["First", "Second", "Zero"]
    # Orphan has member_id=NULL -> included in Django exclude(member__in=...) via IS NOT NULL guard!
    assert native[3] == ["Draft", "Live", "Orphan"]
    assert snap.native_executions == 4
    assert snap.fallback_executions == 0

    # Negated NOT IN over NULLABLE subquery column (`member_id` has an Orphan NULL row!):
    # Runs natively with exact Django 3VL SQL semantics (returns empty list when NULL present).
    stock_excl_nullable = list(
        S6Member.objects.exclude(id__in=S6Entry.objects.values("member_id"))
        .order_by("id")
        .values_list("name", flat=True)
    )
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_excl_nullable = list(
            S6Member.objects.exclude(id__in=S6Entry.objects.values("member_id"))
            .order_by("id")
            .values_list("name", flat=True)
        )
        snap_nat = stochelo.get_telemetry()
    assert nat_excl_nullable == stock_excl_nullable
    assert snap_nat.native_executions == 1
    assert snap_nat.fallback_executions == 0


def test_update_with_case_when_and_functions():
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                updated = S6Member.objects.update(
                    points=Case(
                        When(points__gte=80, then=F("points") + 10),
                        When(points__isnull=True, then=Value(1)),
                        default=F("points"),
                    ),
                    name=Upper("name"),
                )
                assert updated == 4
                vals = list(S6Member.objects.order_by("id").values_list("name", "points"))
                assert vals == [("ADA", 110), ("BOB", 50), ("CY", 1), ("DI", 0)]
                snap = stochelo.get_telemetry()
                assert snap.native_executions == 2
                assert snap.fallback_executions == 0
                raise RuntimeError("rollback_s6_update")
        except RuntimeError:
            pass


@pytest.mark.parametrize("base", [Subquery, Exists])
def test_equal_custom_subqueries_survive_uninstall(base):
    class Custom(base):
        def __hash__(self):
            return 1

        def __eq__(self, other):
            return isinstance(other, Custom)

    with stochelo.patch_django():
        first = Custom(S6Entry.objects.filter(title="missing").values("title")[:1])
        second = Custom(S6Entry.objects.filter(title="First").values("title")[:1])

    row = S6Member.objects.annotate(a=first, b=second).values_list("a", "b").first()
    assert row == ((False, True) if base is Exists else (None, "First"))


@pytest.mark.parametrize("base", [Subquery, Exists])
def test_unhashable_custom_subquery_can_be_constructed(base):
    class Custom(base):
        __hash__ = None

    with stochelo.patch_django():
        expr = Custom(S6Entry.objects.filter(title="First").values("title")[:1])
    assert expr.query.subquery


def test_lazy_subquery_lifecycle_errors_and_opt_in_manager():
    with stochelo.patch_django():
        # Lazy Subquery does NOT materialize sql.Query on construction
        inner = S6Entry.objects.filter(member_id=OuterRef("pk")).values("title")[:1]
        sq = Subquery(inner)
        assert "query" not in sq.__dict__
        assert inner._query is None

        # Copy stays lazy
        sq_copy = sq.copy()
        assert "query" not in sq_copy.__dict__

        # Direct evaluation of OuterRef queryset falls back so Django raises ValueError
        with pytest.raises(ValueError, match="outer query"):
            list(S6Entry.objects.filter(member_id=OuterRef("pk")))

        # Mixed-type Case without output_field falls back so Django raises FieldError
        with pytest.raises(FieldError):
            list(S6Member.objects.annotate(bad=Case(When(active=True, then=Value(1)), default=Value("x"))))

        # Pickling a lazy Subquery materializes cleanly
        sq_pickled = pickle.loads(pickle.dumps(Subquery(S6Entry.objects.filter(published=True).values("title")[:1])))
        assert sq_pickled.query.subquery is True

        # Live lazy Subquery survives uninstall() cleanly
        surviving = Exists(S6Entry.objects.filter(member_id=OuterRef("pk")))
        assert "query" not in surviving.__dict__

    # After uninstall, surviving Subquery has materialized .query and works in stock Django
    assert "query" in surviving.__dict__
    assert list(S6Member.objects.filter(surviving).order_by("id").values_list("name", flat=True)) == [
        "Ada",
        "Bob",
        "Di",
    ]

    # Opt-in StocheloManager works without global patch_django()
    stochelo.reset_telemetry()
    res = list(
        S6Member.stochelo_objects.annotate(
            tag=Concat(Upper("name"), Value("-"), Case(When(active=True, then=Value("on")), default=Value("off")))
        )
        .order_by("id")
        .values_list("tag", flat=True)
    )
    assert res == ["ADA-on", "BOB-on", "CY-off", "DI-on"]
    assert stochelo.get_telemetry().native_executions == 1
    assert stochelo.get_telemetry().fallback_executions == 0
