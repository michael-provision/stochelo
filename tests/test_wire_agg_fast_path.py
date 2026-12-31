import asyncio
import datetime
from decimal import Decimal
import os
import tempfile
import threading
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-wire-agg-fast-path-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import connection, connections, models, transaction
from django.db.models import Avg, Count, Max, Min, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import psycopg
import pytest

import stochelo
from stochelo import patch as stochelo_patch
from stochelo import prefetch as stochelo_prefetch
from stochelo import upserts as stochelo_upserts
from stochelo import wire as stochelo_wire
from stochelo.schema import get_native_schema


class W12UpperCodeField(models.CharField):
    def get_prep_value(self, value):
        v = super().get_prep_value(value)
        return v.upper() if isinstance(v, str) else v

    def from_db_value(self, value, expression, connection):
        return value.lower() if isinstance(value, str) else value


class W12Category(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.CharField(max_length=64, unique=True)
    region = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_category"
        ordering = ["slug"]


class W12LedgerEntry(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    category = models.ForeignKey(
        W12Category, on_delete=models.CASCADE, related_name="entries"
    )
    code = models.CharField(max_length=64, unique=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    qty = models.IntegerField()
    score = models.FloatField(default=0.0)
    active = models.BooleanField(default=True)
    recorded_at = models.DateTimeField()
    elapsed = models.DurationField()
    entry_date = models.DateField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_ledger_entry"
        ordering = ["code"]


class W12Note(models.Model):
    id = models.BigAutoField(primary_key=True)
    entry = models.ForeignKey(
        W12LedgerEntry, on_delete=models.CASCADE, related_name="notes"
    )
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_note"
        ordering = ["id"]


class W12CustomItem(models.Model):
    tag = W12UpperCodeField(max_length=64, unique=True)
    total = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_custom_item"
        ordering = ["id"]


_ALL_MODELS = [W12Category, W12LedgerEntry, W12Note, W12CustomItem]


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
    connections.settings[alias] = full_cfg
    settings.DATABASES[alias] = full_cfg


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", ""),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_tables(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for model in reversed(_ALL_MODELS):
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{model._meta.db_table}"{suffix}')


def _seed_dataset(alias: str) -> dict:
    c1 = W12Category.objects.using(alias).create(slug="north-ops", region="NA")
    c2 = W12Category.objects.using(alias).create(slug="euro-ops", region="EU")
    t0 = datetime.datetime(2025, 6, 1, 9, 15, 30, 125000, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2025, 6, 2, 14, 30, 0, 500000, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2025, 6, 3, 21, 45, 10, 0, tzinfo=datetime.timezone.utc)
    t3 = datetime.datetime(2025, 6, 4, 8, 0, 0, 250000, tzinfo=datetime.timezone.utc)

    entries = [
        W12LedgerEntry.objects.using(alias).create(
            category=c1,
            code="E-001",
            amount=Decimal("125.50"),
            qty=4,
            score=1.5,
            active=True,
            recorded_at=t0,
            elapsed=datetime.timedelta(seconds=90),
            entry_date=datetime.date(2025, 6, 1),
        ),
        W12LedgerEntry.objects.using(alias).create(
            category=c1,
            code="E-002",
            amount=Decimal("74.50"),
            qty=6,
            score=2.5,
            active=False,
            recorded_at=t1,
            elapsed=datetime.timedelta(seconds=180),
            entry_date=datetime.date(2025, 6, 2),
        ),
        W12LedgerEntry.objects.using(alias).create(
            category=c2,
            code="E-003",
            amount=Decimal("300.25"),
            qty=10,
            score=4.0,
            active=True,
            recorded_at=t2,
            elapsed=datetime.timedelta(minutes=5, seconds=30),
            entry_date=datetime.date(2025, 6, 3),
        ),
        W12LedgerEntry.objects.using(alias).create(
            category=c2,
            code="E-004",
            amount=Decimal("49.75"),
            qty=2,
            score=0.5,
            active=True,
            recorded_at=t3,
            elapsed=datetime.timedelta(seconds=45),
            entry_date=datetime.date(2025, 6, 4),
        ),
    ]
    W12Note.objects.using(alias).create(entry=entries[0], body="note-a")
    W12Note.objects.using(alias).create(entry=entries[0], body="note-b")
    W12Note.objects.using(alias).create(entry=entries[2], body="note-c")
    customs = [
        W12CustomItem.objects.using(alias).create(tag="alpha", total=10),
        W12CustomItem.objects.using(alias).create(tag="beta", total=25),
    ]
    return {
        "c1": c1,
        "c2": c2,
        "entries": entries,
        "customs": customs,
        "t0": t0,
        "t1": t1,
        "t2": t2,
        "t3": t3,
    }


@pytest.fixture(scope="module")
def sqlite_unified_alias():
    alias = "w12_sqlite_unified"
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp.close()
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": tmp.name,
        },
    )
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for model in _ALL_MODELS:
            ed.create_model(model)
    try:
        yield alias
    finally:
        conn.close()
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


@pytest.fixture(scope="module")
def pg_unified_alias():
    if not _pg_available():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "w12_pg_unified"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "USER": os.environ.get("PGUSER", ""),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
        },
    )
    _drop_tables(alias)
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for model in _ALL_MODELS:
            ed.create_model(model)
    try:
        yield alias
    finally:
        try:
            _drop_tables(alias)
        finally:
            conn.close()


def _reset_and_seed(alias: str) -> dict:
    W12Note.objects.using(alias).all().delete()
    W12LedgerEntry.objects.using(alias).all().delete()
    W12Category.objects.using(alias).all().delete()
    W12CustomItem.objects.using(alias).all().delete()
    return _seed_dataset(alias)


