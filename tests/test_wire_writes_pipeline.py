import asyncio
from contextlib import nullcontext
import datetime
from decimal import Decimal
import os
import sqlite3
import sys
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-wire-writes-pipeline-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import DatabaseError, IntegrityError, ProgrammingError, connections, models, transaction
from django.db.models import F, ProtectedError, RestrictedError, Value
from django.db.models.functions import Now
from django.db.models.signals import post_delete, post_init, post_save, pre_delete, pre_init, pre_save
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import psycopg
import pytest

import stochelo
from stochelo.backends.postgresql.base import _RustPgDbapiCursor
from stochelo.backends.sqlite3.base import _SQLITE_CONVERT_QUERY_CACHE, _RustSqliteDbapiCursor


class W11Status(models.TextChoices):
    DRAFT = "draft", "Draft"
    LIVE = "live", "Live"


class W11Level(models.IntegerChoices):
    LOW = 1, "Low"
    HIGH = 2, "High"


class W11GenericNote(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_generic_note"


class W11Publisher(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_publisher"
        ordering = ["id"]


class W11Profile(models.Model):
    publisher = models.OneToOneField(
        W11Publisher, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_profile"


class W11Author(models.Model):
    publisher = models.ForeignKey(
        W11Publisher, on_delete=models.CASCADE, related_name="authors"
    )
    name = models.CharField(max_length=64)
    email = models.CharField(max_length=64, unique=True)
    notes = GenericRelation(W11GenericNote)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_author"
        ordering = ["id"]


def _fallback_publisher_id() -> int:
    pub = W11Publisher.objects.filter(code="fallback").first()
    assert pub is not None
    return pub.pk


class W11Book(models.Model):
    author = models.ForeignKey(
        W11Author, on_delete=models.CASCADE, related_name="books"
    )
    title = models.CharField(max_length=64)
    pages = models.IntegerField(default=100)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_book"
        ordering = ["id"]


class W11Chapter(models.Model):
    book = models.ForeignKey(
        W11Book, on_delete=models.CASCADE, related_name="chapters"
    )
    heading = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_chapter"
        ordering = ["id"]


class W11Review(models.Model):
    book = models.ForeignKey(
        W11Book, null=True, on_delete=models.SET_NULL, related_name="reviews"
    )
    publisher_code = models.ForeignKey(
        W11Publisher,
        to_field="code",
        null=True,
        default="default_pub",
        on_delete=models.SET_DEFAULT,
        related_name="coded_reviews",
    )
    fallback_pub = models.ForeignKey(
        W11Publisher,
        null=True,
        on_delete=models.SET(_fallback_publisher_id),
        related_name="fallback_reviews",
    )
    comment = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_review"
        ordering = ["id"]


class W11ProtectedChild(models.Model):
    publisher = models.ForeignKey(
        W11Publisher, on_delete=models.PROTECT, related_name="protected_children"
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_protected_child"


class W11RestrictedChild(models.Model):
    publisher = models.ForeignKey(
        W11Publisher, on_delete=models.RESTRICT, related_name="restricted_children"
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_restricted_child"


_CALLABLE_COUNTER = [0]


def _next_serial() -> int:
    _CALLABLE_COUNTER[0] += 1
    return _CALLABLE_COUNTER[0]


class W11RichItem(models.Model):
    publisher = models.ForeignKey(
        W11Publisher, null=True, on_delete=models.SET_NULL, related_name="rich_items"
    )
    publisher_by_code = models.ForeignKey(
        W11Publisher,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_rich_items",
    )
    slug = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=W11Status.choices, default=W11Status.DRAFT)
    level = models.IntegerField(choices=W11Level.choices, default=W11Level.LOW)
    uid = models.UUIDField(default=uuid.uuid4)
    serial = models.IntegerField(default=_next_serial)
    tags_json = models.JSONField(default=list)
    meta_json = models.JSONField(default=dict)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("9.95"))
    ratio = models.FloatField(default=1.25)
    active = models.BooleanField(default=True)
    day = models.DateField(default=datetime.date(2025, 6, 15))
    clock = models.TimeField(default=datetime.time(9, 30, 0))
    span = models.DurationField(default=datetime.timedelta(minutes=5))
    raw_blob = models.BinaryField(default=b"abc")
    ip_addr = models.GenericIPAddressField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    const_db = models.IntegerField(db_default=42)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_rich_item"
        ordering = ["id"]


class W11UuidRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_uuid_record"


class W11NowRecord(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    score = models.IntegerField(default=0)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_now_record"
        ordering = ["id"]


class W11Defaults(models.Model):
    code = models.CharField(max_length=32, unique=True)
    count = models.IntegerField(db_default=3)
    amount = models.DecimalField(max_digits=7, decimal_places=2, db_default=Decimal("1.50"))
    details = models.JSONField(db_default={"source": "db"})

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_defaults"


class W11TimedEntry(models.Model):
    code = models.CharField(max_length=32, unique=True)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    opened = models.DateTimeField(default=lambda: timezone.now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_timed_entry"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(modified__gte=F("opened")), name="w11_modified_after_open"
            )
        ]


class W11Temporal(models.Model):
    code = models.CharField(max_length=32, unique=True)
    day = models.DateField(db_default=Now(), null=True)
    clock = models.TimeField(null=True)
    stamp = models.DateTimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_temporal"


def _next_decimal_serial():
    return Decimal(_next_serial())


class W11NumberedItem(models.Model):
    code = models.CharField(max_length=32)
    serial = models.IntegerField(default=_next_serial)
    reference = models.IntegerField(default=_next_decimal_serial)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_numbered_item"


class W11SimpleAccount(models.Model):
    code = models.CharField(max_length=64, unique=True)
    balance = models.IntegerField(default=0)
    note = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_simple_account"
        ordering = ["id"]

    @property
    def opening_entry(self):
        return self.balance, self.note

    @opening_entry.setter
    def opening_entry(self, entry):
        self.balance, self.note = entry


_ALL_MODELS = [
    W11GenericNote,
    W11Publisher,
    W11Profile,
    W11Author,
    W11Book,
    W11Chapter,
    W11Review,
    W11ProtectedChild,
    W11RestrictedChild,
    W11RichItem,
    W11UuidRecord,
    W11NowRecord,
    W11Defaults,
    W11TimedEntry,
    W11Temporal,
    W11SimpleAccount,
    W11NumberedItem,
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
        "TEST": {},
        **cfg,
    }
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        if ContentType._meta.db_table not in existing:
            editor.create_model(ContentType)
        for model in _ALL_MODELS:
            if model._meta.db_table in existing:
                editor.delete_model(model)
        for model in _ALL_MODELS:
            editor.create_model(model)


def _drop_tables(alias: str) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in reversed(_ALL_MODELS):
            if model._meta.db_table in existing:
                editor.delete_model(model)


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", os.environ.get("USER", "postgres")),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=os.environ.get("PGDATABASE", POSTGRES_TEST_DATABASE),
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _ensure_pg_db() -> dict:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", os.environ.get("USER", "postgres"))
    password = os.environ.get("PGPASSWORD", "")
    dbname = os.environ.get("PGDATABASE", POSTGRES_TEST_DATABASE)
    try:
        c = psycopg.connect(
            host=host, port=port, user=user, password=password, dbname=dbname, connect_timeout=2
        )
        c.close()
    except Exception:
        c = psycopg.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname="postgres",
            autocommit=True,
            connect_timeout=2,
        )
        with c.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,))
            if cur.fetchone() is None:
                cur.execute(f'CREATE DATABASE "{dbname}"')
        c.close()
    return {
        "ENGINE": "stochelo.backends.postgresql",
        "NAME": dbname,
        "USER": user,
        "PASSWORD": password,
        "HOST": host,
        "PORT": port,
    }


