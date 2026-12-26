import asyncio
from decimal import Decimal
import os
import time

from asgiref.sync import async_to_sync
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.db import IntegrityError, NotSupportedError, connections, models, transaction
from django.db.models import Avg, Count, F, Max, Min, Prefetch, Q, QuerySet, Sum
from django.db.models.fields import related_descriptors
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
import pytest

import stochelo
from stochelo.async_wire import evaluate_async_orm_write_route


class W15Publisher(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, default="US")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_publisher"
        ordering = ["id"]


class W15Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_tag"
        ordering = ["id"]


class W15Author(models.Model):
    name = models.CharField(max_length=64)
    home_pub = models.ForeignKey(
        W15Publisher, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    tags = models.ManyToManyField(W15Tag, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_author"
        ordering = ["id"]


class W15Profile(models.Model):
    author = models.OneToOneField(W15Author, on_delete=models.CASCADE, related_name="profile")
    website = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_profile"
        ordering = ["id"]


class W15Book(models.Model):
    author = models.ForeignKey(W15Author, on_delete=models.CASCADE, related_name="books")
    publisher = models.ForeignKey(
        W15Publisher, on_delete=models.SET_NULL, null=True, related_name="books"
    )
    title = models.CharField(max_length=96)
    pages = models.IntegerField(default=100)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("9.99"))

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_book"
        ordering = ["id"]


class W15Award(models.Model):
    author = models.ForeignKey(W15Author, on_delete=models.CASCADE, related_name="awards")
    title = models.CharField(max_length=64)
    year = models.IntegerField(default=2025)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_award"
        ordering = ["id"]


class W15Review(models.Model):
    author = models.ForeignKey(W15Author, on_delete=models.CASCADE, related_name="reviews")
    rating = models.IntegerField(default=5)
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_review"
        ordering = ["id"]


class W15StandaloneItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_standalone"
        ordering = ["id"]


class W15CustomHookItem(models.Model):
    name = models.CharField(max_length=64)
    note = models.CharField(max_length=64, default="")

    save_calls = 0
    delete_calls = 0
    refresh_calls = 0

    def save(self, *args, **kwargs):
        W15CustomHookItem.save_calls += 1
        self.note = f"custom:{self.name}"
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        W15CustomHookItem.delete_calls += 1
        return super().delete(*args, **kwargs)

    def refresh_from_db(self, *args, **kwargs):
        W15CustomHookItem.refresh_calls += 1
        return super().refresh_from_db(*args, **kwargs)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_custom_hook"
        ordering = ["id"]


W15_MODELS = [
    W15Publisher,
    W15Tag,
    W15Author,
    W15Profile,
    W15Book,
    W15Award,
    W15Review,
    W15StandaloneItem,
    W15CustomHookItem,
]

W15_TABLES_DROP_ORDER = [
    "stochelo_w15_review",
    "stochelo_w15_award",
    "stochelo_w15_book",
    "stochelo_w15_profile",
    "stochelo_w15_author_tags",
    "stochelo_w15_author",
    "stochelo_w15_tag",
    "stochelo_w15_publisher",
    "stochelo_w15_standalone",
    "stochelo_w15_custom_hook",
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


def _seed_prefetch_graph(alias: str) -> dict:
    p1 = W15Publisher.objects.using(alias).create(name="PressNorth", country="US")
    p2 = W15Publisher.objects.using(alias).create(name="PressSouth", country="UK")
    p3 = W15Publisher.objects.using(alias).create(name="PressEast", country="JP")

    t1 = W15Tag.objects.using(alias).create(slug="systems", label="Systems")
    t2 = W15Tag.objects.using(alias).create(slug="databases", label="Databases")
    t3 = W15Tag.objects.using(alias).create(slug="compilers", label="Compilers")

    a1 = W15Author.objects.using(alias).create(name="Ada", home_pub=p1)
    a2 = W15Author.objects.using(alias).create(name="Grace", home_pub=p2)
    a3 = W15Author.objects.using(alias).create(name="Ken", home_pub=None)

    a1.tags.set([t1, t2])
    a2.tags.set([t2, t3])

    W15Profile.objects.using(alias).create(author=a1, website="https://ada.example")
    W15Profile.objects.using(alias).create(author=a2, website="https://grace.example")

    W15Book.objects.using(alias).bulk_create(
        [
            W15Book(author=a1, publisher=p1, title="Engines", pages=320, price=Decimal("24.50")),
            W15Book(author=a1, publisher=p3, title="Notes", pages=180, price=Decimal("14.00")),
            W15Book(author=a2, publisher=p2, title="Compilers", pages=410, price=Decimal("39.95")),
        ]
    )
    W15Award.objects.using(alias).bulk_create(
        [
            W15Award(author=a1, title="Pioneer", year=2023),
            W15Award(author=a1, title="Distinction", year=2025),
            W15Award(author=a2, title="Medal", year=2024),
        ]
    )
    W15Review.objects.using(alias).bulk_create(
        [
            W15Review(author=a1, rating=5, body="Essential"),
            W15Review(author=a1, rating=3, body="Dense"),
            W15Review(author=a2, rating=5, body="Clear"),
            W15Review(author=a2, rating=4, body="Thorough"),
        ]
    )
    return {"publishers": [p1, p2, p3], "tags": [t1, t2, t3], "authors": [a1, a2, a3]}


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


@pytest.fixture(scope="module")
def pg_unified_alias():
    alias = "w15_pg_unified"
    _register_db_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[alias]
    try:
        with conn.cursor() as cur:
            for tbl in W15_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as editor:
        for mdl in W15_MODELS:
            editor.create_model(mdl)
    seeded = _seed_prefetch_graph(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in W15_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_db_alias(alias)


@pytest.fixture(scope="module")
def pg_standard_alias(pg_unified_alias):
    alias = "w15_pg_standard"
    _register_db_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w15") / "w15_prefetch.sqlite3"
    std_alias = "w15_sqlite_std"
    uni_alias = "w15_sqlite_uni"
    _register_db_alias(
        std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)}
    )
    _register_db_alias(
        uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)}
    )
    conn = connections[std_alias]
    with conn.schema_editor() as editor:
        for mdl in W15_MODELS:
            editor.create_model(mdl)
    _seed_prefetch_graph(std_alias)
    try:
        yield std_alias, uni_alias
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
@pytest.mark.parametrize("block", [True, False])
def test_async_m2m_select_related_fetch_mode(pg_unified_alias, pg_standard_alias, block):
    from django.core.exceptions import FieldFetchBlocked
    from django.db.models.fetch_modes import FETCH_PEERS, FETCH_RAISE
    from django.test.utils import CaptureQueriesContext

    unified, _ = pg_unified_alias

    async def publishers(alias):
        authors = (
            W15Author.objects.using(alias)
            .fetch_mode(FETCH_RAISE if block else FETCH_PEERS)
            .select_related("home_pub")
            .defer("home_pub__country")
        )
        tags = W15Tag.objects.using(alias).order_by("pk").prefetch_related(
            Prefetch("authors", queryset=authors.order_by("pk"), to_attr="picked")
        )
        return [author.home_pub async for tag in tags for author in tag.picked]

    def countries(alias):
        rows = asyncio.run(publishers(alias))
        assert rows
        with CaptureQueriesContext(connections[alias]) as queries:
            if block:
                with pytest.raises(FieldFetchBlocked):
                    rows[0].country
                values = []
            else:
                values = [publisher.country for publisher in rows]
        assert len(queries) == (0 if block else 1)
        return values

    expected = countries(pg_standard_alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert countries(unified) == expected


def test_install_uninstall_async_methods_and_route_predicate():
    qs_methods = (
        "aget",
        "acount",
        "aexists",
        "afirst",
        "alast",
        "aaggregate",
        "acreate",
        "aupdate",
        "adelete",
        "abulk_create",
        "abulk_update",
        "aget_or_create",
        "aupdate_or_create",
    )
    model_methods = ("asave", "adelete", "arefresh_from_db")

    assert not stochelo.is_installed()
    orig_qs = {name: QuerySet.__dict__[name] for name in qs_methods}
    orig_model = {name: models.Model.__dict__[name] for name in model_methods}
    orig_bridge = related_descriptors.sync_to_async

    with stochelo.patch_django():
        assert related_descriptors.sync_to_async is not orig_bridge
        for name in qs_methods:
            assert QuerySet.__dict__[name] is not orig_qs[name]
            if hasattr(orig_qs[name], "alters_data"):
                assert getattr(QuerySet.__dict__[name], "alters_data", None) == orig_qs[name].alters_data
            if hasattr(orig_qs[name], "queryset_only"):
                assert (
                    getattr(QuerySet.__dict__[name], "queryset_only", None)
                    == orig_qs[name].queryset_only
                )
        for name in model_methods:
            assert models.Model.__dict__[name] is not orig_model[name]
            if hasattr(orig_model[name], "alters_data"):
                assert (
                    getattr(models.Model.__dict__[name], "alters_data", None)
                    == orig_model[name].alters_data
                )

    assert related_descriptors.sync_to_async is orig_bridge
    for name in qs_methods:
        assert QuerySet.__dict__[name] is orig_qs[name]
    for name in model_methods:
        assert models.Model.__dict__[name] is orig_model[name]

    base = {
        "direct_driver_enabled": True,
        "is_postgres": True,
        "autocommit_enabled": True,
        "in_atomic_block": False,
        "has_signals": False,
        "custom_override": False,
        "debug_logged": False,
        "has_execute_wrappers": False,
        "requires_cascade": False,
        "supported_params_and_types": True,
    }
    assert evaluate_async_orm_write_route(**base) is True
    for key, val in base.items():
        flipped = {**base, key: (not val)}
        assert evaluate_async_orm_write_route(**flipped) is False, key


def _extract_prefetch_snapshot(authors: list[W15Author], *, include_to_attr: bool = False) -> list:
    out = []
    for a in authors:
        fc = a._state.fields_cache
        pub_name = fc["home_pub"].name if fc.get("home_pub") is not None else None
        prof_site = fc["profile"].website if fc.get("profile") is not None else None
        pc = a._prefetched_objects_cache
        books = (
            [(b.title, b.pages, b.price, b._state.fields_cache["publisher"].name if b._state.fields_cache.get("publisher") else None) for b in pc["books"]]
            if "books" in pc
            else None
        )
        awards = [(aw.title, aw.year) for aw in pc["awards"]] if "awards" in pc else None
        tags = [t.slug for t in pc["tags"]] if "tags" in pc else None
        reviews = [(r.rating, r.body) for r in pc["reviews"]] if "reviews" in pc else None
        top_reviews = (
            [(r.rating, r.body) for r in a.top_reviews] if include_to_attr and hasattr(a, "top_reviews") else None
        )
        all_books_copy = (
            [b.title for b in a.all_books_copy]
            if include_to_attr and hasattr(a, "all_books_copy")
            else None
        )
        out.append((a.name, pub_name, prof_site, books, awards, tags, reviews, top_reviews, all_books_copy))
    return out


def _run_prefetch_matrix(alias: str) -> dict:
    # 2-lookup batch
    two = list(W15Author.objects.using(alias).prefetch_related("books", "awards").order_by("id"))
    # 4-lookup batch (reverse FK + reverse FK + M2M + reverse FK)
    four = list(
        W15Author.objects.using(alias)
        .prefetch_related("books", "awards", "tags", "reviews")
        .order_by("id")
    )
    # 5-lookup mixed batch (forward FK + reverse O2O + reverse FK + reverse FK + M2M)
    five = list(
        W15Author.objects.using(alias)
        .prefetch_related("home_pub", "profile", "books", "awards", "tags")
        .order_by("id")
    )
    # Custom Prefetch(queryset=..., to_attr=...) + nested follow-up chain books__publisher
    rich = list(
        W15Author.objects.using(alias)
        .prefetch_related(
            "books__publisher",
            "awards",
            "tags",
            Prefetch(
                "reviews",
                queryset=W15Review.objects.using(alias).filter(rating__gte=4).order_by("-rating", "id"),
                to_attr="top_reviews",
            ),
            Prefetch(
                "books",
                queryset=W15Book.objects.using(alias).order_by("-pages"),
                to_attr="all_books_copy",
            ),
        )
        .order_by("id")
    )
    return {
        "two": _extract_prefetch_snapshot(two),
        "four": _extract_prefetch_snapshot(four),
        "five": _extract_prefetch_snapshot(five),
        "rich": _extract_prefetch_snapshot(rich, include_to_attr=True),
    }


@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("forward", [False, True])
def test_named_one_to_one_prefetch_keeps_backlink(request, postgres, forward):
    if postgres:
        unified, _ = request.getfixturevalue("pg_unified_alias")
        stock = request.getfixturevalue("pg_standard_alias")
    else:
        stock, unified = request.getfixturevalue("sqlite_aliases")

    model = W15Profile if forward else W15Author
    relation, backlink = ("author", "profile") if forward else ("profile", "author")

    def rows(alias):
        qs = model.objects.using(alias).order_by("pk")
        if not forward:
            qs = qs.prefetch_related("home_pub", "tags")
        return qs.prefetch_related(Prefetch(relation, to_attr="picked"))

    def snapshot(objects):
        result = []
        for obj in objects:
            assert relation not in obj._state.fields_cache
            if obj.picked is not None:
                assert getattr(obj.picked, backlink) is obj
            result.append((obj.pk, obj.picked.pk if obj.picked else None))
        return result

    expected = snapshot(rows(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert snapshot(await stochelo.alist(rows(unified))) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(rows(unified)) == expected
        if postgres:
            asyncio.run(verify())




@pytest.mark.parametrize("related_pending", [True, False])
@pytest.mark.parametrize("sync_parent", [False, True])
def test_prefetch_uses_transaction_for_each_alias(
    pg_unified_alias, pg_standard_alias, related_pending, sync_parent
):
    unified, seeded = pg_unified_alias
    author = seeded["authors"][0]
    publisher = seeded["publishers"][0]
    tag = seeded["tags"][0]
    parent, related = (
        (pg_standard_alias, unified) if related_pending else (unified, pg_standard_alias)
    )

    async def read():
        await W15Author.objects.using(unified).filter(pk=author.pk).aupdate(name="pending")
        await W15Publisher.objects.using(unified).filter(pk=publisher.pk).aupdate(name="pending")
        await W15Tag.objects.using(unified).filter(pk=tag.pk).aupdate(label="pending")
        authors = W15Author.objects.using(parent).filter(pk=author.pk).defer("home_pub")
        rows = await stochelo.alist(authors.prefetch_related(
            Prefetch("home_pub", queryset=W15Publisher.objects.using(related)),
            Prefetch("tags", queryset=W15Tag.objects.using(related).order_by("pk")[:1], to_attr="top"),
        ))
        row, = rows
        assert (row.name, row._state.db) == (author.name if related_pending else "pending", parent)
        assert (row.home_pub.name, row.home_pub._state.db) == (
            "pending" if related_pending else publisher.name, related
        )
        assert [(item.label, item._state.db) for item in row.top] == [
            ("pending" if related_pending else tag.label, related)
        ]

    class Rollback(Exception):
        pass

    async def in_transaction():
        async with stochelo.aatomic(using=unified):
            await read()
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        if sync_parent:
            with transaction.atomic(using=unified):
                asyncio.run(read())
                transaction.set_rollback(True, using=unified)
        else:
            with pytest.raises(Rollback):
                asyncio.run(in_transaction())
def test_pipelined_multi_lookup_prefetch_sqlite_standard_and_unified(sqlite_aliases):
    std_alias, uni_alias = sqlite_aliases
    stock_std = _run_prefetch_matrix(std_alias)
    stock_uni = _run_prefetch_matrix(uni_alias)
    assert stock_std == stock_uni

    for alias in (std_alias, uni_alias):
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            got = _run_prefetch_matrix(alias)
            tsnap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
        assert got == stock_std
        assert tsnap.fallback_executions == 0, (alias, tsnap)
        assert wsnap.direct_wire_fallbacks == 0, (alias, wsnap)




@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", ["slice", "group", "window", "manager"])
def test_ranked_m2m_prefetch_inside_transaction(pg_unified_alias, pg_standard_alias, reverse, kind):
    from django.db.models.functions import DenseRank

    unified, _ = pg_unified_alias
    if reverse:
        model, related, lookup, back = W15Tag, W15Author, "authors", "tags"
    else:
        model, related, lookup, back = W15Author, W15Tag, "tags", "authors"

    def rows(alias):
        children = related.objects.using(alias).order_by("-pk")
        if reverse:
            children = children.select_related("home_pub")
        if kind == "group":
            children = children.annotate(n=Count(back))
        elif kind == "window":
            children = children.annotate(n=models.Window(DenseRank(), order_by=F("pk").asc()))
        else:
            children = children[:1]
        dest = None if kind == "manager" else "picked"
        return model.objects.using(alias).order_by("pk").prefetch_related(
            Prefetch(lookup, queryset=children, to_attr=dest)
        )

    def snapshot(objects):
        return [
            (
                obj.pk,
                [
                    (child.pk, getattr(child, "n", None), child.home_pub.pk if reverse else child.slug)
                    for child in obj.picked
                ],
            )
            for obj in objects
        ]

    if kind == "manager":
        with pytest.raises(TypeError, match="Cannot filter a query once a slice"):
            list(rows(pg_standard_alias))
    else:
        expected = snapshot(rows(pg_standard_alias))

    async def verify():
        async with stochelo.aatomic(using=unified):
            if kind == "manager":
                with pytest.raises(TypeError, match="Cannot filter a query once a slice"):
                    await stochelo.alist(rows(unified))
            else:
                assert snapshot(await stochelo.alist(rows(unified))) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
def test_pipelined_multi_lookup_prefetch_postgres_standard_and_unified(
    pg_unified_alias, pg_standard_alias
):
    uni_alias, seeded = pg_unified_alias
    std_alias = pg_standard_alias

    stock_out = _run_prefetch_matrix(std_alias)

    # Standard psycopg PG 18
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        std_got = _run_prefetch_matrix(std_alias)
        std_tsnap = stochelo.get_telemetry()
        std_wsnap = stochelo.get_wire_telemetry()
    assert std_got == stock_out
    assert std_tsnap.fallback_executions == 0, std_tsnap
    assert std_wsnap.direct_wire_fallbacks == 0, std_wsnap

    # Unified Rust PG 18 (must invoke TCP pipelining!)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        uni_got = _run_prefetch_matrix(uni_alias)
        uni_tsnap = stochelo.get_telemetry()
        uni_wsnap = stochelo.get_wire_telemetry()
    assert uni_got == stock_out
    assert uni_tsnap.fallback_executions == 0, uni_tsnap
    assert uni_wsnap.direct_wire_fallbacks == 0, uni_wsnap
    assert uni_wsnap.pipelined_batches >= 4, uni_wsnap
    assert uni_wsnap.pipelined_queries >= 15, uni_wsnap

    # Verify pipelined prefetch inside transaction.atomic() observes uncommitted writes
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with transaction.atomic(using=uni_alias):
            a_new = W15Author.objects.using(uni_alias).create(
                name="TxAuthor", home_pub=seeded["publishers"][0]
            )
            W15Book.objects.using(uni_alias).create(
                author=a_new, publisher=seeded["publishers"][0], title="TxBook", pages=55
            )
            W15Award.objects.using(uni_alias).create(author=a_new, title="TxAward", year=2026)
            W15Review.objects.using(uni_alias).create(author=a_new, rating=5, body="TxReview")
            a_new.tags.set([seeded["tags"][0]])

            tx_authors = list(
                W15Author.objects.using(uni_alias)
                .filter(pk=a_new.pk)
                .prefetch_related("home_pub", "books", "awards", "tags", "reviews")
            )
            assert len(tx_authors) == 1
            ta = tx_authors[0]
            assert ta.home_pub.name == "PressNorth"
            assert [b.title for b in ta.books.all()] == ["TxBook"]
            assert [aw.title for aw in ta.awards.all()] == ["TxAward"]
            assert [t.slug for t in ta.tags.all()] == ["systems"]
            assert [r.body for r in ta.reviews.all()] == ["TxReview"]
            tx_wsnap = stochelo.get_wire_telemetry()
            assert tx_wsnap.pipelined_batches >= 1, tx_wsnap
            assert tx_wsnap.pipelined_queries >= 5, tx_wsnap
            assert tx_wsnap.direct_wire_fallbacks == 0, tx_wsnap
            transaction.set_rollback(True, using=uni_alias)

        assert W15Author.objects.using(uni_alias).filter(name="TxAuthor").exists() is False


@pytest.mark.parametrize("shape", ["dict", "flat", "tuple", "named", "locked", "union"])
def test_prefetched_values_keep_async_transaction_visibility(pg_unified_alias, shape):
    alias, seeded = pg_unified_alias
    authors = W15Author.objects.using(alias)
    keys = [author.pk for author in seeded["authors"]]
    names = ["Uncommitted", "Grace", "Ken"]

    async def read():
        async with stochelo.aatomic(using=alias):
            assert await authors.filter(pk=keys[0]).aupdate(name=names[0]) == 1
            qs = authors.prefetch_related("books", "tags").order_by("pk")
            if shape == "flat":
                values = qs.values_list("name", flat=True)
                expected = names
            elif shape in ("dict", "locked"):
                if shape == "locked":
                    qs = qs.select_for_update()
                values = qs.values("pk", "name")
                expected = [{"pk": pk, "name": name} for pk, name in zip(keys, names)]
            else:
                values = qs.values_list("pk", "name", named=shape == "named")
                if shape == "union":
                    rows = values.order_by()
                    values = rows.filter(pk=keys[0]).union(rows.exclude(pk=keys[0])).order_by("pk")
                expected = list(zip(keys, names))
            assert [r async for r in values.aiterator(chunk_size=1)] == expected
            assert values._result_cache is None
            assert [r async for r in values] == expected
            assert values._prefetch_done
            if shape == "named":
                assert values[0].name == names[0]
            raise RuntimeError("roll back name")

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(RuntimeError, match="roll back name"):
            asyncio.run(read())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0
    assert authors.get(pk=keys[0]).name == "Ada"


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_pg_bulk_update_uses_the_fields_cast_type(pg_unified_alias, use_async):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.db_manager(alias)
    stock, native = rows.bulk_create(
        [W15StandaloneItem(code=f"casts_{use_async}_{i}", name="old") for i in range(2)]
    )
    stock.name = native.name = "é" * 64 + "extra"
    stock.amount = native.amount = Decimal("1.275")
    fields = ["name", "amount"]
    assert rows.bulk_update([stock], fields) == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            assert asyncio.run(rows.abulk_update([native], fields)) == 1
        else:
            assert rows.bulk_update([native], fields) == 1

    stock.refresh_from_db()
    native.refresh_from_db()
    assert (native.name, native.amount) == (stock.name, stock.amount) == ("é" * 64, Decimal("1.28"))


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_pg_bulk_update_reserves_bind_parameters_for_filters(pg_unified_alias, use_async):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias)
    items = rows.bulk_create(
        [W15StandaloneItem(code=f"bind_{use_async}_{i}", name="old") for i in range(3)]
    )
    for i, item in enumerate(items):
        item.score = i + 1
        item.name = "new"

    first = items[1].pk
    filter_size = 65_535 - 5
    stochelo.reset_async_wire_telemetry()
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = rows.filter(pk__in=range(first, first + filter_size))
        if use_async:
            count = asyncio.run(selected.abulk_update(items, ["name", "score"]))
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 1
        else:
            count = selected.bulk_update(items, ["name", "score"])

    assert count == 2
    assert list(rows.filter(pk__in=[x.pk for x in items]).values_list("name", "score")) == [
        ("old", 0), ("new", 2), ("new", 3)
    ]


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_pg_bulk_update_filter_split_preserves_first_value(pg_unified_alias, use_async):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias)
    first, second = rows.bulk_create(
        [W15StandaloneItem(code=f"dup_{use_async}_{i}", name="old") for i in range(2)]
    )
    changes = [
        W15StandaloneItem(pk=first.pk, name="first", score=11),
        W15StandaloneItem(pk=second.pk, name="second", score=22),
        W15StandaloneItem(pk=first.pk, name="ignored", score=33),
        W15StandaloneItem(pk=first.pk, name="next batch", score=44),
    ]
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = rows.filter(pk__in=range(first.pk, first.pk + 65_535 - 10))
        if use_async:
            updated = asyncio.run(selected.abulk_update(changes, ["name", "score"], batch_size=3))
        else:
            updated = selected.bulk_update(changes, ["name", "score"], batch_size=3)
    assert updated == 3
    assert list(rows.filter(pk__in=[first.pk, second.pk]).values_list("name", "score")) == [
        ("next batch", 44), ("second", 22)
    ]


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("batch_size", [None, 1])
def test_pg_upsert_returns_correct_keys_for_mixed_objects(pg_unified_alias, use_async, batch_size):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias)
    prefix = f"mixed_{use_async}_{batch_size}_"
    existing = rows.create(code=prefix + "old", name="old")
    offered = -2 * existing.pk
    objects = [
        W15StandaloneItem(code=prefix + "auto", name="auto"),
        W15StandaloneItem(pk=offered, code=existing.code, name="changed"),
        W15StandaloneItem(pk=offered + 1, code=prefix + "new", name="new"),
    ]
    options = dict(
        update_conflicts=True, unique_fields=["code"], update_fields=["name"], batch_size=batch_size
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            result = asyncio.run(rows.abulk_create(objects, **options))
        else:
            result = rows.bulk_create(objects, **options)
    assert all(a is b for a, b in zip(result, objects, strict=True))
    keys = dict(rows.filter(code__startswith=prefix).values_list("name", "pk"))
    assert keys["changed"] == existing.pk
    assert [obj.pk for obj in objects] == [
        keys["auto"], existing.pk if django.VERSION >= (6, 1) else offered, keys["new"]
    ]
    assert all(obj._state.db == alias and not obj._state.adding for obj in objects)


@pytest.mark.parametrize("mode", ["pool", "transaction", "session"])
def test_async_upsert_reads_auto_now_under_row_lock(pg_unified_alias, pg_standard_alias, monkeypatch, mode):
    from datetime import timedelta
    from django.utils import timezone

    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias)
    item = rows.create(code=f"locked-clock-{mode}", name="original")
    before = item.updated_at - timedelta(seconds=1)
    after = item.updated_at + timedelta(seconds=1)
    peer = connections[pg_standard_alias]
    peer.ensure_connection()

    def clock():
        with peer.connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM stochelo_w15_standalone WHERE id = %s FOR UPDATE SKIP LOCKED",
                [item.pk],
            )
            return after if cursor.fetchone() is None else before

    async def update():
        return await W15StandaloneItem.objects.using(alias).aupdate_or_create(
            pk=item.pk, defaults={"score": 8}
        )

    async def in_transaction():
        async with stochelo.aatomic(using=alias):
            return await update()

    monkeypatch.setattr(timezone, "now", clock)
    with stochelo.patch_django(), stochelo.direct_driver():
        if mode == "session":
            with transaction.atomic(using=alias):
                updated, created = async_to_sync(update)()
        else:
            updated, created = asyncio.run(in_transaction() if mode == "transaction" else update())
    assert not created
    assert updated.updated_at == after
    assert rows.values_list("score", "updated_at").get(pk=item.pk) == (8, after)


