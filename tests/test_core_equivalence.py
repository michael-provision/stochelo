import datetime
from decimal import Decimal
import uuid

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

from django.core.exceptions import FieldError
from django.db import connection, models, transaction
from django.db.models import Count, F, Q
from django.db.models.signals import post_init
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo


class Publisher(models.Model):
    name = models.CharField(max_length=100)

    class Meta:
        app_label = "contenttypes"


class Article(models.Model):
    title = models.CharField(max_length=100)
    tag = models.CharField(max_length=100, null=True)
    score = models.IntegerField(null=True)
    rating = models.FloatField(null=True)
    published = models.BooleanField(default=True)
    flag = models.BooleanField(null=True)
    publisher = models.ForeignKey(Publisher, on_delete=models.CASCADE, null=True)
    published_on = models.DateField(null=True)
    price = models.DecimalField(max_digits=8, decimal_places=2, null=True)
    external_id = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class CustomInitModel(models.Model):
    label = models.CharField(max_length=50)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.custom_initialized = True

    class Meta:
        app_label = "contenttypes"


class OptInArticle(models.Model):
    title = models.CharField(max_length=100)
    score = models.IntegerField(null=True)
    objects = stochelo.StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_tables():
    with connection.schema_editor() as editor:
        for model in (Publisher, Article, CustomInitModel, OptInArticle):
            editor.create_model(model)

    p1 = Publisher.objects.create(name="AlphaPress")
    p2 = Publisher.objects.create(name="BetaBooks")

    Article.objects.bulk_create(
        [
            Article(
                title="Rust ORM",
                tag="rust",
                score=10,
                rating=4.5,
                published=True,
                flag=True,
                publisher=p1,
                published_on=datetime.date(2026, 1, 10),
                price=Decimal("19.99"),
                external_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            ),
            Article(
                title="Lean Proofs",
                tag=None,
                score=20,
                rating=5.0,
                published=False,
                flag=None,
                publisher=None,
                published_on=None,
                price=None,
                external_id=None,
            ),
            Article(
                title="Django 100%_raw\\path",
                tag="django",
                score=None,
                rating=None,
                published=True,
                flag=False,
                publisher=p2,
                published_on=datetime.date(2026, 6, 15),
                price=Decimal("0.50"),
                external_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
            ),
            Article(
                title="SQLite edge",
                tag="rust",
                score=30,
                rating=3.25,
                published=True,
                flag=True,
                publisher=p1,
                published_on=datetime.date(2026, 12, 1),
                price=Decimal("42.00"),
                external_id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
            ),
            Article(
                title="ZERO score",
                tag="misc",
                score=0,
                rating=0.0,
                published=False,
                flag=False,
                publisher=p2,
                published_on=datetime.date(2025, 5, 5),
                price=Decimal("10.00"),
                external_id=uuid.UUID("44444444-4444-4444-4444-444444444444"),
            ),
        ]
    )
    OptInArticle.objects.bulk_create(
        [
            OptInArticle(title="one", score=1),
            OptInArticle(title="two", score=None),
            OptInArticle(title="three", score=3),
        ]
    )
    CustomInitModel.objects.create(label="custom")


def _snapshot(obj: Article) -> tuple:
    return (
        obj.id,
        obj.title,
        obj.tag,
        obj.score,
        obj.rating,
        obj.published,
        type(obj.published),
        obj.flag,
        type(obj.flag),
        obj.publisher_id,
        obj.published_on,
        obj.price,
        obj.external_id,
        obj._state.adding,
        obj._state.db,
    )


def _assert_same_queryset(build_qs, *, expect_native: bool = True):
    assert not stochelo.is_installed()
    stock = [_snapshot(x) for x in build_qs()]
    stock_count = build_qs().count()
    stock_exists = build_qs().exists()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_objs = list(build_qs())
        native_count = build_qs().count()
        native_exists = build_qs().exists()
        snap = stochelo.get_telemetry()

    assert [_snapshot(x) for x in native_objs] == stock
    assert native_count == stock_count
    assert native_exists == stock_exists
    if expect_native:
        assert snap.native_executions == 3, snap
        assert snap.fallback_executions == 0, snap
    else:
        assert snap.fallback_executions >= 1, snap


