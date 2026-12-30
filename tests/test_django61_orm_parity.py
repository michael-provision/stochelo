import asyncio
from contextlib import nullcontext
import datetime
import os
import subprocess
import sys
import tempfile
import uuid
import warnings

from asgiref.sync import async_to_sync, sync_to_async
import django
from django.conf import settings
from postgres_test_database import POSTGRES_TEST_DATABASE

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-django61-parity",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import NotSupportedError, connections, models, transaction
from django.db.models import Count, F, Prefetch, Q, Value
from django.db.models.signals import post_delete, pre_delete
import pytest

import stochelo

IS_DJANGO_61 = django.VERSION >= (6, 1)

if IS_DJANGO_61:
    from django.core.exceptions import FieldFetchBlocked
    from django.db.models import (
        DB_CASCADE,
        DB_SET_DEFAULT,
        DB_SET_NULL,
        BitAnd,
        BitOr,
        BitXor,
        JSONNull,
    )
    from django.db.models.fetch_modes import FETCH_ONE, FETCH_PEERS, FETCH_RAISE
    from django.db.models.functions import UUID4, UUID7
else:
    FieldFetchBlocked = None
    DB_CASCADE = None
    DB_SET_DEFAULT = None
    DB_SET_NULL = None
    BitAnd = None
    BitOr = None
    BitXor = None
    JSONNull = None
    FETCH_ONE = None
    FETCH_PEERS = None
    FETCH_RAISE = None
    UUID4 = None
    UUID7 = None


# ---------------------------------------------------------------------------
# Shared models (compatible with both Django 6.0 and Django 6.1)
# ---------------------------------------------------------------------------


class W23Publisher(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=64, default="UK")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_publisher"


class W23Author(models.Model):
    name = models.CharField(max_length=64)
    bio = models.TextField(default="")
    publisher = models.ForeignKey(
        W23Publisher, on_delete=models.CASCADE, related_name="authors", null=True
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_author"


class W23Book(models.Model):
    title = models.CharField(max_length=64)
    summary = models.TextField(default="")
    pages = models.IntegerField(default=100)
    author = models.ForeignKey(W23Author, on_delete=models.CASCADE, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_book"


class W23CustomFromDbBook(models.Model):
    title = models.CharField(max_length=64)
    notes = models.TextField(default="")
    author = models.ForeignKey(W23Author, on_delete=models.CASCADE, related_name="custom_books")

    from_db_calls = 0

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_custom_book"

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        cls.from_db_calls += 1
        obj = super().from_db(db, field_names, values, **kwargs)
        obj._custom_marker = True
        return obj


class W23JsonRow(models.Model):
    label = models.CharField(max_length=64)
    data = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_json_row"


class W23UuidRow(models.Model):
    label = models.CharField(max_length=64)
    uid = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_uuid_row"


class W23BitRow(models.Model):
    grp = models.CharField(max_length=32)
    mask = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23dj61_bit_row"


BASE_MODELS = [
    W23Publisher,
    W23Author,
    W23Book,
    W23CustomFromDbBook,
    W23JsonRow,
    W23UuidRow,
    W23BitRow,
]


# ---------------------------------------------------------------------------
# Django 6.1-only models (DB_CASCADE / DB_SET_NULL / DB_SET_DEFAULT / db_default)
# ---------------------------------------------------------------------------

if IS_DJANGO_61:

    class W23DbParent(models.Model):
        id = models.IntegerField(primary_key=True)
        name = models.CharField(max_length=64)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_db_parent"

    class W23DbCascadeChild(models.Model):
        name = models.CharField(max_length=64)
        parent = models.ForeignKey(
            W23DbParent, on_delete=DB_CASCADE, related_name="db_cascade_children"
        )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_db_cascade_child"

    class W23DbSetNullChild(models.Model):
        name = models.CharField(max_length=64)
        parent = models.ForeignKey(
            W23DbParent, null=True, on_delete=DB_SET_NULL, related_name="db_set_null_children"
        )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_db_set_null_child"

    class W23DbSetDefaultChild(models.Model):
        name = models.CharField(max_length=64)
        parent = models.ForeignKey(
            W23DbParent,
            db_default=1,
            on_delete=DB_SET_DEFAULT,
            related_name="db_set_default_children",
        )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_db_set_default_child"

    class W23MixedParent(models.Model):
        name = models.CharField(max_length=64)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_mixed_parent"

    class W23MixedPyChild(models.Model):
        name = models.CharField(max_length=64)
        parent = models.ForeignKey(
            W23MixedParent, on_delete=models.CASCADE, related_name="py_children"
        )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_mixed_py_child"

    class W23MixedDbChild(models.Model):
        name = models.CharField(max_length=64)
        parent = models.ForeignKey(
            W23MixedParent, on_delete=DB_CASCADE, related_name="db_children"
        )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_mixed_db_child"

    class W23UuidDbDefaultRow(models.Model):
        id = models.UUIDField(primary_key=True, db_default=UUID4())
        label = models.CharField(max_length=64)
        event_id = models.UUIDField(db_default=UUID7())

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_uuid_dbdef"

    class W23JsonNullDbDefaultRow(models.Model):
        label = models.CharField(max_length=64)
        data = models.JSONField(null=True, db_default=JSONNull())

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23dj61_jsonnull_dbdef"

    DJ61_MODELS = [
        W23DbParent,
        W23DbCascadeChild,
        W23DbSetNullChild,
        W23DbSetDefaultChild,
        W23MixedParent,
        W23MixedPyChild,
        W23MixedDbChild,
        W23UuidDbDefaultRow,
        W23JsonNullDbDefaultRow,
    ]
else:
    DJ61_MODELS = []

ALL_MODELS = BASE_MODELS + DJ61_MODELS


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
    }


def _drop_alias(alias: str) -> None:
    try:
        connections[alias].close()
    except Exception:
        pass
    try:
        del connections._connections._storage.__dict__[alias]
    except Exception:
        pass
    connections.databases.pop(alias, None)
    if hasattr(connections, "_settings"):
        connections._settings.pop(alias, None)


def _pg_probe() -> bool:
    alias = "w23_dj61_probe"
    connections.databases[alias] = _pg_cfg("django.db.backends.postgresql")
    try:
        with connections[alias].cursor() as cur:
            cur.execute("SELECT 1")
            return cur.fetchone() == (1,)
    except Exception:
        return False
    finally:
        _drop_alias(alias)


PG_AVAILABLE = _pg_probe()


def _create_tables(alias: str, model_list: list[type[models.Model]]) -> None:
    conn = connections[alias]
    with conn.schema_editor() as se:
        for m in reversed(model_list):
            if m._meta.db_table in conn.introspection.table_names():
                se.delete_model(m)
        for m in model_list:
            se.create_model(m)


def _drop_tables(alias: str, model_list: list[type[models.Model]]) -> None:
    conn = connections[alias]
    with conn.schema_editor() as se:
        for m in reversed(model_list):
            if m._meta.db_table in conn.introspection.table_names():
                se.delete_model(m)


@pytest.fixture(scope="module")
def sqlite_aliases():
    fd, path = tempfile.mkstemp(prefix="stochelo_w23_dj61_", suffix=".sqlite3")
    os.close(fd)
    stock_alias = "w23_dj61_sq_stock"
    uni_alias = "w23_dj61_sq_uni"
    connections.databases[stock_alias] = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": path,
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
    }
    connections.databases[uni_alias] = {
        "ENGINE": "stochelo.backends.sqlite3",
        "NAME": path,
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
    }
    sqlite_models = ALL_MODELS
    if IS_DJANGO_61 and not connections[stock_alias].features.supports_uuid7_function:
        sqlite_models = [m for m in ALL_MODELS if m is not W23UuidDbDefaultRow]
    _create_tables(stock_alias, sqlite_models)
    try:
        yield stock_alias, uni_alias
    finally:
        for a in (stock_alias, uni_alias):
            _drop_alias(a)
        stochelo.close_direct_connections()
        try:
            os.unlink(path)
        except OSError:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    stock_alias = "w23_dj61_pg_stock"
    uni_alias = "w23_dj61_pg_uni"
    connections.databases[stock_alias] = _pg_cfg("django.db.backends.postgresql")
    connections.databases[uni_alias] = _pg_cfg("stochelo.backends.postgresql")
    _create_tables(stock_alias, ALL_MODELS)
    try:
        yield stock_alias, uni_alias
    finally:
        try:
            _drop_tables(stock_alias, ALL_MODELS)
        except Exception:
            pass
        for a in (stock_alias, uni_alias):
            _drop_alias(a)
        stochelo.close_direct_connections()


def _count_queries(alias: str, fn):
    conn = connections[alias]
    count = 0

    def _wrapper(execute, sql, params, many, context):
        nonlocal count
        count += 1
        return execute(sql, params, many, context)

    with conn.execute_wrapper(_wrapper):
        res = fn()
    return count, res


def _seed_library(alias: str) -> None:
    W23CustomFromDbBook.objects.using(alias).all().delete()
    W23Book.objects.using(alias).all().delete()
    W23Author.objects.using(alias).all().delete()
    W23Publisher.objects.using(alias).all().delete()

    p1 = W23Publisher.objects.using(alias).create(name="PubA", country="UK")
    p2 = W23Publisher.objects.using(alias).create(name="PubB", country="FR")
    a1 = W23Author.objects.using(alias).create(name="Alice", bio="Bio of Alice", publisher=p1)
    a2 = W23Author.objects.using(alias).create(name="Bob", bio="Bio of Bob", publisher=p2)
    a3 = W23Author.objects.using(alias).create(name="Carol", bio="Bio of Carol", publisher=p1)
    W23Book.objects.using(alias).bulk_create(
        [
            W23Book(title="B1", summary="Sum1", pages=100, author=a1),
            W23Book(title="B2", summary="Sum2", pages=200, author=a2),
            W23Book(title="B3", summary="Sum3", pages=300, author=a3),
            W23Book(title="B4", summary="Sum4", pages=400, author=a1),
        ]
    )
    W23CustomFromDbBook.objects.using(alias).bulk_create(
        [
            W23CustomFromDbBook(title="CB1", notes="N1", author=a1),
            W23CustomFromDbBook(title="CB2", notes="N2", author=a2),
            W23CustomFromDbBook(title="CB3", notes="N3", author=a3),
        ]
    )