def test_empty_async_bulk_update_validates_pending_values(pg_unified_alias):
    alias, _ = pg_unified_alias
    item = W15StandaloneItem(pk=1, score="invalid")
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = W15StandaloneItem.objects.using(alias).none()
        with pytest.raises(ValueError, match="expected a number"):
            asyncio.run(rows.abulk_update([item], ["score"]))


@pytest.mark.parametrize("operation", ["get", "create", "update"])
@pytest.mark.parametrize("parent", [False, True])
def test_async_upsert_resolves_callable_once_on_expression(pg_unified_alias, operation, parent):
    alias, _ = pg_unified_alias
    code = f"expression-{operation}-{parent}"
    rows = W15StandaloneItem.objects.using(alias)
    if operation == "update":
        rows.create(code=code, name="existing")
    calls = []

    def next_score():
        calls.append(1)
        return models.Value(len(calls))

    async def write():
        query = W15StandaloneItem.objects.using(alias)
        if operation == "get":
            return await query.aget_or_create(code=code, defaults={"score": next_score})
        if operation == "create":
            return await query.aupdate_or_create(code=code, create_defaults={"score": next_score})
        return await query.aupdate_or_create(code=code, defaults={"score": next_score})

    with stochelo.patch_django(), stochelo.direct_driver():
        if parent:
            with transaction.atomic(using=alias):
                obj, created = async_to_sync(write)()
        else:
            obj, created = asyncio.run(write())
    assert created is (operation != "update")
    assert len(calls) == 1
    assert obj.score == rows.get(code=code).score == 1


