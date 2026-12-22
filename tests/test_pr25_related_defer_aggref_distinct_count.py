import datetime
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pr25-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import NotSupportedError, connections, models
from django.db.models import (
    Case,
    Count,
    F,
    FilteredRelation,
    IntegerField,
    Max,
    Q,
    Value,
    When,
)
from django.db.models.functions import Coalesce, NullIf
import pytest

import stochelo


class Pr25Org(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=64, default="us")
    secret = models.TextField(default="hidden")
    tier = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_org"


class Pr25Author(models.Model):
    name = models.CharField(max_length=64)
    bio = models.TextField(default="bio_default")
    rating = models.IntegerField(default=5)
    org = models.ForeignKey(Pr25Org, on_delete=models.CASCADE, null=True, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_author"


class Pr25Profile(models.Model):
    author = models.OneToOneField(Pr25Author, on_delete=models.CASCADE, related_name="profile")
    handle = models.CharField(max_length=64)
    extra = models.TextField(default="extra_default")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_profile"


class Pr25Tag(models.Model):
    label = models.CharField(max_length=64, default="tag")
    status = models.CharField(max_length=32, null=True, default="active")
    deleted_at = models.DateTimeField(null=True, default=None)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_tag"


class Pr25Book(models.Model):
    title = models.CharField(max_length=64)
    kind = models.CharField(max_length=32, null=True)
    notes = models.TextField(default="notes_default")
    score = models.IntegerField(default=10)
    created = models.DateTimeField()
    author = models.ForeignKey(
        Pr25Author, on_delete=models.CASCADE, null=True, related_name="books"
    )
    tags = models.ManyToManyField(Pr25Tag, related_name="books")
    linked_tags = models.ManyToManyField(
        Pr25Tag, through="Pr25BookLink", related_name="linked_books"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_book"


class Pr25BookLink(models.Model):
    book = models.ForeignKey(Pr25Book, on_delete=models.CASCADE, related_name="book_links")
    tag = models.ForeignKey(Pr25Tag, on_delete=models.CASCADE, related_name="book_links")
    weight = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_book_link"


class Pr25Step(models.Model):
    book = models.ForeignKey(Pr25Book, on_delete=models.CASCADE, related_name="steps")
    kind = models.CharField(max_length=32, default="go")
    val = models.IntegerField(null=True)
    updated = models.DateTimeField(null=True)
    status = models.CharField(max_length=32, null=True, default="active")
    deleted_at = models.DateTimeField(null=True, default=None)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_step"


class Pr25RequiredBook(models.Model):
    title = models.CharField(max_length=64)
    notes = models.TextField(default="req_notes")
    author = models.ForeignKey(Pr25Author, on_delete=models.CASCADE, related_name="req_books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr25_req_book"


PR25_MODELS = (
    Pr25Org,
    Pr25Author,
    Pr25Profile,
    Pr25Tag,
    Pr25Book,
    Pr25BookLink,
    Pr25Step,
    Pr25RequiredBook,
)

PR25_DROP_TABLES = (
    "stochelo_pr25_req_book",
    "stochelo_pr25_step",
    "stochelo_pr25_book_link",
    "stochelo_pr25_book_tags",
    "stochelo_pr25_book",
    "stochelo_pr25_tag",
    "stochelo_pr25_profile",
    "stochelo_pr25_author",
    "stochelo_pr25_org",
)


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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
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


def _pg_reachable() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER") or None,
            password=os.environ.get("PGPASSWORD") or None,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _setup_schema_and_seed(alias: str) -> dict[str, int]:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for table in PR25_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}"' + (" CASCADE" if is_pg else ""))
    with conn.schema_editor() as se:
        for model in PR25_MODELS:
            se.create_model(model)

    t0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2026, 1, 2, 0, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 1, 3, 0, 0, tzinfo=datetime.timezone.utc)
    t3 = datetime.datetime(2026, 1, 4, 0, 0, tzinfo=datetime.timezone.utc)

    o1 = Pr25Org.objects.using(alias).create(name="North", region="eu", secret="sec_north", tier=3)
    o2 = Pr25Org.objects.using(alias).create(name="South", region="ap", secret="sec_south", tier=1)

    a1 = Pr25Author.objects.using(alias).create(name="Alice", bio="alice bio", rating=9, org=o1)
    a2 = Pr25Author.objects.using(alias).create(name="Bob", bio="bob bio", rating=6, org=o2)
    a3 = Pr25Author.objects.using(alias).create(name="Cara", bio="cara bio", rating=4, org=None)

    Pr25Profile.objects.using(alias).create(author=a1, handle="@alice", extra="ex_alice")
    Pr25Profile.objects.using(alias).create(author=a3, handle="@cara", extra="ex_cara")

    tg_active = Pr25Tag.objects.using(alias).create(label="t1", status="active", deleted_at=None)
    tg_removed = Pr25Tag.objects.using(alias).create(label="t2", status="removed", deleted_at=None)
    tg_null_status = Pr25Tag.objects.using(alias).create(label="t3", status=None, deleted_at=None)
    tg_deleted = Pr25Tag.objects.using(alias).create(label="t4", status="active", deleted_at=t0)
    tg_active2 = Pr25Tag.objects.using(alias).create(label="t5", status="active", deleted_at=None)

    b1 = Pr25Book.objects.using(alias).create(
        title="B1", kind="x", notes="notes_b1", score=5, created=t0, author=a1
    )
    b2 = Pr25Book.objects.using(alias).create(
        title="B2", kind="x", notes="notes_b2", score=20, created=t1, author=a1
    )
    b3 = Pr25Book.objects.using(alias).create(
        title="B3", kind="y", notes="notes_b3", score=15, created=t2, author=a2
    )
    b4 = Pr25Book.objects.using(alias).create(
        title="B4", kind="z", notes="notes_b4", score=1, created=t0, author=a3
    )
    b5 = Pr25Book.objects.using(alias).create(
        title="B5", kind=None, notes="notes_b5", score=30, created=t1, author=None
    )
    b6 = Pr25Book.objects.using(alias).create(
        title="B6", kind=None, notes="notes_b6", score=30, created=t2, author=None
    )

    # b1: active + removed (total=2, kept=1) -> kept
    b1.tags.add(tg_active, tg_removed)
    # b2: only removed (total=1, kept=0) -> excluded by ~(total > 0 & kept == 0)
    b2.tags.add(tg_removed)
    # b3: NULL status + deleted (total=1, kept=1 because ~Q(status="removed") retains NULL) -> kept
    b3.tags.add(tg_null_status, tg_deleted)
    # b4: only deleted (total=0, kept=0) -> kept
    b4.tags.add(tg_deleted)
    # b5: no tags at all (total=0, kept=0) -> kept
    # b6: two active + removed (total=3, kept=2) -> kept
    b6.tags.add(tg_active, tg_active2, tg_removed)

    for book, tag in (
        (b1, tg_active),
        (b1, tg_removed),
        (b2, tg_removed),
        (b3, tg_null_status),
        (b3, tg_deleted),
        (b4, tg_deleted),
        (b6, tg_active),
        (b6, tg_active2),
        (b6, tg_removed),
    ):
        Pr25BookLink.objects.using(alias).create(book=book, tag=tag, weight=1)

    Pr25Step.objects.using(alias).create(
        book=b1, kind="go", val=100, updated=t3, status="active", deleted_at=None
    )
    Pr25Step.objects.using(alias).create(
        book=b1, kind="skip", val=40, updated=t2, status="removed", deleted_at=None
    )
    Pr25Step.objects.using(alias).create(
        book=b2, kind="skip", val=200, updated=t3, status="removed", deleted_at=None
    )
    Pr25Step.objects.using(alias).create(
        book=b3, kind="go", val=None, updated=t1, status=None, deleted_at=None
    )
    Pr25Step.objects.using(alias).create(
        book=b4, kind="go", val=10, updated=None, status="active", deleted_at=t0
    )

    Pr25RequiredBook.objects.using(alias).create(title="RB1", notes="rn1", author=a1)
    Pr25RequiredBook.objects.using(alias).create(title="RB2", notes="rn2", author=a2)

    return {"b1": b1.id, "b2": b2.id, "b3": b3.id, "b4": b4.id, "b5": b5.id, "b6": b6.id}


def _teardown_tables(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for table in PR25_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}"' + (" CASCADE" if is_pg else ""))


@pytest.fixture(scope="module")
def sqlite_db():
    _setup_schema_and_seed("default")
    yield "default"
    _teardown_tables("default")


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "pr25_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _setup_schema_and_seed(alias)
    yield alias
    stochelo.close_direct_connections()
    _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    if not _pg_reachable():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "pr25_pg_std"
    _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
    _setup_schema_and_seed(alias)
    yield alias
    _teardown_tables(alias)
    _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db():
    if not _pg_reachable():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "pr25_pg_unified"
    _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    _setup_schema_and_seed(alias)
    yield alias
    _teardown_tables(alias)
    stochelo.close_direct_connections()
    _unregister_alias(alias)


def _snapshot_books(books):
    out = []
    for b in books:
        fc = b._state.fields_cache
        a_present = "author" in fc
        a_obj = fc.get("author")
        a_def = sorted(a_obj.get_deferred_fields()) if a_obj is not None else None
        a_vals = (
            {k: v for k, v in a_obj.__dict__.items() if k != "_state"}
            if a_obj is not None
            else None
        )
        o_present = False
        o_def = None
        o_vals = None
        if a_obj is not None and "org" in a_obj._state.fields_cache:
            o_present = True
            o_obj = a_obj._state.fields_cache["org"]
            if o_obj is not None:
                o_def = sorted(o_obj.get_deferred_fields())
                o_vals = {k: v for k, v in o_obj.__dict__.items() if k != "_state"}
        b_vals = {k: v for k, v in b.__dict__.items() if k != "_state"}
        out.append(
            (
                b.id,
                sorted(b.get_deferred_fields()),
                b_vals,
                a_present,
                a_def,
                a_vals,
                o_present,
                o_def,
                o_vals,
            )
        )
    return out


def _snapshot_authors(authors):
    out = []
    for a in authors:
        fc = a._state.fields_cache
        p_present = "profile" in fc
        p_obj = fc.get("profile")
        p_def = sorted(p_obj.get_deferred_fields()) if p_obj is not None else None
        p_vals = (
            {k: v for k, v in p_obj.__dict__.items() if k != "_state"}
            if p_obj is not None
            else None
        )
        a_vals = {k: v for k, v in a.__dict__.items() if k != "_state"}
        out.append((a.id, sorted(a.get_deferred_fields()), a_vals, p_present, p_def, p_vals))
    return out


def _assert_equiv(
    alias: str,
    fn,
    *,
    use_direct_driver: bool = False,
    expect_wire: bool = False,
    expect_error: type[BaseException] | None = None,
):
    stochelo.uninstall()
    stochelo.disable_direct_driver()

    stock_err = None
    stock_val = None
    try:
        stock_val = fn(alias)
    except Exception as exc:
        stock_err = (type(exc), str(exc))

    stochelo.install()
    if use_direct_driver:
        stochelo.enable_direct_driver()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    native_err = None
    native_val = None
    try:
        native_val = fn(alias)
    except Exception as exc:
        native_err = (type(exc), str(exc))
    tel = stochelo.get_telemetry()
    wt = stochelo.get_wire_telemetry()
    stochelo.disable_direct_driver()
    stochelo.uninstall()

    if expect_error is not None:
        assert stock_err is not None and issubclass(stock_err[0], expect_error), (
            f"Expected stock {expect_error.__name__}, got val={stock_val!r} err={stock_err!r}"
        )
        assert native_err is not None and native_err[0] is stock_err[0], (
            f"Error type mismatch: stock={stock_err!r} native={native_err!r}"
        )
        assert native_err[1] == stock_err[1], (
            f"Error message mismatch: stock={stock_err[1]!r} native={native_err[1]!r}"
        )
    else:
        assert stock_err is None, f"Unexpected stock error: {stock_err!r}"
        assert native_err is None, f"Unexpected native error: {native_err!r}"
        assert native_val == stock_val, f"Mismatch:\n  stock ={stock_val!r}\n  native={native_val!r}"

    assert tel.fallback_executions == 0, f"Unexpected fallback executions: {tel}"
    if expect_wire and use_direct_driver and expect_error is None:
        assert wt.direct_wire_executions > 0, f"Expected direct wire execution: {wt}"
        assert wt.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wt}"
    return native_val


