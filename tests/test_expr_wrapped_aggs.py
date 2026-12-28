import datetime
from decimal import Decimal
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import (
    Avg,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    Window,
)
from django.db.models.functions import Abs, Cast, Coalesce, ExtractYear, Greatest, Lag, Least, NullIf
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo._native import NativeAgg, NativeExpr, NativeQueryPlan, NativeSchema


class EwaAccount(models.Model):
    code = models.CharField(max_length=32)
    region = models.CharField(max_length=16)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ewa_accounts"
        ordering = ["id"]


class EwaLedgerEntry(models.Model):
    account = models.ForeignKey(
        EwaAccount, on_delete=models.CASCADE, related_name="entries"
    )
    category = models.CharField(max_length=32)
    status = models.CharField(max_length=16)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    fee = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    qty = models.IntegerField(null=True)
    bonus_qty = models.IntegerField(null=True)
    big_qty = models.BigIntegerField(null=True)
    rate = models.FloatField(null=True)
    posted_on = models.DateField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ewa_entries"
        ordering = ["id"]


class EwaEmptyLedger(models.Model):
    category = models.CharField(max_length=32)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    qty = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ewa_empty_ledger"
        ordering = ["id"]


EWA_MODELS = (EwaAccount, EwaLedgerEntry, EwaEmptyLedger)
EWA_DROP_ORDER = (
    "stochelo_ewa_entries",
    "stochelo_ewa_accounts",
    "stochelo_ewa_empty_ledger",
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


def _seed_ewa_data(alias: str) -> dict:
    a1 = EwaAccount.objects.using(alias).create(code="A-100", region="north")
    a2 = EwaAccount.objects.using(alias).create(code="A-200", region="south")
    a3 = EwaAccount.objects.using(alias).create(code="A-300", region="east")

    EwaLedgerEntry.objects.using(alias).bulk_create(
        [
            EwaLedgerEntry(
                account=a1,
                category="sales",
                status="posted",
                amount=Decimal("10.50"),
                fee=Decimal("1.25"),
                qty=3,
                bonus_qty=1,
                big_qty=7,
                rate=1.5,
                posted_on=datetime.date(2025, 3, 15),
            ),
            EwaLedgerEntry(
                account=a1,
                category="sales",
                status="posted",
                amount=Decimal("20.25"),
                fee=Decimal("2.00"),
                qty=4,
                bonus_qty=2,
                big_qty=2,
                rate=2.5,
                posted_on=datetime.date(2025, 1, 10),
            ),
            EwaLedgerEntry(
                account=a1,
                category="sales",
                status="pending",
                amount=Decimal("99.00"),
                fee=Decimal("5.00"),
                qty=10,
                bonus_qty=0,
                big_qty=100,
                rate=0.5,
                posted_on=datetime.date(2025, 6, 1),
            ),
            EwaLedgerEntry(
                account=a2,
                category="refund",
                status="pending",
                amount=Decimal("5.00"),
                fee=Decimal("0.50"),
                qty=2,
                bonus_qty=3,
                big_qty=5,
                rate=4.0,
                posted_on=datetime.date(2024, 11, 20),
            ),
            EwaLedgerEntry(
                account=a2,
                category="blank",
                status="posted",
                amount=None,
                fee=None,
                qty=None,
                bonus_qty=None,
                big_qty=None,
                rate=None,
                posted_on=None,
            ),
        ]
    )
    return {"accounts": [a1, a2, a3]}


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in EWA_MODELS:
            ed.create_model(mdl)
    _seed_ewa_data(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "ewa_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in EWA_MODELS:
            ed.create_model(mdl)
    _seed_ewa_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "ewa_pg_stock"
    cfg = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    try:
        _register_alias(alias, cfg)
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in EWA_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        with conn.schema_editor() as ed:
            for mdl in EWA_MODELS:
                ed.create_model(mdl)
        _seed_ewa_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in EWA_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


def _freeze_with_types(obj):
    if isinstance(obj, dict):
        return {k: _freeze_with_types(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_freeze_with_types(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_freeze_with_types(x) for x in obj)
    return (type(obj).__name__, obj)


def _assert_parity(fn, *, expect_zero_fallbacks: bool = True, use_direct_wire: bool = False):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()

    assert _freeze_with_types(native) == _freeze_with_types(stock)
    if expect_zero_fallbacks:
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"
        assert snap.native_executions >= 1
    return native, snap


def _run_grouped_values_annotate_suite(alias: str, *, use_direct_wire: bool = False):
    def run_all():
        # Mixed wrapped-agg Coalesce(-Sum(filter=...)), distinct filtered Count, and Min
        q1 = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(
                    -Sum("amount", filter=Q(status="posted")),
                    Value(Decimal(0)),
                ),
                completed_typed=Coalesce(
                    -Sum("amount", filter=Q(status="posted")),
                    Value(Decimal(0)),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                completed_int_zero=Coalesce(
                    -Sum("amount", filter=Q(status="posted")),
                    Value(0),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                posted_count=Count("id", distinct=True, filter=Q(status="posted")),
                earliest=Min("posted_on"),
                top_amount=Max("amount"),
            )
            .order_by("category")
        )

        # Arithmetic on multiple aggregates + negation + int/float/decimal promotion
        q2 = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                sum_qty_pair=Sum("qty") + Sum("bonus_qty"),
                sum_dec_pair=Sum("amount") + Sum("fee"),
                net_dec=Sum("amount") - Sum("fee"),
                neg_pair=-(Sum("amount") + Sum("fee")),
                doubled_dec=Sum("amount") * Value(2),
                zero_minus_dec=Value(0) - Sum("amount"),
                half_qty_float=Sum("qty") / Value(2.0),
                avg_doubled=Avg("qty") * Value(2),
                neg_big=Coalesce(-Sum("big_qty", filter=Q(status="posted")), Value(0)),
                coalesce_qty=Coalesce(Sum("qty"), Value(0)),
                coalesce_avg=Coalesce(Avg("qty"), Value(0.0)),
            )
            .order_by("category")
        )

        # Cast, Abs, Greatest, Least, NullIf, ExpressionWrapper, ExtractYear wrapping aggregates
        q3 = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                cast_float=Cast(Sum("qty"), output_field=FloatField()),
                cast_dec=Cast(Sum("qty"), output_field=DecimalField(max_digits=10, decimal_places=2)),
                cast_amt_float=Cast(Sum("amount"), output_field=FloatField()),
                abs_neg_amt=Abs(-Sum("amount")),
                gt_qty=Greatest(Coalesce(Sum("qty"), Value(0)), Value(5)),
                lt_qty=Least(Coalesce(Sum("qty"), Value(0)), Value(5)),
                nullif_qty=NullIf(Coalesce(Sum("qty"), Value(0)), Value(0)),
                wrapped_float=ExpressionWrapper(Sum("qty") * Value(2), output_field=FloatField()),
                min_year=ExtractYear(Min("posted_on")),
            )
            .order_by("category")
        )

        # Chained annotate referencing an earlier aggregate via F(...)
        q4 = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(raw_sum=Sum("amount", filter=Q(status="posted")))
            .annotate(
                neg_ref=-F("raw_sum"),
                safe_ref=Coalesce(-F("raw_sum"), Value(Decimal(0))),
            )
            .order_by("category")
        )

        # values_list with wrapped aggregate annotations
        q5 = list(
            EwaLedgerEntry.objects.using(alias)
            .values_list("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .order_by("category")
        )

        # Ungrouped column inside aggregate expression promotes column to GROUP BY (required on PG)
        q6 = list(
            EwaLedgerEntry.objects.using(alias)
            .filter(qty__isnull=False)
            .values("category")
            .annotate(sum_plus_col=Sum("qty") + F("qty"))
            .order_by("category", "sum_plus_col")
        )

        return q1, q2, q3, q4, q5, q6

    res, snap = _assert_parity(run_all, use_direct_wire=use_direct_wire)
    assert snap.native_executions == 6
    q1 = res[0]
    by_cat = {r["category"]: r for r in q1}
    assert by_cat["sales"]["completed"] == Decimal("-30.75")
    assert by_cat["sales"]["posted_count"] == 2
    assert by_cat["refund"]["completed"] == Decimal("0")
    assert by_cat["refund"]["posted_count"] == 0
    assert by_cat["blank"]["completed"] == Decimal("0")
    assert by_cat["blank"]["posted_count"] == 1
    assert by_cat["blank"]["earliest"] is None


def _run_model_annotate_and_unary_neg_suite(alias: str, *, use_direct_wire: bool = False):
    def run_all():
        # Model.objects.annotate with reverse FK wrapped aggregates (including account with 0 entries)
        q_rev = [
            (a.code, a.completed, a.posted_cnt, a.total_qty_plus_bonus)
            for a in EwaAccount.objects.using(alias)
            .annotate(
                completed=Coalesce(
                    -Sum("entries__amount", filter=Q(entries__status="posted")),
                    Value(Decimal(0)),
                ),
                posted_cnt=Count("entries", distinct=True, filter=Q(entries__status="posted")),
                total_qty_plus_bonus=Coalesce(
                    Sum("entries__qty") + Sum("entries__bonus_qty"),
                    Value(0),
                ),
            )
            .order_by("code")
        ]

        # Unary negation on plain fields (-F("amount"), -F("qty"), -F("rate"), -(F+F))
        q_neg_f = list(
            EwaLedgerEntry.objects.using(alias)
            .annotate(
                neg_amt=-F("amount"),
                neg_qty=-F("qty"),
                neg_rate=-F("rate"),
                neg_sum_cols=-(F("qty") + F("bonus_qty")),
                dec_plus_dec=F("amount") + F("fee"),
                dec_minus_fee=F("amount") - F("fee"),
                dec_times_two=F("amount") * Value(2),
            )
            .order_by("id")
            .values(
                "id",
                "neg_amt",
                "neg_qty",
                "neg_rate",
                "neg_sum_cols",
                "dec_plus_dec",
                "dec_minus_fee",
                "dec_times_two",
            )
        )

        # Model.objects.annotate with scalar -F(...) + filter against -F(...)
        q_neg_filter = [
            e.id
            for e in EwaLedgerEntry.objects.using(alias)
            .annotate(neg_amt=-F("amount"))
            .filter(neg_amt__lt=Decimal("-15.00"))
            .order_by("id")
        ]

        return q_rev, q_neg_f, q_neg_filter

    res, snap = _assert_parity(run_all, use_direct_wire=use_direct_wire)
    assert snap.native_executions == 3
    assert res[0] == [
        ("A-100", Decimal("-30.75"), 2, 20),
        ("A-200", Decimal("0"), 1, 5),
        ("A-300", Decimal("0"), 0, 0),
    ]


def _run_aggregate_suite(alias: str, *, use_direct_wire: bool = False):
    def run_populated():
        agg1 = EwaLedgerEntry.objects.using(alias).aggregate(
            completed=Coalesce(
                -Sum("amount", filter=Q(status="posted")),
                Value(Decimal(0)),
            ),
            completed_typed=Coalesce(
                -Sum("amount", filter=Q(status="posted")),
                Value(Decimal(0)),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
            sum_pair=Sum("qty") + Sum("bonus_qty"),
            sum_dec_pair=Sum("amount") + Sum("fee"),
            neg_sum_amt=-Sum("amount"),
            neg_big=-Sum("big_qty"),
            cast_float=Cast(Sum("qty"), output_field=FloatField()),
            cast_dec=Cast(Sum("qty"), output_field=DecimalField(max_digits=10, decimal_places=2)),
            abs_neg=Abs(-Sum("amount")),
            cnt_plus_five=Count("id") + Value(5),
            bare_cnt=Count("id", distinct=True, filter=Q(status="posted")),
        )
        # Filtered queryset matching 0 rows
        agg_no_match = EwaLedgerEntry.objects.using(alias).filter(category="missing").aggregate(
            coal_dec=Coalesce(Sum("amount"), Value(Decimal(0))),
            coal_neg_dec=Coalesce(-Sum("amount"), Value(Decimal(0))),
            coal_int=Coalesce(Sum("qty"), Value(0)),
            raw_neg=-Sum("amount"),
            cnt_plus=Count("id") + Value(5),
            sum_plus=Sum("qty") + Value(5),
            cast_sum=Cast(Sum("qty"), output_field=FloatField()),
        )
        # Empty table (0 rows)
        agg_empty_table = EwaEmptyLedger.objects.using(alias).aggregate(
            coal_dec=Coalesce(Sum("amount"), Value(Decimal(0))),
            coal_neg_dec=Coalesce(-Sum("amount"), Value(Decimal(0))),
            coal_int=Coalesce(Sum("qty"), Value(0)),
            raw_neg=-Sum("amount"),
            cnt_plus=Count("id") + Value(5),
            sum_plus=Sum("qty") + Value(5),
        )
        # Statically empty none() queryset: elidable Coalesce(Sum, Value)
        agg_none_elidable = EwaLedgerEntry.objects.using(alias).none().aggregate(
            coal_dec=Coalesce(Sum("amount"), Value(Decimal(0))),
            coal_int=Coalesce(Sum("qty"), Value(0)),
            coal_mixed=Coalesce(Sum("amount"), Value(0), output_field=DecimalField()),
            bare_cnt=Count("id"),
        )
        # Statically empty none() queryset: non-elidable wrapped expressions (WHERE 1 = 0)
        agg_none_non_elidable = EwaLedgerEntry.objects.using(alias).none().aggregate(
            coal_neg_dec=Coalesce(-Sum("amount"), Value(Decimal(0))),
            cnt_plus=Count("id") + Value(5),
            sum_plus=Sum("qty") + Value(5),
            raw_neg=-Sum("amount"),
            cast_sum=Cast(Sum("qty"), output_field=FloatField()),
        )
        # Filter id__in=[] (statically AlwaysFalse)
        agg_empty_in = EwaLedgerEntry.objects.using(alias).filter(id__in=[]).aggregate(
            coal_neg_dec=Coalesce(-Sum("amount"), Value(Decimal(0))),
            cnt_plus=Count("id") + Value(3),
        )
        # Aggregate over pre-existing scalar annotation
        agg_over_ann = (
            EwaLedgerEntry.objects.using(alias)
            .annotate(gross=F("amount") + F("fee"))
            .aggregate(
                total_neg=Coalesce(-Sum("gross", filter=Q(status="posted")), Value(Decimal(0))),
            )
        )
        return (
            agg1,
            agg_no_match,
            agg_empty_table,
            agg_none_elidable,
            agg_none_non_elidable,
            agg_empty_in,
            agg_over_ann,
        )

    res, snap = _assert_parity(run_populated, use_direct_wire=use_direct_wire)
    assert snap.native_executions == 7
    assert res[0]["completed"] == Decimal("-30.75")
    assert res[0]["sum_pair"] == 25
    assert res[0]["neg_big"] == -114
    assert type(res[0]["neg_big"]) is int
    assert res[1]["coal_dec"] == Decimal("0")
    assert res[1]["coal_neg_dec"] == Decimal("0")
    assert res[1]["coal_int"] == 0
    assert res[1]["raw_neg"] is None
    assert res[1]["cnt_plus"] == 5
    assert res[1]["sum_plus"] is None
    assert res[2]["coal_dec"] == Decimal("0")
    assert res[2]["coal_neg_dec"] == Decimal("0")
    assert res[2]["coal_int"] == 0
    assert res[3]["coal_dec"] == Decimal("0")
    assert res[3]["coal_int"] == 0
    assert res[4]["coal_neg_dec"] == Decimal("0")
    assert res[4]["cnt_plus"] == 5
    assert res[4]["sum_plus"] is None
    assert res[5] == {"coal_neg_dec": Decimal("0"), "cnt_plus": 3}
    assert res[6]["total_neg"] == Decimal("-34.00")


def _run_having_order_count_exists_suite(alias: str, *, use_direct_wire: bool = False):
    def run_native_only():
        # HAVING filter on wrapped aggregate
        q_having_lt = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .filter(completed__lt=Decimal("0"))
            .order_by("category")
        )
        # HAVING filter with int literal against decimal wrapped aggregate
        q_having_int = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .filter(completed__lt=0)
            .order_by("category")
        )
        # HAVING exclude on non-null coalesced wrapped aggregate
        q_having_excl = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .exclude(completed=Decimal("0"))
            .order_by("category")
        )
        # ORDER BY wrapped aggregate ASC, DESC, and F(...).desc()
        q_ord_asc = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .order_by("completed", "category")
        )
        q_ord_desc = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .order_by(F("completed").desc(), "category")
        )
        # Unselected alias() + HAVING + ORDER BY
        q_alias = list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .alias(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .filter(completed__lt=Decimal("0"))
            .order_by("completed")
        )
        # count() and exists() on grouped wrapped-agg with HAVING
        q_cnt = (
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .filter(completed__lt=Decimal("0"))
            .count()
        )
        q_exists = (
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(
                completed=Coalesce(-Sum("amount", filter=Q(status="posted")), Value(Decimal(0)))
            )
            .filter(completed__lt=Decimal("0"))
            .exists()
        )
        return q_having_lt, q_having_int, q_having_excl, q_ord_asc, q_ord_desc, q_alias, q_cnt, q_exists

    res, snap = _assert_parity(run_native_only, use_direct_wire=use_direct_wire)
    assert snap.native_executions == 8
    assert [r["category"] for r in res[0]] == ["sales"]
    assert [r["category"] for r in res[2]] == ["sales"]
    assert [r["category"] for r in res[3]] == ["sales", "blank", "refund"]
    assert [r["category"] for r in res[4]] == ["blank", "refund", "sales"]
    assert res[5] == [{"category": "sales"}]
    assert res[6] == 1
    assert res[7] is True

    # Nullable wrapped aggregate under HAVING exclude matches stock Django exact semantics
    def run_nullable_excl():
        return list(
            EwaLedgerEntry.objects.using(alias)
            .values("category")
            .annotate(raw_neg=-Sum("amount", filter=Q(status="posted")))
            .exclude(raw_neg=Decimal("-5.00"))
            .order_by("category")
        )

    _assert_parity(run_nullable_excl, expect_zero_fallbacks=False, use_direct_wire=use_direct_wire)


