import base64
import datetime
from decimal import Decimal
import os
import shutil
import sqlite3
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-hotpath-wire-writes-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections, models, transaction
from django.db.models import F, FilteredRelation, Lookup, Q, Value
from django.db.models.functions import Now
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import psycopg
import pytest

import stochelo
from stochelo.bridge import _lookup_class_is_standard, resolve_join_path
from stochelo.schema import get_native_schema

_W9_MEDIA_DIR = tempfile.mkdtemp(prefix="stochelo_w9_media_")
_W9_STORAGE = FileSystemStorage(location=_W9_MEDIA_DIR)


def _dynamic_upload_path(instance, filename: str) -> str:
    return f"by_cat/{instance.category}/{filename}"


_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAADklEQVR4nGNg"
    "YGBgYGAAAAAEAAHI6uv5AAAAAElFTkSuQmCC"
)


def _tiny_png_bytes() -> bytes:
    return base64.b64decode(_TINY_PNG_B64)


class W9Author(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    active = models.BooleanField(default=True)
    gt = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_author"
        ordering = ["id"]


class W9Tag(models.Model):
    label = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_tag"
        ordering = ["id"]


class W9Article(models.Model):
    owner = models.ForeignKey(W9Author, on_delete=models.CASCADE, related_name="articles")
    owner_by_code = models.ForeignKey(
        W9Author,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_articles",
    )
    title = models.CharField(max_length=64, unique=True)
    score = models.IntegerField(null=True)
    small_rank = models.PositiveSmallIntegerField(default=1)
    rating = models.FloatField(null=True)
    published = models.BooleanField(default=False)
    uid = models.UUIDField(default=uuid.uuid4)
    deleted_at = models.DateTimeField(null=True)
    meta = models.JSONField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1.50"))
    tags = models.ManyToManyField(W9Tag, related_name="articles")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_article"
        ordering = ["id"]


class W9UuidOwner(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=64, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_uuid_owner"
        ordering = ["label"]


class W9UuidItem(models.Model):
    owner = models.ForeignKey(W9UuidOwner, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_uuid_item"
        ordering = ["id"]


class W9NowDoc(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    counter = models.IntegerField(default=0)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_now_doc"
        ordering = ["id"]


class W9Upload(models.Model):
    title = models.CharField(max_length=64, unique=True)
    category = models.CharField(max_length=32, default="general")
    doc = models.FileField(storage=_W9_STORAGE, upload_to="docs/", blank=True, default="")
    dynamic_doc = models.FileField(
        storage=_W9_STORAGE, upload_to=_dynamic_upload_path, blank=True, null=True
    )
    thumb = models.ImageField(storage=_W9_STORAGE, upload_to="thumbs/", blank=True, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_upload"
        ordering = ["id"]


class W9CustomQs(QuerySet):
    inplace_calls = 0

    def _filter_or_exclude_inplace(self, negate, args, kwargs):
        type(self).inplace_calls += 1
        return super()._filter_or_exclude_inplace(negate, args, kwargs)


class W9CustomQsModel(models.Model):
    label = models.CharField(max_length=64)
    objects = W9CustomQs.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_custom_qs"
        ordering = ["id"]


_ALL_MODELS = [
    W9Author,
    W9Tag,
    W9Article,
    W9UuidOwner,
    W9UuidItem,
    W9NowDoc,
    W9Upload,
    W9CustomQsModel,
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
    shutil.rmtree(_W9_MEDIA_DIR, ignore_errors=True)


def _clear_tables(alias: str = "default") -> None:
    for m in reversed(_ALL_MODELS):
        m.objects.using(alias).all().delete()


def test_filter_fastpath_multi_kwarg_lookups_and_edge_cases():
    _clear_tables()
    now = timezone.now()
    a1 = W9Author.objects.create(name="Alice", code="A1", active=True, gt=100)
    a2 = W9Author.objects.create(name="Bob", code="B2", active=False, gt=200)
    t1 = W9Tag.objects.create(label="news")
    t2 = W9Tag.objects.create(label="tech")

    u1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
    u2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
    u3 = uuid.UUID("33333333-3333-4333-8333-333333333333")

    r1 = W9Article.objects.create(
        owner=a1,
        owner_by_code=a1,
        title="One",
        score=10,
        small_rank=5,
        rating=4.5,
        published=True,
        uid=u1,
        deleted_at=None,
        meta={"k": 1},
    )
    r2 = W9Article.objects.create(
        owner=a1,
        owner_by_code=a2,
        title="Two",
        score=20,
        small_rank=10,
        rating=3.0,
        published=False,
        uid=u2,
        deleted_at=now,
        meta=None,
    )
    r3 = W9Article.objects.create(
        owner=a2,
        owner_by_code=None,
        title="Three",
        score=None,
        small_rank=15,
        rating=None,
        published=True,
        uid=u3,
        deleted_at=None,
        meta={"k": 2},
    )
    r4 = W9Article.objects.create(
        owner=a2,
        owner_by_code=a1,
        title="Four",
        score=10,
        small_rank=20,
        rating=2.5,
        published=False,
        uid=uuid.UUID("44444444-4444-4444-8444-444444444444"),
        deleted_at=None,
        meta={"k": 3},
    )
    r1.tags.add(t1)
    r2.tags.add(t1, t2)

    uo1 = W9UuidOwner.objects.create(label="UO1")
    uo2 = W9UuidOwner.objects.create(label="UO2")
    ui1 = W9UuidItem.objects.create(owner=uo1, title="UI1")
    W9UuidItem.objects.create(owner=uo2, title="UI2")

    cases = [
        # Single-kwarg isnull, exact, cmp, in, FK, UUID
        lambda: list(W9Article.objects.filter(deleted_at__isnull=True).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(deleted_at__isnull=False).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(meta__isnull=True).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner_by_code__isnull=True).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner=a1).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner_id=a1.pk).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner_by_code=a1).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__exact=10).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score=None).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__gt=10).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__gte=10).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__lt=20).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__lte=10).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(rating__gte=3.0).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(rating__gte=3).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(uid=u1).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(uid__gt=u1).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(uid__in=[u1, u3]).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner__in=[a1]).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(owner__in={a1.pk, a2.pk}).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__in=[]).values_list("title", flat=True)),
        lambda: list(W9Article.objects.filter(score__in=[10, None]).values_list("title", flat=True)),
        lambda: list(W9UuidItem.objects.filter(owner=uo1).values_list("title", flat=True)),
        lambda: list(W9UuidItem.objects.filter(owner_id=uo1.pk).values_list("title", flat=True)),
        lambda: list(W9UuidItem.objects.filter(owner__in=[uo1]).values_list("title", flat=True)),
        # Multi-kwarg filter
        lambda: list(
            W9Article.objects.filter(
                deleted_at__isnull=True, owner=a1, score__gte=10, published=True
            ).values_list("title", flat=True)
        ),
        lambda: list(
            W9Article.objects.filter(
                deleted_at__isnull=True, uid__in=[u1, u3], small_rank__lte=15
            ).values_list("title", flat=True)
        ),
        # Multi-kwarg exclude MUST negate the conjunction NOT (a AND b), NOT (NOT a AND NOT b)!
        lambda: list(
            W9Article.objects.exclude(score=10, published=True).values_list("title", flat=True)
        ),
        lambda: list(
            W9Article.objects.exclude(score=10).exclude(published=True).values_list("title", flat=True)
        ),
        lambda: list(
            W9Article.objects.exclude(owner=a1, deleted_at__isnull=False).values_list("title", flat=True)
        ),
        lambda: list(
            W9Article.objects.exclude(score__in=[], published=True).values_list("title", flat=True)
        ),
        lambda: list(
            W9Article.objects.exclude(score=None, published=True).values_list("title", flat=True)
        ),
        # Related model has a field literally named `gt` (must join, not treat `gt` as FK lookup!)
        lambda: list(W9Article.objects.filter(owner__gt=100).values_list("title", flat=True)),
    ]

    stock_results = [fn() for fn in cases]
    # Sanity check that exclude(a, b) != exclude(a).exclude(b) on our dataset
    assert stock_results[27] != stock_results[28]
    assert stock_results[32] == ["One", "Two"]

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_results = [fn() for fn in cases]
        assert native_results == stock_results
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions == len(cases)

        # Verify Rust schema metadata cache was populated on schema
        schema = get_native_schema(W9Article)
        assert "_rust_schema_meta" in schema.__dict__
        assert not schema.__dict__["_rust_schema_meta"].is_stale()

        # Verify list mutation after filter(id__in=mutable_list) does not affect replay/execution
        ids_list = [r1.pk, r2.pk]
        qs_in = W9Article.objects.filter(id__in=ids_list, deleted_at__isnull=True)
        ids_list.clear()
        assert list(qs_in.values_list("title", flat=True)) == ["One"]

        # Verify generator passed to __in is consumed once without error
        gen_qs = W9Article.objects.filter(id__in=(x for x in [r1.pk, r4.pk]))
        assert list(gen_qs.values_list("title", flat=True)) == ["One", "Four"]

        # Edge cases that must raise exact Django errors
        with pytest.raises(TypeError):
            W9Article.objects.filter(_connector="OR")
        with pytest.raises(TypeError):
            W9Article.objects.filter(_negated=True)
        with pytest.raises(ValueError):
            list(W9Article.objects.filter(deleted_at__isnull=1))
        with pytest.raises(ValueError):
            list(W9Article.objects.filter(score__gt=None))
        with pytest.raises(ValueError):
            list(W9Article.objects.filter(owner=W9Author(name="Unsaved", code="U")))
        with pytest.raises(ValueError):
            list(W9Article.objects.filter(owner=r1))
        with pytest.raises(ValueError):
            list(W9Article.objects.filter(owner_by_code=W9Author(name="Unsaved", code="A1")))

        # Bounds, bool-as-int, NaN/Inf, expressions fall through cleanly
        assert list(W9Article.objects.filter(small_rank=999999).values_list("title", flat=True)) == []
        assert list(W9Article.objects.filter(score=F("small_rank") * 2).values_list("title", flat=True)) == [
            "One",
            "Two",
        ]
        assert list(W9Article.objects.filter(score=Value(20)).values_list("title", flat=True)) == ["Two"]
        assert list(W9Article.objects.filter(score=True).values_list("title", flat=True)) == []
        assert list(W9Article.objects.filter(rating=float("nan")).values_list("title", flat=True)) == []
        assert list(W9Article.objects.filter(rating=float("inf")).values_list("title", flat=True)) == []

        # Custom QuerySet subclass overriding _filter_or_exclude_inplace is still called
        W9CustomQs.inplace_calls = 0
        W9CustomQsModel.objects.create(label="custom1")
        assert list(W9CustomQsModel.objects.filter(label="custom1").values_list("label", flat=True)) == [
            "custom1"
        ]
        assert W9CustomQs.inplace_calls == 1

        assert ui1.pk is not None


