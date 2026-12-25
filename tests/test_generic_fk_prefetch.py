from contextlib import contextmanager
from datetime import datetime
import os
import statistics
import time
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

_ACTIVE_ROUTED_DB: str | None = None


class _ScopedTestDbRouter:
    def db_for_read(self, model, **hints):
        return _ACTIVE_ROUTED_DB

    def db_for_write(self, model, **hints):
        return _ACTIVE_ROUTED_DB

    def allow_relation(self, obj1, obj2, **hints):
        return True


if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-generic-fk-prefetch-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        DATABASE_ROUTERS=[_ScopedTestDbRouter()],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import connections, models
from django.db.models import Prefetch
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo._native import attach_prefetch_gfk, extract_gfk_groups


@contextmanager
def _route_db(alias: str):
    global _ACTIVE_ROUTED_DB
    prev = _ACTIVE_ROUTED_DB
    _ACTIVE_ROUTED_DB = alias
    try:
        yield
    finally:
        _ACTIVE_ROUTED_DB = prev


class W17Org(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_org"
        ordering = ["id"]


class W17Author(models.Model):
    name = models.CharField(max_length=64)
    org = models.ForeignKey(W17Org, on_delete=models.SET_NULL, null=True, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_author"
        ordering = ["id"]


class W17Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_tag"
        ordering = ["id"]


class W17Owner(models.Model):
    handle = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_owner"
        ordering = ["id"]


class W17Label(models.Model):
    name = models.CharField(max_length=48)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_label"
        ordering = ["id"]


class W17Book(models.Model):
    title = models.CharField(max_length=96)
    summary = models.CharField(max_length=128, default="")
    published = models.BooleanField(default=True)
    author = models.ForeignKey(
        W17Author, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    tags = models.ManyToManyField(W17Tag, related_name="books")
    entries = GenericRelation("W17TaggedEntry")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_book"
        ordering = ["id"]


class W17BookProxy(W17Book):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class W17Video(models.Model):
    title = models.CharField(max_length=96)
    duration = models.IntegerField(default=10)
    author = models.ForeignKey(
        W17Author, on_delete=models.SET_NULL, null=True, related_name="videos"
    )
    tags = models.ManyToManyField(W17Tag, related_name="videos")
    entries = GenericRelation("W17TaggedEntry")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_video"
        ordering = ["id"]


class W17Podcast(models.Model):
    title = models.CharField(max_length=96)
    episodes = models.IntegerField(default=1)
    author = models.ForeignKey(
        W17Author, on_delete=models.SET_NULL, null=True, related_name="podcasts"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_podcast"
        ordering = ["id"]


class W17PlainNote(models.Model):
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_plain_note"
        ordering = ["id"]


class W17UuidDoc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=96)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_uuid_doc"
        ordering = ["title"]


class W17CharItem(models.Model):
    code = models.CharField(primary_key=True, max_length=32)
    title = models.CharField(max_length=96)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_char_item"
        ordering = ["code"]


class W17Event(models.Model):
    start = models.DateTimeField(primary_key=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_event"


class W17TaggedEntry(models.Model):
    label = models.CharField(max_length=64)
    owner = models.ForeignKey(
        W17Owner, on_delete=models.SET_NULL, null=True, related_name="entries"
    )
    labels = models.ManyToManyField(W17Label, related_name="entries")
    content_type = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True)
    object_id = models.CharField(max_length=64, null=True)
    content_object = GenericForeignKey("content_type", "object_id")
    proxy_object = GenericForeignKey("content_type", "object_id", for_concrete_model=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_tagged_entry"
        ordering = ["id"]


class W17IntTaggedEntry(models.Model):
    label = models.CharField(max_length=64)
    owner = models.ForeignKey(
        W17Owner, on_delete=models.SET_NULL, null=True, related_name="int_entries"
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True)
    object_id = models.PositiveBigIntegerField(null=True)
    content_object = GenericForeignKey("content_type", "object_id")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_int_tagged_entry"
        ordering = ["id"]


W17_MODELS = [
    W17Org,
    W17Author,
    W17Tag,
    W17Owner,
    W17Label,
    W17Book,
    W17Video,
    W17Podcast,
    W17PlainNote,
    W17UuidDoc,
    W17CharItem,
    W17Event,
    W17TaggedEntry,
    W17IntTaggedEntry,
]

W17_TABLES_DROP_ORDER = [
    "stochelo_w17_int_tagged_entry",
    "stochelo_w17_tagged_entry_labels",
    "stochelo_w17_tagged_entry",
    "stochelo_w17_char_item",
    "stochelo_w17_event",
    "stochelo_w17_uuid_doc",
    "stochelo_w17_plain_note",
    "stochelo_w17_podcast",
    "stochelo_w17_video_tags",
    "stochelo_w17_video",
    "stochelo_w17_book_tags",
    "stochelo_w17_book",
    "stochelo_w17_label",
    "stochelo_w17_owner",
    "stochelo_w17_tag",
    "stochelo_w17_author",
    "stochelo_w17_org",
    "django_content_type",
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


def _seed_w17_graph(alias: str) -> dict:
    ContentType.objects.clear_cache()
    with _route_db(alias):
        org1 = W17Org.objects.create(name="OrgAlpha")
        org2 = W17Org.objects.create(name="OrgBeta")

        a1 = W17Author.objects.create(name="Ada", org=org1)
        a2 = W17Author.objects.create(name="Grace", org=org2)
        a3 = W17Author.objects.create(name="Ken", org=None)

        t1 = W17Tag.objects.create(slug="rust", label="Rust")
        t2 = W17Tag.objects.create(slug="pg", label="Postgres")
        t3 = W17Tag.objects.create(slug="lean", label="Lean")

        o1 = W17Owner.objects.create(handle="alice")
        o2 = W17Owner.objects.create(handle="bob")

        l1 = W17Label.objects.create(name="featured")
        l2 = W17Label.objects.create(name="archived")

        b1 = W17Book.objects.create(
            title="Storage Internals", summary="Deep storage guide", published=True, author=a1
        )
        b2 = W17Book.objects.create(
            title="Draft Notes", summary="Unpublished draft", published=False, author=a2
        )
        b1.tags.set([t1, t2])
        b2.tags.set([t3])

        v1 = W17Video.objects.create(title="Wire Protocol Talk", duration=45, author=a2)
        v2 = W17Video.objects.create(title="Quick Clip", duration=5, author=a3)
        v1.tags.set([t2, t3])
        v2.tags.set([t1])

        p1 = W17Podcast.objects.create(title="Systems Cast", episodes=12, author=a1)
        n1 = W17PlainNote.objects.create(body="Plain note without author")

        u1 = W17UuidDoc.objects.create(title="UUID Spec")
        u2 = W17UuidDoc.objects.create(title="UUID RFC")
        c1 = W17CharItem.objects.create(code="SKU-100", title="Char Key Widget")

        ct_book = ContentType.objects.get_for_model(W17Book)
        ct_proxy = ContentType.objects.get_for_model(W17BookProxy, for_concrete_model=False)
        ct_video = ContentType.objects.get_for_model(W17Video)
        ct_podcast = ContentType.objects.get_for_model(W17Podcast)
        ct_note = ContentType.objects.get_for_model(W17PlainNote)
        ct_uuid = ContentType.objects.get_for_model(W17UuidDoc)
        ct_char = ContentType.objects.get_for_model(W17CharItem)
        ct_stale = ContentType.objects.create(app_label="removed_app", model="vanished_model")

        # Core multi-CT entries (with shared b1 target across e_b1 and e_b1_dup)
        e_b1 = W17TaggedEntry.objects.create(
            label="core_b1", owner=o1, content_type=ct_book, object_id=str(b1.pk)
        )
        e_b1.labels.set([l1])
        e_b1_dup = W17TaggedEntry.objects.create(
            label="core_b1_dup", owner=o2, content_type=ct_book, object_id=str(b1.pk)
        )
        e_b1_dup.labels.set([l1, l2])
        e_b2 = W17TaggedEntry.objects.create(
            label="core_b2", owner=o1, content_type=ct_book, object_id=str(b2.pk)
        )
        e_v1 = W17TaggedEntry.objects.create(
            label="core_v1", owner=o2, content_type=ct_video, object_id=str(v1.pk)
        )
        e_v1.labels.set([l2])
        e_v2 = W17TaggedEntry.objects.create(
            label="core_v2", owner=o1, content_type=ct_video, object_id=str(v2.pk)
        )
        e_p1 = W17TaggedEntry.objects.create(
            label="core_p1", owner=o2, content_type=ct_podcast, object_id=str(p1.pk)
        )
        e_u1 = W17TaggedEntry.objects.create(
            label="core_u1", owner=o1, content_type=ct_uuid, object_id=str(u1.pk)
        )
        e_c1 = W17TaggedEntry.objects.create(
            label="core_c1", owner=o2, content_type=ct_char, object_id=c1.pk
        )

        # Edge-case entries
        e_none_ct = W17TaggedEntry.objects.create(
            label="edge_none_ct", owner=o1, content_type=None, object_id=str(b1.pk)
        )
        e_none_oid = W17TaggedEntry.objects.create(
            label="edge_none_oid", owner=o1, content_type=ct_book, object_id=None
        )
        b_deleted = W17Book.objects.create(title="Soon Deleted", author=a1)
        deleted_pk = b_deleted.pk
        b_deleted.delete()
        e_orphan = W17TaggedEntry.objects.create(
            label="edge_orphan", owner=o1, content_type=ct_book, object_id=str(deleted_pk)
        )
        e_stale = W17TaggedEntry.objects.create(
            label="edge_stale", owner=o1, content_type=ct_stale, object_id="1"
        )
        e_bad_int = W17TaggedEntry.objects.create(
            label="edge_bad_int", owner=o1, content_type=ct_book, object_id="not-an-int"
        )
        e_bad_uuid = W17TaggedEntry.objects.create(
            label="edge_bad_uuid", owner=o1, content_type=ct_uuid, object_id="not-a-uuid"
        )
        e_proxy = W17TaggedEntry.objects.create(
            label="edge_proxy", owner=o1, content_type=ct_proxy, object_id=str(b1.pk)
        )
        e_note = W17TaggedEntry.objects.create(
            label="edge_note", owner=o1, content_type=ct_note, object_id=str(n1.pk)
        )

        # PositiveBigIntegerField object_id entries for fast int-key path
        W17IntTaggedEntry.objects.bulk_create(
            [
                W17IntTaggedEntry(
                    label="int_b1", owner=o1, content_type=ct_book, object_id=b1.pk
                ),
                W17IntTaggedEntry(
                    label="int_v1", owner=o2, content_type=ct_video, object_id=v1.pk
                ),
                W17IntTaggedEntry(
                    label="int_p1", owner=o1, content_type=ct_podcast, object_id=p1.pk
                ),
                W17IntTaggedEntry(
                    label="int_none", owner=o1, content_type=None, object_id=None
                ),
                W17IntTaggedEntry(
                    label="int_orphan", owner=o2, content_type=ct_book, object_id=deleted_pk
                ),
            ]
        )

        return {
            "books": [b1, b2],
            "videos": [v1, v2],
            "podcasts": [p1],
            "uuids": [u1, u2],
            "chars": [c1],
            "note": n1,
            "core_pks": [
                e_b1.pk,
                e_b1_dup.pk,
                e_b2.pk,
                e_v1.pk,
                e_v2.pk,
                e_p1.pk,
                e_u1.pk,
                e_c1.pk,
            ],
            "authored_pks": [e_b1.pk, e_b2.pk, e_v1.pk, e_v2.pk, e_p1.pk],
            "m2m_pks": [e_b1.pk, e_b2.pk, e_v1.pk, e_v2.pk],
            "edge_pks": {
                "none_ct": e_none_ct.pk,
                "none_oid": e_none_oid.pk,
                "orphan": e_orphan.pk,
                "stale": e_stale.pk,
                "bad_int": e_bad_int.pk,
                "bad_uuid": e_bad_uuid.pk,
                "proxy": e_proxy.pk,
                "note": e_note.pk,
            },
            "cts": {
                "book": ct_book,
                "proxy": ct_proxy,
                "video": ct_video,
                "podcast": ct_podcast,
                "note": ct_note,
                "uuid": ct_uuid,
                "char": ct_char,
                "stale": ct_stale,
            },
        }


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w17") / "w17_gfk.sqlite3"
    std_alias = "w17_sqlite_std"
    uni_alias = "w17_sqlite_uni"
    _register_db_alias(
        std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)}
    )
    _register_db_alias(
        uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)}
    )
    conn = connections[std_alias]
    with conn.schema_editor() as editor:
        editor.create_model(ContentType)
        for mdl in W17_MODELS:
            editor.create_model(mdl)
    seeded = _seed_w17_graph(std_alias)
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        ContentType.objects.clear_cache()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.fixture(scope="module")
def pg_aliases():
    uni_alias = "w17_pg_uni"
    std_alias = "w17_pg_std"
    _register_db_alias(uni_alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            for tbl in W17_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as editor:
        editor.create_model(ContentType)
        for mdl in W17_MODELS:
            editor.create_model(mdl)
    seeded = _seed_w17_graph(uni_alias)
    _register_db_alias(std_alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        ContentType.objects.clear_cache()
        try:
            with conn.cursor() as cur:
                for tbl in W17_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_db_alias(std_alias)
            _unregister_db_alias(uni_alias)


# =============================================================================
# 1. Direct Rust fast-path helper tests
# =============================================================================


def test_rust_gfk_helpers_direct():
    class DummyState:
        def __init__(self):
            self.fields_cache = {}

    class DummyObj:
        def __init__(self, **kw):
            self._state = DummyState()
            for k, v in kw.items():
                setattr(self, k, v)

    class GuardedDeferredFkObj:
        def __init__(self, ct_id):
            self._state = DummyState()
            self.content_type_id = ct_id

        @property
        def object_id(self):
            raise AssertionError("fk_field must not be read when ct_id is None")

    u1 = uuid.uuid4()
    u2 = uuid.uuid4()
    p1 = DummyObj(content_type_id=10, object_id=1)
    p2 = DummyObj(content_type_id=10, object_id="1")
    p3 = DummyObj(content_type_id=10, object_id="01")
    p4 = DummyObj(content_type_id=10, object_id="not-an-int")
    p5 = DummyObj(content_type_id=20, object_id=str(u1))
    p6 = DummyObj(content_type_id=20, object_id=u2)
    p7 = DummyObj(content_type_id=30, object_id="SKU-1")
    p8 = DummyObj(content_type_id=99, object_id="1")
    p_none_ct = GuardedDeferredFkObj(ct_id=None)
    p_none_fk = DummyObj(content_type_id=10, object_id=None)

    all_parents = [p1, p2, p3, p4, p5, p6, p7, p8, p_none_ct, p_none_fk]
    groups = extract_gfk_groups(all_parents, "content_type_id", "object_id")
    assert [(ct, fks) for ct, fks, _ in groups] == [
        (10, [1, "1", "01", "not-an-int"]),
        (20, [str(u1), u2]),
        (30, ["SKU-1"]),
        (99, ["1"]),
    ]

    t_int = DummyObj(id=1, name="BookOne")
    t_u1 = DummyObj(id=u1, name="UuidOne")
    t_u2 = DummyObj(id=u2, name="UuidTwo")
    t_char = DummyObj(code="SKU-1", name="CharOne")

    targets_by_ct = [
        (10, "id", [t_int]),
        (20, "id", [t_u1, t_u2]),
        (30, "code", [t_char]),
    ]

    # Attach to fields_cache
    attach_prefetch_gfk(
        all_parents, targets_by_ct, "content_type_id", "object_id", "content_object"
    )
    assert p1._state.fields_cache["content_object"] is t_int
    assert p2._state.fields_cache["content_object"] is t_int
    assert p3._state.fields_cache["content_object"] is None
    assert p4._state.fields_cache["content_object"] is None
    assert p5._state.fields_cache["content_object"] is t_u1
    assert p6._state.fields_cache["content_object"] is t_u2
    assert p7._state.fields_cache["content_object"] is t_char
    assert p8._state.fields_cache["content_object"] is None
    assert p_none_ct._state.fields_cache["content_object"] is None
    assert p_none_fk._state.fields_cache["content_object"] is None

    # Attach to to_attr leaves a fresh fields_cache untouched
    p_ta1 = DummyObj(content_type_id=10, object_id="1")
    p_ta2 = DummyObj(content_type_id=10, object_id="missing")
    attach_prefetch_gfk(
        [p_ta1, p_ta2],
        targets_by_ct,
        "content_type_id",
        "object_id",
        "content_object",
        to_attr="resolved_obj",
    )
    assert p_ta1.resolved_obj is t_int
    assert p_ta2.resolved_obj is None
    assert "content_object" not in p_ta1._state.fields_cache
    assert "content_object" not in p_ta2._state.fields_cache


# =============================================================================
# 2. Shared SQLite & PostgreSQL 18 Parity + Edge-Case Verification
# =============================================================================


def _describe_target(obj):
    if obj is None:
        return None
    return (type(obj).__name__, obj.pk, getattr(obj, "title", getattr(obj, "body", "")))


def _run_gfk_parity_suite(stock_alias: str, test_alias: str, seeded: dict) -> None:
    core_pks = seeded["core_pks"]
    authored_pks = seeded["authored_pks"]
    m2m_pks = seeded["m2m_pks"]
    edge = seeded["edge_pks"]
    cts = seeded["cts"]

    # Warm ContentType caches on both aliases so CaptureQueriesContext measures GFK SQL cleanly.
    for alias in (stock_alias, test_alias):
        with _route_db(alias):
            for mdl in (W17Book, W17Video, W17Podcast, W17PlainNote, W17UuidDoc, W17CharItem):
                ContentType.objects.get_for_model(mdl)
            ContentType.objects.get_for_model(W17BookProxy, for_concrete_model=False)
            ContentType.objects.get_for_id(cts["stale"].pk)

    # 1. Single-CT and multi-CT (5 heterogeneous models: int, uuid, char PKs) parity + 0 queries
    with _route_db(stock_alias):
        stock_single = [
            (e.label, _describe_target(e.content_object))
            for e in W17TaggedEntry.objects.filter(content_type=cts["book"], pk__in=core_pks)
            .prefetch_related("content_object")
        ]
        stock_multi = [
            (e.label, _describe_target(e.content_object))
            for e in W17TaggedEntry.objects.filter(pk__in=core_pks)
            .prefetch_related("content_object")
        ]
        stock_int_multi = [
            (e.label, _describe_target(e.content_object))
            for e in W17IntTaggedEntry.objects.prefetch_related("content_object")
        ]

    with stochelo.patch_django(), _route_db(test_alias):
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connections[test_alias]) as cap_single:
            nat_single_objs = list(
                W17TaggedEntry.objects.filter(content_type=cts["book"], pk__in=core_pks)
                .prefetch_related("content_object")
            )
        assert len(cap_single) == 2
        with CaptureQueriesContext(connections[test_alias]) as cap_acc:
            nat_single = [(e.label, _describe_target(e.content_object)) for e in nat_single_objs]
        assert len(cap_acc) == 0
        assert nat_single == stock_single

        with CaptureQueriesContext(connections[test_alias]) as cap_multi:
            nat_multi_objs = list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related("content_object")
            )
        # 1 parent query + 5 distinct target CTs (Book, Video, Podcast, UuidDoc, CharItem)
        assert len(cap_multi) == 6
        with CaptureQueriesContext(connections[test_alias]) as cap_multi_acc:
            nat_multi = [(e.label, _describe_target(e.content_object)) for e in nat_multi_objs]
            assert nat_multi_objs[0].content_object is nat_multi_objs[1].content_object
            assert all(W17TaggedEntry.content_object.is_cached(o) for o in nat_multi_objs)
        assert len(cap_multi_acc) == 0
        assert nat_multi == stock_multi

        # Int object_id multi-CT including None and orphaned row
        nat_int_objs = list(W17IntTaggedEntry.objects.prefetch_related("content_object"))
        with CaptureQueriesContext(connections[test_alias]) as cap_int_acc:
            nat_int = [(e.label, _describe_target(e.content_object)) for e in nat_int_objs]
            assert all(W17IntTaggedEntry.content_object.is_cached(o) for o in nat_int_objs)
        assert len(cap_int_acc) == 0
        assert nat_int == stock_int_multi

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, snap

    # 2. GenericPrefetch: filtered, select_related, only/defer, inner prefetch, partial, to_attr, plain Prefetch
    def run_gp_filtered(alias):
        with _route_db(alias):
            objs = list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                    GenericPrefetch(
                        "content_object",
                        [
                            W17Book.objects.filter(published=True),
                            W17Video.objects.filter(duration__gte=30),
                        ],
                    )
                )
            )
            return objs

    stock_gp_filtered = [
        (o.label, _describe_target(o.content_object)) for o in run_gp_filtered(stock_alias)
    ]

    with stochelo.patch_django(), _route_db(test_alias):
        stochelo.reset_telemetry()
        nat_gp_objs = run_gp_filtered(test_alias)
        with CaptureQueriesContext(connections[test_alias]) as cap_gp:
            nat_gp = [(o.label, _describe_target(o.content_object)) for o in nat_gp_objs]
            assert all(W17TaggedEntry.content_object.is_cached(o) for o in nat_gp_objs)
        assert len(cap_gp) == 0
        assert nat_gp == stock_gp_filtered
        # Verify unpublished book (core_b2) and short video (core_v2) attached None,
        # while unmentioned Podcast/UuidDoc/CharItem still resolved via base manager.
        by_label = dict(nat_gp)
        assert by_label["core_b1"] is not None
        assert by_label["core_b2"] is None
        assert by_label["core_v1"] is not None
        assert by_label["core_v2"] is None
        assert by_label["core_p1"] is not None
        assert by_label["core_u1"] is not None
        assert by_label["core_c1"] is not None

        # GenericPrefetch with select_related("author") and to_attr
        gp_sr_objs = list(
            W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [
                        W17Book.objects.select_related("author").filter(published=True),
                        W17Video.objects.select_related("author"),
                        W17Podcast.objects.select_related("author"),
                    ],
                    to_attr="resolved_target",
                )
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_sr:
            sr_res = [
                (
                    o.label,
                    None if o.resolved_target is None else o.resolved_target.author.name,
                )
                for o in gp_sr_objs
            ]
            assert all(not W17TaggedEntry.content_object.is_cached(o) for o in gp_sr_objs)
        assert len(cap_sr) == 0
        assert dict(sr_res) == {
            "core_b1": "Ada",
            "core_b2": None,
            "core_v1": "Grace",
            "core_v2": "Ken",
            "core_p1": "Ada",
        }

        # GenericPrefetch with .only("title") defers .summary cleanly
        gp_only_objs = list(
            W17TaggedEntry.objects.filter(pk=core_pks[0]).prefetch_related(
                GenericPrefetch("content_object", [W17Book.objects.only("title")])
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_only_hit:
            assert gp_only_objs[0].content_object.title == "Storage Internals"
        assert len(cap_only_hit) == 0
        with CaptureQueriesContext(connections[test_alias]) as cap_only_def:
            assert gp_only_objs[0].content_object.summary == "Deep storage guide"
        assert len(cap_only_def) == 1

        # GenericPrefetch with inner prefetch_related("tags") per model
        gp_inner_objs = list(
            W17TaggedEntry.objects.filter(pk__in=m2m_pks).prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [
                        W17Book.objects.prefetch_related("tags"),
                        W17Video.objects.prefetch_related("tags"),
                    ],
                )
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_inner:
            inner_tags = {
                o.label: [t.slug for t in o.content_object.tags.all()] for o in gp_inner_objs
            }
        assert len(cap_inner) == 0
        assert inner_tags == {
            "core_b1": ["rust", "pg"],
            "core_b2": ["lean"],
            "core_v1": ["pg", "lean"],
            "core_v2": ["rust"],
        }

        # Plain Prefetch("content_object", queryset=...) and Prefetch("content_object", to_attr=...)
        plain_pref_objs = list(
            W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                Prefetch("content_object", queryset=W17Book.objects.filter(published=True))
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_plain:
            plain_map = {o.label: _describe_target(o.content_object) for o in plain_pref_objs}
        assert len(cap_plain) == 0
        assert plain_map["core_b1"] is not None
        assert plain_map["core_b2"] is None
        assert plain_map["core_v1"] is not None

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, snap

    # 3. Nested lookups through GFK (homogeneous + heterogeneous FK, 3-hop FK, heterogeneous M2M, missing attr)
    with _route_db(stock_alias):
        stock_het_author = [
            (
                o.label,
                o.content_object.author.name if o.content_object.author else None,
                o.content_object.author.org.name
                if (o.content_object.author and o.content_object.author.org)
                else None,
            )
            for o in W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                "content_object__author__org"
            )
        ]

    with stochelo.patch_django(), _route_db(test_alias):
        stochelo.reset_telemetry()
        # Heterogeneous content_object__author: 1 parent + 3 CTs + 1 shared Author = 5 queries
        with CaptureQueriesContext(connections[test_alias]) as cap_het_auth:
            het_auth_objs = list(
                W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                    "content_object__author"
                )
            )
        assert len(cap_het_auth) == 5
        with CaptureQueriesContext(connections[test_alias]) as cap_het_auth_acc:
            assert [o.content_object.author.name for o in het_auth_objs] == [
                "Ada",
                "Grace",
                "Grace",
                "Ken",
                "Ada",
            ]
        assert len(cap_het_auth_acc) == 0

        # 3-hop heterogeneous content_object__author__org
        het_3hop_objs = list(
            W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                "content_object__author__org"
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_3hop:
            nat_3hop = [
                (
                    o.label,
                    o.content_object.author.name if o.content_object.author else None,
                    o.content_object.author.org.name
                    if (o.content_object.author and o.content_object.author.org)
                    else None,
                )
                for o in het_3hop_objs
            ]
        assert len(cap_3hop) == 0
        assert nat_3hop == stock_het_author

        # Heterogeneous M2M content_object__tags across Book + Video
        het_m2m_objs = list(
            W17TaggedEntry.objects.filter(pk__in=m2m_pks).prefetch_related("content_object__tags")
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_m2m:
            het_m2m = {
                o.label: [t.slug for t in o.content_object.tags.all()] for o in het_m2m_objs
            }
        assert len(cap_m2m) == 0
        assert het_m2m == {
            "core_b1": ["rust", "pg"],
            "core_b2": ["lean"],
            "core_v1": ["pg", "lean"],
            "core_v2": ["rust"],
        }

        # Chained GenericPrefetch with to_attr + nested lookup through to_attr
        chained_ta_objs = list(
            W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [W17Book.objects.filter(published=True)],
                    to_attr="target",
                ),
                "target__author",
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_cta:
            cta_res = {
                o.label: (None if o.target is None else o.target.author.name)
                for o in chained_ta_objs
            }
        assert len(cap_cta) == 0
        assert cta_res == {
            "core_b1": "Ada",
            "core_b2": None,
            "core_v1": "Grace",
            "core_v2": "Ken",
            "core_p1": "Ada",
        }

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, snap

        # Missing attribute on one of the heterogeneous targets raises AttributeError like Django
        with pytest.raises(AttributeError):
            list(
                W17TaggedEntry.objects.filter(
                    pk__in=[core_pks[0], edge["note"]]
                ).prefetch_related("content_object__author")
            )

    # 4. Edge cases: None CT, None OID, orphan, stale CT, non-parseable CharField OID, proxy, deferred
    with stochelo.patch_django(), _route_db(test_alias):
        stochelo.reset_telemetry()
        edge_pks_list = [
            core_pks[0],
            core_pks[6],
            edge["none_ct"],
            edge["none_oid"],
            edge["orphan"],
            edge["stale"],
            edge["bad_int"],
            edge["bad_uuid"],
        ]
        edge_objs = list(
            W17TaggedEntry.objects.filter(pk__in=edge_pks_list).prefetch_related("content_object")
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_edge:
            edge_map = {o.label: _describe_target(o.content_object) for o in edge_objs}
            assert all(W17TaggedEntry.content_object.is_cached(o) for o in edge_objs)
        assert len(cap_edge) == 0
        assert edge_map["core_b1"] == ("W17Book", seeded["books"][0].pk, "Storage Internals")
        assert edge_map["core_u1"] == ("W17UuidDoc", seeded["uuids"][0].pk, "UUID Spec")
        assert edge_map["edge_none_ct"] is None
        assert edge_map["edge_none_oid"] is None
        assert edge_map["edge_orphan"] is None
        assert edge_map["edge_stale"] is None
        assert edge_map["edge_bad_int"] is None
        assert edge_map["edge_bad_uuid"] is None

        # Proxy model target with for_concrete_model=False
        proxy_objs = list(
            W17TaggedEntry.objects.filter(pk__in=[core_pks[0], edge["proxy"]]).prefetch_related(
                "proxy_object"
            )
        )
        with CaptureQueriesContext(connections[test_alias]) as cap_proxy:
            proxy_types = {o.label: type(o.proxy_object) for o in proxy_objs}
        assert len(cap_proxy) == 0
        assert proxy_types == {"core_b1": W17Book, "edge_proxy": W17BookProxy}

        # GenericPrefetch with both concrete + proxy works when for_concrete_model=False
        proxy_gp_objs = list(
            W17TaggedEntry.objects.filter(pk__in=[core_pks[0], edge["proxy"]]).prefetch_related(
                GenericPrefetch(
                    "proxy_object",
                    [W17Book.objects.all(), W17BookProxy.objects.all()],
                )
            )
        )
        assert {o.label: type(o.proxy_object) for o in proxy_gp_objs} == {
            "core_b1": W17Book,
            "edge_proxy": W17BookProxy,
        }

        # Deferred content_type and object_id fields on parent
        def_objs = list(
            W17TaggedEntry.objects.filter(pk__in=[core_pks[0], edge["none_ct"]])
            .only("id", "label")
            .prefetch_related("content_object")
        )
        assert all(W17TaggedEntry.content_object.is_cached(o) for o in def_objs)
        by_lbl_def = {o.label: o for o in def_objs}
        # Non-null CT parent loads content_type_id + object_id during prefetch -> 0 queries on access
        with CaptureQueriesContext(connections[test_alias]) as cap_def_nonnull:
            assert _describe_target(by_lbl_def["core_b1"].content_object) == (
                "W17Book",
                seeded["books"][0].pk,
                "Storage Internals",
            )
        assert len(cap_def_nonnull) == 0
        # Null CT parent does not touch deferred object_id during prefetch; Django's GFK.__get__
        # reads object_id once on access (exact parity with stock Django) and returns cached None.
        with CaptureQueriesContext(connections[test_alias]) as cap_def_null:
            assert by_lbl_def["edge_none_ct"].content_object is None
        assert len(cap_def_null) == 1
        with CaptureQueriesContext(connections[test_alias]) as cap_def_null_again:
            assert by_lbl_def["edge_none_ct"].content_object is None
        assert len(cap_def_null_again) == 0

        # Standalone prefetch_related_objects (plain + GenericPrefetch)
        standalone_objs = list(W17TaggedEntry.objects.filter(pk__in=authored_pks))
        models.prefetch_related_objects(standalone_objs, "content_object")
        with CaptureQueriesContext(connections[test_alias]) as cap_sa:
            assert all(o.content_object is not None for o in standalone_objs)
        assert len(cap_sa) == 0

        standalone_gp = list(W17TaggedEntry.objects.filter(pk__in=authored_pks))
        models.prefetch_related_objects(
            standalone_gp,
            GenericPrefetch(
                "content_object",
                [W17Book.objects.filter(published=True)],
                to_attr="sa_target",
            ),
        )
        assert sum(1 for o in standalone_gp if o.sa_target is None) == 1

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, snap

    # 5. Combined GenericRelation + GenericForeignKey parity with stock Django
    with _route_db(stock_alias):
        stock_gr_from_book = [
            (b.title, [(e.label, _describe_target(e.content_object)) for e in b.entries.all()])
            for b in W17Book.objects.prefetch_related("entries", "entries__content_object")
        ]
        stock_gr_from_entry = [
            (e.label, [x.label for x in e.content_object.entries.all()])
            for e in W17TaggedEntry.objects.filter(pk__in=m2m_pks).prefetch_related(
                "content_object", "content_object__entries"
            )
        ]

    with stochelo.patch_django(), _route_db(test_alias):
        nat_gr_from_book = [
            (b.title, [(e.label, _describe_target(e.content_object)) for e in b.entries.all()])
            for b in W17Book.objects.prefetch_related("entries", "entries__content_object")
        ]
        assert nat_gr_from_book == stock_gr_from_book

        with CaptureQueriesContext(connections[test_alias]) as cap_gr:
            nat_gr_objs = list(
                W17TaggedEntry.objects.filter(pk__in=m2m_pks).prefetch_related(
                    "content_object", "content_object__entries"
                )
            )
        # 1 parent + 1 Book + 1 Video + 1 combined GenericRelation OR query = 4 queries
        assert len(cap_gr) == 4
        with CaptureQueriesContext(connections[test_alias]) as cap_gr_acc:
            nat_gr_from_entry = [
                (e.label, [x.label for x in e.content_object.entries.all()]) for e in nat_gr_objs
            ]
        assert len(cap_gr_acc) == 0
        assert nat_gr_from_entry == stock_gr_from_entry

    # 6. Error cases matching stock Django
    with stochelo.patch_django(), _route_db(test_alias):
        # Duplicate model in GenericPrefetch
        with pytest.raises(ValueError, match="Only one queryset is allowed for each content type"):
            list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                    GenericPrefetch(
                        "content_object",
                        [W17Book.objects.all(), W17Book.objects.filter(published=True)],
                    )
                )
            )

        # Duplicate concrete + proxy when for_concrete_model=True
        with pytest.raises(ValueError, match="Only one queryset is allowed for each content type"):
            list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                    GenericPrefetch(
                        "content_object",
                        [W17Book.objects.all(), W17BookProxy.objects.all()],
                    )
                )
            )

        # GenericPrefetch values() / values_list() / raw()
        with pytest.raises(ValueError, match="cannot use raw"):
            GenericPrefetch("content_object", [W17Book.objects.values("pk")])
        with pytest.raises(ValueError, match="cannot use raw"):
            GenericPrefetch("content_object", [W17Book.objects.values_list("pk")])
        with pytest.raises(ValueError, match="cannot use raw"):
            GenericPrefetch("content_object", [W17Book.objects.raw("SELECT id FROM stochelo_w17_book")])

        # GenericPrefetch with len != 1 on non-GFK relation
        with pytest.raises(ValueError, match="should have a length of 1"):
            list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                    GenericPrefetch("owner", [W17Owner.objects.all(), W17Book.objects.all()])
                )
            )

        # to_attr conflicting with existing field (matches stock Django)
        with pytest.raises(ValueError, match="conflicts with a field"):
            list(
                W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                    GenericPrefetch(
                        "content_object", [W17Book.objects.all()], to_attr="content_object"
                    )
                )
            )


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_gfk_datetime_key_uses_field_serialization(request, aliases):
    standard, native, _ = request.getfixturevalue(aliases)
    with _route_db(standard):
        event = W17Event.objects.create(start=datetime(2025, 3, 2, 12, 15, 1, 123456))
        ct = ContentType.objects.get_for_model(W17Event)
        entries = [
            W17TaggedEntry.objects.create(label="event", content_type=ct, object_id=value)
            for value in (event.pk.isoformat(), str(event.pk))
        ]

    def scenario(alias):
        with _route_db(alias):
            qs = W17TaggedEntry.objects.filter(pk__in=[e.pk for e in entries]).order_by("pk")
            first, second = qs.prefetch_related("content_type", "content_object")
            with CaptureQueriesContext(connections[alias]) as queries:
                assert first.content_object == event
                assert second.content_object is None
            assert len(queries) == 0
            selected = GenericPrefetch("content_object", [W17Event.objects.all()], to_attr="event")
            assert [entry.event for entry in qs.prefetch_related(selected)] == [event, None]

    scenario(standard)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