@pytest.mark.parametrize("operation", ["aget_or_create", "aupdate_or_create"])
@pytest.mark.parametrize("parent", [False, True])
def test_async_upsert_rolls_back_callable_writes(pg_unified_alias, operation, parent):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias)
    marker = rows.create(code=f"marker-{operation}-{parent}", score=5)
    code = f"invalid-{operation}-{parent}"

    def invalid_score():
        rows.filter(pk=marker.pk).update(score=30)
        return None

    async def write():
        query = W15StandaloneItem.objects.using(alias)
        await getattr(query, operation)(code=code, defaults={"score": invalid_score})

    with stochelo.patch_django(), stochelo.direct_driver():
        if parent:
            with transaction.atomic(using=alias):
                with pytest.raises(IntegrityError):
                    async_to_sync(write)()
                assert rows.get(pk=marker.pk).score == 5
        else:
            with pytest.raises(IntegrityError):
                asyncio.run(write())
    assert rows.get(pk=marker.pk).score == 5
    assert not rows.filter(code=code).exists()


@pytest.mark.parametrize("cached", [False, True])
def test_async_reads_honor_queryset_overrides(pg_unified_alias, cached):
    from django.db import NotSupportedError

    alias, seeded = pg_unified_alias
    north, south, _ = seeded["publishers"]

    class BritishPublishers(QuerySet):
        def get(self, *args, **kwargs):
            return super().get(*args, country="UK", **kwargs)

        def count(self):
            return sum(row.country == "UK" for row in self)

        def exists(self):
            return any(row.country == "UK" for row in self)

        def first(self):
            return next((row for row in self if row.country == "UK"), None)

        def last(self):
            return next((row for row in self.reverse() if row.country == "UK"), None)

    async def read(publishers, excluded):
        with pytest.raises(W15Publisher.DoesNotExist):
            await publishers.aget(pk=north.pk)
        assert await publishers.afirst() == south
        assert await publishers.alast() == south
        assert await publishers.acount() == 1
        assert not await excluded.aexists()
        async with stochelo.aatomic(using=alias):
            for method in ("aget", "afirst", "alast", "acount", "aexists"):
                with pytest.raises(NotSupportedError, match="separate connection"):
                    await getattr(publishers, method)()

    with stochelo.patch_django(), stochelo.direct_driver():
        publishers = BritishPublishers(W15Publisher, using=alias).order_by("pk")
        excluded = publishers.filter(pk=north.pk)
        if cached:
            list(publishers)
            list(excluded)
        asyncio.run(read(publishers, excluded))


