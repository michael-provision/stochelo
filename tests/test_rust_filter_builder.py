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
        SECRET_KEY="stochelo-rust-filter-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connection, connections, models
from django.db.models import Exists, F, FilteredRelation, Lookup, OuterRef, Q, Subquery, Value
from django.test.utils import override_settings
import psycopg
import pytest

import stochelo
from stochelo.bridge import DeferredDbPrep
from stochelo.schema import get_native_schema, get_rust_schema_meta


class W11Organization(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    rank = models.IntegerField(default=0)
    uid = models.UUIDField(default=uuid.uuid4)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_org"
        ordering = ["id"]


class W11Department(models.Model):
    name = models.CharField(max_length=64)
    organization = models.ForeignKey(
        W11Organization,
        null=True,
        on_delete=models.SET_NULL,
        related_name="departments",
    )
    budget = models.DecimalField(max_digits=10, decimal_places=2, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_dept"
        ordering = ["id"]


class W11Author(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    department = models.ForeignKey(
        W11Department,
        null=True,
        on_delete=models.SET_NULL,
        related_name="authors",
    )
    gt = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_author"
        ordering = ["id"]


class W11Category(models.Model):
    name = models.CharField(max_length=64)
    parent = models.ForeignKey(
        "self",
        null=True,
        on_delete=models.SET_NULL,
        related_name="children",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_category"
        ordering = ["id"]


class W11UuidAccount(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=64, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_uuid_account"
        ordering = ["label"]


class W11Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_tag"
        ordering = ["id"]


class W11Book(models.Model):
    author = models.ForeignKey(
        W11Author, on_delete=models.CASCADE, related_name="books"
    )
    backup_author = models.ForeignKey(
        W11Author,
        null=True,
        on_delete=models.SET_NULL,
        related_name="backup_books",
    )
    author_by_code = models.ForeignKey(
        W11Author,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_books",
    )
    category = models.ForeignKey(
        W11Category,
        null=True,
        on_delete=models.SET_NULL,
        related_name="books",
    )
    account = models.ForeignKey(
        W11UuidAccount,
        null=True,
        on_delete=models.SET_NULL,
        related_name="books",
    )
    title = models.CharField(max_length=128)
    published = models.BooleanField(default=True)
    score = models.IntegerField(null=True)
    small_rank = models.SmallIntegerField(default=0)
    rating = models.FloatField(null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    pub_date = models.DateField(null=True)
    created_at = models.DateTimeField(null=True)
    uid = models.UUIDField(null=True)
    attachment = models.FileField(upload_to="docs/", null=True, blank=True)
    meta = models.JSONField(null=True)
    raw_blob = models.BinaryField(null=True)
    tags = models.ManyToManyField(W11Tag, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_book"
        ordering = ["id"]


class W11CustomQ(Q):
    pass


_ALL_MODELS = [
    W11Organization,
    W11Department,
    W11Author,
    W11Category,
    W11UuidAccount,
    W11Tag,
    W11Book,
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
    u_org1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
    u_org2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
    u_b1 = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    u_b2 = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    org1 = W11Organization.objects.using(alias).create(
        name="Acme Corp", active=True, rank=10, uid=u_org1
    )
    org2 = W11Organization.objects.using(alias).create(
        name="Beta Labs", active=False, rank=25, uid=u_org2
    )
    org3 = W11Organization.objects.using(alias).create(
        name="Gamma Inc", active=True, rank=40, uid=uuid.uuid4()
    )

    dept1 = W11Department.objects.using(alias).create(
        name="Engineering", organization=org1, budget=Decimal("500.00")
    )
    dept2 = W11Department.objects.using(alias).create(
        name="Operations", organization=org2, budget=Decimal("250.50")
    )
    dept3 = W11Department.objects.using(alias).create(
        name="Research", organization=None, budget=None
    )

    a1 = W11Author.objects.using(alias).create(
        name="Alice", code="auth-1", department=dept1, gt=100, active=True
    )
    a2 = W11Author.objects.using(alias).create(
        name="Bob", code="auth-2", department=dept2, gt=200, active=False
    )
    a3 = W11Author.objects.using(alias).create(
        name="Carol", code="auth-3", department=dept3, gt=300, active=True
    )
    a4 = W11Author.objects.using(alias).create(
        name="Dave", code="auth-4", department=None, gt=400, active=False
    )

    cat_root = W11Category.objects.using(alias).create(name="Root", parent=None)
    cat_mid = W11Category.objects.using(alias).create(name="Mid", parent=cat_root)
    cat_leaf = W11Category.objects.using(alias).create(name="Leaf", parent=cat_mid)

    acc1 = W11UuidAccount.objects.using(alias).create(label="acc-1")
    acc2 = W11UuidAccount.objects.using(alias).create(label="acc-2")

    t1 = W11Tag.objects.using(alias).create(name="rust")
    t2 = W11Tag.objects.using(alias).create(name="django")

    d1 = datetime.date(2026, 1, 10)
    d2 = datetime.date(2026, 2, 15)
    d3 = datetime.date(2026, 3, 20)
    dt1 = datetime.datetime(2026, 1, 10, 9, 30, tzinfo=datetime.timezone.utc)
    dt2 = datetime.datetime(2026, 2, 15, 14, 0, tzinfo=datetime.timezone.utc)
    dt3 = datetime.datetime(2026, 3, 20, 18, 45, tzinfo=datetime.timezone.utc)

    b1 = W11Book.objects.using(alias).create(
        author=a1,
        backup_author=a2,
        author_by_code=a1,
        category=cat_leaf,
        account=acc1,
        title="Alpha_Guide 100%",
        published=True,
        score=10,
        small_rank=5,
        rating=4.5,
        price=Decimal("19.99"),
        pub_date=d1,
        created_at=dt1,
        uid=u_b1,
        attachment="docs/alpha.pdf",
        meta={"kind": "guide", "v": 1},
        raw_blob=b"blob1",
    )
    b2 = W11Book.objects.using(alias).create(
        author=a2,
        backup_author=None,
        author_by_code=a2,
        category=cat_mid,
        account=acc2,
        title="beta manual",
        published=True,
        score=20,
        small_rank=15,
        rating=3.0,
        price=Decimal("29.50"),
        pub_date=d2,
        created_at=dt2,
        uid=u_b2,
        attachment="docs/beta.txt",
        meta={"kind": "manual", "v": 2},
        raw_blob=b"blob2",
    )
    b3 = W11Book.objects.using(alias).create(
        author=a3,
        backup_author=a3,
        author_by_code=None,
        category=cat_root,
        account=None,
        title="GAMMA Notes\\Final",
        published=False,
        score=30,
        small_rank=25,
        rating=5.0,
        price=Decimal("49.00"),
        pub_date=d3,
        created_at=dt3,
        uid=None,
        attachment=None,
        meta=None,
        raw_blob=None,
    )
    b4 = W11Book.objects.using(alias).create(
        author=a4,
        backup_author=a4,
        author_by_code=a4,
        category=None,
        account=acc1,
        title="DeltaDraft",
        published=False,
        score=None,
        small_rank=35,
        rating=None,
        price=None,
        pub_date=None,
        created_at=None,
        uid=u_b1,
        attachment="",
        meta={"kind": "draft"},
        raw_blob=b"blob4",
    )
    b1.tags.add(t1, t2)
    b2.tags.add(t1)

    return {
        "orgs": [org1, org2, org3],
        "depts": [dept1, dept2, dept3],
        "authors": [a1, a2, a3, a4],
        "cats": [cat_root, cat_mid, cat_leaf],
        "accounts": [acc1, acc2],
        "tags": [t1, t2],
        "books": [b1, b2, b3, b4],
        "dates": [d1, d2, d3],
        "dts": [dt1, dt2, dt3],
        "uids": [u_b1, u_b2],
    }


def _assert_parity(
    build_qs,
    alias: str = "default",
    *,
    stock_alias: str | None = None,
    require_native: bool = True,
    require_wire: bool = False,
):
    s_alias = stock_alias or alias
    stock = list(build_qs(s_alias))
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native = list(build_qs(alias))
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
    assert native == stock
    if require_native:
        assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"
        assert snap.native_executions >= 1
    if require_wire:
        assert wsnap.direct_wire_executions >= 1, f"Expected direct wire execution: {wsnap}"
    return native


def test_nested_q_snapshots_are_only_needed_for_queryset_replay(monkeypatch):
    from stochelo import bridge

    _seed_dataset()
    rows = W11Organization.objects
    ranks = [10]
    allowed = Q(rank__in=ranks) | ~Q(name="Gamma Inc")
    condition = Q(active=True) & allowed
    expected = list(rows.filter(condition).values_list("name", flat=True))
    assert expected == ["Acme Corp"]
    with stochelo.patch_django():
        meta = get_rust_schema_meta(get_native_schema(W11Organization))
        with monkeypatch.context() as scoped:
            def unexpected(*args, **kwargs):
                pytest.fail("An expression-only filter does not need a replay copy")

            scoped.setattr(Q, "create", unexpected)
            compiled = meta.compile_q_filter_fast(
                condition, bridge._BRIDGE_FAST_FILTER_TYPES, None, False, False
            )
            assert compiled is not None and compiled[0] is not None
        selected = rows.filter(condition)
        assert selected._query is None
        ranks.clear()
        allowed.children.clear()
        condition.negate()
        assert list(selected.values_list("name", flat=True)) == expected
    assert list(selected.values_list("name", flat=True)) == expected


def test_rust_schema_meta_direct_contract_and_fallback_boundaries():
    data = _seed_dataset("default")
    a1, a2, _, _ = data["authors"]
    org1, _, _ = data["orgs"]
    u_b1, _ = data["uids"]
    d1, d2, _ = data["dates"]
    dt1, dt2, _ = data["dts"]

    with stochelo.patch_django():
        schema = get_native_schema(W11Book)
        rust_meta = get_rust_schema_meta(schema)
        assert schema.__dict__["_rust_schema_meta"] is rust_meta
        assert not rust_meta.is_stale()
        assert rust_meta.field_count() >= 15
        assert rust_meta.forward_fk_count() == 5

        base_plan = W11Book.objects.all()._native_plan

        import stochelo.patch as _sp

        def _call(args, kwargs, negate=False, plan=None):
            p = base_plan if plan is None else plan
            return p.apply_filter_fast(
                rust_meta,
                args,
                kwargs,
                negate,
                _sp._FAST_FILTER_TYPES,
                None,
                None,
            )

        # Positive hits across Q trees, multi-hop FKs, text lookups, range, rich types.
        res_q = _call((Q(published=True) | Q(score__gte=30),), {})
        assert res_q is not None and res_q[0] is not None and res_q[1] is None

        res_3hop = _call((), {"author__department__organization__name__icontains": "acme"})
        assert res_3hop is not None and res_3hop[0] is not None
        assert set(res_3hop[1].keys()) == {
            "author",
            "author__department",
            "author__department__organization",
        }
        # Second filter reusing the same 3-hop chain allocates ZERO new JoinEdges!
        res_3hop_reuse = _call(
            (),
            {"author__department__organization__active": True},
            plan=res_3hop[0],
        )
        assert res_3hop_reuse is not None and res_3hop_reuse[0] is not None
        assert res_3hop_reuse[1] is None

        # Empty Q() and ~Q() return empty no-op sentinel (None plan inside Some tuple).
        assert _call((Q(),), {}) == (None, None, None, None, False, False, None, None)
        assert _call((~Q(),), {}) == (None, None, None, None, False, False, None, None)

        # Range + date + datetime + Decimal + UUID + Model FK + MV/Exists/F hit directly.
        for args, kwargs in [
            ((), {"score__range": (10, 30)}),
            ((), {"pub_date__range": (d1, d2)}),
            ((), {"created_at__range": (dt1, dt2)}),
            ((), {"price__range": (Decimal("10.00"), Decimal("30.00"))}),
            ((), {"uid": u_b1}),
            ((), {"author": a1}),
            ((), {"author_by_code": a1}),
            ((), {"author__department__organization": org1}),
            ((Exists(W11Tag.objects.filter(name="rust")),), {}),
            ((), {"score": F("small_rank")}),
            ((), {"tags__name": "rust"}),
            ((), {"author__books__title": "Alpha"}),
        ]:
            r = _call(args, kwargs)
            assert r is not None and r[0] is not None, f"Expected fast hit for {args}, {kwargs}"

        # Clean fallback (returns None) for every unsupported construct.
        naive_dt = datetime.datetime(2026, 1, 10, 9, 30)
        fallback_inputs = [
            ((Q(published=True) ^ Q(score=10),), {}),
            ((W11CustomQ(published=True),), {}),
            ((), {"_connector": "OR"}),
            ((), {"_negated": True}),
            ((), {"score": F("small_rank") * 2}),
            ((), {"score": Value(10)}),
            ((), {"id__in": Subquery(W11Book.objects.values("id"))}),
            ((), {"meta": {"kind": "guide"}}),
            ((), {"meta__kind": "guide"}),
            ((), {"raw_blob": b"blob1"}),
            ((), {"score__isnull": 1}),
            ((), {"score__gt": None}),
            ((), {"score": True}),
            ((), {"small_rank": 999999}),
            ((), {"rating": float("nan")}),
            ((), {"rating": float("inf")}),
            ((), {"price": Decimal("NaN")}),
            ((), {"price": Decimal("Infinity")}),
            ((), {"created_at": naive_dt}),
            ((), {"score__range": (10,)}),
            ((), {"score__range": (10, None)}),
            ((), {"score__in": (x for x in [10, 20])}),
            ((), {"title__icontains": None}),
            ((), {"author": W11Author(name="Unsaved", code="u")}),
            ((), {"author": org1}),
            ((), {"author_by_code": W11Author(name="Unsaved", code="auth-1")}),
        ]
        for args, kwargs in fallback_inputs:
            assert _call(args, kwargs) is None, f"Expected fallback for {args}, {kwargs}"
        assert _call((), {"tags__name": "rust"}, negate=True) is None

        # Mutable list/set snapshotting inside both kwargs and nested Q trees!
        ids_kw = [data["books"][0].pk, data["books"][1].pk]
        qs_kw = W11Book.objects.filter(id__in=ids_kw)
        ids_kw.clear()
        assert len(list(qs_kw)) == 2
        # Verify replay via .query also sees the snapshotted tuple, not cleared list!
        qs_kw2 = W11Book.objects.filter(id__in=[data["books"][0].pk])
        src_list = [data["books"][0].pk, data["books"][2].pk]
        rng_list = [10, 20]
        qs_q_mut = W11Book.objects.filter(Q(id__in=src_list) & Q(score__range=rng_list))
        src_list.clear()
        rng_list[0] = 999
        assert [b.title for b in qs_q_mut] == ["Alpha_Guide 100%"]
        # Force query materialization on a fresh clone to validate snapshotted _native_ops replay.
        qs_q_mat = W11Book.objects.filter(Q(id__in=[data["books"][0].pk]) | Q(score__range=[20, 20]))
        mut_ids = [data["books"][0].pk]
        mut_rng = [20, 20]
        qs_q_replay = W11Book.objects.filter(Q(id__in=mut_ids) | Q(score__range=mut_rng))
        mut_ids.clear()
        mut_rng[:] = [999, 1000]
        assert "IN" in str(qs_q_replay.query)
        assert [b.pk for b in qs_q_replay] == [b.pk for b in qs_q_mat]
        assert len(list(qs_kw2)) == 1


def _books_by_hidden_count(alias, method, ordering):
    books = W11Book.objects.using(alias).filter(author_id__gte=OuterRef("pk"))
    ranked = getattr(books, method)(tally=models.Count("tags"))
    chosen = ranked.order_by(ordering, "pk").values("pk")[:1]
    return (
        W11Author.objects.using(alias)
        .annotate(chosen=Subquery(chosen))
        .order_by("pk")
        .values_list("chosen", flat=True)
    )


def _build_all_native_parity_cases(data: dict):
    org1, org2, _ = data["orgs"]
    dept1, _, _ = data["depts"]
    a1, a2, _, _ = data["authors"]
    acc1, acc2 = data["accounts"]
    b1, b2, b3, _ = data["books"]
    d1, d2, d3 = data["dates"]
    dt1, dt2, dt3 = data["dts"]
    u_b1, u_b2 = data["uids"]

    return [
        # 1. Nested Q trees, OR, ~Q, ~~Q, De Morgan, exclude(Q), mixed args+kwargs, empty Q.
        lambda a: W11Book.objects.using(a).filter(Q(published=True) | Q(score__gte=30)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~Q(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~~Q(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~Q(score=10)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~(Q(score=10) | Q(score=20))).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~(Q(score=10) & Q(published=True))).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Q(published=True) & ~(Q(score__lt=15) | Q(score__isnull=True))
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(Q(score=10) | Q(score=30)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(~Q(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Q(score__gte=20) | Q(score__isnull=True), published=False
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Q(published=True) | Q(score__gte=30), ~Q(title__startswith="beta")
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(Q()).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~Q()).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(Q()).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(Q(), Q(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(Q() | Q(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~Q() | Q(published=True)).values_list("title", flat=True),
        # 2. Multi-hop forward-FK chains (2-hop, 3-hop, self-referential) positive + negated + OR!
        lambda a: W11Book.objects.using(a).filter(author__department__name="Engineering").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author__department__organization__name="Acme Corp").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__name__icontains="labs"
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__rank__range=(10, 30)
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__uid=org1.uid
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__in=[org1, org2]
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__isnull=True
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__isnull=False
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            author__department__isnull=True
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(
            backup_author__department__organization__name="Beta Labs"
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            ~Q(backup_author__department__name="Operations")
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Q(backup_author__department__organization__active=True) | Q(title="DeltaDraft")
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Q(author__department__organization__active=True) & ~Q(backup_author__department=dept1)
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(category__parent__name="Mid").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(category__parent__parent__name="Root").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(category__parent__parent__name="Root").values_list("title", flat=True),
        # Shadowed field name `gt` on related model vs `author_id__gte` + `to_field` FK.
        lambda a: W11Book.objects.using(a).filter(author__gt=100).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_id__gte=0).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_by_code=a1).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_by_code__in=[a1, a2]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_by_code__department__name="Engineering").values_list("title", flat=True),
        # Chained multi-hop filters reusing already-attached joins.
        lambda a: W11Book.objects.using(a).filter(
            author__department__organization__active=True
        ).filter(author__department__name__startswith="Eng").values_list("title", flat=True),
        # 3. All 15 standard lookups + LIKE wildcard escaping.
        lambda a: W11Book.objects.using(a).filter(title__exact="beta manual").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__iexact="BETA MANUAL").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__contains="_Guide").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__contains="100%").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__contains="\\Final").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__icontains="gamma").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__startswith="Alpha_").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__istartswith="delta").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__endswith="100%").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(title__iendswith="draft").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(title__icontains="alpha").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__gt=10, score__lt=30).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__gte=10, score__lte=20).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__range=(10, 20)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(score__range=(10, 20)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(~Q(score__range=[15, 35])).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(rating__range=(3, 4.5)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__isnull=True).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__isnull=False).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(meta__isnull=True).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(raw_blob__isnull=True).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score=None).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(score=None).values_list("title", flat=True),
        # 4. Rich types: UUID, Date, DateTime, Decimal, FileField, in containers (empty / None / set / frozenset).
        lambda a: W11Book.objects.using(a).filter(uid=u_b1).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(uid__in=[u_b1, u_b2]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(account=acc1).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(account__in=[acc1, acc2]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(pub_date=d1).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(pub_date__range=(d1, d2)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(created_at__gte=dt2).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(created_at__range=(dt1, dt3)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(price__range=(Decimal("15.00"), Decimal("30.00"))).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(price__gte=20).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(attachment__startswith="docs/").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(id__in=[]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(id__in=[]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__in=[None]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(score__in=[None]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__in=[10, None]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(score__in=[10, None]).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(Q(id__in=[]) | Q(id__in=frozenset([b1.pk, b3.pk]))).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(id__in={b1.pk, b2.pk}).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).exclude(backup_author__department__id__in=[]).values_list("title", flat=True),
        lambda a: _books_by_hidden_count(a, "alias", "tally"),
        lambda a: _books_by_hidden_count(a, "annotate", F("tally").asc(nulls_last=True)),
    ]


@pytest.mark.parametrize("relation", ["author", "author_by_code", "author_by_code__in"])
def test_filter_replay_keeps_the_original_related_key_on_delete(relation):
    data = _seed_dataset()
    first, second = data["authors"][:2]
    expected = [book.pk for book in data["books"][1:]]
    with stochelo.patch_django():
        value = (first,) if relation.endswith("__in") else first
        books = W11Book.objects.filter(**{relation: value})
        assert books._query is None
        first.pk, first.code = second.pk, second.code
        books.annotate(total=models.Count("tags")).delete()
    assert list(W11Book.objects.values_list("pk", flat=True)) == expected


def test_reverse_filter_replay_preserves_cascade_targets():
    data = _seed_dataset()
    first, second = data["books"][:2]
    with stochelo.patch_django():
        authors = W11Author.objects.filter(books=first)
        first.pk = second.pk
        authors.extra(where=["1=1"]).delete()
    assert list(W11Author.objects.values_list("pk", flat=True)) == [
        author.pk for author in data["authors"][1:]
    ]
    assert list(W11Book.objects.values_list("pk", flat=True)) == [
        book.pk for book in data["books"][1:]
    ]


@pytest.mark.parametrize("kind", ["q", "nested", "subquery", "field", "value", "expression"])
def test_filter_replay_keeps_the_original_predicate_on_update(kind):
    from django.test.utils import CaptureQueriesContext

    data = _seed_dataset()
    first = data["books"][0]
    condition = Q(score=10) | Q(score=100)
    authors = W11Author.objects.filter(pk=first.author_id)
    field = F("score")
    value = Value(10)
    with stochelo.patch_django():
        with CaptureQueriesContext(connection) as queries:
            if kind == "q":
                books = W11Book.objects.filter(condition)
            elif kind == "nested":
                books = W11Book.objects.filter(condition & Q(published=True))
            elif kind == "subquery":
                books = W11Book.objects.filter(author__in=authors)
            elif kind == "field":
                books = W11Book.objects.filter(score=field, score__lt=15)
            elif kind == "value":
                books = W11Book.objects.filter(score=value)
            else:
                books = W11Book.objects.filter(score=field + 0, score__lt=15)
            assert books._query is None
            condition.negate()
            authors.query.clear_where()
            field.name = "small_rank"
            value.value = 20
            target = books.extra(where=["1=1"])
        assert len(queries) == 0
        assert target.update(title="changed") == 1
    assert list(W11Book.objects.filter(title="changed").values_list("pk", flat=True)) == [first.pk]


@pytest.mark.parametrize("kind", ["model", "list", "q"])
def test_grouped_filter_replay_keeps_the_original_rows(kind):
    data = _seed_dataset()
    first, second = data["authors"][:2]
    scores = [10]
    predicate = Q(score=10)
    with stochelo.patch_django():
        books = W11Book.objects.annotate(total=models.Count("tags"))
        if kind == "model":
            books = books.filter(author=first, total__gte=0)
        elif kind == "list":
            books = books.filter(score__in=scores, total__gte=0)
        else:
            books = books.filter(predicate, total__gte=0)
        first.pk = second.pk
        scores[0] = 20
        predicate.add(Q(score=20), Q.OR)
        assert books.update(title="changed") == 1
    assert list(W11Book.objects.filter(title="changed").values_list("pk", flat=True)) == [
        data["books"][0].pk
    ]


@pytest.mark.parametrize("source", ["native", "query", "exists"])
def test_filter_replay_preserves_subquery_scope_without_calling_custom_clone(source):
    class CustomClone(models.QuerySet):
        def _clone(self):
            if getattr(self, "ready", False):
                return self.model.objects.all()
            return super()._clone()

    data = _seed_dataset()
    with stochelo.patch_django():
        authors = CustomClone(W11Author).filter(pk=data["authors"][0].pk)
        if source == "query":
            authors = CustomClone(W11Author, query=authors.query)
        if source == "exists":
            authors = authors.filter(pk=OuterRef("author_id"))
        authors.ready = True
        if source == "exists":
            books = W11Book.objects.filter(Exists(authors))
        else:
            books = W11Book.objects.filter(author__in=authors)
        assert list(books.values_list("pk", flat=True)) == [data["books"][0].pk]
        authors.query.clear_where()
        assert books.extra(where=["1=1"]).update(title="changed") == 1
    assert list(W11Book.objects.filter(title="changed").values_list("pk", flat=True)) == [
        data["books"][0].pk
    ]


def test_negated_exists_filter_replay_copies_the_inner_query():
    data = _seed_dataset()
    with stochelo.patch_django():
        first = data["authors"][0]
        match = Exists(W11Author.objects.filter(pk=first.pk).filter(pk=OuterRef("author_id")))
        books = W11Book.objects.filter(~match)
        match.query.clear_where()
        assert books.extra(where=["1=1"]).update(title="changed") == 3
    assert W11Book.objects.get(pk=data["books"][0].pk).title == data["books"][0].title


@pytest.mark.parametrize("method", ["annotate", "alias"])
@pytest.mark.parametrize("kind", ["field", "value", "when", "exists", "condition"])
def test_annotation_replay_uses_the_initial_expression_for_writes(method, kind):
    from django.test.utils import CaptureQueriesContext

    data = _seed_dataset()
    field = F("score")
    amount = Value(5)
    condition = Q(score=10)
    scores = [10]
    first = data["books"][0]
    with stochelo.patch_django():
        with CaptureQueriesContext(connection) as queries:
            if kind == "field":
                expression, expected = field, 10
            elif kind == "value":
                expression, expected = field + amount, 15
            elif kind == "when":
                expression = models.Case(models.When(condition, then=1), default=Value(0))
                expected = 1
            elif kind == "exists":
                expression = Exists(
                    W11Author.objects.filter(pk=first.author_id).filter(pk=OuterRef("author_id"))
                )
                expected = True
            else:
                expression, expected = Q(score__in=scores), True
            grouped = W11Book.objects.annotate(total=models.Count("tags"))
            books = getattr(grouped, method)(target=expression).filter(target=expected)
            assert books._query is None
            if kind == "exists":
                expression.query.clear_where()
            if kind == "field":
                field.name = "small_rank"
            amount.value = 15
            condition.negate()
            scores.clear()
        assert len(queries) == 0
        assert books.update(title="changed") == 1
    assert list(W11Book.objects.filter(title="changed").values_list("pk", flat=True)) == [first.pk]


@pytest.mark.parametrize("kind", ["count", "default", "join"])
def test_annotation_replay_keeps_join_filters_and_aggregate_defaults(kind):
    data = _seed_dataset()
    default = Value(0)
    condition = Q(tags__name=data["tags"][0].name)
    with stochelo.patch_django():
        if kind == "join":
            books = W11Book.objects.alias(
                matching=FilteredRelation("tags", condition=condition)
            ).filter(matching__isnull=False)
        elif kind == "default":
            books = W11Book.objects.annotate(total=models.Sum("score", default=default)).filter(
                total=0
            )
        else:
            books = W11Book.objects.annotate(
                total=models.Count("tags", filter=condition)
            ).filter(total__gt=0)
        assert books._query is None
        default.value = 20
        condition.negate()
        restored = books.extra(where=["1=1"])
        expected = data["books"][3:] if kind == "default" else data["books"][:2]
        assert list(restored.order_by("pk").values_list("pk", flat=True)) == [
            book.pk for book in expected
        ]


@pytest.mark.parametrize(
    "kind", ["field", "joined", "alias", "annotation", "aggregate", "correlated", "transform"]
)
def test_exact_subquery_requires_a_single_row_slice_before_sql(kind):
    from django.db.models.functions import Length
    from django.test.utils import CaptureQueriesContext, register_lookup

    data = _seed_dataset()
    with stochelo.patch_django(), register_lookup(models.CharField, Length):
        books = W11Book.objects.all()
        inner = books.filter(pk=data["books"][0].pk).values("pk")
        lookup = "pk"
        if kind == "joined":
            lookup, inner = "author__gt", inner[:2]
        elif kind == "annotation":
            books = books.annotate(points=F("score"))
            lookup, inner = "points__exact", inner[:0]
        elif kind == "aggregate":
            books = books.annotate(total=models.Count("tags"))
            lookup = "total"
        elif kind == "correlated":
            inner = books.filter(pk=OuterRef("pk")).values("pk")
        elif kind == "transform":
            lookup = "title__length"
        rhs = Subquery(inner)
        if kind == "alias":
            books = books.alias(ref=rhs)
            rhs = F("ref")
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(ValueError, match="must be limited to one result using slicing"):
                if kind == "joined":
                    books.exclude(Q(**{lookup: rhs}))
                else:
                    books.filter(**{lookup: rhs})
        assert len(queries) == 0


@pytest.mark.parametrize(
    "operation",
    [
        lambda books: books.filter(missing=1),
        lambda books: books.exclude(author__missing=1),
        lambda books: books.filter(score__gt=None),
        lambda books: books.filter(pk=Subquery(W11Book.objects.values("pk"))),
        lambda books: books.order_by("missing"),
        lambda books: books.values("missing"),
        lambda books: books.values_list("missing", flat=True),
        lambda books: books.alias(more=F("missing")),
        lambda books: books.annotate(total=models.Sum("missing")),
        lambda books: books.alias(joined=FilteredRelation("missing")),
    ],
)
def test_deferred_outer_references_validate_before_sql(operation):
    from django.core.exceptions import FieldError
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        with pytest.raises((FieldError, ValueError)) as expected:
            operation(W11Book.objects.annotate(ref=OuterRef("pk")))
        with stochelo.patch_django():
            books = W11Book.objects.annotate(ref=OuterRef("pk"))
            with pytest.raises(type(expected.value)) as actual:
                operation(books)
            assert actual.value.args == expected.value.args
            assert books._query is None
    assert len(queries) == 0
    assert not stochelo.is_installed()


@pytest.mark.parametrize(
    "operation",
    [
        lambda books: books.filter(Q(pk=OuterRef("pk")) & Q(missing=1)),
        lambda books: books.annotate(ref=OuterRef("pk"), second=F("missing")),
        lambda books: books.order_by(OuterRef("pk"), "missing"),
    ],
)
def test_mixed_outer_reference_checks_local_fields(operation):
    from django.core.exceptions import FieldError

    with stochelo.patch_django():
        with pytest.raises(FieldError, match="missing"):
            operation(W11Book.objects.all())


@pytest.mark.parametrize("shape", ["mixed", "nested", "alias"])
def test_correlated_update_uses_the_original_filter_value(shape):
    calls = []

    class Rank:
        def __int__(self):
            calls.append(1)
            return 9 + len(calls)

    _clear_tables()
    rows = W11Organization.objects
    rows.create(name="first", rank=10)
    rows.create(name="second", rank=11)
    with stochelo.patch_django():
        if shape == "mixed":
            inner = rows.filter(pk=OuterRef("pk"), rank=Rank())
        elif shape == "nested":
            inner = rows.filter(Q(pk=OuterRef("pk")) & (Q(rank__range=(Rank(), 10)) | Q(rank=0)))
        else:
            inner = rows.alias(ref=OuterRef("pk")).filter(pk=F("ref"), rank__in=[Rank()])
        assert len(calls) == 1
        assert rows.filter(Exists(inner)).update(name="selected") == 1

    assert list(rows.order_by("rank").values_list("name", flat=True)) == ["selected", "second"]
    assert len(calls) == 1


def test_correlated_filter_clones_keep_independent_conditions():
    calls = []

    class Name:
        def __str__(self):
            calls.append(1)
            return "first" if len(calls) == 1 else "second"

    _clear_tables()
    rows = W11Organization.objects
    first = rows.create(name="first", rank=10)
    rows.create(name="second", rank=11)
    with stochelo.patch_django():
        inner = rows.alias(ref=OuterRef("pk")).filter(name=Name(), pk=F("ref"))
        other = inner.filter(rank=11)
        same = inner.filter(rank=10)
        assert not rows.filter(Exists(other)).exists()
        assert rows.filter(Exists(same)).get().pk == first.pk
        retained = rows.filter(Exists(inner))

    assert retained.get().pk == first.pk
    assert len(calls) == 1


def test_correlated_filter_validation_preserves_native_execution():
    _clear_tables()
    rows = W11Organization.objects
    first = rows.create(name="first", rank=10)
    rows.create(name="second", rank=11)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        inner = rows.alias(ref=OuterRef("pk")).filter(pk=F("ref"), rank=10)
        assert list(rows.filter(Exists(inner)).values_list("pk", flat=True)) == [first.pk]
        stats = stochelo.get_telemetry()
        assert stats.native_executions == 1
        assert stats.fallback_executions == 0


@pytest.mark.parametrize("shape", ["direct", "mixed", "alias", "replaced", "field"])
def test_filtered_relation_outer_reference_rejects_writes_before_sql(shape):
    from django.test.utils import CaptureQueriesContext

    data = _seed_dataset()
    with stochelo.patch_django():
        books = W11Book.objects.all()
        name = "score" if shape == "field" else "ref"
        key = OuterRef("pk") if shape in ("direct", "mixed") else F(name)
        relation = FilteredRelation("author", condition=Q(author__pk=key))
        if shape == "mixed":
            books = books.annotate(ref=OuterRef("pk"), matched=relation)
        else:
            if shape == "field":
                books = books.values("pk")
            if shape == "replaced":
                books = books.alias(ref=F("author_id"))
            if shape != "direct":
                books = books.annotate(**{name: OuterRef("pk")})
            books = books.alias(matched=relation)
        authors = W11Author.objects.filter(Exists(books.filter(matched__isnull=False)))
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(ValueError, match="reference to an outer query"):
                authors.update(gt=2)
        assert len(queries) == 0
    assert list(W11Author.objects.order_by("pk").values_list("gt", flat=True)) == [
        author.gt for author in data["authors"]
    ]


def test_filtered_relation_can_use_a_local_condition_in_a_correlated_query():
    data = _seed_dataset()
    with stochelo.patch_django():
        inner = W11Book.objects.annotate(
            ref=OuterRef("pk"),
            matched=FilteredRelation("author", condition=Q(author__active=True)),
        ).filter(matched__pk=F("ref"))
        authors = W11Author.objects.filter(Exists(inner))
        assert authors._query is None
        assert list(authors.order_by("pk")) == data["authors"][::2]


@pytest.mark.parametrize("kind", ["plain", "arithmetic", "aggregate", "alias"])
def test_correlated_having_groups_outer_refs(kind):
    from django.db import OperationalError
    from django.test.utils import CaptureQueriesContext

    _seed_dataset()

    def read():
        books = W11Book.objects.annotate(
            tally=models.Count("tags", filter=Q(author_id=OuterRef("pk")))
        )
        limit = OuterRef("gt")
        if kind == "arithmetic":
            limit = limit + 1
        elif kind == "aggregate":
            limit = limit + models.Count("id")
        elif kind == "alias":
            books = books.alias(ceiling=limit)
            limit = F("ceiling")
        inner = books.filter(tally__lt=limit)
        try:
            return list(W11Author.objects.filter(Exists(inner)).order_by("pk"))
        except OperationalError as exc:
            return str(exc)

    expected = read()
    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        assert read() == expected
    group_by = queries[-1]["sql"].split(" GROUP BY ", 1)[1].split(" HAVING ", 1)[0]
    assert '"stochelo_w11_author"."gt"' in group_by


def test_valid_deferred_outer_reference_stays_native():
    data = _seed_dataset()
    with stochelo.patch_django():
        inner = W11Book.objects.annotate(ref=OuterRef("pk")).order_by("pk").values("ref")[:1]
        assert inner._query is None
        authors = W11Author.objects.annotate(book_ref=Subquery(inner))
        assert authors._query is None
        assert list(authors.order_by("pk").values_list("book_ref", flat=True)) == [
            author.pk for author in data["authors"]
        ]


def test_exact_subquery_allows_offset_and_wrapped_results():
    data = _seed_dataset()
    first, second = data["books"][:2]
    with stochelo.patch_django():
        ids = W11Book.objects.order_by("pk").values("pk")
        selected = W11Book.objects.filter(pk=Subquery(ids[1:3][:1]))
        assert selected._query is None
        assert selected.get().pk == second.pk
        one = ids.filter(pk=first.pk)
        wrapped = Subquery(one, output_field=models.IntegerField())
        assert W11Book.objects.get(pk=wrapped).pk == first.pk
        assert W11Book.objects.filter(pk__gt=Subquery(one)).count() == 3
        assert W11Book.objects.filter(pk__in=Subquery(ids)).count() == 4


@pytest.mark.parametrize("source", ["none", "slice", "empty_in", "correlated"])
def test_excluding_a_statically_empty_scalar_subquery_keeps_rows(source):
    data = _seed_dataset()
    first = data["books"][0]
    with stochelo.patch_django():
        books = W11Book.objects.all()
        if source == "none":
            inner = books.none()
        elif source == "slice":
            inner = books[:0]
        elif source == "empty_in":
            inner = books.filter(pk__in=[])
        else:
            inner = books.filter(pk=OuterRef("pk"), pk__in=[])
        scalar = Subquery(inner.values("pk")[:1])
        assert books.exclude(pk__gt=scalar).count() == 4
        assert books.annotate(ref=scalar).filter(ref__isnull=True).count() == 0
        assert books.filter(pk=first.pk).exclude(pk=scalar + 0).update(title="changed") == 1
        missing = Subquery(books.filter(pk=-1).values("pk")[:1])
        assert books.exclude(pk__gt=missing).count() == 0
    assert W11Book.objects.get(pk=first.pk).title == "changed"


@pytest.mark.parametrize("kind", ["group", "sort", "combine", "wrap"])
def test_empty_scalar_subquery_uses_django_expression_semantics(kind):
    from django.db.models.functions import Coalesce

    _seed_dataset()

    def read():
        books = W11Book.objects.all()
        scalar = Subquery(books.none().values("pk")[:1])
        if kind == "group":
            return list(
                books.annotate(ref=scalar, total=models.Count("tags"))
                .exclude(total__gt=F("ref"))
                .values_list("pk", flat=True)
            )
        if kind == "sort":
            return list(books.annotate(ref=scalar).order_by("ref", "pk").values_list("pk", flat=True))
        expr = (
            Coalesce(scalar + 0, Value(1))
            if kind == "combine"
            else models.ExpressionWrapper(scalar, output_field=models.IntegerField())
        )
        return list(books.annotate(ref=expr).values_list("pk", "ref"))

    expected = read()
    with stochelo.patch_django():
        assert read() == expected


def test_empty_scalar_subquery_still_projects_null_natively():
    data = _seed_dataset()
    with stochelo.patch_django():
        scalar = Subquery(W11Book.objects.none().values("pk")[:1])
        projected = W11Book.objects.annotate(ref=scalar).values_list("pk", "ref")
        assert projected._query is None
        assert list(projected) == [(book.pk, None) for book in data["books"]]


def test_rust_filter_parity_sqlite():
    data = _seed_dataset("default")
    for fn in _build_all_native_parity_cases(data):
        _assert_parity(fn, "default", require_native=True)


def test_custom_lookup_invalidation_ordering_and_fallbacks():
    data = _seed_dataset("default")
    org1 = data["orgs"][0]
    b1 = data["books"][0]

    # 1. Runtime class lookup registration on base AND 2-hop target invalidates cleanly & resumes after unregister!
    class AlwaysFalseGt(Lookup):
        lookup_name = "gt"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    with stochelo.patch_django():
        assert list(W11Book.objects.filter(score__gt=5).values_list("title", flat=True)) == [
            "Alpha_Guide 100%",
            "beta manual",
            "GAMMA Notes\\Final",
        ]
        assert list(
            W11Book.objects.filter(author__department__organization__rank__gt=5).values_list(
                "title", flat=True
            )
        ) == ["Alpha_Guide 100%", "beta manual"]

    models.IntegerField.register_lookup(AlwaysFalseGt)
    try:
        stock_local = list(W11Book.objects.filter(score__gt=5).values_list("title", flat=True))
        stock_3hop = list(
            W11Book.objects.filter(author__department__organization__rank__gt=5).values_list(
                "title", flat=True
            )
        )
        with stochelo.patch_django():
            native_local = list(W11Book.objects.filter(score__gt=5).values_list("title", flat=True))
            native_3hop = list(
                W11Book.objects.filter(author__department__organization__rank__gt=5).values_list(
                    "title", flat=True
                )
            )
            # Non-overridden lookups (like exact) still execute natively!
            stochelo.reset_telemetry()
            assert list(W11Book.objects.filter(score=10).values_list("title", flat=True)) == [
                "Alpha_Guide 100%"
            ]
            assert stochelo.get_telemetry().fallback_executions == 0
        assert native_local == stock_local == []
        assert native_3hop == stock_3hop == []
    finally:
        models.IntegerField._unregister_lookup(AlwaysFalseGt)

    # After unregistering, both base and 3-hop fast paths recover with fallback_executions == 0!
    for _ in range(2):
        _assert_parity(
            lambda a: W11Book.objects.using(a).filter(score__gt=5).values_list("title", flat=True),
            "default",
        )
        _assert_parity(
            lambda a: W11Book.objects.using(a)
            .filter(author__department__organization__rank__gt=5)
            .values_list("title", flat=True),
            "default",
        )

    # 2. Instance-level lookup registration forces clean fallback.
    score_field = W11Book._meta.get_field("score")
    score_field.register_lookup(AlwaysFalseGt)
    try:
        with stochelo.patch_django():
            assert list(W11Book.objects.filter(score__gt=5)) == []
    finally:
        score_field._unregister_lookup(AlwaysFalseGt)
        score_field.__dict__.pop("instance_lookups", None)
    _assert_parity(
        lambda a: W11Book.objects.using(a).filter(score__gt=5).values_list("title", flat=True),
        "default",
    )

    # 3. Runtime Meta.ordering mutation on target model refreshes schema cleanly.
    orig_ord = list(W11Organization._meta.ordering)
    try:
        W11Organization._meta.ordering = ["-name"]
        _assert_parity(
            lambda a: W11Book.objects.using(a)
            .filter(author__department__organization__name="Acme Corp")
            .values_list("title", flat=True),
            "default",
        )
    finally:
        W11Organization._meta.ordering = orig_ord

    # 4. USE_TZ=False with naive datetime works natively!
    naive_dt1 = datetime.datetime(2026, 1, 1, 0, 0)
    naive_dt2 = datetime.datetime(2026, 4, 1, 0, 0)
    with override_settings(USE_TZ=False):
        _assert_parity(
            lambda a: W11Book.objects.using(a)
            .filter(created_at__range=(naive_dt1, naive_dt2))
            .values_list("title", flat=True),
            "default",
        )

    # 5. Clean fallbacks (Q.XOR, F(), Subquery, Exists, reverse FK, M2M, FilteredRelation, JSONField).
    fallback_parity_cases = [
        lambda a: W11Book.objects.using(a).filter(Q(published=True) ^ Q(score__gte=20)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(W11CustomQ(published=True)).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score=F("small_rank") * 2).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            id__in=Subquery(W11Book.objects.using(a).filter(published=True).values("id"))
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(
            Exists(W11Tag.objects.using(a).filter(books=OuterRef("pk"), name="django"))
        ).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(tags__name="django").values_list("title", flat=True),
        lambda a: W11Author.objects.using(a).filter(books__score=10).values_list("name", flat=True),
        lambda a: W11Book.objects.using(a)
        .annotate(eng_auth=FilteredRelation("author", condition=Q(author__active=True)))
        .filter(eng_auth__gt=100)
        .values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(meta__kind="guide").values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(small_rank=999999).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score=True).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_id__gt=0).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(author_id__gt=100).values_list("title", flat=True),
        lambda a: W11Book.objects.using(a).filter(score__in=(x for x in [10, 30])).values_list("title", flat=True),
    ]
    for fn in fallback_parity_cases:
        _assert_parity(fn, "default", require_native=False)

    # 6. Exact Django exceptions preserved.
    with stochelo.patch_django():
        with pytest.raises(TypeError):
            W11Book.objects.filter(_connector="OR")
        with pytest.raises(TypeError):
            W11Book.objects.filter(_negated=True)
        with pytest.raises(ValueError):
            list(W11Book.objects.filter(score__isnull=1))
        with pytest.raises(ValueError):
            list(W11Book.objects.filter(score__gt=None))
        with pytest.raises(ValueError):
            list(W11Book.objects.filter(author=W11Author(name="Unsaved", code="unsaved")))
        with pytest.raises(ValueError):
            list(W11Book.objects.filter(author=org1))
        with pytest.raises(ValueError):
            list(W11Book.objects.filter(author_by_code=W11Author(name="Unsaved", code="auth-1")))
        with pytest.raises(TypeError):
            W11Book.objects.all()[:1].filter(Q(id=b1.pk))


def test_rust_filter_parity_sqlite_unified():
    with tempfile.TemporaryDirectory(prefix="stochelo_w11_sqlite_") as tmp:
        db_file = os.path.join(tmp, "w11.sqlite3")
        _register_alias("w11_u_sqlite", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
        _register_alias("w11_s_sqlite", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
        try:
            sconn = connections["w11_s_sqlite"]
            with sconn.schema_editor() as ed:
                for m in _ALL_MODELS:
                    ed.create_model(m)
            data = _seed_dataset("w11_s_sqlite")
            for fn in _build_all_native_parity_cases(data):
                _assert_parity(
                    fn,
                    "w11_u_sqlite",
                    stock_alias="w11_s_sqlite",
                    require_native=True,
                )
        finally:
            stochelo.close_direct_connections()
            _unregister_alias("w11_u_sqlite")
            _unregister_alias("w11_s_sqlite")


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_rust_filter_parity_postgres18_and_unified():
    pg_base = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
    }
    _register_alias("w11_pg_stock", {"ENGINE": "django.db.backends.postgresql", **pg_base})
    _register_alias("w11_pg_unified", {"ENGINE": "stochelo.backends.postgresql", **pg_base})
    try:
        sconn = connections["w11_pg_stock"]
        with sconn.cursor() as cur:
            for m in reversed(_ALL_MODELS):
                cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
            cur.execute('DROP TABLE IF EXISTS "stochelo_w11_book_tags" CASCADE')
        with sconn.schema_editor() as ed:
            for m in _ALL_MODELS:
                ed.create_model(m)

        data = _seed_dataset("w11_pg_stock")
        cases = _build_all_native_parity_cases(data)

        # Live PostgreSQL 18 (standard Django backend + patched ORM)
        for fn in cases:
            _assert_parity(fn, "w11_pg_stock", require_native=True)

        # Live PostgreSQL 18 Unified (direct Rust wire driver!)
        for fn in cases:
            _assert_parity(
                fn,
                "w11_pg_unified",
                stock_alias="w11_pg_stock",
                require_native=True,
            )

        # Verify direct wire execution actively serves Q trees, multi-hop FKs, text, range, UUID!
        org1 = data["orgs"][0]
        d1, d2, _ = data["dates"]
        dt1, _, dt3 = data["dts"]
        u_b1 = data["uids"][0]
        wire_cases = [
            lambda a: W11Book.objects.using(a).filter(Q(published=True) | Q(score__gte=30)).values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(author__department__organization__name__icontains="acme").values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).exclude(backup_author__department__organization__name="Beta Labs").values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(score__range=(10, 20)).values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(uid=u_b1).values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(pub_date__range=(d1, d2)).values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(created_at__range=(dt1, dt3)).values_list("title", flat=True),
            lambda a: W11Book.objects.using(a).filter(author__department__organization=org1).values_list("title", flat=True),
        ]
        for fn in wire_cases:
            _assert_parity(
                fn,
                "w11_pg_unified",
                stock_alias="w11_pg_stock",
                require_native=True,
                require_wire=True,
            )
    finally:
        stochelo.close_direct_connections()
        try:
            with connections["w11_pg_stock"].cursor() as cur:
                for m in reversed(_ALL_MODELS):
                    cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
                cur.execute('DROP TABLE IF EXISTS "stochelo_w11_book_tags" CASCADE')
        except Exception:
            pass
        _unregister_alias("w11_pg_stock")
        _unregister_alias("w11_pg_unified")


@pytest.mark.parametrize("lookup", ["exact", "in", "range"])
def test_retained_queryset_reuses_prepared_filter(lookup):
    calls = []

    class Rank(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    _clear_tables()
    rows = W11Organization.objects
    first = rows.create(name="first", rank=10)
    second = rows.create(name="second", rank=11)
    value = Rank(9)
    rhs = {"exact": value, "in": [value], "range": [value, 10]}[lookup]
    with stochelo.patch_django():
        selected = rows.filter(**{f"rank__{lookup}": rhs})
        assert list(selected.values_list("pk", flat=True)) == [first.pk]

    assert selected.update(name="chosen") == 1
    assert rows.get(pk=first.pk).name == "chosen"
    assert rows.get(pk=second.pk).name == "second"
    assert calls == [9]


def test_get_reuses_filter_prepared_by_django():
    calls = []

    class Rank:
        def __int__(self):
            calls.append(1)
            return 9 + len(calls)

    _clear_tables()
    rows = W11Organization.objects
    first = rows.create(name="first", rank=10)
    rows.create(name="second", rank=11)
    with stochelo.patch_django():
        assert rows.get(rank=Rank()).pk == first.pk
    assert len(calls) == 1


def test_integer_subclass_conversion_for_writes_and_filters():
    class Rank(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + 10

    _clear_tables()
    original = W11Organization.objects.create(name="original", rank=1)
    calls = []
    with stochelo.patch_django():
        rows = W11Organization.objects
        other = rows.create(name="other", rank=Rank(1))
        assert calls == [1]
        assert rows.get(rank=Rank(1)).pk == other.pk
        assert calls == [1, 1]
        assert rows.filter(rank__in=[Rank(1)]).update(rank=Rank(2)) == 1
        assert calls == [1, 1, 1, 2]
        other.refresh_from_db()
        assert other.rank == 12
        other.rank = Rank(3)
        other.save(update_fields=["rank"])
        assert calls == [1, 1, 1, 2, 3]

    assert list(W11Organization.objects.values_list("pk", "rank")) == [
        (original.pk, 1),
        (other.pk, 13),
    ]


def test_fast_filter_text_int_choices_and_uuid_strings():
    class TitleChoice(models.TextChoices):
        ALPHA = "Alpha_Guide 100%", "Alpha"
        BETA = "beta_notes", "Beta"

    class ScoreChoice(models.IntegerChoices):
        TEN = 10, "Ten"
        TWENTY = 20, "Twenty"

    data = _seed_dataset("default")
    u_b1 = data["uids"][0]
    u_org1 = data["orgs"][0].uid
    from django.core.exceptions import ValidationError

    cases = [
        lambda a: W11Book.objects.using(a).filter(title=TitleChoice.ALPHA),
        lambda a: W11Book.objects.using(a).filter(title__in=[TitleChoice.ALPHA, TitleChoice.BETA]),
        lambda a: W11Book.objects.using(a).filter(title__icontains=TitleChoice.BETA),
        lambda a: W11Book.objects.using(a).filter(score=ScoreChoice.TEN),
        lambda a: W11Book.objects.using(a).filter(score__in=[ScoreChoice.TEN, ScoreChoice.TWENTY]),
        lambda a: W11Book.objects.using(a).filter(uid=str(u_b1)),
        lambda a: W11Book.objects.using(a).filter(uid__in=[str(u_b1)]),
        lambda a: W11Book.objects.using(a).filter(author__department__organization__name=u_org1),
    ]
    for fn in cases:
        _assert_parity(fn, "default", require_native=True)

    import stochelo.patch as sp
    orig_bnf = sp.build_native_filter
    calls = 0

    def _counting_bnf(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_bnf(*args, **kwargs)

    sp.build_native_filter = _counting_bnf
    try:
        with stochelo.patch_django():
            for fn in cases:
                list(fn("default"))
        assert calls == 0
    finally:
        sp.build_native_filter = orig_bnf

    with stochelo.patch_django():
        with pytest.raises(ValidationError):
            list(W11Book.objects.filter(uid="not-a-valid-uuid"))