@pytest.mark.parametrize(
    "build_qs",
    [
        lambda: Article.objects.all(),
        lambda: Article.objects.none(),
        lambda: Article.objects.filter(tag="rust"),
        lambda: Article.objects.filter(tag=None),
        lambda: Article.objects.exclude(tag="rust"),
        lambda: Article.objects.exclude(tag=None),
        lambda: Article.objects.filter(~Q(tag="rust")),
        lambda: Article.objects.filter(~~Q(tag="rust")),
        lambda: Article.objects.exclude(tag="rust", score=10),
        lambda: Article.objects.exclude(Q(tag="rust") | Q(score=20)),
        lambda: Article.objects.filter(Q(tag="rust") | Q(score__gte=20)),
        lambda: Article.objects.filter(Q(tag="rust") & ~Q(score=10)),
        lambda: Article.objects.filter(Q()),
        lambda: Article.objects.filter(~Q()),
        lambda: Article.objects.exclude(Q()),
        lambda: Article.objects.filter(Q(tag="rust") | Q()),
        lambda: Article.objects.filter(score__gt=10),
        lambda: Article.objects.filter(score__gte=10),
        lambda: Article.objects.filter(score__lt=20),
        lambda: Article.objects.filter(score__lte=20),
        lambda: Article.objects.filter(score__range=(10, 30)),
        lambda: Article.objects.filter(tag__in=["rust", "django"]),
        lambda: Article.objects.filter(tag__in=["rust", None]),
        lambda: Article.objects.filter(tag__in=[None]),
        lambda: Article.objects.filter(tag__in=[]),
        lambda: Article.objects.exclude(tag__in=[]),
        lambda: Article.objects.filter(tag__isnull=True),
        lambda: Article.objects.filter(tag__isnull=False),
        lambda: Article.objects.exclude(tag__isnull=True),
        lambda: Article.objects.filter(title__iexact="rust orm"),
        lambda: Article.objects.filter(title__contains="100%_raw\\"),
        lambda: Article.objects.filter(title__icontains="zero"),
        lambda: Article.objects.filter(title__startswith="Django 100%"),
        lambda: Article.objects.filter(title__istartswith="django"),
        lambda: Article.objects.filter(title__endswith="raw\\path"),
        lambda: Article.objects.filter(title__iendswith="EDGE"),
        lambda: Article.objects.filter(published=True, flag=True),
        lambda: Article.objects.filter(rating__gte=3.25),
        lambda: Article.objects.order_by("-score", "title"),
        lambda: Article.objects.order_by("-score", "title").reverse(),
        lambda: Article.objects.order_by()[1:4],
        lambda: Article.objects.order_by("id")[1:4][1:3],
        lambda: Article.objects.order_by("id")[1:4][5:10],
        lambda: Article.objects.order_by("id")[2:],
        lambda: Article.objects.distinct(),
        lambda: Article.objects.filter(pk__in=[1, 3]),
        lambda: Article.objects.filter(publisher_id=1),
    ],
)
def test_core_queryset_parity(build_qs):
    _assert_same_queryset(build_qs, expect_native=True)


def test_fk_object_filter_and_values():
    pub = Publisher.objects.get(name="AlphaPress")
    _assert_same_queryset(lambda: Article.objects.filter(publisher=pub), expect_native=True)
    _assert_same_queryset(lambda: Article.objects.exclude(publisher=pub), expect_native=True)

    stock_vals = list(Article.objects.filter(published=True).values("title", "publisher", "published"))
    stock_vl = list(Article.objects.order_by("id").values_list("title", "flag"))
    stock_flat = list(Article.objects.order_by("id").values_list("published", flat=True))

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_vals = list(Article.objects.filter(published=True).values("title", "publisher", "published"))
        nat_vl = list(Article.objects.order_by("id").values_list("title", "flag"))
        nat_flat = list(Article.objects.order_by("id").values_list("published", flat=True))
        snap = stochelo.get_telemetry()

    assert nat_vals == stock_vals
    assert nat_vl == stock_vl
    assert nat_flat == stock_flat
    assert all(type(b) is bool for b in nat_flat)
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


