import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": POSTGRES_TEST_DATABASE,
                "HOST": "localhost",
                "PORT": "5432",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models, transaction
from django.db.models import Q
import pytest

import stochelo

ORACLE_BIN = Path(__file__).resolve().parent.parent / "formal" / ".lake" / "build" / "bin" / "stochelo_oracle"


class PgAuthor(models.Model):
    name = models.CharField(max_length=100)
    country = models.CharField(max_length=50, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pg_test_authors"
        ordering = ["-name"]


class PgBook(models.Model):
    title = models.CharField(max_length=100)
    author = models.ForeignKey(PgAuthor, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pg_test_books"
        ordering = ["id"]


class PgItem(models.Model):
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=100, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)
    created_on = models.DateField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    ext_id = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pg_test_items"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_pg_table():
    with connection.cursor() as cursor:
        cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_books" CASCADE')
        cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_authors" CASCADE')
        cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_items" CASCADE')
    with connection.schema_editor() as editor:
        editor.create_model(PgAuthor)
        editor.create_model(PgBook)
        editor.create_model(PgItem)
    try:
        a1 = PgAuthor.objects.create(name="Ada", country="UK")
        a2 = PgAuthor.objects.create(name="Stochelo", country=None)
        PgBook.objects.bulk_create(
            [
                PgBook(title="B1", author=a1),
                PgBook(title="B2", author=a2),
                PgBook(title="B3", author=None),
            ]
        )
        PgItem.objects.bulk_create(
            [
                PgItem(
                    name="Alpha",
                    tag="rust",
                    score=10,
                    active=True,
                    created_on=datetime.date(2026, 1, 1),
                    amount=Decimal("12.34"),
                    ext_id=uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                ),
                PgItem(
                    name="alpha",
                    tag=None,
                    score=20,
                    active=False,
                    created_on=None,
                    amount=None,
                    ext_id=None,
                ),
                PgItem(
                    name="100%_raw\\path",
                    tag="pg",
                    score=None,
                    active=True,
                    created_on=datetime.date(2026, 6, 1),
                    amount=Decimal("99.95"),
                    ext_id=uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
                ),
                PgItem(
                    name="Beta",
                    tag="rust",
                    score=30,
                    active=True,
                    created_on=datetime.date(2026, 12, 1),
                    amount=Decimal("0.00"),
                    ext_id=uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"),
                ),
            ]
        )
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_books" CASCADE')
            cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_authors" CASCADE')
            cursor.execute('DROP TABLE IF EXISTS "stochelo_pg_test_items" CASCADE')


def _snap(obj: PgItem) -> tuple:
    return (
        obj.id,
        obj.name,
        obj.tag,
        obj.score,
        obj.active,
        type(obj.active),
        obj.created_on,
        obj.amount,
        obj.ext_id,
    )


@pytest.mark.parametrize(
    "build_qs",
    [
        lambda: PgItem.objects.all(),
        lambda: PgItem.objects.filter(tag="rust"),
        lambda: PgItem.objects.exclude(tag="rust"),
        lambda: PgItem.objects.exclude(Q(tag="rust") | Q(score=20)),
        lambda: PgItem.objects.filter(name__exact="Alpha"),
        lambda: PgItem.objects.filter(name__iexact="ALPHA"),
        lambda: PgItem.objects.filter(name__contains="Alpha"),
        lambda: PgItem.objects.filter(name__icontains="alpha"),
        lambda: PgItem.objects.filter(name__contains="100%_raw\\"),
        lambda: PgItem.objects.filter(name__startswith="Alp"),
        lambda: PgItem.objects.filter(name__istartswith="alp"),
        lambda: PgItem.objects.filter(name__endswith="\\path"),
        lambda: PgItem.objects.filter(name__iendswith="PATH"),
        lambda: PgItem.objects.filter(score__range=(10, 30)),
        lambda: PgItem.objects.filter(tag__in=["rust", None]),
        lambda: PgItem.objects.filter(tag__in=[]),
        lambda: PgItem.objects.exclude(tag__in=[]),
        lambda: PgItem.objects.order_by("-score", "id")[1:3],
        lambda: PgItem.objects.order_by("id")[0:4][1:3],
    ],
)
def test_postgres_parity_with_stock_django(build_qs):
    assert connection.vendor == "postgresql"
    stock = [_snap(x) for x in build_qs()]
    stock_count = build_qs().count()
    stock_exists = build_qs().exists()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = [_snap(x) for x in build_qs()]
        native_count = build_qs().count()
        native_exists = build_qs().exists()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native_count == stock_count
    assert native_exists == stock_exists
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


def test_postgres_case_sensitive_vs_insensitive_and_lean_oracle():
    with stochelo.patch_django():
        assert [x.name for x in PgItem.objects.filter(name__contains="Alpha")] == ["Alpha"]
        assert [x.name for x in PgItem.objects.filter(name__icontains="alpha")] == ["Alpha", "alpha"]

    rows = [
        {"id": o.id, "name": o.name, "tag": o.tag, "score": o.score, "active": o.active}
        for o in PgItem.objects.order_by("id")
    ]
    payload = {
        "dialect": "postgres",
        "table": "stochelo_pg_test_items",
        "columns": [
            {"name": "id", "nullable": False},
            {"name": "name", "nullable": False},
            {"name": "tag", "nullable": True},
            {"name": "score", "nullable": True},
            {"name": "active", "nullable": False},
        ],
        "select_cols": ["id", "name"],
        "filter": {
            "kind": "not",
            "inner": {"kind": "atom", "col": "tag", "op": "exact", "value": "rust"},
        },
        "order_by": [{"col": "id", "descending": False}],
        "slice_start": 0,
        "slice_stop": None,
        "rows": rows,
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    with stochelo.patch_django():
        native = [[o.id, o.name] for o in PgItem.objects.exclude(tag="rust").order_by("id")]
    assert lean_out["rows"] == native


def test_postgres_transaction_atomic_rollback():
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                obj = PgItem.objects.create(name="PgTx", tag="tx", score=77, active=True)
                assert PgItem.objects.get(pk=obj.pk).name == "PgTx"
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        assert PgItem.objects.filter(tag="tx").exists() is False


def test_postgres_slice2_native_writes_and_lean_oracle():
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                created = PgItem.objects.create(name="PgCreate", tag="w2", score=11, active=True)
                assert created.pk is not None
                assert created._state.adding is False

                bulk = PgItem.objects.bulk_create(
                    [
                        PgItem(name="PgBulk1", tag="w2", score=22, active=False),
                        PgItem(name="PgBulk2", tag=None, score=33, active=True),
                    ],
                    batch_size=2,
                )
                assert all(o.pk is not None for o in bulk)

                updated = PgItem.objects.filter(name__startswith="Pg").exclude(tag="w2").update(score=999)
                assert updated == 1
                assert PgItem.objects.get(name="PgBulk2").score == 999

                deleted_count, del_map = PgItem.objects.filter(name__startswith="Pg").delete()
                assert deleted_count == 3
                assert del_map == {"contenttypes.PgItem": 3}

                snap = stochelo.get_telemetry()
                assert snap.native_executions >= 5
                assert snap.fallback_executions == 0
                raise RuntimeError("rollback_cleanup")
        except RuntimeError:
            pass
        assert PgItem.objects.filter(name__startswith="Pg").count() == 0


def test_postgres_slice3_single_hop_joins_and_select_related():
    stock_excl = [b.title for b in PgBook.objects.exclude(author__name="Ada").order_by("id")]
    stock_or = [
        b.title for b in PgBook.objects.filter(Q(author__name="Ada") | Q(title="B3")).order_by("id")
    ]
    stock_ord = [b.title for b in PgBook.objects.order_by("author", "id")]
    stock_vals = list(PgBook.objects.order_by("id").values("title", "author__name"))

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_excl = [b.title for b in PgBook.objects.exclude(author__name="Ada").order_by("id")]
        nat_or = [
            b.title
            for b in PgBook.objects.filter(Q(author__name="Ada") | Q(title="B3")).order_by("id")
        ]
        nat_ord = [b.title for b in PgBook.objects.order_by("author", "id")]
        nat_vals = list(PgBook.objects.order_by("id").values("title", "author__name"))

        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            books = list(PgBook.objects.select_related("author").order_by("id"))
            sr_pairs = [(b.title, b.author.name if b.author else None) for b in books]
        assert len(ctx) == 1
        assert sr_pairs == [("B1", "Ada"), ("B2", "Stochelo"), ("B3", None)]

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 5
        assert snap.fallback_executions == 0

    assert nat_excl == stock_excl == ["B2", "B3"]
    assert nat_or == stock_or == ["B1", "B3"]
    assert nat_ord == stock_ord
    assert nat_vals == stock_vals


def test_postgres_slice4_expressions_aggregations_and_group_by():
    from django.db.models import Avg, Count, F, Max, Min, Sum, Value
    from django.db.models.functions import Coalesce
    from django.test.utils import CaptureQueriesContext

    def run_queries():
        agg = PgItem.objects.aggregate(
            n=Count("*"),
            non_null=Count("score"),
            distinct_tags=Count("tag", distinct=True),
            active_n=Count("id", filter=Q(active=True)),
            total=Sum("score"),
            total_def=Sum("score", filter=Q(tag="none"), default=0),
            avg_score=Avg("score"),
            lo=Min("score"),
            hi=Max("score"),
        )
        grouped = list(
            PgItem.objects.values("tag")
            .annotate(
                n=Count("id"),
                total=Sum("score"),
                avg_score=Avg("score"),
            )
            .filter(n__gte=1)
            .order_by("-n", "tag")
        )
        grouped_having = list(
            PgItem.objects.values("tag")
            .annotate(n=Count("id"), total=Sum("score"))
            .filter(n__gt=1)
        )
        annotated = [
            (o.name, o.safe_score, o.doubled)
            for o in PgItem.objects.annotate(
                safe_score=Coalesce("score", Value(0)),
                doubled=F("score") * 2,
            )
            .filter(safe_score__gte=10)
            .order_by("id")
        ]
        excl_f = [
            o.name
            for o in PgItem.objects.exclude(score=Coalesce("score", Value(999))).order_by("id")
        ]
        return agg, grouped, grouped_having, annotated, excl_f

    stock = run_queries()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_queries()
        snap = stochelo.get_telemetry()

        with CaptureQueriesContext(connection) as ctx:
            empty_agg = PgItem.objects.none().aggregate(
                n=Count("id"),
                s=Sum("score", default=0),
                a=Avg("score"),
            )
        assert len(ctx) == 0
        assert empty_agg == {"n": 0, "s": 0, "a": None}

        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                cnt = PgItem.objects.filter(tag="rust").update(score=F("score") + 5)
                assert cnt == 2
                vals = list(
                    PgItem.objects.filter(tag="rust").order_by("id").values_list("score", flat=True)
                )
                assert vals == [15, 35]
                assert stochelo.get_telemetry().native_executions == 2
                assert stochelo.get_telemetry().fallback_executions == 0
                raise RuntimeError("rollback_pg_slice4")
        except RuntimeError:
            pass

    assert native == stock
    assert type(native[0]["total"]) is int
    assert type(native[0]["avg_score"]) is float
    for row in native[1]:
        if row["total"] is not None:
            assert type(row["total"]) is int
        if row["avg_score"] is not None:
            assert type(row["avg_score"]) is float
    assert snap.native_executions == 5
    assert snap.fallback_executions == 0


def test_postgres_slice5_multihop_reverse_fk_and_prefetch():
    from django.db.models import Count, Prefetch
    from django.test.utils import CaptureQueriesContext

    # Reverse FK annotate(Count("pgbook")) + HAVING + prefetch_related("pgbook_set") + forward prefetch
    def run_queries():
        ann = [
            (a.name, a.book_count)
            for a in PgAuthor.objects.annotate(book_count=Count("pgbook"))
            .filter(book_count__gte=1)
            .order_by("id")
        ]
        rev_filter = [
            a.name
            for a in PgAuthor.objects.filter(pgbook__title="B1").order_by("id")
        ]
        pf_rev = [
            (a.name, [b.title for b in a.pgbook_set.all()])
            for a in PgAuthor.objects.prefetch_related("pgbook_set").order_by("id")
        ]
        pf_custom = [
            (a.name, [b.title for b in a.b1_only])
            for a in PgAuthor.objects.prefetch_related(
                Prefetch("pgbook_set", queryset=PgBook.objects.filter(title="B1"), to_attr="b1_only")
            ).order_by("id")
        ]
        pf_fwd = [
            (b.title, b.author.name if b.author else None)
            for b in PgBook.objects.prefetch_related("author").order_by("id")
        ]
        return ann, rev_filter, pf_rev, pf_custom, pf_fwd

    stock = run_queries()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            native = run_queries()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == [("Ada", 1), ("Stochelo", 1)]
    assert native[1] == ["Ada"]
    assert native[2] == [("Ada", ["B1"]), ("Stochelo", ["B2"])]
    assert native[3] == [("Ada", ["B1"]), ("Stochelo", [])]
    assert native[4] == [("B1", "Ada"), ("B2", "Stochelo"), ("B3", None)]
    # 1(ann) + 1(rev_filter) + 2(pf_rev) + 2(pf_custom) + 2(pf_fwd) = 8 queries total
    assert len(ctx) == 8
    assert snap.fallback_executions == 0


def test_postgres_slice6_advanced_exprs_and_subqueries():
    from django.db.models import (
        Case,
        Exists,
        ExpressionWrapper,
        F,
        FloatField,
        OuterRef,
        Subquery,
        Value,
        When,
    )
    from django.db.models.functions import Concat, Length, Lower, NullIf, Upper
    from django.test.utils import CaptureQueriesContext

    def run_queries():
        # Case/When + string/null functions + ExpressionWrapper
        expr_rows = list(
            PgItem.objects.annotate(
                tier=Case(
                    When(score__gte=20, then=Value("high")),
                    When(score__gte=10, then=Value("mid")),
                    default=Value("low"),
                ),
                lo=Lower("name"),
                up_tag=Upper("tag"),
                nlen=Length("name"),
                nz_score=NullIf("score", Value(10)),
                label=Concat(Upper("name"), Value(":"), F("tag")),
                f_score=ExpressionWrapper(F("score") + 1, output_field=FloatField()),
            )
            .order_by("id")
            .values("name", "tier", "lo", "up_tag", "nlen", "nz_score", "label", "f_score")
        )
        # Correlated Subquery + Exists / ~Exists across PgAuthor <-> PgBook
        book_subq = PgBook.objects.filter(author_id=OuterRef("pk")).order_by("id")
        corr_rows = list(
            PgAuthor.objects.annotate(
                first_book=Subquery(book_subq.values("title")[:1]),
                has_book=Exists(book_subq),
                no_book=~Exists(book_subq),
            )
            .order_by("id")
            .values_list("name", "first_book", "has_book", "no_book")
        )
        # Filter Exists, ~Exists, and IN (SELECT ...) + exclude IN (non-null PK subquery)
        ex_authors = list(
            PgAuthor.objects.filter(Exists(PgBook.objects.filter(author_id=OuterRef("pk"), title="B1")))
            .order_by("id")
            .values_list("name", flat=True)
        )
        nex_authors = list(
            PgAuthor.objects.filter(~Exists(PgBook.objects.filter(author_id=OuterRef("pk"), title="B1")))
            .order_by("id")
            .values_list("name", flat=True)
        )
        in_books = list(
            PgBook.objects.filter(author__in=PgAuthor.objects.filter(country="UK"))
            .order_by("id")
            .values_list("title", flat=True)
        )
        excl_in_books = list(
            PgBook.objects.exclude(author__in=PgAuthor.objects.filter(country="UK"))
            .order_by("id")
            .values_list("title", flat=True)
        )
        return expr_rows, corr_rows, ex_authors, nex_authors, in_books, excl_in_books

    stock = run_queries()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_queries()
        snap = stochelo.get_telemetry()

        # Empty subquery 0-query short-circuit on Postgres
        with CaptureQueriesContext(connection) as ctx:
            assert list(PgAuthor.objects.filter(Exists(PgBook.objects.none()))) == []
            assert PgBook.objects.filter(id__in=PgBook.objects.none()).count() == 0
        assert len(ctx) == 0

        # Case/When inside UPDATE on Postgres (rolled back)
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                cnt = PgItem.objects.update(
                    score=Case(
                        When(score__gte=20, then=F("score") + 100),
                        default=F("score"),
                    )
                )
                assert cnt == 4
                scores = list(PgItem.objects.order_by("id").values_list("score", flat=True))
                assert scores == [10, 120, None, 130]
                assert stochelo.get_telemetry().native_executions == 2
                assert stochelo.get_telemetry().fallback_executions == 0
                raise RuntimeError("rollback_pg_slice6")
        except RuntimeError:
            pass

    assert native == stock
    assert native[2] == ["Ada"]
    assert native[3] == ["Stochelo"]
    assert native[4] == ["B1"]
    assert native[5] == ["B2", "B3"]
    assert snap.native_executions == 6
    assert snap.fallback_executions == 0