def test_sqlite_grouped_values_annotate(sqlite_db):
    _run_grouped_values_annotate_suite(sqlite_db)


def test_sqlite_model_annotate_and_unary_neg(sqlite_db):
    _run_model_annotate_and_unary_neg_suite(sqlite_db)


def test_sqlite_aggregate_and_empty_semantics(sqlite_db):
    _run_aggregate_suite(sqlite_db)

    # Verify query counts on none().aggregate(...) match Django exactly
    conn = connections[sqlite_db]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(conn) as ctx_elide:
            r_elide = EwaLedgerEntry.objects.using(sqlite_db).none().aggregate(
                v=Coalesce(Sum("amount"), Value(Decimal(0)))
            )
        assert len(ctx_elide) == 0
        assert r_elide == {"v": Decimal("0")}

        with CaptureQueriesContext(conn) as ctx_exec:
            r_exec = EwaLedgerEntry.objects.using(sqlite_db).none().aggregate(
                v=Coalesce(-Sum("amount"), Value(Decimal(0)))
            )
        assert len(ctx_exec) == 1
        assert r_exec == {"v": Decimal("0")}
        assert stochelo.get_telemetry().fallback_executions == 0

        # Non-aggregate expression in aggregate() raises Django's TypeError
        with pytest.raises(TypeError, match="is not an aggregate expression"):
            EwaLedgerEntry.objects.using(sqlite_db).aggregate(bad=F("amount"))
        with pytest.raises(TypeError, match="is not an aggregate expression"):
            EwaLedgerEntry.objects.using(sqlite_db).aggregate(
                bad=Coalesce(F("amount"), Value(Decimal(0)))
            )