# ---------------------------------------------------------------------------
# 0. Dual-version (Django 6.0 & 6.1) compatibility test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", [0, 1])
def test_sqlite_first_bulk_operation_opens_connection(sqlite_aliases, backend):
    alias = sqlite_aliases[backend]
    connection = connections[alias]
    publishers = W23Publisher.objects.using(alias)
    original = type(connection.features).max_query_params
    connection.close()
    with stochelo.patch_django():
        assert connection.connection is None
        publisher = W23Publisher(name="First call")
        publishers.bulk_create([publisher])
        try:
            connection.close()
            publisher.country = "CA"
            assert publishers.bulk_update([publisher], ["country"]) == 1
            connection.close()
            assert publishers.in_bulk([publisher.pk])[publisher.pk].country == "CA"
        finally:
            publishers.filter(pk=publisher.pk).delete()
    assert type(connection.features).max_query_params is original


def test_sqlite_app_starts_without_postgres_drivers():
    code = """
import sys
sys.modules["psycopg"] = sys.modules["psycopg2"] = None

import django
from django.conf import settings

settings.configure(
    INSTALLED_APPS=["stochelo"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
django.setup()

import stochelo
from django.db import connection

assert stochelo.is_installed()
with connection.cursor() as cursor:
    cursor.execute("SELECT 1")
    assert cursor.fetchone() == (1,)
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_django60_and_61_compat_baseline(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _seed_library(stock_alias)

    with stochelo.patch_django():
        qs = W23Book.objects.using(uni_alias).select_related("author").order_by("title")
        if IS_DJANGO_61:
            assert hasattr(qs, "_fetch_mode")
            assert qs._fetch_mode is FETCH_ONE
            assert hasattr(models.QuerySet, "fetch_mode")
        else:
            assert not hasattr(models.QuerySet, "fetch_mode")

        books = list(qs)
        assert [(b.title, b.author.name) for b in books] == [
            ("B1", "Alice"),
            ("B2", "Bob"),
            ("B3", "Carol"),
            ("B4", "Alice"),
        ]

        # values_list().in_bulk(): TypeError on Django 6.0, native dict on Django 6.1+
        vl_qs = W23Book.objects.using(uni_alias).values_list("title", flat=True)
        if IS_DJANGO_61:
            assert qs.in_bulk([], field_name="pages") == {}
            assert vl_qs.in_bulk([], field_name="missing") == {}
            with pytest.raises(TypeError):
                qs.all()[:1].in_bulk([], field_name="pages")
            stochelo.reset_telemetry()
            got = vl_qs.in_bulk([b.pk for b in books])
            snap = stochelo.get_telemetry()
            assert got == {b.pk: b.title for b in books}
            assert snap.fallback_executions == 0, snap.fallback_reasons
        else:
            with pytest.raises(ValueError):
                qs.in_bulk([], field_name="pages")
            with pytest.raises(TypeError):
                vl_qs.in_bulk([b.pk for b in books])


@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
def test_implicit_order_uses_stored_key_despite_pk_alias(request, fixture):
    stock, unified = request.getfixturevalue(fixture)
    _seed_library(stock)
    ids = list(W23Book.objects.using(stock).order_by("id").values_list("id", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver():
        books = W23Book.objects.using(unified)
        alias = books.alias(pk=-F("id"))
        selected = books.annotate(pk=-F("id"))
        for rows in (
            alias,
            alias.only("title"),
            alias.extra(where=["1=1"]),
            selected.annotate(total=models.Count("*")),
            selected.union(selected),
            books.extra(select={"pk": "0"}),
        ):
            assert rows.first().pk == ids[0]
            assert rows.last().pk == ids[-1]
            list(rows)
            assert rows.first().pk == ids[0]
            assert rows.last().pk == ids[-1]
        assert alias.order_by("pk").first().pk == ids[-1]
        assert alias.order_by("pk").last().pk == ids[0]
        projected = selected.values_list("pk", flat=True)
        assert projected.first() == -ids[0]
        assert projected.last() == -ids[-1]
        both = books.values("title").annotate(pk=-F("pages"), id=models.Value(0))
        assert both.first() == {"title": "B1", "pk": -100, "id": 0}
        assert both.last() == {"title": "B4", "pk": -400, "id": 0}


def test_async_implicit_order_uses_stored_key_despite_pk_alias(pg_aliases):
    stock, unified = pg_aliases
    _seed_library(stock)
    ids = list(W23Book.objects.using(stock).order_by("id").values_list("id", flat=True))

    async def verify():
        async with stochelo.aatomic(using=unified):
            books = W23Book.objects.using(unified)
            await books.filter(id=ids[0]).aupdate(pages=42)
            rows = books.alias(pk=-F("id"))
            assert (await rows.afirst()).pages == 42
            assert (await rows.alast()).pk == ids[-1]
            assert (await rows.order_by("pk").afirst()).pk == ids[-1]
            selected = books.annotate(pk=-F("id"))
            assert (await selected.union(selected).afirst()).pages == 42

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("shape", ["dict", "named", "tuple", "flat", "extra"])
def test_projected_bulk_key_is_independent_of_selected_alias(request, fixture, shape, monkeypatch):
    stock, unified = request.getfixturevalue(fixture)
    _seed_library(stock)
    titles = dict(W23Book.objects.using(stock).order_by("id").values_list("id", "title"))
    monkeypatch.setattr(type(connections[unified].ops), "bulk_batch_size", lambda *args: 2)
    with stochelo.patch_django(), stochelo.direct_driver():
        books = W23Book.objects.using(unified).order_by("id")
        aliased = books.annotate(pk=models.Value(9), stochelo_bulk_key0=models.Value(7))
        field = "pk"
        if shape == "dict":
            rows = aliased.values("title", "pk", "stochelo_bulk_key0")
            expected = {
                k: {"title": v, "pk": 9, "stochelo_bulk_key0": 7} for k, v in titles.items()
            }
        elif shape == "tuple":
            rows = aliased.values_list("title", "title", "pk")
            expected = {k: (v, v, 9) for k, v in titles.items()}
        elif shape == "named":
            rows = aliased.values_list("title", named=True)
            expected = {k: (k, v) for k, v in titles.items()}
        elif shape == "extra":
            rows = books.extra(select={"id": "9"}).values("id", "title")
            field = "id"
            expected = {k: {"id": 9, "title": v} for k, v in titles.items()}
        else:
            rows = books.alias(pk=models.Value(9)).values_list("title", flat=True)
            expected = titles

        before = list(rows.all())
        with rows._avoid_cloning():
            result = rows.in_bulk(iter(titles), field_name=field)
        assert result == expected
        if shape == "named":
            assert all(row._fields == ("pk", "title") for row in result.values())
        assert rows.in_bulk(field_name=field) == expected
        assert list(rows.all()) == before


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
def test_async_projected_bulk_key_preserves_filters_and_transaction(pg_aliases, monkeypatch):
    stock, unified = pg_aliases
    _seed_library(stock)
    ids = list(W23Book.objects.using(stock).order_by("id").values_list("id", flat=True))
    monkeypatch.setattr(type(connections[unified].ops), "bulk_batch_size", lambda *args: 2)

    async def verify():
        async with stochelo.aatomic(using=unified):
            books = W23Book.objects.using(unified)
            rows = books.annotate(pk=F("id") + 1).filter(pk__gt=ids[0] + 1)
            projected = rows.values_list("pk", "pages", named=True)
            await books.aupdate(pages=42)
            result = await projected.ain_bulk(iter(ids))
            assert result == {k: (k + 1, 42) for k in ids[1:]}
            assert all(row._fields == ("pk", "pages") for row in result.values())
            raise RuntimeError("undo")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(RuntimeError, match="undo"):
            asyncio.run(verify())
    assert not W23Book.objects.using(stock).filter(pages=42).exists()


@pytest.mark.parametrize("shape", ["dict", "tuple", "named", "flat", "selected", "expression"])
def test_async_projected_in_bulk(pg_aliases, shape, monkeypatch):
    stock, unified = pg_aliases
    _seed_library(stock)
    ids = list(W23Book.objects.using(stock).order_by("pk").values_list("pk", flat=True))

    def project(alias):
        books = W23Book.objects.using(alias).order_by("pk")
        if shape == "dict":
            return books.values("title", "pages")
        if shape == "tuple":
            return books.values_list("pages", "title")
        if shape == "named":
            return books.values_list("title", "pages", named=True)
        if shape == "flat":
            return books.values_list("pages", flat=True)
        if shape == "selected":
            return books.values("title", "pk")
        return books.annotate(extra=F("pages") + 1).values_list("extra", flat=True)

    if IS_DJANGO_61:
        expected = project(stock).in_bulk()
        monkeypatch.setattr(type(connections[unified].ops), "bulk_batch_size", lambda *args: 2)

    async def verify():
        async with stochelo.aatomic(using=unified):
            qs = project(unified)
            if not IS_DJANGO_61:
                with pytest.raises(TypeError, match="in_bulk"):
                    await qs.ain_bulk(ids)
                return
            assert await qs.ain_bulk() == expected
            result = await qs.ain_bulk(iter(ids))
            assert result == expected
            if shape == "named":
                assert result[ids[0]]._fields == expected[ids[0]]._fields
            assert await qs.ain_bulk([], field_name="missing") == {}
            with pytest.raises(ValueError, match="unique"):
                await qs.ain_bulk(ids, field_name="pages")
            with pytest.raises(TypeError, match="limit"):
                await qs[:1].ain_bulk([])

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
def test_async_projected_in_bulk_savepoint(pg_aliases):
    stock, unified = pg_aliases
    _seed_library(stock)
    expected = W23Book.objects.using(stock).values_list("pages", flat=True).in_bulk()

    async def verify():
        books = W23Book.objects.using(unified)
        values = books.values_list("pages", flat=True)
        async with stochelo.aatomic(using=unified):
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    await books.aupdate(pages=0)
                    assert await values.ain_bulk() == dict.fromkeys(expected, 0)
                    raise RuntimeError("undo")
            assert await values.ain_bulk() == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("patched", [False, True])
def test_in_place_queryset_builders(sqlite_aliases, patched):
    stock_alias, _ = sqlite_aliases
    _seed_library(stock_alias)
    with stochelo.patch_django() if patched else nullcontext():
        original = W23Book.objects.using(stock_alias).order_by("pages")
        qs = original.filter(pages__gte=200)
        with qs._avoid_cloning():
            qs.filter(pages__lte=300)
            assert qs.exclude(title="B2") is qs
            assert qs.order_by("-pages") is qs
            assert qs.annotate(label=F("title")) is qs
            assert qs.values_list("label", flat=True) is qs
            clone = qs._clone()
            assert clone is not qs
            assert clone.all() is not clone
        assert qs.exclude(label="B3") is not qs
        assert list(qs) == ["B3"]
        assert list(clone) == ["B3"]
        assert list(original.values_list("title", flat=True)) == ["B1", "B2", "B3", "B4"]

        explicit = original._disable_cloning()
        assert explicit is original
        assert explicit.filter(title="B2") is original
        assert explicit._enable_cloning() is original
        assert explicit.exclude(title="B2") is not original
        assert list(original.values_list("title", flat=True)) == ["B2"]


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("patched", [False, True])
def test_in_place_queryset_observed_query(sqlite_aliases, patched):
    stock_alias, _ = sqlite_aliases
    _seed_library(stock_alias)
    with stochelo.patch_django() if patched else nullcontext():
        qs = W23Book.objects.using(stock_alias)
        query = qs.query
        with qs._avoid_cloning():
            assert qs.filter(title="B1") is qs
            assert qs.query is query
        assert list(qs.values_list("title", flat=True)) == ["B1"]


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("patched", [False, True])
def test_in_place_queryset_combined(sqlite_aliases, patched):
    stock_alias, _ = sqlite_aliases
    _seed_library(stock_alias)
    with stochelo.patch_django() if patched else nullcontext():
        books = W23Book.objects.using(stock_alias)
        qs = books.filter(pages=100).union(books.filter(pages=300))
        with qs._avoid_cloning():
            assert qs.order_by("-title") is qs
            assert qs.values_list("title", flat=True) is qs
        assert list(qs) == ["B3", "B1"]


# ---------------------------------------------------------------------------
# 1. QuerySet.fetch_mode() Parity (SQLite + Live PG 18 + Direct Wire + Async)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("mode", [FETCH_RAISE, FETCH_PEERS], ids=["raise", "peers"])
def test_custom_from_db_without_fetch_mode_helper(request, aliases, mode, monkeypatch):
    stock, unified = request.getfixturevalue(aliases)
    _seed_library(stock)

    def read(alias):
        books = W23CustomFromDbBook.objects.using(alias).fetch_mode(mode).defer("notes").order_by("pk")
        rows = list(books)
        assert len(rows) == 3 and all(row._custom_marker for row in rows)
        if mode is FETCH_RAISE:
            with pytest.raises(FieldFetchBlocked):
                rows[0].notes
            return None
        return [row.notes for row in rows]

    expected = _count_queries(stock, lambda: read(stock))
    assert expected == ((1, None) if mode is FETCH_RAISE else (2, ["N1", "N2", "N3"]))
    monkeypatch.setattr("stochelo.schema._django_get_from_db", None)
    with stochelo.patch_django():
        assert _count_queries(stock, lambda: read(stock)) == expected
        with stochelo.direct_driver():
            assert _count_queries(unified, lambda: read(unified)) == expected


def _run_fetch_mode_scenario(alias: str, *, check_query_counts: bool = True) -> dict:
    out: dict = {}

    # 1a. FETCH_PEERS on deferred fields -> 2 queries instead of 1 + 4
    def _peers_defer():
        books = list(
            W23Book.objects.using(alias).fetch_mode(FETCH_PEERS).defer("summary").order_by("title")
        )
        assert all(b._state.fetch_mode is FETCH_PEERS for b in books)
        assert len(books[0]._state.peers) == 4
        return [(b.title, b.summary) for b in books]

    q_defer, defer_rows = _count_queries(alias, _peers_defer)
    if check_query_counts:
        assert q_defer == 2, f"expected 2 queries for FETCH_PEERS defer, got {q_defer}"
    out["peers_defer"] = defer_rows

    # 1b. FETCH_PEERS on forward FKs -> 2 queries instead of 1 + 4
    def _peers_fk():
        books = list(W23Book.objects.using(alias).fetch_mode(FETCH_PEERS).order_by("title"))
        return [(b.title, b.author.name) for b in books]

    q_fk, fk_rows = _count_queries(alias, _peers_fk)
    if check_query_counts:
        assert q_fk == 2, f"expected 2 queries for FETCH_PEERS FK, got {q_fk}"
    out["peers_fk"] = fk_rows

    # 1c. FETCH_PEERS with select_related: deferred field + 2nd-hop FK on related instances
    def _peers_sr_defer():
        books = list(
            W23Book.objects.using(alias)
            .fetch_mode(FETCH_PEERS)
            .select_related("author")
            .defer("author__bio")
            .order_by("title")
        )
        assert all(b.author._state.fetch_mode is FETCH_PEERS for b in books)
        return [(b.title, b.author.name, b.author.bio) for b in books]

    q_sr_defer, sr_defer_rows = _count_queries(alias, _peers_sr_defer)
    if check_query_counts:
        assert q_sr_defer == 2, f"expected 2 queries for select_related FETCH_PEERS defer, got {q_sr_defer}"
    out["peers_sr_defer"] = sr_defer_rows

    def _peers_sr_hop2():
        books = list(
            W23Book.objects.using(alias)
            .fetch_mode(FETCH_PEERS)
            .select_related("author")
            .order_by("title")
        )
        return [(b.title, b.author.publisher.name) for b in books]

    q_sr_hop2, sr_hop2_rows = _count_queries(alias, _peers_sr_hop2)
    if check_query_counts:
        assert q_sr_hop2 == 2, f"expected 2 queries for select_related FETCH_PEERS 2nd-hop FK, got {q_sr_hop2}"
    out["peers_sr_hop2"] = sr_hop2_rows

    # 1d. FETCH_RAISE: blocks unfetched FK & deferred field, 0 extra queries on selected/prefetched
    books_raise = list(
        W23Book.objects.using(alias).fetch_mode(FETCH_RAISE).defer("summary").order_by("title")
    )
    assert books_raise[0]._state.fetch_mode is FETCH_RAISE
    assert books_raise[0].title == "B1"
    with pytest.raises(FieldFetchBlocked):
        _ = books_raise[0].summary
    with pytest.raises(FieldFetchBlocked):
        _ = books_raise[0].author

    books_sr_raise = list(
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_RAISE)
        .select_related("author")
        .order_by("title")
    )
    q_sr_access, sr_names = _count_queries(
        alias, lambda: [(b.title, b.author.name) for b in books_sr_raise]
    )
    assert q_sr_access == 0
    out["raise_sr_names"] = sr_names
    with pytest.raises(FieldFetchBlocked):
        _ = books_sr_raise[0].author.publisher

    books_pf_raise = list(
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_RAISE)
        .prefetch_related("author")
        .order_by("title")
    )
    q_pf_access, pf_names = _count_queries(
        alias, lambda: [(b.title, b.author.name) for b in books_pf_raise]
    )
    assert q_pf_access == 0
    out["raise_pf_names"] = pf_names
    with pytest.raises(FieldFetchBlocked):
        _ = books_pf_raise[0].author.publisher

    books_pf2_raise = list(
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_RAISE)
        .prefetch_related("author__publisher")
        .order_by("title")
    )
    q_pf2_access, pf2_names = _count_queries(
        alias, lambda: [(b.title, b.author.publisher.name) for b in books_pf2_raise]
    )
    assert q_pf2_access == 0
    out["raise_pf2_names"] = pf2_names

    # 1e. Custom from_db model with FETCH_PEERS & FETCH_RAISE
    W23CustomFromDbBook.from_db_calls = 0

    def _custom_peers():
        cbooks = list(
            W23CustomFromDbBook.objects.using(alias)
            .fetch_mode(FETCH_PEERS)
            .defer("notes")
            .order_by("title")
        )
        assert all(getattr(cb, "_custom_marker", False) for cb in cbooks)
        return [(cb.title, cb.notes) for cb in cbooks]

    q_cpeers, cpeers_rows = _count_queries(alias, _custom_peers)
    if check_query_counts:
        assert q_cpeers == 2, f"expected 2 queries for custom from_db FETCH_PEERS, got {q_cpeers}"
    assert W23CustomFromDbBook.from_db_calls == 3
    out["custom_peers"] = cpeers_rows

    cbooks_raise = list(
        W23CustomFromDbBook.objects.using(alias)
        .fetch_mode(FETCH_RAISE)
        .defer("notes")
        .order_by("title")
    )
    with pytest.raises(FieldFetchBlocked):
        _ = cbooks_raise[0].notes

    # 1f. get / first / last / in_bulk / iterator / union / create preserve fetch_mode
    b_first = W23Book.objects.using(alias).fetch_mode(FETCH_RAISE).order_by("title").first()
    b_last = W23Book.objects.using(alias).fetch_mode(FETCH_RAISE).order_by("title").last()
    b_get = W23Book.objects.using(alias).fetch_mode(FETCH_RAISE).get(pk=b_first.pk)
    assert b_first._state.fetch_mode is FETCH_RAISE
    assert b_last._state.fetch_mode is FETCH_RAISE
    assert b_get._state.fetch_mode is FETCH_RAISE
    with pytest.raises(FieldFetchBlocked):
        _ = b_get.author

    bulk_map = W23Book.objects.using(alias).fetch_mode(FETCH_PEERS).in_bulk([b_first.pk, b_last.pk])
    assert all(obj._state.fetch_mode is FETCH_PEERS for obj in bulk_map.values())
    assert len(next(iter(bulk_map.values()))._state.peers) == 2
    out["in_bulk_titles"] = sorted(obj.title for obj in bulk_map.values())

    iter_books = list(
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_PEERS)
        .defer("summary")
        .order_by("title")
        .iterator(chunk_size=10)
    )
    assert len(iter_books) == 4
    assert iter_books[0]._state.fetch_mode is FETCH_PEERS
    out["iter_summaries"] = [b.summary for b in iter_books]

    stream = (
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_PEERS)
        .select_related("author")
        .defer("summary", "author__bio")
        .order_by("title")
        .iterator(chunk_size=4)
    )
    try:
        first = next(stream)
        assert (first.summary, first.author.bio) == ("Sum1", "Bio of Alice")
        second = next(stream)
        assert "summary" in second.get_deferred_fields()
        assert "bio" in second.author.get_deferred_fields()
        assert len(first._state.peers) == len(second.author._state.peers) == 2
    finally:
        stream.close()

    stream = (
        W23Book.objects.using(alias)
        .fetch_mode(FETCH_PEERS)
        .prefetch_related("author")
        .order_by("title")
        .iterator(chunk_size=2)
    )
    try:
        first = next(stream)
        assert len(first._state.peers) == 2
        assert next(stream).author.name == "Bob"
        assert next(stream)._state.peers is first._state.peers
        assert len(first._state.peers) == 4
    finally:
        stream.close()

    u_qs = (
        W23Book.objects.using(alias).filter(title="B1")
        .union(W23Book.objects.using(alias).filter(title="B2"))
        .fetch_mode(FETCH_RAISE)
    )
    u_books = list(u_qs)
    assert len(u_books) == 2
    assert all(b._state.fetch_mode is FETCH_RAISE for b in u_books)
    with pytest.raises(FieldFetchBlocked):
        _ = u_books[0].author

    # 1g. Django 6.1 values() / values_list() .in_bulk()
    pks = [b.pk for b in books_sr_raise]
    out["vals_in_bulk"] = W23Book.objects.using(alias).values("title", "pages").in_bulk(pks)
    out["vl_in_bulk"] = W23Book.objects.using(alias).values_list("title", "pages").in_bulk(pks)
    out["flat_in_bulk"] = W23Book.objects.using(alias).values_list("title", flat=True).in_bulk(pks)
    out["named_in_bulk"] = {
        k: (v.pk, v.title)
        for k, v in W23Book.objects.using(alias).values_list("title", named=True).in_bulk(pks).items()
    }

    # 1h. create() propagates fetch_mode
    created = W23Book.objects.using(alias).fetch_mode(FETCH_RAISE).create(
        title="B_TMP", summary="tmp", pages=50, author_id=b_first.author_id
    )
    assert created._state.fetch_mode is FETCH_RAISE
    with pytest.raises(FieldFetchBlocked):
        _ = created.author
    created.delete()

    return out


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_fetch_mode_parity_sqlite(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    _seed_library(stock_alias)
    expected = _run_fetch_mode_scenario(stock_alias, check_query_counts=True)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_fetch_mode_scenario(target_alias, check_query_counts=True)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        non_named_fb = {
            k: v for k, v in wire_snap.fallback_reasons.items() if k != "unsupported_iterable"
        }
        assert not non_named_fb, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_fetch_mode_parity_postgres(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    _seed_library(stock_alias)
    expected = _run_fetch_mode_scenario(stock_alias, check_query_counts=True)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_fetch_mode_scenario(target_alias, check_query_counts=True)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        non_named_fb = {
            k: v for k, v in wire_snap.fallback_reasons.items() if k != "unsupported_iterable"
        }
        assert not non_named_fb, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
def test_fetch_mode_parity_async_postgres(pg_aliases):
    stock_alias, _ = pg_aliases
    _seed_library(stock_alias)

    async def _run_async():
        books_peers = await stochelo.alist(
            W23Book.objects.using(stock_alias)
            .fetch_mode(FETCH_PEERS)
            .defer("summary")
            .order_by("title")
        )
        assert len(books_peers) == 4
        assert all(b._state.fetch_mode is FETCH_PEERS for b in books_peers)
        assert len(books_peers[0]._state.peers) == 4

        books_sr = await stochelo.alist(
            W23Book.objects.using(stock_alias)
            .fetch_mode(FETCH_PEERS)
            .select_related("author")
            .order_by("title")
        )
        assert all(b.author._state.fetch_mode is FETCH_PEERS for b in books_sr)
        assert len(books_sr[0].author._state.peers) == 4

        stream = (
            W23Book.objects.using(stock_alias)
            .fetch_mode(FETCH_PEERS)
            .select_related("author")
            .defer("summary", "author__bio")
            .order_by("title")
            .aiterator(chunk_size=2)
        )
        try:
            first = await anext(stream)
            fields = await sync_to_async(lambda: (first.summary, first.author.bio))()
            assert fields == ("Sum1", "Bio of Alice")
            second = await anext(stream)
            assert (second.summary, second.author.bio) == ("Sum2", "Bio of Bob")
            third = await anext(stream)
            assert "summary" in third.get_deferred_fields()
            assert "bio" in third.author.get_deferred_fields()
            assert len(first._state.peers) == len(third.author._state.peers) == 4
        finally:
            await stream.aclose()

        books_raise = await stochelo.alist(
            W23Book.objects.using(stock_alias)
            .fetch_mode(FETCH_RAISE)
            .prefetch_related("author")
            .order_by("title")
        )
        assert all(b._state.fetch_mode is FETCH_RAISE for b in books_raise)
        assert [b.author.name for b in books_raise] == ["Alice", "Bob", "Carol", "Alice"]
        with pytest.raises(FieldFetchBlocked):
            _ = books_raise[0].author.publisher

        one_raise = await W23Book.objects.using(stock_alias).fetch_mode(FETCH_RAISE).aget(
            title="B1"
        )
        assert one_raise._state.fetch_mode is FETCH_RAISE
        with pytest.raises(FieldFetchBlocked):
            _ = one_raise.author

        created = await W23Book.objects.using(stock_alias).fetch_mode(FETCH_RAISE).acreate(
            title="ASYNC_TMP", summary="s", pages=10, author_id=one_raise.author_id
        )
        assert created._state.fetch_mode is FETCH_RAISE
        with pytest.raises(FieldFetchBlocked):
            _ = created.author
        await W23Book.objects.using(stock_alias).filter(pk=created.pk).adelete()

        vl_bulk = await W23Book.objects.using(stock_alias).values_list("title", flat=True).ain_bulk(
            [b.pk for b in books_peers]
        )
        assert vl_bulk == {b.pk: b.title for b in books_peers}
        return books_peers

    stochelo.reset_telemetry()
    stochelo.reset_async_wire_telemetry()
    with stochelo.patch_django(), stochelo.direct_driver():
        books_peers = async_to_sync(_run_async)()
        # Verify FETCH_PEERS batching on async-hydrated objects!
        q_cnt, summaries = _count_queries(stock_alias, lambda: [b.summary for b in books_peers])
        assert q_cnt == 1, f"expected 1 peer-fetch query after async alist(), got {q_cnt}"
        assert summaries == ["Sum1", "Sum2", "Sum3", "Sum4"]
        snap = stochelo.get_telemetry()
        async_snap = stochelo.get_async_wire_telemetry()

    assert snap.fallback_executions == 0, snap.fallback_reasons
    assert async_snap.async_wire_executions > 0
    assert async_snap.async_wire_fallbacks == 0, async_snap.fallback_reasons


# ---------------------------------------------------------------------------
# 2. Database-level on_delete (DB_CASCADE, DB_SET_NULL, DB_SET_DEFAULT)
# ---------------------------------------------------------------------------


def _run_db_on_delete_scenario(alias: str) -> dict:
    conn = connections[alias]
    if conn.vendor == "sqlite":
        with conn.cursor() as cur:
            cur.execute("PRAGMA foreign_keys = ON")

    W23DbCascadeChild.objects.using(alias).all().delete()
    W23DbSetNullChild.objects.using(alias).all().delete()
    W23DbSetDefaultChild.objects.using(alias).all().delete()
    W23DbParent.objects.using(alias).all().delete()
    W23MixedPyChild.objects.using(alias).all().delete()
    W23MixedDbChild.objects.using(alias).all().delete()
    W23MixedParent.objects.using(alias).all().delete()

    signals_fired: list[tuple[str, str]] = []

    def _on_pre(sender, instance, **kwargs):
        signals_fired.append(("pre", sender.__name__))

    def _on_post(sender, instance, **kwargs):
        signals_fired.append(("post", sender.__name__))

    watched = (
        W23DbCascadeChild,
        W23DbSetNullChild,
        W23DbSetDefaultChild,
        W23MixedPyChild,
        W23MixedDbChild,
    )
    for m in watched:
        pre_delete.connect(_on_pre, sender=m)
        post_delete.connect(_on_post, sender=m)

    try:
        # 2a. Model.delete() with DB_CASCADE, DB_SET_NULL, DB_SET_DEFAULT
        p_def = W23DbParent.objects.using(alias).create(id=1, name="DefaultParent")
        p2 = W23DbParent.objects.using(alias).create(id=2, name="VictimModel")
        W23DbCascadeChild.objects.using(alias).create(name="c1", parent=p2)
        W23DbCascadeChild.objects.using(alias).create(name="c2", parent=p2)
        sn1 = W23DbSetNullChild.objects.using(alias).create(name="sn1", parent=p2)
        sd1 = W23DbSetDefaultChild.objects.using(alias).create(name="sd1", parent=p2)

        model_del_res = p2.delete(using=alias)
        sn1_after = W23DbSetNullChild.objects.using(alias).get(pk=sn1.pk).parent_id
        sd1_after = W23DbSetDefaultChild.objects.using(alias).get(pk=sd1.pk).parent_id
        casc_rem_1 = W23DbCascadeChild.objects.using(alias).count()

        # 2b. QuerySet.delete() with DB_CASCADE, DB_SET_NULL, DB_SET_DEFAULT
        p3 = W23DbParent.objects.using(alias).create(id=3, name="VictimQS1")
        p4 = W23DbParent.objects.using(alias).create(id=4, name="VictimQS2")
        W23DbCascadeChild.objects.using(alias).create(name="c3", parent=p3)
        W23DbCascadeChild.objects.using(alias).create(name="c4", parent=p4)
        sn2 = W23DbSetNullChild.objects.using(alias).create(name="sn2", parent=p3)
        sd2 = W23DbSetDefaultChild.objects.using(alias).create(name="sd2", parent=p4)

        qs_del_res = W23DbParent.objects.using(alias).filter(id__in=[3, 4]).delete()
        sn2_after = W23DbSetNullChild.objects.using(alias).get(pk=sn2.pk).parent_id
        sd2_after = W23DbSetDefaultChild.objects.using(alias).get(pk=sd2.pk).parent_id
        casc_rem_2 = W23DbCascadeChild.objects.using(alias).count()

        # 2c. Mixed Python CASCADE + DB_CASCADE on the same parent
        mp = W23MixedParent.objects.using(alias).create(name="Mixed")
        W23MixedPyChild.objects.using(alias).create(name="py1", parent=mp)
        W23MixedDbChild.objects.using(alias).create(name="db1", parent=mp)
        mixed_del_res = W23MixedParent.objects.using(alias).filter(pk=mp.pk).delete()
        mixed_py_rem = W23MixedPyChild.objects.using(alias).count()
        mixed_db_rem = W23MixedDbChild.objects.using(alias).count()

        assert p_def.pk == 1
        return {
            "model_del_res": model_del_res,
            "sn1_after": sn1_after,
            "sd1_after": sd1_after,
            "casc_rem_1": casc_rem_1,
            "qs_del_res": qs_del_res,
            "sn2_after": sn2_after,
            "sd2_after": sd2_after,
            "casc_rem_2": casc_rem_2,
            "mixed_del_res": mixed_del_res,
            "mixed_py_rem": mixed_py_rem,
            "mixed_db_rem": mixed_db_rem,
            "signals_fired": list(signals_fired),
        }
    finally:
        for m in watched:
            pre_delete.disconnect(_on_pre, sender=m)
            post_delete.disconnect(_on_post, sender=m)


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_db_on_delete_parity_sqlite(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_db_on_delete_scenario(stock_alias)
    assert expected["casc_rem_1"] == 0
    assert expected["sn1_after"] is None
    assert expected["sd1_after"] == 1
    assert expected["casc_rem_2"] == 0
    assert expected["sn2_after"] is None
    assert expected["sd2_after"] == 1
    assert expected["mixed_py_rem"] == 0
    assert expected["mixed_db_rem"] == 0
    # Only Python CASCADE child fires pre/post delete signals; DB_* children do not.
    assert expected["signals_fired"] == [("pre", "W23MixedPyChild"), ("post", "W23MixedPyChild")]

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    stochelo.reset_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_db_on_delete_scenario(target_alias)
        snap = stochelo.get_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_db_on_delete_parity_postgres(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    expected = _run_db_on_delete_scenario(stock_alias)
    assert expected["casc_rem_1"] == 0
    assert expected["sn1_after"] is None
    assert expected["sd1_after"] == 1
    assert expected["mixed_db_rem"] == 0
    assert expected["signals_fired"] == [("pre", "W23MixedPyChild"), ("post", "W23MixedPyChild")]

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_db_on_delete_scenario(target_alias)
        snap = stochelo.get_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons


# ---------------------------------------------------------------------------
# 3. JSONNull() vs None Parity (SQLite + Live PG 18 + Direct Wire)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lookup", ["range", "contains", "column", "value"])
def test_async_json_filters_use_the_current_transaction(pg_aliases, lookup):
    stock, unified = pg_aliases
    rows = W23JsonRow.objects.using(stock)
    rows.all().delete()
    other = rows.create(label="other", data={"score": 9, "expected": 2, "tags": []})

    async def verify():
        docs = W23JsonRow.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            target = await docs.acreate(
                label="new", data={"score": 3, "expected": 3, "tags": ["a"]}
            )
            if lookup == "range":
                selected = docs.filter(data__score__range=(1, 5))
            elif lookup == "contains":
                selected = docs.alias(tags=F("data__tags")).filter(tags__contains=["a"])
            elif lookup == "column":
                selected = docs.filter(data__score=F("data__expected"))
            else:
                selected = docs.filter(data__score=Value(3, output_field=models.JSONField()))
            assert [row.pk async for row in selected] == [target.pk]
            assert await selected.aupdate(label="changed") == 1
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    assert (await selected.adelete())[0] == 1
                    assert not await selected.aexists()
                    raise RuntimeError("undo")
            assert (await selected.aget()).label == "changed"
            return target.pk

    with stochelo.patch_django(), stochelo.direct_driver():
        pk = asyncio.run(verify())
    assert dict(rows.values_list("pk", "label")) == {other.pk: "other", pk: "changed"}


def test_async_json_upsert_lookup_sees_pending_rows(pg_aliases):
    stock, unified = pg_aliases
    rows = W23JsonRow.objects.using(stock)
    rows.all().delete()

    async def verify():
        docs = W23JsonRow.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            target, created = await docs.aget_or_create(
                data__score__range=(1, 5), defaults={"label": "new", "data": {"score": 3}}
            )
            assert created
            updated, created = await docs.aupdate_or_create(
                data__score__range=(1, 5), defaults={"label": "changed"}
            )
            assert not created
            assert updated.pk == target.pk
            return target.pk

    with stochelo.patch_django(), stochelo.direct_driver():
        pk = asyncio.run(verify())
    assert list(rows.values_list("pk", "label")) == [(pk, "changed")]


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_json_membership_distinguishes_whole_documents_and_keys(request, aliases):
    stock, unified = request.getfixturevalue(aliases)
    rows = W23JsonRow.objects.using(stock)
    rows.all().delete()
    values = [[], {}, {"a": 1}, [1, 2], {"in": [1]}, True, 1, {"a": True}, None]
    rows.bulk_create([W23JsonRow(label=str(i), data=value) for i, value in enumerate(values)])
    if connections[stock].vendor == "sqlite":
        rows.create(label="compact", data=models.expressions.RawSQL("%s", ['{"a":1}']))

    def matches(alias):
        qs = W23JsonRow.objects.using(alias).order_by("label")
        lookups = (
            {"data__in": [[], {}, {"a": 1}, [1, 2]]},
            {"data__in": [True, 1]},
            {"data__in": [None, 1]},
            {"data__in": []},
            {"data__a__in": [1, True]},
            {"data__a__in": [None, 1]},
            {"data__in__exact": [1]},
        )
        return [
            list(method(**lookup).values_list("label", flat=True))
            for lookup in lookups
            for method in (qs.filter, qs.exclude)
        ]

    expected = matches(stock)
    assert expected[0][:4] == ["0", "1", "2", "3"]
    for alias in (stock, unified):
        with stochelo.patch_django():
            assert matches(alias) == expected
            with stochelo.direct_driver():
                assert matches(alias) == expected


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("database", ["sqlite_aliases", "pg_aliases"])
def test_django61_query_deprecations(request, database, monkeypatch):
    from django.utils import deprecation

    stock, unified = request.getfixturevalue(database)

    def scenario(alias):
        books = W23Book.objects.using(alias)
        rows = W23JsonRow.objects.using(alias)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", deprecation.RemovedInDjango70Warning)

            def emitted():
                result = [str(w.message) for w in caught if w.category is deprecation.RemovedInDjango70Warning]
                caught.clear()
                return result

            related = books.select_related()
            related_warning = emitted()
            flat = books.values_list(flat=True)
            flat_warning = emitted()
            list(related)
            list(flat)
            books.select_related("author").values_list("pk", flat=True)
            list(rows.filter(data=JSONNull()))
            list(rows.filter(data__isnull=True))
            list(rows.filter(data__key=None))
            query = rows.filter(data=None)
            assert not emitted()
            list(query)
            json_warning = emitted()
            list(query)
            assert not emitted()
            return related_warning, flat_warning, json_warning

    expected = scenario(stock)
    assert [len(group) for group in expected] == [1, 1, 1]
    monkeypatch.delattr(deprecation, "RemovedInDjango2028Warning", raising=False)
    with stochelo.patch_django():
        assert scenario(stock) == expected
        with stochelo.direct_driver():
            assert scenario(stock) == expected
            assert scenario(unified) == expected


def _run_json_null_scenario(alias: str) -> dict:
    W23JsonRow.objects.using(alias).all().delete()
    W23JsonNullDbDefaultRow.objects.using(alias).all().delete()

    # create(): JSONNull() vs None
    r_jnull = W23JsonRow.objects.using(alias).create(label="create_jnull", data=JSONNull())
    r_sqlnull = W23JsonRow.objects.using(alias).create(label="create_sqlnull", data=None)
    r_nested = W23JsonRow.objects.using(alias).create(
        label="nested", data={"k": None, "other": 1}
    )

    # save() insert + save() update
    r_save_ins = W23JsonRow(label="save_ins", data=JSONNull())
    r_save_ins.save(using=alias)
    r_save_upd = W23JsonRow.objects.using(alias).create(label="save_upd", data={"x": 1})
    r_save_upd.data = JSONNull()
    r_save_upd.save(using=alias)

    # update() with JSONNull() vs None
    r_upd_jn = W23JsonRow.objects.using(alias).create(label="upd_jnull", data={"a": 1})
    W23JsonRow.objects.using(alias).filter(pk=r_upd_jn.pk).update(data=JSONNull())
    r_upd_sql = W23JsonRow.objects.using(alias).create(label="upd_sqlnull", data={"a": 2})
    W23JsonRow.objects.using(alias).filter(pk=r_upd_sql.pk).update(data=None)

    # bulk_create() + bulk_update()
    bc_rows = W23JsonRow.objects.using(alias).bulk_create(
        [
            W23JsonRow(label="bc_jnull", data=JSONNull()),
            W23JsonRow(label="bc_sqlnull", data=None),
            W23JsonRow(label="bu_target", data={"before": True}),
        ]
    )
    bu_row = bc_rows[2]
    bu_row.data = JSONNull()
    W23JsonRow.objects.using(alias).bulk_update([bu_row], ["data"])

    # db_default=JSONNull() via create() and bulk_create()
    dbdef_1 = W23JsonNullDbDefaultRow.objects.using(alias).create(label="d1")
    W23JsonNullDbDefaultRow.objects.using(alias).bulk_create(
        [W23JsonNullDbDefaultRow(label="d2"), W23JsonNullDbDefaultRow(label="d3")]
    )

    # Filters: JSONNull(), None, isnull=True, nested path
    f_jnull = sorted(
        W23JsonRow.objects.using(alias).filter(data=JSONNull()).values_list("label", flat=True)
    )
    f_none = sorted(
        W23JsonRow.objects.using(alias).filter(data=None).values_list("label", flat=True)
    )
    f_isnull_t = sorted(
        W23JsonRow.objects.using(alias).filter(data__isnull=True).values_list("label", flat=True)
    )
    f_nested_k = sorted(
        W23JsonRow.objects.using(alias).filter(data__k=JSONNull()).values_list("label", flat=True)
    )
    f_dbdef_jnull = sorted(
        W23JsonNullDbDefaultRow.objects.using(alias)
        .filter(data=JSONNull())
        .values_list("label", flat=True)
    )
    f_dbdef_isnull = sorted(
        W23JsonNullDbDefaultRow.objects.using(alias)
        .filter(data__isnull=True)
        .values_list("label", flat=True)
    )

    # Annotate with JSONNull()
    ann_vals = list(
        W23JsonRow.objects.using(alias)
        .filter(label="nested")
        .annotate(jn=JSONNull())
        .values_list("label", "jn")
    )

    # PG-only JSON contains/contained_by with JSONNull()
    extra_pg: dict = {}
    if connections[alias].vendor == "postgresql":
        extra_pg["contains_jn"] = sorted(
            W23JsonRow.objects.using(alias)
            .filter(data__contains=JSONNull())
            .values_list("label", flat=True)
        )
        extra_pg["contained_by_jn"] = sorted(
            W23JsonRow.objects.using(alias)
            .filter(data__contained_by=JSONNull())
            .values_list("label", flat=True)
        )

    return {
        "create_jnull_attr": r_jnull.data,
        "create_sqlnull_attr": r_sqlnull.data,
        "save_ins_attr": r_save_ins.data,
        "save_upd_attr": r_save_upd.data,
        "dbdef_1_attr": dbdef_1.data,
        "f_jnull": f_jnull,
        "f_none": f_none,
        "f_isnull_t": f_isnull_t,
        "f_nested_k": f_nested_k,
        "f_dbdef_jnull": f_dbdef_jnull,
        "f_dbdef_isnull": f_dbdef_isnull,
        "ann_vals": ann_vals,
        "extra_pg": extra_pg,
    }


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_json_null_parity_sqlite(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_json_null_scenario(stock_alias)
    assert expected["create_jnull_attr"] is None
    assert expected["save_ins_attr"] is None
    assert expected["save_upd_attr"] is None
    assert expected["f_jnull"] == [
        "bc_jnull",
        "bu_target",
        "create_jnull",
        "save_ins",
        "save_upd",
        "upd_jnull",
    ]
    assert expected["f_isnull_t"] == ["bc_sqlnull", "create_sqlnull", "upd_sqlnull"]
    assert expected["f_dbdef_jnull"] == ["d1", "d2", "d3"]
    assert expected["f_dbdef_isnull"] == []

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_json_null_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_json_null_parity_postgres(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    expected = _run_json_null_scenario(stock_alias)
    assert expected["f_jnull"] == [
        "bc_jnull",
        "bu_target",
        "create_jnull",
        "save_ins",
        "save_upd",
        "upd_jnull",
    ]
    assert expected["f_isnull_t"] == ["bc_sqlnull", "create_sqlnull", "upd_sqlnull"]
    assert expected["f_dbdef_jnull"] == ["d1", "d2", "d3"]

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_json_null_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


# ---------------------------------------------------------------------------
# 4. UUID4() & UUID7(shift=None) Parity (SQLite + Direct Wire + Live PG 18)
# ---------------------------------------------------------------------------


def _run_uuid_scenario(alias: str) -> None:
    W23UuidRow.objects.using(alias).all().delete()

    W23UuidRow.objects.using(alias).bulk_create(
        [W23UuidRow(label="u1"), W23UuidRow(label="u2"), W23UuidRow(label="u3")]
    )

    conn = connections[alias]
    if conn.vendor == "sqlite" and not conn.features.supports_uuid7_function:
        rows = W23UuidRow.objects.using(alias).annotate(gen4=UUID4())
        assert len({row.gen4 for row in rows}) == 3
        assert all(isinstance(row.gen4, uuid.UUID) and row.gen4.version == 4 for row in rows)
        with pytest.raises(NotSupportedError, match="UUID7 on SQLite requires Python"):
            list(W23UuidRow.objects.using(alias).annotate(gen7=UUID7()))
        return

    W23UuidDbDefaultRow.objects.using(alias).all().delete()

    # annotate UUID4() and UUID7()
    ann_rows = list(
        W23UuidRow.objects.using(alias)
        .annotate(gen4=UUID4(), gen7=UUID7())
        .order_by("label")
    )
    assert len(ann_rows) == 3
    u4_set = set()
    u7_set = set()
    for row in ann_rows:
        assert isinstance(row.gen4, uuid.UUID) and row.gen4.version == 4
        assert isinstance(row.gen7, uuid.UUID) and row.gen7.version == 7
        u4_set.add(row.gen4)
        u7_set.add(row.gen7)
    assert len(u4_set) == 3
    assert len(u7_set) == 3

    # values_list with UUID4() / UUID7()
    vl_rows = list(
        W23UuidRow.objects.using(alias)
        .annotate(gen4=UUID4(), gen7=UUID7())
        .values_list("gen4", "gen7")
    )
    assert all(isinstance(a, uuid.UUID) and a.version == 4 for a, _ in vl_rows)
    assert all(isinstance(b, uuid.UUID) and b.version == 7 for _, b in vl_rows)

    # update() with UUID4() and UUID7()
    W23UuidRow.objects.using(alias).filter(label="u1").update(uid=UUID4())
    W23UuidRow.objects.using(alias).filter(label="u2").update(uid=UUID7())
    r1 = W23UuidRow.objects.using(alias).get(label="u1")
    r2 = W23UuidRow.objects.using(alias).get(label="u2")
    assert isinstance(r1.uid, uuid.UUID) and r1.uid.version == 4
    assert isinstance(r2.uid, uuid.UUID) and r2.uid.version == 7

    # db_default=UUID4() (PK) and db_default=UUID7() (non-PK) via create() & bulk_create()
    d1 = W23UuidDbDefaultRow.objects.using(alias).create(label="d1")
    assert isinstance(d1.id, uuid.UUID) and d1.id.version == 4
    assert isinstance(d1.event_id, uuid.UUID) and d1.event_id.version == 7
    d_bulk = W23UuidDbDefaultRow.objects.using(alias).bulk_create(
        [W23UuidDbDefaultRow(label="d2"), W23UuidDbDefaultRow(label="d3")]
    )
    for row in d_bulk:
        assert isinstance(row.id, uuid.UUID) and row.id.version == 4
        assert isinstance(row.event_id, uuid.UUID) and row.event_id.version == 7

    # UUID7(shift=timedelta(...))
    if connections[alias].vendor == "postgresql":
        shifted = list(
            W23UuidRow.objects.using(alias)
            .filter(label="u1")
            .annotate(
                base=UUID7(),
                fwd=UUID7(shift=datetime.timedelta(seconds=5)),
            )
            .values_list("base", "fwd")
        )
        base_u, fwd_u = shifted[0]
        assert isinstance(base_u, uuid.UUID) and base_u.version == 7
        assert isinstance(fwd_u, uuid.UUID) and fwd_u.version == 7
        # Extract 48-bit Unix millisecond timestamp from UUIDv7 top bits.
        base_ms = base_u.int >> 80
        fwd_ms = fwd_u.int >> 80
        assert fwd_ms - base_ms >= 4500, f"expected ~5000ms shift, got {fwd_ms - base_ms}ms"
    else:
        with pytest.raises(NotSupportedError):
            list(
                W23UuidRow.objects.using(alias)
                .annotate(fwd=UUID7(shift=datetime.timedelta(seconds=5)))
            )


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
def test_uuid7_filter_short_circuit_order(pg_aliases, monkeypatch):
    alias, _ = pg_aliases
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        rows.create(label="before")
        unsupported = Q(uid__in=rows.values_list(UUID7(), flat=True))
        empty = Q(pk__in=[])
        assert rows.none().filter(unsupported).delete() == (0, {})
        assert rows.filter(empty & unsupported).update(label="wrong") == 0
        assert rows.filter(~empty | unsupported).update(label="after") == 1
        with pytest.raises(NotSupportedError, match="UUID7"):
            rows.filter(unsupported & empty).count()
        with pytest.raises(NotSupportedError, match="UUID7"):
            rows.filter(unsupported | ~empty).exists()
        with pytest.raises(NotSupportedError, match="UUID7"):
            rows.filter(models.Exists(rows.none())).filter(unsupported).count()
    assert rows.get().label == "after"


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
def test_legacy_uuid4_in_nested_combined_filter(pg_aliases, monkeypatch):
    alias, _ = pg_aliases
    conn = connections[alias]
    monkeypatch.setattr(conn.features, "is_postgresql_18", False)
    monkeypatch.setattr(conn, "pg_version", 150000)
    statements = []

    def capture(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), conn.execute_wrapper(capture):
        rows = W23UuidRow.objects.using(alias)
        branch = rows.order_by().values_list(UUID4(), flat=True)
        pair = branch.union(branch, all=True)
        rows.filter(uid__in=pair.union(branch, all=True)).count()
    [statement] = statements
    assert statement.count("GEN_RANDOM_UUID()") == 3
    assert "UUIDV4()" not in statement


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_uuid4_uuid7_parity_sqlite(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    # Verify stock Django 6.1 passes the same scenario first.
    _run_uuid_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        _run_uuid_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
@pytest.mark.parametrize("signals", [False, True])
def test_delete_collection_uuid7_error_keeps_transaction_usable(pg_aliases, monkeypatch, signals):
    alias, _ = pg_aliases
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))
    authors = W23Author.objects.using(alias)
    authors.all().delete()
    commits = []
    deleted = []

    def observe(sender, instance, **kwargs):
        deleted.append(instance.pk)

    if signals:
        pre_delete.connect(observe, sender=W23Author)
    try:
        with stochelo.patch_django(), transaction.atomic(using=alias):
            author = authors.create(name="kept")
            transaction.on_commit(lambda: commits.append("kept"), using=alias)
            names = authors.values_list(models.functions.Cast(UUID7(), models.CharField()), flat=True)
            with pytest.raises(NotSupportedError, match="UUID7"):
                authors.filter(name__in=names).delete()
            assert authors.filter(pk=author.pk).exists()
    finally:
        if signals:
            pre_delete.disconnect(observe, sender=W23Author)
    assert authors.get().pk == author.pk
    assert commits == ["kept"]
    assert deleted == []


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
@pytest.mark.parametrize("use_async", [False, True])
def test_uuid7_count_exists_validate_retained_expressions(pg_aliases, monkeypatch, use_async):
    alias, _ = pg_aliases
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    rows.create(label="before")
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))

    async def verify():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(label="pending")
            assert await rows.values_list(UUID7(), flat=True).acount() == 2
            assert await rows.order_by(UUID7()).aexists()
            with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
                await rows.annotate(v=UUID7())[:1].acount()
            assert await rows.acount() == 2

    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(verify())
        else:
            assert rows.values_list(UUID7(), flat=True).count() == 1
            assert rows.order_by(UUID7()).exists()
            with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
                rows.annotate(v=UUID7())[:1].count()
            assert rows.count() == 1


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_uuid4_uuid7_parity_postgres(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    _run_uuid_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        _run_uuid_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
def test_exists_validates_only_required_uuid_columns(pg_aliases, monkeypatch):
    alias, _ = pg_aliases
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "is_postgresql_18", property(lambda self: False))
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    rows.create(label="first")
    rows.create(label="second")

    async def verify():
        async with stochelo.aatomic(using=alias):
            column = rows.order_by().values_list(UUID7(), flat=True)
            repeated = column.union(column, all=True).union(column, all=True)
            assert await repeated[5:].aexists()
            assert not await repeated[6:].aexists()
            assert await rows.filter(models.Exists(column[1:])).aexists()
            with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
                await column.union(column)[1:].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        column = rows.order_by().values_list(UUID7(), flat=True)
        checks = rows.annotate(found=models.Exists(column[1:])).values_list("found", flat=True)
        assert list(checks) == [True, True]
        assert not rows.filter(models.Exists(column[2:])).exists()
        with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
            rows.filter(uid__in=column).exists()
        with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
            column.union(column)[1:].exists()
        asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
def test_combined_uuid_functions_legacy_postgres(pg_aliases, monkeypatch):
    alias, _ = pg_aliases
    conn = connections[alias]
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    rows.create(label="before")
    monkeypatch.setattr(type(conn.features), "is_postgresql_18", property(lambda self: False))
    monkeypatch.setattr(type(conn.features), "supports_uuid7_function", property(lambda self: False))

    def combine(expr):
        branch = rows.order_by().values_list(expr, flat=True)
        return branch.union(branch, all=True)

    async def verify():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(label="pending")
            assert await combine(UUID4()).acount() == 4
            with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
                await stochelo.alist(combine(UUID7()))
            assert await combine(UUID7()).aexists()
            assert await rows.acount() == 2

    with stochelo.patch_django(), stochelo.direct_driver():
        values = list(combine(UUID4()))
        assert [v.version for v in values] == [4, 4]
        with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
            combine(UUID7()).count()
        assert combine(UUID7()).exists()
        asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
def test_aggregate_uuid_functions_legacy_postgres(pg_aliases, monkeypatch):
    alias, _ = pg_aliases
    conn = connections[alias]
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    rows.create(label="before")
    monkeypatch.setattr(type(conn.features), "is_postgresql_18", property(lambda self: False))
    monkeypatch.setattr(type(conn.features), "supports_uuid7_function", property(lambda self: False))
    statements = []

    def capture(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    async def verify():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(label="pending")
            result = await rows.order_by(UUID7()).aaggregate(n=Count("*"))
            assert result == {"n": 2}
            with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
                await rows.filter(uid__in=rows.values_list(UUID7())).aaggregate(n=Count("*"))
            assert await rows.acount() == 2

    with stochelo.patch_django():
        with conn.execute_wrapper(capture):
            rows.filter(uid__in=rows.values_list(UUID4())).aggregate(n=Count("*"))
        [statement] = statements
        assert "GEN_RANDOM_UUID()" in statement
        with pytest.raises(NotSupportedError, match="UUID7 requires PostgreSQL"):
            rows.filter(uid__in=rows.values_list(UUID7())).aggregate(n=Count("*"))
        assert rows.values_list(UUID7()).aggregate(n=Count("*")) == {"n": 1}
        with stochelo.direct_driver():
            asyncio.run(verify())


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
@pytest.mark.parametrize("position", ["first", "last", "lag", "lead", "default", "aggregate", "partition", "order"])
def test_window_uuid_legacy_postgres(pg_aliases, monkeypatch, position):
    from django.db.models.functions import FirstValue, Lag, LastValue, Lead, RowNumber

    alias, _ = pg_aliases
    W23UuidRow.objects.using(alias).all().delete()
    W23UuidRow.objects.using(alias).create(label="window")
    conn = connections[alias]
    monkeypatch.setattr(conn.features, "is_postgresql_18", False, raising=False)
    monkeypatch.setattr(conn.features, "supports_uuid7_function", False)
    monkeypatch.setattr(conn, "pg_version", 150000)
    statements = []

    def observe(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    def read(expr):
        window = {
            "first": models.Window(FirstValue(expr)),
            "last": models.Window(LastValue(expr)),
            "lag": models.Window(Lag(expr), order_by="id"),
            "lead": models.Window(Lead(expr), order_by="id"),
            "default": models.Window(Lag("uid", default=expr), order_by="id"),
            "aggregate": models.Window(Count(expr)),
            "partition": models.Window(RowNumber(), partition_by=expr),
            "order": models.Window(RowNumber(), order_by=expr),
        }[position]
        return list(W23UuidRow.objects.using(alias).annotate(result=window).values_list("result", flat=True))

    with stochelo.patch_django(), conn.execute_wrapper(observe):
        [value] = read(UUID4())
        if position in ("first", "last", "default"):
            assert value.version == 4
        elif position in ("lag", "lead"):
            assert value is None
        else:
            assert value == 1
        with pytest.raises(NotSupportedError, match="UUID7"):
            read(UUID7())
    [statement] = statements
    assert "GEN_RANDOM_UUID()" in statement


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
@pytest.mark.parametrize("use_async", [False, True])
def test_delete_function_error_rolls_back_savepoint(pg_aliases, monkeypatch, use_async):
    alias, _ = pg_aliases
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    commits = []

    def target():
        transaction.on_commit(lambda: commits.append("lost"), using=alias)
        return rows.filter(uid__in=rows.values_list(UUID7(), flat=True))

    async def verify():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(label="kept")
            transaction.on_commit(lambda: commits.append("kept"), using=alias)
            async with stochelo.aatomic(using=alias):
                await rows.acreate(label="lost")
                with pytest.raises(NotSupportedError, match="UUID7"):
                    await target().adelete()
                with pytest.raises(transaction.TransactionManagementError):
                    await rows.acount()
            assert await rows.filter(label="lost").order_by(UUID7()).adelete() == (0, {})

    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(verify())
        else:
            with transaction.atomic(using=alias):
                rows.create(label="kept")
                transaction.on_commit(lambda: commits.append("kept"), using=alias)
                with transaction.atomic(using=alias):
                    rows.create(label="lost")
                    with pytest.raises(NotSupportedError, match="UUID7"):
                        target().delete()
                    with pytest.raises(transaction.TransactionManagementError):
                        rows.count()
                assert rows.filter(label="lost").order_by(UUID7()).delete() == (0, {})
    assert commits == ["kept"]
    assert rows.get().label == "kept"


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1 UUID expressions required")
@pytest.mark.parametrize("projection", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
def test_update_ignores_discarded_uuid7(pg_aliases, monkeypatch, projection, use_async):
    alias, _ = pg_aliases
    features = type(connections[alias].features)
    monkeypatch.setattr(features, "supports_uuid7_function", property(lambda self: False))
    rows = W23UuidRow.objects.using(alias)
    rows.all().delete()
    commits = []

    def target():
        transaction.on_commit(lambda: commits.append("saved"), using=alias)
        if projection:
            return rows.values_list(UUID7(), flat=True)
        return rows.order_by(UUID7())

    async def verify():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(label="before")
            assert await target().aupdate(label="after") == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(verify())
        else:
            with transaction.atomic(using=alias):
                rows.create(label="before")
                assert target().update(label="after") == 1
    assert commits == ["saved"]
    assert rows.get().label == "after"


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("stream", [False, True])
def test_uuid4_legacy_pg_rewrite_and_uuid7_guard(pg_aliases, monkeypatch, stream):
    stock_alias, _ = pg_aliases
    W23UuidRow.objects.using(stock_alias).all().delete()
    W23UuidRow.objects.using(stock_alias).create(label="pg17_sim")
    conn = connections[stock_alias]

    # Simulate PostgreSQL < 18 (is_postgresql_18=False, supports_uuid7_function=False).
    monkeypatch.setattr(conn.features, "is_postgresql_18", False, raising=False)
    monkeypatch.setattr(conn.features, "supports_uuid7_function", False, raising=False)
    monkeypatch.setattr(conn, "pg_version", 170000, raising=False)

    captured_sql: list[str] = []

    def _capture(execute, sql, params, many, context):
        captured_sql.append(sql)
        return execute(sql, params, many, context)

    def read(**expressions):
        qs = W23UuidRow.objects.using(stock_alias).annotate(**expressions)
        return list(qs.iterator(chunk_size=1) if stream else qs)

    stochelo.reset_telemetry()
    with stochelo.patch_django():
        with conn.execute_wrapper(_capture):
            rows = read(g4=UUID4())
        assert len(rows) == 1
        assert isinstance(rows[0].g4, uuid.UUID) and rows[0].g4.version == 4
        assert any("GEN_RANDOM_UUID()" in s for s in captured_sql), captured_sql

        with pytest.raises(NotSupportedError):
            read(g7=UUID7())
        snap = stochelo.get_telemetry()

    assert snap.native_executions >= 1
    assert snap.fallback_executions == 0, snap.fallback_reasons


# ---------------------------------------------------------------------------
# 5. BitAnd / BitOr / BitXor Parity (Live PG 18 + SQLite + Feature Guard)
# ---------------------------------------------------------------------------


def _run_bit_agg_scenario(alias: str) -> dict:
    W23BitRow.objects.using(alias).all().delete()
    W23BitRow.objects.using(alias).bulk_create(
        [
            W23BitRow(grp="a", mask=0b1110, active=True),
            W23BitRow(grp="a", mask=0b1011, active=True),
            W23BitRow(grp="a", mask=0b0101, active=False),
            W23BitRow(grp="a", mask=None, active=True),
            W23BitRow(grp="b", mask=0b0011, active=True),
            W23BitRow(grp="b", mask=0b0110, active=True),
            W23BitRow(grp="c", mask=None, active=True),
        ]
    )

    agg_all = W23BitRow.objects.using(alias).aggregate(
        ba=BitAnd("mask"),
        bo=BitOr("mask"),
        bx=BitXor("mask"),
        ba_act=BitAnd("mask", filter=Q(active=True)),
        bo_act=BitOr("mask", filter=Q(active=True)),
        bx_act=BitXor("mask", filter=Q(active=True)),
        ba_empty=BitAnd("mask", filter=Q(grp="missing")),
        ba_empty_def=BitAnd("mask", filter=Q(grp="missing"), default=Value(0)),
        bo_empty_def=BitOr("mask", filter=Q(grp="missing"), default=Value(7)),
        bx_empty_def=BitXor("mask", filter=Q(grp="missing"), default=Value(15)),
    )

    agg_empty_qs = W23BitRow.objects.using(alias).filter(grp="missing").aggregate(
        ba=BitAnd("mask"),
        bo=BitOr("mask", default=Value(3)),
        bx=BitXor("mask", default=Value(5)),
    )

    ann_by_grp = list(
        W23BitRow.objects.using(alias)
        .values("grp")
        .annotate(
            ba=BitAnd("mask"),
            bo=BitOr("mask"),
            bx=BitXor("mask"),
            ba_act=BitAnd("mask", filter=Q(active=True), default=Value(-1)),
            cnt=Count("id"),
        )
        .order_by("grp")
    )

    return {
        "agg_all": agg_all,
        "agg_empty_qs": agg_empty_qs,
        "ann_by_grp": ann_by_grp,
    }


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_bit_aggregates_parity_sqlite(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_bit_agg_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_bit_agg_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_bit_aggregates_parity_postgres(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    expected = _run_bit_agg_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_bit_agg_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
def test_bit_aggregates_async_postgres(pg_aliases):
    stock_alias, _ = pg_aliases
    expected = _run_bit_agg_scenario(stock_alias)

    async def _run_async():
        agg_all = await W23BitRow.objects.using(stock_alias).aaggregate(
            ba=BitAnd("mask"),
            bo=BitOr("mask"),
            bx=BitXor("mask"),
            ba_act=BitAnd("mask", filter=Q(active=True)),
            bo_act=BitOr("mask", filter=Q(active=True)),
            bx_act=BitXor("mask", filter=Q(active=True)),
            ba_empty=BitAnd("mask", filter=Q(grp="missing")),
            ba_empty_def=BitAnd("mask", filter=Q(grp="missing"), default=Value(0)),
            bo_empty_def=BitOr("mask", filter=Q(grp="missing"), default=Value(7)),
            bx_empty_def=BitXor("mask", filter=Q(grp="missing"), default=Value(15)),
        )
        ann_by_grp = await stochelo.alist(
            W23BitRow.objects.using(stock_alias)
            .values("grp")
            .annotate(
                ba=BitAnd("mask"),
                bo=BitOr("mask"),
                bx=BitXor("mask"),
                ba_act=BitAnd("mask", filter=Q(active=True), default=Value(-1)),
                cnt=Count("id"),
            )
            .order_by("grp")
        )
        return agg_all, ann_by_grp

    stochelo.reset_telemetry()
    stochelo.reset_async_wire_telemetry()
    with stochelo.patch_django(), stochelo.direct_driver():
        agg_all, ann_by_grp = async_to_sync(_run_async)()
        snap = stochelo.get_telemetry()
        async_snap = stochelo.get_async_wire_telemetry()

    assert agg_all == expected["agg_all"]
    assert ann_by_grp == expected["ann_by_grp"]
    assert snap.fallback_executions == 0, snap.fallback_reasons
    assert async_snap.async_wire_executions >= 2
    assert async_snap.async_wire_fallbacks == 0, async_snap.fallback_reasons


@pytest.mark.skipif(not IS_DJANGO_61, reason="Django 6.1+ only")
def test_bit_aggregates_unsupported_backend_guards(sqlite_aliases, monkeypatch):
    stock_alias, _ = sqlite_aliases
    conn = connections[stock_alias]

    with stochelo.patch_django():
        monkeypatch.setattr(conn.features, "supports_bit_aggregations", False, raising=False)
        for cls in (BitAnd, BitOr, BitXor):
            with pytest.raises(NotSupportedError):
                W23BitRow.objects.using(stock_alias).aggregate(v=cls("mask"))
            with pytest.raises(NotSupportedError):
                list(W23BitRow.objects.using(stock_alias).values("grp").annotate(v=cls("mask")))

        monkeypatch.setattr(conn.features, "supports_bit_aggregations", True, raising=False)
        monkeypatch.setattr(
            conn.features, "supports_default_in_bit_aggregations", False, raising=False
        )
        for cls in (BitAnd, BitOr, BitXor):
            with pytest.raises(NotSupportedError):
                W23BitRow.objects.using(stock_alias).aggregate(v=cls("mask", default=Value(0)))


@pytest.mark.skipif(not IS_DJANGO_61 or not PG_AVAILABLE, reason="Django 6.1+ and PG 18 required")
def test_async_db_cascade_json_null_and_uuid_postgres(pg_aliases):
    stock_alias, _ = pg_aliases
    W23DbCascadeChild.objects.using(stock_alias).all().delete()
    W23DbSetNullChild.objects.using(stock_alias).all().delete()
    W23DbSetDefaultChild.objects.using(stock_alias).all().delete()
    W23DbParent.objects.using(stock_alias).all().delete()
    W23JsonRow.objects.using(stock_alias).all().delete()
    W23UuidRow.objects.using(stock_alias).all().delete()

    async def _run():
        # DB_CASCADE via adelete()
        p = await W23DbParent.objects.using(stock_alias).acreate(id=10, name="AsyncParent")
        await W23DbCascadeChild.objects.using(stock_alias).acreate(name="ac1", parent=p)
        del_count, del_dict = await W23DbParent.objects.using(stock_alias).filter(id=10).adelete()
        assert del_count == 1
        assert del_dict == {W23DbParent._meta.label: 1}
        assert await W23DbCascadeChild.objects.using(stock_alias).acount() == 0

        # JSONNull() via acreate / aupdate / alist
        jr = await W23JsonRow.objects.using(stock_alias).acreate(label="aj1", data=JSONNull())
        assert jr.data is None
        jr2 = await W23JsonRow.objects.using(stock_alias).acreate(label="aj2", data={"x": 1})
        updated = await W23JsonRow.objects.using(stock_alias).filter(pk=jr2.pk).aupdate(
            data=JSONNull()
        )
        assert updated == 1
        found = await stochelo.alist(
            W23JsonRow.objects.using(stock_alias)
            .filter(data=JSONNull())
            .order_by("label")
            .values_list("label", flat=True)
        )
        assert found == ["aj1", "aj2"]

        # UUID4() & UUID7(shift=...) via acreate / aupdate / alist
        ur = await W23UuidRow.objects.using(stock_alias).acreate(label="au1")
        await W23UuidRow.objects.using(stock_alias).filter(pk=ur.pk).aupdate(uid=UUID4())
        rows = await stochelo.alist(
            W23UuidRow.objects.using(stock_alias)
            .filter(pk=ur.pk)
            .annotate(u4=UUID4(), u7=UUID7(shift=datetime.timedelta(seconds=2)))
        )
        assert len(rows) == 1
        assert isinstance(rows[0].uid, uuid.UUID) and rows[0].uid.version == 4
        assert isinstance(rows[0].u4, uuid.UUID) and rows[0].u4.version == 4
        assert isinstance(rows[0].u7, uuid.UUID) and rows[0].u7.version == 7

    stochelo.reset_telemetry()
    stochelo.reset_async_wire_telemetry()
    with stochelo.patch_django(), stochelo.direct_driver():
        async_to_sync(_run)()
        snap = stochelo.get_telemetry()
        async_snap = stochelo.get_async_wire_telemetry()

    assert snap.fallback_executions == 0, snap.fallback_reasons
    assert async_snap.async_wire_executions > 0
    assert async_snap.async_wire_fallbacks == 0, async_snap.fallback_reasons