def test_gfk_prefetch_sqlite_parity(sqlite_aliases):
    std_alias, uni_alias, seeded = sqlite_aliases
    _run_gfk_parity_suite(std_alias, std_alias, seeded)
    _run_gfk_parity_suite(std_alias, uni_alias, seeded)


def test_gfk_prefetch_postgres_parity(pg_aliases):
    std_alias, uni_alias, seeded = pg_aliases
    _run_gfk_parity_suite(std_alias, std_alias, seeded)
    _run_gfk_parity_suite(std_alias, uni_alias, seeded)


# =============================================================================
# 3. Multi-ContentType PostgreSQL 18 TCP Pipelining Verification
# =============================================================================


def test_multi_ct_postgres_tcp_pipelining(pg_aliases):
    std_alias, uni_alias, seeded = pg_aliases
    core_pks = seeded["core_pks"]
    authored_pks = seeded["authored_pks"]

    # Warm ContentType cache on uni_alias so pipelined queries hit target tables directly.
    with _route_db(uni_alias):
        for mdl in (W17Book, W17Video, W17Podcast, W17UuidDoc, W17CharItem):
            ContentType.objects.get_for_model(mdl)

    with _route_db(std_alias):
        stock_multi = [
            (e.label, _describe_target(e.content_object))
            for e in W17TaggedEntry.objects.filter(pk__in=core_pks)
            .prefetch_related("content_object")
        ]
        stock_combined = [
            (
                e.label,
                _describe_target(e.content_object),
                e.owner.handle if e.owner else None,
                [l.name for l in e.labels.all()],
            )
            for e in W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                "content_object", "owner", "labels"
            )
        ]
        stock_gp = [
            (e.label, _describe_target(e.content_object))
            for e in W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [
                        W17Book.objects.filter(published=True),
                        W17Video.objects.filter(duration__gte=30),
                        W17Podcast.objects.filter(episodes__gte=5),
                    ],
                )
            )
        ]

    with stochelo.patch_django(), stochelo.direct_driver(), _route_db(uni_alias):
        # 1. Single lookup GFK spanning 5 target models (int, UUID, CharField PKs) -> 1 TCP batch
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        objs_multi = list(
            W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related("content_object")
        )
        wsnap = stochelo.get_wire_telemetry()
        tsnap = stochelo.get_telemetry()
        assert tsnap.fallback_executions == 0, tsnap
        assert wsnap.direct_wire_fallbacks == 0, wsnap
        assert wsnap.pipelined_batches == 1, wsnap
        assert wsnap.pipelined_queries == 5, wsnap
        assert [(e.label, _describe_target(e.content_object)) for e in objs_multi] == stock_multi

        # 2. Combined GFK (5 CTs) + forward FK ("owner") + M2M ("labels") -> 1 TCP batch of 7 queries
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        objs_comb = list(
            W17TaggedEntry.objects.filter(pk__in=core_pks).prefetch_related(
                "content_object", "owner", "labels"
            )
        )
        wsnap_comb = stochelo.get_wire_telemetry()
        tsnap_comb = stochelo.get_telemetry()
        assert tsnap_comb.fallback_executions == 0, tsnap_comb
        assert wsnap_comb.direct_wire_fallbacks == 0, wsnap_comb
        assert wsnap_comb.pipelined_batches == 1, wsnap_comb
        assert wsnap_comb.pipelined_queries == 7, wsnap_comb
        assert [
            (
                e.label,
                _describe_target(e.content_object),
                e.owner.handle if e.owner else None,
                [l.name for l in e.labels.all()],
            )
            for e in objs_comb
        ] == stock_combined

        # 3. Multi-CT GenericPrefetch with custom filters -> 1 TCP batch of 3 queries
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        objs_gp = list(
            W17TaggedEntry.objects.filter(pk__in=authored_pks).prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [
                        W17Book.objects.filter(published=True),
                        W17Video.objects.filter(duration__gte=30),
                        W17Podcast.objects.filter(episodes__gte=5),
                    ],
                )
            )
        )
        wsnap_gp = stochelo.get_wire_telemetry()
        tsnap_gp = stochelo.get_telemetry()
        assert tsnap_gp.fallback_executions == 0, tsnap_gp
        assert wsnap_gp.direct_wire_fallbacks == 0, wsnap_gp
        assert wsnap_gp.pipelined_batches == 1, wsnap_gp
        assert wsnap_gp.pipelined_queries == 3, wsnap_gp
        assert [(e.label, _describe_target(e.content_object)) for e in objs_gp] == stock_gp

        # 4. Standalone prefetch_related_objects across 3+ CTs -> 1 TCP batch
        bare_objs = list(W17IntTaggedEntry.objects.all())
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        models.prefetch_related_objects(bare_objs, "content_object")
        wsnap_sa = stochelo.get_wire_telemetry()
        tsnap_sa = stochelo.get_telemetry()
        assert tsnap_sa.fallback_executions == 0, tsnap_sa
        assert wsnap_sa.direct_wire_fallbacks == 0, wsnap_sa
        assert wsnap_sa.pipelined_batches == 1, wsnap_sa
        assert wsnap_sa.pipelined_queries == 3, wsnap_sa