@pytest.mark.parametrize("env", ["sqlite_unified_db", "pg_db"])
@pytest.mark.parametrize("aggregate", [Sum, Avg])
def test_numeric_aggregate_default_in_updates(request, env, aggregate):
    alias = request.getfixturevalue(env)

    def scenario():
        entries = EwaLedgerEntry.objects.using(alias)
        results = []
        for default in (4.5, Value(4.5)):
            total = aggregate(
                "qty", default=default, filter=Q(qty__lt=0), output_field=IntegerField()
            )
            ids = entries.values("pk").annotate(total=total).filter(total__gt=4).values("pk")
            selected = entries.filter(pk__in=ids)
            results.append(list(selected.values_list("pk", flat=True)))
            with transaction.atomic(using=alias):
                results.append(selected.update(status="checked"))
                transaction.set_rollback(True, using=alias)
        return results

    (plain, changed, explicit, explicit_changed), _ = _assert_parity(
        scenario, use_direct_wire=True
    )
    assert plain == [] and changed == 0
    assert explicit and explicit_changed == len(explicit)


@pytest.mark.parametrize("env", ["sqlite_db", "sqlite_unified_db", "pg_db"])
def test_nested_numeric_result_types(request, env):
    alias = request.getfixturevalue(env)

    def scenario():
        entries = EwaLedgerEntry.objects.using(alias)
        units = ExpressionWrapper(F("rate"), output_field=IntegerField())
        projections = {
            "magnitude": Abs(units),
            "increased": units + 1,
            "squared": F("qty") ** 2,
            "previous": Window(Lag(units, default=0.5), order_by="id"),
            "running": Window(Min(units), order_by="id"),
            "next_year": ExtractYear("posted_on") + 1,
        }
        rows = entries.annotate(**projections).values_list(*projections)
        totals = entries.aggregate(smallest=Min(units), largest=Max(Abs(units)))
        return list(rows), totals

    _assert_parity(scenario, use_direct_wire=env != "sqlite_db")