def test_queryset_evaluation_hooks_apply_to_reads(pg_unified_alias):
    alias, seeded = pg_unified_alias
    north, south, _ = seeded["publishers"]

    class BritishPublishers(QuerySet):
        def _fetch_all(self):
            super()._fetch_all()
            self._result_cache[:] = [row for row in self._result_cache if row.country == "UK"]

    def publishers():
        return BritishPublishers(W15Publisher, using=alias)

    async def read():
        with pytest.raises(W15Publisher.DoesNotExist):
            await publishers().aget(pk=north.pk)
        assert await publishers().afirst() is None
        assert await publishers().alast() is None
        assert await publishers().ain_bulk() == {south.pk: south}
        assert await stochelo.alist(publishers()) == [south]
        with pytest.raises(W15Publisher.DoesNotExist):
            await publishers().aearliest("pk")
        with pytest.raises(W15Publisher.DoesNotExist):
            await publishers().alatest("pk")

    with stochelo.patch_django(), stochelo.direct_driver():
        assert publishers().in_bulk() == {south.pk: south}
        asyncio.run(read())


@pytest.mark.parametrize("cached", [False, True])
def test_alist_calls_custom_async_iterator(pg_unified_alias, cached):
    alias, seeded = pg_unified_alias

    class BritishPublishers(QuerySet):
        async def __aiter__(self):
            async for row in super().__aiter__():
                if row.country == "UK":
                    yield row

    with stochelo.patch_django(), stochelo.direct_driver():
        qs = BritishPublishers(W15Publisher, using=alias)
        if cached:
            list(qs)
        assert asyncio.run(stochelo.alist(qs)) == [seeded["publishers"][1]]


def test_single_row_queries_respect_custom_slicing(pg_unified_alias):
    alias, seeded = pg_unified_alias
    north, south, east = seeded["publishers"]

    class BritishSlice(QuerySet):
        def __getitem__(self, key):
            return super(BritishSlice, self.filter(country="UK")).__getitem__(key)

    async def read(qs):
        assert await qs.aget(pk=north.pk) == north
        assert await qs.aearliest("pk") == north
        assert await qs.alatest("pk") == east
        assert await qs.afirst() == south

    with stochelo.patch_django(), stochelo.direct_driver():
        qs = BritishSlice(W15Publisher, using=alias)
        list(qs)
        assert qs.get(pk=north.pk) == north
        assert qs.earliest("pk") == north
        assert qs.latest("pk") == east
        assert qs.first() == south
        asyncio.run(read(qs))