def _assert_agg_parity(alias: str, data: dict) -> None:
    c1 = data["c1"]
    t1 = data["t1"]
    is_pg = connections[alias].vendor == "postgresql"

    def run_native_aggs():
        qs = W12LedgerEntry.objects.using(alias)
        return {
            "simple_all": qs.aggregate(
                cnt=Count("id"),
                star=Count("*"),
                sum_amt=Sum("amount"),
                avg_qty=Avg("qty"),
                min_amt=Min("amount"),
                max_amt=Max("amount"),
            ),
            "auto_field": W12Note.objects.using(alias).aggregate(
                total=Sum("id", default=4.5),
                plain=Sum("id"),
                explicit=Sum("id", output_field=models.IntegerField()),
            ),
            "simple_repeated": qs.aggregate(cnt=Count("id"), sum_qty=Sum("qty")),
            "distinct_cat": qs.aggregate(cats=Count("category_id", distinct=True)),
            "filtered_q": qs.aggregate(
                active_sum=Sum("amount", filter=Q(active=True)),
                active_cnt=Count("id", filter=Q(active=True)),
                na_cnt=Count("id", filter=Q(category__region="NA")),
            ),
            "coalesce_nonempty": qs.aggregate(
                total=Coalesce(Sum("amount"), Value(Decimal("0.00")))
            ),
            "coalesce_empty_match": qs.filter(code="DOES-NOT-EXIST").aggregate(
                total=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
                cnt=Count("id"),
            ),
            "coalesce_always_false": qs.filter(id__in=[]).aggregate(
                total=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
                cnt=Count("id"),
            ),
            "always_false_elided": qs.filter(id__in=[]).aggregate(
                cnt=Count("id"),
                sum_amt=Sum("amount"),
                min_dt=Min("recorded_at"),
                max_date=Max("entry_date"),
            ),
            "empty_filter_match": qs.filter(code="DOES-NOT-EXIST").aggregate(
                cnt=Count("id"),
                sum_amt=Sum("amount"),
                min_dt=Min("recorded_at"),
            ),
            "rich_types": qs.filter(category=c1, recorded_at__gte=data["t0"]).aggregate(
                cnt=Count("id"),
                sum_amt=Sum("amount"),
                min_dt=Min("recorded_at"),
                max_dt=Max("recorded_at"),
                min_date=Min("entry_date"),
                max_date=Max("entry_date"),
                avg_score=Avg("score"),
            ),
            "dt_decimal_filter": qs.filter(
                recorded_at__gt=t1, amount__gte=Decimal("49.75")
            ).aggregate(
                cnt=Count("id"),
                sum_amt=Sum("amount"),
                max_dt=Max("recorded_at"),
            ),
            "uuid_count": qs.aggregate(uid_cnt=Count("id", distinct=True)),
        }

    def run_extra_type_aggs():
        qs = W12LedgerEntry.objects.using(alias)
        out = {
            "duration": qs.aggregate(
                sum_dur=Sum("elapsed"),
                min_dur=Min("elapsed"),
                max_dur=Max("elapsed"),
            ),
            "duration_empty": qs.filter(id__in=[]).aggregate(
                max_dur=Max("elapsed"),
                cnt=Count("id"),
            ),
        }
        if not is_pg:
            out["uuid_min_max"] = qs.aggregate(min_id=Min("id"), max_id=Max("id"))
        return out

    stock = run_native_aggs()
    stock_extra = run_extra_type_aggs()

    legacy_agg_calls = 0
    plan_agg_calls = 0
    orig_legacy = stochelo_patch.try_execute_wire_aggregate
    orig_plan = stochelo_patch.try_execute_wire_plan_aggregate

    def spy_legacy(*args, **kwargs):
        nonlocal legacy_agg_calls
        legacy_agg_calls += 1
        return orig_legacy(*args, **kwargs)

    def spy_plan(*args, **kwargs):
        nonlocal plan_agg_calls
        plan_agg_calls += 1
        return orig_plan(*args, **kwargs)

    stochelo_patch.try_execute_wire_aggregate = spy_legacy
    stochelo_patch.try_execute_wire_plan_aggregate = spy_plan
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            native = run_native_aggs()
            # Exercise simple aggregate cache hit path on a second run.
            native_repeat = W12LedgerEntry.objects.using(alias).aggregate(
                cnt=Count("id"), sum_qty=Sum("qty")
            )
            telem = stochelo.get_telemetry()
            wire_telem = stochelo.get_wire_telemetry()
            native_extra = run_extra_type_aggs()
    finally:
        stochelo_patch.try_execute_wire_aggregate = orig_legacy
        stochelo_patch.try_execute_wire_plan_aggregate = orig_plan

    assert native == stock
    assert native_extra == stock_extra
    assert native_repeat == stock["simple_repeated"]
    for key, value in stock["auto_field"].items():
        assert type(native["auto_field"][key]) is type(value)
    assert native["coalesce_empty_match"] == {"total": Decimal("0.00"), "cnt": 0}
    assert native["coalesce_always_false"] == {"total": Decimal("0.00"), "cnt": 0}
    assert native["always_false_elided"] == {
        "cnt": 0,
        "sum_amt": None,
        "min_dt": None,
        "max_date": None,
    }
    assert legacy_agg_calls == 0
    assert plan_agg_calls >= 11
    assert telem.fallback_executions == 0
    assert wire_telem.direct_wire_executions >= 11


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
@pytest.mark.parametrize("default", [None, 0, Value(0.5)])
def test_fractional_average_filter_in_update(request, env, default):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    expected = ["E-002"]
    if connections[alias].vendor == "postgresql":
        expected = ["E-001", "E-002", "E-003", "E-004"]
    with stochelo.patch_django(), stochelo.direct_driver():
        entries = W12LedgerEntry.objects.using(alias)
        averages = entries.values("active").annotate(mean=Avg("qty", default=default))
        groups = averages.filter(mean__gt=16 / 3).values("active")
        selected = entries.filter(active__in=groups)
        assert list(selected.order_by("code").values_list("code", flat=True)) == expected
        with transaction.atomic(using=alias):
            assert selected.update(qty=0) == len(expected)
            assert list(entries.filter(qty=0).values_list("code", flat=True)) == expected
            transaction.set_rollback(True, using=alias)


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
@pytest.mark.parametrize(
    "metrics",
    [
        {"qty": Max("score"), "mean": Avg("qty")},
        {"category": Max("score"), "total": Count("category__slug")},
        {"qty": Max("score"), "total": Sum("score", filter=Q(qty__gt=0))},
        {"qty": Max("score"), "total": Sum("score", filter=Q(score__gt=models.F("qty")))},
        {"notes": Max("score"), "total": Count("notes__body")},
    ],
)
def test_aggregate_alias_hides_earlier_input(request, env, metrics):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    with pytest.raises(FieldError) as stock:
        W12LedgerEntry.objects.using(alias).aggregate(**metrics)
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(FieldError) as native:
            W12LedgerEntry.objects.using(alias).aggregate(**metrics)
        assert str(native.value) == str(stock.value)
        if connections[alias].vendor == "postgresql":
            with pytest.raises(FieldError) as asynchronous:
                asyncio.run(W12LedgerEntry.objects.using(alias).aaggregate(**metrics))
            assert str(asynchronous.value) == str(stock.value)
        stochelo.reset_telemetry()
        ordinary = W12LedgerEntry.objects.using(alias).aggregate(qty=Sum("qty"), other=Max("score"))
        assert stochelo.get_telemetry().fallback_executions == 0
    assert ordinary == W12LedgerEntry.objects.using(alias).aggregate(qty=Sum("qty"), other=Max("score"))


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_aggregate_result_keeps_keyword_aliases_with_positional_metrics(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    total = "_".join(("quantity", "total"))
    highest = "_".join(("maximum", "quantity"))

    def aggregate():
        return W12LedgerEntry.objects.using(alias).aggregate(
            Count("qty"), **{total: Sum("qty"), highest: Coalesce(Max("qty"), Value(0))}
        )

    expected = aggregate()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        actual = aggregate()
        assert list(actual.items()) == list(expected.items())
        assert stochelo.get_telemetry().fallback_executions == 0
        first, second, last = actual
        assert first is total and second is highest and last == "qty__count"


def test_aggregate_alias_reuses_annotation(sqlite_unified_alias):
    alias = sqlite_unified_alias
    _reset_and_seed(alias)

    def total():
        return W12LedgerEntry.objects.using(alias).annotate(k=Value(2)).aggregate(k=Sum("k"))

    expected = 2 * W12LedgerEntry.objects.using(alias).count()
    with stochelo.patch_django(), stochelo.direct_driver():
        assert total() == {"k": expected}


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
@pytest.mark.parametrize(
    "expression",
    [
        Coalesce(Count("id"), Sum("id")),
        Coalesce(Count("id"), Value(0, output_field=models.BigIntegerField())),
        Coalesce(Max("body"), Value("empty", output_field=models.TextField())),
    ],
)
def test_coalesce_mixed_aggregate_types(request, env, expression):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    with pytest.raises(FieldError) as expected:
        W12Note.objects.using(alias).aggregate(total=expression)
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(FieldError) as actual:
            W12Note.objects.using(alias).aggregate(total=expression)
        assert actual.value.args == expected.value.args
        if connections[alias].vendor == "postgresql":
            with pytest.raises(FieldError) as asynchronous:
                asyncio.run(W12Note.objects.using(alias).aaggregate(total=expression))
            assert asynchronous.value.args == expected.value.args


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_coalesce_auto_field_result_types(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)

    def metrics():
        return {
            "total": Coalesce(Sum("id"), Value(0)),
            "typed": Coalesce(Sum("id"), Value(0), output_field=models.IntegerField()),
            "filtered": Coalesce(Sum("id", filter=Q(id__lt=0)), Count("id")),
        }

    expected = W12Note.objects.using(alias).aggregate(**metrics())
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        actual = W12Note.objects.using(alias).aggregate(**metrics())
        assert stochelo.get_telemetry().fallback_executions == 0
        assert actual == expected
        assert list(map(type, actual.values())) == list(map(type, expected.values()))
        if connections[alias].vendor == "postgresql":
            asynchronous = asyncio.run(W12Note.objects.using(alias).aaggregate(**metrics()))
            assert asynchronous == expected
            assert list(map(type, asynchronous.values())) == list(map(type, expected.values()))


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_auto_field_result_types(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)

    def results():
        notes = W12Note.objects.using(alias).annotate(
            running=models.Window(Sum("id"), order_by="id")
        )
        scores = W12LedgerEntry.objects.using(alias).aggregate(
            smallest=Min("score", output_field=models.AutoField()),
            largest=Max("score", output_field=models.BigAutoField()),
        )
        return [*notes.order_by("id").values_list("running", flat=True), *scores.values()]

    expected = results()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        actual = results()
        assert stochelo.get_telemetry().fallback_executions == 0
    assert actual == expected
    assert list(map(type, actual)) == list(map(type, expected))


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_subquery_output_fields(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)

    def entries():
        totals = (
            W12Note.objects.using(alias)
            .filter(entry_id=models.OuterRef("pk"))
            .order_by()
            .values("entry_id")
            .annotate(total=Sum("id"))
            .values("total")
        )
        return W12LedgerEntry.objects.using(alias).annotate(
            result=models.Subquery(totals),
            overridden=models.Subquery(totals, output_field=models.IntegerField()),
        )

    def results():
        return list(entries().order_by("code").values_list("result", "overridden"))

    expected = results()
    with pytest.raises(FieldError) as exc:
        list(entries().annotate(mixed=Coalesce("qty", "result")))

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        actual = results()
        assert stochelo.get_telemetry().fallback_executions == 0
        with pytest.raises(FieldError) as actual_error:
            list(entries().annotate(mixed=Coalesce("qty", "result")))

    assert str(actual_error.value) == str(exc.value)
    assert actual == expected
    assert [tuple(map(type, row)) for row in actual] == [tuple(map(type, row)) for row in expected]


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_integer_annotation_compared_with_float(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    boundary = 2**53
    W12Note.objects.using(alias).filter(body="note-a").update(id=boundary + 1)
    with stochelo.patch_django(), stochelo.direct_driver():
        notes = W12Note.objects.using(alias).annotate(
            number=models.ExpressionWrapper(models.F("id"), output_field=models.FloatField())
        )
        large = notes.filter(number__gt=float(boundary))
        assert list(large.values_list("body", flat=True)) == ["note-a"]
        assert not large.filter(number__in=[float(boundary)]).exists()
        assert not large.filter(number__range=(0.0, float(boundary))).exists()
        groups = W12Note.objects.using(alias).values("body").annotate(
            top=Max("id", output_field=models.FloatField(), default=0.0)
        )
        assert list(groups.filter(top__gt=boundary).values_list("body", flat=True)) == ["note-a"]


def test_exec_plan_aggregate_parity_sqlite_unified(sqlite_unified_alias):
    data = _reset_and_seed(sqlite_unified_alias)
    _assert_agg_parity(sqlite_unified_alias, data)


@pytest.mark.parametrize("mode", ["sync", "async", "async_tx"])
@pytest.mark.parametrize(
    "factor,expected",
    [
        ("9223372036854775808::numeric", 2**63),
        ("(-9223372036854775809.75)::numeric", -(2**63) - 1),
        ("1e60::numeric", 10**60),
        ("9.1e20::float8", int(9.1e20)),
    ],
)
def test_pg_large_integer_aggregate_executes_once(pg_unified_alias, mode, factor, expected):
    from asgiref.sync import async_to_sync
    from django.db.models.expressions import RawSQL

    alias = pg_unified_alias
    _reset_and_seed(alias)
    expr = RawSQL(
        f"nextval('w12_aggregate_calls') * {factor}",
        [],
        output_field=models.BigIntegerField(),
    )

    async def read():
        if mode == "async_tx":
            async with stochelo.aatomic(using=alias):
                return await qs.aaggregate(total=Sum(expr))
        return await qs.aaggregate(total=Sum(expr))

    with connections[alias].cursor() as cur:
        cur.execute("CREATE SEQUENCE w12_aggregate_calls")
        try:
            with stochelo.patch_django(), stochelo.direct_driver():
                qs = W12LedgerEntry.objects.using(alias).filter(code="E-001")
                result = qs.aggregate(total=Sum(expr)) if mode == "sync" else async_to_sync(read)()
                assert type(result["total"]) is int
                assert result == {"total": expected}
            cur.execute("SELECT last_value, is_called FROM w12_aggregate_calls")
            assert cur.fetchone() == (1, True)
        finally:
            cur.execute("DROP SEQUENCE w12_aggregate_calls")


def test_pg_bigint_sum_beyond_i64_in_async_transaction(pg_unified_alias):
    from asgiref.sync import async_to_sync

    alias = pg_unified_alias
    _reset_and_seed(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            qs = W12LedgerEntry.objects.using(alias)
            return await qs.aaggregate(total=Sum(Value(2**62, output_field=models.BigIntegerField())))

    with stochelo.patch_django(), stochelo.direct_driver():
        result = async_to_sync(read)()
    assert type(result["total"]) is int
    assert result["total"] == 2**64


def test_exec_plan_aggregate_parity_and_savepoints_pg18(pg_unified_alias):
    alias = pg_unified_alias
    data = _reset_and_seed(alias)
    _assert_agg_parity(alias, data)

    # Transactions and savepoint pipelining with exec_plan_aggregate on live PG 18.
    with stochelo.patch_django(), stochelo.direct_driver():
        conn = connections[alias]
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        assert session is not None
        assert session.tz_is_utc is True

        with transaction.atomic(using=alias):
            before = W12LedgerEntry.objects.using(alias).aggregate(
                cnt=Count("id"), total=Sum("amount")
            )
            assert before == {"cnt": 4, "total": Decimal("550.00")}

            try:
                with transaction.atomic(using=alias):
                    W12LedgerEntry.objects.using(alias).create(
                        category=data["c1"],
                        code="E-TMP",
                        amount=Decimal("100.00"),
                        qty=1,
                        score=1.0,
                        active=True,
                        recorded_at=data["t0"],
                        elapsed=datetime.timedelta(seconds=10),
                        entry_date=datetime.date(2025, 6, 5),
                    )
                    inside = W12LedgerEntry.objects.using(alias).aggregate(
                        cnt=Count("id"), total=Sum("amount")
                    )
                    assert inside == {"cnt": 5, "total": Decimal("650.00")}
                    raise RuntimeError("rollback savepoint")
            except RuntimeError:
                pass

            after_sp = W12LedgerEntry.objects.using(alias).aggregate(
                cnt=Count("id"), total=Sum("amount")
            )
            assert after_sp == {"cnt": 4, "total": Decimal("550.00")}

        assert session.pending_savepoint_count == 0


@pytest.mark.parametrize("zone", ["America/Toronto", "Etc/GMT+5"])
def test_wire_timezone_key_reads_the_active_zone_once(sqlite_unified_alias, monkeypatch, zone):
    conn = connections[sqlite_unified_alias]
    with override_settings(USE_TZ=True, TIME_ZONE=zone), timezone.override(None):
        expected = timezone.get_current_timezone_name()
        lookups = []
        original = timezone.get_current_timezone

        def current():
            lookups.append(True)
            return original()

        monkeypatch.setattr(timezone, "get_current_timezone", current)
        default = stochelo_wire._wire_tz_cache_key(conn)
        assert default[3] == expected
        with timezone.override("Asia/Tokyo"):
            assert stochelo_wire._wire_tz_cache_key(conn)[3] == "Asia/Tokyo"
        assert stochelo_wire._wire_tz_cache_key(conn) == default
        assert not lookups


def test_tz_cache_key_and_overrides_threads_async_and_proxy(sqlite_unified_alias):
    alias = sqlite_unified_alias
    conn = connections[alias]
    data = _reset_and_seed(alias)

    # ConnectionProxy safety check (no AttributeError on type(connection)).
    assert stochelo_wire.is_debug_or_logged(connection) is False
    proxy_key = stochelo_wire._wire_tz_cache_key(connection)
    assert proxy_key is stochelo_wire._SQLITE_UTC_TZ_KEY
    assert stochelo_wire._sqlite_tz_is_utc(connection) is True

    # Default USE_TZ=True, TIME_ZONE=UTC hits pre-allocated singleton.
    assert stochelo_wire._wire_tz_cache_key(conn) is stochelo_wire._SQLITE_UTC_TZ_KEY
    assert stochelo_wire._wire_datetime_coercion(conn) == stochelo_wire.COERCE_DATETIME_UTC

    # timezone.override disables UTC fast singleton and restores on exit.
    with timezone.override("America/New_York"):
        k_ny = stochelo_wire._wire_tz_cache_key(conn)
        assert k_ny is not stochelo_wire._SQLITE_UTC_TZ_KEY
        assert k_ny[3] == "America/New_York"
        assert stochelo_wire._wire_datetime_coercion(conn, k_ny) is None
    assert stochelo_wire._wire_tz_cache_key(conn) is stochelo_wire._SQLITE_UTC_TZ_KEY

    # timezone.activate / deactivate updates _get_active_tz cleanly.
    timezone.activate("Asia/Tokyo")
    try:
        k_tokyo = stochelo_wire._wire_tz_cache_key(conn)
        assert k_tokyo is not stochelo_wire._SQLITE_UTC_TZ_KEY
        assert k_tokyo[3] == "Asia/Tokyo"
    finally:
        timezone.deactivate()
    assert stochelo_wire._wire_tz_cache_key(conn) is stochelo_wire._SQLITE_UTC_TZ_KEY

    # override_settings(USE_TZ=False) returns naive singleton and matches stock Django.
    with override_settings(USE_TZ=False):
        k_naive = stochelo_wire._wire_tz_cache_key(conn)
        assert k_naive is stochelo_wire._SQLITE_NO_TZ_KEY
        assert stochelo_wire._wire_datetime_coercion(conn, k_naive) == stochelo_wire.COERCE_DATETIME_NAIVE
        assert stochelo_wire._sqlite_tz_is_utc(conn) is False

        stock_dts = list(
            W12LedgerEntry.objects.using(alias).order_by("code").values_list("recorded_at", flat=True)
        )
        with stochelo.patch_django(), stochelo.direct_driver():
            native_dts = list(
                W12LedgerEntry.objects.using(alias).order_by("code").values_list("recorded_at", flat=True)
            )
        assert native_dts == stock_dts
        assert all(dt.tzinfo is None for dt in native_dts)

    # override_settings(USE_TZ=True, TIME_ZONE="America/Chicago") never returns UTC fast key.
    with override_settings(USE_TZ=True, TIME_ZONE="America/Chicago"):
        k_chi = stochelo_wire._wire_tz_cache_key(conn)
        assert k_chi is not stochelo_wire._SQLITE_UTC_TZ_KEY
        assert k_chi[3] == "America/Chicago"
        stock_dts = list(
            W12LedgerEntry.objects.using(alias).order_by("code").values_list("recorded_at", flat=True)
        )
        with stochelo.patch_django(), stochelo.direct_driver():
            native_dts = list(
                W12LedgerEntry.objects.using(alias).order_by("code").values_list("recorded_at", flat=True)
            )
        assert native_dts == stock_dts

    # Thread isolation for _get_active_tz().
    thread_results: dict[str, tuple] = {}
    barrier = threading.Barrier(2)

    def worker(label: str, tz_name: str | None) -> None:
        if tz_name is not None:
            timezone.activate(tz_name)
        try:
            barrier.wait(timeout=5)
            thread_results[label] = stochelo_wire._wire_tz_cache_key(conn)
            barrier.wait(timeout=5)
        finally:
            if tz_name is not None:
                timezone.deactivate()

    t_a = threading.Thread(target=worker, args=("ny", "America/New_York"))
    t_b = threading.Thread(target=worker, args=("utc", None))
    t_a.start()
    t_b.start()
    t_a.join(timeout=10)
    t_b.join(timeout=10)
    assert thread_results["utc"] is stochelo_wire._SQLITE_UTC_TZ_KEY
    assert thread_results["ny"][3] == "America/New_York"

    # Async task isolation for _get_active_tz().
    async def run_async_isolation():
        async def task_with_tz(tz_name: str | None):
            if tz_name is None:
                await asyncio.sleep(0.01)
                return stochelo_wire._wire_tz_cache_key(conn)
            with timezone.override(tz_name):
                await asyncio.sleep(0.01)
                return stochelo_wire._wire_tz_cache_key(conn)

        return await asyncio.gather(
            task_with_tz("Europe/London"),
            task_with_tz(None),
            task_with_tz("Asia/Tokyo"),
        )

    k_lon, k_def, k_tok = asyncio.run(run_async_isolation())
    assert k_def is stochelo_wire._SQLITE_UTC_TZ_KEY
    assert k_lon[3] == "Europe/London"
    assert k_tok[3] == "Asia/Tokyo"
    assert data["entries"][0].recorded_at == data["t0"]


def test_pg18_session_timezone_tracking_set_config_and_local_tx(pg_unified_alias):
    alias = pg_unified_alias
    conn = connections[alias]
    _reset_and_seed(alias)
    conn.ensure_connection()
    session = conn._stochelo_rust_session
    assert session is not None
    assert session.tz_is_utc is True
    assert stochelo_wire._wire_tz_cache_key(conn) is stochelo_wire._PG_UTC_TZ_KEY

    # 1. SELECT set_config('TimeZone', %s, false) updates tz_is_utc live!
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('TimeZone', %s, false)", ["America/New_York"])
    assert session.tz_is_utc is False
    assert session.parameter_status("TimeZone") == "America/New_York"
    k_non_utc = stochelo_wire._wire_tz_cache_key(conn)
    assert k_non_utc is not stochelo_wire._PG_UTC_TZ_KEY
    assert len(k_non_utc) == 5 and k_non_utc[4] == "America/New_York"

    # Queries under non-UTC session TZ still match stock Django.
    stock_rows = list(
        W12LedgerEntry.objects.using(alias).order_by("code").values_list("code", "recorded_at")
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        native_rows = list(
            W12LedgerEntry.objects.using(alias).order_by("code").values_list("code", "recorded_at")
        )
    assert native_rows == stock_rows

    # Restore via set_config back to UTC.
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('TimeZone', %s, false)", ["UTC"])
    assert session.tz_is_utc is True
    assert session.parameter_status("TimeZone") == "UTC"
    assert stochelo_wire._wire_tz_cache_key(conn) is stochelo_wire._PG_UTC_TZ_KEY

    # 2. SET TIME ZONE / SET LOCAL TIME ZONE inside atomic() resyncs on COMMIT, ROLLBACK, and SAVEPOINT rollback.
    with transaction.atomic(using=alias):
        with conn.cursor() as cur:
            cur.execute("SET LOCAL TIME ZONE 'Asia/Tokyo'")
        assert session.tz_is_utc is False
        assert session.parameter_status("TimeZone") == "Asia/Tokyo"
    assert session.tz_is_utc is True
    assert session.parameter_status("TimeZone") == "UTC"

    try:
        with transaction.atomic(using=alias):
            with conn.cursor() as cur:
                cur.execute("SET TIME ZONE 'Europe/Berlin'")
            assert session.tz_is_utc is False
            raise RuntimeError("rollback outer tx")
    except RuntimeError:
        pass
    assert session.tz_is_utc is True
    assert session.parameter_status("TimeZone") == "UTC"

    with transaction.atomic(using=alias):
        try:
            with transaction.atomic(using=alias):
                with conn.cursor() as cur:
                    cur.execute("SET TIME ZONE 'America/Los_Angeles'")
                assert session.tz_is_utc is False
                raise RuntimeError("rollback savepoint")
        except RuntimeError:
            pass
        assert session.tz_is_utc is True
        assert session.parameter_status("TimeZone") == "UTC"


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
@pytest.mark.parametrize("projection", ["values", "values_list"])
def test_local_projection_reuses_converters_across_timezones(request, monkeypatch, env, projection):
    alias = request.getfixturevalue(env)
    data = _reset_and_seed(alias)
    schema = get_native_schema(W12LedgerEntry)
    monkeypatch.setitem(schema.__dict__, "_wire_items_cache", {})
    keys = []
    get_key = stochelo_wire._wire_tz_cache_key

    def tracked_key(conn):
        key = get_key(conn)
        keys.append(key)
        return key

    def read(*fields):
        rows = W12LedgerEntry.objects.using(alias).filter(recorded_at__gte=data["t0"])
        return list(getattr(rows.order_by("code"), projection)(*fields))

    plain = ("pk", "code", "qty", "active", "score")
    timed = ("qty", "recorded_at")
    expected = read(*plain)
    expected_timed = read(*timed)
    assert expected and expected_timed
    monkeypatch.setattr(stochelo_wire, "_wire_tz_cache_key", tracked_key)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert read(*plain) == expected
        keys.clear()
        with timezone.override("Asia/Tokyo"):
            assert read(*plain) == expected
            assert not keys
            assert read(*timed) == expected_timed
            assert keys[-1][3] == "Asia/Tokyo"
        assert read(*timed) == expected_timed
        assert keys[-1][3] == "UTC"


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_direct_projection_defers_debug_aliases_until_logging(request, env, monkeypatch):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    conn = connections[alias]
    checks = []
    original = stochelo_patch.is_debug_or_logged

    def tracked_check(connection):
        checks.append(connection)
        return original(connection)

    def read():
        return list(W12LedgerEntry.objects.using(alias).order_by("code").values_list("pk", flat=True))

    expected = read()
    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(stochelo_patch, "is_debug_or_logged", tracked_check)
        assert read() == expected
        assert not checks
        with CaptureQueriesContext(conn) as captured:
            assert read() == expected
        assert len(captured) == 1
        assert 'AS "pk"' in captured[0]["sql"]
        assert checks == [conn]
        checks.clear()
        assert read() == expected
        assert not checks


@pytest.mark.parametrize("env", ["sqlite_unified_alias", "pg_unified_alias"])
def test_projection_preserves_related_ordering_alias(request, env):
    alias = request.getfixturevalue(env)
    _reset_and_seed(alias)
    rows = W12LedgerEntry.objects.using(alias).order_by("category__slug", "code")
    expected = list(rows.values_list("pk", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver(), CaptureQueriesContext(connections[alias]) as logged:
        values = W12LedgerEntry.objects.using(alias).order_by("category__slug", "code").values_list("pk", flat=True)
        assert list(values) == expected
    assert len(logged) == 1
    assert 'JOIN "stochelo_w12_category" AS ' in logged[0]["sql"]


@pytest.mark.parametrize("field", ["qty", "active"])
def test_projection_keeps_custom_converters_scoped_to_timezone(sqlite_unified_alias, monkeypatch, field):
    alias = sqlite_unified_alias
    _reset_and_seed(alias)
    conn = connections[alias]
    target = W12LedgerEntry._meta.get_field(field)

    class Operations(type(conn.ops)):
        offset = 100

        def get_db_converters(self, expression):
            converters = super().get_db_converters(expression)
            if getattr(expression, "target", None) is target and timezone.get_current_timezone_name() == "Asia/Tokyo":
                offset = self.offset
                return [*converters, lambda value, expr, db: value + offset]
            return converters

    def read():
        return list(W12LedgerEntry.objects.using(alias).order_by("code").values_list(field, flat=True))

    monkeypatch.setattr(conn, "ops", Operations(conn))
    expected = read()
    with stochelo.patch_django(), stochelo.direct_driver():
        assert read() == expected
        with timezone.override("Asia/Tokyo"):
            assert read() == [value + 100 for value in expected]
            conn.ops.offset = 5
            assert read() == [value + 5 for value in expected]
        assert read() == expected


def test_cached_default_projection_skips_column_scans(sqlite_unified_alias, monkeypatch):
    alias = sqlite_unified_alias
    _reset_and_seed(alias)
    rows = W12LedgerEntry.objects.using(alias).order_by("code")
    expected = list(rows.values_list())
    schema = get_native_schema(W12LedgerEntry)
    scans = []

    class Projection(tuple):
        def __iter__(self):
            scans.append(1)
            return super().__iter__()

    monkeypatch.setattr(schema, "default_select_items", Projection(schema.default_select_items))
    monkeypatch.setitem(schema.__dict__, "_wire_items_cache", {})
    with stochelo.patch_django(), stochelo.direct_driver():
        def read():
            return list(W12LedgerEntry.objects.using(alias).order_by("code").values_list())

        assert read() == expected
        assert scans
        scans.clear()
        assert read() == expected
        assert not scans
        missing = (("col", ("missing_join", "code")),)
        assert stochelo_wire._get_items_column_plan(schema, missing, {}, connections[alias], None)[0] is False


def test_per_query_tz_key_hoisting_and_bounded_items_coercion_cache(sqlite_unified_alias):
    alias = sqlite_unified_alias
    conn = connections[alias]
    _reset_and_seed(alias)
    schema = get_native_schema(W12LedgerEntry)
    assert schema is not None
    schema.__dict__.pop("_wire_items_cache", None)

    tz_calls = 0
    orig_tz_key = stochelo_wire._wire_tz_cache_key

    def spy_tz_key(c):
        nonlocal tz_calls
        tz_calls += 1
        return orig_tz_key(c)

    stochelo_wire._wire_tz_cache_key = spy_tz_key
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            # 7-column joined query: should compute tz_key ONCE (not 7 times!).
            rows1 = list(
                W12LedgerEntry.objects.using(alias)
                .order_by("code")
                .values_list(
                    "id",
                    "code",
                    "amount",
                    "active",
                    "recorded_at",
                    "elapsed",
                    "category__slug",
                )
            )
            assert len(rows1) == 4
            assert tz_calls == 1

            cache = schema.__dict__.get("_wire_items_cache")
            assert cache is not None and len(cache) == 1

            # Second identical query hits item cache and still calls tz_key only ONCE.
            rows2 = list(
                W12LedgerEntry.objects.using(alias)
                .order_by("code")
                .values_list(
                    "id",
                    "code",
                    "amount",
                    "active",
                    "recorded_at",
                    "elapsed",
                    "category__slug",
                )
            )
            assert rows2 == rows1
            assert tz_calls == 2
            assert len(cache) == 1

            # Changing timezone via override creates a distinct cache key (no stale coercion!).
            with timezone.override("America/New_York"):
                rows3 = list(
                    W12LedgerEntry.objects.using(alias)
                    .order_by("code")
                    .values_list(
                        "id",
                        "code",
                        "amount",
                        "active",
                        "recorded_at",
                        "elapsed",
                        "category__slug",
                    )
                )
                assert rows3 == rows1
            assert len(cache) == 2

            # Verify bounded cache eviction when exceeding _WIRE_ITEMS_CACHE_MAX (256).
            for i in range(stochelo_wire._WIRE_ITEMS_CACHE_MAX + 5):
                cache[("synthetic", i)] = (b"\x00", ())
            # Next uncached item resolution trims/clears before inserting.
            rows4 = list(
                W12LedgerEntry.objects.using(alias)
                .order_by("code")
                .values_list("id", "code", "qty")
            )
            assert len(rows4) == 4
            assert len(schema.__dict__["_wire_items_cache"]) <= stochelo_wire._WIRE_ITEMS_CACHE_MAX
    finally:
        stochelo_wire._wire_tz_cache_key = orig_tz_key


def _assert_all_ops_use_fused_exec_plan(alias: str, data: dict) -> None:
    c1 = data["c1"]
    e0 = data["entries"][0]
    e1 = data["entries"][1]

    legacy_counts = {
        "aggregate": 0,
        "count": 0,
        "model_select": 0,
        "select": 0,
        "rows": 0,
    }
    plan_counts = {
        "plan_aggregate": 0,
        "plan_count": 0,
        "plan_models": 0,
        "plan_select": 0,
        "get_pk": 0,
        "get_pk_rows": 0,
    }

    originals = [
        (stochelo_patch, "try_execute_wire_aggregate", "aggregate", legacy_counts),
        (stochelo_patch, "try_execute_wire_count", "count", legacy_counts),
        (stochelo_patch, "try_execute_wire_select", "select", legacy_counts),
        (stochelo_upserts, "try_execute_wire_model_select", "model_select", legacy_counts),
        (stochelo_upserts, "try_execute_wire_rows", "rows", legacy_counts),
        (stochelo_patch, "try_execute_wire_plan_aggregate", "plan_aggregate", plan_counts),
        (stochelo_patch, "try_execute_wire_plan_count", "plan_count", plan_counts),
        (stochelo_patch, "try_execute_wire_plan_select", "plan_select", plan_counts),
        (stochelo_patch, "try_execute_wire_plan_models", "plan_models", plan_counts),
        (stochelo_upserts, "try_execute_wire_plan_models", "plan_models", plan_counts),
        (stochelo_prefetch, "try_execute_wire_plan_models", "plan_models", plan_counts),
        (stochelo_patch, "try_execute_wire_get_pk", "get_pk", plan_counts),
        (stochelo_upserts, "try_execute_wire_get_pk", "get_pk", plan_counts),
        (stochelo_upserts, "try_execute_wire_get_pk_rows", "get_pk_rows", plan_counts),
    ]
    saved = []
    for mod, attr, key, bucket in originals:
        orig_fn = getattr(mod, attr)
        saved.append((mod, attr, orig_fn))

        def make_wrapper(fn, k, b):
            def wrapped(*args, **kwargs):
                b[k] += 1
                return fn(*args, **kwargs)

            return wrapped

        setattr(mod, attr, make_wrapper(orig_fn, key, bucket))

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()

            # 1. aggregate() with UUID FK + datetime + decimal filters -> exec_plan_aggregate
            agg = (
                W12LedgerEntry.objects.using(alias)
                .filter(category=c1, recorded_at__gte=data["t0"], amount__gt=Decimal("10.00"))
                .aggregate(cnt=Count("id"), total=Sum("amount"))
            )
            assert agg == {"cnt": 2, "total": Decimal("200.00")}

            # 2. count() with UUID FK + bool -> exec_plan_count
            cnt = W12LedgerEntry.objects.using(alias).filter(category=c1, active=True).count()
            assert cnt == 1

            # 3. get(pk=uuid) -> exec_plan_get_pk
            got_pk = W12LedgerEntry.objects.using(alias).get(pk=e0.pk)
            assert got_pk.code == "E-001"

            # 4. get(code=...) -> exec_plan_select
            got_code = W12LedgerEntry.objects.using(alias).get(code="E-002")
            assert got_code.pk == e1.pk

            # 5. first() / last() with UUID FK -> exec_plan_first
            first_obj = W12LedgerEntry.objects.using(alias).filter(category=c1).first()
            last_obj = W12LedgerEntry.objects.using(alias).filter(category=c1).last()
            assert first_obj is not None and first_obj.code == "E-001"
            assert last_obj is not None and last_obj.code == "E-002"

            # 6. in_bulk([uuid1, uuid2]) -> exec_plan_models
            bulk_map = W12LedgerEntry.objects.using(alias).in_bulk([e0.pk, e1.pk])
            assert set(bulk_map.keys()) == {e0.pk, e1.pk}
            assert bulk_map[e0.pk].code == "E-001"

            # 7. get_or_create() PK hit + unique-code hit + multi-col hit + create miss
            obj_pk, created_pk = W12LedgerEntry.objects.using(alias).get_or_create(pk=e0.pk)
            assert created_pk is False and obj_pk.pk == e0.pk

            obj_code, created_code = W12LedgerEntry.objects.using(alias).get_or_create(
                code="E-002"
            )
            assert created_code is False and obj_code.pk == e1.pk

            obj_multi, created_multi = W12LedgerEntry.objects.using(alias).get_or_create(
                code="E-002", qty=6
            )
            assert created_multi is False and obj_multi.pk == e1.pk

            # 8. update_or_create() hit (uses FOR UPDATE -> exec_plan_models, NOT exec_plan_get_pk)
            obj_uoc, created_uoc = W12LedgerEntry.objects.using(alias).update_or_create(
                pk=e0.pk,
                defaults={"qty": 5},
            )
            assert created_uoc is False and obj_uoc.qty == 5

            # 9. refresh_from_db() full + fields -> exec_plan_get_pk_rows
            e0.qty = 999
            e0.refresh_from_db()
            assert e0.qty == 5
            e0.code = "STALE"
            e0.refresh_from_db(fields=["code"])
            assert e0.code == "E-001"

            # 10. values_list() with join + datetime -> exec_plan_values_list
            vals = list(
                W12LedgerEntry.objects.using(alias)
                .filter(category=c1)
                .order_by("code")
                .values_list("id", "code", "amount", "recorded_at", "category__slug")
            )
            assert len(vals) == 2

            # 11. prefetch_related() -> exec_plan_models
            cats = list(
                W12Category.objects.using(alias).prefetch_related("entries").order_by("slug")
            )
            assert len(cats) == 2
            assert sum(len(list(c.entries.all())) for c in cats) == 4

            telem = stochelo.get_telemetry()
    finally:
        for mod, attr, orig_fn in saved:
            setattr(mod, attr, orig_fn)

    assert legacy_counts == {
        "aggregate": 0,
        "count": 0,
        "model_select": 0,
        "select": 0,
        "rows": 0,
    }, f"unexpected legacy calls: {legacy_counts}"
    assert plan_counts["plan_aggregate"] >= 1
    assert plan_counts["plan_count"] >= 1
    assert plan_counts["plan_models"] >= 4
    assert plan_counts["plan_select"] >= 4
    assert plan_counts["get_pk"] >= 2
    assert plan_counts["get_pk_rows"] >= 2
    assert telem.fallback_executions == 0


def test_all_ops_route_to_exec_plan_sqlite_unified(sqlite_unified_alias):
    data = _reset_and_seed(sqlite_unified_alias)
    _assert_all_ops_use_fused_exec_plan(sqlite_unified_alias, data)


def test_all_ops_route_to_exec_plan_pg18_unified(pg_unified_alias):
    data = _reset_and_seed(pg_unified_alias)
    _assert_all_ops_use_fused_exec_plan(pg_unified_alias, data)


def test_debug_wrappers_and_custom_field_fallbacks(sqlite_unified_alias):
    alias = sqlite_unified_alias
    conn = connections[alias]
    data = _reset_and_seed(alias)
    e0 = data["entries"][0]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. CaptureQueriesContext (force_debug_cursor=True) logs SQL cleanly for all ops.
        with CaptureQueriesContext(conn) as ctx:
            agg = W12LedgerEntry.objects.using(alias).aggregate(cnt=Count("id"))
            cnt = W12LedgerEntry.objects.using(alias).filter(active=True).count()
            obj, created = W12LedgerEntry.objects.using(alias).get_or_create(pk=e0.pk)
            obj.refresh_from_db()
        assert agg == {"cnt": 4}
        assert cnt == 3
        assert created is False and obj.pk == e0.pk
        assert len(ctx.captured_queries) >= 4

        # 2. override_settings(DEBUG=True) bypasses direct wire.
        with override_settings(DEBUG=True):
            assert stochelo_wire.is_debug_or_logged(conn) is True
            assert stochelo_wire._get_unified_session_fast(conn) is None
            agg_dbg = W12LedgerEntry.objects.using(alias).aggregate(total=Sum("qty"))
            assert agg_dbg == {"total": 22}

        # 3. execute_wrapper intercepts every SQL execution cleanly.
        wrapped_sqls: list[str] = []

        def wrapper(execute, sql, params, many, context):
            wrapped_sqls.append(sql)
            return execute(sql, params, many, context)

        with conn.execute_wrapper(wrapper):
            assert stochelo_wire._get_unified_session_fast(conn) is None
            agg_w = W12LedgerEntry.objects.using(alias).aggregate(cnt=Count("id"))
            cnt_w = W12LedgerEntry.objects.using(alias).filter(active=True).count()
            obj_w, _ = W12LedgerEntry.objects.using(alias).get_or_create(pk=e0.pk)
            obj_w.refresh_from_db()
        assert agg_w == {"cnt": 4} and cnt_w == 3
        assert len(wrapped_sqls) >= 4

        # 4. Non-standard CharField subclass declines Rust DeferredDbPrep unwrap cleanly.
        custom_agg = W12CustomItem.objects.using(alias).filter(tag="alpha").aggregate(
            cnt=Count("id"), s=Sum("total")
        )
        assert custom_agg == {"cnt": 1, "s": 10}
        custom_cnt = W12CustomItem.objects.using(alias).filter(tag="beta").count()
        assert custom_cnt == 1
        custom_obj = W12CustomItem.objects.using(alias).get(tag="alpha")
        assert custom_obj.tag == "alpha" and custom_obj.total == 10
        goc_custom, goc_created = W12CustomItem.objects.using(alias).get_or_create(tag="beta")
        assert goc_created is False and goc_custom.tag == "beta" and goc_custom.total == 25