def _run_related_defer_suite(alias: str, *, use_direct_driver: bool = False) -> None:
    book_cases = [
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .defer("author__bio", "notes")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .defer("author__org__secret")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("id", "author_id", "author__id", "author__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("title", "author__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("title", "author__org__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("title", "author")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("title", "author__org")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("author__org", "author__org__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .only("author__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .defer("author__bio")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .defer("author__org")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("author__org__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .defer("author", "author__bio")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .defer("author__bio")
                .defer("notes")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("title", "author__name")
                .only("notes", "author__bio")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .defer("author__bio")
                .only("title", "author__bio", "author__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("title", "author__name", "author__bio")
                .defer("author__bio")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("author__name")
                .defer("author__name")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .defer("author__bio")
                .defer(None)
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author")
                .only("title", "author__name")
                .defer(None)
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .only("title", "author__name")
                .select_related("author")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .defer("author__bio", "notes")
                .order_by("id")
                .iterator(chunk_size=2)
            )
        ),
        lambda db: _snapshot_books(
            list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("title", "author__org__name")
                .order_by("id")
                .iterator(chunk_size=2)
            )
        ),
        lambda db: [
            (
                b.id,
                b.step_cnt,
                sorted(b.get_deferred_fields()),
                sorted(b._state.fields_cache["author"].get_deferred_fields())
                if b._state.fields_cache.get("author") is not None
                else None,
            )
            for b in Pr25Book.objects.using(db)
            .select_related("author")
            .defer("notes", "author__bio")
            .annotate(step_cnt=Count("steps"))
            .order_by("id")
        ],
    ]
    for idx, fn in enumerate(book_cases):
        expect_wire = use_direct_driver and idx < 21
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver, expect_wire=expect_wire)

    # Reverse OneToOne + unrestricted select_related()
    for fn in (
        lambda db: _snapshot_authors(
            list(
                Pr25Author.objects.using(db)
                .select_related("profile")
                .defer("profile__extra", "bio")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_authors(
            list(
                Pr25Author.objects.using(db)
                .select_related("profile")
                .only("name", "profile__handle")
                .order_by("id")
            )
        ),
        lambda db: _snapshot_authors(
            list(
                Pr25Author.objects.using(db)
                .select_related("profile")
                .only("name", "profile")
                .order_by("id")
            )
        ),
        lambda db: [
            (
                rb.id,
                sorted(rb.get_deferred_fields()),
                sorted(rb._state.fields_cache["author"].get_deferred_fields()),
            )
            for rb in Pr25RequiredBook.objects.using(db)
            .select_related()
            .only("title")
            .order_by("id")
        ],
        lambda db: [
            (
                rb.id,
                sorted(rb.get_deferred_fields()),
                sorted(rb._state.fields_cache["author"].get_deferred_fields()),
            )
            for rb in Pr25RequiredBook.objects.using(db)
            .select_related()
            .defer("author__bio")
            .order_by("id")
        ],
    ):
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver, expect_wire=use_direct_driver)

    # Exact FieldError / FieldDoesNotExist parity natively (0 fallbacks)
    error_cases = [
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").only("id", "title")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").defer("author")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").defer("author_id")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .only("title", "author__name")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db)
                .select_related("author", "author__org")
                .defer("author__org")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Author.objects.using(db).select_related("profile").only("name")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Author.objects.using(db).select_related("profile").defer("profile")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").defer("title__sub")
            ),
        ),
        (
            FieldError,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").only("title__sub")
            ),
        ),
        (
            FieldDoesNotExist,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").defer("author__nonexistent")
            ),
        ),
        (
            FieldDoesNotExist,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").only("author__nonexistent")
            ),
        ),
        (
            FieldDoesNotExist,
            lambda db: list(Pr25Book.objects.using(db).defer("pk")),
        ),
        (
            FieldDoesNotExist,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").defer("author__pk")
            ),
        ),
        (
            FieldDoesNotExist,
            lambda db: list(
                Pr25Book.objects.using(db).select_related("author").only("author__pk")
            ),
        ),
    ]
    for err_cls, fn in error_cases:
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver, expect_error=err_cls)

    # Lazy loading deferred attributes on hydrated 1st-hop and 2nd-hop related models
    stochelo.install()
    if use_direct_driver:
        stochelo.enable_direct_driver()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    try:
        rows = list(
            Pr25Book.objects.using(alias)
            .select_related("author", "author__org")
            .only("title", "author__org__name")
            .order_by("id")
        )
        tel = stochelo.get_telemetry()
        wt = stochelo.get_wire_telemetry()
        assert tel.fallback_executions == 0
        if use_direct_driver:
            assert wt.direct_wire_executions > 0
            assert wt.direct_wire_fallbacks == 0
        b0 = rows[0]
        assert sorted(b0.get_deferred_fields()) == ["created", "kind", "notes", "score"]
        assert sorted(b0.author.get_deferred_fields()) == ["bio", "name", "rating"]
        assert sorted(b0.author.org.get_deferred_fields()) == ["region", "secret", "tier"]
        assert b0.author.bio == "alice bio"
        assert "bio" not in b0.author.get_deferred_fields()
        assert b0.author.org.secret == "sec_north"
        assert "secret" not in b0.author.org.get_deferred_fields()
        assert b0.notes == "notes_b1"
        assert "notes" not in b0.get_deferred_fields()
    finally:
        stochelo.disable_direct_driver()
        stochelo.uninstall()


