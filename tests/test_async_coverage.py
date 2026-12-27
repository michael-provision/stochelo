import asyncio
import datetime
from decimal import Decimal
import os
import time

from asgiref.sync import sync_to_async
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-async-coverage",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.db import NotSupportedError, connections, models
from django.db.models import Avg, Count, Max, Min, Prefetch, Sum
import pytest

import stochelo
from stochelo.async_wire import AsyncWireTelemetrySnapshot


class W17MediaGroup(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, default="NA")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_media_group"
        ordering = ["id"]


class W17Publisher(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, default="US")
    media_group = models.ForeignKey(
        W17MediaGroup, on_delete=models.SET_NULL, null=True, related_name="publishers"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_publisher"
        ordering = ["id"]


class W17Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_tag"
        ordering = ["id"]


class W17Collaborator(models.Model):
    handle = models.CharField(max_length=48, unique=True)
    role = models.CharField(max_length=48, default="editor")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_collaborator"
        ordering = ["id"]


class W17GenericNote(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_generic_note"
        ordering = ["id"]


class W17Author(models.Model):
    name = models.CharField(max_length=64)
    bio = models.CharField(max_length=128, default="")
    home_pub = models.ForeignKey(
        W17Publisher, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    tags = models.ManyToManyField(W17Tag, related_name="authors")
    collaborators = models.ManyToManyField(
        W17Collaborator,
        through="W17CollabMembership",
        related_name="authors",
    )
    generic_notes = GenericRelation(W17GenericNote)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_author"
        ordering = ["id"]


class W17CollabMembership(models.Model):
    author = models.ForeignKey(W17Author, on_delete=models.CASCADE)
    collaborator = models.ForeignKey(W17Collaborator, on_delete=models.CASCADE)
    since_year = models.IntegerField(default=2024)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_collab_membership"
        ordering = ["id"]


class W17Profile(models.Model):
    author = models.OneToOneField(W17Author, on_delete=models.CASCADE, related_name="profile")
    website = models.CharField(max_length=128)
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_profile"
        ordering = ["id"]


class W17Book(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    author = models.ForeignKey(W17Author, on_delete=models.CASCADE, related_name="books")
    publisher = models.ForeignKey(
        W17Publisher, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    title = models.CharField(max_length=96)
    pages = models.IntegerField(default=100)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("9.99"))
    published_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_book"
        ordering = ["id"]
        get_latest_by = "published_at"


class W17Award(models.Model):
    author = models.ForeignKey(W17Author, on_delete=models.CASCADE, related_name="awards")
    title = models.CharField(max_length=64)
    year = models.IntegerField(default=2025)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_award"
        ordering = ["id"]


class W17Review(models.Model):
    author = models.ForeignKey(W17Author, on_delete=models.CASCADE, related_name="reviews")
    rating = models.IntegerField(default=5)
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_review"
        ordering = ["id"]


class W17BaseItem(models.Model):
    code = models.CharField(max_length=48, unique=True)
    base_title = models.CharField(max_length=64)
    base_score = models.IntegerField(default=0)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_base_item"
        ordering = ["id"]
        get_latest_by = "created_at"


class W17SpecialBook(W17BaseItem):
    edition = models.CharField(max_length=32)
    extra_pages = models.IntegerField(default=10)
    author = models.ForeignKey(
        W17Author, on_delete=models.SET_NULL, null=True, related_name="special_books"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_special_book"
        ordering = ["base_score", "id"]
        get_latest_by = "created_at"


class W17CollectorBook(W17SpecialBook):
    serial_no = models.IntegerField(unique=True)
    signed = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_collector_book"
        ordering = ["serial_no"]
        get_latest_by = "serial_no"


class W17ProxySpecialBook(W17SpecialBook):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-base_score", "id"]


W17_MODELS = [
    ContentType,
    W17MediaGroup,
    W17Publisher,
    W17Tag,
    W17Collaborator,
    W17Author,
    W17CollabMembership,
    W17Profile,
    W17Book,
    W17Award,
    W17Review,
    W17GenericNote,
    W17BaseItem,
    W17SpecialBook,
    W17CollectorBook,
]

W17_TABLES_DROP_ORDER = [
    "stochelo_w17_collector_book",
    "stochelo_w17_special_book",
    "stochelo_w17_base_item",
    "stochelo_w17_generic_note",
    "stochelo_w17_review",
    "stochelo_w17_award",
    "stochelo_w17_book",
    "stochelo_w17_profile",
    "stochelo_w17_collab_membership",
    "stochelo_w17_author_tags",
    "stochelo_w17_author",
    "stochelo_w17_collaborator",
    "stochelo_w17_tag",
    "stochelo_w17_publisher",
    "stochelo_w17_media_group",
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
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn.close()
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _pg_cfg(
    engine: str = "stochelo.backends.postgresql",
    *,
    options: dict | None = None,
) -> dict:
    cfg: dict = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "OPTIONS": dict(options) if options is not None else {},
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _seed_dataset(alias: str) -> dict:
    base_dt = datetime.datetime(2026, 2, 1, 9, 0, 0, tzinfo=datetime.timezone.utc)
    g1 = W17MediaGroup.objects.using(alias).create(name="NorthMedia", region="US")
    g2 = W17MediaGroup.objects.using(alias).create(name="EuroPress", region="EU")

    p1 = W17Publisher.objects.using(alias).create(name="PressNorth", country="US", media_group=g1)
    p2 = W17Publisher.objects.using(alias).create(name="PressSouth", country="UK", media_group=g2)
    p3 = W17Publisher.objects.using(alias).create(name="PressIndie", country="JP", media_group=None)

    t1 = W17Tag.objects.using(alias).create(slug="systems", label="Systems")
    t2 = W17Tag.objects.using(alias).create(slug="databases", label="Databases")
    t3 = W17Tag.objects.using(alias).create(slug="compilers", label="Compilers")
    t4 = W17Tag.objects.using(alias).create(slug="async", label="Async")

    c1 = W17Collaborator.objects.using(alias).create(handle="ed-alice", role="editor")
    c2 = W17Collaborator.objects.using(alias).create(handle="rev-bob", role="reviewer")

    a1 = W17Author.objects.using(alias).create(name="Ada", bio="Engines pioneer", home_pub=p1)
    a2 = W17Author.objects.using(alias).create(name="Grace", bio="Compiler architect", home_pub=p2)
    a3 = W17Author.objects.using(alias).create(name="Ken", bio="OS designer", home_pub=None)

    a1.tags.set([t1, t2, t4])
    a2.tags.set([t2, t3])

    W17CollabMembership.objects.using(alias).create(author=a1, collaborator=c1, since_year=2023)
    W17CollabMembership.objects.using(alias).create(author=a1, collaborator=c2, since_year=2025)
    W17CollabMembership.objects.using(alias).create(author=a2, collaborator=c2, since_year=2024)

    W17Profile.objects.using(alias).create(author=a1, website="https://ada.example", verified=True)
    W17Profile.objects.using(alias).create(author=a2, website="https://grace.example", verified=False)

    books = [
        W17Book.objects.using(alias).create(
            slug="engines",
            author=a1,
            publisher=p1,
            title="Engines",
            pages=320,
            price=Decimal("24.50"),
            published_at=base_dt,
        ),
        W17Book.objects.using(alias).create(
            slug="notes",
            author=a1,
            publisher=p3,
            title="Notes",
            pages=180,
            price=Decimal("14.00"),
            published_at=base_dt + datetime.timedelta(hours=1),
        ),
        W17Book.objects.using(alias).create(
            slug="compilers",
            author=a2,
            publisher=p2,
            title="Compilers",
            pages=410,
            price=Decimal("39.95"),
            published_at=base_dt + datetime.timedelta(hours=2),
        ),
        W17Book.objects.using(alias).create(
            slug="kernels",
            author=a3,
            publisher=None,
            title="Kernels",
            pages=250,
            price=Decimal("29.00"),
            published_at=base_dt + datetime.timedelta(hours=3),
        ),
    ]

    W17Award.objects.using(alias).bulk_create(
        [
            W17Award(author=a1, title="Pioneer", year=2023),
            W17Award(author=a1, title="Distinction", year=2025),
            W17Award(author=a2, title="Medal", year=2024),
        ]
    )
    W17Review.objects.using(alias).bulk_create(
        [
            W17Review(author=a1, rating=5, body="Essential"),
            W17Review(author=a1, rating=3, body="Dense"),
            W17Review(author=a2, rating=5, body="Clear"),
            W17Review(author=a2, rating=4, body="Thorough"),
        ]
    )

    ct_author, _ = ContentType.objects.using(alias).get_or_create(
        app_label="contenttypes", model="w17author"
    )
    W17GenericNote.objects.using(alias).create(
        content_type=ct_author, object_id=a1.pk, body="generic-ada"
    )

    sb1 = W17SpecialBook.objects.using(alias).create(
        code="sb-1",
        base_title="Special One",
        base_score=20,
        created_at=base_dt,
        edition="first",
        extra_pages=16,
        author=a1,
    )
    sb2 = W17SpecialBook.objects.using(alias).create(
        code="sb-2",
        base_title="Special Two",
        base_score=10,
        created_at=base_dt + datetime.timedelta(hours=4),
        edition="second",
        extra_pages=24,
        author=a2,
    )
    cb1 = W17CollectorBook.objects.using(alias).create(
        code="cb-1",
        base_title="Collector Alpha",
        base_score=50,
        created_at=base_dt + datetime.timedelta(hours=5),
        edition="gold",
        extra_pages=48,
        author=a1,
        serial_no=101,
        signed=True,
    )
    cb2 = W17CollectorBook.objects.using(alias).create(
        code="cb-2",
        base_title="Collector Beta",
        base_score=40,
        created_at=base_dt + datetime.timedelta(hours=6),
        edition="silver",
        extra_pages=32,
        author=a3,
        serial_no=202,
        signed=False,
    )

    return {
        "groups": [g1, g2],
        "publishers": [p1, p2, p3],
        "tags": [t1, t2, t3, t4],
        "collaborators": [c1, c2],
        "authors": [a1, a2, a3],
        "books": books,
        "special_books": [sb1, sb2],
        "collector_books": [cb1, cb2],
    }


@pytest.fixture(scope="module")
def sqlite_alias(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w17") / "w17_async.sqlite3"
    alias = "w17_sqlite"
    _register_alias(alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)})
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for mdl in W17_MODELS:
            if mdl is ContentType:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='django_content_type'"
                    )
                    if cur.fetchone() is None:
                        editor.create_model(mdl)
            else:
                editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_setup():
    uni_alias = "w17_pg_uni"
    std_alias = "w17_pg_std"
    pgb_alias = "w17_pg_pgbouncer"
    _register_alias(uni_alias, _pg_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
            for tbl in W17_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
            cur.execute("SELECT to_regclass('public.django_content_type')")
            has_ct = cur.fetchone()[0] is not None
    except Exception as exc:
        _unregister_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    with conn.schema_editor() as editor:
        for mdl in W17_MODELS:
            if mdl is ContentType and has_ct:
                continue
            editor.create_model(mdl)
    seeded = _seed_dataset(uni_alias)

    _register_alias(std_alias, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(
        pgb_alias,
        _pg_cfg("stochelo.backends.postgresql", options={"prepare_threshold": None}),
    )
    try:
        yield uni_alias, std_alias, pgb_alias, seeded
    finally:
        stochelo.configure_async_pool()
        stochelo.reset_pool_stats()
        stochelo.close_direct_connections()
        try:
            with connections[uni_alias].cursor() as cur:
                for tbl in W17_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(pgb_alias)
            _unregister_alias(std_alias)
            _unregister_alias(uni_alias)


def test_async_telemetry_snapshot_backward_compat_and_sqlite_combinator_named(sqlite_alias):
    snap_min = AsyncWireTelemetrySnapshot(async_wire_executions=3, async_wire_fallbacks=0)
    assert snap_min.async_prefetch_queries == 0
    assert snap_min.async_prefetch_concurrent_batches == 0
    assert snap_min.fallback_reasons == {}

    alias, _seeded = sqlite_alias
    q1 = W17Book.objects.using(alias).filter(pages__lte=250).order_by()
    q2 = W17Book.objects.using(alias).filter(pages__gte=300).order_by()
    stock_named = list(q1.union(q2).order_by("slug").values_list("slug", "pages", named=True))
    stock_pre_named = list(
        q1.values_list("slug", "pages", named=True)
        .union(q2.values_list("slug", "pages", named=True))
        .order_by("slug")
    )
    assert [(r.slug, r.pages) for r in stock_named] == [
        ("compilers", 410),
        ("engines", 320),
        ("kernels", 250),
        ("notes", 180),
    ]
    assert stock_named == stock_pre_named

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        q1n = W17Book.objects.using(alias).filter(pages__lte=250).order_by()
        q2n = W17Book.objects.using(alias).filter(pages__gte=300).order_by()
        got_named = list(q1n.union(q2n).order_by("slug").values_list("slug", "pages", named=True))
        got_pre = list(
            q1n.values_list("slug", "pages", named=True)
            .union(q2n.values_list("slug", "pages", named=True))
            .order_by("slug")
        )
        tsnap = stochelo.get_telemetry()
    assert got_named == stock_named
    assert got_pre == stock_pre_named
    assert tsnap.fallback_executions == 0, tsnap


def test_async_only_and_defer_with_select_related_postgres(pg_setup):
    uni_alias, std_alias, _pgb_alias, seeded = pg_setup
    b0 = seeded["books"][0]

    async def _run_defer_matrix(alias: str) -> dict:
        out: dict = {}

        only_list = await stochelo.alist(
            W17Book.objects.using(alias).only("title").order_by("slug")
        )
        out["only_list"] = [
            (b.pk, b.title, sorted(b.get_deferred_fields())) for b in only_list
        ]

        # Lazy deferred load still works on hydrated instances
        lazy_pages = await sync_to_async(lambda obj: obj.pages)(only_list[0])
        out["lazy_pages"] = lazy_pages
        out["after_lazy_deferred"] = sorted(only_list[0].get_deferred_fields())

        defer_iter = [
            (b.pk, b.title, b.pages, sorted(b.get_deferred_fields()))
            async for b in W17Book.objects.using(alias).defer("price", "published_at").order_by("slug")
        ]
        out["defer_aiter"] = defer_iter

        defer_clear = await stochelo.alist(
            W17Book.objects.using(alias).defer("price").defer(None).order_by("slug")
        )
        out["defer_clear"] = [sorted(b.get_deferred_fields()) for b in defer_clear]

        sr_only = await stochelo.alist(
            W17Book.objects.using(alias)
            .select_related("author")
            .only("title", "author__name")
            .order_by("slug")
        )
        out["sr_only"] = [
            (
                b.title,
                sorted(b.get_deferred_fields()),
                b._state.fields_cache["author"].name,
                sorted(b._state.fields_cache["author"].get_deferred_fields()),
            )
            for b in sr_only
        ]

        sr_defer = await stochelo.alist(
            W17Book.objects.using(alias)
            .select_related("author", "publisher")
            .defer("price", "author__bio", "publisher__country")
            .order_by("slug")
        )
        out["sr_defer"] = [
            (
                b.title,
                sorted(b.get_deferred_fields()),
                b._state.fields_cache["author"].name,
                sorted(b._state.fields_cache["author"].get_deferred_fields()),
                (
                    b._state.fields_cache["publisher"].name
                    if b._state.fields_cache["publisher"] is not None
                    else None
                ),
                (
                    sorted(b._state.fields_cache["publisher"].get_deferred_fields())
                    if b._state.fields_cache["publisher"] is not None
                    else None
                ),
            )
            for b in sr_defer
        ]

        got_get = await W17Book.objects.using(alias).only("title").aget(pk=b0.pk)
        out["aget"] = (got_get.pk, got_get.title, sorted(got_get.get_deferred_fields()))

        got_first = await W17Book.objects.using(alias).only("slug").order_by("slug").afirst()
        got_last = await W17Book.objects.using(alias).only("slug").order_by("slug").alast()
        out["afirst"] = (got_first.slug, sorted(got_first.get_deferred_fields()))
        out["alast"] = (got_last.slug, sorted(got_last.get_deferred_fields()))

        it_rows = [
            (b.slug, sorted(b.get_deferred_fields()))
            async for b in W17Book.objects.using(alias)
            .only("slug")
            .order_by("slug")
            .aiterator(chunk_size=2)
        ]
        out["aiterator"] = it_rows

        bulk_pk = await W17Book.objects.using(alias).only("title").ain_bulk([b0.pk])
        out["ain_bulk_pk"] = {
            k: (v.title, sorted(v.get_deferred_fields())) for k, v in bulk_pk.items()
        }
        bulk_slug = await W17Book.objects.using(alias).only("slug", "title").ain_bulk(
            ["engines", "notes"], field_name="slug"
        )
        out["ain_bulk_slug"] = {
            k: (v.title, sorted(v.get_deferred_fields())) for k, v in bulk_slug.items()
        }

        if django.VERSION >= (6, 1):
            from django.core.exceptions import FieldFetchBlocked
            from django.db.models.fetch_modes import FETCH_RAISE

            books = W17Book.objects.using(alias).fetch_mode(FETCH_RAISE).only("title")
            profiles = W17Profile.objects.using(alias).fetch_mode(FETCH_RAISE)
            with pytest.raises(FieldFetchBlocked):
                await books.ain_bulk(["engines"], field_name="slug")
            with pytest.raises(FieldFetchBlocked):
                await profiles.ain_bulk(field_name="author")
            assert await books.ain_bulk(["unknown"], field_name="slug") == {}
            assert await books.ain_bulk([], field_name="pages") == {}
            loaded = await profiles.select_related("author").ain_bulk(field_name="author")
            out["profile_keys"] = sorted(author.pk for author in loaded)

        earliest = await W17Book.objects.using(alias).only("slug").aearliest("pages")
        latest = await W17Book.objects.using(alias).only("slug").alatest("pages")
        out["aearliest"] = (earliest.slug, sorted(earliest.get_deferred_fields()))
        out["alatest"] = (latest.slug, sorted(latest.get_deferred_fields()))

        return out

    stock_out = asyncio.run(_run_defer_matrix(std_alias))

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (uni_alias, std_alias):
            stochelo.reset_async_wire_telemetry()
            got_out = asyncio.run(_run_defer_matrix(alias))
            tel = stochelo.get_async_wire_telemetry()
            assert got_out == stock_out
            assert tel.async_wire_fallbacks == 0, (alias, tel)
            assert tel.async_wire_executions >= 12, (alias, tel)

        # Deferring a select_related field raises FieldError matching stock Django
        async def _check_conflict() -> None:
            with pytest.raises(FieldError):
                await stochelo.alist(
                    W17Book.objects.using(uni_alias).select_related("author").defer("author")
                )

        asyncio.run(_check_conflict())


def test_async_combinators_full_matrix_postgres(pg_setup):
    uni_alias, std_alias, _pgb_alias, _seeded = pg_setup

    async def _run_comb_matrix(alias: str) -> dict:
        out: dict = {}
        q_small = W17Book.objects.using(alias).filter(pages__lte=320)
        q_big = W17Book.objects.using(alias).filter(pages__gte=250)
        q_one = W17Book.objects.using(alias).filter(slug="engines")
        q_none = W17Book.objects.using(alias).none()

        out["union_distinct"] = [
            b.slug for b in await stochelo.alist(q_small.union(q_big).order_by("slug"))
        ]
        out["union_all"] = [
            b.slug
            for b in await stochelo.alist(q_small.union(q_big, all=True).order_by("slug"))
        ]
        out["intersection"] = [
            b.slug for b in await stochelo.alist(q_small.intersection(q_big).order_by("slug"))
        ]
        out["difference"] = [
            b.slug for b in await stochelo.alist(q_small.difference(q_big).order_by("slug"))
        ]
        out["union_slice"] = [
            b.slug for b in await stochelo.alist(q_small.union(q_big).order_by("slug")[1:3])
        ]
        out["union_aiter"] = [
            b.slug async for b in q_small.union(q_big).order_by("-pages")
        ]
        out["union_aiterator"] = [
            b.slug async for b in q_small.union(q_big).order_by("slug").aiterator(chunk_size=2)
        ]

        out["values"] = await stochelo.alist(
            q_small.union(q_big).values("slug", "pages").order_by("slug")
        )
        out["values_extra_order"] = await stochelo.alist(
            q_small.union(q_big).values("slug").order_by("-pages")
        )
        out["values_list"] = await stochelo.alist(
            q_small.union(q_big).values_list("slug", "pages").order_by("slug")
        )
        out["values_list_flat"] = await stochelo.alist(
            q_small.union(q_big).values_list("slug", flat=True).order_by("slug")
        )
        named_rows = await stochelo.alist(
            q_small.union(q_big).values_list("slug", "pages", named=True).order_by("slug")
        )
        out["values_list_named"] = [(r.slug, r.pages) for r in named_rows]
        pre_named_rows = await stochelo.alist(
            q_small.values_list("slug", "pages", named=True)
            .union(q_big.values_list("slug", "pages", named=True))
            .order_by("slug")
        )
        out["values_list_pre_named"] = [(r.slug, r.pages) for r in pre_named_rows]

        out["acount_union"] = await q_small.union(q_big).acount()
        out["acount_union_all"] = await q_small.union(q_big, all=True).acount()
        out["acount_inter"] = await q_small.intersection(q_big).acount()
        out["acount_diff"] = await q_small.difference(q_big).acount()
        out["acount_sliced"] = await q_small.union(q_big)[:2].acount()
        out["acount_empty"] = await q_none.union(q_none).acount()

        out["aexists_union"] = await q_small.union(q_big).aexists()
        out["aexists_inter"] = await q_small.intersection(q_big).aexists()
        out["aexists_diff_empty"] = await q_one.difference(q_small).aexists()
        out["aexists_empty"] = await q_none.intersection(q_big).aexists()

        first_obj = await q_small.union(q_big).order_by("pages").afirst()
        last_obj = await q_small.union(q_big).order_by("pages").alast()
        unordered_first = await q_small.union(q_big).afirst()
        unordered_last = await q_small.union(q_big).alast()
        out["afirst_ordered"] = first_obj.slug if first_obj else None
        out["alast_ordered"] = last_obj.slug if last_obj else None
        out["afirst_unordered"] = unordered_first.slug if unordered_first else None
        out["alast_unordered"] = unordered_last.slug if unordered_last else None

        got_one = await q_one.union(q_none).aget()
        out["aget_one"] = got_one.slug

        with pytest.raises(W17Book.DoesNotExist):
            await q_one.difference(q_small).aget()
        with pytest.raises(W17Book.MultipleObjectsReturned):
            await q_small.union(q_big).aget()
        with pytest.raises(NotSupportedError):
            await q_small.union(q_big).aget(slug="engines")

        return out

    stock_out = asyncio.run(_run_comb_matrix(std_alias))

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (uni_alias, std_alias):
            stochelo.reset_async_wire_telemetry()
            got_out = asyncio.run(_run_comb_matrix(alias))
            tel = stochelo.get_async_wire_telemetry()
            assert got_out == stock_out
            assert tel.async_wire_fallbacks == 0, (alias, tel)
            assert tel.async_wire_executions >= 25, (alias, tel)


def test_async_mti_and_proxy_over_mti_postgres(pg_setup):
    uni_alias, std_alias, _pgb_alias, seeded = pg_setup
    sb1, sb2 = seeded["special_books"]
    cb1, cb2 = seeded["collector_books"]

    async def _run_mti_matrix(alias: str) -> dict:
        out: dict = {}

        # 2-level concrete MTI
        sbs = await stochelo.alist(W17SpecialBook.objects.using(alias).all())
        out["sb_list"] = [
            (type(x).__name__, x.code, x.base_title, x.base_score, x.edition, x.extra_pages)
            for x in sbs
        ]
        out["sb_aget"] = (
            await W17SpecialBook.objects.using(alias).aget(code="sb-1")
        ).edition
        out["sb_acount"] = await W17SpecialBook.objects.using(alias).filter(base_score__gte=20).acount()
        out["sb_aexists"] = await W17SpecialBook.objects.using(alias).filter(edition="gold").aexists()
        out["sb_afirst"] = (await W17SpecialBook.objects.using(alias).afirst()).code
        out["sb_alast"] = (await W17SpecialBook.objects.using(alias).alast()).code
        out["sb_aiter"] = [x.code async for x in W17SpecialBook.objects.using(alias).all()]
        out["sb_aiterator"] = [
            x.code async for x in W17SpecialBook.objects.using(alias).aiterator(chunk_size=2)
        ]
        sb_bulk = await W17SpecialBook.objects.using(alias).ain_bulk([sb1.pk, cb1.pk])
        out["sb_ain_bulk"] = sorted((k, v.code, v.edition) for k, v in sb_bulk.items())
        out["sb_aearliest"] = (await W17SpecialBook.objects.using(alias).aearliest()).code
        out["sb_alatest"] = (await W17SpecialBook.objects.using(alias).alatest()).code
        out["sb_acontains_true"] = await W17SpecialBook.objects.using(alias).acontains(sb1)
        out["sb_acontains_false"] = await W17SpecialBook.objects.using(alias).filter(
            base_score__gt=100
        ).acontains(sb1)
        out["sb_aaggregate"] = await W17SpecialBook.objects.using(alias).aaggregate(
            total_score=Sum("base_score"),
            max_extra=Max("extra_pages"),
            min_score=Min("base_score"),
            cnt=Count("pk"),
        )
        out["sb_values"] = await stochelo.alist(
            W17SpecialBook.objects.using(alias).values("code", "base_title", "edition")
        )
        out["sb_values_list"] = await stochelo.alist(
            W17SpecialBook.objects.using(alias).values_list("code", "extra_pages")
        )
        out["sb_values_flat"] = await stochelo.alist(
            W17SpecialBook.objects.using(alias).values_list("code", flat=True)
        )
        sb_named = await stochelo.alist(
            W17SpecialBook.objects.using(alias).values_list("code", "edition", named=True)
        )
        out["sb_values_named"] = [(r.code, r.edition) for r in sb_named]

        # only() / defer() on MTI (child field only, parent field only, defer parent, defer child)
        sb_only_child = await stochelo.alist(
            W17SpecialBook.objects.using(alias).only("edition")
        )
        out["sb_only_child"] = [
            (x.pk, x.edition, sorted(x.get_deferred_fields())) for x in sb_only_child
        ]
        sb_only_parent = await stochelo.alist(
            W17SpecialBook.objects.using(alias).only("base_title")
        )
        out["sb_only_parent"] = [
            (x.pk, x.base_title, sorted(x.get_deferred_fields())) for x in sb_only_parent
        ]
        sb_defer_parent = await stochelo.alist(
            W17SpecialBook.objects.using(alias).defer("base_title")
        )
        out["sb_defer_parent"] = [
            (x.pk, x.edition, sorted(x.get_deferred_fields())) for x in sb_defer_parent
        ]
        sb_sr = await stochelo.alist(
            W17SpecialBook.objects.using(alias).select_related("author")
        )
        out["sb_sr"] = [
            (x.code, x._state.fields_cache["author"].name if x._state.fields_cache["author"] else None)
            for x in sb_sr
        ]

        # 3-level concrete MTI
        cbs = await stochelo.alist(W17CollectorBook.objects.using(alias).all())
        out["cb_list"] = [
            (type(x).__name__, x.code, x.base_title, x.edition, x.serial_no, x.signed)
            for x in cbs
        ]
        out["cb_aaggregate"] = await W17CollectorBook.objects.using(alias).aaggregate(
            avg_score=Avg("base_score"), sum_serial=Sum("serial_no")
        )

        # Proxy-over-MTI (reverses default ordering to -base_score, id)
        proxies = await stochelo.alist(W17ProxySpecialBook.objects.using(alias).all())
        out["proxy_list"] = [
            (type(x).__name__, x.code, x.base_score, x.edition) for x in proxies
        ]
        out["proxy_afirst"] = (await W17ProxySpecialBook.objects.using(alias).afirst()).code
        out["proxy_alast"] = (await W17ProxySpecialBook.objects.using(alias).alast()).code
        out["proxy_aget"] = (await W17ProxySpecialBook.objects.using(alias).aget(pk=sb2.pk)).code
        out["proxy_acontains"] = await W17ProxySpecialBook.objects.using(alias).acontains(cb2)
        proxy_only = await stochelo.alist(
            W17ProxySpecialBook.objects.using(alias).only("edition")
        )
        out["proxy_only"] = [
            (type(x).__name__, x.edition, sorted(x.get_deferred_fields())) for x in proxy_only
        ]

        return out

    stock_out = asyncio.run(_run_mti_matrix(std_alias))

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (uni_alias, std_alias):
            stochelo.reset_async_wire_telemetry()
            got_out = asyncio.run(_run_mti_matrix(alias))
            tel = stochelo.get_async_wire_telemetry()
            assert got_out == stock_out
            assert tel.async_wire_fallbacks == 0, (alias, tel)
            assert tel.async_wire_executions >= 25, (alias, tel)


def _snapshot_authors(authors: list[W17Author], *, extra_attrs: tuple[str, ...] = ()) -> list:
    rows = []
    for a in authors:
        fc = a._state.fields_cache
        pc = a._prefetched_objects_cache
        pub = fc.get("home_pub")
        prof = fc.get("profile")
        pub_val = (
            (
                pub.name,
                pub._state.fields_cache["media_group"].name
                if pub._state.fields_cache.get("media_group") is not None
                else None,
            )
            if pub is not None
            else None
        )
        prof_val = (prof.website, prof.verified) if prof is not None else None
        books_val = None
        if "books" in pc:
            books_val = []
            for b in pc["books"]:
                b_pub = b._state.fields_cache.get("publisher")
                b_mg = (
                    b_pub._state.fields_cache.get("media_group").name
                    if (b_pub is not None and b_pub._state.fields_cache.get("media_group") is not None)
                    else None
                )
                books_val.append(
                    (b.slug, b.title, b.pages, b.price, b_pub.name if b_pub else None, b_mg)
                )
        awards_val = [(aw.title, aw.year) for aw in pc["awards"]] if "awards" in pc else None
        reviews_val = [(r.rating, r.body) for r in pc["reviews"]] if "reviews" in pc else None
        tags_val = [t.slug for t in pc["tags"]] if "tags" in pc else None
        collabs_val = (
            [(c.handle, c.role) for c in pc["collaborators"]] if "collaborators" in pc else None
        )
        specials_val = (
            [(s.code, s.base_title, s.edition) for s in pc["special_books"]]
            if "special_books" in pc
            else None
        )
        extras = {}
        for attr in extra_attrs:
            if hasattr(a, attr):
                val = getattr(a, attr)
                if isinstance(val, list):
                    extras[attr] = [
                        (
                            getattr(x, "slug", getattr(x, "title", getattr(x, "body", x.pk))),
                            (
                                x._state.fields_cache["publisher"].name
                                if isinstance(x, W17Book)
                                and x._state.fields_cache.get("publisher") is not None
                                else None
                            ),
                        )
                        for x in val
                    ]
                elif val is None:
                    extras[attr] = None
                else:
                    extras[attr] = getattr(val, "name", getattr(val, "website", val.pk))
        rows.append(
            (
                a.name,
                pub_val,
                prof_val,
                books_val,
                awards_val,
                reviews_val,
                tags_val,
                collabs_val,
                specials_val,
                extras,
            )
        )
    return rows


def test_async_iterator_prefetch_respects_chunks(pg_setup):
    native, standard, _, _ = pg_setup

    async def scenario(alias, size, *, direct=False):
        books = (
            W17Book.objects.using(alias)
            .filter(slug__in=["engines", "notes"])
            .prefetch_related("author")
            .order_by("id")
        )
        stream = books.aiterator(chunk_size=size)
        try:
            first = await anext(stream)
            if direct:
                assert stochelo.get_async_wire_telemetry().async_prefetch_queries == 1
            first.author.bio = "edited in memory"
            second = await anext(stream)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
            assert books._result_cache is None
            return first.author is second.author, second.author.bio == first.author.bio
        finally:
            await stream.aclose()

    assert asyncio.run(scenario(standard, 1)) == (False, False)
    assert asyncio.run(scenario(standard, 2)) == (True, True)
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (standard, native):
            for size in (1, 2):
                stochelo.reset_async_wire_telemetry()
                assert asyncio.run(scenario(alias, size, direct=True)) == (size == 2, size == 2)
                telemetry = stochelo.get_async_wire_telemetry()
                assert telemetry.async_prefetch_queries == (2 if size == 1 else 1)
                assert telemetry.async_wire_fallbacks == 0


def test_async_iterator_prefetch_uses_current_transaction(pg_setup, monkeypatch):
    alias, _, _, _ = pg_setup

    async def scenario():
        books = (
            W17Book.objects.using(alias)
            .filter(slug__in=["engines", "notes"])
            .prefetch_related("author")
            .order_by("id")
        )
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=alias):
                stream = books.aiterator(chunk_size=1)
                first = await anext(stream)
                author = W17Author.objects.using(alias).filter(pk=first.author_id)
                await author.aupdate(bio="pending")
                assert (await anext(stream)).author.bio == "pending"
                await stream.aclose()

                stream = books.aiterator(chunk_size=1)
                await anext(stream)
                original = models.sql.Query.add_q
                with monkeypatch.context() as patch:
                    patch.setattr(models.sql.Query, "add_q", lambda *a, **kw: original(*a, **kw))
                    with pytest.raises(NotSupportedError, match="aatomic"):
                        await anext(stream)
                raise RuntimeError("roll back")
        assert (await author.aget()).bio == first.author.bio

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(scenario())


def test_async_concurrent_prefetch_related_and_pgbouncer_postgres(pg_setup):
    uni_alias, std_alias, pgb_alias, seeded = pg_setup
    a1 = seeded["authors"][0]

    async def _run_prefetch_matrix(alias: str) -> dict:
        out: dict = {}

        # 1. 4-lookup concurrent batch (reverse FK x3 + M2M)
        qs_four = (
            W17Author.objects.using(alias)
            .prefetch_related("books", "awards", "reviews", "tags")
            .order_by("id")
        )
        four = await stochelo.alist(qs_four)
        assert qs_four._prefetch_done is True
        out["four"] = _snapshot_authors(four)

        # 2. 6-lookup mixed batch (forward FK, reverse O2O, reverse FK, M2M auto, M2M explicit through, MTI reverse FK)
        mixed = [
            a
            async for a in W17Author.objects.using(alias)
            .prefetch_related(
                "home_pub",
                "profile",
                "books",
                "tags",
                "collaborators",
                "special_books",
            )
            .order_by("id")
        ]
        out["mixed"] = _snapshot_authors(mixed)

        # 3. 3-hop nested chain + custom Prefetch(queryset=...select_related/filter/order_by) + to_attr + chained to_attr traversal
        rich = await stochelo.alist(
            W17Author.objects.using(alias)
            .prefetch_related(
                "books__publisher__media_group",
                "awards",
                "tags",
                Prefetch(
                    "reviews",
                    queryset=W17Review.objects.using(alias)
                    .filter(rating__gte=4)
                    .order_by("-rating", "id"),
                    to_attr="top_reviews",
                ),
                Prefetch(
                    "books",
                    queryset=W17Book.objects.using(alias)
                    .select_related("publisher")
                    .order_by("-pages"),
                    to_attr="sorted_books",
                ),
                Prefetch(
                    "home_pub",
                    queryset=W17Publisher.objects.using(alias).select_related("media_group"),
                    to_attr="pref_pub",
                ),
                Prefetch(
                    "profile",
                    queryset=W17Profile.objects.using(alias).filter(verified=True),
                    to_attr="verified_profile",
                ),
            )
            .order_by("id")
        )
        out["rich"] = _snapshot_authors(
            rich, extra_attrs=("top_reviews", "sorted_books", "pref_pub", "verified_profile")
        )

        # 4. Chained lookup through a to_attr created by earlier Prefetch
        chained_to_attr = await stochelo.alist(
            W17Author.objects.using(alias)
            .prefetch_related(
                Prefetch(
                    "books",
                    queryset=W17Book.objects.using(alias).order_by("-pages"),
                    to_attr="ordered_books",
                ),
                "ordered_books__publisher",
            )
            .order_by("id")
        )
        out["chained_to_attr"] = _snapshot_authors(
            chained_to_attr, extra_attrs=("ordered_books",)
        )

        # 5. Nested extra_lookups inside Prefetch(queryset=Model.objects.prefetch_related(...))
        extra_nested = await stochelo.alist(
            W17Author.objects.using(alias)
            .prefetch_related(
                Prefetch(
                    "books",
                    queryset=W17Book.objects.using(alias)
                    .filter(pages__gte=200)
                    .prefetch_related("publisher__media_group")
                    .order_by("slug"),
                )
            )
            .order_by("id")
        )
        out["extra_nested"] = _snapshot_authors(extra_nested)

        # 6. select_related + prefetch_related sharing first hop (zero-DB hop 0)
        sr_pf = await stochelo.alist(
            W17Book.objects.using(alias)
            .select_related("author")
            .prefetch_related("author__awards", "author__tags")
            .order_by("slug")
        )
        out["sr_pf"] = [
            (
                b.slug,
                b._state.fields_cache["author"].name,
                [aw.title for aw in b._state.fields_cache["author"]._prefetched_objects_cache["awards"]],
                [t.slug for t in b._state.fields_cache["author"]._prefetched_objects_cache["tags"]],
            )
            for b in sr_pf
        ]

        # 7. Empty root queryset marks _prefetch_done without running prefetch queries
        qs_empty = (
            W17Author.objects.using(alias)
            .filter(id=-1)
            .prefetch_related("books", "awards", "reviews", "tags")
        )
        empty_rows = await stochelo.alist(qs_empty)
        assert empty_rows == []
        assert qs_empty._prefetch_done is True

        # 8. aget, afirst, alast, aiterator, ain_bulk, aearliest, alatest with prefetch_related
        g1 = await W17Author.objects.using(alias).prefetch_related("books", "awards").aget(pk=a1.pk)
        out["aget_pf"] = _snapshot_authors([g1])

        f1 = await W17Author.objects.using(alias).prefetch_related("books", "tags").order_by("id").afirst()
        l1 = await W17Author.objects.using(alias).prefetch_related("books", "tags").order_by("id").alast()
        out["afirst_pf"] = _snapshot_authors([f1])
        out["alast_pf"] = _snapshot_authors([l1])

        qs_it = W17Author.objects.using(alias).prefetch_related("books", "awards").order_by("id")
        it_objs = [a async for a in qs_it.aiterator(chunk_size=2)]
        assert qs_it._result_cache is None
        out["aiterator_pf"] = _snapshot_authors(it_objs)

        bulk_pf = await W17Author.objects.using(alias).prefetch_related("books", "tags").ain_bulk(
            [a1.pk]
        )
        out["ain_bulk_pf"] = _snapshot_authors([bulk_pf[a1.pk]])

        e1 = await W17Author.objects.using(alias).prefetch_related("books").aearliest("id")
        lt1 = await W17Author.objects.using(alias).prefetch_related("books").alatest("id")
        out["aearliest_pf"] = _snapshot_authors([e1])
        out["alatest_pf"] = _snapshot_authors([lt1])

        return out

    stock_out = asyncio.run(_run_prefetch_matrix(std_alias))

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (uni_alias, std_alias):
            stochelo.reset_async_wire_telemetry()
            got_out = asyncio.run(_run_prefetch_matrix(alias))
            tel = stochelo.get_async_wire_telemetry()
            assert got_out == stock_out
            assert tel.async_wire_fallbacks == 0, (alias, tel)
            assert tel.async_prefetch_concurrent_batches >= 5, (alias, tel)
            assert tel.async_prefetch_queries >= 20, (alias, tel)

        # Verify empty root queryset runs 0 prefetch queries
        async def _check_empty_prefetch_queries() -> None:
            stochelo.reset_async_wire_telemetry()
            qs_e = (
                W17Author.objects.using(uni_alias)
                .filter(id=-1)
                .prefetch_related("books", "awards", "reviews", "tags")
            )
            res = await stochelo.alist(qs_e)
            assert res == []
            assert qs_e._prefetch_done is True
            tel_e = stochelo.get_async_wire_telemetry()
            assert tel_e.async_prefetch_queries == 0
            assert tel_e.async_prefetch_concurrent_batches == 0
            assert tel_e.async_wire_fallbacks == 0

        asyncio.run(_check_empty_prefetch_queries())

        # Verify prepare_threshold=None creates 0 PostgreSQL prepared statements across all 4 features
        async def _check_zero_prepared_statements() -> None:
            stochelo.close_direct_connections()
            stochelo.reset_async_wire_telemetry()

            _ = await stochelo.alist(
                W17Book.objects.using(pgb_alias).select_related("author").only("title", "author__name")
            )
            _ = await stochelo.alist(
                W17Book.objects.using(pgb_alias)
                .filter(pages__lte=320)
                .union(W17Book.objects.using(pgb_alias).filter(pages__gte=250))
                .order_by("slug")
            )
            _ = await stochelo.alist(W17ProxySpecialBook.objects.using(pgb_alias).only("edition"))
            _ = await stochelo.alist(
                W17Author.objects.using(pgb_alias)
                .prefetch_related("books", "awards", "reviews", "tags")
                .order_by("id")
            )
            tel_pgb = stochelo.get_async_wire_telemetry()
            assert tel_pgb.async_wire_fallbacks == 0, tel_pgb
            assert tel_pgb.async_prefetch_concurrent_batches >= 1, tel_pgb
            assert tel_pgb.async_prefetch_queries >= 4, tel_pgb

            # Verify zero prepared statements in the PG session catalog for our async pool queries
            from stochelo._native import async_wire_exec_count
            from stochelo.wire import resolve_pg_dsn

            dsn, err = resolve_pg_dsn(connections[pgb_alias].settings_dict)
            assert err is None and dsn is not None
            prep_cnt = await asyncio.get_running_loop().run_in_executor(
                None,
                async_wire_exec_count,
                dsn,
                "SELECT count(*) FROM pg_prepared_statements",
                (),
                None,
            )
            assert prep_cnt == 0, f"Expected 0 prepared statements with prepare_threshold=None, got {prep_cnt}"

        asyncio.run(_check_zero_prepared_statements())


def test_standalone_async_prefetch_guards_generic_foreign_keys(pg_setup):
    from django.contrib.contenttypes.prefetch import GenericPrefetch
    from django.db.models import aprefetch_related_objects

    alias, _, _, _ = pg_setup
    note = W17GenericNote.objects.using(alias).get(body="generic-ada")
    authors = W17Author.objects.using(alias).filter(pk=note.object_id)
    lookup = GenericPrefetch("content_object", [authors])

    async def read():
        async with stochelo.aatomic(using=alias):
            await authors.aupdate(bio="pending")
            with pytest.raises(NotSupportedError, match="prefetch_related"):
                await aprefetch_related_objects([note], lookup)
            assert "content_object" not in note._state.fields_cache

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def test_late_generic_manager_respects_transactions(pg_setup):
    import subprocess
    import sys

    code = """
import asyncio
import sys
from asgiref.sync import sync_to_async
import pytest
import stochelo

sys.path.insert(0, sys.argv[1])
with stochelo.patch_django(), stochelo.direct_driver():
    from test_async_coverage import W17Author, W17GenericNote, _register_alias, _pg_cfg
    from django.contrib.contenttypes import fields
    from django.db import NotSupportedError, models

    _register_alias("late", _pg_cfg())
    manager = W17Author.objects.using("late").first().generic_notes

    async def write():
        async with stochelo.aatomic(using="late"):
            await manager.acreate(body="escaped")

    with pytest.raises(NotSupportedError, match="separate connection"):
        asyncio.run(write())
    assert not W17GenericNote.objects.using("late").filter(body="escaped").exists()

assert fields.sync_to_async is sync_to_async
if hasattr(fields, "prefetch_related_objects"):
    assert fields.prefetch_related_objects is models.query.prefetch_related_objects
"""
    subprocess.run([sys.executable, "-c", code, os.path.dirname(__file__)], check=True)


def test_async_prefetch_sound_fallback_no_partial_leak_postgres(pg_setup):
    uni_alias, std_alias, _pgb_alias, _seeded = pg_setup

    async def _run_generic_rel(alias: str) -> list:
        authors = await stochelo.alist(
            W17Author.objects.using(alias)
            .prefetch_related("books", "generic_notes")
            .order_by("id")
        )
        return [
            (
                a.name,
                [b.slug for b in a.books.all()],
                [n.body for n in a.generic_notes.all()],
            )
            for a in authors
        ]

    async def _run_extra_prefetch(alias: str) -> list:
        authors = await stochelo.alist(
            W17Author.objects.using(alias)
            .prefetch_related(
                "awards",
                Prefetch(
                    "books",
                    queryset=W17Book.objects.using(alias).extra(where=["pages > 200"]),
                ),
            )
            .order_by("id")
        )
        return [
            (a.name, [aw.title for aw in a.awards.all()], [b.slug for b in a.books.all()])
            for a in authors
        ]

    stock_generic = asyncio.run(_run_generic_rel(std_alias))
    stock_extra = asyncio.run(_run_extra_prefetch(std_alias))

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        got_generic = asyncio.run(_run_generic_rel(uni_alias))
        got_extra = asyncio.run(_run_extra_prefetch(uni_alias))
        tel = stochelo.get_async_wire_telemetry()
        assert got_generic == stock_generic
        assert got_extra == stock_extra
        assert tel.async_wire_fallbacks >= 2, tel

        # Sliced Prefetch queryset and conflicting lookups must raise cleanly (no leaked cache)
        async def _check_sliced_and_conflict() -> None:
            with pytest.raises((ValueError, TypeError)):
                await stochelo.alist(
                    W17Author.objects.using(uni_alias).prefetch_related(
                        "books",
                        Prefetch("awards", queryset=W17Award.objects.using(uni_alias).all()[:1]),
                    )
                )
            with pytest.raises(ValueError):
                await stochelo.alist(
                    W17Author.objects.using(uni_alias).prefetch_related(
                        "books",
                        Prefetch(
                            "books",
                            queryset=W17Book.objects.using(uni_alias).filter(pages__gt=200),
                        ),
                    )
                )
            with pytest.raises(AttributeError):
                await stochelo.alist(
                    W17Author.objects.using(uni_alias).prefetch_related(
                        "books",
                        "nonexistent_relation",
                    )
                )

        asyncio.run(_check_sliced_and_conflict())


def test_async_prefetch_concurrent_benchmark_postgres(pg_setup):
    uni_alias, std_alias, _pgb_alias, seeded = pg_setup
    pubs = seeded["publishers"]
    tags = seeded["tags"]
    base_dt = datetime.datetime(2026, 3, 1, 9, 0, 0, tzinfo=datetime.timezone.utc)

    # Seed a medium-sized prefetch graph (30 extra authors x 4 books, 3 awards, 4 reviews, 3 tags)
    extra_authors = W17Author.objects.using(uni_alias).bulk_create(
        [
            W17Author(
                name=f"BenchAuthor-{i:02d}",
                bio=f"Bio {i}",
                home_pub=pubs[i % len(pubs)],
            )
            for i in range(30)
        ]
    )
    extra_books = []
    extra_awards = []
    extra_reviews = []
    for i, auth in enumerate(extra_authors):
        auth.tags.set([tags[i % len(tags)], tags[(i + 1) % len(tags)], tags[(i + 2) % len(tags)]])
        for j in range(4):
            extra_books.append(
                W17Book(
                    slug=f"bench-{i:02d}-{j}",
                    author=auth,
                    publisher=pubs[(i + j) % len(pubs)],
                    title=f"Bench Book {i}-{j}",
                    pages=150 + j * 40,
                    price=Decimal("19.99"),
                    published_at=base_dt + datetime.timedelta(hours=i * 4 + j),
                )
            )
        for j in range(3):
            extra_awards.append(
                W17Award(author=auth, title=f"Award {i}-{j}", year=2020 + j)
            )
        for j in range(4):
            extra_reviews.append(
                W17Review(author=auth, rating=(j % 5) + 1, body=f"Review {i}-{j}")
            )
    W17Book.objects.using(uni_alias).bulk_create(extra_books)
    W17Award.objects.using(uni_alias).bulk_create(extra_awards)
    W17Review.objects.using(uni_alias).bulk_create(extra_reviews)

    extra_ids = [a.pk for a in extra_authors]
    try:
        async def _single_4lookup(alias: str) -> list[W17Author]:
            return await stochelo.alist(
                W17Author.objects.using(alias)
                .prefetch_related("books", "awards", "reviews", "tags")
                .order_by("id")
            )

        async def _stock_4lookup(alias: str) -> list[W17Author]:
            return [
                a
                async for a in W17Author.objects.using(alias)
                .prefetch_related("books", "awards", "reviews", "tags")
                .order_by("id")
            ]

        async def _bench_pair(use_stochelo: bool, alias: str) -> tuple[float, float, list]:
            fn = _single_4lookup if use_stochelo else _stock_4lookup
            warm = None
            for _ in range(3):
                warm = await fn(alias)
            assert warm is not None
            ref = _snapshot_authors(warm)

            t0 = time.perf_counter()
            last_single = None
            for _ in range(20):
                last_single = await fn(alias)
            single_ms = (time.perf_counter() - t0) * 1000.0 / 20.0
            assert last_single is not None and _snapshot_authors(last_single) == ref

            # Warm pool connections for concurrent gather
            await asyncio.gather(*(fn(alias) for _ in range(10)))
            t1 = time.perf_counter()
            last_batch = None
            for _ in range(5):
                last_batch = await asyncio.gather(*(fn(alias) for _ in range(10)))
            gather10_ms = (time.perf_counter() - t1) * 1000.0 / 5.0
            assert last_batch is not None and all(_snapshot_authors(x) == ref for x in last_batch)
            return single_ms, gather10_ms, ref

        stock_single_ms, stock_gather10_ms, stock_ref = asyncio.run(_bench_pair(False, std_alias))

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_async_wire_telemetry()
            fast_single_ms, fast_gather10_ms, fast_ref = asyncio.run(_bench_pair(True, uni_alias))
            tel = stochelo.get_async_wire_telemetry()

        assert fast_ref == stock_ref
        assert tel.async_wire_fallbacks == 0, tel
        assert tel.async_prefetch_concurrent_batches >= 70, tel
        assert tel.async_prefetch_queries >= 280, tel

        single_speedup = stock_single_ms / fast_single_ms if fast_single_ms > 0 else 0.0
        gather_speedup = stock_gather10_ms / fast_gather10_ms if fast_gather10_ms > 0 else 0.0
        print(
            f"\n[Async Prefetch Benchmark PG18 (33 authors, 4-lookup)] "
            f"single: stock={stock_single_ms:.2f}ms stochelo={fast_single_ms:.2f}ms ({single_speedup:.2f}x) | "
            f"10x gather(4-lookup): stock={stock_gather10_ms:.2f}ms stochelo={fast_gather10_ms:.2f}ms ({gather_speedup:.2f}x)"
        )
    finally:
        W17Author.objects.using(uni_alias).filter(pk__in=extra_ids).delete()
