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

from django.db import DatabaseError, connection, models, transaction
from django.db.models import Avg, Case, Count, F, Max, Min, Q, Sum, Value, When
from django.db.models.functions import Coalesce, NullIf
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
import psycopg
import pytest

import stochelo

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


class S7PgAuthor(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s7_pg_authors"
        ordering = ["id"]


class S7PgRecord(models.Model):
    author = models.ForeignKey(
        S7PgAuthor, on_delete=models.CASCADE, null=True, related_name="records"
    )
    code = models.CharField(max_length=32, unique=True)
    tag = models.CharField(max_length=32, null=True)
    label = models.CharField(max_length=64)
    notes = models.TextField(default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    recorded_on = models.DateField(null=True)
    recorded_at = models.DateTimeField(null=True)
    cutoff_time = models.TimeField(null=True)
    ext_id = models.UUIDField(null=True)
    payload = models.JSONField(null=True)
    active = models.BooleanField(default=True)
    score = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s7_pg_records"
        ordering = ["id"]
        get_latest_by = ("recorded_on", "id")


class S7PgUuidDoc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    title = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    due = models.DateField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s7_pg_uuid_docs"
        ordering = ["title"]


PG_TABLES = [
    "stochelo_s7_pg_uuid_docs",
    "stochelo_s7_pg_records",
    "stochelo_s7_pg_authors",
]

U1 = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
U2 = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")
U3 = uuid.UUID("cccccccc-3333-3333-3333-333333333333")
U4 = uuid.UUID("dddddddd-4444-4444-4444-444444444444")


def _drop_tables() -> None:
    with connection.cursor() as cur:
        for tbl in PG_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(scope="module", autouse=True)
def setup_pg_tables():
    assert connection.vendor == "postgresql"
    _drop_tables()
    with connection.schema_editor() as editor:
        editor.create_model(S7PgAuthor)
        editor.create_model(S7PgRecord)
        editor.create_model(S7PgUuidDoc)
    try:
        a1 = S7PgAuthor.objects.create(code="A1", name="Ada", country="UK")
        a2 = S7PgAuthor.objects.create(code="A2", name="Grace", country="US")
        S7PgAuthor.objects.create(code="A3", name="Empty", country=None)

        S7PgRecord.objects.bulk_create(
            [
                S7PgRecord(
                    author=a1,
                    code="R1",
                    tag="alpha",
                    label="rec-1",
                    notes="long-note-1",
                    amount=Decimal("10.50"),
                    recorded_on=datetime.date(2025, 1, 10),
                    recorded_at=datetime.datetime(2025, 1, 10, 9, 0, 0),
                    cutoff_time=datetime.time(9, 0, 0),
                    ext_id=U1,
                    payload={"tier": 1, "ok": True},
                    active=True,
                    score=10,
                ),
                S7PgRecord(
                    author=a1,
                    code="R2",
                    tag="alpha",
                    label="rec-2",
                    notes="long-note-2",
                    amount=Decimal("40.25"),
                    recorded_on=datetime.date(2025, 6, 15),
                    recorded_at=datetime.datetime(2025, 6, 15, 14, 30, 0),
                    cutoff_time=datetime.time(14, 30, 0),
                    ext_id=U2,
                    payload=None,
                    active=False,
                    score=30,
                ),
                S7PgRecord(
                    author=a2,
                    code="R3",
                    tag="beta",
                    label="rec-3",
                    notes="long-note-3",
                    amount=Decimal("0.00"),
                    recorded_on=datetime.date(2026, 2, 20),
                    recorded_at=datetime.datetime(2026, 2, 20, 18, 45, 0),
                    cutoff_time=datetime.time(18, 45, 0),
                    ext_id=U3,
                    payload=Value(None, models.JSONField()),
                    active=True,
                    score=5,
                ),
                S7PgRecord(
                    author=None,
                    code="R4",
                    tag=None,
                    label="rec-4",
                    notes="long-note-4",
                    amount=None,
                    recorded_on=None,
                    recorded_at=None,
                    cutoff_time=None,
                    ext_id=None,
                    payload={"tier": 2},
                    active=True,
                    score=None,
                ),
            ]
        )
        yield
    finally:
        _drop_tables()


def _snap(obj: S7PgRecord) -> tuple:
    return (
        obj.id,
        obj.code,
        obj.tag,
        obj.label,
        obj.amount,
        obj.recorded_on,
        obj.recorded_at,
        obj.cutoff_time,
        obj.ext_id,
        obj.payload,
        obj.active,
        obj.score,
    )


def test_pg_rich_field_types_crud_queries_and_aggregates():
    queries = [
        lambda: S7PgRecord.objects.filter(amount__gte=Decimal("10.50")),
        lambda: S7PgRecord.objects.exclude(amount=Decimal("10.50")),
        lambda: S7PgRecord.objects.filter(recorded_on__range=(datetime.date(2025, 1, 1), datetime.date(2025, 12, 31))),
        lambda: S7PgRecord.objects.filter(recorded_at__gt=datetime.datetime(2025, 2, 1, 0, 0, 0)),
        lambda: S7PgRecord.objects.filter(cutoff_time__lte=datetime.time(15, 0, 0)),
        lambda: S7PgRecord.objects.filter(ext_id=U2),
        lambda: S7PgRecord.objects.filter(ext_id__in=[U1, U3]),
        lambda: S7PgRecord.objects.filter(payload={"tier": 1, "ok": True}),
        lambda: S7PgRecord.objects.filter(payload=None),
        lambda: S7PgRecord.objects.filter(payload__isnull=True),
        lambda: S7PgRecord.objects.exclude(payload={"tier": 1, "ok": True}),
    ]
    for build_qs in queries:
        stock = [_snap(o) for o in build_qs()]
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = [_snap(o) for o in build_qs()]
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0

    stock_agg = S7PgRecord.objects.aggregate(
        sum_amt=Sum("amount"),
        avg_amt=Avg("amount"),
        min_amt=Min("amount"),
        max_amt=Max("amount"),
        min_d=Min("recorded_on"),
        max_dt=Max("recorded_at"),
        min_t=Min("cutoff_time"),
    )
    stock_ann = list(
        S7PgRecord.objects.annotate(
            safe_amt=Coalesce("amount", Value(Decimal("0.00"))),
            nz_amt=NullIf("amount", Value(Decimal("0.00"))),
            capped=Case(
                When(amount__gte=Decimal("20.00"), then=Value(Decimal("20.00"))),
                default=F("amount"),
            ),
        )
        .order_by("id")
        .values_list("code", "safe_amt", "nz_amt", "capped", named=True)
    )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_agg = S7PgRecord.objects.aggregate(
            sum_amt=Sum("amount"),
            avg_amt=Avg("amount"),
            min_amt=Min("amount"),
            max_amt=Max("amount"),
            min_d=Min("recorded_on"),
            max_dt=Max("recorded_at"),
            min_t=Min("cutoff_time"),
        )
        nat_ann = list(
            S7PgRecord.objects.annotate(
                safe_amt=Coalesce("amount", Value(Decimal("0.00"))),
                nz_amt=NullIf("amount", Value(Decimal("0.00"))),
                capped=Case(
                    When(amount__gte=Decimal("20.00"), then=Value(Decimal("20.00"))),
                    default=F("amount"),
                ),
            )
            .order_by("id")
            .values_list("code", "safe_amt", "nz_amt", "capped", named=True)
        )
        assert nat_agg == stock_agg
        assert nat_ann == stock_ann
        assert stochelo.get_telemetry().fallback_executions == 0

        # Native PG create, bulk_create (UNNEST on S7PgUuidDoc + multi-row on JSONField model), update
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                u_created = S7PgUuidDoc.objects.create(
                    title="u-single", amount=Decimal("19.95"), due=datetime.date(2026, 4, 1)
                )
                u_bulk = S7PgUuidDoc.objects.bulk_create(
                    [
                        S7PgUuidDoc(title="u-b1", amount=Decimal("1.50"), due=datetime.date(2026, 4, 2)),
                        S7PgUuidDoc(id=None, title="u-b2", amount=Decimal("2.50"), due=None),
                    ]
                )
                assert all(isinstance(d.id, uuid.UUID) for d in [u_created, *u_bulk])
                assert S7PgUuidDoc.objects.count() == 3

                r_created = S7PgRecord.objects.create(
                    code="R_PG_NEW",
                    label="pg-new",
                    amount=Decimal("88.88"),
                    recorded_on=datetime.date(2026, 5, 1),
                    recorded_at=datetime.datetime(2026, 5, 1, 12, 0, 0),
                    cutoff_time=datetime.time(12, 0, 0),
                    ext_id=U4,
                    payload={"pg": True},
                )
                assert r_created.pk is not None
                updated = S7PgRecord.objects.filter(ext_id=U4).update(
                    amount=Decimal("99.99"), payload={"pg": "updated"}
                )
                assert updated == 1
                assert S7PgRecord.objects.get(ext_id=U4).amount == Decimal("99.99")
                assert S7PgRecord.objects.get(ext_id=U4).payload == {"pg": "updated"}
                assert stochelo.get_telemetry().fallback_executions == 0
                raise RuntimeError("rollback_pg_rich")
        except RuntimeError:
            pass
        assert S7PgUuidDoc.objects.count() == 0
        assert S7PgRecord.objects.filter(code="R_PG_NEW").exists() is False


def test_pg_select_for_update_variants_transaction_guard_and_live_contention():
    with stochelo.patch_django():
        # Outside transaction.atomic(): MUST raise TransactionManagementError matching Django!
        with pytest.raises(TransactionManagementError):
            list(S7PgRecord.objects.select_for_update())
        with pytest.raises(TransactionManagementError):
            S7PgRecord.objects.select_for_update().exists()
        with pytest.raises(TransactionManagementError):
            S7PgRecord.objects.select_for_update().in_bulk()

        # Inside transaction.atomic(): verify exact PostgreSQL FOR UPDATE SQL clauses
        with transaction.atomic():
            stochelo.reset_telemetry()
            with CaptureQueriesContext(connection) as ctx:
                r_base = list(S7PgRecord.objects.select_for_update().order_by("id"))
                r_nw = list(S7PgRecord.objects.select_for_update(nowait=True).order_by("id"))
                r_sl = list(S7PgRecord.objects.select_for_update(skip_locked=True).order_by("id"))
                r_nk = list(S7PgRecord.objects.select_for_update(no_key=True).order_by("id"))
                r_of_self = list(
                    S7PgRecord.objects.select_related("author")
                    .select_for_update(of=("self",), nowait=True)
                    .order_by("id")
                )
                r_of_both = list(
                    S7PgRecord.objects.filter(author__name__isnull=False)
                    .select_related("author")
                    .select_for_update(of=("self", "author"), no_key=True)
                    .order_by("id")
                )
                ex_lock = S7PgRecord.objects.select_for_update(nowait=True).exists()

            assert len(r_base) == len(r_nw) == len(r_sl) == len(r_nk) == len(r_of_self) == 4
            assert len(r_of_both) == 3
            assert ex_lock is True
            assert ctx[0]["sql"].endswith(" FOR UPDATE")
            assert ctx[1]["sql"].endswith(" FOR UPDATE NOWAIT")
            assert ctx[2]["sql"].endswith(" FOR UPDATE SKIP LOCKED")
            assert ctx[3]["sql"].endswith(" FOR NO KEY UPDATE")
            assert ' FOR UPDATE OF "stochelo_s7_pg_records" NOWAIT' in ctx[4]["sql"]
            assert ' FOR NO KEY UPDATE OF "stochelo_s7_pg_records", "j1"' in ctx[5]["sql"]
            assert ctx[6]["sql"].endswith(" FOR UPDATE NOWAIT")
            assert stochelo.get_telemetry().fallback_executions == 0

        # Live 2-connection PostgreSQL row-lock contention test (NOWAIT raises, SKIP LOCKED skips R1!)
        r1_id = S7PgRecord.objects.get(code="R1").id
        raw_conn = psycopg.connect(dbname=POSTGRES_TEST_DATABASE, host="localhost", port=5432, autocommit=False)
        try:
            with raw_conn.cursor() as raw_cur:
                raw_cur.execute(
                    'SELECT "id" FROM "stochelo_s7_pg_records" WHERE "id" = %s FOR UPDATE',
                    (r1_id,),
                )
                assert raw_cur.fetchone() == (r1_id,)

            with transaction.atomic():
                stochelo.reset_telemetry()
                with pytest.raises(DatabaseError):
                    with transaction.atomic():
                        list(S7PgRecord.objects.filter(id=r1_id).select_for_update(nowait=True))

                unlocked = [
                    o.code
                    for o in S7PgRecord.objects.select_for_update(skip_locked=True).order_by("id")
                ]
                assert unlocked == ["R2", "R3", "R4"]
                assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            raw_conn.rollback()
            raw_conn.close()


def test_pg_distinct_on_select_count_exists_values_in_bulk_and_lean_oracle():
    def run_distinct():
        qs = S7PgRecord.objects.order_by("tag", "-amount", "id").distinct("tag")
        objs = [(o.tag, o.code, o.amount) for o in qs]
        cnt = qs.count()
        ex = qs.exists()
        vals = list(qs.values("tag", "code"))
        named_vl = list(qs.values_list("tag", "code", named=True))
        bulked = {k: v.code for k, v in qs.in_bulk(field_name="tag").items()}
        fk_qs = (
            S7PgRecord.objects.filter(author__isnull=False)
            .order_by("author__country", "id")
            .distinct("author__country")
        )
        fk_res = [(o.code, o.author_id) for o in fk_qs]
        fk_cnt = fk_qs.count()
        return objs, cnt, ex, vals, named_vl, bulked, fk_res, fk_cnt

    stock = run_distinct()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            native = run_distinct()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0] == [
        ("alpha", "R2", Decimal("40.25")),
        ("beta", "R3", Decimal("0.00")),
        (None, "R4", None),
    ]
    assert native[1] == 3 and native[2] is True
    assert native[5] == {"alpha": "R2", "beta": "R3", None: "R4"}
    assert native[7] == 2
    assert any("SELECT DISTINCT ON (" in q["sql"] for q in ctx)
    assert snap.fallback_executions == 0

    # Cross-check DISTINCT ON against Lean 4 oracle
    ordered_rows = [
        {"id": o.id, "tag": o.tag, "code": o.code}
        for o in S7PgRecord.objects.order_by("tag", "-amount", "id")
    ]
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(
                {
                    "op": "rich_types",
                    "all_cols": ["id", "tag", "code"],
                    "pk_col": "id",
                    "defer_mode": "only",
                    "defer_fields": ["code"],
                    "rows": ordered_rows,
                    "in_bulk_key_col": "code",
                    "in_bulk_ids": ["R1", "R3"],
                    "distinct_on_cols": ["tag"],
                    "in_atomic": True,
                    "vendor_supports_for_update": True,
                    "nowait": False,
                    "skip_locked": False,
                    "alias_names": ["a1"],
                    "annotate_names": [],
                }
            ),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    with stochelo.patch_django():
        pg_distinct_pks = list(
            S7PgRecord.objects.order_by("tag", "-amount", "id")
            .distinct("tag")
            .values_list("id", flat=True)
        )
    assert lean_out["distinct_on_pks"] == pg_distinct_pks


def test_pg_only_defer_in_bulk_contains_earliest_latest_and_alias():
    r1 = S7PgRecord.objects.get(code="R1")
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            only_objs = list(
                S7PgRecord.objects.select_related("author")
                .only("code", "author__name")
                .order_by("id")
            )
        assert len(ctx) == 1
        assert '"notes"' not in ctx[0]["sql"]
        assert '"country"' not in ctx[0]["sql"]
        assert only_objs[0].code == "R1" and only_objs[0].author.name == "Ada"
        assert "notes" in only_objs[0].get_deferred_fields()
        assert "country" in only_objs[0].author.get_deferred_fields()
        assert only_objs[0].notes == "long-note-1"

        assert S7PgRecord.objects.contains(r1) is True
        assert S7PgRecord.objects.filter(recorded_on__isnull=False).earliest().code == "R1"
        assert S7PgRecord.objects.filter(recorded_on__isnull=False).latest().code == "R3"

        with CaptureQueriesContext(connection) as empty_ctx:
            assert S7PgRecord.objects.in_bulk([]) == {}
        assert len(empty_ctx) == 0

        bulked = S7PgRecord.objects.in_bulk(["R1", "R3"], field_name="code")
        assert set(bulked.keys()) == {"R1", "R3"}

        aliased = list(
            S7PgAuthor.objects.alias(n=Count("records")).filter(n__gt=0).order_by("-n", "id")
        )
        assert [a.code for a in aliased] == ["A1", "A2"]
        assert all(not hasattr(a, "n") for a in aliased)

        assert stochelo.get_telemetry().fallback_executions == 0
