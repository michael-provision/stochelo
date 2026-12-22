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
        SECRET_KEY="stochelo-wave13-fallback-coverage-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError, ValidationError
from django.db import NotSupportedError, connection, connections, models, transaction
from django.db.models import Case, Count, Exists, F, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Coalesce
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
import psycopg
import pytest

import stochelo


class W13Folder(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    parent = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="subfolders"
    )
    title = models.CharField(max_length=64)
    due_date = models.DateField(null=True)
    created_at = models.DateTimeField(null=True)
    cutoff = models.TimeField(null=True)
    elapsed = models.DurationField(null=True)
    budget = models.DecimalField(max_digits=10, decimal_places=2, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_folder"
        ordering = ["title"]


class W13Document(models.Model):
    folder = models.ForeignKey(
        W13Folder, null=True, on_delete=models.SET_NULL, related_name="documents"
    )
    name = models.CharField(max_length=64)
    status = models.CharField(max_length=24, default="open")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_document"
        ordering = ["id"]


class W13Author(models.Model):
    name = models.CharField(max_length=64)
    rank = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_author"
        ordering = ["id"]


class W13Book(models.Model):
    author = models.ForeignKey(
        W13Author, on_delete=models.CASCADE, related_name="authored_books"
    )
    editor = models.ForeignKey(
        W13Author, null=True, on_delete=models.SET_NULL, related_name="edited_books"
    )
    title = models.CharField(max_length=64)
    pages = models.IntegerField(default=100)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_book"
        ordering = ["id"]


class W13Category(models.Model):
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_category"
        ordering = ["id"]


class W13Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_tag"
        ordering = ["id"]


class W13Owner(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_owner"
        ordering = ["id"]


class W13Item(models.Model):
    owner = models.ForeignKey(
        W13Owner, on_delete=models.CASCADE, related_name="items"
    )
    category = models.ForeignKey(
        W13Category, null=True, on_delete=models.SET_NULL, related_name="items"
    )
    name = models.CharField(max_length=64)
    score = models.IntegerField(null=True)
    tier = models.IntegerField(default=1)
    tags = models.ManyToManyField(W13Tag, related_name="items")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_item"
        ordering = ["id"]


_ALL_MODELS = [
    W13Folder,
    W13Document,
    W13Author,
    W13Book,
    W13Category,
    W13Tag,
    W13Owner,
    W13Item,
]

U1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
U2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
U3 = uuid.UUID("33333333-3333-4333-8333-333333333333")
U4 = uuid.UUID("44444444-4444-4444-8444-444444444444")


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
            port=int(os.environ.get("PGPORT", "5432")),
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_models(db_alias: str) -> None:
    conn = connections[db_alias]
    is_pg = conn.vendor == "postgresql"
    tables = [
        W13Item._meta.get_field("tags").remote_field.through._meta.db_table,
        *[m._meta.db_table for m in reversed(_ALL_MODELS)],
    ]
    with conn.cursor() as cur:
        for tbl in tables:
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}"{suffix}')


def _seed_db(db_alias: str) -> None:
    conn = connections[db_alias]
    _drop_models(db_alias)
    with conn.schema_editor() as se:
        for m in _ALL_MODELS:
            se.create_model(m)

    f_root = W13Folder.objects.using(db_alias).create(
        id=U1,
        title="root-a",
        due_date=datetime.date(2025, 1, 10),
        created_at=datetime.datetime(2025, 1, 10, 9, 0, 0, tzinfo=datetime.timezone.utc),
        cutoff=datetime.time(9, 30, 0),
        elapsed=datetime.timedelta(seconds=45),
        budget=Decimal("100.50"),
    )
    f_child = W13Folder.objects.using(db_alias).create(
        id=U2,
        parent=f_root,
        title="child-a",
        due_date=datetime.date(2025, 6, 20),
        created_at=datetime.datetime(2025, 6, 20, 14, 15, 0, tzinfo=datetime.timezone.utc),
        cutoff=datetime.time(14, 15, 0),
        elapsed=datetime.timedelta(minutes=2),
        budget=Decimal("250.25"),
    )
    f_other = W13Folder.objects.using(db_alias).create(
        id=U3,
        title="root-b",
        due_date=datetime.date(2026, 3, 5),
        created_at=datetime.datetime(2026, 3, 5, 18, 0, 0, tzinfo=datetime.timezone.utc),
        cutoff=datetime.time(18, 45, 0),
        elapsed=datetime.timedelta(seconds=10),
        budget=Decimal("12.50"),
    )
    W13Document.objects.using(db_alias).create(folder=f_root, name="doc-1", status="done")
    W13Document.objects.using(db_alias).create(folder=f_child, name="doc-2", status="open")
    W13Document.objects.using(db_alias).create(folder=f_other, name="doc-3", status="open")
    W13Document.objects.using(db_alias).create(folder=None, name="doc-orphan", status="draft")

    a1 = W13Author.objects.using(db_alias).create(name="Ada", rank=1)
    a2 = W13Author.objects.using(db_alias).create(name="Grace", rank=2)
    W13Book.objects.using(db_alias).create(author=a1, editor=a2, title="Alpha", pages=120)
    W13Book.objects.using(db_alias).create(author=a2, editor=None, title="Beta", pages=240)

    c1 = W13Category.objects.using(db_alias).create(code="c1")
    c2 = W13Category.objects.using(db_alias).create(code="c2")
    c3 = W13Category.objects.using(db_alias).create(code="c3")

    t_red = W13Tag.objects.using(db_alias).create(name="red")
    t_blue = W13Tag.objects.using(db_alias).create(name="blue")
    t_green = W13Tag.objects.using(db_alias).create(name="green")

    o_split = W13Owner.objects.using(db_alias).create(label="split-owner")
    o_single = W13Owner.objects.using(db_alias).create(label="single-owner")
    o_partial = W13Owner.objects.using(db_alias).create(label="partial-owner")
    o_solo = W13Owner.objects.using(db_alias).create(label="solo")

    i1 = W13Item.objects.using(db_alias).create(
        owner=o_split, category=c1, name="alpha", score=5, tier=1
    )
    i2 = W13Item.objects.using(db_alias).create(
        owner=o_split, category=c2, name="beta", score=20, tier=2
    )
    i3 = W13Item.objects.using(db_alias).create(
        owner=o_split, category=c3, name="gamma", score=None, tier=3
    )
    i4 = W13Item.objects.using(db_alias).create(
        owner=o_single, category=c1, name="alpha", score=20, tier=3
    )
    i5 = W13Item.objects.using(db_alias).create(
        owner=o_single, category=c2, name="delta", score=30, tier=9
    )
    i6 = W13Item.objects.using(db_alias).create(
        owner=o_partial, category=c1, name="alpha", score=10, tier=1
    )

    through = W13Item._meta.get_field("tags").remote_field.through
    through.objects.using(db_alias).bulk_create(
        [
            through(w13item_id=i1.pk, w13tag_id=t_red.pk),
            through(w13item_id=i1.pk, w13tag_id=t_blue.pk),
            through(w13item_id=i1.pk, w13tag_id=t_green.pk),
            through(w13item_id=i2.pk, w13tag_id=t_red.pk),
            through(w13item_id=i2.pk, w13tag_id=t_blue.pk),
            through(w13item_id=i4.pk, w13tag_id=t_red.pk),
            through(w13item_id=i6.pk, w13tag_id=t_blue.pk),
        ]
    )


@pytest.fixture(scope="module")
def all_db_aliases():
    aliases = ["default"]
    _seed_db("default")

    tmp_sqlite = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp_sqlite.close()
    _register_alias(
        "w13_unified_sqlite",
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": tmp_sqlite.name},
    )
    _seed_db("w13_unified_sqlite")
    aliases.append("w13_unified_sqlite")

    pg_aliases: list[str] = []
    if _pg_available():
        pg_base = {
            "NAME": POSTGRES_TEST_DATABASE,
            "USER": os.environ.get("PGUSER", "postgres"),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
        }
        _register_alias(
            "w13_pg",
            {"ENGINE": "django.db.backends.postgresql", **pg_base},
        )
        _register_alias(
            "w13_unified_pg",
            {"ENGINE": "stochelo.backends.postgresql", **pg_base},
        )
        _seed_db("w13_pg")
        pg_aliases = ["w13_pg", "w13_unified_pg"]
        aliases.extend(pg_aliases)

    try:
        yield aliases, pg_aliases
    finally:
        if pg_aliases:
            _drop_models("w13_pg")
            for a in pg_aliases:
                _unregister_alias(a)
        _unregister_alias("w13_unified_sqlite")
        try:
            os.unlink(tmp_sqlite.name)
        except OSError:
            pass
        _drop_models("default")


def _assert_parity_zero_fallback(fn, *, min_native: int = 1):
    stock_val = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_val = fn()
        snap = stochelo.get_telemetry()
    assert native_val == stock_val
    assert snap.fallback_executions == 0, f"unexpected fallback: {snap.fallback_reasons}"
    assert snap.native_executions >= min_native
    return native_val


def test_uuid_and_rich_scalar_annotation_filters(all_db_aliases):
    aliases, _ = all_db_aliases
    for db in aliases:
        order_case = Case(
            When(status="open", then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        )
        queries = [
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver=U1)
                .order_by("id")
                .values_list("name", "ver")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver=str(U1))
                .order_by("id")
                .values_list("name", "ver")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver=U1.hex)
                .order_by("id")
                .values_list("name", "ver")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .order_by(order_case, "id")
                .filter(ver=str(U1))
                .values_list("name", "ver")
                .iterator()
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__in=[U1, str(U3)])
                .order_by("id")
                .values_list("name", "ver")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__in=[])
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__in=[None])
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__isnull=True)
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__isnull=False)
                .order_by("id")
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__gt=str(U1))
                .order_by("id")
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
                .filter(ver__range=(str(U1), str(U3)))
                .order_by("id")
                .values_list("name", flat=True)
            ),
            # Date annotation filters
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(d=Coalesce("folder__parent__due_date", "folder__due_date"))
                .filter(d="2025-01-10")
                .order_by("id")
                .values_list("name", "d")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(d=Coalesce("folder__parent__due_date", "folder__due_date"))
                .filter(d__range=("2025-01-01", "2025-12-31"))
                .order_by("id")
                .values_list("name", "d")
            ),
            # DateTime annotation filters
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(dt=Coalesce("folder__parent__created_at", "folder__created_at"))
                .filter(dt="2025-01-10T09:00:00Z")
                .order_by("id")
                .values_list("name", "dt")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(dt=Coalesce("folder__parent__created_at", "folder__created_at"))
                .filter(dt__gte="2026-01-01T00:00:00Z")
                .order_by("id")
                .values_list("name", "dt")
            ),
            # Time annotation filters
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(t=Coalesce("folder__parent__cutoff", "folder__cutoff"))
                .filter(t="09:30:00")
                .order_by("id")
                .values_list("name", "t")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(t=Coalesce("folder__parent__cutoff", "folder__cutoff"))
                .filter(t__gt="12:00:00")
                .order_by("id")
                .values_list("name", "t")
            ),
            # Duration annotation filters
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(el=Coalesce("folder__parent__elapsed", "folder__elapsed"))
                .filter(el=datetime.timedelta(seconds=45))
                .order_by("id")
                .values_list("name", "el")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(
                    el=Coalesce(
                        "folder__parent__elapsed",
                        "folder__elapsed",
                        Value(datetime.timedelta(seconds=0)),
                    )
                )
                .filter(el__in=[datetime.timedelta(seconds=45), datetime.timedelta(seconds=0)])
                .order_by("id")
                .values_list("name", "el")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(el=Coalesce("folder__parent__elapsed", "folder__elapsed"))
                .filter(el__range=(datetime.timedelta(seconds=5), datetime.timedelta(seconds=30)))
                .order_by("id")
                .values_list("name", "el")
            ),
            # Decimal annotation filters
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(b=Coalesce("folder__parent__budget", "folder__budget"))
                .filter(b="100.50")
                .order_by("id")
                .values_list("name", "b")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(b=Coalesce("folder__parent__budget", "folder__budget"))
                .filter(b=12.5)
                .order_by("id")
                .values_list("name", "b")
            ),
            lambda db=db: list(
                W13Document.objects.using(db)
                .annotate(b=Coalesce("folder__parent__budget", "folder__budget"))
                .filter(b__in=["100.50", Decimal("12.50")])
                .order_by("id")
                .values_list("name", "b")
            ),
        ]
        for fn in queries:
            _assert_parity_zero_fallback(fn)

        # ValidationError parity on invalid UUID, date, and decimal strings
        for invalid_fn in [
            lambda db=db: W13Document.objects.using(db)
            .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
            .filter(ver="not-a-uuid"),
            lambda db=db: W13Document.objects.using(db)
            .annotate(ver=Coalesce("folder__parent_id", "folder_id"))
            .filter(ver__in=[U1, "bad-uuid"]),
            lambda db=db: W13Document.objects.using(db)
            .annotate(d=Coalesce("folder__parent__due_date", "folder__due_date"))
            .filter(d="not-a-date"),
            lambda db=db: W13Document.objects.using(db)
            .annotate(b=Coalesce("folder__parent__budget", "folder__budget"))
            .filter(b="not-a-decimal"),
        ]:
            with pytest.raises(ValidationError) as stock_exc:
                list(invalid_fn())
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                with pytest.raises(ValidationError) as native_exc:
                    list(invalid_fn())
                assert stochelo.get_telemetry().fallback_executions == 0
            assert native_exc.value.messages == stock_exc.value.messages