@pytest.mark.parametrize("method", ["get_or_create", "update_or_create", "bulk_update"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_writes_respect_indirect_queryset_scope(pg_unified_alias, method, asynchronous):
    from django.db import IntegrityError, NotSupportedError

    alias, _ = pg_unified_alias
    items = W15StandaloneItem.objects.using(alias)
    prefix = f"scope-{method}-{asynchronous}"
    kept = items.create(code=f"{prefix}-keep", active=False)
    target = items.create(code=f"{prefix}-update")

    class ActiveItems(QuerySet):
        def filter(self, *args, **kwargs):
            return super().filter(*args, active=True, **kwargs)

    class ActiveBatch(QuerySet):
        def using(self, alias):
            return super().using(alias).filter(active=True)

    async def write(qs, kwargs):
        operation = getattr(qs, "a" + method)
        async with stochelo.aatomic(using=alias):
            with pytest.raises(NotSupportedError, match="separate connection"):
                await operation(**kwargs)
        return await operation(**kwargs)

    with stochelo.patch_django(), stochelo.direct_driver():
        if method == "bulk_update":
            qs = ActiveBatch(W15StandaloneItem, using=alias)
            kept.score = target.score = 5
            kwargs = {"objs": [kept, target], "fields": ["score"]}
            assert (asyncio.run(write(qs, kwargs)) if asynchronous else qs.bulk_update(**kwargs)) == 1
            assert items.get(pk=target.pk).score == 5
        else:
            qs = ActiveItems(W15StandaloneItem, using=alias)
            kwargs = {"code": kept.code, "defaults": {"score": 5}}
            with pytest.raises(IntegrityError):
                if asynchronous:
                    asyncio.run(write(qs, kwargs))
                else:
                    getattr(qs, method)(**kwargs)
        assert items.get(pk=kept.pk).score == 0


def test_async_reads_respect_internal_filter_scope(pg_unified_alias):
    alias, seeded = pg_unified_alias
    north, south, east = seeded["publishers"]

    class BritishPublishers(QuerySet):
        def _filter_or_exclude(self, negate, args, kwargs):
            clone = super()._filter_or_exclude(negate, args, kwargs)
            clone.query.add_q(Q(country="UK"))
            return clone

    async def read():
        qs = BritishPublishers(W15Publisher, using=alias)
        assert await qs.aearliest("pk") == south
        assert await qs.alatest("pk") == south
        assert await qs.ain_bulk([north.pk, south.pk, east.pk]) == {south.pk: south}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def test_delete_uses_custom_clone_scope(pg_unified_alias):
    from django.db import NotSupportedError

    alias, _ = pg_unified_alias
    items = W15StandaloneItem.objects.using(alias)
    kept = items.create(code="custom-keep", active=False)

    class ActiveItems(QuerySet):
        def _clone(self):
            clone = super()._clone()
            if getattr(self, "active_only", False):
                clone.query.add_q(Q(active=True))
            return clone

    async def remove(qs):
        async with stochelo.aatomic(using=alias):
            with pytest.raises(NotSupportedError, match="separate connection"):
                await qs.adelete()
        return await qs.adelete()

    with stochelo.patch_django(), stochelo.direct_driver():
        for asynchronous in (False, True):
            target = items.create(code=f"custom-remove-{asynchronous}")
            qs = ActiveItems(W15StandaloneItem, using=alias).filter(pk__in=[kept.pk, target.pk])
            qs.active_only = True
            result = asyncio.run(remove(qs)) if asynchronous else qs.delete()
            assert result[0] == 1
            assert not items.filter(pk=target.pk).exists()
            assert items.filter(pk=kept.pk).exists()


@pytest.mark.parametrize("standard", [False, True])
def test_aatomic_recovers_prebuilt_reads(pg_unified_alias, pg_standard_alias, standard):
    alias = pg_standard_alias if standard else pg_unified_alias[0]
    items = W15StandaloneItem.objects.using(alias)
    prefix = f"prebuilt-{standard}-"
    first, second, other = items.bulk_create(
        [W15StandaloneItem(code=prefix + str(i), score=i) for i in range(3)]
    )
    query = items.filter(name=prefix).exclude(pk=other.pk).order_by("-score")
    listed = query.all()
    original = query._query
    cached = items.all()
    cached_rows = list(cached)
    assert cached_rows
    stale = query.all()
    assert list(stale) == []

    async def read():
        async with stochelo.aatomic(using=alias):
            await W15StandaloneItem.objects.using(alias).filter(
                pk__in=[first.pk, second.pk, other.pk]
            ).aupdate(name=prefix)
            assert await query.acount() == 2
            assert await query.aexists()
            assert await query.acontains(first)
            assert not await query.acontains(other)
            assert await query.aget(code=second.code) == second
            assert await query.afirst() == second
            assert await query.alast() == first
            assert await query.aearliest("score") == first
            assert await query.alatest("score") == second
            assert await query.ain_bulk() == {first.pk: first, second.pk: second}
            assert [obj async for obj in query.aiterator(chunk_size=1)] == [second, first]
            assert query._result_cache is None
            assert [obj async for obj in query] == [second, first]
            assert await stochelo.alist(listed) == [second, first]
            assert listed._result_cache == query._result_cache == [second, first]
            assert query._query is original and query._native_plan is None
            assert await stale.afirst() is None
            assert await stale.alast() == first
            assert await stale.acount() == 0
            assert await stale.aaggregate(n=Count("pk")) == {"n": 2}
            assert [obj async for obj in stale.aiterator()] == [second, first]
            assert (await cached.aget(pk=first.pk)).name == prefix
            assert cached._result_cache == cached_rows
            assert stale._result_cache == []

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        asyncio.run(read())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


def test_prebuilt_queries_reuse_sync_transaction(pg_unified_alias):
    alias, _ = pg_unified_alias
    rows = W15StandaloneItem.objects.using(alias).filter(code__in=["prebuilt", "unrelated"])
    pending = rows.filter(name="pending").order_by("score")
    update = pending.all()
    assert list(update) == []
    unsafe = rows.extra(where=["1 = 0"])

    async def use_prebuilt():
        assert await pending.acount() == 1
        assert await update.aupdate(score=F("score") + 1) == 1
        assert update._result_cache is None
        assert (await pending.aget()).score == 42
        assert pending._native_plan is None
        assert (await pending.adelete())[0] == 1
        assert not await pending.aexists()
        with pytest.raises(NotSupportedError, match="synchronous transaction"):
            await unsafe.aupdate(score=0)

    original = rows.create(code="prebuilt", score=41)
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        rows.filter(pk=original.pk).update(name="pending")
        rows.create(code="unrelated")
        asyncio.run(use_prebuilt())
        assert list(rows.values_list("code", flat=True)) == ["unrelated"]
        transaction.set_rollback(True, using=alias)
    assert list(rows.values_list("code", "score")) == [("prebuilt", 41)]


def test_aatomic_rejects_unsafe_prebuilt_reads(pg_unified_alias):
    alias, _ = pg_unified_alias
    items = W15StandaloneItem.objects.using(alias)

    class CustomCount(QuerySet):
        def count(self):
            return 123

    class CustomClone(QuerySet):
        def _clone(self):
            return self.model.objects.using(self.db)

    custom = CustomClone(W15StandaloneItem, using=alias)
    custom.query.add_q(Q(pk=-1))
    queries = [
        items.extra(where=["1 = 0"]),
        items[:1],
        CustomCount(W15StandaloneItem, using=alias),
        custom,
    ]

    async def read():
        async with stochelo.aatomic(using=alias):
            for query in queries:
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await query.acount()
                assert query._result_cache is None
                assert query._native_plan is None

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


@pytest.mark.parametrize("routed", [False, True])
def test_aatomic_recovers_prebuilt_writes(pg_unified_alias, pg_standard_alias, monkeypatch, routed):
    from django.db import router

    alias = pg_standard_alias if routed else pg_unified_alias[0]
    items = W15StandaloneItem.objects.using(alias)
    prefix = f"prebuilt-write-{routed}-"
    first, second, other = items.all().bulk_create(
        [W15StandaloneItem(code=prefix + str(i), score=i) for i in range(3)]
    )
    source = W15StandaloneItem.objects.all() if routed else items
    target = source.filter(name=prefix).exclude(pk=other.pk)
    update = items.filter(name=prefix).exclude(pk=other.pk)
    remove = update.all()
    assert list(update) == list(remove) == []
    original = target._query

    class WriteRouter:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            return alias

    class Rollback(Exception):
        pass

    async def write():
        rows = W15StandaloneItem.objects.using(alias).filter(pk__in=[first.pk, second.pk, other.pk])
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                assert await rows.aupdate(name=prefix) == 3
                assert await update.aupdate(score=F("score") + 10) == 2
                assert update._result_cache is None and update._for_write
                assert await target.aget_or_create(code=first.code) == (first, False)
                assert target._for_write
                obj, created = await target.aupdate_or_create(
                    code=second.code, defaults={"score": F("score") + 1}
                )
                assert not created and obj.pk == second.pk
                assert (await rows.aget(pk=second.pk)).score == 12
                first.score = other.score = 42
                assert await target.abulk_update([first, other], ["score"], batch_size=1) == 1
                assert (await rows.aget(pk=first.pk)).score == 42
                assert await remove.adelete() == (2, {W15StandaloneItem._meta.label: 2})
                assert remove._result_cache is None and not remove._for_write
                assert (await rows.aget()).score == 2
                assert target._query is original and target._native_plan is None
                raise Rollback

    if routed:
        monkeypatch.setattr(router, "routers", [WriteRouter()])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0
    assert list(items.filter(code__startswith=prefix).values_list("score", flat=True)) == [0, 1, 2]


def test_aatomic_rejects_unsafe_prebuilt_writes(pg_unified_alias):
    alias, _ = pg_unified_alias
    items = W15StandaloneItem.objects.using(alias)

    class CustomClone(QuerySet):
        def _clone(self):
            return self.model.objects.using(self.db)

    queries = [items.extra(where=["1 = 0"]), CustomClone(W15StandaloneItem, using=alias)]
    queries[1].query.add_q(Q(pk=-1))

    async def write():
        async with stochelo.aatomic(using=alias):
            for query in queries:
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await query.aupdate(score=9)
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await query.adelete()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(write())


def test_aatomic_resolves_callable_only_after_finding_locked_row(pg_unified_alias):
    alias, _ = pg_unified_alias
    item = W15StandaloneItem.objects.using(alias).create(code="lock-default", score=1)
    statements = []
    calls = []

    def observe(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    def score():
        calls.append(statements[-1])
        return 7

    async def write():
        query = W15StandaloneItem.objects.using(alias)
        with connections[alias].execute_wrapper(observe):
            async with stochelo.aatomic(using=alias):
                obj, created = await query.aupdate_or_create(pk=item.pk, defaults={"score": score})
                assert not created and obj.score == 7
                with pytest.raises(IntegrityError):
                    await query.aupdate_or_create(
                        code="invalid-create",
                        defaults={"score": score},
                        create_defaults={"score": lambda: None},
                    )

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0
    assert len(calls) == 1
    assert "FOR UPDATE" in calls[0]


def test_full_async_orm_postgres_parity_and_concurrency(pg_unified_alias):
    alias, _ = pg_unified_alias

    async def run_full_async_workflow(prefix: str) -> dict:
        # 1. Concurrent acreate burst (20 concurrent coroutines)
        created_items = await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias).acreate(
                    code=f"{prefix}_c_{i:02d}",
                    name=f"Item_{i:02d}",
                    score=10 * (i + 1),
                    amount=Decimal(f"{i + 1}.50"),
                    active=(i % 2 == 0),
                )
                for i in range(20)
            ]
        )
        assert all(obj.pk is not None and obj._state.adding is False for obj in created_items)
        assert all(obj.created_at is not None and obj.updated_at is not None for obj in created_items)

        # 2. aaggregate (basic, filtered, expression-wrapped, empty)
        agg_main = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_c_"
        ).aaggregate(
            total=Count("id"),
            active_cnt=Count("id", filter=Q(active=True)),
            sum_score=Sum("score"),
            avg_score=Avg("score"),
            min_score=Min("score"),
            max_score=Max("score"),
            sum_amount=Sum("amount"),
            score_plus_cnt=Sum("score") + Count("id"),
        )
        agg_empty = await W15StandaloneItem.objects.using(alias).none().aaggregate(
            total=Count("id"),
            sum_score=Sum("score"),
        )

        # 3. Concurrent aupdate (scalar + F expression)
        upd_counts = await asyncio.gather(
            W15StandaloneItem.objects.using(alias)
            .filter(code__startswith=f"{prefix}_c_", active=True)
            .aupdate(score=F("score") + 5),
            W15StandaloneItem.objects.using(alias)
            .filter(code=f"{prefix}_c_01")
            .aupdate(name="Updated_01"),
        )

        # 4. abulk_create (without PK, multi-batch, ignore_conflicts, update_conflicts)
        bulk_objs = [
            W15StandaloneItem(
                code=f"{prefix}_b_{i:02d}",
                name=f"Bulk_{i:02d}",
                score=100 + i,
                amount=Decimal("2.25"),
                active=True,
            )
            for i in range(7)
        ]
        bulk_res = await W15StandaloneItem.objects.using(alias).abulk_create(
            bulk_objs, batch_size=3
        )
        assert all(o.pk is not None and o._state.adding is False for o in bulk_res)

        await W15StandaloneItem.objects.using(alias).abulk_create(
            [
                W15StandaloneItem(
                    code=f"{prefix}_b_00", name="IgnoredDup", score=999, amount=Decimal("9.99")
                ),
                W15StandaloneItem(
                    code=f"{prefix}_b_extra", name="Inserted", score=77, amount=Decimal("3.00")
                ),
            ],
            ignore_conflicts=True,
        )
        await W15StandaloneItem.objects.using(alias).abulk_create(
            [
                W15StandaloneItem(
                    code=f"{prefix}_b_01", name="Upserted_01", score=888, amount=Decimal("8.88")
                )
            ],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["name", "score"],
        )

        # 5. abulk_update (multi-batch + filtered queryset)
        for idx, obj in enumerate(bulk_res):
            obj.score = 500 + idx
            obj.name = f"BulkUpd_{idx}"
        bu_count = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_b_"
        ).abulk_update(bulk_res, ["score", "name"], batch_size=3)

        # 6. aget_or_create (create + existing + concurrent race on same unique code)
        goc_new, goc_c1 = await W15StandaloneItem.objects.using(alias).aget_or_create(
            code=f"{prefix}_goc_single",
            defaults={"name": lambda: "FromCallable", "score": 33, "amount": Decimal("1.10")},
        )
        goc_existing, goc_c2 = await W15StandaloneItem.objects.using(alias).aget_or_create(
            code=f"{prefix}_goc_single",
            defaults={"name": "ShouldNotOverwrite", "score": 99},
        )
        goc_race = await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias).aget_or_create(
                    code=f"{prefix}_goc_race",
                    defaults={"name": "Racer", "score": 42, "amount": Decimal("4.20")},
                )
                for _ in range(8)
            ]
        )

        # 7. aupdate_or_create (create with create_defaults + update + concurrent race)
        uoc_new, uoc_c1 = await W15StandaloneItem.objects.using(alias).aupdate_or_create(
            code=f"{prefix}_uoc_single",
            defaults={"name": "UpdatedName", "score": 200},
            create_defaults={"name": "CreatedName", "score": 10, "amount": Decimal("5.00")},
        )
        uoc_upd, uoc_c2 = await W15StandaloneItem.objects.using(alias).aupdate_or_create(
            code=f"{prefix}_uoc_single",
            defaults={"name": lambda: "CallableUpdated", "score": 250},
            create_defaults={"name": "Unused", "score": 0},
        )
        uoc_race = await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias).aupdate_or_create(
                    code=f"{prefix}_uoc_race",
                    defaults={"name": "RaceFinal", "score": 777},
                    create_defaults={"name": "RaceInit", "score": 1, "amount": Decimal("1.00")},
                )
                for _ in range(6)
            ]
        )

        # 8. Model.asave (insert + update_fields + full update) & Model.arefresh_from_db
        m_inst = W15StandaloneItem(
            code=f"{prefix}_asave_01", name="BeforeSave", score=11, amount=Decimal("6.50")
        )
        await m_inst.asave(using=alias)
        assert m_inst.pk is not None
        m_inst.score = 22
        await m_inst.asave(using=alias, update_fields=["score"])
        await W15StandaloneItem.objects.using(alias).filter(pk=m_inst.pk).aupdate(
            name="RemoteChanged", score=99
        )
        await m_inst.arefresh_from_db(using=alias, fields=["score"])
        partial_refresh_snap = (m_inst.name, m_inst.score)
        await m_inst.arefresh_from_db(using=alias)
        full_refresh_snap = (m_inst.name, m_inst.score, m_inst.amount)

        # 9. Reads (alist, aget, acount, aexists, afirst, alast)
        listed = await stochelo.alist(
            W15StandaloneItem.objects.using(alias)
            .filter(code__startswith=f"{prefix}_")
            .order_by("code")
        )
        got_one = await W15StandaloneItem.objects.using(alias).aget(code=f"{prefix}_c_01")
        cnt_val = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_"
        ).acount()
        exists_val = await W15StandaloneItem.objects.using(alias).filter(
            code=f"{prefix}_uoc_single"
        ).aexists()
        first_obj = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_c_"
        ).order_by("code").afirst()
        last_obj = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_c_"
        ).order_by("code").alast()

        # 10. Model.adelete & QuerySet.adelete
        del_inst_res = await m_inst.adelete(using=alias)
        assert m_inst.pk is None
        del_qs_res = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_"
        ).adelete()
        remaining = await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_"
        ).acount()

        return {
            "agg_main": agg_main,
            "agg_empty": agg_empty,
            "upd_counts": list(upd_counts),
            "bu_count": bu_count,
            "goc_single": (goc_new.name, goc_new.score, goc_c1, goc_existing.name, goc_c2),
            "goc_race_created_count": sum(1 for _, c in goc_race if c),
            "goc_race_pks": len({o.pk for o, _ in goc_race}),
            "uoc_single": (uoc_new.name, uoc_new.score, uoc_c1, uoc_upd.name, uoc_upd.score, uoc_c2),
            "uoc_race_created_count": sum(1 for _, c in uoc_race if c),
            "uoc_race_pks": len({o.pk for o, _ in uoc_race}),
            "partial_refresh": partial_refresh_snap,
            "full_refresh": full_refresh_snap,
            "listed_count": len(listed),
            "got_one": (got_one.name, got_one.score),
            "cnt_val": cnt_val,
            "exists_val": exists_val,
            "first_code": first_obj.code.replace(prefix, "P"),
            "last_code": last_obj.code.replace(prefix, "P"),
            "del_inst_res": del_inst_res,
            "del_qs_res": del_qs_res,
            "remaining": remaining,
        }

    # Stock Django baseline
    stock_res = asyncio.run(run_full_async_workflow("stock"))

    # Stochelo GIL-free tokio-postgres async pool
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        native_res = asyncio.run(run_full_async_workflow("native"))
        asnap = stochelo.get_async_wire_telemetry()

        # Verify IntegrityError propagation on duplicate unique key
        async def check_integrity_error():
            obj = await W15StandaloneItem.objects.using(alias).acreate(
                code="dup_err_key", name="First", score=1
            )
            try:
                with pytest.raises(IntegrityError):
                    await W15StandaloneItem.objects.using(alias).acreate(
                        code="dup_err_key", name="Second", score=2
                    )
            finally:
                await obj.adelete(using=alias)

        asyncio.run(check_integrity_error())

    assert native_res == stock_res
    assert native_res["goc_race_created_count"] == 1
    assert native_res["goc_race_pks"] == 1
    assert native_res["uoc_race_created_count"] == 1
    assert native_res["uoc_race_pks"] == 1
    assert native_res["remaining"] == 0
    assert asnap.async_wire_fallbacks == 2, asnap
    assert asnap.fallback_reasons == {"callable_defaults": 2}, asnap
    assert asnap.async_wire_executions >= 50, asnap


