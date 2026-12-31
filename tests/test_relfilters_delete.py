import datetime
from decimal import Decimal
import pickle
import uuid

import django
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models, transaction
from django.db.models import Count, Exists, OuterRef, ProtectedError, Q, RestrictedError, Subquery
from django.db.models.signals import post_delete, post_init, pre_delete
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.queryset import StocheloManager


# --- Models for RelatedManager / ManyRelatedManager / Sticky & Deferred Filters ---


class RfdCategory(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdAuthor(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdBook(models.Model):
    author = models.ForeignKey(RfdAuthor, on_delete=models.CASCADE, related_name="books")
    category = models.ForeignKey(
        RfdCategory, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    title = models.CharField(max_length=64)
    rating = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdTag(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdItem(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    category = models.ForeignKey(
        RfdCategory, on_delete=models.SET_NULL, null=True, related_name="items"
    )
    tags = models.ManyToManyField(RfdTag, related_name="items")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdSoftDeleteQuerySet(models.QuerySet):
    def active(self):
        return self.filter(deleted=False)

    def delete(self):
        return self.update(deleted=True)

    def hard_delete(self):
        return super().delete()


class RfdSoftItem(models.Model):
    author = models.ForeignKey(RfdAuthor, on_delete=models.CASCADE, related_name="soft_items")
    name = models.CharField(max_length=64)
    deleted = models.BooleanField(default=False)

    objects = RfdSoftDeleteQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdOptInParent(models.Model):
    name = models.CharField(max_length=64)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdOptInChild(models.Model):
    parent = models.ForeignKey(RfdOptInParent, on_delete=models.CASCADE, related_name="children")
    label = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


# --- Models for Rich-PK Cascades (UUID, Decimal, Date) & Custom Base Managers ---

DEFAULT_UUID_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class RfdUuidTag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdUuidOrg(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)
    tags = models.ManyToManyField(RfdUuidTag, related_name="orgs")

    class Meta:
        app_label = "contenttypes"


class RfdUuidTeam(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(RfdUuidOrg, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class RfdUuidTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    team = models.ForeignKey(RfdUuidTeam, on_delete=models.CASCADE, related_name="tasks")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class RfdUuidSetNullNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(RfdUuidOrg, on_delete=models.SET_NULL, null=True, related_name="notes")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class RfdUuidSetDefaultNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(
        RfdUuidOrg,
        on_delete=models.SET_DEFAULT,
        default=DEFAULT_UUID_ORG_ID,
        db_constraint=False,
        related_name="default_notes",
    )
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class RfdUuidProtectedRoot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdUuidProtectedLeaf(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey(RfdUuidProtectedRoot, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdUuidDiamondTop(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdUuidDiamondLeft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    top = models.ForeignKey(RfdUuidDiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class RfdUuidDiamondRight(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    top = models.ForeignKey(RfdUuidDiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class RfdUuidDiamondBottom(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    left = models.ForeignKey(RfdUuidDiamondLeft, on_delete=models.RESTRICT)
    right = models.ForeignKey(RfdUuidDiamondRight, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class RfdDecParent(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdDecChild(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    parent = models.ForeignKey(RfdDecParent, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class RfdDateParent(models.Model):
    day = models.DateField(primary_key=True)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdDateChild(models.Model):
    day = models.DateField(primary_key=True)
    parent = models.ForeignKey(RfdDateParent, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"


class RfdPlainCustomQuerySet(models.QuerySet):
    def labeled(self, lbl: str):
        return self.filter(label=lbl)


class RfdFilteringManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(visible=True)


class RfdBaseMgrParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdNonFilterBaseChild(models.Model):
    parent = models.ForeignKey(RfdBaseMgrParent, on_delete=models.CASCADE)
    label = models.CharField(max_length=32)
    objects = RfdPlainCustomQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


class RfdFilterBaseParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdFilterBaseChild(models.Model):
    parent = models.ForeignKey(RfdFilterBaseParent, on_delete=models.CASCADE)
    visible = models.BooleanField(default=True)
    objects = RfdFilteringManager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


# --- Models for Joined Delete & Signal Cascade Delete ---


class RfdLeaf(models.Model):
    group = models.CharField(max_length=32)
    val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class RfdSigParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdSigMid(models.Model):
    parent = models.ForeignKey(RfdSigParent, on_delete=models.CASCADE, related_name="mids")
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdSigLeaf(models.Model):
    mid = models.ForeignKey(RfdSigMid, on_delete=models.CASCADE, related_name="leaves")
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdSigNullableParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdSigNullableChild(models.Model):
    parent = models.ForeignKey(
        RfdSigNullableParent, on_delete=models.CASCADE, null=True, related_name="children"
    )
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdDoNothingParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class RfdDoNothingChild(models.Model):
    parent = models.ForeignKey(
        RfdDoNothingParent, on_delete=models.DO_NOTHING, related_name="children"
    )
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


ALL_MODELS = (
    RfdCategory,
    RfdAuthor,
    RfdBook,
    RfdTag,
    RfdItem,
    RfdSoftItem,
    RfdOptInParent,
    RfdOptInChild,
    RfdUuidTag,
    RfdUuidOrg,
    RfdUuidTeam,
    RfdUuidTask,
    RfdUuidSetNullNote,
    RfdUuidSetDefaultNote,
    RfdUuidProtectedRoot,
    RfdUuidProtectedLeaf,
    RfdUuidDiamondTop,
    RfdUuidDiamondLeft,
    RfdUuidDiamondRight,
    RfdUuidDiamondBottom,
    RfdDecParent,
    RfdDecChild,
    RfdDateParent,
    RfdDateChild,
    RfdBaseMgrParent,
    RfdNonFilterBaseChild,
    RfdFilterBaseParent,
    RfdFilterBaseChild,
    RfdLeaf,
    RfdSigParent,
    RfdSigMid,
    RfdSigLeaf,
    RfdSigNullableParent,
    RfdSigNullableChild,
    RfdDoNothingParent,
    RfdDoNothingChild,
)


@pytest.fixture(scope="module", autouse=True)
def create_tables():
    with connection.schema_editor() as se:
        for model in ALL_MODELS:
            se.create_model(model)
    yield
    with connection.schema_editor() as se:
        for model in reversed(ALL_MODELS):
            se.delete_model(model)


def _clear_models(*models_to_clear):
    for m in models_to_clear:
        m.objects.all().delete()


def test_reverse_fk_related_manager_zero_fallbacks_and_known_related_cache():
    _clear_models(RfdBook, RfdAuthor, RfdCategory)
    cat_a = RfdCategory.objects.create(name="Fiction")
    cat_b = RfdCategory.objects.create(name="History")
    a1 = RfdAuthor.objects.create(name="Alice")
    a2 = RfdAuthor.objects.create(name="Bob")
    b1 = RfdBook.objects.create(author=a1, category=cat_a, title="Alpha", rating=5, active=True)
    b2 = RfdBook.objects.create(author=a1, category=cat_b, title="Beta", rating=3, active=False)
    b3 = RfdBook.objects.create(author=a2, category=cat_a, title="Gamma", rating=4, active=True)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # Verify _deferred_filter stays lazy without materializing _query.
        raw_qs = a1.books.get_queryset()
        assert raw_qs._query is None
        assert raw_qs._deferred_filter is not None

        # Fetch all with _known_related_objects cache check (1 SQL query total, no N+1).
        with CaptureQueriesContext(connection) as ctx:
            books = list(a1.books.all())
            assert [b.title for b in books] == ["Alpha", "Beta"]
            assert all(b.author is a1 for b in books)
        assert len(ctx.captured_queries) == 1

        # Chained filters, excludes, reads, aggregates, values, iterator, in_bulk, combinator.
        assert list(a1.books.filter(active=True).values_list("title", flat=True)) == ["Alpha"]
        assert list(a1.books.exclude(active=False).values_list("title", flat=True)) == ["Alpha"]
        assert a1.books.count() == 2
        assert a1.books.exists() is True
        assert a1.books.first().pk == b1.pk
        assert a1.books.last().pk == b2.pk
        assert a1.books.get(title="Beta").pk == b2.pk
        assert a1.books.aggregate(c=Count("id")) == {"c": 2}
        assert [b.title for b in a1.books.iterator()] == ["Alpha", "Beta"]
        bulk_map = a1.books.in_bulk()
        assert set(bulk_map.keys()) == {b1.pk, b2.pk}
        assert bulk_map[b1.pk].author is a1
        assert list(
            a1.books.order_by()
            .values_list("title", flat=True)
            .union(a2.books.order_by().values_list("title", flat=True))
            .order_by("title")
        ) == [
            "Alpha",
            "Beta",
            "Gamma",
        ]
        # Subquery / __in with deferred RelatedManager queryset.
        assert list(
            RfdBook.objects.filter(pk__in=a1.books.values_list("pk", flat=True)).values_list(
                "title", flat=True
            )
        ) == ["Alpha", "Beta"]

        # RelatedManager update() and delete() execute natively.
        assert a1.books.filter(active=False).update(rating=10) == 1
        b2.refresh_from_db()
        assert b2.rating == 10
        del_cnt, del_map = a1.books.filter(title="Beta").delete()
        assert del_cnt == 1
        assert del_map == {RfdBook._meta.label: 1}
        assert a1.books.count() == 1
        assert a2.books.count() == 1
        assert b3.pk is not None

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 15


def test_many_related_manager_sticky_native_and_mv_overlap_parity():
    _clear_models(RfdItem, RfdTag, RfdCategory)
    cat = RfdCategory.objects.create(name="Tools")
    t1 = RfdTag.objects.create(name="t1")
    t2 = RfdTag.objects.create(name="t2")
    t3 = RfdTag.objects.create(name="t3")
    i1 = RfdItem.objects.create(name="i1", active=True, category=cat)
    i2 = RfdItem.objects.create(name="i2", active=False, category=cat)
    i3 = RfdItem.objects.create(name="i3", active=True, category=None)
    i1.tags.add(t1, t2)
    i2.tags.add(t1)
    i3.tags.add(t2, t3)

    # Record stock Django reference results for tricky sticky MV overlaps.
    stock_sticky_t1 = list(t1.items.filter(tags__name="t1").values_list("name", flat=True))
    stock_sticky_t2 = list(t1.items.filter(tags__name="t2").values_list("name", flat=True))
    stock_sticky_excl = list(t1.items.exclude(tags__name="t2").values_list("name", flat=True))
    stock_nonsticky_excl = list(
        t1.items.all().all().exclude(tags__name="t2").values_list("name", flat=True)
    )
    stock_double_sticky = list(
        t1.items.all()
        ._next_is_sticky()
        .filter(active=True)
        .filter(tags__name="t2")
        .values_list("name", flat=True)
    )

    with stochelo.patch_django():
        # 1. Standard M2M operations stay 100% native with 0 fallbacks.
        stochelo.reset_telemetry()
        rel_qs = t1.items.get_queryset()
        assert rel_qs._query is None
        assert rel_qs._deferred_filter is not None
        assert rel_qs._native_filter_is_sticky is True

        assert list(t1.items.all().values_list("name", flat=True)) == ["i1", "i2"]
        assert list(t1.items.filter(active=True).values_list("name", flat=True)) == ["i1"]
        assert list(t1.items.exclude(active=False).values_list("name", flat=True)) == ["i1"]
        assert list(t1.items.filter(category__name="Tools").values_list("name", flat=True)) == [
            "i1",
            "i2",
        ]
        assert t1.items.count() == 2
        assert t1.items.exists() is True
        assert list(i1.tags.all().values_list("name", flat=True)) == ["t1", "t2"]
        assert list(i1.tags.filter(name="t2").values_list("name", flat=True)) == ["t2"]

        # Explicit _next_is_sticky() with no prior multi-valued joins stays 100% native.
        assert list(
            RfdItem.objects.all()
            ._next_is_sticky()
            .filter(active=True)
            .filter(name="i1")
            .values_list("name", flat=True)
        ) == ["i1"]
        assert list(
            RfdItem.objects.all()
            ._next_is_sticky()
            .filter(category__name="Tools")
            .filter(tags__name="t2")
            .values_list("name", flat=True)
        ) == ["i1"]

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 10

        # 2. Sticky MV overlap falls back cleanly and matches stock Django semantics identically.
        assert list(t1.items.filter(tags__name="t1").values_list("name", flat=True)) == stock_sticky_t1
        assert list(t1.items.filter(tags__name="t2").values_list("name", flat=True)) == stock_sticky_t2
        assert stock_sticky_t2 == []
        assert (
            list(t1.items.exclude(tags__name="t2").values_list("name", flat=True))
            == stock_sticky_excl
        )
        assert stock_sticky_excl == ["i1", "i2"]
        assert (
            list(t1.items.all().all().exclude(tags__name="t2").values_list("name", flat=True))
            == stock_nonsticky_excl
        )
        assert stock_nonsticky_excl == ["i2"]
        assert (
            list(
                t1.items.all()
                ._next_is_sticky()
                .filter(active=True)
                .filter(tags__name="t2")
                .values_list("name", flat=True)
            )
            == stock_double_sticky
        )
        assert stock_double_sticky == []


def test_defer_next_filter_filter_or_exclude_and_pickle_parity():
    _clear_models(RfdLeaf)
    l1 = RfdLeaf.objects.create(group="a", val=10)
    l2 = RfdLeaf.objects.create(group="b", val=20)

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        qs = RfdLeaf.objects.all()
        qs._defer_next_filter = True
        qs_def = qs.filter(group="a")
        assert qs._defer_next_filter is False
        assert qs_def._query is None
        assert qs_def._deferred_filter == (False, (), {"group": "a"})
        assert list(qs_def.values_list("id", flat=True)) == [l1.pk]

        # Direct _filter_or_exclude and _filter_or_exclude_inplace stay native.
        qs2 = RfdLeaf.objects.all()._filter_or_exclude(False, (), {"val__gte": 10})
        qs2._filter_or_exclude_inplace(True, (), {"group": "a"})
        assert qs2._query is None
        assert list(qs2.values_list("id", flat=True)) == [l2.pk]

        # Prohibited kwargs and sliced filter raise exact Django TypeErrors.
        with pytest.raises(TypeError, match="The following kwargs are invalid"):
            RfdLeaf.objects.filter(**{"_connector": "OR"})
        with pytest.raises(TypeError, match="Cannot filter a query once a slice has been taken."):
            RfdLeaf.objects.all()[:1].filter(group="a")

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == 2

        # Pickling a queryset with a pending _deferred_filter works cleanly.
        qs_p = RfdLeaf.objects.all()
        qs_p._defer_next_filter = True
        qs_p = qs_p.filter(group="b")
        unpickled = pickle.loads(pickle.dumps(qs_p))
        assert [x.pk for x in unpickled] == [l2.pk]


def test_custom_queryset_soft_delete_internal_update_raw_delete_and_optin_manager():
    _clear_models(RfdSoftItem, RfdAuthor, RfdOptInChild, RfdOptInParent)
    a1 = RfdAuthor.objects.create(name="Author1")
    s1 = RfdSoftItem.objects.create(author=a1, name="s1")
    s2 = RfdSoftItem.objects.create(author=a1, name="s2")

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        # Soft-delete override calling self.update(...) on RelatedManager stays native.
        updated = a1.soft_items.filter(name="s1").delete()
        assert updated == 1
        assert list(a1.soft_items.active().values_list("name", flat=True)) == ["s2"]

        # Direct QuerySet._update() with returning_fields=None and returning_fields=[].
        name_field = RfdSoftItem._meta.get_field("name")
        rc_int = RfdSoftItem.objects.filter(pk=s2.pk)._update([(name_field, None, "s2_upd")])
        assert rc_int == 1
        rc_rows = RfdSoftItem.objects.filter(pk=s2.pk)._update(
            [(name_field, None, "s2_upd2")], returning_fields=[]
        )
        assert rc_rows == [()]
        s2.refresh_from_db()
        assert s2.name == "s2_upd2"

        # Direct QuerySet._raw_delete() (both plain and joined).
        assert RfdSoftItem.objects.filter(pk=s1.pk)._raw_delete("default") == 1
        assert RfdSoftItem.objects.filter(author__name="Author1")._raw_delete("default") == 1
        assert RfdSoftItem.objects.count() == 0

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 6

    # Opt-in StocheloManager without global stochelo.install().
    assert not stochelo.is_installed()
    p = RfdOptInParent.objects.create(name="opt_p")
    c1 = RfdOptInChild.objects.create(parent=p, label="c1", score=5)
    c2 = RfdOptInChild.objects.create(parent=p, label="c2", score=10)
    stochelo.reset_telemetry()
    assert list(p.children.filter(score__gte=5).values_list("label", flat=True)) == ["c1", "c2"]
    score_f = RfdOptInChild._meta.get_field("score")
    assert RfdOptInChild.objects.filter(pk=c1.pk)._update([(score_f, None, 99)]) == 1
    assert RfdOptInChild.objects.filter(parent__name="opt_p", pk=c2.pk)._raw_delete("default") == 1
    assert RfdOptInChild.objects.filter(pk=c1.pk).get().score == 99
    snap_opt = stochelo.get_telemetry()
    assert snap_opt.fallback_executions == 0
    assert snap_opt.native_executions == 4


def test_joined_delete_single_query_dedup_and_cascade():
    _clear_models(RfdBook, RfdAuthor, RfdCategory)
    cat = RfdCategory.objects.create(name="SciFi")
    a1 = RfdAuthor.objects.create(name="Alice")
    a2 = RfdAuthor.objects.create(name="Bob")
    RfdBook.objects.create(author=a1, category=cat, title="B1", rating=5)
    RfdBook.objects.create(author=a1, category=cat, title="B2", rating=5)
    b3 = RfdBook.objects.create(author=a2, category=cat, title="B3", rating=2)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # 1. Joined fast-delete on leaf table executes in 1 SQL query.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx:
                cnt, per_model = (
                    RfdBook.objects.filter(author__name="Alice")
                    .select_related("author")
                    .order_by("title")
                    .only("id")
                    .delete()
                )
        assert len(ctx.captured_queries) == 1
        assert cnt == 2
        assert per_model == {RfdBook._meta.label: 2}
        assert list(RfdBook.objects.values_list("id", flat=True)) == [b3.pk]

        # 2. Joined fast-delete matching 0 rows runs in 1 SQL query.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_empty:
                assert RfdBook.objects.filter(author__name="Missing").delete() == (0, {})
        assert len(ctx_empty.captured_queries) == 1

        # 3. Empty short-circuit joined delete runs in 0 SQL queries.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_sc:
                assert RfdBook.objects.filter(author__name__in=[]).delete() == (0, {})
        assert len(ctx_sc.captured_queries) == 0

        # 4. Multi-valued joined cascade delete deduplicates parent PKs cleanly.
        RfdBook.objects.create(author=a2, category=cat, title="B4", rating=5)
        RfdBook.objects.create(author=a2, category=cat, title="B5", rating=5)
        cnt_mv, map_mv = RfdAuthor.objects.filter(books__rating=5).delete()
        assert cnt_mv == 4  # a2 + b3 + B4 + B5
        assert map_mv == {RfdAuthor._meta.label: 1, RfdBook._meta.label: 3}
        assert list(RfdAuthor.objects.values_list("id", flat=True)) == [a1.pk]

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0


def test_rich_pk_cascades_uuid_decimal_date_and_custom_base_managers():
    _clear_models(
        RfdUuidTask,
        RfdUuidTeam,
        RfdUuidSetNullNote,
        RfdUuidSetDefaultNote,
        RfdUuidOrg,
        RfdUuidTag,
        RfdUuidProtectedLeaf,
        RfdUuidProtectedRoot,
        RfdUuidDiamondBottom,
        RfdUuidDiamondLeft,
        RfdUuidDiamondRight,
        RfdUuidDiamondTop,
        RfdDecChild,
        RfdDecParent,
        RfdDateChild,
        RfdDateParent,
        RfdNonFilterBaseChild,
        RfdBaseMgrParent,
        RfdFilterBaseChild,
        RfdFilterBaseParent,
    )

    with stochelo.patch_django():
        # 1. UUID multi-level CASCADE + SET_NULL + SET_DEFAULT + M2M through + Model.delete()
        default_org = RfdUuidOrg.objects.create(id=DEFAULT_UUID_ORG_ID, name="Default")
        org1 = RfdUuidOrg.objects.create(name="Org1")
        org2 = RfdUuidOrg.objects.create(name="Org2")
        tag = RfdUuidTag.objects.create(name="v1")
        org1.tags.add(tag)
        org2.tags.add(tag)

        team1 = RfdUuidTeam.objects.create(org=org1, name="T1")
        RfdUuidTask.objects.create(team=team1, title="Task1")
        RfdUuidTask.objects.create(team=team1, title="Task2")
        sn_note = RfdUuidSetNullNote.objects.create(org=org1, body="sn")
        sd_note = RfdUuidSetDefaultNote.objects.create(org=org1, body="sd")

        stochelo.reset_telemetry()
        cnt, per_model = RfdUuidOrg.objects.filter(pk=org1.pk).delete()
        assert cnt == 5  # org1 + team1 + 2 tasks + 1 M2M through row
        assert per_model == {
            RfdUuidOrg._meta.label: 1,
            RfdUuidTeam._meta.label: 1,
            RfdUuidTask._meta.label: 2,
            RfdUuidOrg.tags.through._meta.label: 1,
        }
        sn_note.refresh_from_db()
        sd_note.refresh_from_db()
        assert sn_note.org_id is None
        assert sd_note.org_id == default_org.pk
        assert RfdUuidOrg.tags.through.objects.count() == 1

        # UUID Model.delete() skips root SELECT (5 queries: SELECT team, DELETE m2m, 2 SET updates, DELETE org).
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_m2m:
                cnt2, map2 = org2.delete()
        assert org2.pk is None
        assert cnt2 == 2
        assert map2 == {
            RfdUuidOrg._meta.label: 1,
            RfdUuidOrg.tags.through._meta.label: 1,
        }
        assert len(ctx_m2m.captured_queries) == 5
        assert not any("SELECT" in q["sql"] and "rfduuidorg" in q["sql"] for q in ctx_m2m.captured_queries)

        # 2. UUID PROTECT and RESTRICT (standalone block + diamond CASCADE allow).
        p_root = RfdUuidProtectedRoot.objects.create(name="pr")
        p_leaf = RfdUuidProtectedLeaf.objects.create(root=p_root, name="pl")
        with pytest.raises(ProtectedError) as exc_p:
            p_root.delete()
        assert exc_p.value.protected_objects == {p_leaf}
        assert RfdUuidProtectedRoot.objects.filter(pk=p_root.pk).exists()

        d_top = RfdUuidDiamondTop.objects.create(name="top")
        d_left = RfdUuidDiamondLeft.objects.create(top=d_top)
        d_right = RfdUuidDiamondRight.objects.create(top=d_top)
        d_bot = RfdUuidDiamondBottom.objects.create(left=d_left, right=d_right)
        with pytest.raises(RestrictedError) as exc_r:
            d_left.delete()
        assert exc_r.value.restricted_objects == {d_bot}
        cnt_d, map_d = d_top.delete()
        assert d_top.pk is None
        assert cnt_d == 4
        assert map_d == {
            RfdUuidDiamondTop._meta.label: 1,
            RfdUuidDiamondLeft._meta.label: 1,
            RfdUuidDiamondRight._meta.label: 1,
            RfdUuidDiamondBottom._meta.label: 1,
        }

        # 3. DecimalField and DateField PKs.
        dp = RfdDecParent.objects.create(code=Decimal("10.25"), name="dec")
        RfdDecChild.objects.create(code=Decimal("100.50"), parent=dp)
        assert dp.delete() == (2, {RfdDecParent._meta.label: 1, RfdDecChild._meta.label: 1})
        assert dp.pk is None

        dtp = RfdDateParent.objects.create(day=datetime.date(2026, 6, 1), name="d")
        dtc = RfdDateChild.objects.create(day=datetime.date(2026, 6, 2), parent=dtp)
        assert dtp.delete() == (1, {RfdDateParent._meta.label: 1})
        assert dtp.pk is None
        dtc.refresh_from_db()
        assert dtc.parent_id is None

        # 4. Non-filtering custom base manager stays native.
        bm_p = RfdBaseMgrParent.objects.create(name="bm")
        RfdNonFilterBaseChild.objects.create(parent=bm_p, label="x")
        assert bm_p.delete() == (
            2,
            {RfdBaseMgrParent._meta.label: 1, RfdNonFilterBaseChild._meta.label: 1},
        )
        assert stochelo.get_telemetry().fallback_executions == 0

        # 5. Filtering custom base manager falls back safely (never corrupts/mis-deletes).
        fb_p = RfdFilterBaseParent.objects.create(name="fb")
        RfdFilterBaseChild.objects.create(parent=fb_p, visible=True)
        stochelo.reset_telemetry()
        fb_p.delete()
        assert stochelo.get_telemetry().fallback_reasons.get("has_cascade_or_private_relations") == 1


def test_model_delete_leaf_missing_and_unsaved_parity():
    _clear_models(RfdLeaf)
    with stochelo.patch_django():
        unsaved = RfdLeaf(group="u", val=1)
        with pytest.raises(
            ValueError, match="RfdLeaf object can't be deleted because its id attribute is set to None."
        ):
            unsaved.delete()

        obj = RfdLeaf.objects.create(group="g", val=7)
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            res = obj.delete()
        assert len(ctx.captured_queries) == 1
        assert res == (1, {RfdLeaf._meta.label: 1})
        assert obj.pk is None

        # Deleting a row already removed from DB matches Django's (0, {label: 0}).
        ghost = RfdLeaf.objects.create(group="g", val=8)
        RfdLeaf.objects.filter(pk=ghost.pk).delete()
        res_ghost = ghost.delete()
        assert res_ghost == (0, {RfdLeaf._meta.label: 0})
        assert ghost.pk is None
        assert stochelo.get_telemetry().fallback_executions == 0


def test_signals_delete_order_origin_and_pk_clearing_differential_vs_stock():
    def _run_scenario(use_stochelo: bool, mode: str):
        _clear_models(
            RfdSigLeaf,
            RfdSigMid,
            RfdSigParent,
            RfdSigNullableChild,
            RfdSigNullableParent,
            RfdUuidTask,
            RfdUuidTeam,
            RfdUuidOrg,
            RfdUuidTag,
            RfdLeaf,
        )
        events: list[tuple] = []
        seen_instances: list[models.Model] = []
        parent_existed_during_child_post: list[bool] = []

        def on_pre(sender, instance, using, origin, **kwargs):
            seen_instances.append(instance)
            events.append(("pre", sender.__name__, instance.pk, instance.pk is None, type(origin).__name__))

        def on_post(sender, instance, using, origin, **kwargs):
            if sender is RfdSigLeaf:
                parent_existed_during_child_post.append(
                    RfdSigMid.objects.filter(pk=instance.mid_id).exists()
                )
            elif sender is RfdSigMid:
                parent_existed_during_child_post.append(
                    RfdSigParent.objects.filter(pk=instance.parent_id).exists()
                )
            events.append(("post", sender.__name__, instance.pk, instance.pk is None, type(origin).__name__))

        ctx_mgr = stochelo.patch_django() if use_stochelo else transaction.atomic()
        with ctx_mgr:
            p1 = RfdSigParent.objects.create(name="p1")
            m1 = RfdSigMid.objects.create(parent=p1, name="m1")
            m2 = RfdSigMid.objects.create(parent=p1, name="m2")
            RfdSigLeaf.objects.create(mid=m1, name="l1")
            RfdSigLeaf.objects.create(mid=m2, name="l2")

            np1 = RfdSigNullableParent.objects.create(name="np1")
            RfdSigNullableChild.objects.create(parent=np1, name="nc1")
            RfdSigNullableChild.objects.create(parent=np1, name="nc2")

            u_tag = RfdUuidTag.objects.create(name="ut")
            u_org = RfdUuidOrg.objects.create(name="uo")
            u_org.tags.add(u_tag)
            u_team = RfdUuidTeam.objects.create(org=u_org, name="utm")
            RfdUuidTask.objects.create(team=u_team, title="utk")

            l_a = RfdLeaf.objects.create(group="sig", val=1)
            l_b = RfdLeaf.objects.create(group="sig", val=2)

            pre_delete.connect(on_pre, weak=False)
            post_delete.connect(on_post, weak=False)
            try:
                if use_stochelo:
                    stochelo.reset_telemetry()
                if mode == "model":
                    r1 = p1.delete()
                    r2 = np1.delete()
                    r3 = u_org.delete()
                    r4 = l_a.delete()
                    pks_after = (p1.pk, np1.pk, u_org.pk, l_a.pk)
                elif mode == "queryset":
                    qs1 = RfdSigParent.objects.filter(pk=p1.pk)
                    r1 = qs1.delete()
                    qs2 = RfdSigNullableParent.objects.filter(pk=np1.pk)
                    r2 = qs2.delete()
                    qs3 = RfdUuidOrg.objects.filter(pk=u_org.pk)
                    r3 = qs3.delete()
                    qs4 = RfdLeaf.objects.filter(pk__in=[l_a.pk, l_b.pk])
                    r4 = qs4.delete()
                    pks_after = (None, None, None, None)
                else:
                    # Joined queryset delete with signals on root + children.
                    qs1 = RfdSigParent.objects.filter(mids__name__in=["m1", "m2"])
                    r1 = qs1.delete()
                    r2 = RfdSigNullableParent.objects.filter(children__name="nc1").delete()
                    r3 = RfdUuidOrg.objects.filter(teams__name="utm").delete()
                    r4 = RfdLeaf.objects.filter(group="sig").delete()
                    pks_after = (None, None, None, None)

                snap = stochelo.get_telemetry() if use_stochelo else None
            finally:
                pre_delete.disconnect(on_pre)
                post_delete.disconnect(on_post)

        # Normalize PKs per sender (UUIDs differ across runs) while keeping exact ordering.
        pk_norm_map: dict[tuple[str, object], int] = {}
        norm_events = []
        for kind, sname, pk, is_none, orig_t in events:
            key = (sname, pk)
            if key not in pk_norm_map:
                pk_norm_map[key] = sum(1 for k in pk_norm_map if k[0] == sname)
            norm_events.append((kind, sname, pk_norm_map[key], is_none, orig_t))

        all_cleared = all(inst.pk is None for inst in seen_instances)
        return (
            (r1, r2, r3, r4),
            norm_events,
            parent_existed_during_child_post,
            all_cleared,
            pks_after,
            snap,
        )

    for mode in ("model", "queryset", "joined"):
        stock_res = _run_scenario(False, mode)
        native_res = _run_scenario(True, mode)
        assert native_res[:5] == stock_res[:5], f"Mismatch in mode={mode}"
        assert native_res[2] and all(native_res[2]), "Parent must exist during child post_delete"
        assert native_res[3] is True, "All deleted instances must have pk=None after delete"
        # Auto-created M2M through table never emits pre_delete or post_delete.
        assert all("tags" not in ev[1].lower() for ev in native_res[1])
        snap = native_res[5]
        assert snap is not None
        assert snap.fallback_executions == 0
        # 4 deletes + 4 parent-existence .exists() checks inside child post_delete listeners.
        assert snap.native_executions == 8


def test_signals_do_nothing_pre_delete_mutation_protect_order_and_post_init():
    _clear_models(
        RfdDoNothingChild,
        RfdDoNothingParent,
        RfdUuidProtectedLeaf,
        RfdUuidProtectedRoot,
        RfdSigNullableChild,
        RfdSigNullableParent,
        RfdLeaf,
    )

    with stochelo.patch_django():
        # 1. pre_delete runs before SQL DELETE and can reassign DO_NOTHING FKs.
        dp1 = RfdDoNothingParent.objects.create(name="old")
        dp2 = RfdDoNothingParent.objects.create(name="replacement")
        dc = RfdDoNothingChild.objects.create(parent=dp1, name="child")

        def reassign_on_pre(sender, instance, **kwargs):
            instance.children.update(parent=dp2)

        pre_delete.connect(reassign_on_pre, sender=RfdDoNothingParent)
        try:
            stochelo.reset_telemetry()
            dp1.delete()
            dc.refresh_from_db()
            assert dc.parent_id == dp2.pk
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            pre_delete.disconnect(reassign_on_pre, sender=RfdDoNothingParent)

        # 2. ProtectedError is raised BEFORE any pre_delete signal fires.
        pr = RfdUuidProtectedRoot.objects.create(name="pr")
        RfdUuidProtectedLeaf.objects.create(root=pr, name="pl")
        fired: list[object] = []

        def record_pre(sender, instance, **kwargs):
            fired.append(instance.pk)

        pre_delete.connect(record_pre, sender=RfdUuidProtectedRoot)
        try:
            with pytest.raises(ProtectedError):
                pr.delete()
            assert fired == []
        finally:
            pre_delete.disconnect(record_pre, sender=RfdUuidProtectedRoot)

        # 3. Nullable child with post_delete on SQLite executes in 3 queries (no redundant UPDATE).
        np = RfdSigNullableParent.objects.create(name="np")
        RfdSigNullableChild.objects.create(parent=np, name="nc")
        seen_nc: list[str] = []

        def on_nc_post(sender, instance, **kwargs):
            seen_nc.append(instance.name)

        post_delete.connect(on_nc_post, sender=RfdSigNullableChild)
        try:
            stochelo.reset_telemetry()
            with transaction.atomic():
                with CaptureQueriesContext(connection) as ctx:
                    np.delete()
            assert len(ctx.captured_queries) == 3
            assert seen_nc == ["nc"]
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            post_delete.disconnect(on_nc_post, sender=RfdSigNullableChild)

        # 4. Model with BOTH post_init and post_delete still hydrates and fires both natively.
        leaf = RfdLeaf.objects.create(group="both", val=42)
        both_events: list[str] = []

        def on_pi(sender, instance, **kwargs):
            both_events.append(f"init:{instance.val}")

        def on_pd(sender, instance, **kwargs):
            both_events.append(f"del:{instance.val}")

        post_init.connect(on_pi, sender=RfdLeaf)
        post_delete.connect(on_pd, sender=RfdLeaf)
        try:
            stochelo.reset_telemetry()
            RfdLeaf.objects.filter(pk=leaf.pk).delete()
            assert both_events == ["init:42", "del:42"]
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            post_init.disconnect(on_pi, sender=RfdLeaf)
            post_delete.disconnect(on_pd, sender=RfdLeaf)


@pytest.mark.parametrize("option", ["prefetch", "only", "defer"])
def test_cascade_delete_validates_loading_options_before_writes(option):
    _clear_models(RfdSigNullableChild, RfdSigNullableParent)
    parent = RfdSigNullableParent.objects.create(name="keep")
    child = RfdSigNullableChild.objects.create(parent=parent, name="keep")
    with stochelo.patch_django():
        rows = RfdSigNullableParent.objects.filter(pk=parent.pk)
        if option == "prefetch":
            with pytest.raises(AttributeError):
                rows.prefetch_related("children__missing").delete()
        else:
            with pytest.raises(FieldDoesNotExist):
                getattr(rows, option)("missing").delete()
    assert RfdSigNullableParent.objects.filter(pk=parent.pk).exists()
    assert RfdSigNullableChild.objects.get(pk=child.pk).parent_id == parent.pk


def test_related_delete_preserves_cached_parent_in_signals():
    _clear_models(RfdSigNullableChild, RfdSigNullableParent)
    first = RfdSigNullableParent.objects.create(name="first")
    second = RfdSigNullableParent.objects.create(name="second")
    child_a = RfdSigNullableChild.objects.create(parent=first, name="a")
    child_b = RfdSigNullableChild.objects.create(parent=second, name="b")
    parents = {first.pk: first, second.pk: second}
    events = []

    def observe(instance, origin, signal, **kwargs):
        assert origin is children
        assert instance.parent is parents[instance.parent_id]
        events.append((signal, instance.pk))

    pre_delete.connect(observe, sender=RfdSigNullableChild)
    post_delete.connect(observe, sender=RfdSigNullableChild)
    try:
        with stochelo.patch_django():
            children = first.children.all() | second.children.all()
            stochelo.reset_telemetry()
            assert children.delete()[0] == 2
            assert stochelo.get_telemetry().fallback_executions == 0
    finally:
        pre_delete.disconnect(observe, sender=RfdSigNullableChild)
        post_delete.disconnect(observe, sender=RfdSigNullableChild)
    assert events == [
        (pre_delete, child_a.pk),
        (pre_delete, child_b.pk),
        (post_delete, child_b.pk),
        (post_delete, child_a.pk),
    ]


def test_cascade_delete_signals_preserve_deferred_fields_and_prefetch():
    _clear_models(RfdSigNullableChild, RfdSigNullableParent)
    parent = RfdSigNullableParent.objects.create(name="before")
    child = RfdSigNullableChild.objects.create(parent=parent, name="child")
    events = []

    def before(instance, **kwargs):
        RfdSigNullableParent.objects.filter(pk=instance.pk).update(name="changed")
        events.append((instance.get_deferred_fields(), instance.name))

    def after(instance, **kwargs):
        events.append([obj.pk for obj in instance.children.all()])

    pre_delete.connect(before, sender=RfdSigNullableParent)
    post_delete.connect(after, sender=RfdSigNullableParent)
    try:
        with stochelo.patch_django():
            RfdSigNullableParent.objects.only("pk").prefetch_related("children").delete()
    finally:
        pre_delete.disconnect(before, sender=RfdSigNullableParent)
        post_delete.disconnect(after, sender=RfdSigNullableParent)
    assert events == [({"name"}, "changed"), [child.pk]]


def test_plain_distinct_delete_matches_stock_and_distinct_on_is_rejected():
    def delete_joined_distinct() -> tuple:
        _clear_models(RfdItem, RfdTag)
        item = RfdItem.objects.create(name="tagged")
        RfdItem.objects.create(name="untagged")
        item.tags.set([RfdTag.objects.create(name="t1"), RfdTag.objects.create(name="t2")])
        result = RfdItem.objects.filter(tags__name__startswith="t").distinct().delete()
        return result, list(RfdItem.objects.values_list("name", flat=True)), RfdTag.objects.count()

    def delete_simple_distinct() -> tuple:
        _clear_models(RfdLeaf)
        RfdLeaf.objects.create(group="a", val=1)
        RfdLeaf.objects.create(group="b", val=2)
        return RfdLeaf.objects.filter(group="a").distinct().delete(), RfdLeaf.objects.count()

    stock = delete_joined_distinct(), delete_simple_distinct()
    with stochelo.patch_django():
        assert (delete_joined_distinct(), delete_simple_distinct()) == stock
        with pytest.raises(TypeError, match=r"distinct\(\*fields\)"):
            RfdLeaf.objects.distinct("group").delete()
        with pytest.raises(TypeError, match="values"):
            RfdLeaf.objects.values("group").distinct().delete()
    assert stock[0][1] == ["untagged"]
    assert stock[1] == ((1, {RfdLeaf._meta.label: 1}), 1)