@pytest.mark.parametrize("env", ["sqlite_unified_db", "pg_db"])
def test_numeric_aggregate_default_result_types(request, env):
    alias = request.getfixturevalue(env)

    def scenario():
        entries = EwaLedgerEntry.objects.using(alias)
        return [
            qs.aggregate(
                units=Sum("qty", default=-1.25),
                ids=Sum("id", default=Value(4.5)),
                mean=Avg("qty", default=4),
                rate_sum=Sum("rate", default=1),
                rate_avg=Avg("rate", default=4.5, output_field=IntegerField()),
            )
            for qs in (entries, entries.filter(pk=-1), entries.none(), entries.filter(pk__in=[]))
        ]

    _assert_parity(scenario, use_direct_wire=True)


@pytest.mark.parametrize("env", ["sqlite_unified_db", "pg_db"])
def test_integer_annotation_float_lookups(request, env):
    alias = request.getfixturevalue(env)

    def scenario():
        entries = EwaLedgerEntry.objects.using(alias)
        amounts = entries.annotate(units=F("qty") - 3)
        filters = [
            {"units": 1.5},
            {"units__gt": -0.5},
            {"units__lte": -0.5},
            {"units__gte": 0.5},
            {"units__lt": 0.5},
            {"units__in": [-1.5, 1.5]},
            {"units__range": (0.5, 1.5)},
            {"units__range": (0.5, Value(1))},
            {"units": Value(1.5)},
        ]
        results = [list(amounts.filter(**kw).values_list("qty", flat=True)) for kw in filters]
        counts = EwaAccount.objects.using(alias).annotate(total=Count("entries"))
        results.append(list(counts.filter(total=2.5).values_list("code", flat=True)))
        speeds = entries.annotate(speed=F("rate"))
        results.append(list(speeds.filter(speed=1.5).values_list("qty", flat=True)))
        with transaction.atomic(using=alias):
            assert amounts.filter(units=1.5).update(status="checked") == 1
            results.append(entries.get(status="checked").qty)
            transaction.set_rollback(True, using=alias)
        return results

    _assert_parity(scenario, use_direct_wire=True)