def test_custom_lookup_invalidation_and_join_path_cache():
    _clear_tables()
    a1 = W9Author.objects.create(name="Alice", code="A1", active=True)
    a2 = W9Author.objects.create(name="Bob", code="B2", active=False)
    t1 = W9Tag.objects.create(label="py")
    art1 = W9Article.objects.create(owner=a1, title="Alpha", score=10, published=True)
    art2 = W9Article.objects.create(owner=a2, title="Beta", score=20, published=True)
    art1.tags.add(t1)

    class AlwaysFalseExact(Lookup):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    with stochelo.patch_django():
        # Prime fast filter key cache and _lookup_class_is_standard cache
        assert list(W9Article.objects.filter(title="Alpha").values_list("title", flat=True)) == ["Alpha"]
        title_field = W9Article._meta.get_field("title")
        assert _lookup_class_is_standard(title_field, "exact") is True

        # Dynamically register a custom class lookup on CharField
        models.CharField.register_lookup(AlwaysFalseExact)
        try:
            assert _lookup_class_is_standard(title_field, "exact") is False
            assert list(W9Article.objects.filter(title="Alpha").values_list("title", flat=True)) == []
        finally:
            models.CharField._unregister_lookup(AlwaysFalseExact)

        # After unregistering, standard lookup is restored automatically
        assert _lookup_class_is_standard(title_field, "exact") is True
        stochelo.reset_telemetry()
        assert list(W9Article.objects.filter(title="Alpha").values_list("title", flat=True)) == ["Alpha"]
        assert stochelo.get_telemetry().fallback_executions == 0

        # Join-path cache hit returns cached tuple & respects FilteredRelation shadowing
        art_schema = get_native_schema(W9Article)
        e1, ts1, k1, mv1, r1 = resolve_join_path(
            art_schema, ["owner"], allow_multi_valued=False, for_select_related=False
        )
        e2, ts2, k2, mv2, r2 = resolve_join_path(
            art_schema, ("owner",), allow_multi_valued=False, for_select_related=False
        )
        assert r1 is None and r2 is None
        assert e1 is e2  # exact cached tuple object reused
        assert ts1 is ts2 and k1 == "owner" and mv1 is False and mv2 is False

        # M2M join path also cached
        m1, mts1, mk1, mmv1, mr1 = resolve_join_path(
            art_schema, ["tags"], allow_multi_valued=True, for_select_related=False
        )
        m2, mts2, mk2, mmv2, mr2 = resolve_join_path(
            art_schema, ["tags"], allow_multi_valued=True, for_select_related=False
        )
        assert mr1 is None and mr2 is None and m1 is m2 and mmv1 is True

        # FilteredRelation bypasses cache and produces exact results
        auth_schema = get_native_schema(W9Author)
        fr_qs = W9Author.objects.annotate(
            pub_articles=FilteredRelation("articles", condition=Q(articles__score__gte=15))
        ).filter(pub_articles__isnull=False)
        assert list(fr_qs.values_list("name", flat=True)) == ["Bob"]
        assert auth_schema is not None
        assert art2.pk is not None