def test_select_for_update_of_with_values_and_values_list(all_db_aliases):
    aliases, pg_aliases = all_db_aliases

    # SQLite and unified SQLite: no-op parity with 0 fallbacks
    for db in aliases:
        if connections[db].vendor != "sqlite":
            continue
        for fn in [
            lambda db=db: list(
                W13Book.objects.using(db).select_for_update(of=("self",)).values("pk", "title")
            ),
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(no_key=True, of=("self",))
                .order_by("pk")
                .values_list("pk", "title", "author__name")
            ),
        ]:
            _assert_parity_zero_fallback(fn)

    # PostgreSQL 18 and unified PostgreSQL 18: full FOR [NO KEY] UPDATE OF verification
    for db in pg_aliases:
        def _run_in_tx(fn):
            with transaction.atomic(using=db):
                return fn()

        supported_cases = [
            lambda db=db: list(
                W13Book.objects.using(db).select_for_update(of=("self",)).values("pk")
            ),
            lambda db=db: list(
                W13Book.objects.using(db).select_for_update(of=("self",)).values()
            ),
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(of=("self",))
                .values_list("pk", "title")
            ),
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(no_key=True, of=("self",))
                .order_by("pk")
                .values_list("pk", "title", "author__name")
            ),
            # Nullable LEFT OUTER JOIN works on PG18 specifically because OF "table" locks base only
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(no_key=True, skip_locked=True, of=("self",))
                .order_by("pk")
                .values_list("pk", "title", "editor__name")
            ),
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(nowait=True, of=("self",))
                .order_by("pk")
                .values_list("pk", flat=True)
            ),
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(of=("self",))
                .order_by("pk")
                .values_list("pk", "title", named=True)
            ),
            # Self not in selected cols -> Django emits FOR UPDATE without OF (safe on INNER JOIN)
            lambda db=db: list(
                W13Book.objects.using(db)
                .select_for_update(of=("self",))
                .order_by("pk")
                .values("author__name")
            ),
            # Annotation-only values_list -> klass_info is None -> FOR UPDATE without OF
            lambda db=db: list(
                W13Book.objects.using(db)
                .annotate(lbl=Coalesce("title", Value("x")))
                .select_for_update(of=("self",))
                .order_by("pk")
                .values_list("lbl")
            ),
            # ModelIterable locking both base and select_related inner-joined table
            lambda db=db: [
                (b.pk, b.author.name)
                for b in W13Book.objects.using(db)
                .select_related("author")
                .select_for_update(of=("self", "author"))
                .order_by("pk")
            ],
            # exists() clears OF without FieldError (matches Django test_for_update_of_with_exists)
            lambda db=db: W13Book.objects.using(db)
            .select_for_update(of=("self", "author"))
            .exists(),
        ]
        for fn in supported_cases:
            _assert_parity_zero_fallback(lambda fn=fn: _run_in_tx(fn))

        # Verify exact SQL generated on standard PG18 connection
        if db == "w13_pg":
            with stochelo.patch_django(), transaction.atomic(using=db):
                with CaptureQueriesContext(connections[db]) as ctx:
                    list(
                        W13Book.objects.using(db)
                        .select_for_update(no_key=True, of=("self",))
                        .order_by("pk")
                        .values_list("pk", "title", "editor__name")
                    )
            assert any(
                'FOR NO KEY UPDATE OF "stochelo_w13_book"' in q["sql"]
                for q in ctx.captured_queries
            )

        # FieldError parity: values_list() clears select_related, so non-"self" raises FieldError
        for invalid_of in (("self", "author"), ("nonexistent",)):
            with pytest.raises(FieldError) as stock_fe:
                with transaction.atomic(using=db):
                    list(
                        W13Book.objects.using(db)
                        .select_for_update(of=invalid_of)
                        .values_list("pk", "author__name")
                    )
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                with pytest.raises(FieldError) as native_fe:
                    with transaction.atomic(using=db):
                        list(
                            W13Book.objects.using(db)
                            .select_for_update(of=invalid_of)
                            .values_list("pk", "author__name")
                        )
                assert stochelo.get_telemetry().fallback_executions == 0
            assert str(native_fe.value) == str(stock_fe.value)

        # Outer-join nullable lock error parity when base col is NOT selected
        with pytest.raises(NotSupportedError):
            with transaction.atomic(using=db):
                list(
                    W13Book.objects.using(db)
                    .select_for_update(of=("self",))
                    .values("editor__name")
                )
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(NotSupportedError):
                with transaction.atomic(using=db):
                    list(
                        W13Book.objects.using(db)
                        .select_for_update(of=("self",))
                        .values("editor__name")
                    )
            assert stochelo.get_telemetry().fallback_executions == 0

        # TransactionManagementError outside transaction
        with stochelo.patch_django():
            with pytest.raises(TransactionManagementError):
                list(
                    W13Book.objects.using(db)
                    .select_for_update(of=("self",))
                    .values_list("pk")
                )