@pytest.mark.parametrize("env", ["sqlite_unified_db", "pg_db"])
def test_annotation_integer_bounds_preserve_null_rows(request, env):
    alias = request.getfixturevalue(env)

    def scenario():
        entries = EwaLedgerEntry.objects.using(alias)
        positive = ExpressionWrapper(F("qty"), output_field=models.PositiveSmallIntegerField())
        selected = entries.alias(units=positive).filter(units__gte=-1)
        with transaction.atomic(using=alias):
            updated = selected.update(status="checked")
            changed = list(entries.filter(status="checked").values_list("qty", flat=True))
            transaction.set_rollback(True, using=alias)
        assert None in changed
        large = entries.alias(units=F("qty")).filter(units__lt=2**31)
        return updated, changed, list(large.values_list("qty", flat=True))

    _assert_parity(scenario, expect_zero_fallbacks=False, use_direct_wire=True)


def test_sqlite_having_order_count_exists(sqlite_db):
    _run_having_order_count_exists_suite(sqlite_db)


def test_sqlite_correlated_subquery_with_wrapped_agg(sqlite_db):
    def run_subq():
        inner = (
            EwaLedgerEntry.objects.using(sqlite_db)
            .filter(account_id=OuterRef("pk"))
            .values("account_id")
            .annotate(
                completed=Coalesce(
                    -Sum("amount", filter=Q(status="posted")),
                    Value(Decimal(0)),
                )
            )
            .values("completed")[:1]
        )
        return list(
            EwaAccount.objects.using(sqlite_db)
            .annotate(
                sub_completed=Coalesce(
                    Subquery(inner, output_field=DecimalField(max_digits=12, decimal_places=2)),
                    Value(Decimal(0)),
                )
            )
            .order_by("code")
            .values("code", "sub_completed")
        )

    res, _ = _assert_parity(run_subq, expect_zero_fallbacks=False)
    assert res == [
        {"code": "A-100", "sub_completed": Decimal("-30.75")},
        {"code": "A-200", "sub_completed": Decimal("0")},
        {"code": "A-300", "sub_completed": Decimal("0")},
    ]