# =============================================================================
# 4. SQLite & PostgreSQL 18 Multi-CT GFK Microbenchmark
# =============================================================================


def _seed_gfk_benchmark(alias: str) -> str:
    prefix = f"bm17_{uuid.uuid4().hex[:8]}"
    with _route_db(alias):
        author = W17Author.objects.create(name=f"{prefix}_author")
        books = W17Book.objects.bulk_create(
            [W17Book(title=f"{prefix}_b{i}", author=author) for i in range(50)]
        )
        videos = W17Video.objects.bulk_create(
            [W17Video(title=f"{prefix}_v{i}", duration=10 + i, author=author) for i in range(50)]
        )
        podcasts = W17Podcast.objects.bulk_create(
            [W17Podcast(title=f"{prefix}_p{i}", episodes=i + 1, author=author) for i in range(50)]
        )
        ct_b = ContentType.objects.get_for_model(W17Book)
        ct_v = ContentType.objects.get_for_model(W17Video)
        ct_p = ContentType.objects.get_for_model(W17Podcast)
        entries = []
        for i in range(50):
            entries.append(
                W17IntTaggedEntry(label=f"{prefix}_e_{i}_b", content_type=ct_b, object_id=books[i].pk)
            )
            entries.append(
                W17IntTaggedEntry(label=f"{prefix}_e_{i}_v", content_type=ct_v, object_id=videos[i].pk)
            )
            entries.append(
                W17IntTaggedEntry(label=f"{prefix}_e_{i}_p", content_type=ct_p, object_id=podcasts[i].pk)
            )
        W17IntTaggedEntry.objects.bulk_create(entries)
    return prefix