def test_get_first_last_indexing_and_errors():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        one = Article.objects.get(title="Rust ORM")
        assert one.title == "Rust ORM"
        assert Article.objects.order_by("id").first().title == "Rust ORM"
        assert Article.objects.order_by("id").last().title == "ZERO score"
        assert Article.objects.order_by("id")[2].title == "Django 100%_raw\\path"
        assert [a.id for a in Article.objects.order_by("id")[::2]] == [1, 3, 5]
        assert stochelo.get_telemetry().native_executions >= 5
        assert stochelo.get_telemetry().fallback_executions == 0

        with pytest.raises(Article.DoesNotExist):
            Article.objects.get(title="nope")
        with pytest.raises(Article.MultipleObjectsReturned, match="it returned 2!"):
            Article.objects.get(tag="rust")
        with pytest.raises(ValueError, match="Negative indexing is not supported"):
            _ = Article.objects.all()[-1]
        with pytest.raises(TypeError, match="Cannot filter a query once a slice has been taken"):
            Article.objects.all()[:2].filter(tag="rust")
        with pytest.raises(TypeError, match="Cannot reorder a query once a slice has been taken"):
            Article.objects.all()[:2].order_by("id")
        with pytest.raises(FieldError):
            list(Article.objects.filter(nonexistent_column=1))


def test_empty_result_set_executes_zero_queries():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            assert list(Article.objects.filter(tag__in=[])) == []
            assert Article.objects.filter(tag__in=[]).count() == 0
            assert Article.objects.filter(tag__in=[]).exists() is False
            assert list(Article.objects.none()) == []
            assert list(Article.objects.all()[3:1]) == []
        assert len(ctx) == 0
        snap = stochelo.get_telemetry()
        assert snap.native_empty_short_circuits == 5
        assert snap.fallback_executions == 0


def test_transaction_atomic_visibility_between_django_and_native():
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                created = Article.objects.create(title="Transient", tag="tx", score=99, published=True)
                found = Article.objects.get(pk=created.pk)
                assert found.title == "Transient"
                assert Article.objects.filter(tag="tx").count() == 1
                raise RuntimeError("trigger rollback")
        except RuntimeError:
            pass
        assert Article.objects.filter(tag="tx").exists() is False


def test_sound_fallbacks_preserve_exact_django_behavior():
    # Single-hop FK join and F() arithmetic filter are native;
    # Model-level aggregate annotations, custom __init__, signals, direct .query fall back
    _assert_same_queryset(
        lambda: Article.objects.filter(publisher__name="AlphaPress"),
        expect_native=True,
    )
    _assert_same_queryset(
        lambda: Article.objects.filter(score=F("id") * 10),
        expect_native=True,
    )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        annotated = list(Article.objects.annotate(c=Count("id")).order_by("id"))
        assert len(annotated) == 5
        assert annotated[0].c == 1

        custom = list(CustomInitModel.objects.all())
        assert len(custom) == 1 and custom[0].custom_initialized is True

        seen = []

        def on_post_init(sender, instance, **kwargs):
            seen.append(instance.id)

        post_init.connect(on_post_init, sender=Article)
        try:
            _ = list(Article.objects.filter(tag="rust"))
            assert len(seen) == 2
        finally:
            post_init.disconnect(on_post_init, sender=Article)

        qs = Article.objects.filter(tag="rust")
        sql_text = str(qs.query)
        assert "WHERE" in sql_text
        assert len(list(qs)) == 2

        qs_mut = Article.objects.filter(tag="rust")
        qs_mut.query.add_extra(
            select={"extra_flag": "1"},
            select_params=None,
            where=None,
            params=None,
            tables=None,
            order_by=None,
        )
        mut_rows = list(qs_mut)
        assert len(mut_rows) == 2 and all(r.extra_flag == 1 for r in mut_rows)

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 4
        assert snap.fallback_executions == 1
        assert "has_custom_init_or_signals" not in snap.fallback_reasons
        assert "direct_query_access" in snap.fallback_reasons