def _run_distinct_count_suite(alias: str, *, use_direct_driver: bool = False) -> None:
    is_pg = connections[alias].vendor == "postgresql"

    # Empty short-circuits return 0 on BOTH SQLite and PostgreSQL
    for fn in (
        lambda db: Pr25Book.objects.using(db).none().distinct("kind").count(),
        lambda db: Pr25Book.objects.using(db).filter(id__in=[]).distinct("kind").count(),
        lambda db: Pr25Book.objects.using(db).distinct("kind")[0:0].count(),
    ):
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver)

    if not is_pg:
        for fn in (
            lambda db: Pr25Book.objects.using(db).distinct("kind").count(),
            lambda db: Pr25Book.objects.using(db).distinct("author__name").count(),
            lambda db: Pr25Book.objects.using(db).distinct("kind").filter(score__gte=10).count(),
            lambda db: Pr25Book.objects.using(db).order_by("kind", "-id").distinct("kind").count(),
            lambda db: Pr25Book.objects.using(db)
            .annotate(s2=F("score") + 1)
            .order_by("s2")
            .distinct("s2")
            .count(),
        ):
            _assert_equiv(
                alias,
                fn,
                use_direct_driver=use_direct_driver,
                expect_error=NotSupportedError,
            )
        return

    pg_cases = [
        lambda db: Pr25Book.objects.using(db).distinct("kind").count(),
        lambda db: Pr25Book.objects.using(db).distinct("kind", "score").count(),
        lambda db: Pr25Book.objects.using(db).distinct("author__name").count(),
        lambda db: Pr25Book.objects.using(db).distinct("author__org__name").count(),
        lambda db: Pr25Book.objects.using(db).distinct("author__id").count(),
        lambda db: Pr25Book.objects.using(db).distinct("steps__kind").count(),
        lambda db: Pr25Book.objects.using(db).distinct("kind").filter(score__gte=10).count(),
        lambda db: Pr25Book.objects.using(db).filter(score__gt=999).distinct("kind").count(),
        lambda db: Pr25Book.objects.using(db).order_by("kind", "-id").distinct("kind").count(),
        lambda db: Pr25Book.objects.using(db).distinct("kind").order_by("kind", "-id").count(),
        lambda db: Pr25Book.objects.using(db).order_by("kind", "-id").distinct("kind")[:2].count(),
        lambda db: Pr25Book.objects.using(db).order_by("kind", "-id").distinct("kind")[1:3].count(),
        lambda db: Pr25Book.objects.using(db)
        .filter(kind__isnull=True)
        .distinct("kind")
        .count(),
        lambda db: Pr25Book.objects.using(db)
        .annotate(s2=F("score") + 1)
        .order_by("kind", "-s2")
        .distinct("kind")
        .count(),
        lambda db: Pr25Book.objects.using(db)
        .annotate(k=F("kind"))
        .order_by("k")
        .distinct("k")
        .count(),
        lambda db: Pr25Book.objects.using(db)
        .annotate(s2=F("score") + 1)
        .order_by("s2")
        .distinct("s2")
        .count(),
        lambda db: Pr25Book.objects.using(db)
        .values("kind")
        .distinct("kind")
        .count(),
        lambda db: Pr25Book.objects.using(db)
        .select_related("author")
        .order_by("author__name", "-id")
        .distinct("author__name")
        .count(),
    ]
    for fn in pg_cases:
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver, expect_wire=use_direct_driver)

    _assert_equiv(
        alias,
        lambda db: Pr25Book.objects.using(db)
        .annotate(c=Count("steps"))
        .distinct("kind")
        .count(),
        use_direct_driver=use_direct_driver,
        expect_error=NotImplementedError,
    )


