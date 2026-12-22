import datetime
from decimal import Decimal
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pr14-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import DatabaseError, connections, models
from django.db.models import Count, Exists, F, FilteredRelation, OuterRef, Q, Subquery, Sum, Value
import pytest

import stochelo


class Pr14Workspace(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, unique=True)
    slug = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_workspace"


class Pr14Account(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, unique=True)
    handle = models.CharField(max_length=64)
    tier = models.CharField(max_length=32, default="standard")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_account"


class Pr14Profile(models.Model):
    label = models.CharField(max_length=64)
    workspace = models.ForeignKey(
        Pr14Workspace, on_delete=models.CASCADE, related_name="profiles"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_profile"


class Pr14Member(models.Model):
    name = models.CharField(max_length=64)
    active_profile = models.ForeignKey(
        Pr14Profile,
        null=True,
        on_delete=models.SET_NULL,
        related_name="members",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_member"


class Pr14Summary(models.Model):
    profile = models.ForeignKey(
        Pr14Profile, on_delete=models.CASCADE, related_name="summaries"
    )
    option_uid = models.UUIDField()
    total = models.DecimalField(max_digits=10, decimal_places=2)
    notes = models.CharField(max_length=128, null=True)
    recorded_on = models.DateField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_summary"


class Pr14Author(models.Model):
    name = models.CharField(max_length=64)
    tier = models.CharField(max_length=32, default="regular")
    favorite_books = models.ManyToManyField(
        "Pr14Book", related_name="admirers"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_author"


class Pr14Book(models.Model):
    author = models.ForeignKey(
        Pr14Author, on_delete=models.CASCADE, related_name="books"
    )
    coauthor = models.ForeignKey(
        Pr14Author,
        null=True,
        on_delete=models.SET_NULL,
        related_name="coauthored_books",
    )
    title = models.CharField(max_length=128)
    year = models.IntegerField()
    pages = models.IntegerField(default=100)
    featured = models.BooleanField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_book"


class Pr14Review(models.Model):
    book = models.ForeignKey(
        Pr14Book, on_delete=models.CASCADE, related_name="reviews"
    )
    rating = models.IntegerField()
    verified = models.BooleanField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_review"


class Pr14Batch(models.Model):
    workspace = models.ForeignKey(
        Pr14Workspace, on_delete=models.CASCADE, related_name="batches"
    )
    created_by = models.ForeignKey(
        Pr14Account, on_delete=models.CASCADE, related_name="batches"
    )
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_batch"


class Pr14Document(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, unique=True)
    batch = models.ForeignKey(
        Pr14Batch, on_delete=models.CASCADE, related_name="documents"
    )
    status = models.CharField(max_length=32)
    revision = models.IntegerField(default=1)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_document"


class Pr14Ticket(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, unique=True)
    workspace = models.ForeignKey(
        Pr14Workspace, on_delete=models.CASCADE, related_name="tickets"
    )
    assignee = models.ForeignKey(
        Pr14Account, on_delete=models.CASCADE, related_name="tickets"
    )
    status = models.CharField(max_length=32)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_ticket"


class Pr14AuditEntry(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, unique=True)
    workspace = models.ForeignKey(
        Pr14Workspace, on_delete=models.CASCADE, related_name="audit_entries"
    )
    actor = models.ForeignKey(
        Pr14Account, on_delete=models.CASCADE, related_name="audit_entries"
    )
    status = models.CharField(max_length=32)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_audit_entry"


class Pr14OrderedItem(models.Model):
    workspace = models.ForeignKey(
        Pr14Workspace, on_delete=models.CASCADE, related_name="ordered_items"
    )
    code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr14_ordered_item"
        ordering = ["workspace__slug", "id"]


PR14_MODELS = (
    Pr14Workspace,
    Pr14Account,
    Pr14Profile,
    Pr14Member,
    Pr14Summary,
    Pr14Author,
    Pr14Book,
    Pr14Review,
    Pr14Batch,
    Pr14Document,
    Pr14Ticket,
    Pr14AuditEntry,
    Pr14OrderedItem,
)

PR14_DROP_TABLES = (
    "stochelo_pr14_ordered_item",
    "stochelo_pr14_audit_entry",
    "stochelo_pr14_ticket",
    "stochelo_pr14_document",
    "stochelo_pr14_batch",
    "stochelo_pr14_review",
    "stochelo_pr14_author_favorite_books",
    "stochelo_pr14_book",
    "stochelo_pr14_author",
    "stochelo_pr14_summary",
    "stochelo_pr14_member",
    "stochelo_pr14_profile",
    "stochelo_pr14_account",
    "stochelo_pr14_workspace",
)

OPT_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
OPT_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
OPT_EMPTY = uuid.UUID("99999999-9999-4999-8999-999999999999")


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


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in PR14_MODELS:
            ed.create_model(mdl)


def _seed_pr14_data(alias: str) -> dict:
    ws1 = Pr14Workspace.objects.using(alias).create(
        uid=uuid.UUID("aaaa0001-0000-4000-8000-000000000001"), slug="west"
    )
    ws2 = Pr14Workspace.objects.using(alias).create(
        uid=uuid.UUID("aaaa0002-0000-4000-8000-000000000002"), slug="east"
    )
    acc1 = Pr14Account.objects.using(alias).create(
        uid=uuid.UUID("bbbb0001-0000-4000-8000-000000000001"), handle="ada"
    )
    acc2 = Pr14Account.objects.using(alias).create(
        uid=uuid.UUID("bbbb0002-0000-4000-8000-000000000002"), handle="grace"
    )

    p1 = Pr14Profile.objects.using(alias).create(label="P1", workspace=ws1)
    p2 = Pr14Profile.objects.using(alias).create(label="P2", workspace=ws2)
    m1 = Pr14Member.objects.using(alias).create(name="M1", active_profile=p1)
    m2 = Pr14Member.objects.using(alias).create(name="M2", active_profile=p2)
    m3 = Pr14Member.objects.using(alias).create(name="M3", active_profile=None)

    Pr14Summary.objects.using(alias).create(
        profile=p1,
        option_uid=OPT_A,
        total=Decimal("125.50"),
        notes="p1-opt-a",
        recorded_on=datetime.date(2025, 2, 1),
    )
    Pr14Summary.objects.using(alias).create(
        profile=p1,
        option_uid=OPT_B,
        total=Decimal("40.00"),
        notes="p1-opt-b",
        recorded_on=datetime.date(2025, 3, 1),
    )
    Pr14Summary.objects.using(alias).create(
        profile=p2,
        option_uid=OPT_B,
        total=Decimal("99.95"),
        notes="p2-opt-b",
        recorded_on=datetime.date(2025, 4, 1),
    )

    a1 = Pr14Author.objects.using(alias).create(name="Alice")
    a2 = Pr14Author.objects.using(alias).create(name="Bob")
    a3 = Pr14Author.objects.using(alias).create(name="Cara")

    b1 = Pr14Book.objects.using(alias).create(
        author=a1, coauthor=a2, title="Rust Guide", year=2024, pages=300, featured=True
    )
    b2 = Pr14Book.objects.using(alias).create(
        author=a1, coauthor=None, title="SQL Proofs", year=2025, pages=220, featured=False
    )
    b3 = Pr14Book.objects.using(alias).create(
        author=a1, coauthor=None, title="Old Manual", year=2019, pages=180, featured=False
    )
    b4 = Pr14Book.objects.using(alias).create(
        author=a2, coauthor=a1, title="Legacy Notes", year=2020, pages=150, featured=True
    )
    b5 = Pr14Book.objects.using(alias).create(
        author=a2, coauthor=None, title="Archive", year=2018, pages=90, featured=False
    )

    a1.favorite_books.add(b4, b5)
    a2.favorite_books.add(b1)

    Pr14Review.objects.using(alias).create(book=b1, rating=5, verified=True)
    Pr14Review.objects.using(alias).create(book=b1, rating=4, verified=False)
    Pr14Review.objects.using(alias).create(book=b2, rating=5, verified=True)
    Pr14Review.objects.using(alias).create(book=b4, rating=3, verified=True)

    batch1 = Pr14Batch.objects.using(alias).create(
        workspace=ws1, created_by=acc1, label="west-ada"
    )
    batch2 = Pr14Batch.objects.using(alias).create(
        workspace=ws1, created_by=acc2, label="west-grace"
    )
    batch3 = Pr14Batch.objects.using(alias).create(
        workspace=ws2, created_by=acc1, label="east-ada"
    )

    Pr14Document.objects.using(alias).create(
        uid=uuid.UUID("cccc0001-0000-4000-8000-000000000001"),
        batch=batch1,
        status="reserved",
        revision=1,
        amount=Decimal("10.00"),
    )
    Pr14Document.objects.using(alias).create(
        uid=uuid.UUID("cccc0002-0000-4000-8000-000000000002"),
        batch=batch1,
        status="reserved",
        revision=2,
        amount=Decimal("20.00"),
    )
    Pr14Document.objects.using(alias).create(
        uid=uuid.UUID("cccc0003-0000-4000-8000-000000000003"),
        batch=batch1,
        status="done",
        revision=5,
        amount=Decimal("30.00"),
    )
    Pr14Document.objects.using(alias).create(
        uid=uuid.UUID("cccc0004-0000-4000-8000-000000000004"),
        batch=batch2,
        status="reserved",
        revision=1,
        amount=Decimal("40.00"),
    )
    Pr14Document.objects.using(alias).create(
        uid=uuid.UUID("cccc0005-0000-4000-8000-000000000005"),
        batch=batch3,
        status="reserved",
        revision=1,
        amount=Decimal("50.00"),
    )

    Pr14Ticket.objects.using(alias).create(
        uid=uuid.UUID("dddd0001-0000-4000-8000-000000000001"),
        workspace=ws1,
        assignee=acc1,
        status="reserved",
        amount=Decimal("15.25"),
    )
    Pr14Ticket.objects.using(alias).create(
        uid=uuid.UUID("dddd0002-0000-4000-8000-000000000002"),
        workspace=ws2,
        assignee=acc2,
        status="open",
        amount=Decimal("25.75"),
    )

    Pr14AuditEntry.objects.using(alias).create(
        uid=uuid.UUID("eeee0001-0000-4000-8000-000000000001"),
        workspace=ws1,
        actor=acc1,
        status="logged",
        amount=Decimal("7.50"),
    )
    Pr14AuditEntry.objects.using(alias).create(
        uid=uuid.UUID("eeee0002-0000-4000-8000-000000000002"),
        workspace=ws2,
        actor=acc1,
        status="logged",
        amount=Decimal("8.50"),
    )

    Pr14OrderedItem.objects.using(alias).create(workspace=ws1, code="W1")
    Pr14OrderedItem.objects.using(alias).create(workspace=ws2, code="E1")

    return {
        "ws1": ws1,
        "ws2": ws2,
        "acc1": acc1,
        "acc2": acc2,
        "a1": a1,
        "a2": a2,
        "a3": a3,
        "b1": b1,
        "b4": b4,
        "m1": m1,
        "m2": m2,
        "m3": m3,
    }


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    seeded = _seed_pr14_data(alias)
    yield alias, seeded


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "pr14_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    seeded = _seed_pr14_data(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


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
def pg_db():
    alias = "pr14_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in PR14_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        seeded = _seed_pr14_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in PR14_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    stock_alias, seeded = pg_db
    alias = "pr14_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        conn.ensure_connection()
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"Unified PostgreSQL unavailable: {exc}")
    try:
        yield alias, seeded, stock_alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_parity(
    fn,
    *,
    use_direct_wire: bool = False,
    check_wire_zero_fallbacks: bool = True,
    stock_fn=None,
):
    stock = stock_fn() if stock_fn is not None else fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected ORM fallback: {snap}"
    assert snap.native_executions > 0
    if use_direct_wire and check_wire_zero_fallbacks:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions > 0
    return native, snap, wire_snap


def _run_filtered_relation_suite(
    alias: str,
    seeded: dict,
    *,
    use_direct_wire: bool,
    stock_alias: str | None = None,
):
    ref_alias = stock_alias or alias

    def make_single_hop_cases(target_alias: str):
        def _run():
            base = Pr14Author.objects.using(target_alias)
            return (
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .values("name", "recent_books__title", "recent_books__year")
                    .order_by("name", "recent_books__year")
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .filter(recent_books__isnull=False)
                    .order_by("name", "recent_books__year")
                    .values_list("name", "recent_books__title")
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .filter(recent_books__isnull=True)
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .exclude(recent_books__isnull=False)
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .exclude(recent_books__title="SQL Proofs")
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .filter(Q(recent_books__title="Rust Guide") | Q(name="Cara"))
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    base.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                        classic_books=FilteredRelation(
                            "books", condition=Q(books__year__lt=2021)
                        ),
                    )
                    .values("name")
                    .annotate(
                        recent_cnt=Count("recent_books", distinct=True),
                        classic_cnt=Count("classic_books", distinct=True),
                        recent_pages=Sum("recent_books__pages"),
                    )
                    .order_by("name")
                ),
                base.annotate(
                    recent_books=FilteredRelation(
                        "books", condition=Q(books__year__gte=2024)
                    ),
                ).aggregate(
                    total_recent=Count("recent_books"),
                    sum_recent_pages=Sum("recent_books__pages"),
                ),
                base.annotate(
                    recent_books=FilteredRelation(
                        "books", condition=Q(books__year__gte=2024)
                    ),
                )
                .filter(recent_books__isnull=False)
                .count(),
                base.annotate(
                    recent_books=FilteredRelation(
                        "books", condition=Q(books__year__gte=2024)
                    ),
                )
                .filter(recent_books__title="Nonexistent")
                .exists(),
                list(
                    base.annotate(
                        non_old_books=FilteredRelation(
                            "books", condition=~Q(books__year__lt=2024)
                        ),
                    )
                    .filter(non_old_books__isnull=False)
                    .order_by("name", "non_old_books__year")
                    .values_list("name", "non_old_books__title")
                ),
                list(
                    base.annotate(
                        featured_or_recent=FilteredRelation(
                            "books",
                            condition=Q(books__year__gte=2024) | Q(books__featured=True),
                        ),
                    )
                    .filter(featured_or_recent__isnull=False)
                    .order_by("name")
                    .values_list("name", flat=True)
                    .distinct()
                ),
                list(
                    base.annotate(
                        empty_rel=FilteredRelation(
                            "books", condition=Q(books__year=1900)
                        ),
                    )
                    .values("name", "empty_rel__title")
                    .order_by("name")
                ),
                list(
                    base.annotate(
                        all_books=FilteredRelation("books", condition=Q()),
                    )
                    .values("name", "all_books__title")
                    .order_by("name", "all_books__title")
                ),
                list(
                    base.annotate(
                        unused_rel=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                    )
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
            )
        return _run

    res_single, _, _ = _assert_parity(
        make_single_hop_cases(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_single_hop_cases(ref_alias),
    )
    assert res_single[2] == ["Bob", "Cara"]
    assert res_single[3] == ["Bob", "Cara"]
    assert res_single[5] == ["Alice", "Cara"]
    assert res_single[8] == 2
    assert res_single[9] is False
    assert res_single[12] == [
        {"name": "Alice", "empty_rel__title": None},
        {"name": "Bob", "empty_rel__title": None},
        {"name": "Cara", "empty_rel__title": None},
    ]
    assert len(res_single[13]) == 6
    assert res_single[14] == ["Alice", "Bob", "Cara"]

    # AlwaysFalse extra_on (Q(books__id__in=[])) preserves all base rows with NULL right columns
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                always_false_rows = list(
                    Pr14Author.objects.using(alias)
                    .annotate(
                        empty_in=FilteredRelation(
                            "books", condition=Q(books__id__in=[])
                        )
                    )
                    .values("name", "empty_in__title")
                    .order_by("name")
                )
        else:
            always_false_rows = list(
                Pr14Author.objects.using(alias)
                .annotate(
                    empty_in=FilteredRelation(
                        "books", condition=Q(books__id__in=[])
                    )
                )
                .values("name", "empty_in__title")
                .order_by("name")
            )
        af_snap = stochelo.get_telemetry()
        af_wire = stochelo.get_wire_telemetry()
    assert always_false_rows == [
        {"name": "Alice", "empty_in__title": None},
        {"name": "Bob", "empty_in__title": None},
        {"name": "Cara", "empty_in__title": None},
    ]
    assert af_snap.fallback_executions == 0
    if use_direct_wire:
        assert af_wire.direct_wire_fallbacks == 0

    def make_multihop_m2m_chained_cases(target_alias: str):
        def _run():
            members = Pr14Member.objects.using(target_alias)
            authors = Pr14Author.objects.using(target_alias)
            books = Pr14Book.objects.using(target_alias)
            inner_authors = authors.annotate(
                recent_books=FilteredRelation("books", condition=Q(books__year__gte=2024)),
            ).filter(recent_books__isnull=False)
            return (
                list(
                    members.annotate(
                        selected_summary=FilteredRelation(
                            "active_profile__summaries",
                            condition=Q(active_profile__summaries__option_uid=OPT_A),
                        ),
                    )
                    .values(
                        "name",
                        "active_profile_id",
                        "selected_summary__total",
                        "selected_summary__notes",
                        "selected_summary__recorded_on",
                    )
                    .order_by("name")
                ),
                list(
                    members.annotate(
                        selected_summary=FilteredRelation(
                            "active_profile__summaries",
                            condition=Q(active_profile__summaries__option_uid=OPT_EMPTY),
                        ),
                    )
                    .values("name", "selected_summary__total")
                    .order_by("name")
                ),
                list(
                    authors.annotate(
                        recent_books=FilteredRelation(
                            "books", condition=Q(books__year__gte=2024)
                        ),
                        verified_reviews=FilteredRelation(
                            "recent_books__reviews",
                            condition=Q(recent_books__reviews__verified=True),
                        ),
                    )
                    .values("name", "recent_books__title", "verified_reviews__rating")
                    .order_by("name", "recent_books__title", "verified_reviews__rating")
                ),
                list(
                    authors.annotate(
                        fav_featured=FilteredRelation(
                            "favorite_books",
                            condition=Q(favorite_books__featured=True),
                        ),
                    )
                    .values("name", "fav_featured__title")
                    .order_by("name", "fav_featured__title")
                ),
                list(
                    authors.annotate(
                        fav_featured=FilteredRelation(
                            "favorite_books",
                            condition=Q(favorite_books__featured=True),
                        ),
                    )
                    .filter(fav_featured__isnull=False)
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    books.annotate(
                        alice_coauthor=FilteredRelation(
                            "coauthor", condition=Q(coauthor__name="Alice")
                        ),
                    )
                    .values("title", "alice_coauthor__name")
                    .order_by("title")
                ),
                list(
                    books.annotate(
                        alice_author=FilteredRelation(
                            "author", condition=Q(author__name="Alice")
                        ),
                    )
                    .filter(alice_author__isnull=True)
                    .values_list("title", flat=True)
                ),
                list(
                    authors.filter(id__in=inner_authors)
                    .order_by("name")
                    .values_list("name", flat=True)
                ),
                list(
                    authors.annotate(
                        has_recent=Exists(
                            Pr14Book.objects.using(target_alias)
                            .annotate(
                                vrev=FilteredRelation(
                                    "reviews", condition=Q(reviews__verified=True)
                                )
                            )
                            .filter(author_id=OuterRef("pk"), vrev__rating__gte=5)
                        )
                    )
                    .order_by("name")
                    .values_list("name", "has_recent")
                ),
            )
        return _run

    res_multi, _, _ = _assert_parity(
        make_multihop_m2m_chained_cases(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_multihop_m2m_chained_cases(ref_alias),
    )
    assert res_multi[0][0]["selected_summary__total"] == Decimal("125.50")
    assert res_multi[0][1]["selected_summary__total"] is None
    assert res_multi[0][2]["selected_summary__total"] is None
    assert res_multi[6] == []
    assert res_multi[7] == ["Alice"]
    assert res_multi[8] == [("Alice", True), ("Bob", False), ("Cara", False)]

    # Reusing the same FilteredRelation instance does not mutate .condition
    cond = Q(books__year__gte=2024)
    reusable_fr = FilteredRelation("books", condition=cond)
    with stochelo.patch_django():
        first = list(
            Pr14Author.objects.using(alias)
            .annotate(recent=reusable_fr)
            .filter(recent__isnull=False)
            .order_by("name")
            .values_list("name", flat=True)
        )
        assert reusable_fr.condition == cond
        second = list(
            Pr14Author.objects.using(alias)
            .annotate(recent=reusable_fr)
            .filter(recent__isnull=False)
            .order_by("name")
            .values_list("name", flat=True)
        )
    assert first == second == ["Alice", "Alice"]

    # Validation parity with Django
    with stochelo.patch_django():
        with pytest.raises(ValueError, match="aliases with periods"):
            Pr14Author.objects.using(alias).annotate(
                **{"bad.alias": FilteredRelation("books", condition=Q(books__year=2024))}
            )
        with pytest.raises(ValueError, match="only\\(\\) is not supported with FilteredRelation"):
            Pr14Author.objects.using(alias).annotate(
                recent=FilteredRelation("books", condition=Q(books__year=2024))
            ).only("recent__title")
        with pytest.raises(
            ValueError, match="prefetch_related\\(\\) is not supported with FilteredRelation"
        ):
            Pr14Author.objects.using(alias).annotate(
                recent=FilteredRelation("books", condition=Q(books__year=2024))
            ).prefetch_related("recent")
        with pytest.raises(ValueError, match="Passing a QuerySet within a FilteredRelation"):
            Pr14Author.objects.using(alias).annotate(
                recent=FilteredRelation(
                    "books",
                    condition=Q(books__in=Pr14Book.objects.using(alias).filter(year=2024)),
                )
            )
        with pytest.raises(ValueError, match="nested relations deeper than the relation_name"):
            Pr14Author.objects.using(alias).annotate(
                recent=FilteredRelation(
                    "books", condition=Q(books__reviews__rating=5)
                )
            )


def _run_joined_update_suite(
    alias: str,
    seeded: dict,
    *,
    use_direct_wire: bool,
):
    ws1 = seeded["ws1"]
    acc1 = seeded["acc1"]

    def _run_update(fn):
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            if use_direct_wire:
                with stochelo.direct_driver():
                    res = fn()
            else:
                res = fn()
            snap = stochelo.get_telemetry()
            wire_snap = stochelo.get_wire_telemetry()
        return res, snap, wire_snap

    # 1. Multi-hop joined update with F() arithmetic on base column
    updated, snap, wire_snap = _run_update(
        lambda: Pr14Document.objects.using(alias)
        .filter(batch__created_by=acc1, batch__workspace=ws1, status="reserved")
        .update(status="queued", revision=F("revision") + 10)
    )
    assert updated == 2
    assert snap.fallback_executions == 0, f"Unexpected joined update fallback: {snap}"
    assert snap.native_executions == 1
    if use_direct_wire:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions == 1

    queued_rows = list(
        Pr14Document.objects.using(alias)
        .filter(status="queued")
        .order_by("revision")
        .values_list("revision", "status")
    )
    assert queued_rows == [(11, "queued"), (12, "queued")]
    # Unmatched documents in other batches remain untouched
    assert (
        Pr14Document.objects.using(alias)
        .filter(status="reserved")
        .count()
        == 2
    )

    # Restore statuses using a joined update so tests remain idempotent across runs
    restored, snap_r, wire_r = _run_update(
        lambda: Pr14Document.objects.using(alias)
        .filter(batch__label="west-ada", status="queued")
        .update(status="reserved", revision=F("revision") - 10)
    )
    assert restored == 2
    assert snap_r.fallback_executions == 0
    if use_direct_wire:
        assert wire_r.direct_wire_fallbacks == 0

    # 2. Multi-valued reverse FK joined update updates each base row at most once!
    # Alice has 2 books with year >= 2024; count must be 1 (Alice), NOT 2!
    n_authors, snap_a, wire_a = _run_update(
        lambda: Pr14Author.objects.using(alias)
        .filter(books__year__gte=2024)
        .update(tier="featured")
    )
    assert n_authors == 1
    assert snap_a.fallback_executions == 0
    if use_direct_wire:
        assert wire_a.direct_wire_fallbacks == 0
    assert list(
        Pr14Author.objects.using(alias)
        .order_by("name")
        .values_list("name", "tier")
    ) == [("Alice", "featured"), ("Bob", "regular"), ("Cara", "regular")]

    # 3. FilteredRelation joined update
    n_fr, snap_fr, wire_fr = _run_update(
        lambda: Pr14Author.objects.using(alias)
        .annotate(
            recent_books=FilteredRelation("books", condition=Q(books__year__gte=2024))
        )
        .filter(recent_books__isnull=False)
        .update(tier="regular")
    )
    assert n_fr == 1
    assert snap_fr.fallback_executions == 0
    if use_direct_wire:
        assert wire_fr.direct_wire_fallbacks == 0
    assert list(
        Pr14Author.objects.using(alias)
        .order_by("name")
        .values_list("name", "tier")
    ) == [("Alice", "regular"), ("Bob", "regular"), ("Cara", "regular")]

    # 4. Empty short-circuit on joined update (id__in=[] -> 0 rows, 0 SQL executed)
    n_empty, snap_empty, _ = _run_update(
        lambda: Pr14Document.objects.using(alias)
        .filter(batch__workspace=ws1, id__in=[])
        .update(status="never")
    )
    assert n_empty == 0
    assert snap_empty.fallback_executions == 0
    assert snap_empty.native_empty_short_circuits == 1

    # 5. Error parity: joined RHS F("batch__label") raises Django's FieldError, slice raises TypeError
    with stochelo.patch_django():
        with pytest.raises(FieldError, match="Joined field references are not permitted"):
            Pr14Document.objects.using(alias).filter(batch__workspace=ws1).update(
                status=F("batch__label")
            )
        with pytest.raises(TypeError, match="Cannot update a query once a slice has been taken"):
            Pr14Document.objects.using(alias).filter(batch__workspace=ws1)[:1].update(
                status="bad"
            )
        # distinct().update(...) falls back cleanly and preserves Django behavior
        n_dist = (
            Pr14Author.objects.using(alias)
            .filter(books__year__gte=2024)
            .distinct()
            .update(tier="regular")
        )
        assert n_dist == 1


def _run_joined_combinator_suite(
    alias: str,
    seeded: dict,
    *,
    use_direct_wire: bool,
    stock_alias: str | None = None,
    is_postgres: bool = False,
):
    ref_alias = stock_alias or alias
    ws1 = seeded["ws1"]
    acc1 = seeded["acc1"]

    def make_combinator_cases(target_alias: str):
        def _run():
            q1 = (
                Pr14Document.objects.using(target_alias)
                .filter(batch__workspace=ws1, batch__created_by=acc1)
                .values_list("uid", "status", "amount")
            )
            q2 = (
                Pr14Ticket.objects.using(target_alias)
                .filter(workspace=ws1, assignee=acc1)
                .values_list("uid", "status", "amount")
            )
            q3 = (
                Pr14AuditEntry.objects.using(target_alias)
                .filter(workspace=ws1, actor=acc1)
                .values_list("uid", "status", "amount")
            )
            three_way = q1.union(q2, q3)

            same_a = (
                Pr14Author.objects.using(target_alias)
                .filter(books__year__gte=2024)
                .values("name", "books__title")
            )
            same_b = (
                Pr14Author.objects.using(target_alias)
                .filter(books__featured=True)
                .values("name", "books__title")
            )

            fr_a = (
                Pr14Author.objects.using(target_alias)
                .annotate(
                    recent_books=FilteredRelation(
                        "books", condition=Q(books__year__gte=2024)
                    )
                )
                .filter(recent_books__isnull=False)
                .values_list("name", "recent_books__title")
            )
            fr_b = (
                Pr14Author.objects.using(target_alias)
                .annotate(
                    feat_books=FilteredRelation(
                        "books", condition=Q(books__featured=True)
                    )
                )
                .filter(feat_books__isnull=False)
                .values_list("name", "feat_books__title")
            )

            model_fr1 = (
                Pr14Author.objects.using(target_alias)
                .annotate(
                    recent_books=FilteredRelation(
                        "books", condition=Q(books__year__gte=2024)
                    )
                )
                .filter(recent_books__isnull=False)
            )
            model_fr2 = (
                Pr14Author.objects.using(target_alias)
                .annotate(
                    feat_books=FilteredRelation(
                        "books", condition=Q(books__featured=True)
                    )
                )
                .filter(feat_books__isnull=False)
            )

            return (
                three_way.count(),
                three_way.exists(),
                list(three_way.order_by("amount")),
                q1.union(q2, q3, all=True).count(),
                list(same_a.union(same_b).order_by("name", "books__title")),
                list(same_a.intersection(same_b).order_by("name", "books__title")),
                list(same_a.difference(same_b).order_by("name", "books__title")),
                same_a.intersection(same_b).count(),
                same_a.difference(same_b).exists(),
                list(fr_a.union(fr_b).order_by("name", "recent_books__title")),
                fr_a.intersection(fr_b).count(),
                list(fr_a.difference(fr_b).order_by("name", "recent_books__title")),
                [a.name for a in model_fr1.union(model_fr2).order_by("name")],
                [a.name for a in model_fr1.intersection(model_fr2).order_by("name")],
                [a.name for a in model_fr2.difference(model_fr1).order_by("name")],
                list(
                    q1.union(q2, q3)
                    .order_by("-amount")[1:4]
                ),
            )
        return _run

    res, _, _ = _assert_parity(
        make_combinator_cases(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_combinator_cases(ref_alias),
    )
    assert res[0] == 5
    assert res[1] is True
    assert len(res[2]) == 5
    assert res[3] == 5
    assert res[7] == 1
    assert res[8] is True
    assert res[10] == 1
    assert res[12] == ["Alice", "Bob"]
    assert res[13] == ["Alice"]
    assert res[14] == ["Bob"]
    assert len(res[15]) == 3

    # Joined Meta.ordering on branches: allowed on PostgreSQL, raises DatabaseError on SQLite
    # unless explicitly cleared via .order_by()
    def make_cleared_ordered(target_alias: str):
        def _run():
            o1 = (
                Pr14OrderedItem.objects.using(target_alias)
                .filter(workspace__slug="west")
                .order_by()
                .values_list("code", "workspace__slug")
            )
            o2 = (
                Pr14OrderedItem.objects.using(target_alias)
                .filter(workspace__slug="east")
                .order_by()
                .values_list("code", "workspace__slug")
            )
            return list(o1.union(o2).order_by("code"))
        return _run

    cleared_res, _, _ = _assert_parity(
        make_cleared_ordered(alias),
        use_direct_wire=use_direct_wire,
        stock_fn=make_cleared_ordered(ref_alias),
    )
    assert cleared_res == [("E1", "east"), ("W1", "west")]

    if is_postgres:
        def make_pg_default_ordered(target_alias: str):
            def _run():
                o1 = (
                    Pr14OrderedItem.objects.using(target_alias)
                    .filter(workspace__slug="west")
                    .values_list("code", flat=True)
                )
                o2 = (
                    Pr14OrderedItem.objects.using(target_alias)
                    .filter(workspace__slug="east")
                    .values_list("code", flat=True)
                )
                return list(o1.union(o2).order_by("code"))
            return _run

        pg_ord_res, _, _ = _assert_parity(
            make_pg_default_ordered(alias),
            use_direct_wire=use_direct_wire,
            stock_fn=make_pg_default_ordered(ref_alias),
        )
        assert pg_ord_res == ["E1", "W1"]
    else:
        with stochelo.patch_django():
            o1 = (
                Pr14OrderedItem.objects.using(alias)
                .filter(workspace__slug="west")
                .values_list("code", flat=True)
            )
            o2 = (
                Pr14OrderedItem.objects.using(alias)
                .filter(workspace__slug="east")
                .values_list("code", flat=True)
            )
            with pytest.raises(DatabaseError, match="ORDER BY not allowed"):
                list(o1.union(o2))


def test_pr14_filtered_relation_sqlite(sqlite_db):
    alias, seeded = sqlite_db
    _run_filtered_relation_suite(alias, seeded, use_direct_wire=False)


def test_pr14_filtered_relation_sqlite_unified(sqlite_unified_db):
    alias, seeded = sqlite_unified_db
    _run_filtered_relation_suite(alias, seeded, use_direct_wire=True)


def test_pr14_filtered_relation_pg(pg_db):
    alias, seeded = pg_db
    _run_filtered_relation_suite(alias, seeded, use_direct_wire=False)


def test_pr14_filtered_relation_pg_unified(pg_unified_db):
    alias, seeded, stock_alias = pg_unified_db
    _run_filtered_relation_suite(
        alias, seeded, use_direct_wire=True, stock_alias=stock_alias
    )


def test_pr14_joined_update_sqlite(sqlite_db):
    alias, seeded = sqlite_db
    _run_joined_update_suite(alias, seeded, use_direct_wire=False)


def test_pr14_joined_update_sqlite_unified(sqlite_unified_db):
    alias, seeded = sqlite_unified_db
    _run_joined_update_suite(alias, seeded, use_direct_wire=True)


def test_pr14_joined_update_pg(pg_db):
    alias, seeded = pg_db
    _run_joined_update_suite(alias, seeded, use_direct_wire=False)


def test_pr14_joined_update_pg_unified(pg_unified_db):
    alias, seeded, _ = pg_unified_db
    _run_joined_update_suite(alias, seeded, use_direct_wire=True)


def test_pr14_joined_combinators_sqlite(sqlite_db):
    alias, seeded = sqlite_db
    _run_joined_combinator_suite(alias, seeded, use_direct_wire=False, is_postgres=False)


def test_pr14_joined_combinators_sqlite_unified(sqlite_unified_db):
    alias, seeded = sqlite_unified_db
    _run_joined_combinator_suite(alias, seeded, use_direct_wire=True, is_postgres=False)


def test_pr14_joined_combinators_pg(pg_db):
    alias, seeded = pg_db
    _run_joined_combinator_suite(alias, seeded, use_direct_wire=False, is_postgres=True)


def test_pr14_joined_combinators_pg_unified(pg_unified_db):
    alias, seeded, stock_alias = pg_unified_db
    _run_joined_combinator_suite(
        alias, seeded, use_direct_wire=True, stock_alias=stock_alias, is_postgres=True
    )
