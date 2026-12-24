import datetime
from decimal import Decimal
import pickle
import uuid

import django
from django.conf import settings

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


class Pr2Category(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2Author(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2Book(models.Model):
    author = models.ForeignKey(Pr2Author, on_delete=models.CASCADE, related_name="books")
    category = models.ForeignKey(
        Pr2Category, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    title = models.CharField(max_length=64)
    rating = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2Tag(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2Item(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    category = models.ForeignKey(
        Pr2Category, on_delete=models.SET_NULL, null=True, related_name="items"
    )
    tags = models.ManyToManyField(Pr2Tag, related_name="items")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2SoftDeleteQuerySet(models.QuerySet):
    def active(self):
        return self.filter(deleted=False)

    def delete(self):
        return self.update(deleted=True)

    def hard_delete(self):
        return super().delete()


class Pr2SoftItem(models.Model):
    author = models.ForeignKey(Pr2Author, on_delete=models.CASCADE, related_name="soft_items")
    name = models.CharField(max_length=64)
    deleted = models.BooleanField(default=False)

    objects = Pr2SoftDeleteQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2OptInParent(models.Model):
    name = models.CharField(max_length=64)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2OptInChild(models.Model):
    parent = models.ForeignKey(Pr2OptInParent, on_delete=models.CASCADE, related_name="children")
    label = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


# --- Models for Rich-PK Cascades (UUID, Decimal, Date) & Custom Base Managers ---

DEFAULT_UUID_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Pr2UuidTag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidOrg(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)
    tags = models.ManyToManyField(Pr2UuidTag, related_name="orgs")

    class Meta:
        app_label = "contenttypes"


class Pr2UuidTeam(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(Pr2UuidOrg, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    team = models.ForeignKey(Pr2UuidTeam, on_delete=models.CASCADE, related_name="tasks")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidSetNullNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(Pr2UuidOrg, on_delete=models.SET_NULL, null=True, related_name="notes")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidSetDefaultNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    org = models.ForeignKey(
        Pr2UuidOrg,
        on_delete=models.SET_DEFAULT,
        default=DEFAULT_UUID_ORG_ID,
        db_constraint=False,
        related_name="default_notes",
    )
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidProtectedRoot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidProtectedLeaf(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey(Pr2UuidProtectedRoot, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidDiamondTop(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidDiamondLeft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    top = models.ForeignKey(Pr2UuidDiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidDiamondRight(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    top = models.ForeignKey(Pr2UuidDiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class Pr2UuidDiamondBottom(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    left = models.ForeignKey(Pr2UuidDiamondLeft, on_delete=models.RESTRICT)
    right = models.ForeignKey(Pr2UuidDiamondRight, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class Pr2DecParent(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2DecChild(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    parent = models.ForeignKey(Pr2DecParent, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class Pr2DateParent(models.Model):
    day = models.DateField(primary_key=True)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2DateChild(models.Model):
    day = models.DateField(primary_key=True)
    parent = models.ForeignKey(Pr2DateParent, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"


class Pr2PlainCustomQuerySet(models.QuerySet):
    def labeled(self, lbl: str):
        return self.filter(label=lbl)


class Pr2FilteringManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(visible=True)


class Pr2BaseMgrParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2NonFilterBaseChild(models.Model):
    parent = models.ForeignKey(Pr2BaseMgrParent, on_delete=models.CASCADE)
    label = models.CharField(max_length=32)
    objects = Pr2PlainCustomQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


class Pr2FilterBaseParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2FilterBaseChild(models.Model):
    parent = models.ForeignKey(Pr2FilterBaseParent, on_delete=models.CASCADE)
    visible = models.BooleanField(default=True)
    objects = Pr2FilteringManager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


# --- Models for Joined Delete & Signal Cascade Delete ---


class Pr2Leaf(models.Model):
    group = models.CharField(max_length=32)
    val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Pr2SigParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2SigMid(models.Model):
    parent = models.ForeignKey(Pr2SigParent, on_delete=models.CASCADE, related_name="mids")
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2SigLeaf(models.Model):
    mid = models.ForeignKey(Pr2SigMid, on_delete=models.CASCADE, related_name="leaves")
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2SigNullableParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2SigNullableChild(models.Model):
    parent = models.ForeignKey(
        Pr2SigNullableParent, on_delete=models.CASCADE, null=True, related_name="children"
    )
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2DoNothingParent(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Pr2DoNothingChild(models.Model):
    parent = models.ForeignKey(
        Pr2DoNothingParent, on_delete=models.DO_NOTHING, related_name="children"
    )
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


ALL_MODELS = (
    Pr2Category,
    Pr2Author,
    Pr2Book,
    Pr2Tag,
    Pr2Item,
    Pr2SoftItem,
    Pr2OptInParent,
    Pr2OptInChild,
    Pr2UuidTag,
    Pr2UuidOrg,
    Pr2UuidTeam,
    Pr2UuidTask,
    Pr2UuidSetNullNote,
    Pr2UuidSetDefaultNote,
    Pr2UuidProtectedRoot,
    Pr2UuidProtectedLeaf,
    Pr2UuidDiamondTop,
    Pr2UuidDiamondLeft,
    Pr2UuidDiamondRight,
    Pr2UuidDiamondBottom,
    Pr2DecParent,
    Pr2DecChild,
    Pr2DateParent,
    Pr2DateChild,
    Pr2BaseMgrParent,
    Pr2NonFilterBaseChild,
    Pr2FilterBaseParent,
    Pr2FilterBaseChild,
    Pr2Leaf,
    Pr2SigParent,
    Pr2SigMid,
    Pr2SigLeaf,
    Pr2SigNullableParent,
    Pr2SigNullableChild,
    Pr2DoNothingParent,
    Pr2DoNothingChild,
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
    _clear_models(Pr2Book, Pr2Author, Pr2Category)
    cat_a = Pr2Category.objects.create(name="Fiction")
    cat_b = Pr2Category.objects.create(name="History")
    a1 = Pr2Author.objects.create(name="Alice")
    a2 = Pr2Author.objects.create(name="Bob")
    b1 = Pr2Book.objects.create(author=a1, category=cat_a, title="Alpha", rating=5, active=True)
    b2 = Pr2Book.objects.create(author=a1, category=cat_b, title="Beta", rating=3, active=False)
    b3 = Pr2Book.objects.create(author=a2, category=cat_a, title="Gamma", rating=4, active=True)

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
            Pr2Book.objects.filter(pk__in=a1.books.values_list("pk", flat=True)).values_list(
                "title", flat=True
            )
        ) == ["Alpha", "Beta"]

        # RelatedManager update() and delete() execute natively.
        assert a1.books.filter(active=False).update(rating=10) == 1
        b2.refresh_from_db()
        assert b2.rating == 10
        del_cnt, del_map = a1.books.filter(title="Beta").delete()
        assert del_cnt == 1
        assert del_map == {Pr2Book._meta.label: 1}
        assert a1.books.count() == 1
        assert a2.books.count() == 1
        assert b3.pk is not None

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 15


def test_many_related_manager_sticky_native_and_mv_overlap_parity():
    _clear_models(Pr2Item, Pr2Tag, Pr2Category)
    cat = Pr2Category.objects.create(name="Tools")
    t1 = Pr2Tag.objects.create(name="t1")
    t2 = Pr2Tag.objects.create(name="t2")
    t3 = Pr2Tag.objects.create(name="t3")
    i1 = Pr2Item.objects.create(name="i1", active=True, category=cat)
    i2 = Pr2Item.objects.create(name="i2", active=False, category=cat)
    i3 = Pr2Item.objects.create(name="i3", active=True, category=None)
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
            Pr2Item.objects.all()
            ._next_is_sticky()
            .filter(active=True)
            .filter(name="i1")
            .values_list("name", flat=True)
        ) == ["i1"]
        assert list(
            Pr2Item.objects.all()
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
    _clear_models(Pr2Leaf)
    l1 = Pr2Leaf.objects.create(group="a", val=10)
    l2 = Pr2Leaf.objects.create(group="b", val=20)

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        qs = Pr2Leaf.objects.all()
        qs._defer_next_filter = True
        qs_def = qs.filter(group="a")
        assert qs._defer_next_filter is False
        assert qs_def._query is None
        assert qs_def._deferred_filter == (False, (), {"group": "a"})
        assert list(qs_def.values_list("id", flat=True)) == [l1.pk]

        # Direct _filter_or_exclude and _filter_or_exclude_inplace stay native.
        qs2 = Pr2Leaf.objects.all()._filter_or_exclude(False, (), {"val__gte": 10})
        qs2._filter_or_exclude_inplace(True, (), {"group": "a"})
        assert qs2._query is None
        assert list(qs2.values_list("id", flat=True)) == [l2.pk]

        # Prohibited kwargs and sliced filter raise exact Django TypeErrors.
        with pytest.raises(TypeError, match="The following kwargs are invalid"):
            Pr2Leaf.objects.filter(**{"_connector": "OR"})
        with pytest.raises(TypeError, match="Cannot filter a query once a slice has been taken."):
            Pr2Leaf.objects.all()[:1].filter(group="a")

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == 2

        # Pickling a queryset with a pending _deferred_filter works cleanly.
        qs_p = Pr2Leaf.objects.all()
        qs_p._defer_next_filter = True
        qs_p = qs_p.filter(group="b")
        unpickled = pickle.loads(pickle.dumps(qs_p))
        assert [x.pk for x in unpickled] == [l2.pk]


def test_custom_queryset_soft_delete_internal_update_raw_delete_and_optin_manager():
    _clear_models(Pr2SoftItem, Pr2Author, Pr2OptInChild, Pr2OptInParent)
    a1 = Pr2Author.objects.create(name="Author1")
    s1 = Pr2SoftItem.objects.create(author=a1, name="s1")
    s2 = Pr2SoftItem.objects.create(author=a1, name="s2")

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        # Soft-delete override calling self.update(...) on RelatedManager stays native.
        updated = a1.soft_items.filter(name="s1").delete()
        assert updated == 1
        assert list(a1.soft_items.active().values_list("name", flat=True)) == ["s2"]

        # Direct QuerySet._update() with returning_fields=None and returning_fields=[].
        name_field = Pr2SoftItem._meta.get_field("name")
        rc_int = Pr2SoftItem.objects.filter(pk=s2.pk)._update([(name_field, None, "s2_upd")])
        assert rc_int == 1
        rc_rows = Pr2SoftItem.objects.filter(pk=s2.pk)._update(
            [(name_field, None, "s2_upd2")], returning_fields=[]
        )
        assert rc_rows == [()]
        s2.refresh_from_db()
        assert s2.name == "s2_upd2"

        # Direct QuerySet._raw_delete() (both plain and joined).
        assert Pr2SoftItem.objects.filter(pk=s1.pk)._raw_delete("default") == 1
        assert Pr2SoftItem.objects.filter(author__name="Author1")._raw_delete("default") == 1
        assert Pr2SoftItem.objects.count() == 0

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 6

    # Opt-in StocheloManager without global stochelo.install().
    assert not stochelo.is_installed()
    p = Pr2OptInParent.objects.create(name="opt_p")
    c1 = Pr2OptInChild.objects.create(parent=p, label="c1", score=5)
    c2 = Pr2OptInChild.objects.create(parent=p, label="c2", score=10)
    stochelo.reset_telemetry()
    assert list(p.children.filter(score__gte=5).values_list("label", flat=True)) == ["c1", "c2"]
    score_f = Pr2OptInChild._meta.get_field("score")
    assert Pr2OptInChild.objects.filter(pk=c1.pk)._update([(score_f, None, 99)]) == 1
    assert Pr2OptInChild.objects.filter(parent__name="opt_p", pk=c2.pk)._raw_delete("default") == 1
    assert Pr2OptInChild.objects.filter(pk=c1.pk).get().score == 99
    snap_opt = stochelo.get_telemetry()
    assert snap_opt.fallback_executions == 0
    assert snap_opt.native_executions == 4


def test_joined_delete_single_query_dedup_and_cascade():
    _clear_models(Pr2Book, Pr2Author, Pr2Category)
    cat = Pr2Category.objects.create(name="SciFi")
    a1 = Pr2Author.objects.create(name="Alice")
    a2 = Pr2Author.objects.create(name="Bob")
    Pr2Book.objects.create(author=a1, category=cat, title="B1", rating=5)
    Pr2Book.objects.create(author=a1, category=cat, title="B2", rating=5)
    b3 = Pr2Book.objects.create(author=a2, category=cat, title="B3", rating=2)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # 1. Joined fast-delete on leaf table executes in 1 SQL query.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx:
                cnt, per_model = (
                    Pr2Book.objects.filter(author__name="Alice")
                    .select_related("author")
                    .order_by("title")
                    .only("id")
                    .delete()
                )
        assert len(ctx.captured_queries) == 1
        assert cnt == 2
        assert per_model == {Pr2Book._meta.label: 2}
        assert list(Pr2Book.objects.values_list("id", flat=True)) == [b3.pk]

        # 2. Joined fast-delete matching 0 rows runs in 1 SQL query.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_empty:
                assert Pr2Book.objects.filter(author__name="Missing").delete() == (0, {})
        assert len(ctx_empty.captured_queries) == 1

        # 3. Empty short-circuit joined delete runs in 0 SQL queries.
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_sc:
                assert Pr2Book.objects.filter(author__name__in=[]).delete() == (0, {})
        assert len(ctx_sc.captured_queries) == 0

        # 4. Multi-valued joined cascade delete deduplicates parent PKs cleanly.
        Pr2Book.objects.create(author=a2, category=cat, title="B4", rating=5)
        Pr2Book.objects.create(author=a2, category=cat, title="B5", rating=5)
        cnt_mv, map_mv = Pr2Author.objects.filter(books__rating=5).delete()
        assert cnt_mv == 4  # a2 + b3 + B4 + B5
        assert map_mv == {Pr2Author._meta.label: 1, Pr2Book._meta.label: 3}
        assert list(Pr2Author.objects.values_list("id", flat=True)) == [a1.pk]

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0


def test_rich_pk_cascades_uuid_decimal_date_and_custom_base_managers():
    _clear_models(
        Pr2UuidTask,
        Pr2UuidTeam,
        Pr2UuidSetNullNote,
        Pr2UuidSetDefaultNote,
        Pr2UuidOrg,
        Pr2UuidTag,
        Pr2UuidProtectedLeaf,
        Pr2UuidProtectedRoot,
        Pr2UuidDiamondBottom,
        Pr2UuidDiamondLeft,
        Pr2UuidDiamondRight,
        Pr2UuidDiamondTop,
        Pr2DecChild,
        Pr2DecParent,
        Pr2DateChild,
        Pr2DateParent,
        Pr2NonFilterBaseChild,
        Pr2BaseMgrParent,
        Pr2FilterBaseChild,
        Pr2FilterBaseParent,
    )

    with stochelo.patch_django():
        # 1. UUID multi-level CASCADE + SET_NULL + SET_DEFAULT + M2M through + Model.delete()
        default_org = Pr2UuidOrg.objects.create(id=DEFAULT_UUID_ORG_ID, name="Default")
        org1 = Pr2UuidOrg.objects.create(name="Org1")
        org2 = Pr2UuidOrg.objects.create(name="Org2")
        tag = Pr2UuidTag.objects.create(name="v1")
        org1.tags.add(tag)
        org2.tags.add(tag)

        team1 = Pr2UuidTeam.objects.create(org=org1, name="T1")
        Pr2UuidTask.objects.create(team=team1, title="Task1")
        Pr2UuidTask.objects.create(team=team1, title="Task2")
        sn_note = Pr2UuidSetNullNote.objects.create(org=org1, body="sn")
        sd_note = Pr2UuidSetDefaultNote.objects.create(org=org1, body="sd")

        stochelo.reset_telemetry()
        cnt, per_model = Pr2UuidOrg.objects.filter(pk=org1.pk).delete()
        assert cnt == 5  # org1 + team1 + 2 tasks + 1 M2M through row
        assert per_model == {
            Pr2UuidOrg._meta.label: 1,
            Pr2UuidTeam._meta.label: 1,
            Pr2UuidTask._meta.label: 2,
            Pr2UuidOrg.tags.through._meta.label: 1,
        }
        sn_note.refresh_from_db()
        sd_note.refresh_from_db()
        assert sn_note.org_id is None
        assert sd_note.org_id == default_org.pk
        assert Pr2UuidOrg.tags.through.objects.count() == 1

        # UUID Model.delete() skips root SELECT (5 queries: SELECT team, DELETE m2m, 2 SET updates, DELETE org).
        with transaction.atomic():
            with CaptureQueriesContext(connection) as ctx_m2m:
                cnt2, map2 = org2.delete()
        assert org2.pk is None
        assert cnt2 == 2
        assert map2 == {
            Pr2UuidOrg._meta.label: 1,
            Pr2UuidOrg.tags.through._meta.label: 1,
        }
        assert len(ctx_m2m.captured_queries) == 5
        assert not any("SELECT" in q["sql"] and "pr2uuidorg" in q["sql"] for q in ctx_m2m.captured_queries)

        # 2. UUID PROTECT and RESTRICT (standalone block + diamond CASCADE allow).
        p_root = Pr2UuidProtectedRoot.objects.create(name="pr")
        p_leaf = Pr2UuidProtectedLeaf.objects.create(root=p_root, name="pl")
        with pytest.raises(ProtectedError) as exc_p:
            p_root.delete()
        assert exc_p.value.protected_objects == {p_leaf}
        assert Pr2UuidProtectedRoot.objects.filter(pk=p_root.pk).exists()

        d_top = Pr2UuidDiamondTop.objects.create(name="top")
        d_left = Pr2UuidDiamondLeft.objects.create(top=d_top)
        d_right = Pr2UuidDiamondRight.objects.create(top=d_top)
        d_bot = Pr2UuidDiamondBottom.objects.create(left=d_left, right=d_right)
        with pytest.raises(RestrictedError) as exc_r:
            d_left.delete()
        assert exc_r.value.restricted_objects == {d_bot}
        cnt_d, map_d = d_top.delete()
        assert d_top.pk is None
        assert cnt_d == 4
        assert map_d == {
            Pr2UuidDiamondTop._meta.label: 1,
            Pr2UuidDiamondLeft._meta.label: 1,
            Pr2UuidDiamondRight._meta.label: 1,
            Pr2UuidDiamondBottom._meta.label: 1,
        }

        # 3. DecimalField and DateField PKs.
        dp = Pr2DecParent.objects.create(code=Decimal("10.25"), name="dec")
        Pr2DecChild.objects.create(code=Decimal("100.50"), parent=dp)
        assert dp.delete() == (2, {Pr2DecParent._meta.label: 1, Pr2DecChild._meta.label: 1})
        assert dp.pk is None

        dtp = Pr2DateParent.objects.create(day=datetime.date(2026, 6, 1), name="d")
        dtc = Pr2DateChild.objects.create(day=datetime.date(2026, 6, 2), parent=dtp)
        assert dtp.delete() == (1, {Pr2DateParent._meta.label: 1})
        assert dtp.pk is None
        dtc.refresh_from_db()
        assert dtc.parent_id is None

        # 4. Non-filtering custom base manager stays native.
        bm_p = Pr2BaseMgrParent.objects.create(name="bm")
        Pr2NonFilterBaseChild.objects.create(parent=bm_p, label="x")
        assert bm_p.delete() == (
            2,
            {Pr2BaseMgrParent._meta.label: 1, Pr2NonFilterBaseChild._meta.label: 1},
        )
        assert stochelo.get_telemetry().fallback_executions == 0

        # 5. Filtering custom base manager falls back safely (never corrupts/mis-deletes).
        fb_p = Pr2FilterBaseParent.objects.create(name="fb")
        Pr2FilterBaseChild.objects.create(parent=fb_p, visible=True)
        stochelo.reset_telemetry()
        fb_p.delete()
        assert stochelo.get_telemetry().fallback_reasons.get("has_cascade_or_private_relations") == 1


def test_model_delete_leaf_missing_and_unsaved_parity():
    _clear_models(Pr2Leaf)
    with stochelo.patch_django():
        unsaved = Pr2Leaf(group="u", val=1)
        with pytest.raises(
            ValueError, match="Pr2Leaf object can't be deleted because its id attribute is set to None."
        ):
            unsaved.delete()

        obj = Pr2Leaf.objects.create(group="g", val=7)
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            res = obj.delete()
        assert len(ctx.captured_queries) == 1
        assert res == (1, {Pr2Leaf._meta.label: 1})
        assert obj.pk is None

        # Deleting a row already removed from DB matches Django's (0, {label: 0}).
        ghost = Pr2Leaf.objects.create(group="g", val=8)
        Pr2Leaf.objects.filter(pk=ghost.pk).delete()
        res_ghost = ghost.delete()
        assert res_ghost == (0, {Pr2Leaf._meta.label: 0})
        assert ghost.pk is None
        assert stochelo.get_telemetry().fallback_executions == 0


def test_signals_delete_order_origin_and_pk_clearing_differential_vs_stock():
    def _run_scenario(use_stochelo: bool, mode: str):
        _clear_models(
            Pr2SigLeaf,
            Pr2SigMid,
            Pr2SigParent,
            Pr2SigNullableChild,
            Pr2SigNullableParent,
            Pr2UuidTask,
            Pr2UuidTeam,
            Pr2UuidOrg,
            Pr2UuidTag,
            Pr2Leaf,
        )
        events: list[tuple] = []
        seen_instances: list[models.Model] = []
        parent_existed_during_child_post: list[bool] = []

        def on_pre(sender, instance, using, origin, **kwargs):
            seen_instances.append(instance)
            events.append(("pre", sender.__name__, instance.pk, instance.pk is None, type(origin).__name__))

        def on_post(sender, instance, using, origin, **kwargs):
            if sender is Pr2SigLeaf:
                parent_existed_during_child_post.append(
                    Pr2SigMid.objects.filter(pk=instance.mid_id).exists()
                )
            elif sender is Pr2SigMid:
                parent_existed_during_child_post.append(
                    Pr2SigParent.objects.filter(pk=instance.parent_id).exists()
                )
            events.append(("post", sender.__name__, instance.pk, instance.pk is None, type(origin).__name__))

        ctx_mgr = stochelo.patch_django() if use_stochelo else transaction.atomic()
        with ctx_mgr:
            p1 = Pr2SigParent.objects.create(name="p1")
            m1 = Pr2SigMid.objects.create(parent=p1, name="m1")
            m2 = Pr2SigMid.objects.create(parent=p1, name="m2")
            Pr2SigLeaf.objects.create(mid=m1, name="l1")
            Pr2SigLeaf.objects.create(mid=m2, name="l2")

            np1 = Pr2SigNullableParent.objects.create(name="np1")
            Pr2SigNullableChild.objects.create(parent=np1, name="nc1")
            Pr2SigNullableChild.objects.create(parent=np1, name="nc2")

            u_tag = Pr2UuidTag.objects.create(name="ut")
            u_org = Pr2UuidOrg.objects.create(name="uo")
            u_org.tags.add(u_tag)
            u_team = Pr2UuidTeam.objects.create(org=u_org, name="utm")
            Pr2UuidTask.objects.create(team=u_team, title="utk")

            l_a = Pr2Leaf.objects.create(group="sig", val=1)
            l_b = Pr2Leaf.objects.create(group="sig", val=2)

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
                    qs1 = Pr2SigParent.objects.filter(pk=p1.pk)
                    r1 = qs1.delete()
                    qs2 = Pr2SigNullableParent.objects.filter(pk=np1.pk)
                    r2 = qs2.delete()
                    qs3 = Pr2UuidOrg.objects.filter(pk=u_org.pk)
                    r3 = qs3.delete()
                    qs4 = Pr2Leaf.objects.filter(pk__in=[l_a.pk, l_b.pk])
                    r4 = qs4.delete()
                    pks_after = (None, None, None, None)
                else:
                    # Joined queryset delete with signals on root + children.
                    qs1 = Pr2SigParent.objects.filter(mids__name__in=["m1", "m2"])
                    r1 = qs1.delete()
                    r2 = Pr2SigNullableParent.objects.filter(children__name="nc1").delete()
                    r3 = Pr2UuidOrg.objects.filter(teams__name="utm").delete()
                    r4 = Pr2Leaf.objects.filter(group="sig").delete()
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
        Pr2DoNothingChild,
        Pr2DoNothingParent,
        Pr2UuidProtectedLeaf,
        Pr2UuidProtectedRoot,
        Pr2SigNullableChild,
        Pr2SigNullableParent,
        Pr2Leaf,
    )

    with stochelo.patch_django():
        # 1. pre_delete runs before SQL DELETE and can reassign DO_NOTHING FKs.
        dp1 = Pr2DoNothingParent.objects.create(name="old")
        dp2 = Pr2DoNothingParent.objects.create(name="replacement")
        dc = Pr2DoNothingChild.objects.create(parent=dp1, name="child")

        def reassign_on_pre(sender, instance, **kwargs):
            instance.children.update(parent=dp2)

        pre_delete.connect(reassign_on_pre, sender=Pr2DoNothingParent)
        try:
            stochelo.reset_telemetry()
            dp1.delete()
            dc.refresh_from_db()
            assert dc.parent_id == dp2.pk
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            pre_delete.disconnect(reassign_on_pre, sender=Pr2DoNothingParent)

        # 2. ProtectedError is raised BEFORE any pre_delete signal fires.
        pr = Pr2UuidProtectedRoot.objects.create(name="pr")
        Pr2UuidProtectedLeaf.objects.create(root=pr, name="pl")
        fired: list[object] = []

        def record_pre(sender, instance, **kwargs):
            fired.append(instance.pk)

        pre_delete.connect(record_pre, sender=Pr2UuidProtectedRoot)
        try:
            with pytest.raises(ProtectedError):
                pr.delete()
            assert fired == []
        finally:
            pre_delete.disconnect(record_pre, sender=Pr2UuidProtectedRoot)

        # 3. Nullable child with post_delete on SQLite executes in 3 queries (no redundant UPDATE).
        np = Pr2SigNullableParent.objects.create(name="np")
        Pr2SigNullableChild.objects.create(parent=np, name="nc")
        seen_nc: list[str] = []

        def on_nc_post(sender, instance, **kwargs):
            seen_nc.append(instance.name)

        post_delete.connect(on_nc_post, sender=Pr2SigNullableChild)
        try:
            stochelo.reset_telemetry()
            with transaction.atomic():
                with CaptureQueriesContext(connection) as ctx:
                    np.delete()
            assert len(ctx.captured_queries) == 3
            assert seen_nc == ["nc"]
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            post_delete.disconnect(on_nc_post, sender=Pr2SigNullableChild)

        # 4. Model with BOTH post_init and post_delete still hydrates and fires both natively.
        leaf = Pr2Leaf.objects.create(group="both", val=42)
        both_events: list[str] = []

        def on_pi(sender, instance, **kwargs):
            both_events.append(f"init:{instance.val}")

        def on_pd(sender, instance, **kwargs):
            both_events.append(f"del:{instance.val}")

        post_init.connect(on_pi, sender=Pr2Leaf)
        post_delete.connect(on_pd, sender=Pr2Leaf)
        try:
            stochelo.reset_telemetry()
            Pr2Leaf.objects.filter(pk=leaf.pk).delete()
            assert both_events == ["init:42", "del:42"]
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            post_init.disconnect(on_pi, sender=Pr2Leaf)
            post_delete.disconnect(on_pd, sender=Pr2Leaf)


def test_plain_distinct_delete_matches_stock_and_distinct_on_is_rejected():
    def delete_joined_distinct() -> tuple:
        _clear_models(Pr2Item, Pr2Tag)
        item = Pr2Item.objects.create(name="tagged")
        Pr2Item.objects.create(name="untagged")
        item.tags.set([Pr2Tag.objects.create(name="t1"), Pr2Tag.objects.create(name="t2")])
        result = Pr2Item.objects.filter(tags__name__startswith="t").distinct().delete()
        return result, list(Pr2Item.objects.values_list("name", flat=True)), Pr2Tag.objects.count()

    def delete_simple_distinct() -> tuple:
        _clear_models(Pr2Leaf)
        Pr2Leaf.objects.create(group="a", val=1)
        Pr2Leaf.objects.create(group="b", val=2)
        return Pr2Leaf.objects.filter(group="a").distinct().delete(), Pr2Leaf.objects.count()

    stock = delete_joined_distinct(), delete_simple_distinct()
    with stochelo.patch_django():
        assert (delete_joined_distinct(), delete_simple_distinct()) == stock
        with pytest.raises(TypeError, match=r"distinct\(\*fields\)"):
            Pr2Leaf.objects.distinct("group").delete()
        with pytest.raises(TypeError, match="values"):
            Pr2Leaf.objects.values("group").distinct().delete()
    assert stock[0][1] == ["untagged"]
    assert stock[1] == ((1, {Pr2Leaf._meta.label: 1}), 1)