def _cleanup_gfk_benchmark(alias: str, prefix: str) -> None:
    with _route_db(alias):
        W17IntTaggedEntry.objects.filter(label__startswith=prefix).delete()
        W17Book.objects.filter(title__startswith=prefix).delete()
        W17Video.objects.filter(title__startswith=prefix).delete()
        W17Podcast.objects.filter(title__startswith=prefix).delete()
        W17Author.objects.filter(name__startswith=prefix).delete()


def _median_us(fn, *, warmup: int = 3, iters: int = 15) -> float:
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(iters):
        t0 = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - t0) / 1000.0)
    return statistics.median(samples)


def _run_gfk_microbenchmark(
    stock_alias: str, native_alias: str, label: str
) -> tuple[float, float, float]:
    prefix = _seed_gfk_benchmark(stock_alias)
    try:
        for alias in (stock_alias, native_alias):
            with _route_db(alias):
                for mdl in (W17Book, W17Video, W17Podcast):
                    ContentType.objects.get_for_model(mdl)

        def gfk_work(alias: str) -> int:
            with _route_db(alias):
                rows = list(
                    W17IntTaggedEntry.objects.filter(label__startswith=prefix).prefetch_related(
                        "content_object"
                    )
                )
                return sum(1 for r in rows if r.content_object is not None)

        assert gfk_work(stock_alias) == 150
        stock_us = _median_us(lambda: gfk_work(stock_alias))

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            assert gfk_work(native_alias) == 150
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, snap
            native_us = _median_us(lambda: gfk_work(native_alias))

        speedup = stock_us / max(native_us, 0.1)
        print(
            f"\n[GFK Bench {label}] multi-CT(150 rows x 3 CTs): "
            f"stock={stock_us:.1f}us stochelo={native_us:.1f}us ({speedup:.2f}x)"
        )
        return stock_us, native_us, speedup
    finally:
        _cleanup_gfk_benchmark(stock_alias, prefix)


def test_gfk_microbenchmark_sqlite(sqlite_aliases):
    std_alias, uni_alias, _ = sqlite_aliases
    _, _, speedup = _run_gfk_microbenchmark(std_alias, uni_alias, "SQLite")
    assert speedup > 1.0


def test_gfk_microbenchmark_postgres(pg_aliases):
    std_alias, uni_alias, _ = pg_aliases
    _, _, speedup = _run_gfk_microbenchmark(std_alias, uni_alias, "PG18")
    assert speedup > 1.0