@pytest.mark.parametrize("operation", ["create", "update", "insert", "save", "instance", "queryset"])
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("backend", ["stock", "unified"])
def test_async_caught_single_write_error(pg_unified_alias, pg_standard_alias, operation, after, backend):
    alias = pg_standard_alias if backend == "stock" else pg_unified_alias[0]
    code = f"single-{operation}-{after}-{backend}"
    items = W15StandaloneItem.objects.using(alias)
    row = items.create(code=code, name="before")

    def interrupt(execute, sql, params, many, context):
        if sql.startswith(("INSERT", "UPDATE", "DELETE")):
            if after:
                execute(sql, params, many, context)
            raise ValueError("interrupted write")
        return execute(sql, params, many, context)

    async def write():
        items = W15StandaloneItem.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await items.filter(pk=row.pk).aupdate(score=1)
            async with stochelo.aatomic(using=alias):
                with connections[alias].execute_wrapper(interrupt):
                    with pytest.raises(ValueError, match="interrupted write"):
                        if operation == "create":
                            await items.acreate(code=code + "-new", name="new")
                        elif operation == "insert":
                            await W15StandaloneItem(code=code + "-new", name="new").asave(using=alias)
                        elif operation == "update":
                            await items.filter(pk=row.pk).aupdate(name="after")
                        elif operation == "save":
                            row.name = "after"
                            await row.asave(using=alias, update_fields=["name"])
                        elif operation == "instance":
                            await row.adelete(using=alias)
                        else:
                            await items.filter(pk=row.pk).adelete()
                with pytest.raises(transaction.TransactionManagementError):
                    await items.acount()
            assert (await items.aget(code=code)).score == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(write())
    assert items.get(code=code).name == "before"
    assert not items.filter(code=code + "-new").exists()


