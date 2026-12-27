import datetime
from decimal import Decimal
import json
from pathlib import Path
import pickle
import subprocess
import uuid

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import NotSupportedError, connection, models, transaction
from django.db.models import Avg, Case, Count, F, Max, Min, Q, Sum, Value, When
from django.db.models.functions import Coalesce, NullIf
from django.test.utils import CaptureQueriesContext
from hypothesis import HealthCheck, given, settings as h_settings, strategies as st
import pytest

import stochelo
from stochelo.queryset import StocheloManager

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


class S7Category(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "s7_categories"
        ordering = ["id"]


class S7Ledger(models.Model):
    category = models.ForeignKey(
        S7Category, on_delete=models.CASCADE, null=True, related_name="entries"
    )
    code = models.CharField(max_length=32, unique=True)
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
        db_table = "s7_ledgers"
        ordering = ["id"]
        get_latest_by = ("recorded_on", "id")


class S7UuidDoc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    title = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        app_label = "contenttypes"
        db_table = "s7_uuid_docs"
        ordering = ["title"]


class S7OptIn(models.Model):
    code = models.CharField(max_length=32, unique=True)
    title = models.CharField(max_length=64)
    extra = models.CharField(max_length=64, default="x")
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    due = models.DateField(null=True)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        db_table = "s7_optin"
        get_latest_by = "due"


class S7FuzzItem(models.Model):
    code = models.CharField(max_length=32, unique=True)
    tag = models.CharField(max_length=16, null=True)
    label = models.CharField(max_length=32)
    score = models.IntegerField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    due = models.DateField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "s7_fuzz_items"
        ordering = ["id"]


U1 = uuid.UUID("11111111-1111-1111-1111-111111111111")
U2 = uuid.UUID("22222222-2222-2222-2222-222222222222")
U3 = uuid.UUID("33333333-3333-3333-3333-333333333333")
U4 = uuid.UUID("44444444-4444-4444-4444-444444444444")


@pytest.fixture(scope="module", autouse=True)
def setup_tables():
    with connection.schema_editor() as editor:
        editor.create_model(S7Category)
        editor.create_model(S7Ledger)
        editor.create_model(S7UuidDoc)
        editor.create_model(S7OptIn)
        editor.create_model(S7FuzzItem)

    c1 = S7Category.objects.create(code="cat-a", name="Alpha", region="NA")
    c2 = S7Category.objects.create(code="cat-b", name="Beta", region="EU")
    S7Category.objects.create(code="cat-c", name="Gamma", region=None)

    S7Ledger.objects.bulk_create(
        [
            S7Ledger(
                category=c1,
                code="L1",
                label="first",
                notes="n1",
                amount=Decimal("10.50"),
                recorded_on=datetime.date(2025, 1, 10),
                recorded_at=datetime.datetime(2025, 1, 10, 9, 15, 0),
                cutoff_time=datetime.time(9, 15, 0),
                ext_id=U1,
                payload={"kind": "invoice", "v": 1},
                active=True,
                score=10,
            ),
            S7Ledger(
                category=c1,
                code="L2",
                label="second",
                notes="n2",
                amount=Decimal("50.00"),
                recorded_on=datetime.date(2025, 6, 15),
                recorded_at=datetime.datetime(2025, 6, 15, 14, 30, 0),
                cutoff_time=datetime.time(14, 30, 0),
                ext_id=U2,
                payload=None,
                active=False,
                score=25,
            ),
            S7Ledger(
                category=c2,
                code="L3",
                label="third",
                notes="n3",
                amount=Decimal("0.00"),
                recorded_on=datetime.date(2026, 3, 20),
                recorded_at=datetime.datetime(2026, 3, 20, 18, 45, 30),
                cutoff_time=datetime.time(18, 45, 30),
                ext_id=U3,
                payload=Value(None, models.JSONField()),
                active=True,
                score=5,
            ),
            S7Ledger(
                category=None,
                code="L4",
                label="fourth",
                notes="n4",
                amount=None,
                recorded_on=None,
                recorded_at=None,
                cutoff_time=None,
                ext_id=None,
                payload={"kind": "credit", "tags": ["a", "b"]},
                active=True,
                score=None,
            ),
        ]
    )

    S7OptIn.objects.bulk_create(
        [
            S7OptIn(code="O1", title="one", extra="e1", amount=Decimal("12.34"), due=datetime.date(2025, 2, 1)),
            S7OptIn(code="O2", title="two", extra="e2", amount=Decimal("56.78"), due=datetime.date(2026, 2, 1)),
        ]
    )
    yield


def _snap_ledger(obj: S7Ledger) -> tuple:
    return (
        obj.id,
        obj.code,
        obj.label,
        obj.amount,
        obj.recorded_on,
        obj.recorded_at,
        obj.cutoff_time,
        obj.ext_id,
        obj.payload,
        obj.active,
        type(obj.active),
        obj.score,
    )


def test_rich_field_types_filter_exclude_order_values_and_writes():
    queries = [
        lambda: S7Ledger.objects.filter(amount=Decimal("10.50")),
        lambda: S7Ledger.objects.filter(amount__gte=Decimal("10.50")),
        lambda: S7Ledger.objects.filter(amount__range=(Decimal("0.00"), Decimal("50.00"))),
        lambda: S7Ledger.objects.exclude(amount=Decimal("10.50")),
        lambda: S7Ledger.objects.filter(recorded_on=datetime.date(2025, 6, 15)),
        lambda: S7Ledger.objects.filter(recorded_on__gt=datetime.date(2025, 2, 1)),
        lambda: S7Ledger.objects.exclude(recorded_on=datetime.date(2025, 6, 15)),
        lambda: S7Ledger.objects.filter(recorded_at__gte=datetime.datetime(2025, 6, 15, 0, 0, 0)),
        lambda: S7Ledger.objects.filter(cutoff_time__lt=datetime.time(15, 0, 0)),
        lambda: S7Ledger.objects.filter(ext_id=U2),
        lambda: S7Ledger.objects.filter(ext_id__in=[U1, U3]),
        lambda: S7Ledger.objects.exclude(ext_id=U1),
        lambda: S7Ledger.objects.filter(payload={"kind": "invoice", "v": 1}),
        lambda: S7Ledger.objects.filter(payload=None),
        lambda: S7Ledger.objects.filter(payload__isnull=True),
        lambda: S7Ledger.objects.filter(payload__isnull=False),
        lambda: S7Ledger.objects.exclude(payload={"kind": "invoice", "v": 1}),
        lambda: S7Ledger.objects.order_by("-amount", "recorded_on", "id"),
    ]
    for build_qs in queries:
        stock = [_snap_ledger(o) for o in build_qs()]
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = [_snap_ledger(o) for o in build_qs()]
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0

    # Verify JSON exact=None matches JSON 'null' (L3), while payload__isnull=True matches SQL NULL (L2)
    with stochelo.patch_django():
        assert [o.code for o in S7Ledger.objects.filter(payload=None)] == ["L3"]
        assert [o.code for o in S7Ledger.objects.filter(payload__isnull=True)] == ["L2"]

    # Values on rich fields
    stock_vals = list(
        S7Ledger.objects.order_by("id").values("code", "amount", "recorded_on", "ext_id", "payload")
    )
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_vals = list(
            S7Ledger.objects.order_by("id").values(
                "code", "amount", "recorded_on", "ext_id", "payload"
            )
        )
        assert native_vals == stock_vals
        assert stochelo.get_telemetry().fallback_executions == 0

    # Native create, bulk_create, update with rich fields + UUID PK (rolled back cleanly)
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                created = S7Ledger.objects.create(
                    code="L_CREATE",
                    label="created",
                    amount=Decimal("77.25"),
                    recorded_on=datetime.date(2026, 7, 1),
                    recorded_at=datetime.datetime(2026, 7, 1, 10, 20, 30),
                    cutoff_time=datetime.time(10, 20, 30),
                    ext_id=U4,
                    payload={"ok": True},
                    active=True,
                    score=99,
                )
                assert created.pk is not None
                assert created.amount == Decimal("77.25")
                assert created.ext_id == U4
                assert created.payload == {"ok": True}
                fetched = S7Ledger.objects.get(ext_id=U4)
                assert _snap_ledger(fetched) == _snap_ledger(created)

                bulk_rows = S7Ledger.objects.bulk_create(
                    [
                        S7Ledger(
                            code="L_B1",
                            label="b1",
                            amount=Decimal("1.11"),
                            recorded_on=datetime.date(2026, 8, 1),
                            ext_id=uuid.uuid4(),
                            payload={"b": 1},
                        ),
                        S7Ledger(
                            code="L_B2",
                            label="b2",
                            amount=None,
                            recorded_on=None,
                            ext_id=None,
                            payload=None,
                        ),
                    ]
                )
                assert len(bulk_rows) == 2 and all(r.pk is not None for r in bulk_rows)

                updated = S7Ledger.objects.filter(code="L_B1").update(
                    amount=Decimal("2.22"),
                    recorded_on=datetime.date(2026, 8, 2),
                    payload={"b": 2},
                )
                assert updated == 1
                reloaded = S7Ledger.objects.get(code="L_B1")
                assert reloaded.amount == Decimal("2.22")
                assert reloaded.recorded_on == datetime.date(2026, 8, 2)
                assert reloaded.payload == {"b": 2}

                # UUID primary key create() / create(id=None) / bulk_create()
                d1 = S7UuidDoc.objects.create(title="doc1", amount=Decimal("5.00"))
                d2 = S7UuidDoc.objects.create(id=None, title="doc2", amount=Decimal("6.00"))
                assert isinstance(d1.id, uuid.UUID) and isinstance(d2.id, uuid.UUID)
                assert d1.id != d2.id
                b_docs = S7UuidDoc.objects.bulk_create(
                    [S7UuidDoc(title="doc3"), S7UuidDoc(id=None, title="doc4")]
                )
                assert all(isinstance(d.id, uuid.UUID) for d in b_docs)
                assert S7UuidDoc.objects.in_bulk([d1.id, d2.id])[d1.id].title == "doc1"

                assert stochelo.get_telemetry().fallback_executions == 0
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        assert S7Ledger.objects.filter(code="L_CREATE").exists() is False
        assert S7UuidDoc.objects.count() == 0


def test_rich_types_in_case_coalesce_nullif_and_aggregates():
    def run_exprs():
        agg = S7Ledger.objects.aggregate(
            sum_amt=Sum("amount"),
            avg_amt=Avg("amount"),
            min_amt=Min("amount"),
            max_amt=Max("amount"),
            min_d=Min("recorded_on"),
            max_dt=Max("recorded_at"),
            min_t=Min("cutoff_time"),
        )
        empty_agg = S7Ledger.objects.none().aggregate(
            sum_def=Sum("amount", default=Decimal("0.00")),
            min_d=Min("recorded_on"),
        )
        ann = list(
            S7Ledger.objects.annotate(
                safe_amt=Coalesce("amount", Value(Decimal("0.00"))),
                nz_amt=NullIf("amount", Value(Decimal("0.00"))),
                safe_date=Coalesce("recorded_on", Value(datetime.date(2020, 1, 1))),
                safe_uuid=Coalesce("ext_id", Value(U4)),
                capped=Case(
                    When(amount__gte=Decimal("20.00"), then=Value(Decimal("20.00"))),
                    default=F("amount"),
                ),
            )
            .order_by("id")
            .values("code", "safe_amt", "nz_amt", "safe_date", "safe_uuid", "capped")
        )
        filtered_case = [
            o.code
            for o in S7Ledger.objects.annotate(
                capped=Case(
                    When(amount__gte=Decimal("20.00"), then=Value(Decimal("20.00"))),
                    default=F("amount"),
                )
            )
            .filter(Q(capped=20) & Q(capped=Decimal("20.00")))
            .order_by("id")
        ]
        return agg, empty_agg, ann, filtered_case

    stock = run_exprs()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_exprs()
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_empty_short_circuits == 1
        assert snap.native_executions == 4

        with CaptureQueriesContext(connection) as ctx:
            z = S7Ledger.objects.none().aggregate(s=Sum("amount", default=Decimal("0.00")))
            assert z == {"s": Decimal("0.00")}
        assert len(ctx) == 0

    assert native == stock
    assert isinstance(native[0]["sum_amt"], Decimal)
    assert native[0]["sum_amt"] == Decimal("60.50")
    assert native[3] == ["L2"]


def test_only_and_defer_projection_chaining_lazy_load_and_select_related():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            objs_only = list(S7Ledger.objects.only("label").order_by("id"))
        assert len(ctx) == 1
        sql_only = ctx[0]["sql"]
        assert '"notes"' not in sql_only and '"payload"' not in sql_only
        assert '"id"' in sql_only and '"label"' in sql_only
        first = objs_only[0]
        deferred_fields = first.get_deferred_fields()
        assert "id" not in deferred_fields
        assert "label" not in deferred_fields
        assert "notes" in deferred_fields and "amount" in deferred_fields

        # Accessing deferred field triggers 1 lazy refresh query matching Django
        with CaptureQueriesContext(connection) as lazy_ctx:
            assert first.notes == "n1"
        assert len(lazy_ctx) == 1
        assert "notes" not in first.get_deferred_fields()

        # defer("id") ALWAYS keeps PK loaded
        pk_def = S7Ledger.objects.defer("id", "notes").order_by("id").first()
        assert "id" not in pk_def.get_deferred_fields()
        assert pk_def.get_deferred_fields() == {"notes"}
        assert pk_def.id == first.id

        # Chaining semantics matching Django
        assert S7Ledger.objects.defer("notes").defer("payload").first().get_deferred_fields() == {
            "notes",
            "payload",
        }
        assert S7Ledger.objects.defer("notes").defer(None).first().get_deferred_fields() == set()
        assert S7Ledger.objects.defer("notes").only("notes").first().get_deferred_fields() == set()
        assert S7Ledger.objects.only("label").defer("label").first().get_deferred_fields() == set()
        c_only = S7Ledger.objects.only("label", "notes").defer("notes").first()
        assert "label" not in c_only.get_deferred_fields()
        assert "notes" in c_only.get_deferred_fields()

        # select_related + only / defer
        with CaptureQueriesContext(connection) as sr_ctx:
            sr_objs = list(
                S7Ledger.objects.select_related("category")
                .only("label", "category__name")
                .order_by("id")
            )
        assert len(sr_ctx) == 1
        assert '"region"' not in sr_ctx[0]["sql"]
        assert '"notes"' not in sr_ctx[0]["sql"]
        assert sr_objs[0].label == "first"
        assert sr_objs[0].category.name == "Alpha"
        assert "region" in sr_objs[0].category.get_deferred_fields()
        assert "name" not in sr_objs[0].category.get_deferred_fields()
        assert sr_objs[3].category is None

        sr_def = (
            S7Ledger.objects.select_related("category")
            .defer("notes", "category__region")
            .order_by("id")
            .first()
        )
        assert "notes" in sr_def.get_deferred_fields()
        assert "region" in sr_def.category.get_deferred_fields()
        assert "name" not in sr_def.category.get_deferred_fields()

        assert stochelo.get_telemetry().fallback_executions == 0

        # Error parity
        with pytest.raises(TypeError, match="Cannot pass None as an argument to only"):
            S7Ledger.objects.only(None)
        with pytest.raises(TypeError, match="Cannot call defer"):
            S7Ledger.objects.values("label").defer("notes")
        with pytest.raises(TypeError, match="Cannot call only"):
            S7Ledger.objects.values_list("label").only("label")
        with pytest.raises(FieldError):
            list(S7Ledger.objects.select_related("category").only("label"))
        with pytest.raises(FieldError):
            list(S7Ledger.objects.select_related("category").defer("category"))
        with pytest.raises(FieldDoesNotExist):
            list(S7Ledger.objects.defer("nonexistent_col"))


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("shape", ["only", "annotation", "related"])
def test_in_bulk_reads_current_rows_without_changing_queryset_cache(warm, shape):
    with transaction.atomic(), stochelo.patch_django():
        entry = S7Ledger.objects.create(code="cache", label="original")
        source = S7Ledger.objects.filter(pk=entry.pk)
        if shape == "only":
            rows = source.only("label")
        elif shape == "annotation":
            rows = source.annotate(current=F("label"))
        else:
            rows = source.select_related("category")

        if warm:
            assert [obj.label for obj in rows] == ["original"]
        source.update(label="first")
        assert rows.in_bulk()[entry.pk].label == "first"
        source.update(label="second")
        assert rows.in_bulk()[entry.pk].label == "second"
        assert [obj.label for obj in rows] == ["original" if warm else "second"]
        transaction.set_rollback(True)


def test_in_bulk_fast_path_unique_field_and_zero_query_empty():
    all_ids = list(S7Ledger.objects.order_by("id").values_list("id", flat=True))
    stock_all = {k: _snap_ledger(v) for k, v in S7Ledger.objects.in_bulk().items()}
    stock_sub = {k: _snap_ledger(v) for k, v in S7Ledger.objects.in_bulk([all_ids[0], all_ids[2]]).items()}
    stock_code = {
        k: _snap_ledger(v)
        for k, v in S7Ledger.objects.in_bulk(["L2", "L4"], field_name="code").items()
    }

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_all = {k: _snap_ledger(v) for k, v in S7Ledger.objects.in_bulk().items()}
        nat_sub = {
            k: _snap_ledger(v) for k, v in S7Ledger.objects.in_bulk([all_ids[0], all_ids[2]]).items()
        }
        nat_code = {
            k: _snap_ledger(v)
            for k, v in S7Ledger.objects.in_bulk(["L2", "L4"], field_name="code").items()
        }
        with CaptureQueriesContext(connection) as empty_ctx:
            assert S7Ledger.objects.in_bulk([]) == {}
            assert S7Ledger.objects.in_bulk([], field_name="code") == {}
        assert len(empty_ctx) == 0

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 5
        assert snap.native_empty_short_circuits == 2
        assert snap.fallback_executions == 0

        # Error parity
        with pytest.raises(TypeError, match="Cannot use 'limit' or 'offset' with in_bulk"):
            S7Ledger.objects.all()[:2].in_bulk()
        if django.VERSION < (6, 1):
            with pytest.raises(TypeError, match="in_bulk\\(\\) cannot be used with values"):
                S7Ledger.objects.values("id").in_bulk()
        with pytest.raises(ValueError, match="must be a unique field"):
            S7Ledger.objects.in_bulk(field_name="label")

    assert nat_all == stock_all
    assert nat_sub == stock_sub
    assert nat_code == stock_code


def test_contains_earliest_latest_alias_named_values_and_sqlite_guards():
    first_obj = S7Ledger.objects.order_by("id").first()
    last_obj = S7Ledger.objects.order_by("id").last()
    cat_obj = S7Category.objects.first()

    stock_named = list(
        S7Ledger.objects.order_by("id").values_list("id", "code", "amount", "active", named=True)
    )
    stock_named_fk = list(
        S7Ledger.objects.order_by("id").values_list("code", "category__name", named=True)
    )
    stock_alias_scalar = [
        o.code
        for o in S7Ledger.objects.alias(double_score=F("score") * 2)
        .filter(double_score__gte=20)
        .order_by("-double_score")
    ]
    stock_alias_agg = [
        c.code
        for c in S7Category.objects.alias(n=Count("entries")).filter(n__gt=0).order_by("-n", "id")
    ]
    stock_earliest = S7Ledger.objects.filter(recorded_on__isnull=False).earliest().code
    stock_latest = S7Ledger.objects.filter(recorded_on__isnull=False).latest().code
    stock_rev_earliest = S7Ledger.objects.filter(recorded_on__isnull=False).reverse().earliest("id").code
    stock_rev_latest = S7Ledger.objects.filter(recorded_on__isnull=False).reverse().latest("id").code

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        # contains
        assert S7Ledger.objects.contains(first_obj) is True
        assert S7Ledger.objects.filter(active=False).contains(first_obj) is False
        assert S7Ledger.objects.contains(cat_obj) is False
        cached_qs = S7Ledger.objects.filter(active=True)
        _ = list(cached_qs)
        with CaptureQueriesContext(connection) as cache_ctx:
            assert cached_qs.contains(first_obj) is True
        assert len(cache_ctx) == 0

        # earliest / latest (including Meta.get_latest_by & reverse() parity)
        assert S7Ledger.objects.filter(recorded_on__isnull=False).earliest().code == stock_earliest
        assert S7Ledger.objects.filter(recorded_on__isnull=False).latest().code == stock_latest
        assert (
            S7Ledger.objects.filter(recorded_on__isnull=False).reverse().earliest("id").code
            == stock_rev_earliest
        )
        assert (
            S7Ledger.objects.filter(recorded_on__isnull=False).reverse().latest("id").code
            == stock_rev_latest
        )

        # alias (scalar + agg + promotion)
        alias_objs = list(
            S7Ledger.objects.alias(double_score=F("score") * 2)
            .filter(double_score__gte=20)
            .order_by("-double_score")
        )
        assert [o.code for o in alias_objs] == stock_alias_scalar
        assert all(not hasattr(o, "double_score") for o in alias_objs)
        promoted = list(
            S7Ledger.objects.alias(double_score=F("score") * 2)
            .annotate(double_score=F("double_score"))
            .filter(double_score__gte=20)
            .order_by("-double_score")
        )
        assert [(o.code, o.double_score) for o in promoted] == [("L2", 50), ("L1", 20)]

        alias_cats = list(
            S7Category.objects.alias(n=Count("entries")).filter(n__gt=0).order_by("-n", "id")
        )
        assert [c.code for c in alias_cats] == stock_alias_agg
        assert all(not hasattr(c, "n") for c in alias_cats)

        # values_list(named=True) + pickling
        nat_named = list(
            S7Ledger.objects.order_by("id").values_list("id", "code", "amount", "active", named=True)
        )
        nat_named_fk = list(
            S7Ledger.objects.order_by("id").values_list("code", "category__name", named=True)
        )
        assert nat_named == stock_named
        assert nat_named_fk == stock_named_fk
        assert nat_named[0].code == "L1" and type(nat_named[0].active) is bool
        assert pickle.loads(pickle.dumps(nat_named[0])) == nat_named[0]

        # select_for_update on SQLite runs natively as no-op (matching Django)
        sfu_codes = [o.code for o in S7Ledger.objects.select_for_update().order_by("id")]
        assert sfu_codes == ["L1", "L2", "L3", "L4"]

        assert stochelo.get_telemetry().fallback_executions == 0

        # Guard & error parity
        with pytest.raises(ValueError, match="nowait option cannot be used with skip_locked"):
            S7Ledger.objects.select_for_update(nowait=True, skip_locked=True)
        with pytest.raises(NotSupportedError, match="DISTINCT ON fields is not supported"):
            list(S7Ledger.objects.order_by("label").distinct("label"))
        with pytest.raises(NotSupportedError, match="DISTINCT ON fields is not supported"):
            S7Ledger.objects.order_by("label").distinct("label").count()
        with pytest.raises(NotSupportedError, match="DISTINCT ON fields is not supported"):
            S7Ledger.objects.order_by("label").distinct("label").exists()
        with pytest.raises(ValueError, match="unsaved objects"):
            S7Ledger.objects.contains(S7Ledger(code="unsaved", label="u"))
        with pytest.raises(TypeError, match="must be a model instance"):
            S7Ledger.objects.contains("not_a_model")
        with pytest.raises(TypeError, match="after .values"):
            S7Ledger.objects.values("id").contains(first_obj)
        with pytest.raises(S7Ledger.DoesNotExist):
            S7Ledger.objects.none().earliest("id")
        with pytest.raises(TypeError, match="once a slice has been taken"):
            S7Ledger.objects.all()[:1].latest("id")
        with pytest.raises(ValueError, match="get_latest_by"):
            S7Category.objects.earliest()
        with pytest.raises(FieldError, match="Cannot select the 'ds' alias"):
            list(S7Ledger.objects.alias(ds=F("score") * 2).values("code", "ds"))
        with pytest.raises(FieldError, match="Cannot aggregate over the 'ds' alias"):
            S7Ledger.objects.alias(ds=F("score") * 2).aggregate(s=Sum("ds"))


def test_rich_types_opt_in_manager():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()
    first = S7OptIn.objects.earliest()
    latest = S7OptIn.objects.latest()
    assert first.code == "O1" and latest.code == "O2"
    assert S7OptIn.objects.contains(first) is True
    bulked = S7OptIn.objects.in_bulk(["O1", "O2"], field_name="code")
    assert set(bulked.keys()) == {"O1", "O2"}
    assert S7OptIn.objects.in_bulk([]) == {}
    only_obj = S7OptIn.objects.only("title").order_by("id").first()
    assert "extra" in only_obj.get_deferred_fields()
    rows = list(S7OptIn.objects.alias(a=F("amount")).filter(a__gt=Decimal("20.00")).values_list("code", "amount", named=True))
    assert len(rows) == 1 and rows[0].code == "O2" and rows[0].amount == Decimal("56.78")
    snap = stochelo.get_telemetry()
    assert snap.native_executions >= 6
    assert snap.native_empty_short_circuits >= 1
    assert snap.fallback_executions == 0


def _run_lean_oracle(payload: dict) -> dict:
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


_FUZZ_ROW_ST = st.tuples(
    st.one_of(st.none(), st.sampled_from(["a", "b", "c"])),
    st.sampled_from(["x", "y", "z"]),
    st.one_of(st.none(), st.integers(min_value=-50, max_value=50)),
    st.one_of(st.none(), st.integers(min_value=0, max_value=5000)),
    st.one_of(st.none(), st.integers(min_value=0, max_value=365)),
)


@h_settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    rows_spec=st.lists(_FUZZ_ROW_ST, min_size=1, max_size=8),
    defer_mode=st.sampled_from(["defer", "only"]),
    defer_fields=st.lists(
        st.sampled_from(["id", "code", "tag", "label", "score", "amount", "due"]),
        min_size=0,
        max_size=4,
        unique=True,
    ),
    bulk_subset_kind=st.sampled_from(["none", "empty", "subset"]),
    in_atomic=st.booleans(),
    vendor_locks=st.booleans(),
    nowait=st.booleans(),
    skip_locked=st.booleans(),
)
def test_hypothesis_lean_oracle_rich_types_defer_in_bulk_alias(
    rows_spec,
    defer_mode,
    defer_fields,
    bulk_subset_kind,
    in_atomic,
    vendor_locks,
    nowait,
    skip_locked,
):
    S7FuzzItem.objects.all().delete()
    base_date = datetime.date(2025, 1, 1)
    objs = []
    for idx, (tag, label, score, cents, day_off) in enumerate(rows_spec):
        objs.append(
            S7FuzzItem(
                code=f"F{idx}",
                tag=tag,
                label=label,
                score=score,
                amount=(Decimal(cents) / Decimal(100)) if cents is not None else None,
                due=(base_date + datetime.timedelta(days=day_off)) if day_off is not None else None,
            )
        )
    created = S7FuzzItem.objects.bulk_create(objs)
    all_cols = ["id", "code", "tag", "label", "score", "amount", "due"]
    oracle_rows = [
        {
            "id": o.id,
            "code": o.code,
            "tag": o.tag,
            "label": o.label,
            "score": o.score,
            "amount": int(o.amount * 100) if o.amount is not None else None,
            "due": (o.due - base_date).days if o.due is not None else None,
        }
        for o in created
    ]

    if bulk_subset_kind == "none":
        in_bulk_ids = None
    elif bulk_subset_kind == "empty":
        in_bulk_ids = []
    else:
        in_bulk_ids = [created[i].code for i in range(0, len(created), 2)]

    lean_out = _run_lean_oracle(
        {
            "op": "rich_types",
            "all_cols": all_cols,
            "pk_col": "id",
            "defer_mode": defer_mode,
            "defer_fields": defer_fields,
            "rows": oracle_rows,
            "in_bulk_key_col": "code",
            "in_bulk_ids": in_bulk_ids,
            "distinct_on_cols": ["tag"],
            "in_atomic": in_atomic,
            "vendor_supports_for_update": vendor_locks,
            "nowait": nowait,
            "skip_locked": skip_locked,
            "alias_names": ["a_score"],
            "annotate_names": ["ann_score"],
        }
    )

    # 1. Verify defer/only projection & hydrated fields match Lean 4 oracle == stochelo == Django
    def build_defer_qs():
        base = S7FuzzItem.objects.order_by("id")
        if not defer_fields:
            return base
        return base.only(*defer_fields) if defer_mode == "only" else base.defer(*defer_fields)

    stock_def = list(build_defer_qs())
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_def = list(build_defer_qs())
        nat_bulk = S7FuzzItem.objects.in_bulk(in_bulk_ids, field_name="code")
        nat_alias = list(
            S7FuzzItem.objects.alias(a_score=Coalesce("score", Value(0)))
            .annotate(ann_score=Coalesce("score", Value(0)))
            .order_by("id")
        )
        snap = stochelo.get_telemetry()

    assert snap.fallback_executions == 0
    assert len(nat_def) == len(stock_def) == len(lean_out["hydrated_rows"])

    # When defer_fields is empty in `only()`, Django loads all fields (no-op).
    expected_selected = set(all_cols if not defer_fields else lean_out["selected_cols"])
    assert "id" in expected_selected

    for s_obj, n_obj, o_row in zip(stock_def, nat_def, lean_out["hydrated_rows"]):
        assert n_obj.get_deferred_fields() == s_obj.get_deferred_fields()
        assert set(all_cols) - n_obj.get_deferred_fields() == expected_selected
        for col in expected_selected:
            assert n_obj.__dict__[col] == s_obj.__dict__[col]
        if defer_fields:
            for col in all_cols:
                if o_row[col] == "__DEFERRED__":
                    assert col in n_obj.get_deferred_fields()
                else:
                    assert col not in n_obj.get_deferred_fields()

    # 2. Verify in_bulk matches Lean 4 oracle == stochelo == Django
    stock_bulk = S7FuzzItem.objects.in_bulk(in_bulk_ids, field_name="code")
    expected_bulk_map = {entry["key"]: entry["pk"] for entry in lean_out["in_bulk"]}
    assert {k: v.id for k, v in nat_bulk.items()} == {k: v.id for k, v in stock_bulk.items()}
    assert {k: v.id for k, v in nat_bulk.items()} == expected_bulk_map

    # 3. Verify alias output-column invariance matches Lean 4 oracle
    assert "a_score" not in lean_out["output_cols"]
    assert "ann_score" in lean_out["output_cols"]
    assert all((not hasattr(o, "a_score")) and hasattr(o, "ann_score") for o in nat_alias)

    # 4. Verify select_for_update validation oracle agreement
    expected_lock = (
        "err_invalid_options"
        if (nowait and skip_locked)
        else ("err_outside_transaction" if (vendor_locks and not in_atomic) else "ok")
    )
    assert lean_out["for_update_status"] == expected_lock