def test_sqlite_unified_direct_wire_wrapped_aggs(sqlite_unified_db):
    _run_grouped_values_annotate_suite(sqlite_unified_db, use_direct_wire=True)
    _run_model_annotate_and_unary_neg_suite(sqlite_unified_db, use_direct_wire=True)
    _run_aggregate_suite(sqlite_unified_db, use_direct_wire=True)
    _run_having_order_count_exists_suite(sqlite_unified_db, use_direct_wire=True)


def test_postgres_wrapped_aggs_full_parity(pg_db):
    _run_grouped_values_annotate_suite(pg_db)
    _run_model_annotate_and_unary_neg_suite(pg_db)
    _run_aggregate_suite(pg_db)
    _run_having_order_count_exists_suite(pg_db)

    # Also verify direct wire driver on PostgreSQL
    _run_grouped_values_annotate_suite(pg_db, use_direct_wire=True)
    _run_aggregate_suite(pg_db, use_direct_wire=True)


def test_native_expr_from_agg_and_neg_ir():
    schema = NativeSchema(
        "ledger",
        [("id", False), ("category", False), ("amount", True)],
        [],
        "id",
    )
    plan = NativeQueryPlan(schema)
    agg = NativeAgg.make("_sum", "sum", NativeExpr.col("amount"), False, None, None)
    wrapped_neg = NativeExpr.coalesce([NativeExpr.neg(NativeExpr.from_agg(agg)), NativeExpr.lit(0)])

    empty_pg, sql_pg, params_pg = plan.compile_aggregate_items(
        "postgresql", [("expr", ("net", wrapped_neg))], True
    )
    assert not empty_pg
    assert sql_pg == 'SELECT COALESCE((-(SUM("ledger"."amount"))), %s) AS "net" FROM "ledger"'
    assert params_pg == (0,)

    empty_sq, sql_sq, params_sq = plan.with_empty().compile_aggregate_items(
        "sqlite", [("expr", ("net", wrapped_neg))], False
    )
    assert not empty_sq
    assert sql_sq == 'SELECT COALESCE((-(SUM("ledger"."amount"))), %s) AS "net" FROM "ledger" WHERE 1 = 0'
    assert params_sq == (0,)