def _run_direct_wire_write_suite(alias: str, is_pg: bool, *, sqlite_path: str | None = None) -> None:
    _clear_tables(alias)
    conn = connections[alias]

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()

        # 1. create() over direct wire (regular + db_default=Now())
        author = W9Author.objects.using(alias).create(name="WireAuthor", code="WA1", active=True)
        w0 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w0 == 1

        now_doc = W9NowDoc.objects.using(alias).create(slug="now-1", counter=7)
        assert now_doc.pk is not None
        assert isinstance(now_doc.created_at, datetime.datetime)
        assert timezone.is_aware(now_doc.created_at)
        w1 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w1 == 2

        # 2. Model.save() INSERT, UPDATE, update_fields, force_update, NotUpdated, Now()
        art = W9Article(
            owner=author,
            title="WireSave1",
            score=11,
            published=True,
            amount=Decimal("9.25"),
        )
        art.save(using=alias)
        assert art.pk is not None
        w2 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w2 == 3

        art.score = 22
        art.save(using=alias, update_fields=["score"])
        w3 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w3 == 4

        art.title = "WireSave1Renamed"
        art.save(using=alias, force_update=True)
        w4 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w4 == 5

        now_doc2 = W9NowDoc(slug="now-save", counter=99)
        now_doc2.save(using=alias)
        assert now_doc2.pk is not None
        assert isinstance(now_doc2.created_at, datetime.datetime)
        w5 = stochelo.get_wire_telemetry().direct_wire_executions
        assert w5 == 6

        missing = W9Article(id=9999999, owner=author, title="Ghost", score=1)
        with pytest.raises(W9Article.NotUpdated):
            missing.save(using=alias, force_update=True)

        # 3. refresh_from_db() full and partial fields
        W9Article.objects.using(alias).filter(pk=art.pk).update(score=77, published=False)
        stochelo.reset_wire_telemetry()
        art.refresh_from_db(using=alias, fields=["score"])
        assert art.score == 77
        assert art.published is True  # not refreshed yet
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1

        art.refresh_from_db(using=alias)
        assert art.published is False
        assert art.amount == Decimal("9.25")
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2

        # 4. get_or_create() miss (SELECT + INSERT) and hit (SELECT)
        stochelo.reset_wire_telemetry()
        g1, created1 = W9Article.objects.using(alias).get_or_create(
            title="GocWire",
            defaults={"owner": author, "score": 5, "published": True},
        )
        assert created1 is True and g1.score == 5
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2  # SELECT + INSERT

        g2, created2 = W9Article.objects.using(alias).get_or_create(
            title="GocWire",
            defaults={"owner": author, "score": 99},
        )
        assert created2 is False and g2.pk == g1.pk and g2.score == 5
        assert stochelo.get_wire_telemetry().direct_wire_executions == 3  # +1 SELECT

        # 5. get_or_create() IntegrityError race-condition retry over direct wire
        # Insert competing row from an independent connection while defaults callable runs!
        def _race_score() -> int:
            uid_val = uuid.uuid4()
            if is_pg:
                pg_conn = psycopg.connect(
                    host=os.environ.get("PGHOST", "localhost"),
                    port=os.environ.get("PGPORT", "5432"),
                    dbname=POSTGRES_TEST_DATABASE,
                    user=os.environ.get("PGUSER", "postgres"),
                    password=os.environ.get("PGPASSWORD", ""),
                    autocommit=True,
                )
                try:
                    with pg_conn.cursor() as cur:
                        cur.execute(
                            'INSERT INTO "stochelo_w9_article" '
                            '("owner_id", "owner_by_code_id", "title", "score", "small_rank", '
                            '"rating", "published", "uid", "deleted_at", "meta", "amount") '
                            "VALUES (%s, NULL, %s, %s, 1, NULL, true, %s, NULL, NULL, 1.50)",
                            (author.pk, "GocRace", 321, uid_val),
                        )
                finally:
                    pg_conn.close()
            else:
                assert sqlite_path is not None
                sq_conn = sqlite3.connect(sqlite_path)
                try:
                    sq_conn.execute(
                        'INSERT INTO "stochelo_w9_article" '
                        '("owner_id", "owner_by_code_id", "title", "score", "small_rank", '
                        '"rating", "published", "uid", "deleted_at", "meta", "amount") '
                        "VALUES (?, NULL, ?, ?, 1, NULL, 1, ?, NULL, NULL, '1.50')",
                        (author.pk, "GocRace", 321, uid_val.hex),
                    )
                    sq_conn.commit()
                finally:
                    sq_conn.close()
            return 123

        stochelo.reset_wire_telemetry()
        raced, raced_created = W9Article.objects.using(alias).get_or_create(
            title="GocRace",
            defaults={"owner": author, "score": _race_score},
        )
        assert raced_created is False
        assert raced.score == 321
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2  # initial SELECT + retry SELECT

        # 6. update_or_create() miss (SELECT + INSERT) and hit (SELECT + UPDATE)
        stochelo.reset_wire_telemetry()
        u1, uc1 = W9Article.objects.using(alias).update_or_create(
            title="UocWire",
            defaults={"owner": author, "score": 10},
            create_defaults={"owner": author, "score": 1, "published": True},
        )
        assert uc1 is True and u1.score == 1 and u1.published is True
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2

        u2, uc2 = W9Article.objects.using(alias).update_or_create(
            title="UocWire",
            defaults={"score": 42},
        )
        assert uc2 is False and u2.pk == u1.pk and u2.score == 42
        assert stochelo.get_wire_telemetry().direct_wire_executions == 4

        # 7. CaptureQueriesContext logs every query while staying on direct wire
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn) as ctx:
            c_art = W9Article.objects.using(alias).create(
                owner=author, title="LoggedCreate", score=3
            )
            c_art.score = 4
            c_art.save(using=alias, update_fields=["score"])
            c_art.refresh_from_db(using=alias)
            W9Article.objects.using(alias).get_or_create(title="LoggedCreate")
        assert len(ctx) >= 4
        assert stochelo.get_wire_telemetry().direct_wire_executions >= 4
        assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

        wrapper_sqls: list[str] = []

        def _rec_wrapper(execute, sql, params, many, context):
            wrapper_sqls.append(sql)
            return execute(sql, params, many, context)

        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(_rec_wrapper):
            c_art.score = 8
            c_art.save(using=alias, update_fields=["score"])
            c_art.refresh_from_db(using=alias)
        assert len(wrapper_sqls) == 2
        wsnap_wrap = stochelo.get_wire_telemetry()
        assert wsnap_wrap.direct_wire_executions == 2
        assert wsnap_wrap.direct_wire_fallbacks == 0

        # 8. IntegrityError propagation over direct wire (and PG diagnostics check)
        with pytest.raises(IntegrityError) as exc_info:
            with transaction.atomic(using=alias):
                W9Article.objects.using(alias).create(
                    owner=author, title="UocWire", score=999
                )
        if is_pg:
            cause = exc_info.value.__cause__
            assert isinstance(cause, psycopg.errors.UniqueViolation)
            assert cause.diag.sqlstate == "23505"
            assert cause.diag.table_name == W9Article._meta.db_table

        assert stochelo.get_telemetry().fallback_executions == 0