@pytest.fixture(scope="module")
def sqlite_unified_alias():
    alias = "w11_sqlite_unified"
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp.close()
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": tmp.name})
    _create_tables(alias)
    yield alias
    _drop_tables(alias)
    connections[alias].close()
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


@pytest.fixture(scope="module")
def pg_unified_alias():
    try:
        cfg = _ensure_pg_db()
    except Exception as exc:
        pytest.skip(f"PostgreSQL 18 unavailable: {exc}")
    alias = "w11_pg_unified"
    _register_alias(alias, cfg)
    _create_tables(alias)
    yield alias
    _drop_tables(alias)
    connections[alias].close()


@pytest.fixture(params=["sqlite", "postgresql"])
def unified_alias(request):
    if request.param == "sqlite":
        alias = request.getfixturevalue("sqlite_unified_alias")
    else:
        alias = request.getfixturevalue("pg_unified_alias")
    for model in reversed(_ALL_MODELS):
        model.objects.using(alias).all().delete()
    return alias, request.param


def _cursor_cls_for(vendor: str):
    return _RustSqliteDbapiCursor if vendor == "sqlite" else _RustPgDbapiCursor


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_bulk_upsert_keeps_stored_database_defaults(unified_alias, use_async):
    alias, vendor = unified_alias
    rows = W11RichItem.objects.using(alias)
    rows.create(slug="old", const_db=17)
    rows.create(slug="offered", const_db=21)
    objects = [
        W11RichItem(slug="old", serial=5),
        W11RichItem(pk=-1, slug="offered", serial=6, const_db=55),
        W11RichItem(slug="new", serial=7),
    ]
    options = dict(update_conflicts=True, unique_fields=["slug"], update_fields=["serial"])

    async def upsert():
        if vendor == "postgresql":
            async with stochelo.aatomic(using=alias):
                return await rows.abulk_create(objects, **options)
        return await rows.abulk_create(objects, **options)

    with stochelo.patch_django(), stochelo.direct_driver():
        result = asyncio.run(upsert()) if use_async else rows.bulk_create(objects, **options)
    assert [obj.const_db for obj in result] == [17, 21, 42]
    assert list(rows.order_by("serial").values_list("serial", "const_db")) == [
        (5, 17), (6, 21), (7, 42)
    ]


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_bulk_create_applies_returned_auto_field(unified_alias, use_async):
    alias, _ = unified_alias
    rows = W11SimpleAccount.objects.using(alias)
    objs = [W11SimpleAccount(pk="-23", code="explicit"), W11SimpleAccount(code="auto")]
    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(rows.abulk_create(objs))
        else:
            rows.bulk_create(objs)
    assert objs[0].pk == (-23 if django.VERSION >= (6, 1) else "-23")
    assert objs[1].pk == rows.get(code="auto").pk


def test_bulk_create_returns_mixed_explicit_and_default_values(unified_alias):
    alias, _ = unified_alias
    rows = W11RichItem.objects.using(alias)
    objs = [W11RichItem(slug="default"), W11RichItem(slug="explicit", const_db="13")]
    with stochelo.patch_django(), stochelo.direct_driver():
        result = rows.bulk_create(objs)
    assert [obj.const_db for obj in result] == [42, 13]
    assert list(rows.order_by("pk").values_list("const_db", flat=True)) == [42, 13]