@pytest.mark.parametrize("vendor", ["sqlite", "postgresql"])
def test_grouped_ordering_keeps_sibling_projections_intact(vendor):
    schema = NativeSchema(
        "ledger", [("id", False), ("category", False), ("amount", True)], [], "id"
    )
    projected = NativeQueryPlan(schema).with_select_columns([(None, "category")])
    ordered = projected.with_order_by([(None, "amount", False)]).with_distinct()
    sibling = ordered.with_order_by([])
    before = sibling.compile_select(vendor)

    grouped = ordered.with_ordering_columns_in_group_by().with_order_by([])
    assert grouped.compile_select(vendor)[1].startswith(
        'SELECT DISTINCT "ledger"."category", "ledger"."amount" FROM "ledger"'
    )
    assert before == (False, 'SELECT DISTINCT "ledger"."category" FROM "ledger"', ())
    assert sibling.compile_select(vendor) == before
    assert ordered.with_order_by([]).compile_select(vendor) == before
    assert projected.compile_select(vendor) == (False, 'SELECT "ledger"."category" FROM "ledger"', ())


@pytest.mark.parametrize("vendor", ["sqlite", "postgresql"])
def test_dropping_an_ordered_alias_preserves_sibling_sort_terms(vendor):
    schema = NativeSchema("ledger", [("id", False), ("amount", True)], [], "id")
    net = NativeExpr.coalesce([NativeExpr.col("amount"), NativeExpr.lit(5)])
    ordered = (
        NativeQueryPlan(schema)
        .with_select_items([("col", (None, "id")), ("expr", ("net", net))])
        .with_order_by_items([("alias", "net", True), ("col", (None, "id"), False)])
    )
    sibling = ordered.with_slice(0, 3)
    narrowed = ordered.with_select_columns([(None, "id")])

    assert narrowed.compile_select(vendor) == (
        False,
        'SELECT "ledger"."id" FROM "ledger" ORDER BY COALESCE("ledger"."amount", %s) DESC, "ledger"."id" ASC',
        (5,),
    )
    sql = (
        'SELECT "ledger"."id", COALESCE("ledger"."amount", %s) AS "net" '
        'FROM "ledger" ORDER BY "net" DESC, "ledger"."id" ASC'
    )
    assert ordered.compile_select(vendor) == (False, sql, (5,))
    assert sibling.compile_select(vendor) == (False, sql + " LIMIT 3", (5,))
