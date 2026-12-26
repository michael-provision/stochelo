import asyncio
import copy
from decimal import Decimal
import json
import os
import statistics
import time
import uuid
import xml.etree.ElementTree

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-fast-prefetch-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import Count, Prefetch, QuerySet, prefetch_related_objects
from django.test.utils import CaptureQueriesContext
from django.utils.functional import cached_property
import pytest

import stochelo
from stochelo._native import (
    attach_prefetch_forward_fk,
    attach_prefetch_m2m,
    attach_prefetch_reverse_fk,
    attach_prefetch_reverse_o2o,
    extract_unique_nonnull_attr,
)


class W16Publisher(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_publisher"
        ordering = ["id"]


class W16Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_tag"
        ordering = ["id"]


class W16Club(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_club"
        ordering = ["id"]


class W16Author(models.Model):
    name = models.CharField(max_length=64)
    home_pub = models.ForeignKey(
        W16Publisher, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    pub_by_code = models.ForeignKey(
        W16Publisher,
        to_field="code",
        on_delete=models.SET_NULL,
        null=True,
        related_name="coded_authors",
    )
    publishers = models.ManyToManyField(
        W16Publisher, through="W16Contract", related_name="writers"
    )
    tags = models.ManyToManyField(W16Tag, related_name="authors")
    clubs = models.ManyToManyField(
        W16Club, through="W16Membership", related_name="members"
    )

    @cached_property
    def cached_books(self):
        return list(self.books.all())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_author"
        ordering = ["id"]


class W16Contract(models.Model):
    author = models.ForeignKey(W16Author, db_constraint=False, on_delete=models.CASCADE)
    publisher = models.ForeignKey(
        W16Publisher, to_field="code", db_constraint=False, on_delete=models.CASCADE
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_contract"


class W16Membership(models.Model):
    author = models.ForeignKey(W16Author, on_delete=models.CASCADE)
    club = models.ForeignKey(W16Club, on_delete=models.CASCADE)
    role = models.CharField(max_length=32, default="member")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_membership"
        ordering = ["id"]


class W16Profile(models.Model):
    author = models.OneToOneField(W16Author, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_profile"
        ordering = ["id"]


class W16ActiveBookManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(active=True)


class W16Book(models.Model):
    author = models.ForeignKey(W16Author, on_delete=models.CASCADE, related_name="books")
    publisher = models.ForeignKey(
        W16Publisher, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    title = models.CharField(max_length=96)
    pages = models.IntegerField(default=100)
    active = models.BooleanField(default=True)

    objects = W16ActiveBookManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_book"
        ordering = ["id"]


class W16Review(models.Model):
    book = models.ForeignKey(W16Book, on_delete=models.CASCADE, related_name="reviews")
    score = models.IntegerField(default=5)
    note = models.CharField(max_length=96)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_review"
        ordering = ["id"]


class W16Award(models.Model):
    author = models.ForeignKey(W16Author, on_delete=models.CASCADE, related_name="awards")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_award"
        ordering = ["id"]


class W16UuidOrg(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_uuid_org"
        ordering = ["name"]


class W16UuidRole(models.Model):
    code = models.CharField(primary_key=True, max_length=32)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_uuid_role"
        ordering = ["code"]


class W16UuidMember(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org = models.ForeignKey(
        W16UuidOrg, on_delete=models.CASCADE, related_name="members", null=True
    )
    handle = models.CharField(max_length=64)
    roles = models.ManyToManyField(W16UuidRole, related_name="members")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_uuid_member"
        ordering = ["handle"]


W16_MODELS = [
    W16Publisher,
    W16Tag,
    W16Club,
    W16Author,
    W16Membership,
    W16Contract,
    W16Profile,
    W16Book,
    W16Review,
    W16Award,
    W16UuidOrg,
    W16UuidRole,
    W16UuidMember,
]

W16_TABLES_DROP_ORDER = [
    "stochelo_w16_review",
    "stochelo_w16_award",
    "stochelo_w16_book",
    "stochelo_w16_profile",
    "stochelo_w16_contract",
    "stochelo_w16_membership",
    "stochelo_w16_author_tags",
    "stochelo_w16_author",
    "stochelo_w16_club",
    "stochelo_w16_tag",
    "stochelo_w16_publisher",
    "stochelo_w16_uuid_member_roles",
    "stochelo_w16_uuid_member",
    "stochelo_w16_uuid_role",
    "stochelo_w16_uuid_org",
]


def _register_db_alias(alias: str, cfg: dict) -> None:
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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_db_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn._close()
            conn.connection = None
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _pg_base_cfg(engine: str) -> dict:
    cfg = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _seed_w16_graph(alias: str) -> dict:
    p1 = W16Publisher.objects.using(alias).create(name="NorthPress", code="NP")
    p2 = W16Publisher.objects.using(alias).create(name="SouthPress", code="SP")
    p3 = W16Publisher.objects.using(alias).create(name="EmptyPress", code="EP")

    t1 = W16Tag.objects.using(alias).create(slug="rust", label="Rust")
    t2 = W16Tag.objects.using(alias).create(slug="sql", label="SQL")
    t3 = W16Tag.objects.using(alias).create(slug="lean", label="Lean")

    c1 = W16Club.objects.using(alias).create(name="GuildAlpha")
    c2 = W16Club.objects.using(alias).create(name="GuildBeta")

    a1 = W16Author.objects.using(alias).create(name="Ada", home_pub=p1, pub_by_code=p1)
    a2 = W16Author.objects.using(alias).create(name="Grace", home_pub=p2, pub_by_code=p2)
    a3 = W16Author.objects.using(alias).create(name="Ken", home_pub=None, pub_by_code=None)

    a1.tags.set([t1, t2])
    a2.tags.set([t2, t3])

    # Explicit through table including duplicate (author, club) pair for a1 -> c1
    W16Membership.objects.using(alias).bulk_create(
        [
            W16Membership(author=a1, club=c1, role="founder"),
            W16Membership(author=a1, club=c2, role="advisor"),
            W16Membership(author=a1, club=c1, role="emeritus"),
            W16Membership(author=a2, club=c2, role="member"),
        ]
    )

    # Profile exists for a1 and a2, intentionally missing for a3
    W16Profile.objects.using(alias).create(author=a1, bio="Ada bio")
    W16Profile.objects.using(alias).create(author=a2, bio="Grace bio")

    b1 = W16Book.all_objects.using(alias).create(
        author=a1, publisher=p1, title="Systems", pages=300, active=True
    )
    b2 = W16Book.all_objects.using(alias).create(
        author=a1, publisher=None, title="DraftHidden", pages=120, active=False
    )
    b3 = W16Book.all_objects.using(alias).create(
        author=a1, publisher=p2, title="Kernels", pages=240, active=True
    )
    b4 = W16Book.all_objects.using(alias).create(
        author=a2, publisher=p2, title="Compilers", pages=410, active=True
    )

    W16Review.objects.using(alias).bulk_create(
        [
            W16Review(book=b1, score=5, note="Top"),
            W16Review(book=b1, score=4, note="Solid"),
            W16Review(book=b3, score=5, note="Crisp"),
            W16Review(book=b4, score=3, note="Dense"),
        ]
    )
    W16Award.objects.using(alias).bulk_create(
        [
            W16Award(author=a1, title="Gold"),
            W16Award(author=a2, title="Silver"),
        ]
    )

    org1 = W16UuidOrg.objects.using(alias).create(name="OrgA")
    org2 = W16UuidOrg.objects.using(alias).create(name="OrgB")
    r_eng = W16UuidRole.objects.using(alias).create(code="eng", label="Engineer")
    r_lead = W16UuidRole.objects.using(alias).create(code="lead", label="Lead")
    m1 = W16UuidMember.objects.using(alias).create(org=org1, handle="alice")
    m2 = W16UuidMember.objects.using(alias).create(org=org1, handle="bob")
    m3 = W16UuidMember.objects.using(alias).create(org=None, handle="solo")
    m1.roles.set([r_eng, r_lead])
    m2.roles.set([r_eng])

    return {
        "publishers": [p1, p2, p3],
        "authors": [a1, a2, a3],
        "books": [b1, b2, b3, b4],
        "orgs": [org1, org2],
        "members": [m1, m2, m3],
    }


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w16") / "w16_prefetch.sqlite3"
    std_alias = "w16_sqlite_std"
    uni_alias = "w16_sqlite_uni"
    _register_db_alias(
        std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)}
    )
    _register_db_alias(
        uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)}
    )
    conn = connections[std_alias]
    with conn.schema_editor() as editor:
        for mdl in W16_MODELS:
            editor.create_model(mdl)
    seeded = _seed_w16_graph(std_alias)
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.fixture(scope="module")
def pg_aliases():
    uni_alias = "w16_pg_uni"
    std_alias = "w16_pg_std"
    _register_db_alias(uni_alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            for tbl in W16_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as editor:
        for mdl in W16_MODELS:
            editor.create_model(mdl)
    seeded = _seed_w16_graph(uni_alias)
    _register_db_alias(std_alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in W16_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_db_alias(std_alias)
            _unregister_db_alias(uni_alias)


def test_prefetch_partition_respects_descriptors():
    from stochelo._native import partition_uncached_prefetch

    class Parent:
        calls = 0

        @property
        def picked(self):
            self.calls += 1
            return "value"

        @cached_property
        def lazy(self):
            pytest.fail("prefetch should not evaluate cached properties")

    parent = Parent()
    assert partition_uncached_prefetch([parent], 2, "picked") == ([], ["value"])
    assert parent.calls == 1
    parent.__dict__["picked"] = "stale"
    assert partition_uncached_prefetch([parent], 2, "picked") == ([], ["value"])
    assert parent.calls == 2
    assert partition_uncached_prefetch([parent], 2, "lazy", True) == ([parent], [])
    parent.lazy = ["first", "second"]
    assert partition_uncached_prefetch([parent], 2, "lazy", True, True) == ([], parent.lazy)


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_prefetch_preserves_destination_error(request, aliases, monkeypatch):
    standard, native, _ = request.getfixturevalue(aliases)
    calls = []

    def unavailable(author):
        calls.append(author.pk)
        raise ValueError("destination unavailable")

    monkeypatch.setattr(W16Author, "selection", property(unavailable), raising=False)

    def read(alias):
        lookup = Prefetch("home_pub", to_attr="selection")
        return list(W16Author.objects.using(alias).order_by("id").prefetch_related(lookup))

    with pytest.raises(ValueError, match="destination unavailable"):
        read(standard)
    expected = list(calls)
    calls.clear()
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="destination unavailable"):
            read(native)
    assert calls == expected


def test_pipelined_prefetch_reads_destination_once(pg_aliases, monkeypatch):
    standard, native, _ = pg_aliases
    calls = []

    def selection(author):
        calls.append(author.pk)
        return None

    monkeypatch.setattr(W16Author, "selection", property(selection), raising=False)

    def read(alias):
        calls.clear()
        authors = W16Author.objects.using(alias).order_by("pk")
        list(authors.prefetch_related("clubs", "pub_by_code", Prefetch("home_pub", to_attr="selection")))
        return list(calls)

    expected = read(standard)
    assert len(expected) == len(set(expected)) > 0
    with stochelo.patch_django(), stochelo.direct_driver():
        assert read(native) == expected


def test_rust_fast_prefetch_helpers_direct():
    class DummyState:
        def __init__(self):
            self.fields_cache = {}

    class DummyObj:
        def __init__(self, **kw):
            self._state = DummyState()
            for k, v in kw.items():
                setattr(self, k, v)

        @property
        def computed_id(self):
            return self.id

    # 1. extract_unique_nonnull_attr: int, str, UUID, Decimal, mixed, property fallback
    int_objs = [DummyObj(id=3), DummyObj(id=None), DummyObj(id=1), DummyObj(id=3), DummyObj(id=2)]
    assert extract_unique_nonnull_attr(int_objs, "id") == [3, 1, 2]
    assert extract_unique_nonnull_attr(int_objs, "computed_id") == [3, 1, 2]

    str_objs = [DummyObj(k="b"), DummyObj(k="a"), DummyObj(k=None), DummyObj(k="b")]
    assert extract_unique_nonnull_attr(str_objs, "k") == ["b", "a"]

    u1, u2 = uuid.uuid4(), uuid.uuid4()
    uuid_objs = [DummyObj(u=u1), DummyObj(u=None), DummyObj(u=u2), DummyObj(u=u1)]
    assert extract_unique_nonnull_attr(uuid_objs, "u") == [u1, u2]

    mixed_objs = [DummyObj(v=1), DummyObj(v=Decimal("1.0")), DummyObj(v=2), DummyObj(v=True)]
    assert extract_unique_nonnull_attr(mixed_objs, "v") == [1, 2]
    assert extract_unique_nonnull_attr([], "id") == []

    # 2. attach_prefetch_reverse_fk with to_attr, callable factory, and duplicate parents
    p1 = DummyObj(id=10)
    p1_dup = DummyObj(id=10)
    p2 = DummyObj(id=20)
    p_none = DummyObj(id=None)
    c1 = DummyObj(id=1, pid=10)
    c2 = DummyObj(id=2, pid=10)
    c3 = DummyObj(id=3, pid=None)

    attach_prefetch_reverse_fk([p1, p2, p_none], [c1, c2, c3], "id", "pid", "kids", "kids_list", None)
    assert p1.kids_list == [c1, c2]
    assert p2.kids_list == []
    assert p_none.kids_list == []

    # Duplicate parents must receive independent lists (no aliasing)
    attach_prefetch_reverse_fk(
        [p1, p1_dup], [c1, c2], "id", "pid", "kids", "dup_kids", None
    )
    assert p1.dup_kids == [c1, c2]
    assert p1_dup.dup_kids == [c1, c2]
    assert p1.dup_kids is not p1_dup.dup_kids

    c2._state.fields_cache["parent"] = p1
    attach_prefetch_reverse_fk(
        [p1, p2, p1_dup], [c1, c2, c3], "id", "pid", "kids", "linked", None,
        back_link_name="parent",
    )
    assert c1._state.fields_cache["parent"] is p1_dup
    assert c2._state.fields_cache["parent"] is p1
    assert "parent" not in c3._state.fields_cache

    # Callable factory mode
    attach_prefetch_reverse_fk(
        [p1, p2], [c1, c2], "id", "pid", "kids", None, lambda parent, lst: (parent.id, lst)
    )
    assert p1._prefetched_objects_cache["kids"] == (10, [c1, c2])
    assert p2._prefetched_objects_cache["kids"] == (20, [])

    # 3. attach_prefetch_forward_fk & reverse_o2o with UUID keys + missing/None
    t_a = DummyObj(uid=u1, label="first")
    t_a_dup = DummyObj(uid=u1, label="second")
    src1 = DummyObj(target_uid=u1)
    src2 = DummyObj(target_uid=u2)
    src_null = DummyObj(target_uid=None)

    attach_prefetch_forward_fk(
        [src1, src2, src_null],
        [t_a, t_a_dup],
        "target_uid",
        "uid",
        "target",
        None,
        reverse_cache_name="rev_src",
    )
    assert src1._state.fields_cache["target"] is t_a
    assert t_a._state.fields_cache["rev_src"] is src1
    assert src2._state.fields_cache["target"] is None
    assert src_null._state.fields_cache["target"] is None

    o2o_p1 = DummyObj(uid=u1)
    o2o_p2 = DummyObj(uid=u2)
    o2o_child = DummyObj(owner_uid=u1)
    attach_prefetch_reverse_o2o(
        [o2o_p1, o2o_p2], [o2o_child], "uid", "owner_uid", "detail", None, child_back_link_name="owner"
    )
    assert o2o_p1._state.fields_cache["detail"] is o2o_child
    assert o2o_child._state.fields_cache["owner"] is o2o_p1
    assert "detail" in o2o_p2._state.fields_cache
    assert o2o_p2._state.fields_cache["detail"] is None

    # 4. attach_prefetch_m2m with pair_rows preserving order AND duplicate pairs
    mp1 = DummyObj(id=1)
    mp2 = DummyObj(id=2)
    mp_none = DummyObj(id=None)
    mc1 = DummyObj(code="x")
    mc2 = DummyObj(code="y")
    pairs = [(1, "y"), (1, "x"), (1, "y"), (2, "missing"), (None, "x")]
    attach_prefetch_m2m(
        [mp1, mp2, mp_none],
        [mc1, mc2],
        pairs,
        "id",
        "code",
        "items",
        "m2m_items",
        None,
        None,
    )
    assert mp1.m2m_items == [mc2, mc1, mc2]
    assert mp2.m2m_items == []
    assert mp_none.m2m_items == []


def test_install_uninstall_explain_method():
    assert not stochelo.is_installed()
    orig_explain = QuerySet.__dict__["explain"]
    with stochelo.patch_django():
        assert QuerySet.__dict__["explain"] is not orig_explain
    assert QuerySet.__dict__["explain"] is orig_explain


def _run_prefetch_equivalence_suite(alias: str, *, use_direct_driver: bool) -> dict:
    def _exec() -> dict:
        # 1. Reverse FK (default manager filters active=True) + count/filter on prefetched QS
        authors_rev = list(W16Author.objects.using(alias).prefetch_related("books").order_by("id"))
        rev_titles = []
        rev_counts = []
        with CaptureQueriesContext(connections[alias]) as ctx_zero:
            for a in authors_rev:
                bks = list(a.books.all())
                rev_titles.append((a.name, [b.title for b in bks]))
                rev_counts.append(a.books.count())
                for b in bks:
                    assert b.author.name == a.name
        assert len(ctx_zero) == 0

        # Subsequent .filter() on prefetched reverse FK hits DB with exact parent filter
        ada_big = list(authors_rev[0].books.filter(pages__gte=250).values_list("title", flat=True))

        # 2. Forward FK (including NULL FK + non-PK to_field FK)
        books_fwd = list(
            W16Book.all_objects.using(alias)
            .prefetch_related("author", "publisher")
            .order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_fwd:
            fwd_rows = [
                (b.title, b.author.name, b.publisher.name if b.publisher is not None else None)
                for b in books_fwd
            ]
        assert len(ctx_fwd) == 0

        authors_code = list(
            W16Author.objects.using(alias).prefetch_related("pub_by_code").order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_code:
            code_rows = [
                (a.name, a.pub_by_code.name if a.pub_by_code is not None else None)
                for a in authors_code
            ]
        assert len(ctx_code) == 0

        # 3. Reverse O2O (including missing profile cached as sentinel -> 0 extra queries!)
        authors_o2o = list(W16Author.objects.using(alias).prefetch_related("profile").order_by("id"))
        o2o_rows = []
        with CaptureQueriesContext(connections[alias]) as ctx_o2o:
            for a in authors_o2o:
                try:
                    o2o_rows.append((a.name, a.profile.bio, a.profile.author.name))
                except W16Profile.DoesNotExist:
                    o2o_rows.append((a.name, None, None))
        assert len(ctx_o2o) == 0

        # 4. Auto M2M + Explicit-through M2M (preserving duplicate through rows!)
        authors_m2m = list(
            W16Author.objects.using(alias).prefetch_related("tags", "clubs").order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_m2m:
            m2m_tags = [(a.name, [t.slug for t in a.tags.all()]) for a in authors_m2m]
            m2m_clubs = [(a.name, [c.name for c in a.clubs.all()]) for a in authors_m2m]
            m2m_tag_counts = [a.tags.count() for a in authors_m2m]
        assert len(ctx_m2m) == 0
        # Subsequent .filter() on prefetched M2M
        ada_rust_tags = list(authors_m2m[0].tags.filter(slug="rust").values_list("slug", flat=True))

        # 5. Custom Prefetch(queryset=...) + to_attr (including cached_property to_attr) + select_related
        authors_custom = list(
            W16Author.objects.using(alias)
            .prefetch_related(
                Prefetch(
                    "books",
                    queryset=W16Book.all_objects.using(alias)
                    .select_related("publisher")
                    .order_by("-pages"),
                    to_attr="all_books_desc",
                ),
                Prefetch(
                    "books",
                    queryset=W16Book.objects.using(alias).filter(pages__gte=200),
                    to_attr="cached_books",
                ),
                Prefetch(
                    "profile",
                    to_attr="prof_attr",
                ),
            )
            .order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_cust:
            custom_rows = [
                (
                    a.name,
                    [
                        (b.title, b.publisher.name if b.publisher else None)
                        for b in a.all_books_desc
                    ],
                    [b.title for b in a.cached_books],
                    a.prof_attr.bio if a.prof_attr is not None else None,
                )
                for a in authors_custom
            ]
        assert len(ctx_cust) == 0

        # 6. Nested 3-hop prefetch_related (forward & reverse chains)
        pubs_3hop = list(
            W16Publisher.objects.using(alias)
            .prefetch_related("authors__books__reviews", "authors__tags")
            .order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_3hop:
            three_hop = [
                (
                    p.name,
                    [
                        (
                            a.name,
                            [t.slug for t in a.tags.all()],
                            [
                                (b.title, [r.score for r in b.reviews.all()])
                                for b in a.books.all()
                            ],
                        )
                        for a in p.authors.all()
                    ],
                )
                for p in pubs_3hop
            ]
        assert len(ctx_3hop) == 0

        # 7. Multi-lookup prefetch_related (triggers PG pipelined batch when direct driver active)
        authors_multi = list(
            W16Author.objects.using(alias)
            .prefetch_related("books", "awards", "tags", "profile", "home_pub")
            .order_by("id")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_multi:
            multi_rows = [
                (
                    a.name,
                    a.home_pub.name if a.home_pub else None,
                    [b.title for b in a.books.all()],
                    [aw.title for aw in a.awards.all()],
                    [t.slug for t in a.tags.all()],
                    a.profile.bio if hasattr(a, "profile") else None,
                )
                for a in authors_multi
            ]
        assert len(ctx_multi) == 0

        # 8. Rich UUID + string PK reverse FK, forward FK, and M2M
        orgs_uuid = list(
            W16UuidOrg.objects.using(alias)
            .prefetch_related("members__roles")
            .order_by("name")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_uuid:
            uuid_rows = [
                (
                    o.name,
                    [(m.handle, [r.code for r in m.roles.all()]) for m in o.members.all()],
                )
                for o in orgs_uuid
            ]
        assert len(ctx_uuid) == 0

        members_fwd_uuid = list(
            W16UuidMember.objects.using(alias).prefetch_related("org").order_by("handle")
        )
        with CaptureQueriesContext(connections[alias]) as ctx_uuid_fwd:
            uuid_fwd = [
                (m.handle, m.org.name if m.org is not None else None)
                for m in members_fwd_uuid
            ]
        assert len(ctx_uuid_fwd) == 0

        # 9. Empty parent list + deepcopy + re-prefetch via prefetch_related_objects
        empty_res = list(W16Author.objects.using(alias).none().prefetch_related("books", "tags"))
        copied_author = copy.deepcopy(authors_rev[0])
        copied_books = list(copied_author.books.all())
        with CaptureQueriesContext(connections[alias]) as ctx_repref:
            prefetch_related_objects(authors_rev, "books")
        assert len(ctx_repref) == 0

        return {
            "rev_titles": rev_titles,
            "rev_counts": rev_counts,
            "ada_big": ada_big,
            "fwd_rows": fwd_rows,
            "code_rows": code_rows,
            "o2o_rows": o2o_rows,
            "m2m_tags": m2m_tags,
            "m2m_clubs": m2m_clubs,
            "m2m_tag_counts": m2m_tag_counts,
            "ada_rust_tags": ada_rust_tags,
            "custom_rows": custom_rows,
            "three_hop": three_hop,
            "multi_rows": multi_rows,
            "uuid_rows": uuid_rows,
            "uuid_fwd": uuid_fwd,
            "empty_len": len(empty_res),
            "copied_books": [b.title for b in copied_books],
        }

    if use_direct_driver:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            res = _exec()
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, snap
            assert snap.native_executions > 0, snap
            return res
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        res = _exec()
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, snap
        assert snap.native_executions > 0, snap
        return res


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_prefetch_reads_parent_key_before_validating_child(request, aliases):
    from django.core.exceptions import FieldError, FieldFetchBlocked
    from django.db.models.fetch_modes import FETCH_RAISE

    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        authors = W16Author.objects.using(alias).defer("home_pub").select_related("home_pub")
        qs = W16Publisher.objects.using(alias).filter(code="NP").fetch_mode(FETCH_RAISE)
        qs = qs.prefetch_related(Prefetch("coded_authors", queryset=authors))
        with pytest.raises(FieldFetchBlocked):
            qs.defer("code").get()
        with pytest.raises(FieldError):
            qs.get()

    scenario(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup", ["authors", "pub_by_code", "profile"])
def test_prefetch_respects_blocked_link_fields(request, aliases, lookup):
    from django.core.exceptions import FieldFetchBlocked
    from django.db.models.fetch_modes import FETCH_RAISE

    standard, native, _ = request.getfixturevalue(aliases)

    def parents(alias, *, selected=False, empty=False):
        if lookup == "authors":
            qs = W16Publisher.objects.using(alias).filter(code="NP").prefetch_related("writers")
            target, key = W16Author, "home_pub"
        else:
            qs = W16Author.objects.using(alias).filter(name="Ada")
            if lookup == "profile":
                target, key = W16Profile, "author"
            else:
                target, key = W16Publisher, "code"
        child = target.objects.using(alias).fetch_mode(FETCH_RAISE)
        if not selected:
            child = child.defer(key)
        if empty:
            child = child.filter(pk__lt=0)
        return qs.prefetch_related(Prefetch(lookup, queryset=child, to_attr="selected"))

    def read(row):
        return row.selected[0] if lookup == "authors" else row.selected

    def scenario(alias):
        with pytest.raises(FieldFetchBlocked):
            parents(alias).get()
        assert read(parents(alias, selected=True).get()).pk
        assert not parents(alias, empty=True).get().selected

    async def async_scenario(alias):
        with pytest.raises(FieldFetchBlocked):
            await parents(alias).aget()
        assert read(await parents(alias, selected=True).aget()).pk
        assert not (await parents(alias, empty=True).aget()).selected

    scenario(standard)
    asyncio.run(async_scenario(standard))
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)
        asyncio.run(async_scenario(native))


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup", ["authors", "tags", "clubs"])
def test_prefetch_manager_inherits_parent_fetch_mode(request, aliases, lookup):
    from django.core.exceptions import FieldFetchBlocked
    from django.db.models.fetch_modes import FETCH_ONE, FETCH_RAISE

    standard, native, _ = request.getfixturevalue(aliases)

    def parents(alias):
        if lookup == "authors":
            qs = W16Publisher.objects.using(alias).filter(code="NP")
        else:
            qs = W16Author.objects.using(alias).filter(name="Ada")
        return qs.fetch_mode(FETCH_RAISE).prefetch_related(lookup)

    def check_children(parent, child):
        cached = list(getattr(parent, lookup).all())
        assert cached[0]._state.fetch_mode is FETCH_ONE
        assert child._state.fetch_mode is FETCH_RAISE
        with pytest.raises(FieldFetchBlocked):
            getattr(child, "label" if lookup == "tags" else "name")

    def scenario(alias):
        parent = parents(alias).get()
        child = getattr(parent, lookup).only("id").order_by("id").first()
        check_children(parent, child)

    async def async_scenario(alias):
        parent = await parents(alias).aget()
        child = await getattr(parent, lookup).only("id").order_by("id").afirst()
        check_children(parent, child)

    scenario(standard)
    asyncio.run(async_scenario(standard))
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)
        asyncio.run(async_scenario(native))


@pytest.mark.parametrize(
    "key", ["home_pub__id", "home_pub__pk", "pub_by_code__code"]
)
def test_combined_target_key_ordering(pg_aliases, key):
    stock, unified, _ = pg_aliases

    def queries(alias):
        authors = W16Author.objects.using(alias).order_by()
        rows = authors.filter(name="Ada").union(authors.exclude(name="Ada"))
        keys = authors.values("name", "home_pub_id", "pub_by_code")
        return (
            rows.order_by(key, "name"),
            rows.values_list("name", flat=True).order_by(key, "name"),
            keys.union(keys.all()).order_by(key, "name"),
        )

    expected = [list(qs) for qs in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for qs, rows in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_in_bulk_missing_relation_key(pg_aliases):
    standard, native, _ = pg_aliases

    def contracts(alias):
        rows = W16Contract.objects.using(alias).filter(publisher_id="legacy")
        return rows.order_by("publisher_id").distinct("publisher")

    with transaction.atomic(using=standard):
        W16Contract.objects.using(standard).create(author_id=12345, publisher_id="legacy")
        with pytest.raises(W16Publisher.DoesNotExist):
            contracts(standard).in_bulk(field_name="publisher")
        transaction.set_rollback(True, using=standard)
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=native):
        W16Contract.objects.using(native).create(author_id=12345, publisher_id="legacy")
        with pytest.raises(W16Publisher.DoesNotExist):
            asyncio.run(contracts(native).ain_bulk(field_name="publisher"))
        transaction.set_rollback(True, using=native)


def test_combined_target_key_respects_to_field(pg_aliases):
    from django.db import DatabaseError

    stock, unified, _ = pg_aliases

    def read(alias):
        authors = W16Author.objects.using(alias).order_by().values("pub_by_code")
        with pytest.raises(DatabaseError, match="ORDER BY term"):
            list(authors.union(authors.all()).order_by("pub_by_code__pk"))

    read(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        read(unified)


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_combined_queries_preserve_first_parent(request, aliases, operation):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        publishers = W16Publisher.objects.using(alias)
        north = publishers.get(code="NP")
        south = publishers.get(code="SP")
        north.name = "edited"
        left = north.coded_authors.order_by()
        right = south.coded_authors.order_by()
        if operation == "intersection":
            right = W16Author.objects.using(alias).filter(name__in=["Ada", "Ken"]).order_by()
        combined = getattr(left, operation)(right).order_by("name")
        expected = ["Ada", "Grace"] if operation == "union" else ["Ada"]

        def read(authors):
            assert [author.name for author in authors] == expected
            assert authors[0].pub_by_code is north
            if len(authors) == 2:
                assert not W16Author._meta.get_field("pub_by_code").is_cached(authors[1])

        async def async_read():
            read([author async for author in combined.all()])

        authors = list(combined)
        with CaptureQueriesContext(connections[alias]) as queries:
            read(authors)
        assert len(queries) == 0
        asyncio.run(async_read())

    scenario(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup,field", [("authors", "home_pub"), ("coded_authors", "pub_by_code")])
def test_prefetched_reverse_filters_reuse_parent(request, aliases, lookup, field):
    standard, native, _ = request.getfixturevalue(aliases)

    def publishers(alias):
        return W16Publisher.objects.using(alias).filter(code="NP").prefetch_related(lookup)

    def sync_result(alias):
        parent = publishers(alias).get()
        parent.name = "edited"
        authors = getattr(parent, lookup).filter(name="Ada")
        author = authors.get()
        with CaptureQueriesContext(connections[alias]) as queries:
            assert getattr(author, field) is parent
        assert len(queries) == 0
        joined = authors.select_related(field).get()
        assert getattr(joined, field).name == "NorthPress"

    async def async_result(alias):
        parent = await publishers(alias).aget()
        parent.name = "edited"
        author = await getattr(parent, lookup).filter(name="Ada").aget()
        assert getattr(author, field) is parent
        deferred = await getattr(parent, lookup).only("name").aget()
        key = W16Author._meta.get_field(field).attname
        if django.VERSION < (6, 1):
            assert key not in deferred.get_deferred_fields()
            assert getattr(deferred, field) is parent
        else:
            assert key in deferred.get_deferred_fields()

    sync_result(standard)
    asyncio.run(async_result(standard))
    with stochelo.patch_django(), stochelo.direct_driver():
        sync_result(native)
        asyncio.run(async_result(native))


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("custom", [False, True])
def test_prefetch_duplicate_parent_backlinks(request, aliases, custom):
    standard, native, _ = request.getfixturevalue(aliases)

    def query(alias):
        lookup = Prefetch("books", to_attr="library") if custom else "books"
        return (
            W16Author.objects.using(alias)
            .filter(books__active=True)
            .order_by("id", "books__id")
            .prefetch_related(lookup)
        )

    def read(authors):
        assert [a.name for a in authors] == ["Ada", "Ada", "Grace"]
        books = [a.library if custom else list(a.books.all()) for a in authors]
        assert books[0][0] is books[1][0]
        assert all(book.author is authors[1] for book in books[0])
        assert books[2][0].author is authors[2]
        return [[b.title for b in group] for group in books]

    def sync_result(alias):
        authors = list(query(alias))
        with CaptureQueriesContext(connections[alias]) as queries:
            result = read(authors)
        assert len(queries) == 0
        return result

    async def async_result(alias):
        return read([author async for author in query(alias)])

    expected = sync_result(standard)
    assert expected == [["Systems", "Kernels"], ["Systems", "Kernels"], ["Compilers"]]
    assert asyncio.run(async_result(standard)) == expected
    with stochelo.patch_django(), stochelo.direct_driver():
        assert sync_result(native) == expected
        assert asyncio.run(async_result(native)) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup", ["home_pub", "profile"])
def test_prefetch_keeps_existing_annotation(request, aliases, lookup):
    standard, native, _ = request.getfixturevalue(aliases)
    target = W16Publisher if lookup == "home_pub" else W16Profile

    def authors(alias):
        empty = target.objects.using(alias).filter(pk__lt=0)
        return (
            W16Author.objects.using(alias)
            .annotate(selection=models.Value("kept"))
            .order_by("pk")
            .prefetch_related(Prefetch(lookup, queryset=empty, to_attr="selection"))
        )

    def snapshot(rows):
        return [(author.selection, getattr(getattr(author, lookup, None), "pk", None)) for author in rows]

    expected = snapshot(list(authors(standard)))
    assert expected[0][0] == "kept" and expected[0][1] is not None

    async def read():
        async with stochelo.aatomic(using=native):
            return snapshot(await stochelo.alist(authors(native)))

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = list(authors(native))
        with CaptureQueriesContext(connections[native]) as reads:
            assert snapshot(rows) == expected
        assert len(reads) == 0
        if aliases == "pg_aliases":
            assert asyncio.run(read()) == expected

    if django.VERSION >= (6, 1):
        from django.core.exceptions import FieldFetchBlocked

        with pytest.raises(FieldFetchBlocked):
            list(authors(standard).fetch_mode(models.FETCH_RAISE))
        with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(FieldFetchBlocked):
            list(authors(native).fetch_mode(models.FETCH_RAISE))


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("load_author", [True, False])
def test_nested_prefetch_only_runs_for_fetched_authors(request, aliases, load_author):
    standard, native, _ = request.getfixturevalue(aliases)

    def query(alias):
        books = W16Book.objects.using(alias)
        selected = books.filter(title="Kernels")
        authors = W16Author.objects.using(alias).prefetch_related(
            Prefetch("books", queryset=selected),
            Prefetch("books", queryset=selected, to_attr="chosen"),
        )
        rows = books.filter(title="Systems")
        if load_author:
            rows = rows.select_related("author")
        return rows.prefetch_related(Prefetch("author", queryset=authors))

    def scenario(alias):
        with transaction.atomic(using=alias):
            author = list(query(alias))[0].author
            results = (
                hasattr(author, "chosen"),
                [book.title for book in author.books.all()],
                author.books.all().update(pages=123),
                list(W16Book.objects.using(alias).filter(pages=123).values_list("title", flat=True)),
            )
            transaction.set_rollback(True, using=alias)
            return results

    async def async_result(alias):
        author = [book.author async for book in query(alias)][0]
        return hasattr(author, "chosen"), await author.books.acount()

    expected = scenario(standard)
    titles = ["Systems", "Kernels"] if load_author else ["Kernels"]
    assert expected == (not load_author, titles, len(titles), titles)
    expected_async = asyncio.run(async_result(standard))
    assert expected_async == (not load_author, len(titles))
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected
        assert asyncio.run(async_result(native)) == expected_async


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("field", ["profile", "books", "tags"])
@pytest.mark.parametrize("mixed", [True, False])
def test_nested_prefetch_respects_loaded_relations(request, aliases, field, mixed):
    standard, native, _ = request.getfixturevalue(aliases)
    target = {"profile": W16Profile, "books": W16Book, "tags": W16Tag}[field]
    back = "authors" if field == "tags" else "author"

    def scenario(alias):
        authors = W16Author.objects.using(alias).filter(name__in=["Ada", "Grace"])
        rows = list(authors)
        models.prefetch_related_objects(rows[:1] if mixed else rows, field)
        children = target.objects.using(alias).prefetch_related(Prefetch(back, to_attr="chosen"))
        models.prefetch_related_objects(rows, Prefetch(field, queryset=children))

        def has_selection(author):
            related = getattr(author, field)
            children = [related] if field == "profile" else list(related.all())
            assert children
            return {hasattr(child, "chosen") for child in children}

        return [has_selection(row) for row in rows]

    expected = scenario(standard)
    assert expected == [{False}, {mixed}]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("pipeline", [False, True])
def test_nested_to_attr_preserves_reverse_parent(request, aliases, pipeline):
    standard, native, _ = request.getfixturevalue(aliases)

    def publishers(alias):
        parents = W16Publisher.objects.using(alias)
        authors = W16Author.objects.using(alias).prefetch_related(
            Prefetch("home_pub", queryset=parents.filter(code="SP"), to_attr="selected")
        )
        qs = parents.filter(code__in=["NP", "SP"])
        if pipeline:
            qs = qs.prefetch_related("coded_authors")
        return qs.prefetch_related(Prefetch("authors", queryset=authors)).order_by("code")

    def read(rows):
        north, south = rows
        ada = list(north.authors.all())[0]
        grace = list(south.authors.all())[0]
        assert ada.selected is None
        assert grace.selected.code == "SP"
        assert grace.selected is not south
        assert ada.home_pub is north
        assert grace.home_pub is south

    def scenario(alias):
        rows = list(publishers(alias))
        with CaptureQueriesContext(connections[alias]) as queries:
            read(rows)
        assert len(queries) == 0

    async def async_scenario(alias):
        read([parent async for parent in publishers(alias)])

    scenario(standard)
    asyncio.run(async_scenario(standard))
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)
        asyncio.run(async_scenario(native))


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize("annotated", [False, True])
def test_related_clones_keep_nested_prefetch(request, aliases, many, annotated):
    standard, native, _ = request.getfixturevalue(aliases)

    def parents(alias):
        authors = W16Author.objects.using(alias).prefetch_related(
            Prefetch("books", to_attr="library")
        )
        if annotated:
            authors = authors.annotate(display=models.F("name"))
        if many:
            qs = W16Tag.objects.using(alias).filter(slug="sql")
        else:
            qs = W16Publisher.objects.using(alias).filter(code="NP")
        return qs.prefetch_related(Prefetch("authors", queryset=authors))

    def read(author):
        assert [book.title for book in author.library] == ["Systems", "Kernels"]
        if annotated:
            assert author.display == "Ada"

    def scenario(alias):
        parent = parents(alias).get()
        read(next(x for x in parent.authors.all() if x.name == "Ada"))
        filtered = parent.authors.filter(name="Ada")
        read(filtered.get())
        assert not hasattr(filtered.prefetch_related(None).get(), "library")

    async def async_scenario(alias):
        parent = await parents(alias).aget()
        read(await parent.authors.filter(name="Ada").afirst())

    scenario(standard)
    asyncio.run(async_scenario(standard))
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)
        asyncio.run(async_scenario(native))


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("mode", ["plain", "pipeline", "async"])
def test_prefetched_m2m_reuses_membership_for_chained_queries(request, aliases, mode):
    standard, native, _ = request.getfixturevalue(aliases)

    def related(alias):
        authors = W16Author.objects.using(alias).filter(name="Ada")
        if mode == "pipeline":
            return list(authors.prefetch_related("tags", "clubs"))[0].tags
        if mode == "async":
            async def read():
                return [row async for row in authors.prefetch_related("tags")][0]

            return asyncio.run(read()).tags
        return list(authors.prefetch_related("tags"))[0].tags

    def scenario(alias):
        tags = related(alias)
        with transaction.atomic(using=alias):
            results = (
                list(tags.filter(authors__name="Grace").values_list("slug", flat=True)),
                list(tags.exclude(authors__name="Grace").values_list("slug", flat=True)),
                list(tags.values_list("slug", "authors__name")),
                tags.aggregate(total=Count("authors")),
                list(tags.all().all().filter(authors__name="Grace").values_list("slug", flat=True)),
                tags.filter(authors__name="Grace").update(label="changed"),
                W16Tag.objects.using(alias).filter(label="changed").count(),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (
        [], ["rust", "sql"], [("rust", "Ada"), ("sql", "Ada")], {"total": 2}, ["sql"], 0, 0
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_explicit_through_model_shares_join_with_membership(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        authors = W16Author.objects.using(alias)
        club = models.Q(clubs__name="GuildAlpha")
        role = models.Q(w16membership__role="advisor")
        members = authors.filter(club)
        with transaction.atomic(using=alias):
            results = (
                list(authors.filter(club & role).values_list("name", flat=True)),
                list(authors.filter(role & club).values_list("name", flat=True)),
                list(members.filter(role).values_list("name", flat=True)),
                sorted(members.values_list("w16membership__role", flat=True)),
                sorted(authors.filter(role).values_list("clubs__name", flat=True)),
                members.aggregate(total=Count("w16membership")),
                authors.filter(club & role).update(name="changed"),
                authors.filter(name="changed").count(),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (
        [], [], ["Ada", "Ada"], ["emeritus", "founder"], ["GuildBeta"], {"total": 2}, 0, 0
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_filtered_membership_uses_one_through_row(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        authors = W16Author.objects.using(alias)
        tagged = authors.annotate(
            rust=models.FilteredRelation("tags", condition=models.Q(tags__slug="rust")),
            sql=models.FilteredRelation("tags", condition=models.Q(tags__slug="sql")),
        )
        members = authors.annotate(
            alpha=models.FilteredRelation("clubs", condition=models.Q(clubs__name="GuildAlpha"))
        )
        with transaction.atomic(using=alias):
            results = (
                tagged.filter(rust__isnull=False, sql__isnull=False).count(),
                tagged.filter(rust__isnull=False, tags__slug="sql").count(),
                tagged.filter(rust__isnull=False).filter(tags__slug="sql").count(),
                list(
                    members.filter(alpha__isnull=False)
                    .order_by("w16membership__role")
                    .values_list("alpha__name", "w16membership__role")
                ),
                members.filter(alpha__isnull=False, clubs__name="GuildBeta").update(name="changed"),
                authors.filter(name="changed").count(),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (0, 0, 1, [("GuildAlpha", "emeritus"), ("GuildAlpha", "founder")], 0, 0)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_m2m_uses_target_field_for_relation_values(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        publisher = W16Publisher.objects.using(alias).get(code="NP")
        rows = W16Author.objects.using(alias)
        with transaction.atomic(using=alias):
            W16Contract.objects.using(alias).create(author=rows.get(name="Ada"), publisher=publisher)
            results = (
                list(rows.values_list("publishers", flat=True)),
                list(rows.annotate(code=models.F("publishers")).values_list("code", flat=True)),
                rows.filter(publishers=publisher).count(),
                rows.filter(publishers="NP").count(),
                rows.filter(publishers__pk=publisher.pk).count(),
                rows.filter(publishers__in=[publisher.pk]).count(),
                rows.filter(publishers=publisher.pk).update(name="changed"),
                rows.filter(name="changed").count(),
                rows.filter(publishers__in=["NP"]).update(name="changed"),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (["NP", None, None], ["NP", None, None], 1, 1, 1, 0, 0, 0, 1)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_filtered_relations_preserve_target_field(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        authors = W16Author.objects.using(alias)
        publishers = W16Publisher.objects.using(alias)
        north = publishers.get(code="NP")
        with transaction.atomic(using=alias):
            for name, code in (("Ada", "NP"), ("Grace", "SP")):
                W16Contract.objects.using(alias).create(author=authors.get(name=name), publisher_id=code)
            rows = authors.annotate(
                contracted=models.FilteredRelation(
                    "publishers", condition=models.Q(publishers__name="NorthPress")
                ),
                coded=models.FilteredRelation(
                    "pub_by_code", condition=models.Q(pub_by_code__name="NorthPress")
                ),
            )
            results = (
                list(rows.values_list("contracted", "coded")),
                list(rows.annotate(code=models.F("contracted")).values_list("code", flat=True)),
                rows.filter(contracted=north).count(),
                rows.filter(coded__in=["NP"]).count(),
                rows.filter(contracted__pk=north.pk).count(),
                rows.filter(contracted=north.pk).update(name="changed"),
                rows.filter(coded=north.pk).update(name="changed"),
                list(authors.filter(name="changed").values_list("name", flat=True)),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (
        [("NP", "NP"), (None, None), (None, None)], ["NP", None, None], 1, 1, 1, 0, 0, []
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_m2m_retains_stored_keys_for_missing_targets(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)

    def scenario(alias):
        with transaction.atomic(using=alias):
            authors = W16Author.objects.using(alias)
            publishers = W16Publisher.objects.using(alias)
            contracts = W16Contract.objects.using(alias)
            contracts.create(author=authors.get(name="Grace"), publisher_id="legacy")
            contracts.create(author_id=12345, publisher_id="NP")
            legacy = authors.filter(publishers="legacy")
            combined = legacy | authors.filter(w16contract__publisher_id="legacy")
            results = (
                list(authors.values_list("publishers__code", flat=True)),
                list(publishers.filter(code="NP").values_list("writers", "writers__pk")),
                publishers.filter(writers__isnull=False).count(),
                publishers.aggregate(total=Count("writers")),
                list(combined.values_list("publishers__pk", flat=True)),
                legacy.filter(publishers__pk__isnull=True).update(name="matched"),
                authors.filter(publishers__code="legacy").update(name="changed"),
                publishers.filter(writers=12345).update(name="changed"),
                list(publishers.filter(name="changed").values_list("code", flat=True)),
            )
            transaction.set_rollback(True, using=alias)
            return results

    expected = scenario(standard)
    assert expected == (
        [None, "legacy", None], [(12345, 12345)], 1, {"total": 1}, [], 1, 1, 1, ["NP"]
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == expected


def test_fast_prefetch_equivalence_sqlite(sqlite_aliases):
    std_alias, uni_alias, _ = sqlite_aliases

    # Stock Django baseline
    stock_res = None
    with stochelo.patch_django():
        pass
    assert not stochelo.is_installed()
    # Run directly on stock Django
    authors_rev = list(W16Author.objects.using(std_alias).prefetch_related("books").order_by("id"))
    assert [(a.name, [b.title for b in a.books.all()]) for a in authors_rev] == [
        ("Ada", ["Systems", "Kernels"]),
        ("Grace", ["Compilers"]),
        ("Ken", []),
    ]

    # Compare stock vs stochelo (standard & unified SQLite)
    # Run stock helper without stochelo patch
    def run_stock(alias: str) -> dict:
        authors_rev = list(W16Author.objects.using(alias).prefetch_related("books").order_by("id"))
        rev_titles = [(a.name, [b.title for b in a.books.all()]) for a in authors_rev]
        rev_counts = [a.books.count() for a in authors_rev]
        ada_big = list(authors_rev[0].books.filter(pages__gte=250).values_list("title", flat=True))
        books_fwd = list(
            W16Book.all_objects.using(alias).prefetch_related("author", "publisher").order_by("id")
        )
        fwd_rows = [
            (b.title, b.author.name, b.publisher.name if b.publisher is not None else None)
            for b in books_fwd
        ]
        authors_code = list(
            W16Author.objects.using(alias).prefetch_related("pub_by_code").order_by("id")
        )
        code_rows = [
            (a.name, a.pub_by_code.name if a.pub_by_code is not None else None)
            for a in authors_code
        ]
        authors_o2o = list(W16Author.objects.using(alias).prefetch_related("profile").order_by("id"))
        o2o_rows = []
        for a in authors_o2o:
            try:
                o2o_rows.append((a.name, a.profile.bio, a.profile.author.name))
            except W16Profile.DoesNotExist:
                o2o_rows.append((a.name, None, None))
        authors_m2m = list(
            W16Author.objects.using(alias).prefetch_related("tags", "clubs").order_by("id")
        )
        m2m_tags = [(a.name, [t.slug for t in a.tags.all()]) for a in authors_m2m]
        m2m_clubs = [(a.name, [c.name for c in a.clubs.all()]) for a in authors_m2m]
        m2m_tag_counts = [a.tags.count() for a in authors_m2m]
        ada_rust_tags = list(authors_m2m[0].tags.filter(slug="rust").values_list("slug", flat=True))
        authors_custom = list(
            W16Author.objects.using(alias)
            .prefetch_related(
                Prefetch(
                    "books",
                    queryset=W16Book.all_objects.using(alias)
                    .select_related("publisher")
                    .order_by("-pages"),
                    to_attr="all_books_desc",
                ),
                Prefetch(
                    "books",
                    queryset=W16Book.objects.using(alias).filter(pages__gte=200),
                    to_attr="cached_books",
                ),
                Prefetch("profile", to_attr="prof_attr"),
            )
            .order_by("id")
        )
        custom_rows = [
            (
                a.name,
                [(b.title, b.publisher.name if b.publisher else None) for b in a.all_books_desc],
                [b.title for b in a.cached_books],
                a.prof_attr.bio if a.prof_attr is not None else None,
            )
            for a in authors_custom
        ]
        pubs_3hop = list(
            W16Publisher.objects.using(alias)
            .prefetch_related("authors__books__reviews", "authors__tags")
            .order_by("id")
        )
        three_hop = [
            (
                p.name,
                [
                    (
                        a.name,
                        [t.slug for t in a.tags.all()],
                        [(b.title, [r.score for r in b.reviews.all()]) for b in a.books.all()],
                    )
                    for a in p.authors.all()
                ],
            )
            for p in pubs_3hop
        ]
        authors_multi = list(
            W16Author.objects.using(alias)
            .prefetch_related("books", "awards", "tags", "profile", "home_pub")
            .order_by("id")
        )
        multi_rows = [
            (
                a.name,
                a.home_pub.name if a.home_pub else None,
                [b.title for b in a.books.all()],
                [aw.title for aw in a.awards.all()],
                [t.slug for t in a.tags.all()],
                a.profile.bio if hasattr(a, "profile") else None,
            )
            for a in authors_multi
        ]
        orgs_uuid = list(
            W16UuidOrg.objects.using(alias).prefetch_related("members__roles").order_by("name")
        )
        uuid_rows = [
            (o.name, [(m.handle, [r.code for r in m.roles.all()]) for m in o.members.all()])
            for o in orgs_uuid
        ]
        members_fwd_uuid = list(
            W16UuidMember.objects.using(alias).prefetch_related("org").order_by("handle")
        )
        uuid_fwd = [
            (m.handle, m.org.name if m.org is not None else None) for m in members_fwd_uuid
        ]
        empty_res = list(W16Author.objects.using(alias).none().prefetch_related("books", "tags"))
        copied_books = list(copy.deepcopy(authors_rev[0]).books.all())
        return {
            "rev_titles": rev_titles,
            "rev_counts": rev_counts,
            "ada_big": ada_big,
            "fwd_rows": fwd_rows,
            "code_rows": code_rows,
            "o2o_rows": o2o_rows,
            "m2m_tags": m2m_tags,
            "m2m_clubs": m2m_clubs,
            "m2m_tag_counts": m2m_tag_counts,
            "ada_rust_tags": ada_rust_tags,
            "custom_rows": custom_rows,
            "three_hop": three_hop,
            "multi_rows": multi_rows,
            "uuid_rows": uuid_rows,
            "uuid_fwd": uuid_fwd,
            "empty_len": len(empty_res),
            "copied_books": [b.title for b in copied_books],
        }

    stock_res = run_stock(std_alias)
    native_std = _run_prefetch_equivalence_suite(std_alias, use_direct_driver=False)
    native_uni = _run_prefetch_equivalence_suite(uni_alias, use_direct_driver=True)

    assert native_std == stock_res
    assert native_uni == stock_res
    # Explicit through duplicate pair must appear twice in Ada's clubs (ordered by W16Club.Meta.ordering)
    assert native_uni["m2m_clubs"][0] == ("Ada", ["GuildAlpha", "GuildAlpha", "GuildBeta"])


def test_fast_prefetch_equivalence_postgres(pg_aliases):
    std_alias, uni_alias, _ = pg_aliases

    # Stock Django baseline on PG 18
    authors_m2m_stock = list(
        W16Author.objects.using(std_alias)
        .prefetch_related("books", "awards", "tags", "clubs", "profile", "home_pub")
        .order_by("id")
    )
    stock_multi = [
        (
            a.name,
            a.home_pub.name if a.home_pub else None,
            [b.title for b in a.books.all()],
            [aw.title for aw in a.awards.all()],
            [t.slug for t in a.tags.all()],
            [c.name for c in a.clubs.all()],
            a.profile.bio if hasattr(a, "profile") else None,
        )
        for a in authors_m2m_stock
    ]

    native_std = _run_prefetch_equivalence_suite(std_alias, use_direct_driver=False)
    native_uni = _run_prefetch_equivalence_suite(uni_alias, use_direct_driver=True)
    assert native_std == native_uni
    assert native_uni["m2m_clubs"][0] == ("Ada", ["GuildAlpha", "GuildAlpha", "GuildBeta"])
    for idx, row in enumerate(stock_multi):
        assert native_uni["multi_rows"][idx][0] == row[0]
        assert native_uni["multi_rows"][idx][1] == row[1]
        assert native_uni["multi_rows"][idx][2] == row[2]
        assert native_uni["multi_rows"][idx][3] == row[3]
        assert native_uni["multi_rows"][idx][4] == row[4]
        assert native_uni["multi_rows"][idx][5] == row[6]


def test_single_pg_m2m_prefetch_hydrates_models_with_parent_keys(pg_aliases, monkeypatch):
    from stochelo import prefetch

    stock, native, _ = pg_aliases

    def clubs(alias):
        authors = list(W16Author.objects.using(alias).prefetch_related("clubs"))
        results = [list(a.clubs.all()) for a in authors]
        assert results[0][0] is not results[0][1]
        return [[c.name for c in clubs] for clubs in results]

    expected = clubs(stock)
    assert expected[0] == ["GuildAlpha", "GuildAlpha", "GuildBeta"]
    original = prefetch.hydrate_models

    def reject_intermediate_club_rows(model, *args, **kwargs):
        assert model is not W16Club
        return original(model, *args, **kwargs)

    with stochelo.patch_django(), stochelo.direct_driver():
        with monkeypatch.context() as patch:
            patch.setattr(prefetch, "hydrate_models", reject_intermediate_club_rows)
            assert clubs(native) == expected
        with CaptureQueriesContext(connections[native]) as queries:
            assert clubs(native) == expected
        assert len(queries) == 2


def test_explain_sqlite(sqlite_aliases):
    std_alias, uni_alias, _ = sqlite_aliases

    def build_querysets(alias: str) -> list[QuerySet]:
        return [
            W16Author.objects.using(alias).filter(name="Ada"),
            W16Book.objects.using(alias).select_related("author").filter(pages__gte=100),
            W16Author.objects.using(alias).prefetch_related("books").filter(name="Ada"),
            W16Author.objects.using(alias).annotate(book_cnt=Count("books")),
            W16Author.objects.using(alias).values("name"),
            W16Author.objects.using(alias).values_list("name", flat=True),
            W16Author.objects.using(alias)
            .filter(name="Ada")
            .order_by()
            .union(W16Author.objects.using(alias).filter(name="Grace").order_by()),
        ]

    stock_plans = [qs.explain() for qs in build_querysets(std_alias)]
    stock_empty = W16Author.objects.using(std_alias).none().explain()
    assert stock_empty == ""

    for alias in (std_alias, uni_alias):
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            for idx, qs in enumerate(build_querysets(alias)):
                with CaptureQueriesContext(connections[alias]) as cap:
                    plan = qs.explain()
                assert len(cap) == 1
                assert cap[0]["sql"].startswith("EXPLAIN QUERY PLAN ")
                assert isinstance(plan, str) and len(plan) > 0
                assert "SCAN" in plan or "SEARCH" in plan or "COMPOUND" in plan
                assert len(plan.splitlines()) == len(stock_plans[idx].splitlines())

            with CaptureQueriesContext(connections[alias]) as cap_empty:
                assert W16Author.objects.using(alias).none().explain() == ""
            assert len(cap_empty) == 0

            # Async aexplain uses native explain
            async_plan = asyncio.run(
                W16Author.objects.using(alias).filter(name="Ada").aexplain()
            )
            assert isinstance(async_plan, str) and len(async_plan) > 0

            # Error validation matches stock Django
            with pytest.raises(ValueError, match="not a recognized format"):
                W16Author.objects.using(alias).explain(format="JSON")
            with pytest.raises(ValueError, match="Unknown options: BAD_OPT"):
                W16Author.objects.using(alias).explain(BAD_OPT=True)
            with pytest.raises(ValueError, match="Invalid option name"):
                W16Author.objects.using(alias).explain(**{"SUMMARY true) SELECT 1; --": True})

            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, snap
            assert snap.native_executions >= 8, snap


def test_explain_postgres(pg_aliases):
    std_alias, uni_alias, _ = pg_aliases

    def build_querysets(alias: str) -> list[QuerySet]:
        return [
            W16Author.objects.using(alias).filter(name="Ada"),
            W16Book.objects.using(alias).select_related("author").filter(pages__gte=100),
            W16Author.objects.using(alias).prefetch_related("books").filter(name="Ada"),
            W16Author.objects.using(alias).annotate(book_cnt=Count("books")),
            W16Author.objects.using(alias).values_list("name"),
            W16Author.objects.using(alias)
            .filter(name="Ada")
            .order_by()
            .union(W16Author.objects.using(alias).filter(name="Grace").order_by()),
        ]

    # Stock PG JSON plan structure baseline
    stock_json = json.loads(
        W16Author.objects.using(std_alias).filter(name="Ada").explain(format="JSON")
    )
    assert isinstance(stock_json, list) and "Plan" in stock_json[0]

    for alias in (std_alias, uni_alias):
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            for qs in build_querysets(alias):
                for fmt in (None, "TEXT", "JSON", "XML", "YAML"):
                    with CaptureQueriesContext(connections[alias]) as cap:
                        out = qs.explain(format=fmt)
                    assert len(cap) == 1
                    assert cap[0]["sql"].startswith("EXPLAIN")
                    assert isinstance(out, str) and len(out) > 0
                    if fmt == "JSON":
                        parsed = json.loads(out)
                        assert isinstance(parsed, list) and "Plan" in parsed[0]
                    elif fmt == "XML":
                        root = xml.etree.ElementTree.fromstring(out)
                        assert root.tag.endswith("explain")

            # PG EXPLAIN options (analyze, costs, buffers, verbose)
            with CaptureQueriesContext(connections[alias]) as cap_opts:
                analyzed_json = (
                    W16Author.objects.using(alias)
                    .filter(name="Ada")
                    .explain(format="JSON", analyze=True, costs=False, buffers=True)
                )
            assert len(cap_opts) == 1
            assert "ANALYZE true" in cap_opts[0]["sql"]
            assert "COSTS false" in cap_opts[0]["sql"]
            assert "BUFFERS true" in cap_opts[0]["sql"]
            parsed_an = json.loads(analyzed_json)
            assert "Execution Time" in parsed_an[0]

            # select_for_update().explain() inside atomic block
            with transaction.atomic(using=alias):
                with CaptureQueriesContext(connections[alias]) as cap_fu:
                    fu_out = (
                        W16Author.objects.using(alias)
                        .select_for_update()
                        .filter(name="Ada")
                        .explain(format="TEXT")
                    )
                assert len(cap_fu) == 1
                assert "LockRows" in fu_out

            # Empty queryset short-circuit
            with CaptureQueriesContext(connections[alias]) as cap_empty:
                assert W16Author.objects.using(alias).none().explain(format="JSON") == ""
            assert len(cap_empty) == 0

            # Async aexplain
            async_json = asyncio.run(
                W16Author.objects.using(alias).filter(name="Ada").aexplain(format="JSON")
            )
            assert "Plan" in json.loads(async_json)[0]

            # Validation errors match stock Django
            with pytest.raises(ValueError, match="Unknown options: BOGUS"):
                W16Author.objects.using(alias).explain(BOGUS=True)
            with pytest.raises(ValueError, match="DOES NOT EXIST is not a recognized format"):
                W16Author.objects.using(alias).explain(format="does not exist")
            with pytest.raises(ValueError, match="Invalid option name"):
                W16Author.objects.using(alias).explain(**{"option--": True})

            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, snap
            assert snap.native_executions >= 30, snap


def _seed_benchmark_dataset(alias: str) -> tuple[str, int]:
    prefix = f"bm_{uuid.uuid4().hex[:8]}"
    pub = W16Publisher.objects.using(alias).create(name=f"{prefix}_pub", code=f"{prefix}_code")
    tags = W16Tag.objects.using(alias).bulk_create(
        [W16Tag(slug=f"{prefix}_t{i}", label=f"Tag {i}") for i in range(10)]
    )
    authors = W16Author.objects.using(alias).bulk_create(
        [W16Author(name=f"{prefix}_a{i:03d}", home_pub=pub) for i in range(100)]
    )
    books = []
    for i, author in enumerate(authors):
        for j in range(5):
            books.append(
                W16Book(
                    author=author,
                    publisher=pub,
                    title=f"{prefix}_b{i:03d}_{j}",
                    pages=100 + j,
                    active=True,
                )
            )
    W16Book.all_objects.using(alias).bulk_create(books)

    through_model = W16Author.tags.through
    m2m_rows = []
    for i, author in enumerate(authors):
        for j in range(5):
            m2m_rows.append(
                through_model(
                    w16author_id=author.pk,
                    w16tag_id=tags[(i + j) % len(tags)].pk,
                )
            )
    through_model.objects.using(alias).bulk_create(m2m_rows)
    return prefix, pub.pk


def _cleanup_benchmark_dataset(alias: str, prefix: str, pub_pk: int) -> None:
    W16Book.all_objects.using(alias).filter(title__startswith=prefix).delete()
    W16Author.objects.using(alias).filter(name__startswith=prefix).delete()
    W16Tag.objects.using(alias).filter(slug__startswith=prefix).delete()
    W16Publisher.objects.using(alias).filter(pk=pub_pk).delete()


def _median_us(fn, *, warmup: int = 3, iters: int = 15) -> float:
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(iters):
        t0 = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - t0) / 1000.0)
    return statistics.median(samples)


def _run_prefetch_microbenchmark(
    stock_alias: str, native_alias: str, label: str
) -> dict[str, tuple[float, float, float]]:
    prefix, pub_pk = _seed_benchmark_dataset(stock_alias)
    try:
        def rev_fk_work(alias: str) -> int:
            res = list(
                W16Author.objects.using(alias)
                .filter(name__startswith=prefix)
                .prefetch_related("books")
            )
            return sum(len(a.books.all()) for a in res)

        def m2m_work(alias: str) -> int:
            res = list(
                W16Author.objects.using(alias)
                .filter(name__startswith=prefix)
                .prefetch_related("tags")
            )
            return sum(len(a.tags.all()) for a in res)

        def fwd_fk_work(alias: str) -> int:
            res = list(
                W16Book.objects.using(alias)
                .filter(title__startswith=prefix)
                .order_by("id")[:100]
                .prefetch_related("author")
            )
            return sum(1 for b in res if b.author.pk is not None)

        assert rev_fk_work(stock_alias) == 500
        assert m2m_work(stock_alias) == 500
        assert fwd_fk_work(stock_alias) == 100

        stock_rev = _median_us(lambda: rev_fk_work(stock_alias))
        stock_m2m = _median_us(lambda: m2m_work(stock_alias))
        stock_fwd = _median_us(lambda: fwd_fk_work(stock_alias))

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert rev_fk_work(native_alias) == 500
            assert m2m_work(native_alias) == 500
            assert fwd_fk_work(native_alias) == 100
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, snap

            native_rev = _median_us(lambda: rev_fk_work(native_alias))
            native_m2m = _median_us(lambda: m2m_work(native_alias))
            native_fwd = _median_us(lambda: fwd_fk_work(native_alias))

        sp_rev = stock_rev / max(native_rev, 0.1)
        sp_m2m = stock_m2m / max(native_m2m, 0.1)
        sp_fwd = stock_fwd / max(native_fwd, 0.1)
        print(
            f"\n[Fast Prefetch Bench {label}] "
            f"rev_fk(100x5): stock={stock_rev:.1f}us stochelo={native_rev:.1f}us ({sp_rev:.2f}x) | "
            f"m2m(100x5): stock={stock_m2m:.1f}us stochelo={native_m2m:.1f}us ({sp_m2m:.2f}x) | "
            f"fwd_fk(100): stock={stock_fwd:.1f}us stochelo={native_fwd:.1f}us ({sp_fwd:.2f}x)"
        )
        return {
            "rev_fk": (stock_rev, native_rev, sp_rev),
            "m2m": (stock_m2m, native_m2m, sp_m2m),
            "fwd_fk": (stock_fwd, native_fwd, sp_fwd),
        }
    finally:
        _cleanup_benchmark_dataset(stock_alias, prefix, pub_pk)


def test_fast_prefetch_microbenchmark_sqlite(sqlite_aliases):
    std_alias, uni_alias, _ = sqlite_aliases
    res = _run_prefetch_microbenchmark(std_alias, uni_alias, "SQLite")
    assert res["rev_fk"][2] > 1.0
    assert res["m2m"][2] > 1.0
    assert res["fwd_fk"][2] > 1.0


def test_fast_prefetch_microbenchmark_postgres(pg_aliases):
    std_alias, uni_alias, _ = pg_aliases
    res = _run_prefetch_microbenchmark(std_alias, uni_alias, "PG18")
    assert res["rev_fk"][2] > 1.0
    assert res["m2m"][2] > 1.0
    assert res["fwd_fk"][2] > 1.0
