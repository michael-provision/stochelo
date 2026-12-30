import datetime
from decimal import Decimal
import os
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-wire-perf-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connection, connections, models, transaction
from django.db.models import Count, F, FilteredRelation, Lookup, Q, Subquery, Window
from django.db.models.functions import Now, RowNumber
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import psycopg
import pytest

import stochelo
from stochelo.bridge import DeferredDbPrep, attach_select_related_joins
from stochelo.patch import (
    _MASK_HAS_WINDOW,
    _attach_joins_to_plan,
    _resolve_fast_filter_key,
)
from stochelo.schema import get_native_schema
from stochelo.wire import _resolve_wire_params


class W10Publisher(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    active = models.BooleanField(default=True)
    rank = models.IntegerField(default=0)
    gt = models.IntegerField(default=0)
    deleted_at = models.DateTimeField(null=True)
    meta = models.JSONField(null=True)
    uid = models.UUIDField(default=uuid.uuid4)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_publisher"
        ordering = ["id"]


class W10Comparison(models.Model):
    label = models.CharField(max_length=64, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_comparison"
        ordering = ["id"]


class W10Section(models.Model):
    title = models.CharField(max_length=64)
    comparison = models.ForeignKey(
        W10Comparison, null=True, on_delete=models.SET_NULL, related_name="sections"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_section"
        ordering = ["id"]


class W10UuidOwner(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64, unique=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_uuid_owner"
        ordering = ["name"]


class W10Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_tag"
        ordering = ["id"]


class W10Book(models.Model):
    publisher = models.ForeignKey(
        W10Publisher, on_delete=models.CASCADE, related_name="books"
    )
    backup_publisher = models.ForeignKey(
        W10Publisher,
        null=True,
        on_delete=models.SET_NULL,
        related_name="backup_books",
    )
    publisher_by_code = models.ForeignKey(
        W10Publisher,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_books",
    )
    section = models.ForeignKey(
        W10Section, null=True, on_delete=models.SET_NULL, related_name="books"
    )
    uuid_owner = models.ForeignKey(
        W10UuidOwner, null=True, on_delete=models.SET_NULL, related_name="books"
    )
    title = models.CharField(max_length=64, unique=True)
    published = models.BooleanField(default=True)
    score = models.IntegerField(null=True)
    tags = models.ManyToManyField(W10Tag, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_book"
        ordering = ["id"]


class W10UnorderedItem(models.Model):
    publisher = models.ForeignKey(
        W10Publisher, null=True, on_delete=models.SET_NULL, related_name="unordered_items"
    )
    label = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    note = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_unordered_item"


class W10ReturningRecord(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    uid = models.UUIDField(default=uuid.uuid4)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("12.34"))
    payload = models.JSONField(default=dict)
    active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_returning_record"
        ordering = ["id"]


class W10CustomFetchQs(QuerySet):
    fetch_calls = 0

    def _fetch_all(self):
        type(self).fetch_calls += 1
        return super()._fetch_all()


class W10CustomIterErrorQs(QuerySet):
    def __iter__(self):
        raise IndexError("custom __iter__ error")


class W10CustomItem(models.Model):
    label = models.CharField(max_length=64)
    objects = W10CustomFetchQs.as_manager()
    iter_error_objects = W10CustomIterErrorQs.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_custom_item"
        ordering = ["id"]


_ALL_MODELS = [
    W10Publisher,
    W10Comparison,
    W10Section,
    W10UuidOwner,
    W10Tag,
    W10Book,
    W10UnorderedItem,
    W10ReturningRecord,
    W10CustomItem,
]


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


def _unregister_alias(alias: str) -> None:
    try:
        conn = getattr(connections._connections, alias, None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    settings.DATABASES.pop(alias, None)
    connections.databases.pop(alias, None)


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="module", autouse=True)
def _setup_sqlite_tables():
    with connection.schema_editor() as ed:
        for m in _ALL_MODELS:
            ed.create_model(m)
    yield


def _clear_tables(alias: str = "default") -> None:
    for m in reversed(_ALL_MODELS):
        m.objects.using(alias).all().delete()


def _seed_dataset(alias: str = "default") -> dict:
    _clear_tables(alias)
    dt1 = datetime.datetime(2026, 4, 1, 10, 0, tzinfo=datetime.timezone.utc)
    p1 = W10Publisher.objects.using(alias).create(
        name="Alpha", code="c1", active=True, rank=10, gt=100, deleted_at=None, meta={"k": 1}
    )
    p2 = W10Publisher.objects.using(alias).create(
        name="Beta", code="c2", active=False, rank=20, gt=200, deleted_at=dt1, meta=None
    )
    p3 = W10Publisher.objects.using(alias).create(
        name="Gamma", code="c3", active=True, rank=30, gt=300, deleted_at=None, meta={"k": 3}
    )
    c1 = W10Comparison.objects.using(alias).create(label="cmp-1")
    c2 = W10Comparison.objects.using(alias).create(label="cmp-2")
    s1 = W10Section.objects.using(alias).create(title="sec-1", comparison=c1)
    s2 = W10Section.objects.using(alias).create(title="sec-2", comparison=c2)
    s3 = W10Section.objects.using(alias).create(title="sec-3", comparison=None)
    u1 = W10UuidOwner.objects.using(alias).create(name="u-alpha", active=True)
    u2 = W10UuidOwner.objects.using(alias).create(name="u-beta", active=False)
    t1 = W10Tag.objects.using(alias).create(name="t1")
    t2 = W10Tag.objects.using(alias).create(name="t2")

    b1 = W10Book.objects.using(alias).create(
        publisher=p1,
        backup_publisher=p2,
        publisher_by_code=p1,
        section=s1,
        uuid_owner=u1,
        title="B1",
        published=True,
        score=10,
    )
    b2 = W10Book.objects.using(alias).create(
        publisher=p2,
        backup_publisher=None,
        publisher_by_code=p2,
        section=s2,
        uuid_owner=u2,
        title="B2",
        published=True,
        score=20,
    )
    b3 = W10Book.objects.using(alias).create(
        publisher=p3,
        backup_publisher=p1,
        publisher_by_code=None,
        section=s3,
        uuid_owner=None,
        title="B3",
        published=False,
        score=30,
    )
    b4 = W10Book.objects.using(alias).create(
        publisher=p1,
        backup_publisher=p3,
        publisher_by_code=p3,
        section=None,
        uuid_owner=u1,
        title="B4",
        published=False,
        score=None,
    )
    b1.tags.add(t1, t2)
    b2.tags.add(t1)

    i1 = W10UnorderedItem.objects.using(alias).create(
        publisher=p1, label="item-1", score=30, note="n1"
    )
    i2 = W10UnorderedItem.objects.using(alias).create(
        publisher=p2, label="item-2", score=10, note="n2"
    )
    i3 = W10UnorderedItem.objects.using(alias).create(
        publisher=None, label="item-3", score=20, note="n3"
    )
    return {
        "pubs": [p1, p2, p3],
        "cmps": [c1, c2],
        "secs": [s1, s2, s3],
        "uuids": [u1, u2],
        "tags": [t1, t2],
        "books": [b1, b2, b3, b4],
        "items": [i1, i2, i3],
    }


def _assert_qs_parity(build_qs, alias: str = "default", *, require_native: bool = True):
    stock = list(build_qs(alias))
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        native = list(build_qs(alias))
        snap = stochelo.get_telemetry()
    assert native == stock
    if require_native:
        assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"
        assert snap.native_executions >= 1
    return native


def test_attach_joins_zero_alloc_noop_and_fused_rust_idempotence():
    with stochelo.patch_django():
        qs = W10Book.objects.select_related("publisher")
        assert not qs._native_plan.has_joins()
        assert "publisher" in qs._native_related_joins
        plan, existing_joins = attach_select_related_joins(qs, qs._native_plan, qs._native_joins)
        existing_mv = qs._native_multi_valued_joins
        assert "publisher" in existing_joins

        # When all keys in new_joins are already present, exact object identities are returned.
        ret_plan, ret_joins, ret_mv = _attach_joins_to_plan(
            plan, existing_joins, {"publisher": existing_joins["publisher"]}, existing_mv
        )
        assert ret_plan is plan
        assert ret_joins is existing_joins
        assert ret_mv is existing_mv

        # Direct Rust fused method equivalence and idempotence on an already-joined plan.
        edge = existing_joins["publisher"]
        t_cols = [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields]
        base_plan = W10Book.objects.all()._native_plan
        fused = base_plan.with_join_and_simple_atom(
            edge.join_key,
            edge.left_col,
            edge.target_schema.table,
            edge.right_col,
            edge.nullable,
            t_cols,
            edge.parent_join_key,
            "active",
            "exact",
            True,
            False,
        )
        seq = base_plan.with_join(
            edge.join_key,
            edge.left_col,
            edge.target_schema.table,
            edge.right_col,
            edge.nullable,
            t_cols,
            edge.parent_join_key,
            None,
        ).with_simple_atom_filter(edge.join_key, "active", "exact", True, False)
        assert fused.compile_select("sqlite") == seq.compile_select("sqlite")
        assert fused.compile_select("postgresql") == seq.compile_select("postgresql")

        # Calling with_join_and_simple_atom when join already exists does not duplicate JOIN.
        fused_twice = fused.with_join_and_simple_atom(
            edge.join_key,
            edge.left_col,
            edge.target_schema.table,
            edge.right_col,
            edge.nullable,
            t_cols,
            edge.parent_join_key,
            "rank",
            "gte",
            10,
            False,
        )
        _, sql_twice, params_twice = fused_twice.compile_select("sqlite")
        assert sql_twice.count("JOIN") == 1
        assert '"active" = 1' in sql_twice
        assert params_twice == (10,)

        _, pg_sql, pg_params = fused_twice.compile_select("postgresql")
        assert pg_sql.count("JOIN") == 1
        assert pg_params == (True, 10)


def test_one_hop_fk_fastpath_parity_sqlite():
    data = _seed_dataset("default")
    p1, p2, p3 = data["pubs"]
    c1, c2 = data["cmps"]
    u1, u2 = data["uuids"]

    # Verify 1-hop FK keys are recognized by _resolve_fast_filter_key.
    schema = get_native_schema(W10Book)
    for k in (
        "publisher__active",
        "publisher__deleted_at__isnull",
        "publisher__meta__isnull",
        "publisher__rank__gte",
        "publisher__id__in",
        "publisher__pk__in",
        "publisher__gt",
        "section__comparison",
        "section__comparison__in",
        "uuid_owner__id",
        "uuid_owner__id__in",
        "backup_publisher__active",
    ):
        entry = _resolve_fast_filter_key(schema, k)
        assert entry[9] is not None and entry[8] is True, f"Expected 1-hop fast entry for {k}"

    cases = [
        lambda a: W10Book.objects.using(a).filter(publisher__active=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__deleted_at__isnull=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__deleted_at__isnull=False).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__meta__isnull=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__rank__gt=10).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__rank__gte=20).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__rank__lt=30).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__rank__lte=20).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__id__in=[p1.id, p3.id]).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__pk__in={p2.id}).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__id__in=[]).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__id__in=[p1.id, None]).values_list("title", flat=True),
        # Target field named `gt` shadows lookup `gt` on base FK!
        lambda a: W10Book.objects.using(a).filter(publisher__gt=100).values_list("title", flat=True),
        # 1-hop FK -> FK with Model instance value and list of Model instances.
        lambda a: W10Book.objects.using(a).filter(section__comparison=c1).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(section__comparison__in=[c1, c2]).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(section__comparison=None).values_list("title", flat=True),
        # 1-hop UUIDField on target model.
        lambda a: W10Book.objects.using(a).filter(uuid_owner__id=u1.id).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(uuid_owner__id__in=[u1.id, u2.id]).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__uid=p1.uid).values_list("title", flat=True),
        # Nullable FK `to_field` target.
        lambda a: W10Book.objects.using(a).filter(publisher_by_code__active=True).values_list("title", flat=True),
        # Multi-kwarg local + 1-hop FK and multiple 1-hop FKs.
        lambda a: W10Book.objects.using(a).filter(published=True, publisher__active=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__active=True, backup_publisher__active=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).filter(publisher__active=True, publisher__rank__gte=20).values_list("title", flat=True),
        # Chained 1-hop filters reusing already-attached join.
        lambda a: W10Book.objects.using(a).select_related("publisher").filter(publisher__active=True).filter(publisher__rank__gte=10).values_list("title", flat=True),
        # Negated (`exclude`) on non-nullable AND nullable FKs (3VL NULL logic!).
        lambda a: W10Book.objects.using(a).exclude(publisher__active=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(backup_publisher__active=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(backup_publisher__active=False).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(backup_publisher__deleted_at__isnull=True).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(backup_publisher__name=None).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(published=True, backup_publisher__active=False).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(section__comparison=c1).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(uuid_owner__id__in=[u1.id]).values_list("title", flat=True),
        lambda a: W10Book.objects.using(a).exclude(backup_publisher__id__in=[]).values_list("title", flat=True),
        # FilteredRelation bypasses fast path cleanly.
        lambda a: W10Book.objects.using(a)
        .annotate(active_pub=FilteredRelation("publisher", condition=Q(publisher__active=True)))
        .filter(active_pub__rank__gte=10)
        .values_list("title", flat=True),
    ]
    for fn in cases:
        _assert_qs_parity(fn, "default")

    # Custom lookup registration on target field invalidates fast key cache cleanly.
    class AlwaysFalseGt(Lookup):
        lookup_name = "gt"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    models.IntegerField.register_lookup(AlwaysFalseGt)
    try:
        stock_custom = list(W10Book.objects.filter(publisher__rank__gt=1).values_list("title", flat=True))
        with stochelo.patch_django():
            native_custom = list(W10Book.objects.filter(publisher__rank__gt=1).values_list("title", flat=True))
        assert native_custom == stock_custom == []
    finally:
        models.IntegerField._unregister_lookup(AlwaysFalseGt)

    # After unregistering, fast path resumes with native execution.
    _assert_qs_parity(
        lambda a: W10Book.objects.using(a).filter(publisher__rank__gt=10).values_list("title", flat=True),
        "default",
    )


def test_direct_first_and_last_parity_and_zero_clone_sqlite():
    _seed_dataset("default")

    def _check_scalar(build_fn, *, require_native: bool = True):
        stock = build_fn("default")
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            native = build_fn("default")
            snap = stochelo.get_telemetry()
        assert native == stock
        if require_native:
            assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"

    # Ordered & unordered, reverse & double reverse, empty, values, values_list, select_related, only/defer.
    scalar_cases = [
        lambda a: W10Book.objects.using(a).first(),
        lambda a: W10Book.objects.using(a).last(),
        lambda a: W10Book.objects.using(a).order_by("score", "id").first(),
        lambda a: W10Book.objects.using(a).order_by("score", "id").last(),
        lambda a: W10Book.objects.using(a).order_by("-title").first(),
        lambda a: W10Book.objects.using(a).order_by("-title").last(),
        lambda a: W10Book.objects.using(a).reverse().first(),
        lambda a: W10Book.objects.using(a).reverse().last(),
        lambda a: W10Book.objects.using(a).reverse().reverse().last(),
        lambda a: W10Book.objects.using(a).order_by().first(),
        lambda a: W10Book.objects.using(a).order_by().last(),
        lambda a: W10Book.objects.using(a).filter(title="missing").first(),
        lambda a: W10Book.objects.using(a).filter(title="missing").last(),
        lambda a: W10Book.objects.using(a).none().first(),
        lambda a: W10Book.objects.using(a).none().last(),
        lambda a: W10UnorderedItem.objects.using(a).first(),
        lambda a: W10UnorderedItem.objects.using(a).last(),
        lambda a: W10UnorderedItem.objects.using(a).filter(score__gte=10).first(),
        lambda a: W10UnorderedItem.objects.using(a).filter(score__gte=10).last(),
        lambda a: W10UnorderedItem.objects.using(a).reverse().first(),
        lambda a: W10UnorderedItem.objects.using(a).reverse().last(),
        lambda a: W10UnorderedItem.objects.using(a).order_by("score").first(),
        lambda a: W10UnorderedItem.objects.using(a).order_by("score").last(),
        lambda a: W10UnorderedItem.objects.using(a).values("label", "score").first(),
        lambda a: W10UnorderedItem.objects.using(a).values("label", "score").last(),
        lambda a: W10UnorderedItem.objects.using(a).values_list("label", flat=True).first(),
        lambda a: W10UnorderedItem.objects.using(a).values_list("label", flat=True).last(),
        lambda a: W10Book.objects.using(a).values_list("title", "score", named=True).first(),
        lambda a: W10Book.objects.using(a).values_list("title", "score", named=True).last(),
        lambda a: W10Book.objects.using(a).values("published").distinct().first(),
        lambda a: W10Book.objects.using(a).values("published").distinct().last(),
    ]
    for fn in scalar_cases:
        _check_scalar(fn)

    # Verify zero intermediate QuerySet clones during direct first() and last()!
    with stochelo.patch_django():
        clone_calls = 0
        orig_clone = QuerySet._clone

        def _counting_clone(self):
            nonlocal clone_calls
            clone_calls += 1
            return orig_clone(self)

        qs_ord = W10Book.objects.filter(published=True)
        qs_unord = W10UnorderedItem.objects.filter(score__gte=10)
        QuerySet._clone = _counting_clone
        try:
            assert qs_ord.first().title == "B1"
            assert qs_ord.last().title == "B2"
            assert qs_unord.first().label == "item-1"
            assert qs_unord.last().label == "item-3"
            assert clone_calls == 0, f"Expected 0 QuerySet._clone calls, got {clone_calls}"
        finally:
            QuerySet._clone = orig_clone
        # Direct first()/last() must NOT pollute _result_cache on the source QuerySet.
        assert qs_ord._result_cache is None
        assert qs_unord._result_cache is None

    # select_related() and only()/defer() with direct first()/last()!
    with stochelo.patch_django():
        with CaptureQueriesContext(connection) as ctx:
            obj = W10Book.objects.select_related("publisher", "section__comparison").first()
            assert obj is not None
            assert obj.publisher.name == "Alpha"
            assert obj.section.comparison.label == "cmp-1"
        assert len(ctx) == 1

        obj_only = W10UnorderedItem.objects.only("label").last()
        assert obj_only.label == "item-3"
        assert obj_only.get_deferred_fields() == {"publisher_id", "score", "note"}

        obj_defer = W10UnorderedItem.objects.defer("note").first()
        assert obj_defer.label == "item-1"
        assert obj_defer.get_deferred_fields() == {"note"}

    # Fallback cases: sliced, prefetched, already-cached, custom QuerySet subclass, unordered group_by.
    with stochelo.patch_django():
        assert W10Book.objects.all()[1:3].first().title == "B2"
        with pytest.raises(TypeError):
            W10UnorderedItem.objects.all()[:2].first()
        with pytest.raises(TypeError):
            W10Book.objects.all()[:2].last()

        pref = W10Book.objects.prefetch_related("tags").first()
        assert [t.name for t in pref.tags.all()] == ["t1", "t2"]

        cached_qs = W10Book.objects.all()
        _ = list(cached_qs)
        with CaptureQueriesContext(connection) as ctx_cached:
            assert cached_qs.first().title == "B1"
        assert len(ctx_cached) == 0

        W10CustomItem.objects.create(label="c1")
        W10CustomItem.objects.create(label="c2")
        W10CustomFetchQs.fetch_calls = 0
        assert W10CustomItem.objects.first().label == "c1"
        assert W10CustomItem.objects.last().label == "c2"
        assert W10CustomFetchQs.fetch_calls == 2
        with pytest.raises(IndexError):
            W10CustomItem.iter_error_objects.first()
        with pytest.raises(IndexError):
            W10CustomItem.iter_error_objects.last()

        ann_first = W10UnorderedItem.objects.annotate(c=Count("id")).first()
        assert ann_first is not None and ann_first.label == "item-1" and ann_first.c == 1
        with pytest.raises(TypeError):
            W10UnorderedItem.objects.values("label").annotate(c=Count("id")).first()
        with pytest.raises(TypeError):
            W10UnorderedItem.objects.values("label").annotate(c=Count("id")).last()


def test_mask_has_window_accuracy_and_skip():
    _seed_dataset("default")
    with stochelo.patch_django():
        qs_plain = W10Book.objects.filter(published=True, publisher__active=True)
        assert (qs_plain._native_state_mask & _MASK_HAS_WINDOW) == 0
        assert qs_plain._native_plan.window_feature_flags() == (False, False, False)

        qs_nonwin_ann = W10Book.objects.annotate(double_score=F("score") * 2)
        assert (qs_nonwin_ann._native_state_mask & _MASK_HAS_WINDOW) == 0
        assert qs_nonwin_ann._native_plan.window_feature_flags() == (False, False, False)

        qs_win = W10Book.objects.annotate(rn=Window(RowNumber(), order_by=F("id").asc()))
        assert (qs_win._native_state_mask & _MASK_HAS_WINDOW) == _MASK_HAS_WINDOW
        assert (qs_win._clone()._native_state_mask & _MASK_HAS_WINDOW) == _MASK_HAS_WINDOW

        qs_qualify = qs_win.filter(rn=1)
        assert (qs_qualify._native_state_mask & _MASK_HAS_WINDOW) == _MASK_HAS_WINDOW
        assert qs_qualify._native_plan.has_qualify()

        qs_ord_win = W10Book.objects.order_by(Window(RowNumber(), order_by=F("id").desc()))
        assert (qs_ord_win._native_state_mask & _MASK_HAS_WINDOW) == _MASK_HAS_WINDOW

        qs_subq_win = W10Book.objects.filter(
            id__in=W10Book.objects.annotate(rn=Window(RowNumber())).values("id")
        )
        assert (qs_subq_win._native_state_mask & _MASK_HAS_WINDOW) == _MASK_HAS_WINDOW

        # Execute window and qualify queries and verify parity with stock Django.
        native_qualify = list(qs_qualify.values_list("title", "rn"))
        native_win = list(qs_win.values_list("title", "rn"))
    stock_qualify = list(
        W10Book.objects.annotate(rn=Window(RowNumber(), order_by=F("id").asc()))
        .filter(rn=1)
        .values_list("title", "rn")
    )
    stock_win = list(
        W10Book.objects.annotate(rn=Window(RowNumber(), order_by=F("id").asc())).values_list(
            "title", "rn"
        )
    )
    assert native_qualify == stock_qualify
    assert native_win == stock_win


def test_returning_coercion_cache_and_resolve_wire_params_sqlite_unified():
    with tempfile.TemporaryDirectory(prefix="stochelo_w10_sqlite_") as tmp:
        db_file = os.path.join(tmp, "w10.sqlite3")
        _register_alias(
            "w10_u_sqlite",
            {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file},
        )
        try:
            uconn = connections["w10_u_sqlite"]
            with uconn.schema_editor() as ed:
                ed.create_model(W10ReturningRecord)

            # Single-pass _resolve_wire_params fast identity check on SQLite.
            fast_t = (1, "abc", True, 2.5, None, b"xyz")
            assert _resolve_wire_params(fast_t, uconn) is fast_t
            assert _resolve_wire_params(([1, 2],), uconn) is None
            uid = uuid.uuid4()
            uid_field = W10ReturningRecord._meta.get_field("uid")
            resolved_deferred = _resolve_wire_params((DeferredDbPrep(uid_field, uid, "exact"),), uconn)
            assert resolved_deferred == (uid.hex,)

            schema = get_native_schema(W10ReturningRecord)
            schema.__dict__.pop("_wire_returning_cache", None)

            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                r1 = W10ReturningRecord.objects.using("w10_u_sqlite").create(
                    slug="rec-1",
                    uid=uid,
                    amount=Decimal("99.50"),
                    payload={"a": [1, 2]},
                    active=False,
                )
                ret_cache = schema.__dict__.get("_wire_returning_cache")
                assert ret_cache is not None and len(ret_cache) == 1

                r2 = W10ReturningRecord.objects.using("w10_u_sqlite").create(
                    slug="rec-2",
                    amount=Decimal("42.00"),
                    payload={"b": True},
                    active=True,
                )
                assert len(ret_cache) == 1

                # Model.save() INSERT path also hits returning cache.
                r3 = W10ReturningRecord(slug="rec-3", amount=Decimal("7.25"), payload={"c": 3})
                r3.save(using="w10_u_sqlite")
                assert r3.pk is not None and isinstance(r3.created_at, datetime.datetime)
                assert r3.created_at.tzinfo is not None

                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
                assert snap.fallback_executions == 0
                assert wsnap.direct_wire_executions >= 3

            # Verify stored rows via stock Django readback.
            fetched = list(
                W10ReturningRecord.objects.using("w10_u_sqlite").order_by("id")
            )
            assert [r.slug for r in fetched] == ["rec-1", "rec-2", "rec-3"]
            assert fetched[0].uid == uid
            assert fetched[0].amount == Decimal("99.50")
            assert fetched[0].payload == {"a": [1, 2]}
            assert fetched[0].active is False
            assert fetched[0].created_at == r1.created_at
            assert fetched[1].created_at == r2.created_at
        finally:
            stochelo.close_direct_connections()
            _unregister_alias("w10_u_sqlite")


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_wire_perf_postgres18_full_parity():
    pg_base = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
    }
    _register_alias("w10_pg_stock", {"ENGINE": "django.db.backends.postgresql", **pg_base})
    _register_alias("w10_pg_unified", {"ENGINE": "stochelo.backends.postgresql", **pg_base})
    try:
        sconn = connections["w10_pg_stock"]
        uconn = connections["w10_pg_unified"]
        with sconn.cursor() as cur:
            for m in reversed(_ALL_MODELS):
                cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
            cur.execute('DROP TABLE IF EXISTS "stochelo_w10_book_tags" CASCADE')
        with sconn.schema_editor() as ed:
            for m in _ALL_MODELS:
                ed.create_model(m)

        data = _seed_dataset("w10_pg_stock")
        p1, p2, p3 = data["pubs"]
        c1, c2 = data["cmps"]
        u1, u2 = data["uuids"]

        # 1. Single-pass _resolve_wire_params fast identity check on PostgreSQL.
        aware_dt = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.timezone.utc)
        naive_dt = datetime.datetime(2026, 5, 1, 12, 0)
        pg_fast = (1, "x", True, 1.5, None, b"b", uuid.uuid4(), datetime.date(2026, 5, 1), aware_dt)
        assert _resolve_wire_params(pg_fast, uconn) is pg_fast
        assert _resolve_wire_params((naive_dt,), uconn) is None
        assert _resolve_wire_params(([aware_dt, naive_dt],), uconn) is None
        with override_settings(USE_TZ=False):
            assert _resolve_wire_params((naive_dt,), uconn) == (naive_dt,)

        # 2. 1-hop FK fast-path filters & exclude() parity on PG 18 unified backend.
        pg_queries = [
            lambda a: W10Book.objects.using(a).filter(publisher__active=True).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).filter(publisher__deleted_at__isnull=True).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).filter(publisher__id__in=[p1.id, p3.id]).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).filter(section__comparison=c1).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).filter(uuid_owner__id=u1.id).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).filter(published=True, publisher__active=True).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).exclude(backup_publisher__active=True).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).exclude(backup_publisher__deleted_at__isnull=True).values_list("title", flat=True),
            lambda a: W10Book.objects.using(a).exclude(published=True, backup_publisher__active=False).values_list("title", flat=True),
            # Crossing PG_STACK_PARAM_CAP=16 boundary (18 params in IN list!).
            lambda a: W10Book.objects.using(a).filter(
                publisher__id__in=[p1.id, p2.id] + list(range(1000, 1016))
            ).values_list("title", flat=True),
        ]
        for qfn in pg_queries:
            stock = list(qfn("w10_pg_stock"))
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                native = list(qfn("w10_pg_unified"))
                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
            assert native == stock
            assert snap.fallback_executions == 0
            assert wsnap.direct_wire_executions >= 1

        # 3. Direct first() and last() parity on PG 18 unified backend.
        pg_first_last = [
            lambda a: W10Book.objects.using(a).first(),
            lambda a: W10Book.objects.using(a).last(),
            lambda a: W10Book.objects.using(a).reverse().last(),
            lambda a: W10UnorderedItem.objects.using(a).first(),
            lambda a: W10UnorderedItem.objects.using(a).last(),
            lambda a: W10UnorderedItem.objects.using(a).values("label", "score").first(),
            lambda a: W10UnorderedItem.objects.using(a).values_list("label", flat=True).last(),
            lambda a: W10Book.objects.using(a).select_related("publisher").first(),
            lambda a: W10UnorderedItem.objects.using(a).only("label").last(),
            lambda a: W10Book.objects.using(a).filter(title="nope").first(),
        ]
        for fn in pg_first_last:
            stock_val = fn("w10_pg_stock")
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                native_val = fn("w10_pg_unified")
                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
            assert native_val == stock_val
            assert snap.fallback_executions == 0
            assert wsnap.direct_wire_executions >= 1

        # 4. Returning-coercion cache on PG 18 unified backend (inside & outside atomic).
        schema = get_native_schema(W10ReturningRecord)
        schema.__dict__.pop("_wire_returning_cache", None)
        uid_pg = uuid.uuid4()
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            with transaction.atomic(using="w10_pg_unified"):
                r1 = W10ReturningRecord.objects.using("w10_pg_unified").create(
                    slug="pg-rec-1",
                    uid=uid_pg,
                    amount=Decimal("55.25"),
                    payload={"pg": 1},
                    active=True,
                )
                ret_cache = schema.__dict__.get("_wire_returning_cache")
                assert ret_cache is not None and len(ret_cache) == 1
                r2 = W10ReturningRecord.objects.using("w10_pg_unified").create(
                    slug="pg-rec-2",
                    amount=Decimal("10.00"),
                    payload={"pg": 2},
                    active=False,
                )
                assert len(ret_cache) == 1
            snap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
            assert snap.fallback_executions == 0
            assert wsnap.direct_wire_executions >= 2

        fetched = list(W10ReturningRecord.objects.using("w10_pg_stock").order_by("id"))
        assert [r.slug for r in fetched] == ["pg-rec-1", "pg-rec-2"]
        assert fetched[0].uid == uid_pg
        assert fetched[0].amount == Decimal("55.25")
        assert fetched[0].created_at == r1.created_at
        assert fetched[1].created_at == r2.created_at
    finally:
        stochelo.close_direct_connections()
        try:
            with connections["w10_pg_stock"].cursor() as cur:
                for m in reversed(_ALL_MODELS):
                    cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
                cur.execute('DROP TABLE IF EXISTS "stochelo_w10_book_tags" CASCADE')
        except Exception:
            pass
        _unregister_alias("w10_pg_stock")
        _unregister_alias("w10_pg_unified")