def _run_aggref_and_m2m_having_suite(alias: str, *, use_direct_driver: bool = False) -> None:
    cases = [
        # 3a: Coalesce / FilteredRelation / Case / NullIf / arithmetic / order_by / values
        lambda db: [
            (b.id, b.agg, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(v=Coalesce("agg", "score"))
            .order_by("-v", "-id")
        ],
        lambda db: [
            (b.id, b.latest, b.v)
            for b in Pr25Book.objects.using(db)
            .alias(fr=FilteredRelation("steps", condition=Q(steps__kind="go")))
            .annotate(latest=Max("fr__updated"))
            .annotate(v=Coalesce("latest", "created"))
            .order_by("-v", "-id")
        ],
        lambda db: list(
            Pr25Book.objects.using(db)
            .alias(fr=FilteredRelation("steps", condition=Q(steps__kind="go")))
            .annotate(latest=Max("fr__updated"))
            .annotate(v=Coalesce("latest", "created"))
            .order_by("-v", "-id")
            .values("id", "v")
        ),
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .alias(agg=Max("steps__val"))
            .annotate(v=Coalesce("agg", "score"))
            .order_by("-v", "-id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(
                v=Case(
                    When(agg__gt=50, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by("-v", "id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(
                v=Case(
                    When(kind="x", then=F("agg")),
                    default=F("score"),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(
                v=Case(
                    When(Q(agg__gt=50) & Q(kind="x"), then=F("agg") + Value(1)),
                    default=F("score"),
                    output_field=IntegerField(),
                )
            )
            .order_by("-v", "id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(
                v=Case(
                    When(~Q(agg__gt=50), then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(v=NullIf("agg", Value(100)))
            .order_by("id")
        ],
        lambda db: [
            (b.id, b.v)
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(v=(F("agg") - F("score")) * Value(2))
            .order_by("id")
        ],
        lambda db: [
            b.id
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .order_by(Coalesce("agg", "score").desc(), "id")
        ],
        lambda db: list(
            Pr25Book.objects.using(db)
            .values("kind")
            .annotate(agg=Max("steps__val"))
            .annotate(
                v=Case(
                    When(agg__gt=50, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by("kind")
        ),
        lambda db: [
            b.id
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(v=Coalesce("agg", "score"))
            .filter(v__gte=20)
            .order_by("id")
        ],
        lambda db: [
            b.id
            for b in Pr25Book.objects.using(db)
            .annotate(agg=Max("steps__val"))
            .annotate(v=Coalesce("agg", "score"))
            .exclude(v__lt=20)
            .order_by("id")
        ],
        # 3b: Auto M2M, explicit through M2M, and reverse FK Count(..., filter=..., distinct=True)
        # + negated compound HAVING + Case annotation
        lambda db: [
            (b.id, b.total, b.kept, b.ord)
            for b in Pr25Book.objects.using(db)
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .annotate(
                ord=Case(
                    When(kind__in=["x", "z"], then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
        ],
        lambda db: [
            (b.id, b.total, b.kept, b.ord)
            for b in Pr25Book.objects.using(db)
            .annotate(
                total=Count(
                    "linked_tags", filter=Q(linked_tags__deleted_at__isnull=True), distinct=True
                ),
                kept=Count(
                    "linked_tags",
                    filter=Q(linked_tags__deleted_at__isnull=True)
                    & ~Q(linked_tags__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .annotate(
                ord=Case(
                    When(kind__in=["x", "z"], then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
        ],
        lambda db: [
            (b.id, b.total, b.kept, b.ord)
            for b in Pr25Book.objects.using(db)
            .annotate(
                total=Count("steps", filter=Q(steps__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "steps",
                    filter=Q(steps__deleted_at__isnull=True) & ~Q(steps__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .annotate(
                ord=Case(
                    When(kind__in=["x", "z"], then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
        ],
        lambda db: [
            (b.id, b.total, b.kept)
            for b in Pr25Book.objects.using(db)
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .filter(~(Q(total__gt=0) & Q(kept=0)))
            .order_by("id")
        ],
        lambda db: [
            (b.id, b.total, b.ord)
            for b in Pr25Book.objects.using(db)
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
            )
            .annotate(
                ord=Case(
                    When(author__name="Alice", then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
        ],
        lambda db: list(
            Pr25Book.objects.using(db)
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .annotate(
                ord=Case(
                    When(kind__in=[], then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
            .values_list("id", flat=True)
        ),
        lambda db: [
            (b.id, b.total)
            for b in Pr25Book.objects.using(db)
            .annotate(total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True))
            .exclude(Q(kind="x") & Q(total__gt=1))
            .order_by("id")
        ],
        lambda db: [
            (b.id, b.title, b.total)
            for b in Pr25Book.objects.using(db)
            .annotate(total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True))
            .filter(Q(title="b1") | (Q(title="b2") & Q(total=99)))
            .order_by("id")
        ],
        lambda db: Pr25Book.objects.using(db)
        .annotate(
            total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
            kept=Count(
                "tags",
                filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                distinct=True,
            ),
        )
        .exclude(Q(total__gt=0) & Q(kept=0))
        .count(),
        lambda db: list(
            Pr25Book.objects.using(db)
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .annotate(
                ord=Case(
                    When(kind__in=["x", "z"], then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("ord", "id")
            .values("id", "total", "kept", "ord")
        ),
        lambda db: [
            (
                b.id,
                b.total,
                b.kept,
                sorted(b.get_deferred_fields()),
                sorted(b._state.fields_cache["author"].get_deferred_fields())
                if b._state.fields_cache.get("author") is not None
                else None,
            )
            for b in Pr25Book.objects.using(db)
            .select_related("author")
            .defer("notes", "author__bio")
            .annotate(
                total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .exclude(Q(total__gt=0) & Q(kept=0))
            .order_by("id")
        ],
    ]
    for fn in cases:
        _assert_equiv(alias, fn, use_direct_driver=use_direct_driver, expect_wire=use_direct_driver)


def test_pr25_related_defer_sqlite(sqlite_db):
    _run_related_defer_suite(sqlite_db, use_direct_driver=False)


def test_pr25_related_defer_sqlite_unified(sqlite_unified_db):
    _run_related_defer_suite(sqlite_unified_db, use_direct_driver=True)


def test_pr25_related_defer_postgres(pg_db):
    _run_related_defer_suite(pg_db, use_direct_driver=False)


def test_pr25_related_defer_postgres_unified(pg_unified_db):
    _run_related_defer_suite(pg_unified_db, use_direct_driver=True)


def test_pr25_distinct_count_sqlite(sqlite_db):
    _run_distinct_count_suite(sqlite_db, use_direct_driver=False)


def test_pr25_distinct_count_sqlite_unified(sqlite_unified_db):
    _run_distinct_count_suite(sqlite_unified_db, use_direct_driver=True)


def test_pr25_distinct_count_postgres(pg_db):
    _run_distinct_count_suite(pg_db, use_direct_driver=False)


def test_pr25_distinct_count_postgres_unified(pg_unified_db):
    _run_distinct_count_suite(pg_unified_db, use_direct_driver=True)


def test_pr25_aggref_and_m2m_having_sqlite(sqlite_db):
    _run_aggref_and_m2m_having_suite(sqlite_db, use_direct_driver=False)


def test_pr25_aggref_and_m2m_having_sqlite_unified(sqlite_unified_db):
    _run_aggref_and_m2m_having_suite(sqlite_unified_db, use_direct_driver=True)


def test_pr25_aggref_and_m2m_having_postgres(pg_db):
    _run_aggref_and_m2m_having_suite(pg_db, use_direct_driver=False)


def test_pr25_aggref_and_m2m_having_postgres_unified(pg_unified_db):
    _run_aggref_and_m2m_having_suite(pg_unified_db, use_direct_driver=True)