def test_per_model_strangler_manager_opt_in():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()
    items = list(OptInArticle.objects.exclude(score=1))
    assert [x.title for x in items] == ["two", "three"]
    assert OptInArticle.objects.filter(score__isnull=True).count() == 1
    snap = stochelo.get_telemetry()
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


def test_hydration_rejects_short_database_rows():
    from collections import namedtuple
    from django.db.models.base import ModelState

    native = stochelo._native
    keys = ("id", "published")
    model = Article, ModelState, "default", keys
    rows = [(1, True), (2,)]
    mask = [False, True]
    row_type = namedtuple("Row", keys)
    with pytest.raises(IndexError):
        native.hydrate_models(*model, mask, rows)
    with pytest.raises(IndexError):
        native.hydrate_single_model(*model, rows[-1], None)
    with pytest.raises(IndexError):
        native.hydrate_values(keys, mask, rows)
    with pytest.raises(IndexError):
        native.hydrate_values_list(mask, True, [()])
    for flags in (mask, [False, False]):
        with pytest.raises(IndexError):
            native.hydrate_values_list(flags, False, rows)
        with pytest.raises(IndexError):
            native.hydrate_named_values_list(row_type, flags, rows)
    with pytest.raises(IndexError):
        native.hydrate_in_bulk(*model, mask, 0, rows)
    with pytest.raises(IndexError):
        native.hydrate_and_group_by_key(*model, mask, 2, None, None, rows[:1])
    relation = ("publisher", Publisher, ("id", "name"), [False, False], 2, 2, None)
    with pytest.raises(IndexError):
        native.hydrate_models_with_relations(*model, mask, [relation], [(1, True, 3)])
    item = Article()
    with pytest.raises(IndexError):
        native.finalize_bulk_insert_objs([item], "id", "default", [()])
    assert item.pk is None and item._state.adding


@pytest.mark.parametrize("flat", [True, False])
def test_values_list_hydration_owns_values_and_releases_partial_results(flat):
    import gc
    from weakref import ref

    class Value:
        pass

    class InvalidBoolean:
        def __eq__(self, other):
            raise ValueError("bad boolean")

    def hydrate(rows, mask):
        return stochelo._native.hydrate_values_list(mask, flat, rows)

    assert hydrate([], [False]) == []
    value = Value()
    live = ref(value)
    rows = [(value, 1), (value, 2)]
    result = hydrate(rows, [False])
    del value, rows
    assert live() is not None
    assert result == ([live(), live()] if flat else [(live(),), (live(),)])
    del result
    gc.collect()
    assert live() is None

    value = Value()
    live = ref(value)
    with pytest.raises(ValueError, match="bad boolean"):
        hydrate([(value,), (InvalidBoolean(),), (None,)], [True])
    del value
    gc.collect()
    assert live() is None


def test_hydration_accepts_extra_ordering_columns():
    from collections import namedtuple

    native = stochelo._native
    rows = [(1, 0, "extra")]
    keys = ("id", "published")
    mask = [False, True]
    row_type = namedtuple("Row", keys)
    assert native.hydrate_values(keys, mask, rows) == [{"id": 1, "published": False}]
    assert native.hydrate_values_list(mask, True, rows) == [1]
    assert native.hydrate_values_list(mask, False, rows) == [(1, False)]
    assert native.hydrate_named_values_list(row_type, mask, rows) == [row_type(1, False)]