def test_direct_wire_writes_upserts_refresh_sqlite_unified():
    alias = "w9_sqlite_unified"
    tmp_dir = tempfile.mkdtemp(prefix="stochelo_w9_sq_")
    db_path = os.path.join(tmp_dir, "w9.sqlite3")
    _register_alias(
        alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_path},
    )
    try:
        conn = connections[alias]
        with conn.schema_editor() as ed:
            for m in _ALL_MODELS:
                ed.create_model(m)
        _run_direct_wire_write_suite(alias, is_pg=False, sqlite_path=db_path)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.mark.skipif(not _pg_available(), reason="Live PostgreSQL unavailable")
def test_direct_wire_writes_upserts_refresh_postgres_unified():
    alias = "w9_pg_unified"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", "postgres"),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        },
    )
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_w9_article_tags" CASCADE')
            for m in reversed(_ALL_MODELS):
                cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        with conn.schema_editor() as ed:
            for m in _ALL_MODELS:
                ed.create_model(m)
        _run_direct_wire_write_suite(alias, is_pg=True)
    finally:
        try:
            if alias in connections.databases:
                with connections[alias].cursor() as cur:
                    cur.execute('DROP TABLE IF EXISTS "stochelo_w9_article_tags" CASCADE')
                    for m in reversed(_ALL_MODELS):
                        cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        except Exception:
            pass
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_uncommitted_filefield_and_imagefield_native_zero_fallbacks():
    alias = "w9_files_sqlite_unified"
    _register_alias(
        alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"},
    )
    try:
        conn = connections[alias]
        with conn.schema_editor() as ed:
            ed.create_model(W9Upload)

        png_bytes = _tiny_png_bytes()

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()

            # 1. create() with SimpleUploadedFile, callable upload_to, and ImageField
            u1 = W9Upload.objects.using(alias).create(
                title="up_create",
                category="reports",
                doc=SimpleUploadedFile("report.txt", b"simple-uploaded-body"),
                dynamic_doc=ContentFile(b"dynamic-body", name="dyn.bin"),
                thumb=SimpleUploadedFile("pic.png", png_bytes, content_type="image/png"),
            )
            assert u1.doc.name.startswith("docs/report")
            assert u1.doc._committed is True
            assert _W9_STORAGE.exists(u1.doc.name)
            with _W9_STORAGE.open(u1.doc.name, "rb") as fh:
                assert fh.read() == b"simple-uploaded-body"

            assert u1.dynamic_doc.name.startswith("by_cat/reports/dyn")
            assert u1.dynamic_doc._committed is True
            assert _W9_STORAGE.exists(u1.dynamic_doc.name)

            assert u1.thumb.name.startswith("thumbs/pic")
            assert u1.thumb._committed is True
            assert _W9_STORAGE.exists(u1.thumb.name)
            with _W9_STORAGE.open(u1.thumb.name, "rb") as fh:
                assert fh.read() == png_bytes

            # 2. save() INSERT + save(update_fields=...) respecting excluded uncommitted FileField
            u2 = W9Upload(
                title="up_save",
                category="invoices",
                doc=ContentFile(b"initial-doc", name="inv.txt"),
            )
            u2.save(using=alias)
            assert u2.doc.name.startswith("docs/inv")
            assert _W9_STORAGE.exists(u2.doc.name)

            # Assign uncommitted dynamic_doc, but save ONLY category -> dynamic_doc must NOT commit!
            u2.category = "archived"
            u2.dynamic_doc = ContentFile(b"not-yet-committed", name="hold.txt")
            u2.save(using=alias, update_fields=["category"])
            assert not _W9_STORAGE.exists("by_cat/archived/hold.txt")
            assert not _W9_STORAGE.exists("by_cat/invoices/hold.txt")

            # Now save(update_fields=["dynamic_doc"]) -> commits using updated category!
            u2.save(using=alias, update_fields=["dynamic_doc"])
            assert u2.dynamic_doc.name.startswith("by_cat/archived/hold")
            assert u2.dynamic_doc._committed is True
            assert _W9_STORAGE.exists(u2.dynamic_doc.name)

            # 3. Empty/None and already-committed FieldFile
            u3 = W9Upload.objects.using(alias).create(
                title="up_committed",
                doc=u1.doc,
                dynamic_doc=None,
            )
            assert u3.doc.name == u1.doc.name

            # 4. get_or_create() and update_or_create() with uncommitted uploads
            u4, c4 = W9Upload.objects.using(alias).get_or_create(
                title="up_goc",
                defaults={
                    "category": "goc",
                    "doc": SimpleUploadedFile("goc.txt", b"goc-data"),
                },
            )
            assert c4 is True
            assert u4.doc.name.startswith("docs/goc")
            assert _W9_STORAGE.exists(u4.doc.name)

            u5, c5 = W9Upload.objects.using(alias).update_or_create(
                title="up_goc",
                defaults={
                    "dynamic_doc": ContentFile(b"uoc-data", name="uoc.txt"),
                },
            )
            assert c5 is False and u5.pk == u4.pk
            assert u5.dynamic_doc.name.startswith("by_cat/goc/uoc")
            assert _W9_STORAGE.exists(u5.dynamic_doc.name)

            # 5. bulk_create() (standard and ignore_conflicts) with uncommitted uploads
            bulked = W9Upload.objects.using(alias).bulk_create(
                [
                    W9Upload(
                        title="up_bulk_1",
                        category="b1",
                        doc=ContentFile(b"bulk-1", name="b1.txt"),
                        dynamic_doc=ContentFile(b"bdyn-1", name="bd1.txt"),
                    ),
                    W9Upload(
                        title="up_bulk_2",
                        category="b2",
                        doc=SimpleUploadedFile("b2.txt", b"bulk-2"),
                    ),
                ]
            )
            assert len(bulked) == 2
            assert bulked[0].doc.name.startswith("docs/b1")
            assert _W9_STORAGE.exists(bulked[0].doc.name)
            assert bulked[0].dynamic_doc.name.startswith("by_cat/b1/bd1")
            assert _W9_STORAGE.exists(bulked[0].dynamic_doc.name)
            assert bulked[1].doc.name.startswith("docs/b2")
            assert _W9_STORAGE.exists(bulked[1].doc.name)

            W9Upload.objects.using(alias).bulk_create(
                [
                    W9Upload(
                        title="up_bulk_3",
                        category="b3",
                        doc=ContentFile(b"bulk-3", name="b3.txt"),
                    )
                ],
                ignore_conflicts=True,
            )
            b3 = W9Upload.objects.using(alias).get(title="up_bulk_3")
            assert b3.doc.name.startswith("docs/b3")
            assert _W9_STORAGE.exists(b3.doc.name)

            # 6. Unnamed ContentFile raises Django FieldError natively (0 fallbacks!)
            bad = W9Upload(title="up_unnamed", doc=ContentFile(b"no-name"))
            with pytest.raises(FieldError):
                bad.save(using=alias)
            with pytest.raises(FieldError):
                W9Upload.objects.using(alias).create(
                    title="up_unnamed_c", doc=ContentFile(b"no-name")
                )

            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0, f"Unexpected FileField fallbacks: {snap}"
            assert snap.native_executions >= 8
            wsnap = stochelo.get_wire_telemetry()
            assert wsnap.direct_wire_executions >= 6
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