@pytest.mark.parametrize("upsert", [False, True])
@pytest.mark.parametrize("batch_size", [None, 1])
def test_caught_bulk_insert_preserves_transaction_boundaries(unified_alias, upsert, batch_size):
    alias, vendor = unified_alias
    committed = []
    rows = W11SimpleAccount.objects.using(alias)
    options = (
        {"update_conflicts": True, "unique_fields": ["code"], "update_fields": ["balance"]}
        if upsert else {}
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            rows.create(code="marker")
            transaction.on_commit(lambda: committed.append("marker"), using=alias)
            with pytest.raises(IntegrityError):
                rows.bulk_create(
                    [W11SimpleAccount(code="new"), W11SimpleAccount(code="bad", balance=None)],
                    batch_size=batch_size,
                    **options,
                )
            assert transaction.get_rollback(using=alias) is (batch_size == 1)
            if vendor == "sqlite" and batch_size is None:
                rows.create(code="after")
        with transaction.atomic(using=alias):
            transaction.on_commit(lambda: committed.append("next"), using=alias)
    expected = ["marker", "after"] if vendor == "sqlite" and batch_size is None else []
    assert list(rows.order_by("pk").values_list("code", flat=True)) == expected
    assert committed == (["marker", "next"] if expected else ["next"])


def test_bulk_insert_counts_omitted_defaults_when_splitting_batches(sqlite_unified_alias):
    alias = sqlite_unified_alias
    rows = W11Defaults.objects.using(alias)
    rows.all().delete()
    conn = connections[alias].connection
    limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
    previous = conn.setlimit(limit, 7)
    try:
        with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
            rows.create(code="marker")
            with pytest.raises(IntegrityError):
                rows.bulk_create([W11Defaults(code="first"), W11Defaults(code="marker")])
            assert transaction.get_rollback(using=alias)
        assert not rows.exists()
    finally:
        conn.setlimit(limit, previous)


def test_bulk_create_returns_defaults_before_a_later_group_fails(unified_alias):
    alias, _ = unified_alias
    rows = W11RichItem.objects.using(alias)
    rows.create(slug="taken")
    first = W11RichItem(pk=-1, slug="first")
    second = W11RichItem(slug="taken")
    pending = second.const_db
    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(IntegrityError):
        rows.bulk_create([first, second])
    assert first.const_db == 42 and not first._state.adding
    assert second.const_db is pending and second._state.adding
    assert not rows.filter(slug="first").exists()


@pytest.mark.parametrize("in_transaction", [False, True])
@pytest.mark.parametrize("with_default", [False, True])
def test_async_bulk_insert_applies_completed_group_before_failure(pg_unified_alias, in_transaction, with_default):
    alias = pg_unified_alias
    model = W11Defaults if with_default else W11SimpleAccount
    rows = model.objects.using(alias)
    rows.all().delete()
    rows.create(code="taken")
    first = model(pk=-7, code="first")
    second = model(code="taken")

    async def insert():
        async with stochelo.aatomic(using=alias) if in_transaction else nullcontext():
            await model.objects.using(alias).abulk_create([first, second])

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(IntegrityError):
        asyncio.run(insert())
    assert not first._state.adding and first._state.db == alias
    if with_default:
        assert first.count == 3 and first.amount == Decimal("1.50")
    assert second._state.adding and second._state.db is None and second.pk is None
    assert list(rows.values_list("code", flat=True)) == ["taken"]


def test_bulk_upsert_restores_explicit_timestamp_from_database(unified_alias):
    alias, _ = unified_alias
    rows = W11NowRecord.objects.using(alias)
    saved = rows.create(slug="old")
    obj = W11NowRecord(slug="old", score=9, created_at=saved.created_at - datetime.timedelta(days=1))
    with stochelo.patch_django(), stochelo.direct_driver():
        rows.bulk_create([obj], update_conflicts=True, unique_fields=["slug"], update_fields=["score"])
    assert obj.created_at == saved.created_at


@pytest.mark.parametrize("operation", ["create", "get_or_create", "update_or_create", "save"])
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_insert_returns_coerced_database_defaults(unified_alias, operation, use_async):
    alias, vendor = unified_alias
    rows = W11Defaults.objects.db_manager(alias)
    fields = {"count": "17", "amount": Decimal("2.319")}

    async def insert():
        if operation == "save":
            obj = W11Defaults(pk=-1, code="new", **fields)
            await obj.asave(using=alias, force_insert=True)
            return obj
        if operation == "create":
            return await rows.acreate(code="new", **fields)
        obj, created = await getattr(rows, "a" + operation)(code="new", defaults=fields)
        assert created
        return obj

    async def create_in_transaction():
        async with stochelo.aatomic(using=alias):
            return await insert()

    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            obj = asyncio.run(create_in_transaction() if vendor == "postgresql" else insert())
        elif operation == "save":
            obj = W11Defaults(pk=-1, code="new", **fields)
            obj.save(using=alias, force_insert=True)
        elif operation == "create":
            obj = rows.create(code="new", **fields)
        else:
            obj, created = getattr(rows, operation)(code="new", defaults=fields)
            assert created
    assert obj.count == 17
    assert obj.amount == Decimal("2.32")
    assert obj.details == {"source": "db"}
    assert obj.pk == rows.get(code="new").pk
    assert not obj._state.adding and obj._state.db == alias


@pytest.mark.parametrize("operation", ["create", "get_or_create", "update_or_create"])
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("code", ["item", 42])
def test_create_evaluates_callable_defaults_once(unified_alias, operation, use_async, code):
    alias, vendor = unified_alias
    rows = W11NumberedItem.objects.using(alias)
    before = _CALLABLE_COUNTER[0]

    async def insert():
        scope = stochelo.aatomic(using=alias) if vendor == "postgresql" else nullcontext()
        async with scope:
            return await getattr(rows, "a" + operation)(code=code)

    with stochelo.patch_django(), stochelo.direct_driver():
        result = asyncio.run(insert()) if use_async else getattr(rows, operation)(code=code)
    if operation == "create":
        item = result
    else:
        item, created = result
        assert created
    assert _CALLABLE_COUNTER[0] == before + 2
    assert (item.serial, item.reference) == (before + 1, before + 2)
    assert rows.values_list("serial", "reference").get(pk=item.pk) == (before + 1, before + 2)


@pytest.mark.parametrize("method", ["create", "get_or_create", "update_or_create"])
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("code", ["new", 42])
def test_create_reads_auto_timestamps_after_defaults(unified_alias, monkeypatch, method, use_async, code):
    alias, vendor = unified_alias
    rows = W11TimedEntry.objects.using(alias)
    start = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    clock = iter(start + datetime.timedelta(seconds=i) for i in range(10))
    monkeypatch.setattr(timezone, "now", lambda: next(clock))

    async def insert():
        scope = stochelo.aatomic(using=alias) if vendor == "postgresql" else nullcontext()
        async with scope:
            return await getattr(rows, "a" + method)(code=code)

    with stochelo.patch_django(), stochelo.direct_driver():
        result = asyncio.run(insert()) if use_async else getattr(rows, method)(code=code)
    entry = result if method == "create" else result[0]
    assert entry.opened < entry.created < entry.modified
    assert rows.values_list("opened", "created", "modified").get(pk=entry.pk) == (
        entry.opened, entry.created, entry.modified
    )


def test_save_reads_clocks_only_for_fields_being_saved(unified_alias, monkeypatch):
    alias, _ = unified_alias
    start = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    readings = []

    def clock():
        readings.append(start + datetime.timedelta(seconds=len(readings)))
        return readings[-1]

    monkeypatch.setattr(timezone, "now", clock)
    with stochelo.patch_django(), stochelo.direct_driver():
        entry = W11TimedEntry(code="original")
        entry.save(using=alias)
        assert entry.opened < entry.created < entry.modified
        readings.clear()
        entry.code = "updated"
        entry.save(using=alias, update_fields=["code"])
        assert not readings
    stored = W11TimedEntry.objects.using(alias).get(pk=entry.pk)
    assert stored.code == "updated"
    assert (stored.created, stored.modified) == (entry.created, entry.modified)


def test_save_missing_key_returns_defaults_before_post_save(unified_alias):
    alias, _ = unified_alias
    obj = W11Defaults(pk=-23, code="new", count="18", amount=Decimal("4.219"), details={})
    seen = []

    def saved(sender, instance, created, **kwargs):
        seen.append((created, instance.count, instance.amount))

    post_save.connect(saved, sender=W11Defaults)
    try:
        with (
            stochelo.patch_django(),
            stochelo.direct_driver(),
            CaptureQueriesContext(connections[alias]) as queries,
        ):
            obj.save(using=alias)
    finally:
        post_save.disconnect(saved, sender=W11Defaults)

    assert seen == [(True, 18, Decimal("4.22"))]
    assert [query["sql"].split()[0] for query in queries] == ["UPDATE", "INSERT"]
    assert W11Defaults.objects.using(alias).get(pk=-23).amount == obj.amount


def test_bulk_update_preserves_database_default_expressions(unified_alias):
    alias, vendor = unified_alias
    rows = W11RichItem.objects.db_manager(alias)
    first = rows.create(slug="explicit", const_db=7)
    second = rows.create(slug="default", const_db=8)
    first.const_db = 9
    pending = W11RichItem(pk=second.pk)
    default = pending.const_db

    with stochelo.patch_django(), stochelo.direct_driver():
        if vendor == "postgresql":
            with pytest.raises(ProgrammingError, match="DEFAULT"):
                rows.bulk_update([first, pending], ["const_db"], batch_size=1)
            expected = [7, 8]
        else:
            assert rows.bulk_update([first, pending], ["const_db"], batch_size=1) == 2
            expected = [9, 42]

    assert pending.const_db is default
    assert list(rows.order_by("pk").values_list("const_db", flat=True)) == expected


@pytest.mark.parametrize("method", ["acreate", "aget_or_create", "aupdate_or_create"])
def test_async_insert_applies_property_setter(unified_alias, method):
    alias, vendor = unified_alias
    rows = W11SimpleAccount.objects.using(alias)
    values = {"opening_entry": (123, "deposit"), "balance": 0}

    async def insert():
        scope = stochelo.aatomic(using=alias) if vendor == "postgresql" else nullcontext()
        async with scope:
            if method == "acreate":
                return await rows.acreate(code="new", **values)
            obj, created = await getattr(rows, method)(code="new", defaults=values)
            assert created
            return obj

    with stochelo.patch_django(), stochelo.direct_driver():
        item = asyncio.run(insert())
    assert item.opening_entry == (123, "deposit")
    assert rows.get(pk=item.pk).opening_entry == item.opening_entry


def test_create_rejects_mixed_relation_aliases(unified_alias):
    alias, _ = unified_alias
    publishers = W11Publisher.objects.using(alias)
    first = publishers.create(name="First", code="first")
    second = publishers.create(name="Second", code="second")
    other = W11Publisher.from_db("replica", ["id", "code"], [second.pk, second.code])
    rows = W11Review.objects.using(alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="router prevents"):
            rows.create(publisher_code=first, fallback_pub=other)
        assert not rows.exists()


def test_direct_wire_writes_cascade_and_bulk_zero_dbapi_cursor(unified_alias, monkeypatch):
    alias, vendor = unified_alias
    conn = connections[alias]
    cur_cls = _cursor_cls_for(vendor)
    orig_exec = cur_cls.execute
    dbapi_calls: list[str] = []

    def _spy_execute(self, sql, params=None):
        dbapi_calls.append(str(sql))
        return orig_exec(self, sql, params)

    monkeypatch.setattr(cur_cls, "execute", _spy_execute)

    # Pre-warm ContentType cache for GenericRelation so CT lookup does not allocate a cursor.
    ct_author = ContentType.objects.db_manager(alias).get_for_model(W11Author)

    with stochelo.patch_django(), stochelo.direct_driver():
        # Seed default/fallback publishers before counting.
        pub_default = W11Publisher.objects.using(alias).create(
            name="DefaultPub", code="default_pub", score=1
        )
        pub_fallback = W11Publisher.objects.using(alias).create(
            name="FallbackPub", code="fallback", score=2
        )
        assert pub_default.pk is not None and pub_fallback.pk is not None

        dbapi_calls.clear()
        stochelo.reset_wire_telemetry()

        # 1. bulk_create without PK (RETURNING pk; PG uses UNNEST for >1 rows)
        accounts = W11SimpleAccount.objects.using(alias).bulk_create(
            [
                W11SimpleAccount(code=f"acct-{i}", balance=i * 10, note=f"n{i}")
                for i in range(1, 16)
            ]
        )
        assert len(accounts) == 15
        assert all(a.pk is not None and a._state.adding is False for a in accounts)
        assert dbapi_calls == []
        assert stochelo.get_wire_telemetry().direct_wire_executions >= 1

        # 2. bulk_create with explicit PKs + ignore_conflicts + update_conflicts
        explicit_objs = [
            W11SimpleAccount(id=100_001, code="exp-1", balance=100, note="e1"),
            W11SimpleAccount(id=100_002, code="exp-2", balance=200, note="e2"),
        ]
        W11SimpleAccount.objects.using(alias).bulk_create(explicit_objs)
        assert W11SimpleAccount.objects.using(alias).filter(code__startswith="exp-").count() == 2

        W11SimpleAccount.objects.using(alias).bulk_create(
            [
                W11SimpleAccount(code="acct-1", balance=999, note="ignored"),
                W11SimpleAccount(code="acct-new", balance=50, note="fresh"),
            ],
            ignore_conflicts=True,
        )
        assert W11SimpleAccount.objects.using(alias).get(code="acct-1").balance == 10
        assert W11SimpleAccount.objects.using(alias).get(code="acct-new").balance == 50

        upserted = W11SimpleAccount.objects.using(alias).bulk_create(
            [
                W11SimpleAccount(code="acct-1", balance=777, note="updated1"),
                W11SimpleAccount(code="acct-2", balance=888, note="updated2"),
                W11SimpleAccount(code="acct-upsert-new", balance=333, note="new3"),
            ],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["balance", "note"],
        )
        assert all(u.pk is not None for u in upserted)
        assert W11SimpleAccount.objects.using(alias).get(code="acct-1").balance == 777
        assert W11SimpleAccount.objects.using(alias).get(code="acct-upsert-new").balance == 333

        # 3. bulk_create with db_default=Now() (mixed explicit + DatabaseDefault)
        explicit_dt = datetime.datetime(2025, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        now_objs = W11NowRecord.objects.using(alias).bulk_create(
            [
                W11NowRecord(slug="now-1", score=1),
                W11NowRecord(slug="now-2", score=2, created_at=explicit_dt),
                W11NowRecord(slug="now-3", score=3),
            ]
        )
        assert all(o.pk is not None and isinstance(o.created_at, datetime.datetime) for o in now_objs)
        assert now_objs[1].created_at == explicit_dt

        # 4. bulk_update (fast primitive fields)
        for idx, acct in enumerate(accounts[:5]):
            acct.balance = 500 + idx
            acct.note = f"bu-{idx}"
        updated_cnt = W11SimpleAccount.objects.using(alias).bulk_update(
            accounts[:5], ["balance", "note"]
        )
        assert updated_cnt == 5
        assert W11SimpleAccount.objects.using(alias).get(pk=accounts[0].pk).balance == 500

        # 5. QuerySet.update()
        rc_upd = W11SimpleAccount.objects.using(alias).filter(code__startswith="acct-").update(
            balance=F("balance") + 1
        )
        assert rc_upd >= 15

        # 6. Simple non-cascade QuerySet.delete()
        del_cnt, del_map = W11SimpleAccount.objects.using(alias).filter(code="acct-new").delete()
        assert del_cnt == 1 and del_map == {W11SimpleAccount._meta.label: 1}

        # 7. Multi-level cascade.delete(): CASCADE + SET_NULL + SET_DEFAULT + SET(...) + GenericRelation + signals
        target_pub = W11Publisher.objects.using(alias).create(
            name="CascadePub", code="casc_pub", score=10
        )
        a1 = W11Author.objects.using(alias).create(
            publisher=target_pub, name="Alice", email="alice@example.test"
        )
        a2 = W11Author.objects.using(alias).create(
            publisher=target_pub, name="Bob", email="bob@example.test"
        )
        b1 = W11Book.objects.using(alias).create(author=a1, title="B1", pages=120)
        b2 = W11Book.objects.using(alias).create(author=a2, title="B2", pages=220)
        W11Chapter.objects.using(alias).bulk_create(
            [
                W11Chapter(book=b1, heading="Ch1"),
                W11Chapter(book=b1, heading="Ch2"),
                W11Chapter(book=b2, heading="Ch3"),
            ]
        )
        W11GenericNote.objects.using(alias).create(
            content_type_id=ct_author.pk, object_id=a1.pk, body="gnote"
        )
        rev = W11Review.objects.using(alias).create(
            book=b1,
            publisher_code_id=target_pub.code,
            fallback_pub=pub_default,
            comment="great",
        )
        assert dbapi_calls == []

        sig_events: list[tuple[str, str, int]] = []

        def _on_pre_del(sender, instance, **kw):
            sig_events.append(("pre", sender.__name__, instance.pk))

        def _on_post_del(sender, instance, **kw):
            sig_events.append(("post", sender.__name__, instance.pk))

        pre_delete.connect(_on_pre_del, sender=W11Book)
        post_delete.connect(_on_post_del, sender=W11Book)
        try:
            # Point fallback_pub to target_pub only if default DB matches; test SET_NULL + SET_DEFAULT on alias.
            casc_total, casc_map = W11Publisher.objects.using(alias).filter(pk=target_pub.pk).delete()
        finally:
            pre_delete.disconnect(_on_pre_del, sender=W11Book)
            post_delete.disconnect(_on_post_del, sender=W11Book)

        assert casc_map.get(W11Publisher._meta.label) == 1
        assert casc_map.get(W11Author._meta.label) == 2
        assert casc_map.get(W11Book._meta.label) == 2
        assert casc_map.get(W11Chapter._meta.label) == 3
        assert casc_map.get(W11GenericNote._meta.label) == 1
        assert casc_total == 9
        assert [e[0] for e in sig_events] == ["pre", "pre", "post", "post"]
        assert [e[2] for e in sig_events[:2]] == sorted([b1.pk, b2.pk])
        assert [e[2] for e in sig_events[2:]] == sorted([b1.pk, b2.pk], reverse=True)

        rev.refresh_from_db(using=alias)
        assert rev.book_id is None
        assert rev.publisher_code_id == "default_pub"

        # Zero DB-API cursor calls across ALL direct-wire writes, cascades, and bulk ops!
        assert dbapi_calls == [], f"Unexpected DB-API cursor calls on {vendor}: {dbapi_calls}"
        assert stochelo.get_wire_telemetry().direct_wire_executions >= 15

        # 8. PROTECT and RESTRICT errors still fire accurately on direct wire discovery.
        prot_pub = W11Publisher.objects.using(alias).create(name="ProtPub", code="prot_pub")
        W11ProtectedChild.objects.using(alias).create(publisher=prot_pub, label="p1")
        with pytest.raises(ProtectedError):
            W11Publisher.objects.using(alias).filter(pk=prot_pub.pk).delete()

        rest_pub = W11Publisher.objects.using(alias).create(name="RestPub", code="rest_pub")
        W11RestrictedChild.objects.using(alias).create(publisher=rest_pub, label="r1")
        with pytest.raises(RestrictedError):
            W11Publisher.objects.using(alias).filter(pk=rest_pub.pk).delete()

        # 9. CaptureQueriesContext and execute_wrappers fall back to cursor and capture every SQL!
        with CaptureQueriesContext(conn) as cap:
            cap_acct = W11SimpleAccount.objects.using(alias).create(code="cap-1", balance=1)
            W11SimpleAccount.objects.using(alias).filter(pk=cap_acct.pk).update(balance=2)
            W11SimpleAccount.objects.using(alias).bulk_create(
                [W11SimpleAccount(code="cap-2", balance=3), W11SimpleAccount(code="cap-3", balance=4)]
            )
            cap_acct.balance = 9
            W11SimpleAccount.objects.using(alias).bulk_update([cap_acct], ["balance"])
            W11SimpleAccount.objects.using(alias).filter(code__startswith="cap-").delete()
        assert len(cap.captured_queries) >= 5

        wrapped_sql: list[str] = []

        def _wrapper(execute, sql, params, many, context):
            wrapped_sql.append(sql)
            return execute(sql, params, many, context)

        with conn.execute_wrapper(_wrapper):
            w_acct = W11SimpleAccount.objects.using(alias).create(code="wrap-1", balance=11)
            W11SimpleAccount.objects.using(alias).filter(pk=w_acct.pk).update(balance=12)
            W11SimpleAccount.objects.using(alias).filter(pk=w_acct.pk).delete()
        assert len(wrapped_sql) >= 3


def test_sqlite_date_field_does_not_truncate_timestamps(sqlite_unified_alias):
    rows = W11Temporal.objects.db_manager(sqlite_unified_alias)
    expected = rows.create(code="stock")
    assert expected.day is None
    with stochelo.patch_django(), stochelo.direct_driver():
        created = rows.create(code="direct")
        batch = rows.bulk_create([W11Temporal(code="bulk")])
        assert created.day is expected.day
        assert batch[0].day is expected.day
        assert rows.get(pk=expected.pk).day is None
        saved = rows.filter(pk__in=[expected.pk, created.pk, batch[0].pk])
        assert list(saved.values_list("day", flat=True)) == [None, None, None]


@pytest.mark.parametrize("direct", [False, True])
def test_sqlite_temporal_aggregates_use_django_converters(sqlite_unified_alias, direct):
    alias = sqlite_unified_alias
    rows = W11Temporal.objects.db_manager(alias)
    obj = rows.create(code=f"legacy-{direct}")
    with connections[alias].cursor() as cursor:
        cursor.execute(
            "UPDATE stochelo_w11_temporal SET day = %s, clock = %s WHERE id = %s",
            ["2024-02-29 03:04:05", "12:34:56+03:00", obj.pk],
        )

    def read_values():
        return rows.filter(pk=obj.pk).aggregate(first=models.Min("day"), last=models.Max("clock"))

    expected = read_values()
    assert expected == {"first": None, "last": datetime.time(12, 34, 56)}
    with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
        assert read_values() == expected


def test_sqlite_invalid_datetime_aggregate_preserves_converter_error(sqlite_unified_alias):
    alias = sqlite_unified_alias
    rows = W11Temporal.objects.db_manager(alias)
    obj = rows.create(code="legacy-number")
    with connections[alias].cursor() as cursor:
        cursor.execute("UPDATE stochelo_w11_temporal SET stamp = 123 WHERE id = %s", [obj.pk])
    with pytest.raises(TypeError):
        rows.filter(pk=obj.pk).aggregate(models.Min("stamp"))
    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(TypeError):
        rows.filter(pk=obj.pk).aggregate(models.Min("stamp"))


@pytest.mark.parametrize("patched", [False, True])
def test_sqlite_unhashable_query_bypasses_cache(sqlite_unified_alias, patched):
    class SQL(str):
        __hash__ = None

    query = SQL("SELECT %s, '%%s'")
    with stochelo.patch_django() if patched else nullcontext():
        for alias in ("default", sqlite_unified_alias):
            with connections[alias].cursor() as cursor:
                cursor.execute(query, [42])
                assert cursor.fetchone() == (42, "%s")
                cursor.execute(query, [17])
                assert cursor.fetchone() == (17, "%s")


def test_sqlite_custom_query_equality_cannot_alias_different_literals(sqlite_unified_alias):
    class CaseInsensitiveSQL(str):
        def __hash__(self):
            return hash(self.casefold())

        def __eq__(self, other):
            return self.casefold() == other.casefold()

    for alias in ("default", sqlite_unified_alias):
        with connections[alias].cursor() as cursor:
            for value in ("A", "a"):
                query = CaseInsensitiveSQL(f"SELECT '{value}', %s")
                cursor.execute(query, [12])
                assert cursor.fetchone() == (value, 12)


def test_sqlite_positional_parameters_match_django():
    from django.db.backends.sqlite3.base import SQLiteCursorWrapper

    class CustomSQL(str):
        def replace(self, *args):
            raise AssertionError("Use Django's converter for SQL subclasses.")

    original = SQLiteCursorWrapper.convert_query
    cases = (
        ("SELECT %s, %s, %s", None),
        ("SELECT '🔆', %s, 5 % 2", None),
        ("SELECT '%%s', '%%%s', '%%%%', %s", None),
        ("SELECT '%s', 's%', '%', ?", None),
        ("SELECT %(key)s, %(key)s, '%%s'", ["key"]),
        ("SELECT '%%'", []),
        (CustomSQL("SELECT %s"), None),
    )
    with stochelo.patch_django():
        assert SQLiteCursorWrapper.convert_query is not original
        for query, names in cases:
            expected = original(None, query, param_names=names)
            assert SQLiteCursorWrapper.convert_query(None, query, param_names=names) == expected
        with pytest.raises(KeyError):
            SQLiteCursorWrapper.convert_query(None, "SELECT %(missing)s", param_names=[])
    assert SQLiteCursorWrapper.convert_query is original


@pytest.mark.parametrize("unified", [False, True])
def test_sqlite_execute_and_executemany_bind_parameters(sqlite_unified_alias, unified):
    alias = sqlite_unified_alias if unified else "default"
    with stochelo.patch_django(), connections[alias].cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE parameters (id INTEGER, label TEXT)")
        try:
            cursor.executemany("INSERT INTO parameters VALUES (%s, %s)", ((i, "%s") for i in (1, 2)))
            cursor.executemany(
                "INSERT INTO parameters VALUES (%(id)s, %(label)s)",
                ({"id": i, "label": "✨"} for i in (3, 4)),
            )
            cursor.execute("SELECT id, label, '%%s' FROM parameters WHERE id > %s ORDER BY id", [1])
            assert cursor.fetchall() == [(2, "%s", "%s"), (3, "✨", "%s"), (4, "✨", "%s")]
            cursor.execute("SELECT label FROM parameters WHERE id = %(key)s", {"key": 1})
            assert cursor.fetchone() == ("%s",)
        finally:
            cursor.execute("DROP TABLE parameters")


def test_sqlite_custom_parameter_converter_is_preserved(monkeypatch):
    from functools import wraps
    from django.db.backends.sqlite3.base import SQLiteCursorWrapper

    @wraps(SQLiteCursorWrapper.convert_query)
    def custom(self, query, *, param_names=None):
        return "custom"

    monkeypatch.setattr(SQLiteCursorWrapper, "convert_query", custom)
    with stochelo.patch_django():
        assert SQLiteCursorWrapper.convert_query is custom
        assert SQLiteCursorWrapper.convert_query(None, "SELECT %s") == "custom"
    assert SQLiteCursorWrapper.convert_query is custom


def test_sqlite_direct_savepoints_and_convert_query_cache(sqlite_unified_alias, monkeypatch):
    alias = sqlite_unified_alias
    conn = connections[alias]
    W11SimpleAccount.objects.using(alias).all().delete()

    orig_exec = _RustSqliteDbapiCursor.execute
    dbapi_calls: list[str] = []

    def _spy_exec(self, sql, params=None):
        dbapi_calls.append(str(sql))
        return orig_exec(self, sql, params)

    monkeypatch.setattr(_RustSqliteDbapiCursor, "execute", _spy_exec)

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            W11SimpleAccount.objects.using(alias).create(code="sp-outer", balance=1)
            with pytest.raises(IntegrityError):
                with transaction.atomic(using=alias):
                    W11SimpleAccount.objects.using(alias).create(code="sp-inner", balance=2)
                    W11SimpleAccount.objects.using(alias).create(code="sp-outer", balance=3)
            W11SimpleAccount.objects.using(alias).create(code="sp-after", balance=4)

        assert dbapi_calls == [], f"Expected zero DB-API cursor calls on SQLite savepoints: {dbapi_calls}"
        codes = list(
            W11SimpleAccount.objects.using(alias).order_by("code").values_list("code", flat=True)
        )
        assert codes == ["sp-after", "sp-outer"]

        # Under CaptureQueriesContext, SAVEPOINT/RELEASE statements are captured on debug cursor.
        with CaptureQueriesContext(conn) as cap:
            with transaction.atomic(using=alias):
                with transaction.atomic(using=alias):
                    W11SimpleAccount.objects.using(alias).create(code="sp-cap", balance=5)
        joined = "\n".join(q["sql"] for q in cap.captured_queries)
        assert "SAVEPOINT" in joined and "RELEASE SAVEPOINT" in joined

    # Bounded convert_query cache correctness & eviction past 512 entries.
    _SQLITE_CONVERT_QUERY_CACHE.clear()
    with conn.cursor() as raw_cur:
        dbapi_cur = raw_cur.cursor
        q1 = "SELECT * FROM t WHERE a = %s AND b = %s"
        assert dbapi_cur.convert_query(q1) == "SELECT * FROM t WHERE a = ? AND b = ?"
        assert q1 in _SQLITE_CONVERT_QUERY_CACHE
        assert dbapi_cur.convert_query(q1) == "SELECT * FROM t WHERE a = ? AND b = ?"
        # param_names bypasses cache
        named_q = "SELECT * FROM t WHERE a = %(x)s"
        assert dbapi_cur.convert_query(named_q, param_names=["x"]) == "SELECT * FROM t WHERE a = :x"
        assert named_q not in _SQLITE_CONVERT_QUERY_CACHE
        # Fill past 512 to verify bounded clear
        for i in range(520):
            res = dbapi_cur.convert_query(f"SELECT {i} WHERE x = %s")
            assert res == f"SELECT {i} WHERE x = ?"
        assert len(_SQLITE_CONVERT_QUERY_CACHE) <= 512


def test_fast_rust_create_full_field_and_edge_case_parity(unified_alias):
    alias, vendor = unified_alias
    model_init_code = models.Model.__init__.__code__
    init_calls: list[str] = []

    def _profiler(frame, event, arg):
        if event == "call" and frame.f_code is model_init_code:
            self_obj = frame.f_locals.get("self")
            init_calls.append(type(self_obj).__name__ if self_obj is not None else "Model")

    sys.setprofile(_profiler)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            pub = W11Publisher.objects.using(alias).create(name="FastPub", code="fast_code", score=5)
            assert init_calls == []

            # 1. Rich fields, FK object + to_field FK + OneToOne reverse cache + choices + callable defaults
            _CALLABLE_COUNTER[0] = 100
            item1 = W11RichItem.objects.using(alias).create(
                slug="rich-1",
                publisher=pub,
                publisher_by_code=pub,
                status=W11Status.LIVE,
                level=W11Level.HIGH,
                amount=Decimal("123.45"),
                ip_addr="192.168.1.10",
                raw_blob=b"xyz",
            )
            item2 = W11RichItem.objects.using(alias).create(
                slug="rich-2",
                publisher=None,
            )
            prof = W11Profile.objects.using(alias).create(publisher=pub, bio="hello")
            u1 = W11UuidRecord.objects.using(alias).create(name="u1")
            u2 = W11UuidRecord.objects.using(alias).create(name="u2")

            # Model.__init__ was NEVER called!
            assert init_calls == [], f"Unexpected Model.__init__ calls on {vendor}: {init_calls}"

            assert item1.pk is not None and item1._state.adding is False and item1._state.db == alias
            assert item1.publisher_id == pub.pk
            assert item1._state.fields_cache["publisher"] is pub
            assert item1.publisher_by_code_id == "fast_code"
            assert item1._state.fields_cache["publisher_by_code"] is pub
            assert pub._state.fields_cache["profile"] is prof
            assert item1.status == W11Status.LIVE
            assert item1.level == W11Level.HIGH
            assert item1.serial == 101 and item2.serial == 102
            assert item1.const_db == 42
            assert isinstance(item1.uid, uuid.UUID) and isinstance(item2.uid, uuid.UUID)
            assert item1.uid != item2.uid
            assert isinstance(u1.id, uuid.UUID) and u1.id != u2.id
            assert isinstance(item1.created_at, datetime.datetime) and item1.created_at.tzinfo is not None
            assert item2.publisher_id is None and item2._state.fields_cache["publisher"] is None

            # Mutable default isolation (list & dict must NOT be shared between instances!)
            item1.tags_json.append("tag-a")
            item1.meta_json["k"] = 1
            assert item2.tags_json == []
            assert item2.meta_json == {}

            # Round-trip reload from DB matches in-memory instance values
            reloaded = W11RichItem.objects.using(alias).get(pk=item1.pk)
            assert reloaded.uid == item1.uid
            assert reloaded.amount == Decimal("123.45")
            assert reloaded.day == datetime.date(2025, 6, 15)
            assert reloaded.clock == datetime.time(9, 30, 0)
            assert reloaded.span == datetime.timedelta(minutes=5)
            assert bytes(reloaded.raw_blob) == b"xyz"
            assert reloaded.ip_addr == "192.168.1.10"
            assert reloaded.const_db == 42

            # 2. USE_TZ=False parity for auto_now / auto_now_add
            with override_settings(USE_TZ=False):
                naive_item = W11RichItem.objects.using(alias).create(slug="rich-naive")
                assert init_calls == []
                assert isinstance(naive_item.created_at, datetime.datetime)
                assert naive_item.created_at.tzinfo is None

            # 3. pre_save listener path STILL bypasses Model.__init__!
            presave_seen: list[str] = []

            def _on_presave(sender, instance, **kw):
                presave_seen.append(instance.code)
                instance.note = "from-presave"

            pre_save.connect(_on_presave, sender=W11SimpleAccount)
            try:
                acct_ps = W11SimpleAccount.objects.using(alias).create(code="ps-1", balance=7)
                assert init_calls == []
                assert presave_seen == ["ps-1"]
                assert acct_ps.note == "from-presave"
                assert W11SimpleAccount.objects.using(alias).get(pk=acct_ps.pk).note == "from-presave"
            finally:
                pre_save.disconnect(_on_presave, sender=W11SimpleAccount)

            # 4. get_or_create & update_or_create create misses bypass Model.__init__!
            g_obj, g_created = W11SimpleAccount.objects.using(alias).get_or_create(
                code="goc-fast", defaults={"balance": 55}
            )
            assert g_created is True and g_obj.balance == 55 and init_calls == []
            u_obj, u_created = W11SimpleAccount.objects.using(alias).update_or_create(
                code="uoc-fast", defaults={"balance": 66}
            )
            assert u_created is True and u_obj.balance == 66 and init_calls == []

            # 5. Phase 1 validation rejects invalid kwargs BEFORE calling callable defaults (0 Rust calls;
            # fallback matches stock Django's single Model.__init__ invocation, never double-calling!)
            from stochelo.schema import get_native_schema
            from stochelo.upserts import try_fast_create_instance_and_params

            rich_schema = get_native_schema(W11RichItem)
            assert rich_schema is not None
            conn = connections[alias]
            unsaved_pub = W11Publisher(name="Unsaved", code="unsaved_code")

            before_calls = _CALLABLE_COUNTER[0]
            assert (
                try_fast_create_instance_and_params(
                    rich_schema,
                    {"slug": "bad-kw", "nonexistent_field": 1},
                    alias,
                    conn,
                    extract_params=True,
                    adding=False,
                )
                is None
            )
            assert (
                try_fast_create_instance_and_params(
                    rich_schema,
                    {"slug": "bad-unsaved-fk", "publisher": unsaved_pub},
                    alias,
                    conn,
                    extract_params=True,
                    adding=False,
                )
                is None
            )
            assert (
                try_fast_create_instance_and_params(
                    rich_schema,
                    {"slug": "bad-fk-type", "publisher": "not-a-model"},
                    alias,
                    conn,
                    extract_params=True,
                    adding=False,
                )
                is None
            )
            assert _CALLABLE_COUNTER[0] == before_calls

            before_calls = _CALLABLE_COUNTER[0]
            with pytest.raises(TypeError):
                W11RichItem.objects.using(alias).create(slug="bad-kw", nonexistent_field=1)
            assert _CALLABLE_COUNTER[0] <= before_calls + 1

            before_calls = _CALLABLE_COUNTER[0]
            with pytest.raises(ValueError):
                W11RichItem.objects.using(alias).create(slug="bad-unsaved-fk", publisher=unsaved_pub)
            assert _CALLABLE_COUNTER[0] <= before_calls + 1

            before_calls = _CALLABLE_COUNTER[0]
            with pytest.raises(ValueError):
                W11RichItem.objects.using(alias).create(slug="bad-fk-type", publisher="not-a-model")
            assert _CALLABLE_COUNTER[0] <= before_calls + 1

            with pytest.raises(IntegrityError):
                W11Author.objects.using(alias).create(
                    publisher=None, name="NullFk", email="nullfk@example.test"
                )

            with pytest.raises(ValueError):
                W11Publisher.objects.using(alias).create(name="RevO2O", code="rev_o2o", profile=prof)

            # Valid expression fallback invokes callable default strictly ONCE (not twice!)
            before_calls = _CALLABLE_COUNTER[0]
            expr_item = W11RichItem.objects.using(alias).create(
                slug="expr-fb", ratio=Value(3.5)
            )
            assert _CALLABLE_COUNTER[0] == before_calls + 1
            assert expr_item.serial == before_calls + 1

            # 6. pre_init / post_init / post_save signal parity
            sig_log: list[str] = []

            def _on_pre_init(sender, **kw):
                sig_log.append("pre_init")

            def _on_post_init(sender, **kw):
                sig_log.append("post_init")

            def _on_post_save(sender, created, **kw):
                sig_log.append(f"post_save:{created}")

            pre_init.connect(_on_pre_init, sender=W11SimpleAccount)
            post_init.connect(_on_post_init, sender=W11SimpleAccount)
            post_save.connect(_on_post_save, sender=W11SimpleAccount)
            try:
                init_calls.clear()
                W11SimpleAccount.objects.using(alias).create(code="sig-1", balance=1)
                assert sig_log == ["pre_init", "post_init", "post_save:True"]
                assert init_calls == ["W11SimpleAccount"]
            finally:
                pre_init.disconnect(_on_pre_init, sender=W11SimpleAccount)
                post_init.disconnect(_on_post_init, sender=W11SimpleAccount)
                post_save.disconnect(_on_post_save, sender=W11SimpleAccount)
    finally:
        sys.setprofile(None)


def test_pg18_savepoint_pipelining_and_recovery(pg_unified_alias):
    alias = pg_unified_alias
    conn = connections[alias]
    W11SimpleAccount.objects.using(alias).all().delete()

    with stochelo.patch_django(), stochelo.direct_driver():
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        assert session is not None

        # 1. Empty nested atomic() elides SAVEPOINT + RELEASE completely (0 pending, 0 RTTs).
        with transaction.atomic(using=alias):
            W11SimpleAccount.objects.using(alias).create(code="pg-base", balance=10)
            assert session.pending_savepoint_count == 0
            with transaction.atomic(using=alias):
                assert session.pending_savepoint_count == 1
            assert session.pending_savepoint_count == 0

            # 2. Inner IntegrityError rollback + outer continuation.
            with pytest.raises(IntegrityError):
                with transaction.atomic(using=alias):
                    W11SimpleAccount.objects.using(alias).create(code="pg-rolled-back", balance=20)
                    W11SimpleAccount.objects.using(alias).create(code="pg-base", balance=99)
            W11SimpleAccount.objects.using(alias).create(code="pg-after-err", balance=30)

        assert session.pending_savepoint_count == 0
        codes = list(
            W11SimpleAccount.objects.using(alias).order_by("code").values_list("code", flat=True)
        )
        assert codes == ["pg-after-err", "pg-base"]

        # 3. 3-level nested atomic(): level 3 commits, level 2 rolls back, level 1 commits!
        with transaction.atomic(using=alias):
            W11SimpleAccount.objects.using(alias).create(code="lvl1-a", balance=1)
            with pytest.raises(RuntimeError):
                with transaction.atomic(using=alias):
                    W11SimpleAccount.objects.using(alias).create(code="lvl2-a", balance=2)
                    with transaction.atomic(using=alias):
                        W11SimpleAccount.objects.using(alias).create(code="lvl3-a", balance=3)
                    # lvl3 released (queued), now abort lvl2
                    raise RuntimeError("abort level 2")
            W11SimpleAccount.objects.using(alias).create(code="lvl1-b", balance=4)

        assert session.pending_savepoint_count == 0
        lvl_codes = list(
            W11SimpleAccount.objects.using(alias)
            .filter(code__startswith="lvl")
            .order_by("code")
            .values_list("code", flat=True)
        )
        assert lvl_codes == ["lvl1-a", "lvl1-b"]

        # 4. get_or_create() create miss + IntegrityError race retry inside outer atomic().
        with transaction.atomic(using=alias):
            obj_new, created_new = W11SimpleAccount.objects.using(alias).get_or_create(
                code="pg-goc-1", defaults={"balance": 42}
            )
            assert created_new is True and obj_new.balance == 42

            # Force IntegrityError race: existing row has balance=42, lookup misses on balance=999
            # while create hits unique(code) conflict, triggering savepoint rollback & retry!
            with pytest.raises(IntegrityError):
                W11SimpleAccount.objects.using(alias).get_or_create(
                    code="pg-goc-1", balance=999
                )

            # Outer transaction remains healthy after inner savepoint recovery!
            obj_uoc1, uoc_c1 = W11SimpleAccount.objects.using(alias).update_or_create(
                code="pg-uoc-1", defaults={"balance": 100}
            )
            assert uoc_c1 is True and obj_uoc1.balance == 100
            obj_uoc2, uoc_c2 = W11SimpleAccount.objects.using(alias).update_or_create(
                code="pg-uoc-1", defaults={"balance": 200}
            )
            assert uoc_c2 is False and obj_uoc2.balance == 200

        assert W11SimpleAccount.objects.using(alias).get(code="pg-uoc-1").balance == 200

        # 5. CaptureQueriesContext entered INSIDE an outer atomic() with a queued savepoint!
        with transaction.atomic(using=alias):
            W11SimpleAccount.objects.using(alias).create(code="cap-outer", balance=1)
            with pytest.raises(RuntimeError):
                with transaction.atomic(using=alias):
                    # Savepoint is queued right now (0 RTTs so far).
                    assert session.pending_savepoint_count == 1
                    with CaptureQueriesContext(conn) as cap:
                        # Entering debug cursor flushes queued SAVEPOINT before executing captured SQL!
                        W11SimpleAccount.objects.using(alias).create(code="cap-inner", balance=2)
                    assert len(cap.captured_queries) >= 1
                    assert session.pending_savepoint_count == 0
                    raise RuntimeError("rollback inner after capture")
            W11SimpleAccount.objects.using(alias).create(code="cap-after", balance=3)

        cap_codes = list(
            W11SimpleAccount.objects.using(alias)
            .filter(code__startswith="cap-")
            .order_by("code")
            .values_list("code", flat=True)
        )
        assert cap_codes == ["cap-after", "cap-outer"]

        # 6. Manual savepoint reuse: ROLLBACK TO SAVEPOINT preserves savepoint for reuse!
        with transaction.atomic(using=alias):
            sid = transaction.savepoint(using=alias)
            # First rollback while still un-flushed (local truncation keeps sid queued!).
            assert session.pending_savepoint_count == 1
            transaction.savepoint_rollback(sid, using=alias)
            assert session.pending_savepoint_count == 1
            # Now run a write under sid, then roll back to sid again!
            W11SimpleAccount.objects.using(alias).create(code="manual-rb-1", balance=1)
            transaction.savepoint_rollback(sid, using=alias)
            W11SimpleAccount.objects.using(alias).create(code="manual-keep", balance=2)
            transaction.savepoint_commit(sid, using=alias)

        manual_codes = list(
            W11SimpleAccount.objects.using(alias)
            .filter(code__startswith="manual-")
            .order_by("code")
            .values_list("code", flat=True)
        )
        assert manual_codes == ["manual-keep"]

        # 7. Out-of-order manual release followed by rollback to inner savepoint raises PG DatabaseError!
        with pytest.raises(DatabaseError):
            with transaction.atomic(using=alias):
                s1 = transaction.savepoint(using=alias)
                s2 = transaction.savepoint(using=alias)
                transaction.savepoint_commit(s1, using=alias)
                transaction.savepoint_rollback(s2, using=alias)

        # 8. Unknown savepoint ID on savepoint_commit flushes eagerly and raises DatabaseError immediately!
        with transaction.atomic(using=alias):
            with pytest.raises(DatabaseError):
                with transaction.atomic(using=alias):
                    W11SimpleAccount.objects.using(alias).create(code="bogus-sp-row", balance=1)
                    conn.savepoint_ids.append("w11_missing_sp")
            if conn.savepoint_ids:
                conn.savepoint_ids.pop()
            assert conn.needs_rollback is True

        # 9. Closing connection inside atomic() recovers cleanly on the next direct-wire query!
        with transaction.atomic(using=alias):
            W11SimpleAccount.objects.using(alias).create(code="closed-in-tx", balance=1)
            conn.close()
            with pytest.raises(DatabaseError):
                W11SimpleAccount.objects.using(alias).create(code="closed-in-tx-2", balance=2)
        assert W11SimpleAccount.objects.using(alias).filter(code="closed-in-tx").count() == 0