@pytest.mark.parametrize("operation", ["delete", "get_or_create", "update_or_create"])
@pytest.mark.parametrize("backend", ["stock", "unified"])
def test_async_caught_pooled_write_error(pg_unified_alias, pg_standard_alias, operation, backend):
    alias = pg_standard_alias if backend == "stock" else pg_unified_alias[0]
    code = f"pool-{operation}-{backend}"
    if operation == "delete":
        W15StandaloneItem.objects.using(alias).create(code=code, name="keep")

    def interrupt(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith(("INSERT", "DELETE")):
            raise ValueError("interrupted write")
        return result

    async def write():
        items = W15StandaloneItem.objects.using(alias)
        with connections[alias].execute_wrapper(interrupt):
            with pytest.raises(ValueError, match="interrupted write"):
                if operation == "delete":
                    await items.filter(code=code).adelete()
                else:
                    await getattr(items, "a" + operation)(code=code, defaults={"name": "new"})

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(write())
    assert W15StandaloneItem.objects.using(alias).filter(code=code).exists() == (operation == "delete")


def test_async_soundness_guards_atomic_signals_custom_hooks_and_cascade(pg_unified_alias):
    alias, _ = pg_unified_alias

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Inside transaction.atomic(): MUST fall back to sync_to_async, see uncommitted writes,
        # and roll back cleanly when the atomic block rolls back!
        stochelo.reset_async_wire_telemetry()
        with transaction.atomic(using=alias):
            sync_row = W15StandaloneItem.objects.using(alias).create(
                code="atomic_sync_row", name="Uncommitted", score=15
            )

            async def run_in_atomic():
                seen = await W15StandaloneItem.objects.using(alias).aget(code="atomic_sync_row")
                assert seen.score == 15
                agg = await W15StandaloneItem.objects.using(alias).filter(
                    code="atomic_sync_row"
                ).aaggregate(s=Sum("score"))
                assert agg == {"s": 15}
                created = await W15StandaloneItem.objects.using(alias).acreate(
                    code="atomic_async_row", name="InTx", score=25
                )
                upd_n = await W15StandaloneItem.objects.using(alias).filter(
                    pk=created.pk
                ).aupdate(score=35)
                assert upd_n == 1
                await created.arefresh_from_db(using=alias)
                assert created.score == 35
                created.score = 45
                await created.asave(using=alias, update_fields=["score"])
                await W15StandaloneItem.objects.using(alias).abulk_create(
                    [W15StandaloneItem(code="atomic_bulk_1", name="B1", score=5)]
                )
                b_obj = await W15StandaloneItem.objects.using(alias).aget(code="atomic_bulk_1")
                b_obj.score = 55
                await W15StandaloneItem.objects.using(alias).abulk_update([b_obj], ["score"])
                goc, was_new = await W15StandaloneItem.objects.using(alias).aget_or_create(
                    code="atomic_goc", defaults={"name": "G", "score": 7}
                )
                assert was_new is True
                uoc, was_new2 = await W15StandaloneItem.objects.using(alias).aupdate_or_create(
                    code="atomic_goc", defaults={"score": 77}
                )
                assert was_new2 is False and uoc.score == 77
                await created.adelete(using=alias)
                await W15StandaloneItem.objects.using(alias).filter(pk=sync_row.pk).adelete()

            async_to_sync(run_in_atomic)()
            asnap_tx = stochelo.get_async_wire_telemetry()
            if hasattr(connections[alias], "_stochelo_rust_session"):
                assert asnap_tx.async_wire_executions >= 10, asnap_tx
                assert asnap_tx.async_wire_fallbacks == 0, asnap_tx
            else:
                assert asnap_tx.async_wire_executions == 0, asnap_tx
                assert asnap_tx.fallback_reasons.get("in_atomic_block", 0) >= 10, asnap_tx
            transaction.set_rollback(True, using=alias)

        assert W15StandaloneItem.objects.using(alias).filter(code__startswith="atomic_").count() == 0

        # 1b. With autocommit=False: MUST fall back cleanly and honor manual rollback
        stochelo.reset_async_wire_telemetry()
        transaction.set_autocommit(False, using=alias)
        try:
            async def run_no_autocommit():
                obj = await W15StandaloneItem.objects.using(alias).acreate(
                    code="no_ac_row", name="ManualTx", score=8
                )
                got = await W15StandaloneItem.objects.using(alias).aget(pk=obj.pk)
                assert got.name == "ManualTx"

            async_to_sync(run_no_autocommit)()
            asnap_ac = stochelo.get_async_wire_telemetry()
            if hasattr(connections[alias], "_stochelo_rust_session"):
                assert asnap_ac.async_wire_executions >= 2, asnap_ac
                assert asnap_ac.async_wire_fallbacks == 0, asnap_ac
            else:
                assert asnap_ac.async_wire_executions == 0, asnap_ac
                assert asnap_ac.fallback_reasons.get("autocommit_disabled", 0) >= 2, asnap_ac
            transaction.rollback(using=alias)
        finally:
            transaction.set_autocommit(True, using=alias)
        assert W15StandaloneItem.objects.using(alias).filter(code="no_ac_row").exists() is False

        # 2. Signals (pre_save / post_save / pre_delete / post_delete) MUST NOT be bypassed
        signal_events: list[str] = []

        def on_pre_save(sender, instance, **kwargs):
            signal_events.append(f"pre_save:{instance.code}")

        def on_post_save(sender, instance, created, **kwargs):
            signal_events.append(f"post_save:{instance.code}:{created}")

        def on_pre_delete(sender, instance, **kwargs):
            signal_events.append(f"pre_delete:{instance.code}")

        def on_post_delete(sender, instance, **kwargs):
            signal_events.append(f"post_delete:{instance.code}")

        pre_save.connect(on_pre_save, sender=W15StandaloneItem)
        post_save.connect(on_post_save, sender=W15StandaloneItem)
        pre_delete.connect(on_pre_delete, sender=W15StandaloneItem)
        post_delete.connect(on_post_delete, sender=W15StandaloneItem)
        try:
            stochelo.reset_async_wire_telemetry()

            async def run_with_signals():
                obj = await W15StandaloneItem.objects.using(alias).acreate(
                    code="sig_item_1", name="Sig", score=1
                )
                obj.score = 2
                await obj.asave(using=alias)
                await obj.adelete(using=alias)
                obj2 = await W15StandaloneItem.objects.using(alias).acreate(
                    code="sig_item_2", name="Sig2", score=3
                )
                await W15StandaloneItem.objects.using(alias).filter(pk=obj2.pk).adelete()

            asyncio.run(run_with_signals())
            asnap_sig = stochelo.get_async_wire_telemetry()
            assert asnap_sig.async_wire_executions == 0, asnap_sig
            assert asnap_sig.fallback_reasons.get("has_signals", 0) == 5, asnap_sig
            assert signal_events == [
                "pre_save:sig_item_1",
                "post_save:sig_item_1:True",
                "pre_save:sig_item_1",
                "post_save:sig_item_1:False",
                "pre_delete:sig_item_1",
                "post_delete:sig_item_1",
                "pre_save:sig_item_2",
                "post_save:sig_item_2:True",
                "pre_delete:sig_item_2",
                "post_delete:sig_item_2",
            ]
        finally:
            pre_save.disconnect(on_pre_save, sender=W15StandaloneItem)
            post_save.disconnect(on_post_save, sender=W15StandaloneItem)
            pre_delete.disconnect(on_pre_delete, sender=W15StandaloneItem)
            post_delete.disconnect(on_post_delete, sender=W15StandaloneItem)

        # 3. Custom Model.save() / delete() / refresh_from_db() MUST NOT be bypassed
        W15CustomHookItem.save_calls = 0
        W15CustomHookItem.delete_calls = 0
        W15CustomHookItem.refresh_calls = 0
        stochelo.reset_async_wire_telemetry()

        async def run_custom_hooks():
            item = await W15CustomHookItem.objects.using(alias).acreate(name="hooked")
            assert item.note == "custom:hooked"
            item.name = "hooked2"
            await item.asave(using=alias)
            assert item.note == "custom:hooked2"
            await item.arefresh_from_db(using=alias)
            await item.adelete(using=alias)

        asyncio.run(run_custom_hooks())
        assert W15CustomHookItem.save_calls == 2
        assert W15CustomHookItem.refresh_calls == 1
        assert W15CustomHookItem.delete_calls == 1
        asnap_hook = stochelo.get_async_wire_telemetry()
        assert asnap_hook.async_wire_executions == 0, asnap_hook
        assert asnap_hook.async_wire_fallbacks == 4, asnap_hook

        # 4. Parent model with CASCADE children MUST fall back cleanly on adelete and cascade
        stochelo.reset_async_wire_telemetry()

        async def run_cascade_adelete():
            temp_author = await W15Author.objects.using(alias).acreate(name="CascadeTemp")
            temp_book = await W15Book.objects.using(alias).acreate(
                author=temp_author, title="CascadeBook", pages=10
            )
            del_count, del_map = await temp_author.adelete(using=alias)
            assert del_count == 2
            assert del_map.get("contenttypes.W15Author") == 1
            assert del_map.get("contenttypes.W15Book") == 1
            assert await W15Book.objects.using(alias).filter(pk=temp_book.pk).aexists() is False

        asyncio.run(run_cascade_adelete())
        asnap_cas = stochelo.get_async_wire_telemetry()
        assert asnap_cas.fallback_reasons.get("has_cascade_or_private_relations", 0) >= 1, asnap_cas

        # 5. execute_wrappers run cleanly around async wire without fallback
        wrapper_calls: list[str] = []

        def recorder_wrapper(execute, sql, params, many, context):
            wrapper_calls.append(sql)
            return execute(sql, params, many, context)

        stochelo.reset_async_wire_telemetry()

        async def run_with_wrapper():
            obj = await W15StandaloneItem.objects.using(alias).acreate(
                code="wrapped_row", name="Wrapped", score=9
            )
            await obj.adelete(using=alias)

        with connections[alias].execute_wrapper(recorder_wrapper):
            async_to_sync(run_with_wrapper)()
        assert len(wrapper_calls) >= 2
        asnap_wrp = stochelo.get_async_wire_telemetry()
        assert asnap_wrp.async_wire_executions == 2, asnap_wrp
        assert asnap_wrp.fallback_reasons.get("execute_wrappers_active", 0) == 0, asnap_wrp


def test_microbenchmark_async_and_pipelined_prefetch(pg_unified_alias):
    alias, _ = pg_unified_alias

    async def bench_async_burst(prefix: str) -> float:
        t0 = time.perf_counter()
        objs = await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias).acreate(
                    code=f"{prefix}_{i:02d}", name=f"B_{i:02d}", score=i, amount=Decimal("1.00")
                )
                for i in range(20)
            ]
        )
        await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias)
                .filter(code__startswith=f"{prefix}_")
                .aaggregate(cnt=Count("id"), total=Sum("score"))
                for _ in range(20)
            ]
        )
        await asyncio.gather(
            *[
                W15StandaloneItem.objects.using(alias)
                .filter(pk=obj.pk)
                .aupdate(score=F("score") + 1)
                for obj in objs
            ]
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        await W15StandaloneItem.objects.using(alias).filter(
            code__startswith=f"{prefix}_"
        ).adelete()
        return elapsed_ms

    # Warmup + measure stock Django async
    asyncio.run(bench_async_burst("bm_warm_s"))
    stock_async_ms = asyncio.run(bench_async_burst("bm_stock"))

    # Warmup + measure Stochelo async pool
    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(bench_async_burst("bm_warm_n"))
        stochelo.reset_async_wire_telemetry()
        native_async_ms = asyncio.run(bench_async_burst("bm_native"))
        asnap = stochelo.get_async_wire_telemetry()
        assert asnap.async_wire_fallbacks == 0
        assert asnap.async_wire_executions >= 60

    # Measure 4-lookup prefetch_related (20 iterations)
    def bench_prefetch() -> float:
        t0 = time.perf_counter()
        for _ in range(20):
            res = list(
                W15Author.objects.using(alias)
                .prefetch_related("books", "awards", "tags", "reviews")
                .order_by("id")
            )
            assert len(res) == 3
        return (time.perf_counter() - t0) * 1000.0

    bench_prefetch()
    stock_prefetch_ms = bench_prefetch()

    with stochelo.patch_django(), stochelo.direct_driver():
        bench_prefetch()
        stochelo.reset_wire_telemetry()
        native_prefetch_ms = bench_prefetch()
        wsnap = stochelo.get_wire_telemetry()
        assert wsnap.direct_wire_fallbacks == 0
        assert wsnap.pipelined_batches == 20
        assert wsnap.pipelined_queries == 80

    print(
        f"\n[Async Bench] Async 20x(acreate+aaggregate+aupdate): "
        f"stock={stock_async_ms:.2f}ms vs stochelo={native_async_ms:.2f}ms "
        f"({stock_async_ms / max(native_async_ms, 0.01):.2f}x) | "
        f"4-lookup prefetch x20: stock={stock_prefetch_ms:.2f}ms vs "
        f"stochelo={native_prefetch_ms:.2f}ms "
        f"({stock_prefetch_ms / max(native_prefetch_ms, 0.01):.2f}x)"
    )