def test_split_overlapping_mv_joins_chained_filters(all_db_aliases):
    aliases, _ = all_db_aliases
    for db in aliases:
        # Verify strict semantic separation between split vs single filter
        split_labels = _assert_parity_zero_fallback(
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .order_by("id")
                .values_list("label", flat=True)
            )
        )
        single_labels = _assert_parity_zero_fallback(
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha", items__score=20)
                .order_by("id")
                .values_list("label", flat=True)
            )
        )
        assert split_labels == ["split-owner", "single-owner"]
        assert single_labels == ["single-owner"]

        cases = [
            # 3-way chained MV filters
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .filter(items__tier=3)
                .order_by("id")
                .values_list("label", flat=True)
            ),
            # Compound 2nd filter sharing single split alias
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__name="beta", items__score=20)
                .order_by("id")
                .values_list("label", flat=True)
            ),
            # M2M 2-way and 3-way chained filters
            lambda db=db: list(
                W13Item.objects.using(db)
                .filter(tags__name="red")
                .filter(tags__name="blue")
                .order_by("id")
                .values_list("name", flat=True)
            ),
            lambda db=db: list(
                W13Item.objects.using(db)
                .filter(tags__name="red")
                .filter(tags__name="blue")
                .filter(tags__name="green")
                .order_by("id")
                .values_list("name", flat=True)
            ),
            # MV -> FK multi-hop split
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__category__code="c1")
                .filter(items__category__code="c2")
                .order_by("id")
                .values_list("label", flat=True)
            ),
            # Forward FK -> MV split
            lambda db=db: list(
                W13Item.objects.using(db)
                .filter(owner__items__name="alpha")
                .filter(owner__items__score=20)
                .distinct()
                .order_by("id")
                .values_list("name", flat=True)
            ),
            # Independent INNER + LEFT OUTER resolution (isnull=True / OR on 2nd split join)
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score__isnull=True)
                .order_by("id")
                .values_list("label", flat=True)
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(Q(items__score=20) | Q(label="partial-owner"))
                .distinct()
                .order_by("id")
                .values_list("label", flat=True)
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__isnull=True)
                .filter(items__name="alpha")
                .values_list("label", flat=True)
            ),
            # distinct(), count(), exists(), values()
            lambda db=db: W13Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__score=20)
            .count(),
            lambda db=db: W13Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__score=20)
            .distinct()
            .count(),
            lambda db=db: W13Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__score=20)
            .exists(),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .values("id", "label")
                .order_by("id")
            ),
            # Post-split values / order_by / annotate / aggregate (Django reuse_aliases[-1] parity)
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .values("label", "items__name")
                .order_by("id", "items__name")
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .order_by("items__name", "id")
                .values_list("label", flat=True)
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .annotate(c=Count("items"))
                .order_by("id")
                .values_list("label", "c")
            ),
            lambda db=db: W13Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__score=20)
            .aggregate(c=Count("items")),
            # Pre-split values / annotate followed by split filter
            lambda db=db: list(
                W13Owner.objects.using(db)
                .values("label", "items__name")
                .filter(items__score=20)
                .order_by("label", "items__name")
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .annotate(c=Count("items"))
                .filter(items__score=20)
                .order_by("id")
                .values_list("label", "c")
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .annotate(t=F("items__name"))
                .filter(items__score=20, t="alpha")
                .order_by("id")
                .values_list("label", "t")
            ),
            # exclude() antijoin interactions
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .exclude(items__tier=9)
                .order_by("id")
                .values_list("label", flat=True)
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .exclude(items__tier=9)
                .filter(items__name="alpha")
                .filter(items__score=20)
                .order_by("id")
                .values_list("label", flat=True)
            ),
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(items__name="alpha")
                .filter(~Q(items__tier=9))
                .order_by("id")
                .values_list("label", flat=True)
            ),
            # Correlated Exists subquery with split MV joins inside
            lambda db=db: list(
                W13Owner.objects.using(db)
                .filter(
                    Exists(
                        W13Item.objects.using(db)
                        .filter(owner_id=OuterRef("pk"))
                        .filter(tags__name="red")
                        .filter(tags__name="blue")
                    )
                )
                .order_by("id")
                .values_list("label", flat=True)
            ),
        ]
        for fn in cases:
            _assert_parity_zero_fallback(fn)

        # Sticky filter contrast: sticky reuses same MV alias, non-sticky splits
        def _sticky_query(db=db):
            qs = W13Owner.objects.using(db).all()
            qs._sticky_filter = True
            return list(
                qs.filter(items__name="alpha")
                .filter(items__score=20)
                .order_by("id")
                .values_list("label", flat=True)
            )

        stock_sticky = _sticky_query()
        with stochelo.patch_django():
            native_sticky = _sticky_query()
        assert native_sticky == stock_sticky == ["single-owner"]

        # Branch isolation: cloning off a shared MV base must not mutate sibling querysets
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            base = W13Owner.objects.using(db).filter(items__name="alpha")
            branch_a = base.filter(items__score=20)
            branch_b = base.filter(items__score=10)
            res_a = list(branch_a.order_by("id").values_list("label", flat=True))
            res_b = list(branch_b.order_by("id").values_list("label", flat=True))
            res_base = list(base.order_by("id").values_list("label", flat=True))
            snap = stochelo.get_telemetry()
            assert res_a == ["split-owner", "single-owner"]
            assert res_b == ["partial-owner"]
            assert res_base == ["split-owner", "single-owner", "partial-owner"]
            assert snap.fallback_executions == 0
