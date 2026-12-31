import asyncio
from contextlib import closing, nullcontext
import datetime
from decimal import Decimal
import inspect
import os
import statistics
import time

from asgiref.sync import ThreadSensitiveContext, async_to_sync, sync_to_async
import django
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from postgres_integer_binding import integer_binding_error
from postgres_test_database import POSTGRES_TEST_DATABASE

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-async-tx-rust",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import (
    DataError,
    IntegrityError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    connections,
    models,
    transaction,
)
from django.db.models import Count, F, Sum
from django.db.models.signals import m2m_changed, pre_save
from django.db.transaction import TransactionManagementError
from django.test.utils import isolate_apps
import psycopg
import pytest

import stochelo
from stochelo.async_wire import (
    close_async_wire_pools,
    configure_async_pool,
    get_async_wire_telemetry,
    get_pool_stats,
    reset_async_wire_telemetry,
    reset_pool_stats,
)


class AsyncTxCategory(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=96)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_async_tx_category"
        ordering = ["id"]


class AsyncTxTag(models.Model):
    code = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_async_tx_tag"
        ordering = ["id"]


class AsyncTxAccount(models.Model):
    code = models.CharField(max_length=64, unique=True)
    balance = models.IntegerField(default=0)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    note = models.CharField(max_length=128, default="")
    category = models.ForeignKey(
        AsyncTxCategory,
        on_delete=models.SET_NULL,
        null=True,
        related_name="accounts",
    )
    tags = models.ManyToManyField(AsyncTxTag, related_name="accounts")
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_async_tx_account"
        ordering = ["id"]
        get_latest_by = "created_at"


TX_MODELS = [AsyncTxCategory, AsyncTxTag, AsyncTxAccount]
TX_DROP_TABLES = [
    "stochelo_async_tx_account_tags",
    "stochelo_async_tx_account",
    "stochelo_async_tx_tag",
    "stochelo_async_tx_category",
]


def _pg_cfg(
    engine: str = "stochelo.backends.postgresql",
    *,
    options: dict | None = None,
) -> dict:
    cfg: dict = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "OPTIONS": dict(options) if options is not None else {},
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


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
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _open_psycopg_conn() -> psycopg.Connection:
    cfg = _pg_cfg("django.db.backends.postgresql")
    kwargs: dict = {
        "dbname": cfg["NAME"],
        "host": cfg["HOST"],
        "port": int(cfg["PORT"]),
        "connect_timeout": 3,
    }
    if cfg.get("USER"):
        kwargs["user"] = cfg["USER"]
    if cfg.get("PASSWORD"):
        kwargs["password"] = cfg["PASSWORD"]
    return psycopg.connect(**kwargs)


def _pg_available() -> bool:
    try:
        with _open_psycopg_conn() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _truncate_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE TABLE stochelo_async_tx_account_tags, "
            "stochelo_async_tx_account, stochelo_async_tx_tag, "
            "stochelo_async_tx_category RESTART IDENTITY CASCADE"
        )


def _base_dt(offset_secs: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc) + datetime.timedelta(
        seconds=offset_secs
    )


@pytest.fixture(scope="module")
def pg_aliases():
    if not _pg_available():
        pytest.skip("PostgreSQL server unavailable")

    stochelo.install()
    stochelo.enable_direct_driver()
    configure_async_pool(max_size=24, acquire_timeout_secs=10.0)

    uni = "async_tx_pg_uni"
    stock = "async_tx_pg_stock"
    aux = "async_tx_pg_aux"
    pgbouncer = "async_tx_pg_pgbouncer"
    repeatable = "async_tx_pg_repeatable"

    _register_alias(uni, _pg_cfg("stochelo.backends.postgresql"))
    _register_alias(stock, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(aux, _pg_cfg("stochelo.backends.postgresql"))
    _register_alias(
        pgbouncer,
        _pg_cfg("stochelo.backends.postgresql", options={"prepare_threshold": None}),
    )
    _register_alias(
        repeatable,
        _pg_cfg(
            "stochelo.backends.postgresql",
            options={"isolation_level": psycopg.IsolationLevel.REPEATABLE_READ},
        ),
    )

    conn = connections[uni]
    with conn.cursor() as cur:
        for table in TX_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
    with conn.schema_editor() as editor:
        for model in TX_MODELS:
            editor.create_model(model)

    yield {
        "uni": uni,
        "stock": stock,
        "aux": aux,
        "pgbouncer": pgbouncer,
        "repeatable": repeatable,
    }

    close_async_wire_pools()
    try:
        with connections[uni].cursor() as cur:
            for table in TX_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
    finally:
        for alias in (uni, stock, aux, pgbouncer, repeatable):
            _unregister_alias(alias)


@pytest.fixture(autouse=True)
def clean_tx_tables(pg_aliases):
    _truncate_tables(pg_aliases["uni"])
    reset_async_wire_telemetry()
    reset_pool_stats()
    yield


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("method", ["create", "save", "upsert"])
def test_expression_insert_preserves_parameter_types(pg_aliases, monkeypatch, backend, server_binding, method):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)

    async def insert(code, expression):
        values = {"note": expression, "created_at": _base_dt()}
        if method == "create":
            return await rows.acreate(code=code, **values)
        if method == "upsert":
            obj, created = await rows.aupdate_or_create(code=code, defaults=values)
            assert created
            return obj
        obj = AsyncTxAccount(code=code, **values)
        await obj.asave(using=alias)
        return obj

    async def write():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await insert("bad", RawSQL("%s::text[]::text", [[1, "x"]]))
            row = await insert("ok", RawSQL("pg_typeof(%s)::text", [[True, False, None]]))
            assert row.note == "boolean[]"
            assert (await rows.aget()).note == row.note

    asyncio.run(write())
    assert rows.get().note == "boolean[]"


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
def test_expression_insert_preserves_negative_literal(pg_aliases, backend):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="a", created_at=_base_dt())
            await rows.acreate(code="b", created_at=_base_dt(), note=RawSQL("%s::text", [-1]))

    with pytest.raises(ProgrammingError) as raised:
        asyncio.run(write())
    assert raised.value.__cause__.sqlstate == "42883"
    assert not rows.exists()


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("mode", ["one", "peers", "raise"])
@pytest.mark.parametrize("bulk", [False, True])
def test_async_save_deferred_fields(pg_aliases, backend, mode, bulk):
    if mode != "one" and not hasattr(models, "FETCH_PEERS"):
        pytest.skip("Fetch modes require Django 6.1")
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.create(code="one", note="before", created_at=_base_dt(1))
    accounts.create(code="two", note="other", created_at=_base_dt(2))

    class Rollback(Exception):
        pass

    async def save():
        source = accounts.only("balance").order_by("id")
        if mode == "peers":
            source = source.fetch_mode(models.FETCH_PEERS)
        if mode == "raise":
            source = source.fetch_mode(models.FETCH_RAISE)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                first, second = [obj async for obj in source]
                await accounts.filter(pk=first.pk).aupdate(note="pending")
                first.balance = 42

                async def write():
                    if bulk:
                        assert await accounts.abulk_update([first], ["note", "balance"]) == 1
                    else:
                        await first.asave(using=alias, update_fields=["note", "balance"])

                if mode == "raise":
                    from django.core.exceptions import FieldFetchBlocked

                    async with stochelo.aatomic(using=alias):
                        with pytest.raises(FieldFetchBlocked):
                            await write()
                        if not bulk:
                            with pytest.raises(TransactionManagementError):
                                await accounts.acount()
                        else:
                            assert await accounts.acount() == 2
                    assert (await accounts.aget(pk=first.pk)).balance == 0
                else:
                    await write()
                    assert first.note == "pending"
                    assert "code" in first.get_deferred_fields()
                    assert ("note" in second.get_deferred_fields()) == (mode == "one")
                    saved = await accounts.aget(pk=first.pk)
                    assert (saved.note, saved.balance) == ("pending", 42)
                raise Rollback

    asyncio.run(save())
    original = accounts.get(code="one")
    assert (original.note, original.balance) == ("before", 0)
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("insert", [False, True])
def test_async_save_deferred_missing_row_rollback(pg_aliases, insert):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.create(code="a", created_at=_base_dt(1))

    async def save():
        async with stochelo.aatomic(using=alias):
            account = await accounts.only("balance").aget()
            await accounts.filter(pk=account.pk).adelete()
            options = {"force_insert": True} if insert else {"update_fields": ["note"]}
            with pytest.raises(AsyncTxAccount.DoesNotExist):
                await account.asave(using=alias, **options)
            with pytest.raises(TransactionManagementError):
                await accounts.acount()

    asyncio.run(save())
    assert accounts.get().code == "a"


def test_abulk_update_deferred_missing_row(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def update():
        async with stochelo.aatomic(using=alias):
            for code in ("a", "b", "c"):
                await accounts.acreate(code=code, balance=7, created_at=_base_dt(1))
            first, second, last = [obj async for obj in accounts.only("pk").order_by("id")]
            first.balance = 12
            await accounts.filter(pk=first.pk).adelete()
            with pytest.raises(AsyncTxAccount.DoesNotExist):
                await accounts.abulk_update([first, second, last], ["balance", "note"], batch_size=2)
            assert second.balance == 7
            assert "note" in second.get_deferred_fields()
            assert "balance" in last.get_deferred_fields()
            assert await accounts.acount() == 2

    asyncio.run(update())


@pytest.mark.parametrize(
    "operation, expected",
    [("union", ["a", "b", "c"]), ("intersection", ["b"]), ("difference", ["a"])],
)
def test_combined_query_reads_pending_expression_matches(pg_aliases, operation, expected):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, note, balance in [("a", "a", 0), ("b", "b", 1), ("c", "", 2)]:
                await accounts.acreate(
                    code=code, note=note, balance=balance, created_at=_base_dt()
                )
            matches = accounts.filter(code__in=[F("note"), "other"]).order_by()
            positive = accounts.filter(balance__gt=0).order_by()
            combined = getattr(matches, operation)(positive)
            assert await combined.acount() == len(expected)
            codes = combined.order_by("code").values_list("code", flat=True)
            assert [code async for code in codes] == expected
            if len(expected) == 1:
                assert (await combined.aget()).code == expected[0]
            else:
                with pytest.raises(AsyncTxAccount.MultipleObjectsReturned):
                    await combined.aget()
                assert await combined.intersection(positive).acount() == 2

    asyncio.run(read())


@pytest.mark.parametrize(
    "operation, expected",
    [("union", ["b", "c", "d"]), ("intersection", ["b"]), ("difference", ["c"])],
)
def test_async_combined_distinct_branches(pg_aliases, operation, expected):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, balance in [("a", 1), ("b", 1), ("c", 2), ("d", 2)]:
                await accounts.acreate(code=code, balance=balance, created_at=_base_dt())
            latest = accounts.exclude(code="d").order_by("balance", "-pk").distinct("balance")
            other = accounts.filter(code__in=["b", "d"])
            combined = getattr(latest, operation)(other).order_by("code")
            assert await combined.acount() == len(expected)
            assert [row.code async for row in combined] == expected
            codes = combined.values_list("code", flat=True)
            assert [code async for code in codes.aiterator(chunk_size=1)] == expected
            assert (await combined.afirst()).code == expected[0]
            if len(expected) == 1:
                assert (await combined.aget()).code == expected[0]

    asyncio.run(read())


@pytest.mark.parametrize("method", ["alias", "annotate"])
def test_correlated_aggregate_order_survives_projection(pg_aliases, method):
    from django.db.models import OuterRef, Q, Subquery

    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            category = await categories.acreate(slug="group", title="Group")
            for code, balance in [("first", 10), ("second", 5)]:
                await accounts.acreate(
                    code=code, balance=balance, category=category, created_at=_base_dt(1)
                )
            total = Sum("balance", filter=Q(category_id=OuterRef("pk")))
            ranked = getattr(accounts, method)(total=total).order_by("total", "pk")
            query = categories.annotate(best=Subquery(ranked.values("code")[:1]))
            assert (await query.aget(pk=category.pk)).best == "second"

    asyncio.run(read())


def test_async_get_preserves_distinct_on_order(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for offset, code in enumerate(("old", "new")):
                await accounts.acreate(code=code, note=code, balance=5, created_at=_base_dt(offset))
            matches = accounts.filter(code__in=[F("note"), "other"]).distinct("balance")
            latest = matches.order_by("balance", "-created_at")
            earliest = matches.order_by("balance", "created_at")
            assert (await latest.aget()).code == "new"
            assert (await earliest.aget()).code == "old"
            assert await latest.values_list("code", flat=True).aget() == "new"

    asyncio.run(read())


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_async_combined_earliest_latest(pg_aliases, operation):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            early = await accounts.acreate(code="z", balance=20, created_at=_base_dt(1))
            late = await accounts.acreate(code="a", balance=10, created_at=_base_dt(2))
            rows = accounts.order_by()
            if operation == "union":
                combined = rows.filter(pk=early.pk).union(rows.filter(pk=late.pk))
            elif operation == "intersection":
                combined = rows.intersection(rows.filter(balance__gte=10))
            else:
                combined = rows.difference(rows.filter(balance__lt=10))

            assert await combined.aearliest() == early
            assert await combined.alatest() == late
            assert await combined.reverse().alatest("code") == late
            projected = combined.values_list("code", "balance")
            assert await projected.aearliest("balance", "-code") == ("a", 10)
            assert await projected.alatest("-balance", "code") == ("a", 10)
            with pytest.raises(TypeError, match="once a slice has been taken"):
                await combined[:1].aearliest()
            with pytest.raises(AsyncTxAccount.DoesNotExist):
                await rows.difference(rows).alatest()

    asyncio.run(read())


@pytest.mark.parametrize("operation", ["joined_xor", "sliced_or"])
def test_async_queryset_operators_use_pending_rows(pg_aliases, operation):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    categories = AsyncTxCategory.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            group = await categories.acreate(slug="group", title="Group")
            other = await categories.acreate(slug="other", title="Other")
            for code, balance, category in [("a", 5, group), ("b", 3, other), ("c", 10, group)]:
                await accounts.acreate(
                    code=code, balance=balance, category=category, created_at=_base_dt()
                )
            if operation == "joined_xor":
                rows = accounts.filter(category__slug="group") ^ accounts.filter(balance__lte=5)
            else:
                rows = accounts.filter(code="b") | accounts.order_by("-balance")[:1]
            assert await rows.acount() == 2
            assert await rows.aaggregate(total=Sum("balance")) == {"total": 13}
            assert [a.code async for a in rows.order_by("code")] == ["b", "c"]
            assert await rows.aupdate(note="matched") == 2

    asyncio.run(read())
    assert list(accounts.filter(note="matched").values_list("code", flat=True)) == ["b", "c"]


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_aatomic_reads_projected_aggregates(pg_aliases, monkeypatch, backend, server_binding):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="one", balance=3, created_at=_base_dt())
            await accounts.acreate(code="two", balance=7, created_at=_base_dt())
            projected = accounts.order_by("code").values_list("code", Sum("balance") + 1)
            assert await projected.acount() == 2
            assert await projected.aexists()
            assert await projected.afirst() == ("one", 4)
            assert await projected.aaggregate(n=Count("*")) == {"n": 2}
            assert [row async for row in projected.aiterator(chunk_size=1)] == [("one", 4), ("two", 8)]
            assert await stochelo.alist(accounts.order_by("code").values(total=Sum("balance"))) == [
                {"total": 3}, {"total": 7},
            ]
            raise ValueError("rollback")

    with pytest.raises(ValueError, match="rollback"):
        asyncio.run(read())
    assert not accounts.exists()
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("operation", ["slice", "union", "count", "exists", "sum"])
@pytest.mark.parametrize("outer", ["async", "sync"])
def test_compiled_json_reads_with_cold_postgres_features(pg_aliases, operation, outer):
    from django.db.models.functions import JSONArray, JSONObject

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias).order_by()

    async def read():
        if operation == "slice":
            return await accounts.order_by("pk")[:1].aaggregate(data=JSONObject(total=Sum("balance")))
        values = accounts.annotate(data=JSONArray("balance"))
        if operation == "exists":
            shared = values.intersection(values.filter(code="two")).order_by()
            return await shared.values_list("data", flat=True).aexists()
        combined = values.filter(code="one").union(values.filter(code="two")).order_by()
        projected = combined.values_list("pk", "data")
        if operation == "count":
            return await projected.acount()
        if operation == "sum":
            return await combined.values("balance", "data").aaggregate(total=Sum("balance"))
        return sorted([data async for _, data in projected])

    async def pending():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="one", balance=7, created_at=_base_dt())
            await accounts.acreate(code="two", balance=13, created_at=_base_dt())
            return await read()

    expected = {
        "slice": {"data": {"total": 7}},
        "union": [[7], [13]],
        "count": 2,
        "exists": True,
        "sum": {"total": 20},
    }
    if outer == "async":
        assert asyncio.run(pending()) == expected[operation]
    else:
        with transaction.atomic(using=alias):
            accounts.create(code="one", balance=7, created_at=_base_dt())
            accounts.create(code="two", balance=13, created_at=_base_dt())
            assert async_to_sync(read)() == expected[operation]


def test_async_aggregate_empty_union(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias).order_by()
    missing = accounts.filter(pk__in=[])
    empty = missing.union(accounts.filter(code__in=[]))

    async def read():
        assert await empty.aaggregate(total=Count("pk"), amount=Sum("balance", default=9)) == {
            "total": 0,
            "amount": 9,
        }

    async def pending():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="one", balance=7, created_at=_base_dt())
            stochelo.reset_telemetry()
            await read()
            assert stochelo.get_telemetry().native_empty_short_circuits == 1
            mixed = missing.values("pk").union(accounts.values("balance"))
            assert await mixed.aaggregate(total=Sum("pk")) == {"total": 7}

    asyncio.run(pending())
    with transaction.atomic(using=alias):
        transaction.set_rollback(True, using=alias)
        async_to_sync(read)()


@pytest.mark.parametrize(
    "operation, expected", [("union", 3), ("all", 4), ("intersection", 1), ("difference", 1)]
)
def test_async_aggregate_combined_accounts(pg_aliases, operation, expected):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for balance in (1, 2, 3):
                await accounts.acreate(code=str(balance), balance=balance, created_at=_base_dt())
            left = accounts.filter(balance__gte=2).order_by()
            right = accounts.filter(balance__lte=2).order_by()
            if operation == "all":
                combined = left.union(right, all=True)
            else:
                combined = getattr(left, operation)(right)
            counts = await combined.aaggregate(total=Count("*"), doubled=Count("*") * 2)
            assert counts == {"total": expected, "doubled": 2 * expected}
            assert await combined[:1].aaggregate(total=Count("*")) == {"total": 1}
            assert await combined.aaggregate() == {}

    asyncio.run(read())


@pytest.mark.parametrize("shape", ["defer", "joined", "only", "grouped"])
def test_async_bulk_reads_deferred_key(pg_aliases, shape):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            category = await AsyncTxCategory.objects.using(alias).acreate(slug="cat", title="Title")
            row = await accounts.acreate(code="old", category=category, created_at=_base_dt())
            await accounts.filter(pk=row.pk).aupdate(code="pending")
            rows = accounts.defer("code", "note")
            if shape == "joined":
                rows = rows.select_related("category")
            elif shape == "only":
                rows = accounts.select_related("category").only("balance", "category__slug")
            elif shape == "grouped":
                rows = rows.annotate(total=Count("pk"))
            indexed = await rows.ain_bulk(["pending"], field_name="code")
            assert indexed == {"pending": row}
            match = indexed["pending"]
            assert match.code == "pending"
            assert "note" in match.get_deferred_fields()
            if shape in ("joined", "only"):
                assert match.category.slug == "cat"
                assert ("title" in match.category.get_deferred_fields()) == (shape == "only")
            if shape == "grouped":
                assert match.total == 1

    asyncio.run(read())


@pytest.mark.parametrize("lookup", ["or", "comparison"])
def test_async_related_having_uses_pending_accounts(pg_aliases, lookup):
    from django.db.models import Q

    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)

    async def change():
        async with stochelo.aatomic(using=alias):
            for slug, balances in [("many", [1, 1]), ("single", [3]), ("special", [10])]:
                group = await categories.acreate(slug=slug, title="original")
                for i, balance in enumerate(balances):
                    await accounts.acreate(
                        code=f"{slug}-{i}", balance=balance, category=group, created_at=_base_dt()
                    )
            groups = categories.annotate(size=Count("accounts", distinct=True))
            if lookup == "or":
                rows = groups.filter(Q(size__gt=1) | Q(accounts__balance=10))
                expected = ["many", "special"]
            else:
                rows = groups.filter(size__gt=F("accounts__balance"))
                expected = ["many"]
            assert await rows.acount() == len(expected)
            assert [g.slug async for g in rows.order_by("slug")] == expected
            assert await rows.aupdate(title="selected") == len(expected)
            changed = categories.filter(title="selected").order_by("slug")
            assert [g.slug async for g in changed] == expected
            assert (await rows.adelete())[0] == len(expected)
            detached = accounts.filter(category=None).order_by("code")
            assert [a.code async for a in detached] == sorted([f"{slug}-0" for slug in expected] + ["many-1"])
            assert await categories.filter(title="original").acount() == 3 - len(expected)

    asyncio.run(change())


def test_correlated_having_reads_uncommitted_outer_values(pg_aliases):
    from django.db.models import Exists, OuterRef

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, balance in [("low", 4), ("high", 8)]:
                await accounts.acreate(code=code, balance=balance, created_at=_base_dt(1))
            totals = accounts.values("pk").annotate(total=Sum("balance"))
            larger = totals.filter(total__gt=OuterRef("balance"))
            codes = accounts.filter(Exists(larger)).values_list("code", flat=True)
            assert [code async for code in codes] == ["low"]

    asyncio.run(read())


@pytest.mark.parametrize(
    "operation, expected", [("and", ["b"]), ("or", ["a", "b", "c"]), ("xor", ["a", "c"])]
)
def test_async_right_operand_keeps_expression_filter(pg_aliases, operation, expected):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, note, balance in [("a", "a", 0), ("b", "b", 1), ("c", "", 2)]:
                await accounts.acreate(
                    code=code, note=note, balance=balance, created_at=_base_dt()
                )
            left = accounts.filter(balance__gt=0)
            right = accounts.filter(code__in=[F("note"), "other"])
            if operation == "and":
                rows = left & right
            elif operation == "or":
                rows = left | right
            else:
                rows = left ^ right
            assert [row.code async for row in rows.order_by("code")] == expected
            assert await rows.aupdate(amount=10) == len(expected)

    asyncio.run(read())
    assert list(accounts.filter(amount=10).values_list("code", flat=True)) == expected


@pytest.mark.parametrize("distinct", [False, True])
def test_async_filtered_window_reads_pending_rows(pg_aliases, distinct):
    from django.db.models import Window
    from django.db.models.functions import RowNumber

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, balance in [("a", 1), ("b", 2), ("c", 1)]:
                await accounts.acreate(code=code, balance=balance, created_at=_base_dt())
            ranked = accounts.annotate(position=Window(RowNumber(), order_by=F("pk").desc()))
            if distinct:
                rows = ranked.filter(position__lte=3).order_by("balance", "-pk").distinct("balance")
            else:
                rows = ranked.filter(position=F("balance")).order_by("balance")
            assert await rows.acount() == 2
            assert [(row.code, row.position) async for row in rows] == [("c", 1), ("b", 2)]
            codes = rows.values_list("code", flat=True)
            assert [code async for code in codes.aiterator(chunk_size=1)] == ["c", "b"]
            if distinct:
                indexed = await rows.ain_bulk(field_name="balance")
                assert {key: row.code for key, row in indexed.items()} == {1: "c", 2: "b"}

    asyncio.run(read())


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("use_tz", [False, True])
def test_datetime_array_aggregates(pg_aliases, monkeypatch, backend, use_tz):
    from zoneinfo import ZoneInfo

    from django.contrib.postgres.aggregates import ArrayAgg
    from django.test import override_settings

    alias = pg_aliases[backend]
    zone = "America/Toronto"
    if use_tz:
        monkeypatch.setitem(connections.databases[alias], "TIME_ZONE", zone)
    rows = AsyncTxAccount.objects.using(alias)
    times = ArrayAgg("created_at", order_by="pk")
    expected = [
        datetime.datetime(2026, month, 15, 12, tzinfo=ZoneInfo(zone) if use_tz else None)
        for month in (1, 7)
    ]

    def verify(result):
        assert result["first"].isoformat() == expected[0].isoformat()
        assert [v.isoformat() for v in result["times"]] == [v.isoformat() for v in expected]

    async def read():
        async with stochelo.aatomic(using=alias):
            for value in expected:
                await rows.acreate(code=str(value.month), created_at=value)
            verify(await rows.aaggregate(times=times, first=models.Min("created_at")))
            grouped = rows.values("balance").annotate(times=times, first=models.Min("created_at"))
            verify(await grouped.aget())

    with override_settings(USE_TZ=use_tz, TIME_ZONE="UTC" if use_tz else zone):
        asyncio.run(read())
        verify(rows.aggregate(times=times, first=models.Min("created_at")))


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
def test_async_reads_follow_transaction_timezone(pg_aliases, backend):
    from django.db.models import Min
    from django.db.models.expressions import RawSQL
    from django.test import override_settings

    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)
    rows.create(code="sample", created_at=_base_dt())
    noon = datetime.datetime(2026, 6, 1, 12)

    async def set_zone(zone):
        expr = RawSQL("set_config('TimeZone', %s, true)", [zone], output_field=models.TextField())
        assert await rows.annotate(zone=expr).values_list("zone", flat=True).aget() == zone

    async def read(zone, expected):
        async with stochelo.aatomic(using=alias):
            await set_zone(zone)
            assert (await rows.aget()).created_at == expected
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    await set_zone("UTC")
                    assert await rows.values_list("created_at", flat=True).aget() == noon
                    raise RuntimeError("undo")
            assert await rows.aaggregate(first=Min("created_at")) == {"first": expected}

    async def concurrent_reads():
        await asyncio.gather(
            read("America/Toronto", noon.replace(hour=8)),
            read("Asia/Kathmandu", noon.replace(hour=17, minute=45)),
        )
        assert (await rows.aget()).created_at == noon

    with override_settings(USE_TZ=False, TIME_ZONE="UTC"):
        asyncio.run(concurrent_reads())


def test_async_live_lookup_change_keeps_the_transaction(pg_aliases):
    from django.db.models.functions import Length
    from django.test.utils import register_lookup

    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)

    class Rollback(Exception):
        pass

    async def read():
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                category = await categories.acreate(slug="test", title="pending")
                with register_lookup(models.CharField, Length):
                    target = categories.filter(title__length=7)
                assert await target.acount() == 1
                assert await target.aupdate(title="changed") == 1
                assert (await categories.aget(pk=category.pk)).title == "changed"
                raise Rollback

    asyncio.run(read())
    assert not categories.exists()


@pytest.mark.parametrize("shape", ["in", "nested", "exists", "annotation", "distinct"])
def test_async_distinct_on_subquery_sees_pending_rows(pg_aliases, shape):
    from django.db.models import Exists, OuterRef, Subquery

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def change():
        async with stochelo.aatomic(using=alias):
            for code, balance in [("a", 1), ("b", 1), ("c", 2)]:
                await accounts.acreate(code=code, balance=balance, created_at=_base_dt())
            latest = accounts.order_by("balance", "-pk").distinct("balance")
            if shape in ("annotation", "distinct"):
                codes = latest.filter(balance=OuterRef("balance")).values("code")
                annotated = accounts.annotate(latest=Subquery(codes[:1]))
                if shape == "distinct":
                    annotated = annotated.distinct("pk")
                assert [row.latest async for row in annotated.order_by("pk")] == ["b", "b", "c"]
                return
            if shape == "exists":
                rows = accounts.filter(Exists(latest.filter(pk__gt=OuterRef("pk"))))
                expected = ["a", "b"]
            else:
                rows = accounts.filter(pk__in=latest.values("pk"))
                if shape == "nested":
                    for _ in range(2):
                        rows = accounts.filter(pk__in=rows.values("pk"))
                expected = ["b", "c"]
            assert [row.code async for row in rows.order_by("pk")] == expected
            assert await rows.aupdate(note="selected") == 2
            selected = accounts.filter(note="selected").order_by("pk")
            assert [row.code async for row in selected] == expected
            assert (await rows.adelete())[0] == 2
            assert await accounts.acount() == 1

    asyncio.run(change())


@pytest.mark.parametrize("operation", ["in", "exact", "arithmetic", "not_exists"])
def test_async_subquery_reads_pending_expression_filter(pg_aliases, operation):
    from django.db.models import Exists, OuterRef, Subquery

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for code, note, balance in [("a", "a", 4), ("b", "", 5)]:
                await accounts.acreate(
                    code=code, note=note, balance=balance, created_at=_base_dt()
                )
            matches = accounts.filter(code__in=[F("note"), "other"])
            if operation == "in":
                rows = accounts.filter(pk__in=matches.values("pk"))
            elif operation == "exact":
                rows = accounts.filter(pk=matches.values("pk")[:1])
            elif operation == "arithmetic":
                rows = accounts.filter(balance=Subquery(matches.values("balance")[:1]) + 1)
            else:
                rows = accounts.filter(~Exists(matches.filter(pk=OuterRef("pk"))))
            expected = "a" if operation in ("in", "exact") else "b"
            assert [row.code async for row in rows] == [expected]
            assert await rows.aupdate(amount=10) == 1
            return expected

    expected = asyncio.run(read())
    assert accounts.get(amount=10).code == expected


@pytest.mark.parametrize(
    "operation, expected",
    [("union", ["a", "b", "c"]), ("intersection", ["b"]), ("difference", ["a"])],
)
def test_async_combined_bulk_loads_missing_keys(pg_aliases, operation, expected):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            for balance, code in enumerate(("a", "b", "c")):
                await accounts.acreate(code=code, balance=balance, created_at=_base_dt())
            rows = accounts.only("balance")
            left = rows.filter(balance__lte=1)
            right = rows.filter(balance__gte=1)
            combined = getattr(left, operation)(right).order_by("balance")
            indexed = await combined.ain_bulk(field_name="code")
            assert list(indexed) == expected
            for code, row in indexed.items():
                assert code == row.code
                assert "note" in row.get_deferred_fields()

    asyncio.run(read())


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_aatomic_naive_local_datetimes(pg_aliases, monkeypatch, backend, server_binding):
    from django.test import override_settings

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    accounts = AsyncTxAccount.objects.using(alias)
    winter = datetime.datetime(2026, 1, 15, 12)
    summer = datetime.datetime(2026, 7, 15, 12)

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="winter", created_at=winter)
            await accounts.abulk_create([
                AsyncTxAccount(code="summer", created_at=summer),
                AsyncTxAccount(code="other", created_at=winter),
            ])
            assert await accounts.filter(created_at=winter).acount() == 2
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    assert await accounts.filter(created_at=winter).aupdate(created_at=summer) == 2
                    raise RuntimeError("undo")
            assert (await accounts.aget(code="winter")).created_at == winter

    with override_settings(USE_TZ=False, TIME_ZONE="America/Toronto"):
        asyncio.run(write())
    with _open_psycopg_conn() as observer:
        rows = observer.execute(
            "SELECT code, created_at AT TIME ZONE 'UTC' FROM stochelo_async_tx_account"
        ).fetchall()
    assert dict(rows) == {
        "winter": winter.replace(hour=17),
        "summer": summer.replace(hour=16),
        "other": winter.replace(hour=17),
    }


@pytest.mark.parametrize("method", ["update", "delete", "bulk_update", "get_or_create", "update_or_create"])
def test_async_write_fallback_uses_original_queryset(pg_aliases, monkeypatch, method):
    from django.db import router
    from django.db.models.expressions import RawSQL

    writer, reader = pg_aliases["uni"], pg_aliases["aux"]
    category = AsyncTxCategory.objects.using(writer).create(slug="a", title="Original")
    accounts = AsyncTxAccount.objects.using(writer)
    account = accounts.create(code="routed", balance=10, category=category, created_at=_base_dt())

    class SplitRouter:
        def db_for_read(self, model, **hints):
            return reader

        def db_for_write(self, model, **hints):
            return writer

    monkeypatch.setattr(router, "routers", [SplitRouter()])
    title = RawSQL('"stochelo_async_tx_category"."title"', (), output_field=models.CharField())
    rows = AsyncTxAccount.objects.filter(category__slug="a").annotate(category_title=title)
    assert [row.balance for row in rows] == [10]
    assert rows.db == reader

    if method == "update":
        assert asyncio.run(rows.aupdate(balance=20)) == 1
        assert [row.balance for row in rows] == [20]
    elif method == "delete":
        assert asyncio.run(rows.adelete())[0] == 1
        assert list(rows) == []
    elif method == "bulk_update":
        account.balance = 20
        assert asyncio.run(rows.abulk_update([account], ["balance"])) == 1
    else:
        def receiver(**kwargs):
            pass

        pre_save.connect(receiver, sender=AsyncTxAccount)
        try:
            operation = getattr(rows, "a" + method)
            obj, created = asyncio.run(operation(code="routed", defaults={"balance": 20}))
            assert obj.pk == account.pk
            assert not created
        finally:
            pre_save.disconnect(receiver, sender=AsyncTxAccount)
    assert rows.db == (reader if method == "delete" else writer)


def test_aatomic_commit_persists_all_async_writes_zero_fallbacks(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        cat = await AsyncTxCategory.objects.using(alias).acreate(slug="core", title="Core")
        reset_async_wire_telemetry()

        async with stochelo.aatomic(using=alias):
            a1 = await AsyncTxAccount.objects.using(alias).acreate(
                code="acc-1",
                balance=100,
                amount=Decimal("10.50"),
                note="initial",
                category=cat,
                created_at=_base_dt(1),
            )
            a2 = AsyncTxAccount(
                code="acc-2",
                balance=200,
                amount=Decimal("20.00"),
                note="via-asave",
                category=cat,
                created_at=_base_dt(2),
            )
            await a2.asave(using=alias)

            bulk_created = await AsyncTxAccount.objects.using(alias).abulk_create(
                [
                    AsyncTxAccount(
                        code="acc-3",
                        balance=300,
                        amount=Decimal("30.00"),
                        note="bulk-3",
                        category=cat,
                        created_at=_base_dt(3),
                    ),
                    AsyncTxAccount(
                        code="acc-4",
                        balance=400,
                        amount=Decimal("40.00"),
                        note="bulk-4",
                        category=cat,
                        created_at=_base_dt(4),
                    ),
                ]
            )
            assert len(bulk_created) == 2

            updated_count = await AsyncTxAccount.objects.using(alias).filter(code="acc-1").aupdate(
                balance=150, note="updated"
            )
            assert updated_count == 1

            bulk_created[0].balance = 350
            bulk_created[1].balance = 450
            await AsyncTxAccount.objects.using(alias).abulk_update(bulk_created, ["balance"])

            got, created = await AsyncTxAccount.objects.using(alias).aget_or_create(
                code="acc-5",
                defaults={
                    "balance": 500,
                    "amount": Decimal("50.00"),
                    "note": "goc",
                    "category": cat,
                    "created_at": _base_dt(5),
                },
            )
            assert created is True
            assert got.balance == 500

            got2, created2 = await AsyncTxAccount.objects.using(alias).aget_or_create(
                code="acc-5",
                defaults={"balance": 999, "created_at": _base_dt(6)},
            )
            assert created2 is False
            assert got2.id == got.id

            uoc, uoc_created = await AsyncTxAccount.objects.using(alias).aupdate_or_create(
                code="acc-5",
                defaults={"balance": 555, "note": "uoc-updated"},
            )
            assert uoc_created is False
            assert uoc.balance == 555

            await a1.arefresh_from_db(using=alias)
            assert a1.balance == 150
            assert a1.note == "updated"

            del_count, _ = await AsyncTxAccount.objects.using(alias).filter(code="acc-4").adelete()
            assert del_count == 1

            del_a2_count, del_a2_map = await a2.adelete(using=alias)
            assert del_a2_count == 1
            assert del_a2_map == {AsyncTxAccount._meta.label: 1}

        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions > 0, snap
        assert snap.async_wire_fallbacks == 0, snap

        rows = await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        assert [(r.code, r.balance, r.note) for r in rows] == [
            ("acc-1", 150, "updated"),
            ("acc-3", 350, "bulk-3"),
            ("acc-5", 555, "uoc-updated"),
        ]
        stats = get_pool_stats()
        assert stats.in_use_connections == 0, stats

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["uni", "pgbouncer", "stock"])
def test_text_assignment_uses_database_numeric_format(pg_aliases, backend):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)
    row = rows.create(code="a", balance=-15, amount=Decimal("2.30"), created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            assert await rows.aupdate(note=F("balance") + 1) == 1
            assert (await rows.aget(pk=row.pk)).note == "-14"
            row.note = F("amount")
            await row.asave(using=alias, update_fields=["note"])
            assert (await rows.aget(pk=row.pk)).note == "2.30"
            assert await rows.aupdate(note=RawSQL("balance * 2", [])) == 1

    asyncio.run(write())
    assert rows.get().note == "-30"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_bulk_update_converts_subclass_once_in_batch_order(pg_aliases, monkeypatch, engine, server_binding):
    calls = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    alias = pg_aliases[engine]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)
    first = rows.create(code="a", created_at=_base_dt())
    second = rows.create(code="b", created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            first.balance = Amount(10)
            first.note = F("code")
            assert await rows.abulk_update([first], ["balance", "note"]) == 1
            assert calls == [10]
            assert (await rows.aget(pk=first.pk)).balance == 11

            first.code = "b"
            first.balance = F("balance")
            second.balance = Amount(20)
            async with stochelo.aatomic(using=alias):
                with pytest.raises(IntegrityError):
                    await rows.abulk_update([first, second], ["code", "balance"], batch_size=1)
            assert calls == [10]

    asyncio.run(write())
    assert list(rows.values_list("code", "balance", "note")) == [("a", 11, "a"), ("b", 0, "")]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_bulk_update_reports_first_failing_batch(pg_aliases, monkeypatch, engine, server_binding):
    alias = pg_aliases[engine]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)
    first = rows.create(code="a", created_at=_base_dt())
    second = rows.create(code="b", created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            first.code = "b"
            for invalid in ("bad", 2**45, F("unknown")):
                second.balance = invalid
                async with stochelo.aatomic(using=alias):
                    await rows.aupdate(note="discard")
                    with pytest.raises(IntegrityError) as failure:
                        await rows.abulk_update([first, second], ["code", "balance"], batch_size=1)
                    assert failure.value.__cause__.sqlstate == "23505"
                    with pytest.raises(TransactionManagementError):
                        await rows.acount()
            first.code = F("missing_first")
            first.balance = "bad"
            async with stochelo.aatomic(using=alias):
                with pytest.raises(FieldError, match="missing_first"):
                    await rows.abulk_update([first], ["code", "balance"])
            first.code = "c"
            first.balance = 1
            async with stochelo.aatomic(using=alias):
                with pytest.raises(FieldError, match="unknown"):
                    await rows.abulk_update([first, second], ["code", "balance"], batch_size=1)
            assert await rows.acount() == 2

    asyncio.run(write())
    assert list(rows.values_list("code", "balance", "note")) == [("a", 0, ""), ("b", 0, "")]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_aupdate_conversion_error_rolls_back(pg_aliases, monkeypatch, engine, server_binding):
    calls = []
    committed = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            raise ValueError("invalid amount")

    alias = pg_aliases[engine]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)
    rows.create(code="a", created_at=_base_dt())

    async def write():
        literal = models.Value(Amount(1), output_field=models.IntegerField())
        for target in (rows, rows.none(), rows.filter(pk__in=[])):
            for value in (Amount(1), literal, models.Case(models.When(code="a", then=literal))):
                calls.clear()
                async with stochelo.aatomic(using=alias):
                    await rows.aupdate(note="discard")
                    transaction.on_commit(lambda: committed.append(True), using=alias)
                    with pytest.raises(ValueError):
                        await target.aupdate(balance=value)
                    with pytest.raises(TransactionManagementError):
                        await rows.acount()
                assert calls == [1]
                assert committed == []
                assert (await rows.aget()).note == ""

    asyncio.run(write())


@pytest.mark.parametrize("engine", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_model_write_conversion_runs_once_inside_transaction(pg_aliases, monkeypatch, engine, server_binding):
    calls = []
    committed = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            if self < 0:
                raise ValueError("invalid amount")
            return int.__int__(self) + len(calls)

    alias = pg_aliases[engine]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)
    row = rows.create(code="a", created_at=_base_dt())

    async def write():
        for method in ("create", "save", "expression"):
            calls.clear()
            async with stochelo.aatomic(using=alias):
                await rows.aupdate(note="discard")
                transaction.on_commit(lambda: committed.append(True), using=alias)
                with pytest.raises(ValueError):
                    if method == "create":
                        await rows.acreate(code="b", balance=Amount(-1), created_at=_base_dt())
                    else:
                        row.balance = Amount(-1) if method == "save" else models.Value(Amount(-1))
                        await row.asave(using=alias, update_fields=["balance"])
                with pytest.raises(TransactionManagementError):
                    await rows.acount()
            assert calls == [-1]
            assert committed == []
            assert (await rows.aget()).note == ""

        calls.clear()
        async with stochelo.aatomic(using=alias):
            row.balance = Amount(10)
            row.note = F("code")
            await row.asave(using=alias, update_fields=["balance", "note"])
            other = AsyncTxAccount(code="b", balance=Amount(20), note=models.Value("b"), created_at=_base_dt())
            await rows.abulk_create([other])
        assert calls == [10, 20]

    asyncio.run(write())
    assert list(rows.order_by("code").values_list("balance", "note")) == [(11, "a"), (22, "b")]


@pytest.mark.parametrize("engine", ["stock", "uni"])
def test_bulk_update_expression_failure(pg_aliases, engine):
    rows = AsyncTxAccount.objects.using(pg_aliases[engine])
    a = rows.create(code="a", balance=10, created_at=_base_dt(1))
    b = rows.create(code="b", balance=20, created_at=_base_dt(2))
    a.balance = F("balance") + 1
    b.balance = F("balance") + 2_147_483_647

    async def write():
        with pytest.raises(DataError):
            await rows.abulk_update([a, b], ["balance"], batch_size=1)
        assert [row.balance async for row in rows.order_by("code")] == [10, 20]
        b.balance = F("balance") - 1
        async with stochelo.aatomic(using=pg_aliases[engine]):
            assert await rows.abulk_update([a, b], ["balance"], batch_size=1) == 2
        assert [row.balance async for row in rows.order_by("code")] == [11, 19]
        assert get_async_wire_telemetry().async_wire_fallbacks == 0

    asyncio.run(write())


@pytest.mark.parametrize("backend", ["uni", "pgbouncer", "stock"])
def test_text_case_preserves_numeric_branches(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)
    first = rows.create(code="a", balance=12, created_at=_base_dt())
    second = rows.create(code="b", balance=24, created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            label = models.Case(
                models.When(pk=first.pk, then=F("balance")),
                default=models.Value("002"),
                output_field=models.CharField(),
            )
            labels = rows.annotate(label=label).order_by("pk").values_list("label", flat=True)
            assert await stochelo.alist(labels) == [12, 2]
            first.note = F("balance")
            second.note = "002"
            assert await rows.abulk_update([first, second], ["note"]) == 2
        with pytest.raises(DataError) as raised:
            async with stochelo.aatomic(using=alias):
                await rows.aupdate(note="pending")
                second.note = "invalid"
                await rows.abulk_update([first, second], ["note"])
        assert raised.value.__cause__.sqlstate == "22P02"

    asyncio.run(write())
    assert list(rows.order_by("pk").values_list("note", flat=True)) == ["12", "2"]


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_explicit_upsert_locks_inside_async_transaction(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    existing = rows.create(slug="existing", title="before")

    def unlocked():
        with _open_psycopg_conn() as conn:
            return conn.execute(
                "SELECT slug FROM stochelo_async_tx_category FOR UPDATE SKIP LOCKED"
            ).fetchall()

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=alias):
                locked = rows.select_for_update(nowait=True, of=("self",))
                obj, created = await locked.aget_or_create(slug="existing")
                assert not created and obj.pk == existing.pk
                assert await asyncio.to_thread(unlocked) == []
                with pytest.raises(FieldError, match="missing"):
                    await rows.select_for_update(of=("missing",)).aget_or_create(slug="existing")
                updated, created = await rows.select_for_update(skip_locked=True).aupdate_or_create(
                    slug="existing", defaults={"title": "changed"}
                )
                assert not created and updated.title == "changed"
                new, created = await locked.aget_or_create(slug="new", defaults={"title": "new"})
                assert created and new.title == "new"
                empty = rows.none().select_for_update(of=("missing",))
                extra, created = await empty.aget_or_create(slug="extra", defaults={"title": "extra"})
                assert created and extra.title == "extra"
                raise RuntimeError("roll back")

    asyncio.run(verify())
    assert unlocked() == [("existing",)]
    assert rows.get().title == "before"


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
@pytest.mark.parametrize("field", ["balance", "amount"])
def test_async_upsert_invalid_defaults(pg_aliases, backend, method, field):
    from django.core.exceptions import ValidationError

    error = ValueError if field == "balance" else ValidationError
    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="existing", created_at=_base_dt())
            defaults = {field: "bad", "created_at": _base_dt()}
            with pytest.raises(error):
                await getattr(rows, method)(code="new", defaults=defaults)
            assert await rows.acount() == 1
            if method == "aupdate_or_create":
                with pytest.raises(error):
                    await rows.aupdate_or_create(code="existing", defaults=defaults)
            else:
                obj, created = await rows.aget_or_create(code="existing", defaults=defaults)
                assert not created and obj.balance == 0
            defaults = {"balance": Decimal("7.8"), "created_at": _base_dt()}
            obj, created = await getattr(rows, method)(code="new", defaults=defaults)
            assert created and obj.balance == Decimal("7.8")
            assert (await rows.aget(pk=obj.pk)).balance == 7

    asyncio.run(write())
    assert rows.count() == 2
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("operation", ["create", "bulk", "upsert"])
@isolate_apps()
def test_async_pool_evicts_stale_write_plan(pg_aliases, operation):
    alias = pg_aliases["uni"]

    class Item(models.Model):
        code = models.CharField(max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_tx_migration"

    async def write(code):
        items = Item.objects.using(alias)
        if operation == "create":
            await items.acreate(code=code)
        elif operation == "bulk":
            await items.abulk_create([Item(code=code), Item(code=code + "2")], batch_size=1)
        else:
            await items.aupdate_or_create(pk=1, defaults={"code": code})

    close_async_wire_pools()
    with _open_psycopg_conn() as conn:
        conn.autocommit = True
        conn.execute(
            "CREATE TABLE stochelo_async_tx_migration ("
            "id integer GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, code varchar(32) NOT NULL)"
        )
        try:
            asyncio.run(write("old"))
            conn.execute("ALTER TABLE stochelo_async_tx_migration ALTER COLUMN id TYPE bigint")
            with pytest.raises(NotSupportedError) as caught:
                asyncio.run(write("rejected"))
            assert caught.value.__cause__.sqlstate == "0A000"
            asyncio.run(write("new"))
            rows = conn.execute("SELECT code FROM stochelo_async_tx_migration ORDER BY id")
            assert [code for code, in rows] == {
                "create": ["old", "new"],
                "bulk": ["old", "old2", "new", "new2"],
                "upsert": ["new"],
            }[operation]
        finally:
            conn.execute("DROP TABLE IF EXISTS stochelo_async_tx_migration")
            close_async_wire_pools()


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize(
    "field,value",
    [
        (models.BooleanField(primary_key=True), False),
        (models.FloatField(primary_key=True), 1.125),
        (models.GenericIPAddressField(primary_key=True), "192.0.2.1"),
        (models.GenericIPAddressField(primary_key=True), "2001:db8::42"),
        (models.DecimalField(primary_key=True, max_digits=20, decimal_places=4), Decimal("-12345.0625")),
        (models.BinaryField(primary_key=True), b"key\x00"),
        (models.DateField(primary_key=True), datetime.date(1980, 1, 2)),
        (models.TimeField(primary_key=True), datetime.time(23, 5, 41, 23)),
        (models.DateTimeField(primary_key=True), _base_dt().replace(microsecond=123456)),
        (models.DurationField(primary_key=True), datetime.timedelta(days=-1, microseconds=12)),
    ],
)
@isolate_apps()
def test_async_upsert_locked_key_types(pg_aliases, backend, field, value):
    alias = pg_aliases[backend]

    class Item(models.Model):
        key = field.clone()
        name = models.CharField(max_length=20)
        count = models.IntegerField(default=0)

        class Meta:
            app_label = "contenttypes"
            db_table = f"stochelo_async_tx_locked_{field.get_internal_type().lower()}"

    async def update():
        items = Item.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await items.acreate(pk=value, name="target")
            obj, created = await items.aupdate_or_create(name="target", defaults={"count": 2})
            assert not created and obj.pk == value
            assert (await items.aget(pk=value)).count == 2

    conn = connections[alias]
    with conn.schema_editor() as editor:
        editor.create_model(Item)
    try:
        reset_async_wire_telemetry()
        asyncio.run(update())
        assert get_async_wire_telemetry().async_wire_fallbacks == 0
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(Item)


@pytest.mark.parametrize(
    "field,value",
    [
        (models.BooleanField(primary_key=True), False),
        (models.FloatField(primary_key=True), 1.125),
        (models.DurationField(primary_key=True), datetime.timedelta(days=-1, microseconds=12)),
        (models.GenericIPAddressField(primary_key=True), "::1"),
        (models.BinaryField(primary_key=True), b"key\x00"),
    ],
)
@isolate_apps("django.contrib.contenttypes")
def test_async_prefetch_scalar_keys(pg_aliases, field, value):
    alias = pg_aliases["uni"]
    suffix = field.get_internal_type().lower()

    class Parent(models.Model):
        key = field.clone()

        class Meta:
            app_label = "contenttypes"
            db_table = f"stochelo_prefetch_parent_{suffix}"

    class Child(models.Model):
        parent = models.ForeignKey(Parent, null=True, related_name="children", on_delete=models.CASCADE)
        groups = models.ManyToManyField(Parent, related_name="members")

        class Meta:
            app_label = "contenttypes"
            db_table = f"stochelo_prefetch_child_{suffix}"

    async def read():
        children = Child.objects.using(alias).order_by("pk").prefetch_related("parent")
        linked, unlinked = await stochelo.alist(children)
        assert linked.parent.pk == value
        assert unlinked.parent is None
        selected = models.Prefetch(
            "members", queryset=Child.objects.using(alias).order_by("pk")[:1], to_attr="first_members"
        )
        parents = Parent.objects.using(alias).prefetch_related("children", "members", selected)
        (parent,) = await stochelo.alist(parents)
        assert list(parent.children.all()) == [linked]
        assert list(parent.members.all()) == [unlinked]
        assert parent.first_members == [unlinked]

    async def native():
        async with stochelo.aatomic(using=alias):
            await read()

    conn = connections[alias]
    with conn.schema_editor() as editor:
        editor.create_model(Parent)
        editor.create_model(Child)
    try:
        parent = Parent.objects.using(alias).create(pk=value)
        Child.objects.using(alias).create(parent=parent)
        member = Child.objects.using(alias).create(parent=None)
        member.groups.add(parent)
        assert list(parent.members.all()) == [member]
        asyncio.run(native())
        with transaction.atomic(using=alias):
            async_to_sync(read)()
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(Child)
            editor.delete_model(Parent)


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("use_tz", [False, True])
@isolate_apps()
def test_async_temporal_arrays(pg_aliases, monkeypatch, backend, use_tz):
    from django.contrib.postgres.fields import ArrayField
    from django.test import override_settings

    alias = pg_aliases[backend]
    zone = "America/Toronto"
    if use_tz:
        monkeypatch.setitem(connections.databases[alias], "TIME_ZONE", zone)

    class Schedule(models.Model):
        days = ArrayField(models.DateField())
        times = ArrayField(models.TimeField())
        windows = ArrayField(ArrayField(models.DateTimeField(null=True)))

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_schedule"

    async def write():
        rows = Schedule.objects.using(alias)
        winter = datetime.datetime(2026, 1, 15, 12)
        summer = datetime.datetime(2026, 7, 15, 12)
        if use_tz:
            winter = winter.replace(hour=17, tzinfo=datetime.timezone.utc)
            summer = summer.replace(hour=16, tzinfo=datetime.timezone.utc)
        async with stochelo.aatomic(using=alias):
            row = await rows.acreate(
                days=["2026-01-15"], times=["12:30"], windows=[[winter, None], [None, summer]]
            )
            selected = rows.filter(days__contains=[winter.date()], times=[datetime.time(12, 30)])
            saved = await selected.aget()
            assert saved.pk == row.pk
            assert saved.windows[0][0].isoformat() == "2026-01-15T12:00:00" + ("-05:00" if use_tz else "")
            assert saved.windows[1][1].isoformat() == "2026-07-15T12:00:00" + ("-04:00" if use_tz else "")
            assert saved.windows[0][1] is None and saved.windows[1][0] is None
            if use_tz:
                assert await selected.aupdate(windows=[[winter.replace(hour=0)]]) == 1
                assert (await rows.filter(windows=[[winter.date()]]).adelete())[0] == 0
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await rows.filter(windows=[["invalid"]]).adelete()
            assert await selected.aupdate(windows=[]) == 1
            assert await rows.values_list("windows", flat=True).aget() == []

    with connections[alias].schema_editor() as editor:
        editor.create_model(Schedule)
    try:
        with override_settings(USE_TZ=use_tz, TIME_ZONE="UTC" if use_tz else zone):
            asyncio.run(write())
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Schedule)


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [True, False])
@isolate_apps()
def test_async_duration_writes(pg_aliases, monkeypatch, backend, server_binding):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Item(models.Model):
        elapsed = models.DurationField(null=True)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_duration"

    async def write():
        items = Item.objects.using(alias)
        values = [datetime.timedelta(microseconds=-1), None, datetime.timedelta(days=2, microseconds=123)]
        async with stochelo.aatomic(using=alias):
            saved = await items.abulk_create([Item(elapsed=value) for value in values])
            assert [v async for v in items.order_by("pk").values_list("elapsed", flat=True)] == values
            row = await items.acreate(elapsed="2 hours")
            assert row.elapsed == "2 hours"
            assert (await items.aget(pk=row.pk)).elapsed == datetime.timedelta(hours=2)
            await items.filter(pk=row.pk).aupdate(elapsed="P1DT2H")
            assert (await items.aget(pk=row.pk)).elapsed == datetime.timedelta(days=1, hours=2)
            saved[1].elapsed = "10 minutes"
            await items.abulk_update(saved, ["elapsed"])
            assert (await items.aget(pk=saved[1].pk)).elapsed == datetime.timedelta(minutes=10)
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await items.abulk_create([Item(elapsed=values[0]), Item(elapsed="2 hours")])
            assert await items.acount() == 4
            await items.abulk_create([Item(elapsed=values[0]), Item(elapsed="2 hours")], batch_size=1)
            assert await items.acount() == 6
            await items.abulk_create([Item(elapsed="2 minutes"), Item(elapsed="3 minutes")])
            assert (await items.alast()).elapsed == datetime.timedelta(minutes=3)
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await items.acreate(elapsed="invalid duration")
            assert await items.acount() == 8
            for value, error in ((1, ProgrammingError), ({}, ProgrammingError), ("1\x00", DataError)):
                with pytest.raises(error):
                    async with stochelo.aatomic(using=alias):
                        await items.acreate(elapsed=value)
            inserts = []

            def observe(execute, sql, params, many, context):
                if sql.startswith("INSERT"):
                    inserts.append((sql, params))
                return execute(sql, params, many, context)

            for batch_size, state in ((1, "42804"), (2, "42846")):
                with pytest.raises(ProgrammingError) as exc, connections[alias].execute_wrapper(observe):
                    async with stochelo.aatomic(using=alias):
                        await items.abulk_create([Item(elapsed=1), Item(elapsed=2)], batch_size=batch_size)
                assert exc.value.__cause__.sqlstate == state
            sql, params = inserts[-1]
            assert "%s" in sql and list(params[0]) == [1, 2]
            with pytest.raises(ProgrammingError):
                async with stochelo.aatomic(using=alias):
                    await items.abulk_create(
                        [Item(elapsed=values[0]), Item(elapsed=values[0]), Item(elapsed=1)], batch_size=2
                    )
            first = Item(pk=100, elapsed=values[0])
            with pytest.raises(ProgrammingError):
                async with stochelo.aatomic(using=alias):
                    await items.abulk_create([first, Item(elapsed=1), Item(elapsed=2)])
            assert not first._state.adding
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await items.abulk_create([Item(elapsed=values[0]), Item(elapsed=1)])
            assert await items.acount() == 8

    with connections[alias].schema_editor() as editor:
        editor.create_model(Item)
    try:
        reset_async_wire_telemetry()
        asyncio.run(write())
        assert get_async_wire_telemetry().async_wire_fallbacks == 0
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Item)


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_async_upsert_converts_only_the_selected_defaults(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)

    async def write():
        conn = connections[alias]
        conn.force_debug_cursor = True
        async with stochelo.aatomic(using=alias):
            obj, created = await rows.aupdate_or_create(
                code="a", defaults={"balance": "bad"}, create_defaults={"created_at": _base_dt()}
            )
            assert created and obj.balance == 0
            start = len(conn.queries)
            obj, created = await rows.aupdate_or_create(
                code="a", defaults={"balance": Decimal("5.25")}, create_defaults={"amount": "bad"}
            )
            assert not created and obj.balance == Decimal("5.25")
            assert sum("FOR UPDATE" in query["sql"] for query in conn.queries[start:]) == 1
            await rows.acreate(code="b", created_at=_base_dt())
            with pytest.raises(AsyncTxAccount.MultipleObjectsReturned):
                await rows.aupdate_or_create(defaults={"balance": "bad"})
            assert (await rows.aget(code="a")).balance == 5

    asyncio.run(write())
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("mode", ["one", "peers", "raise"])
@pytest.mark.parametrize("defaults", [{}, {"balance": 7}])
def test_async_upsert_deferred_pre_save_fields(pg_aliases, backend, mode, defaults):
    if mode != "one" and not hasattr(models, "FETCH_PEERS"):
        pytest.skip("Fetch modes require Django 6.1")
    alias = pg_aliases[backend]
    rows = AsyncTxAccount.objects.using(alias)
    rows.create(code="existing", created_at=_base_dt())

    async def write():
        conn = connections[alias]
        conn.force_debug_cursor = True
        source = rows.only("balance")
        if mode == "peers":
            source = source.fetch_mode(models.FETCH_PEERS)
        if mode == "raise":
            source = source.fetch_mode(models.FETCH_RAISE)
        async with stochelo.aatomic(using=alias):
            obj, created = await source.aupdate_or_create(
                code="new", defaults=defaults, create_defaults={"created_at": _base_dt()}
            )
            assert created and obj.balance == 0
            start = len(conn.queries)
            if mode == "raise":
                from django.core.exceptions import FieldFetchBlocked

                with pytest.raises(FieldFetchBlocked, match="created_at"):
                    await source.aupdate_or_create(code="existing", defaults=defaults)
                assert (await rows.aget(code="existing")).balance == 0
                obj, created = await source.aupdate_or_create(
                    code="existing", defaults={**defaults, "created_at": _base_dt()}
                )
            else:
                obj, created = await source.aupdate_or_create(code="existing", defaults=defaults)
            assert not created and obj.balance == defaults.get("balance", 0)
            assert "note" in obj.get_deferred_fields()
            assert "created_at" not in obj.get_deferred_fields()
            assert obj.created_at == _base_dt()
            updates = [q["sql"] for q in conn.queries[start:] if q["sql"].startswith("UPDATE")]
            assert len(updates) == 1 and '"created_at"' in updates[0]

    asyncio.run(write())
    assert rows.get(code="existing").balance == defaults.get("balance", 0)
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("parent", [False, True])
def test_async_upsert_recovers_from_failed_update(pg_aliases, parent):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    rows.create(slug="existing", title="unchanged")

    async def write():
        await rows.acreate(slug="before", title="before")
        with pytest.raises(IntegrityError):
            await rows.aupdate_or_create(slug="existing", defaults={"slug": "before"})
        with pytest.raises(DataError):
            await rows.aupdate_or_create(slug="existing", defaults={"title": "x" * 97})
        await rows.acreate(slug="after", title="after")

    if parent:
        with transaction.atomic(using=alias):
            async_to_sync(write)()
    else:
        asyncio.run(stochelo.aatomic(using=alias)(write)())

    assert list(rows.order_by("slug").values_list("title", flat=True)) == [
        "after", "before", "unchanged"
    ]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
def test_concurrent_upserts_share_one_transaction(pg_aliases, parent, method):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)

    async def write():
        upsert = getattr(rows, method)
        attempts = await asyncio.gather(
            upsert(slug="first", defaults={"title": "one"}),
            upsert(slug="invalid", defaults={"title": None}),
            upsert(slug="last", defaults={"title": "two"}),
            return_exceptions=True,
        )
        assert isinstance(attempts[1], IntegrityError), attempts
        assert attempts[0][1] and attempts[2][1]
        await rows.acreate(slug="after", title="after")

    if parent:
        with transaction.atomic(using=alias):
            asyncio.run(write())
    else:
        asyncio.run(stochelo.aatomic(using=alias)(write)())

    assert list(rows.order_by("slug").values_list("slug", flat=True)) == [
        "after", "first", "last"
    ]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_failed_upsert_does_not_roll_back_concurrent_insert(pg_aliases, parent, nested):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    rows.create(slug="existing", title="original")

    async def insert():
        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            return await rows.acreate(slug="sibling", title="saved")

    async def write():
        failure, inserted = await asyncio.gather(
            rows.aupdate_or_create(slug="existing", defaults={"title": None}),
            insert(),
            return_exceptions=True,
        )
        assert isinstance(failure, IntegrityError)
        assert inserted.title == "saved"

    if parent:
        with transaction.atomic(using=alias):
            async_to_sync(write)()
    else:
        asyncio.run(stochelo.aatomic(using=alias)(write)())

    assert rows.get(slug="sibling").title == "saved"
    assert rows.get(slug="existing").title == "original"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
def test_async_upsert_releases_lock_before_callable_fallback(pg_aliases, method):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)

    async def count():
        return await asyncio.wait_for(rows.acount(), timeout=2)

    async def write():
        field = "defaults" if method == "aget_or_create" else "create_defaults"
        options = {field: {"title": lambda: str(async_to_sync(count)())}}
        return await getattr(rows, method)(slug="new", **options)

    with transaction.atomic(using=alias):
        rows.create(slug="before", title="before")
        obj, created = async_to_sync(write)()
        assert created
        assert obj.title == "1"
        assert rows.get(slug="new").title == "1"


@pytest.mark.parametrize("phase", ["entry", "upsert", "rollback"])
def test_cancelled_savepoint_control_preserves_parent(pg_aliases, phase):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    async def child():
        if phase == "upsert":
            await rows.aupdate_or_create(slug="child", defaults={"title": "child"})
            return
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="child", title="child")
            transaction.on_commit(lambda: events.append("child"), using=alias)
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            raise ValueError("undo child")

    async def scenario():
        async with stochelo.aatomic(using=alias):
            await rows.aget_or_create(slug="first", defaults={"title": "first"})
            transaction.on_commit(lambda: events.append("first"), using=alias)
            task = asyncio.create_task(child())
            if phase != "rollback":
                asyncio.get_running_loop().call_soon(task.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(ValueError, match="undo child"):
                    await task
            async with stochelo.aatomic(using=alias):
                await rows.acreate(slug="last", title="last")
                transaction.on_commit(lambda: events.append("last"), using=alias)

    asyncio.run(scenario())
    assert events == ["first", "last"]
    assert list(rows.order_by("slug").values_list("slug", flat=True)) == events


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_cancelled_recovery_after_savepoint_release_error(pg_aliases, monkeypatch, rollback_fails):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []
    execute = wire._await_tx_op

    async def child():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="child", title="child")
            transaction.on_commit(lambda: events.append("child"), using=alias)

    async def scenario():
        def control(tx, method, *args):
            if method == "release_savepoint_async":
                return execute(tx, method, "missing_release")
            if method == "rollback_to_savepoint_async":
                asyncio.get_running_loop().call_soon(task.cancel)
                if rollback_fails:
                    return execute(tx, method, "missing_rollback", True)
            return execute(tx, method, *args)

        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="first", title="first")
            transaction.on_commit(lambda: events.append("first"), using=alias)
            monkeypatch.setattr(wire, "_await_tx_op", control)
            task = asyncio.create_task(child())
            with pytest.raises(OperationalError, match="missing_release"):
                await task

    asyncio.run(scenario())
    assert events == ([] if rollback_fails else ["first"])
    assert list(rows.values_list("slug", flat=True)) == events


@pytest.mark.parametrize("debug", [False, True])
def test_aatomic_upsert_release_respects_nested_savepoints(pg_aliases, debug, monkeypatch):
    from stochelo import async_wire

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    controls = []
    original = async_wire._await_tx_op

    async def observe(tx, method, *args):
        if method in ("savepoint_async", "release_savepoint_async"):
            controls.append((method, args))
        return await original(tx, method, *args)

    monkeypatch.setattr(async_wire, "_await_tx_op", observe)

    async def write():
        connections[alias].force_debug_cursor = debug
        async with stochelo.aatomic(using=alias):
            await rows.aget_or_create(slug="key", defaults={"title": "initial"})
            await rows.aupdate_or_create(slug="key", defaults={"title": "outer"})
            first = controls[0][1][0]
            if debug:
                assert controls[1] == ("release_savepoint_async", (first,))
            else:
                assert len(controls) == 2
                assert controls[1][1][1] == first
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    await rows.aupdate_or_create(slug="key", defaults={"title": "inner"})
                    raise RuntimeError("undo")
            assert (await rows.aget(slug="key")).title == "outer"
            with pytest.raises(IntegrityError):
                await rows.aupdate_or_create(slug="key", defaults={"title": None})
            async with stochelo.aatomic(using=alias):
                await rows.aupdate_or_create(slug="key", defaults={"title": "committed"})
            await rows.aget_or_create(slug="other", defaults={"title": "other"})

    asyncio.run(write())
    assert list(rows.order_by("slug").values_list("title", flat=True)) == ["committed", "other"]


@pytest.mark.parametrize("instance", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        (models.BooleanField(primary_key=True), False),
        (models.FloatField(primary_key=True), 0.0),
        (models.DurationField(primary_key=True), datetime.timedelta(microseconds=-1)),
        (models.GenericIPAddressField(primary_key=True), "2001:db8::1"),
        (models.BinaryField(primary_key=True), b"key\x00"),
    ],
)
@isolate_apps("django.contrib.contenttypes")
def test_async_delete_scalar_keys(pg_aliases, field, value, instance):
    alias = pg_aliases["uni"]
    suffix = field.get_internal_type().lower()

    class Parent(models.Model):
        key = field.clone()

        class Meta:
            app_label = "contenttypes"
            db_table = f"stochelo_async_delete_parent_{suffix}"

    class Child(models.Model):
        owner = models.ForeignKey(Parent, null=True, related_name="owned", on_delete=models.CASCADE)
        link = models.ForeignKey(Parent, null=True, related_name="links", on_delete=models.SET_NULL)

        class Meta:
            app_label = "contenttypes"
            db_table = f"stochelo_async_delete_child_{suffix}"

    async def write():
        parents = Parent.objects.using(alias)
        children = Child.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            parent = await parents.acreate(pk=value)
            await children.acreate(owner=parent)
            kept = await children.acreate(link=parent)
            if instance:
                result = await parent.adelete(using=alias)
                assert parent.pk is None
            else:
                result = await parents.filter(pk=value).adelete()
            assert result == (2, {Parent._meta.label: 1, Child._meta.label: 1})
            assert not await parents.aexists()
            child = await children.aget()
            assert child == kept and child.link_id is None

    conn = connections[alias]
    with conn.schema_editor() as editor:
        editor.create_model(Parent)
        editor.create_model(Child)
    try:
        asyncio.run(write())
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(Child)
            editor.delete_model(Parent)


def test_aatomic_delete_checks_many_to_many_keys_before_writing(pg_aliases):
    alias = pg_aliases["uni"]

    async def write():
        async with stochelo.aatomic(using=alias):
            await AsyncTxCategory.objects.using(alias).acreate(slug="prior", title="before")
            with pytest.raises(ValueError):
                await AsyncTxAccount(pk="invalid").adelete(using=alias)
            missing = AsyncTxAccount(pk=321)
            assert await missing.adelete(using=alias) == (0, {})
            assert missing.pk is None

    asyncio.run(write())
    assert AsyncTxCategory.objects.using(alias).get(slug="prior").title == "before"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("option", ["prefetch", "only"])
def test_async_many_to_many_delete_validates_before_writes(pg_aliases, option):
    alias = pg_aliases["uni"]

    async def write():
        rows = AsyncTxAccount.objects.using(alias)
        account = await rows.acreate(code="keep", created_at=_base_dt())
        tag = await AsyncTxTag.objects.using(alias).acreate(code="keep", label="keep")
        await account.tags.aadd(tag)
        if option == "prefetch":
            with pytest.raises(AttributeError):
                await rows.prefetch_related("missing").adelete()
        else:
            with pytest.raises(FieldDoesNotExist):
                await rows.only("missing").adelete()
        assert await rows.filter(pk=account.pk).aexists()
        assert await account.tags.acount() == 1

    asyncio.run(write())


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("instance", [False, True])
def test_async_delete_batch_rolls_back_caught_exception(pg_aliases, backend, instance):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    account = accounts.create(code="keep", created_at=_base_dt())
    tag = AsyncTxTag.objects.using(alias).create(code="tag", label="keep")
    account.tags.add(tag)
    statements = []

    def stop_parent_delete(execute, sql, params, many, context):
        if sql.startswith("DELETE"):
            statements.append(sql)
            if len(statements) == 2:
                raise ValueError("stop parent delete")
        return execute(sql, params, many, context)

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.filter(pk=account.pk).aupdate(balance=1)
            async with stochelo.aatomic(using=alias):
                with connections[alias].execute_wrapper(stop_parent_delete):
                    with pytest.raises(ValueError, match="stop parent delete"):
                        if instance:
                            await account.adelete(using=alias)
                        else:
                            await accounts.filter(pk=account.pk).adelete()
            assert await account.tags.acount() == 1
            assert await accounts.acount() == 1

    asyncio.run(write())
    assert len(statements) == 2
    assert AsyncTxAccount.tags.through._meta.db_table in statements[0]
    assert account.pk is not None
    assert accounts.get().balance == 1
    assert list(account.tags.all()) == [tag]


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("operation", ["union", "intersection", "difference", "slice"])
@pytest.mark.parametrize("savepoint", [False, True])
def test_async_bulk_update_rejected_filter_rolls_back(pg_aliases, backend, operation, savepoint):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    if operation == "slice":
        stochelo.set_enabled(False)
        try:
            target = AsyncTxAccount.objects.using(alias)[:1]
        finally:
            stochelo.set_enabled(True)
        error = TypeError
    else:
        target = getattr(accounts, operation)(accounts.filter(balance=0))
        error = NotSupportedError
    commits = []

    async def write():
        async with stochelo.aatomic(using=alias):
            row = await accounts.acreate(code="outer", created_at=_base_dt())
            transaction.on_commit(lambda: commits.append("outer"), using=alias)
            async with stochelo.aatomic(using=alias) if savepoint else nullcontext():
                assert await target.abulk_update([], ["balance"]) == 0
                await accounts.acreate(code="inner", created_at=_base_dt())
                transaction.on_commit(lambda: commits.append("inner"), using=alias)
                row.balance = 5
                with pytest.raises(error) as rejected:
                    await target.abulk_update([row], ["balance"])
                with pytest.raises(TransactionManagementError) as blocked:
                    await accounts.acount()
                assert blocked.value.__cause__ is rejected.value
            if savepoint:
                assert await accounts.acount() == 1

    asyncio.run(write())
    expected = ["outer"] if savepoint else []
    assert commits == expected
    assert list(accounts.values_list("code", flat=True)) == expected


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("batch_size", [1, 2])
@pytest.mark.parametrize("scope", ["pool", "transaction", "savepoint"])
def test_async_bulk_update_rolls_back_caught_exception(pg_aliases, backend, batch_size, scope):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    rows = accounts.bulk_create([AsyncTxAccount(code=str(i), created_at=_base_dt()) for i in range(2)])
    for row in rows:
        row.balance = 7

    def fail_after_update(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE"):
            raise ValueError("after update")
        return result

    async def write():
        outer = stochelo.aatomic(using=alias) if scope != "pool" else nullcontext()
        async with outer:
            await accounts.aupdate(note="kept")
            async with stochelo.aatomic(using=alias) if scope == "savepoint" else nullcontext():
                with connections[alias].execute_wrapper(fail_after_update):
                    with pytest.raises(ValueError, match="after update"):
                        await accounts.abulk_update(rows, ["balance"], batch_size=batch_size)
                if scope != "pool":
                    with pytest.raises(TransactionManagementError):
                        await accounts.acount()
            if scope != "transaction":
                assert await accounts.filter(balance=0).acount() == 2

    asyncio.run(write())
    note = "" if scope == "transaction" else "kept"
    assert list(accounts.values_list("note", "balance")) == [(note, 0), (note, 0)]


@pytest.mark.parametrize("backend", ["stock", "uni", "pgbouncer"])
@pytest.mark.parametrize("instance", [False, True])
def test_async_delete_set_null(pg_aliases, backend, instance):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)
    remove = categories.create(slug="remove", title="old")
    keep = categories.create(slug="keep", title="current")
    accounts.create(code="move", created_at=_base_dt(), category=remove)
    accounts.create(code="keep", created_at=_base_dt(), category=keep)

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="new", created_at=_base_dt(), category=remove)
            if instance:
                result = await remove.adelete(using=alias)
                assert remove.pk is None
            else:
                result = await categories.filter(accounts__code__in=["move", "new"]).adelete()
            assert result == (1, {AsyncTxCategory._meta.label: 1})
            assert await accounts.filter(category_id=None).acount() == 2
            assert await categories.acount() == 1

    asyncio.run(write())
    assert list(accounts.values_list("category_id", flat=True)) == [None, keep.pk, None]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("instance", [False, True])
def test_async_delete_reuses_sync_transaction(pg_aliases, instance):
    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)
    parent = categories.create(slug="parent", title="before")
    keep = categories.create(slug="other", title="before")
    accounts.create(code="child", category=parent, created_at=_base_dt())
    accounts.create(code="kept", category=keep, created_at=_base_dt())

    async def remove():
        selected = categories.alias(label=F("title")).filter(label="pending")
        if instance:
            obj = await selected.aget()
            result = await obj.adelete(using=alias)
            assert obj.pk is None
        else:
            result = await selected.adelete()
        assert result == (1, {AsyncTxCategory._meta.label: 1})
        assert (await accounts.aget(code="child")).category_id is None
        assert (await accounts.aget(code="kept")).category_id == keep.pk

    with transaction.atomic(using=alias):
        categories.filter(pk=parent.pk).update(title="pending")
        asyncio.run(remove())
        assert not categories.filter(pk=parent.pk).exists()
        transaction.set_rollback(True, using=alias)
    assert categories.get(pk=parent.pk).title == "before"
    assert accounts.get(code="child").category_id == parent.pk
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


def test_async_delete_set_null_rollback(pg_aliases):
    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)
    parent = categories.create(slug="kept", title="before")
    accounts.create(code="child", created_at=_base_dt(), category=parent)

    def fail_delete(execute, sql, params, many, context):
        if sql.startswith("DELETE"):
            raise ValueError("blocked delete")
        return execute(sql, params, many, context)

    async def write():
        async with stochelo.aatomic(using=alias):
            await categories.aupdate(title="after")
            async with stochelo.aatomic(using=alias):
                with connections[alias].execute_wrapper(fail_delete):
                    with pytest.raises(ValueError, match="blocked delete"):
                        await categories.adelete()
                with pytest.raises(TransactionManagementError):
                    await accounts.acount()
            assert (await accounts.aget()).category_id == parent.pk

    asyncio.run(write())
    assert categories.get().title == "after"
    assert accounts.get().category_id == parent.pk


@pytest.mark.parametrize("backend", ["stock", "uni", "pgbouncer"])
@pytest.mark.parametrize("instance", [False, True])
def test_async_reverse_many_to_many_delete(pg_aliases, backend, instance):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    tags = AsyncTxTag.objects.using(alias)
    through = AsyncTxAccount.tags.through

    account = accounts.create(code="keep", created_at=_base_dt())
    tag = tags.create(code="remove", label="remove")
    other = tags.create(code="keep", label="keep")
    account.tags.add(tag, other)

    async def write():
        async with stochelo.aatomic(using=alias):
            if instance:
                result = await tag.adelete(using=alias)
                assert tag.pk is None
            else:
                result = await tags.filter(pk=tag.pk).adelete()
            assert result == (2, {through._meta.label: 1, AsyncTxTag._meta.label: 1})
            assert await account.tags.acount() == 1
            assert await accounts.acount() == 1

    asyncio.run(write())
    assert list(accounts.get().tags.values_list("code", flat=True)) == ["keep"]
    assert list(tags.values_list("code", flat=True)) == ["keep"]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
def test_async_reuses_prepared_integer_filter(pg_aliases, engine):
    calls = []

    class Balance(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    alias = pg_aliases[engine]
    rows = AsyncTxAccount.objects.using(alias)
    rows.create(code="a", balance=10, created_at=_base_dt())
    rows.create(code="b", balance=11, created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            selected = rows.filter(balance__in=[Balance(9)])
            assert await selected.acount() == 1
            assert (await selected.aget()).code == "a"
            assert await selected.aupdate(note="chosen") == 1
            assert await selected.aexists()

    asyncio.run(write())
    assert list(rows.order_by("code").values_list("note", flat=True)) == ["chosen", ""]
    assert calls == [9]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("value", [2**31, str(-(2**63) - 1)])
@pytest.mark.parametrize("field", ["quantity", "note"])
@isolate_apps()
def test_save_returning_out_of_range_pk(pg_aliases, monkeypatch, value, field):
    from django.core.exceptions import EmptyResultSet

    alias = pg_aliases["uni"]
    monkeypatch.setattr(connections[alias], "rollback_exc", None)

    class Line(models.Model):
        id = models.IntegerField(primary_key=True)
        quantity = models.IntegerField()
        doubled = models.GeneratedField(
            expression=F("quantity") * 2, output_field=models.IntegerField(), db_persist=True
        )
        note = models.CharField(max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_tx_returning_key"

    rows = Line.objects.using(alias)
    missing = Line(pk=value, quantity=3, note=F("note"))

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.aupdate(note="pending")
            with pytest.raises(EmptyResultSet) as rejected:
                await missing.asave(using=alias, update_fields=[field])
            with pytest.raises(TransactionManagementError) as blocked:
                await rows.acount()
            assert blocked.value.__cause__ is rejected.value

    with connections[alias].schema_editor() as editor:
        editor.create_model(Line)
    try:
        rows.create(pk=1, quantity=1, note="original")
        with transaction.atomic(using=alias):
            rows.update(note="pending")
            with pytest.raises(EmptyResultSet) as rejected:
                missing.save(using=alias, update_fields=[field])
            with pytest.raises(TransactionManagementError) as blocked:
                rows.count()
            assert blocked.value.__cause__ is rejected.value
        assert rows.get().note == "original"
        asyncio.run(write())
        assert rows.get().note == "original"
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Line)


def test_async_expression_save_prepares_integer_pk(pg_aliases):
    alias = pg_aliases["uni"]
    rows = AsyncTxAccount.objects.using(alias)
    row = rows.create(code="original", balance=4, created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            item = AsyncTxAccount(pk=Decimal(row.pk), balance=F("balance") + 1)
            await item.asave(using=alias, update_fields=["balance"])
            assert item.balance == 5
            async with stochelo.aatomic(using=alias):
                await rows.aupdate(balance=12)
                item.pk = "invalid"
                item.balance = F("balance") + 1
                with pytest.raises(ValueError) as rejected:
                    await item.asave(using=alias, update_fields=["balance"])
                with pytest.raises(TransactionManagementError) as blocked:
                    await rows.acount()
                assert blocked.value.__cause__ is rejected.value
            assert (await rows.aget()).balance == 5

    asyncio.run(write())
    assert rows.get().balance == 5
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
def test_async_save_prepares_only_written_values(pg_aliases, engine):
    calls = []

    class Code(int):
        def __str__(self):
            calls.append(self)
            return str(int(self) + len(calls))

    alias = pg_aliases[engine]
    rows = AsyncTxAccount.objects.using(alias)
    row = rows.create(code="before", balance=5, created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            row.code = Code(42)
            row.balance = F("balance") + 1
            await row.asave(using=alias, update_fields=["code", "balance"])
            _, created = await rows.aupdate_or_create(
                code="new", defaults={"note": Code(11)}, create_defaults={"created_at": _base_dt()}
            )
            assert created
            _, created = await rows.aupdate_or_create(code="new", defaults={"note": Code(12)})
            assert not created

    asyncio.run(write())
    assert calls == [42, 12]
    assert list(rows.order_by("pk").values_list("code", "balance", "note")) == [
        ("43", 6, ""),
        ("new", 0, "14"),
    ]


@pytest.mark.parametrize("engine", ["stock", "uni"])
def test_async_create_with_decimal_subclass(pg_aliases, engine):
    class Amount(Decimal):
        def is_finite(self):
            raise AssertionError("DecimalField should validate the converted decimal")

    alias = pg_aliases[engine]
    rows = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            row = await rows.acreate(code="a", amount=Amount("7.50"), created_at=_base_dt())
            assert type(row.amount) is Amount
            assert (await rows.aget(pk=row.pk)).amount == Decimal("7.50")
            row.amount = Amount("8.25")
            await row.asave(using=alias, update_fields=["amount"])
            assert (await rows.aget(pk=row.pk)).amount == Decimal("8.25")
            row.amount = Amount("3.75")
            assert await rows.abulk_update([row], ["amount"]) == 1

    asyncio.run(write())
    assert rows.get().amount == Decimal("3.75")


@pytest.mark.parametrize("engine", ["stock", "uni"])
def test_async_typed_literals_follow_the_selected_projection(pg_aliases, engine):
    alias = pg_aliases[engine]

    async def read():
        async with stochelo.aatomic(using=alias):
            rows = AsyncTxAccount.objects.using(alias)
            await rows.acreate(code="pending", created_at=_base_dt())
            invalid = models.Value("invalid", output_field=models.IntegerField())
            selected = rows.annotate(n=invalid)
            assert await selected.values_list("code", flat=True).aget() == "pending"
            assert await selected.acount() == 1
            with pytest.raises(ValueError):
                await selected.values_list("n", flat=True).aget()
            with pytest.raises(ValueError):
                await stochelo.alist(rows.none().values(n=invalid))
            assert await rows.aexists()

    asyncio.run(read())
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("engine", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_async_decimal_writes_use_integer_subclass_value(pg_aliases, monkeypatch, engine, server_binding):
    class Price(int):
        def __int__(self):
            return 222

    alias = pg_aliases[engine]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            row = await rows.acreate(code="a", amount=Price(5), created_at=_base_dt())
            assert (await rows.aget(pk=row.pk)).amount == Decimal("5.00")
            row.amount = Price(-7)
            await row.asave(using=alias, update_fields=["amount"])
            await rows.abulk_create([AsyncTxAccount(code="b", amount=Price(8), created_at=_base_dt())])

    asyncio.run(write())
    assert list(rows.order_by("code").values_list("amount", flat=True)) == [Decimal("-7.00"), Decimal("8.00")]


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_decimal_array_lookups_preserve_scale(pg_aliases, monkeypatch, backend, server_binding):
    from django.contrib.postgres.fields import ArrayField

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Price(models.Model):
        amounts = ArrayField(models.DecimalField(max_digits=7, decimal_places=2, null=True))

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_prices"

    async def write():
        prices = Price.objects.using(alias)
        values = [Decimal("46.555"), None, Decimal("-1.675")]
        async with stochelo.aatomic(using=alias):
            await prices.acreate(amounts=values)
            other = await prices.acreate(amounts=[Decimal("46.55")])
            selected = prices.filter(amounts=values)
            assert (await selected.aget()).amounts == [Decimal("46.56"), None, Decimal("-1.68")]
            assert await prices.filter(amounts__contains=[Decimal("46.555")]).acount() == 1
            assert await prices.filter(amounts__overlap=[Decimal("-1.675")]).acount() == 1
            assert (await selected.adelete())[0] == 1
            assert (await prices.aget()).pk == other.pk

    with connections[alias].schema_editor() as editor:
        editor.create_model(Price)
    try:
        asyncio.run(write())
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Price)


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("value", [2**32 - 5, str(-(2**63) - 1)])
@pytest.mark.parametrize("cascade", ["direct", "leaf", "nested"])
@isolate_apps("django.contrib.contenttypes")
def test_instance_delete_integer_binding(pg_aliases, monkeypatch, server_binding, value, cascade):
    alias = pg_aliases["uni"]
    monkeypatch.setattr(connections[alias], "rollback_exc", None)
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Entry(models.Model):
        id = models.IntegerField(primary_key=True)
        label = models.CharField(max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_tx_manual_key"

    tables = [Entry]
    if cascade != "direct":
        class Child(models.Model):
            entry = models.ForeignKey(Entry, on_delete=models.CASCADE)

            class Meta:
                app_label = "contenttypes"
                db_table = "stochelo_tx_manual_child"

        tables.append(Child)
    if cascade == "nested":
        class Detail(models.Model):
            child = models.ForeignKey(Child, on_delete=models.CASCADE)

            class Meta:
                app_label = "contenttypes"
                db_table = "stochelo_tx_manual_detail"

        tables.append(Detail)

    rolls_back = server_binding and cascade != "nested"
    rows = Entry.objects.using(alias)
    if server_binding:
        error = type(integer_binding_error(pg_aliases["stock"], Entry._meta.pk, value))

    def expect_delete():
        return pytest.raises(error) if server_binding else nullcontext()

    def expect_query():
        return pytest.raises(TransactionManagementError) if rolls_back else nullcontext()

    async def delete():
        entry = Entry(pk=value)
        async with stochelo.aatomic(using=alias):
            await rows.aupdate(label="pending")
            with expect_delete() as rejected:
                assert (await entry.adelete(using=alias))[0] == 0
            with expect_query() as blocked:
                assert await rows.acount() == 1
            if server_binding and cascade == "direct":
                assert blocked.value.__cause__ is rejected.value
        assert entry.pk == (value if server_binding else None)

    with connections[alias].schema_editor() as editor:
        for table in tables:
            editor.create_model(table)
    try:
        rows.create(id=-5, label="original")
        entry = Entry(pk=value)
        with transaction.atomic(using=alias):
            rows.update(label="pending")
            with expect_delete() as rejected:
                assert entry.delete(using=alias)[0] == 0
            with expect_query() as blocked:
                assert rows.count() == 1
            if server_binding and cascade == "direct":
                assert blocked.value.__cause__ is rejected.value
        assert entry.pk == (value if server_binding else None)
        assert rows.get(pk=-5).label == ("original" if rolls_back else "pending")
        rows.update(label="original")
        asyncio.run(delete())
        assert rows.get(pk=-5).label == ("original" if rolls_back else "pending")
    finally:
        with connections[alias].schema_editor() as editor:
            for table in reversed(tables):
                editor.delete_model(table)


def test_async_delete_allows_plain_distinct(pg_aliases):
    alias = pg_aliases["uni"]

    async def write():
        rows = AsyncTxAccount.objects.using(alias)
        account = await rows.acreate(code="one", created_at=_base_dt())
        await rows.acreate(code="keep", created_at=_base_dt())
        tags = AsyncTxTag.objects.using(alias)
        await account.tags.aadd(
            await tags.acreate(code="a", label="match"),
            await tags.acreate(code="b", label="match"),
        )
        async with stochelo.aatomic(using=alias):
            with pytest.raises(TypeError):
                await rows.distinct("code").adelete()
            empty = rows.filter(code="missing").prefetch_related("invalid")
            assert await empty.adelete() == (0, {})
            matched = rows.filter(tags__label="match").distinct().prefetch_related("tags")
            deleted, counts = await matched.adelete()
            assert deleted == 3
            assert counts[AsyncTxAccount._meta.label] == 1
        assert await rows.acount() == 1
        assert (await rows.aget()).code == "keep"
        assert await tags.acount() == 2

    asyncio.run(write())


@pytest.mark.parametrize(
    "sql, value",
    [
        ("%s::boolean::text", "\u00a0true\u00a0"),
        ("%s::oid::text", "\u00a01\u00a0"),
        ("%s::inet::text", "192.0.2.1 "),
        ("%s::cidr::text", "192.0.2.1 "),
    ],
)
def test_aatomic_preserves_string_cast_errors(pg_aliases, sql, value):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases["uni"]
    rows = AsyncTxAccount.objects.using(alias)
    rows.create(code="a", note="old", created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.aupdate(note=RawSQL(sql, [value], output_field=models.TextField()))

    with pytest.raises(DataError) as raised:
        asyncio.run(write())
    assert raised.value.__cause__.sqlstate == "22P02"
    assert rows.get().note == "old"


@isolate_apps()
def test_callable_default_error_precedes_write(pg_aliases):
    alias = pg_aliases["uni"]
    calls = []

    def default_name():
        calls.append("called")
        raise ValueError("missing name")

    class Entry(models.Model):
        name = models.CharField(max_length=32, default=default_name)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_tx_default_prep"

    rows = Entry.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(ValueError, match="missing name"):
                await rows.acreate()
            await accounts.acreate(code="async", created_at=_base_dt())

    with transaction.atomic(using=alias):
        with pytest.raises(ValueError, match="missing name"):
            rows.create()
        accounts.create(code="sync", created_at=_base_dt())
    asyncio.run(write())
    assert calls == ["called", "called"]
    assert set(accounts.values_list("code", flat=True)) == {"sync", "async"}


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("operation", ["save", "insert", "create", "update", "bulk_update"])
@isolate_apps()
def test_address_preparation_error_rolls_back_write(pg_aliases, monkeypatch, backend, operation):
    alias = pg_aliases[backend]
    monkeypatch.setattr(connections[alias], "rollback_exc", None)

    class Route(models.Model):
        name = models.CharField(max_length=32)
        address = models.GenericIPAddressField()

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_tx_address_prep"

    rows = Route.objects.using(alias)
    data = {"name": "new", "address": "invalid"}

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.aupdate(name="pending")
            with pytest.raises(ValueError) as rejected:
                if operation == "save":
                    await Route(pk=1, **data).asave(using=alias, update_fields=["address"])
                elif operation == "insert":
                    await Route(**data).asave(using=alias, force_insert=True)
                elif operation == "create":
                    await rows.acreate(**data)
                elif operation == "bulk_update":
                    await rows.abulk_update([Route(pk=1, **data)], ["address"])
                else:
                    await rows.aupdate(address="invalid")
            with pytest.raises(TransactionManagementError) as blocked:
                await rows.acount()
            assert blocked.value.__cause__ is rejected.value

    with connections[alias].schema_editor() as editor:
        editor.create_model(Route)
    try:
        rows.create(pk=1, name="original", address="192.0.2.1")
        with transaction.atomic(using=alias):
            rows.update(name="pending")
            with pytest.raises(ValueError) as rejected:
                if operation == "save":
                    Route(pk=1, **data).save(using=alias, update_fields=["address"])
                elif operation == "insert":
                    Route(**data).save(using=alias, force_insert=True)
                elif operation == "create":
                    rows.create(**data)
                elif operation == "bulk_update":
                    rows.bulk_update([Route(pk=1, **data)], ["address"])
                else:
                    rows.update(address="invalid")
            with pytest.raises(TransactionManagementError) as blocked:
                rows.count()
            assert blocked.value.__cause__ is rejected.value
        assert rows.get().name == "original"
        asyncio.run(write())
        assert rows.get().name == "original"
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Route)


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("operation", ["save", "insert", "create", "update", "empty"])
@pytest.mark.parametrize("field", ["balance", "amount", "created_at"])
def test_invalid_async_write_value(pg_aliases, backend, operation, field):
    from django.core.exceptions import ValidationError

    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    error = ValueError if field == "balance" else ValidationError
    value = "2026-02-30" if field == "created_at" else "invalid"
    data = {"code": "invalid", "created_at": _base_dt(), field: value}

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="outer", created_at=_base_dt())
            async with stochelo.aatomic(using=alias):
                row = await accounts.acreate(code="inner", created_at=_base_dt())
                with pytest.raises(error):
                    if operation == "save":
                        setattr(row, field, value)
                        await row.asave(using=alias, update_fields=[field])
                    elif operation == "insert":
                        await AsyncTxAccount(**data).asave(using=alias, force_insert=True)
                    elif operation == "create":
                        await accounts.acreate(**data)
                    else:
                        target = accounts.none() if operation == "empty" else accounts.filter(pk=row.pk)
                        await target.aupdate(**{field: value})
                with pytest.raises(TransactionManagementError):
                    await accounts.acount()
            assert (await accounts.aget()).code == "outer"

    asyncio.run(write())
    assert accounts.get().code == "outer"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


def test_invalid_async_create_uses_field_order(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def create():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(ValueError, match="balance"):
                await accounts.acreate(created_at="invalid", amount="invalid", balance="invalid")
            with pytest.raises(TransactionManagementError):
                await accounts.acount()

    asyncio.run(create())


def test_invalid_async_primary_key(pg_aliases):
    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)

    async def save():
        async with stochelo.aatomic(using=alias):
            await categories.acreate(slug="before", title="discard")
            with pytest.raises(ValueError, match="expected a number"):
                await AsyncTxCategory(pk="bad").asave(using=alias)
            with pytest.raises(TransactionManagementError):
                await categories.acount()

    asyncio.run(save())
    assert not categories.exists()


def test_converted_async_write_value(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            row = await accounts.acreate(code=True, balance=4.9, created_at=_base_dt())
            assert row.code is True
            assert row.balance == 4.9
            saved = await accounts.aget(pk=row.pk)
            assert (saved.code, saved.balance) == ("True", 4)
            assert await accounts.aupdate(balance=Decimal("-2.5")) == 1
            assert (await accounts.aget()).balance == -2
            row.balance = b"92"
            await row.asave(using=alias, update_fields=["balance"])
            assert row.balance == b"92"

    asyncio.run(write())
    assert accounts.get().balance == 92
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_aatomic_updates_with_projected_aggregate(pg_aliases, monkeypatch, backend, server_binding):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    accounts = AsyncTxAccount.objects.using(alias)
    commits = []

    async def write():
        async with stochelo.aatomic(using=alias):
            one = await accounts.acreate(code="one", balance=1, created_at=_base_dt())
            two = await accounts.acreate(code="two", balance=2, created_at=_base_dt())
            transaction.on_commit(lambda: commits.append("saved"), using=alias)
            selected = accounts.filter(code="one").values_list(Count("id"), flat=True)
            assert await selected.aupdate(balance=F("balance") + 1) == 1
            assert (await accounts.aget(code="one")).balance == 2
            one.balance = two.balance = 9
            assert await selected.abulk_update([one, two], ["balance"]) == 1
            with pytest.raises(TypeError, match="Cannot call delete"):
                await selected.adelete()
            with pytest.raises(TypeError, match="slice"):
                await selected[:1].aupdate(balance=0)

    asyncio.run(write())
    assert commits == ["saved"]
    assert list(accounts.values_list("balance", flat=True)) == [9, 2]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_aatomic_compiled_updates(pg_aliases, monkeypatch, backend, server_binding):
    from django.core.exceptions import FieldError
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            owner = await categories.acreate(slug="a", title="before")
            await categories.acreate(slug="b", title="untouched")
            await accounts.acreate(code="one", category=owner, created_at=_base_dt())
            grouped = categories.annotate(total=Count("accounts"))
            selected = grouped.filter(total__gt=0)
            assert (await stochelo.alist(selected))[0].title == "before"
            expression = RawSQL("pg_typeof(%s)::text", [[True, False, None]])
            assert await selected.aupdate(title=expression) == 1
            assert (await stochelo.alist(selected))[0].title == "boolean[]"
            with pytest.raises(FieldError):
                await categories.aupdate(title=F("unknown"))
            with pytest.raises(FieldError):
                await grouped.order_by("-total").aupdate()
            assert await categories.filter(accounts__code="one").distinct().aupdate(title="after") == 1
            async with stochelo.aatomic(using=alias):
                with pytest.raises(FieldError):
                    await categories.aupdate(title=Sum("id"))
                with pytest.raises(TransactionManagementError) as blocked:
                    await categories.acount()
                assert isinstance(blocked.value.__cause__, FieldError)
            assert await categories.acount() == 2

    asyncio.run(write())
    assert list(categories.values_list("title", flat=True)) == ["after", "untouched"]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_array_field_write_preparation(pg_aliases, monkeypatch, backend, server_binding):
    from uuid import UUID

    from django.contrib.postgres.fields import ArrayField

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Measurement(models.Model):
        flags = ArrayField(models.BooleanField(null=True))
        counts = ArrayField(models.IntegerField())
        samples = ArrayField(ArrayField(models.FloatField()))
        keys = ArrayField(models.UUIDField())

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_measurement"

    async def write():
        rows = Measurement.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            row = await rows.acreate(
                flags=["False", 1, None],
                counts=[Decimal("2.25"), -1.8],
                samples=[["1.5", "2.25"]],
                keys=[1, 2],
            )
            assert row.flags == ["False", 1, None]
            saved = await rows.aget()
            assert saved.flags == [False, True, None]
            assert saved.counts == [2, -1]
            assert saved.samples == [[1.5, 2.25]]
            assert saved.keys == [UUID(int=1), UUID(int=2)]
            row.flags = ["t", "0"]
            assert await rows.abulk_update([row], ["flags"]) == 1
            assert (await rows.aget()).flags == [True, False]
            with pytest.raises(ValueError):
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(flags=[], counts=["invalid"], samples=[], keys=[])
            for counts, samples in (([2**75], []), ([], [[1.0], [2.0, 3.0]])):
                with pytest.raises(DataError):
                    async with stochelo.aatomic(using=alias):
                        await rows.acreate(flags=[], counts=counts, samples=samples, keys=[])
            assert await rows.acount() == 1

    with connections[alias].schema_editor() as editor:
        editor.create_model(Measurement)
    try:
        asyncio.run(write())
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Measurement)


def test_distinct_update_validation(pg_aliases):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    rows.create(slug="a", title="before")
    distinct = rows.distinct("slug")

    async def write():
        async with stochelo.aatomic(using=alias):
            if django.VERSION >= (6, 1):
                with pytest.raises(TypeError, match="distinct"):
                    await distinct.aupdate(pk=42)
            else:
                assert await distinct.aupdate(title="after") == 1

    if django.VERSION >= (6, 1):
        with pytest.raises(TypeError, match="distinct"):
            distinct.update(pk=42)
    asyncio.run(write())
    assert rows.get().title == ("before" if django.VERSION >= (6, 1) else "after")


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("key", ["category", "category_id"])
def test_async_update_foreign_key_values(pg_aliases, backend, key):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            first = await categories.acreate(slug="a", title="A")
            second = await categories.acreate(slug="b", title="B")
            await accounts.acreate(code="row", created_at=_base_dt())
            for value, expected in ((first.pk, first.pk), ("", None), (second, second.pk)):
                assert await accounts.aupdate(**{key: value}) == 1
                assert (await accounts.aget()).category_id == expected
            async with stochelo.aatomic(using=alias):
                with pytest.raises(ValueError, match="Unsaved model instance"):
                    await accounts.aupdate(**{key: AsyncTxCategory()})
                with pytest.raises(TransactionManagementError):
                    await accounts.acount()
            assert (await accounts.aget()).category_id == second.pk

    asyncio.run(write())
    assert accounts.get().category.slug == "b"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["stock", "uni", "pgbouncer"])
@pytest.mark.parametrize("value, error", [(object(), TypeError), (F("missing"), FieldError)])
def test_async_bulk_update_compiler_errors(pg_aliases, backend, value, error):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)

    class Balance:
        def __int__(self):
            return 12

    async def update():
        async with stochelo.aatomic(using=alias):
            row = await accounts.acreate(code="outer", created_at=_base_dt())
            row.balance = Balance()
            assert await accounts.abulk_update([row], ["balance"]) == 1
            async with stochelo.aatomic(using=alias):
                await accounts.aupdate(note="discard")
                row.balance = value
                with pytest.raises(error) as rejected:
                    await accounts.abulk_update([row], ["balance"])
                with pytest.raises(TransactionManagementError) as blocked:
                    await accounts.acount()
                assert blocked.value.__cause__ is rejected.value
            saved = await accounts.aget()
            assert (saved.balance, saved.note) == (12, "")

    asyncio.run(update())
    assert accounts.get().balance == 12


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("batch_size", [1, 2])
@pytest.mark.parametrize("field", ["id", "balance", "amount"])
@pytest.mark.parametrize("expression", [False, True])
def test_invalid_bulk_update_value(pg_aliases, backend, batch_size, field, expression):
    from django.core.exceptions import ValidationError

    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    error = ValidationError if field == "amount" else ValueError

    async def update():
        async with stochelo.aatomic(using=alias):
            first = await accounts.acreate(code="a", created_at=_base_dt())
            second = await accounts.acreate(code="b", created_at=_base_dt())
            first.balance = F("balance") + 42 if expression else 42
            setattr(second, field, "invalid")
            async with stochelo.aatomic(using=alias):
                await accounts.aupdate(note="discard")
                with pytest.raises(error):
                    await accounts.abulk_update(
                        [first, second], ["balance", "amount"], batch_size=batch_size
                    )
                with pytest.raises(TransactionManagementError):
                    await accounts.acount()
            saved = await accounts.aget(pk=first.pk)
            assert (saved.balance, saved.note) == (0, "")
            first.balance = Decimal("-2.75")
            second = await accounts.aget(code="b")
            second.balance = F("balance") + 2 if expression else 2
            assert await accounts.abulk_update([first, second], ["balance"]) == 2
            assert first.balance == Decimal("-2.75")

    asyncio.run(update())
    assert accounts.get(code="a").balance == -2
    assert accounts.get(code="b").balance == 2
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_json_array_fields(pg_aliases, monkeypatch, backend, server_binding):
    from django.contrib.postgres.fields import ArrayField

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Report(models.Model):
        items = ArrayField(models.JSONField(null=True))
        grid = ArrayField(ArrayField(models.JSONField(null=True)))

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_json_array"

    rows = Report.objects.using(alias)
    values = [{"qty": 3}, ["red", None, False], "null", None]
    grid = [[{"qty": 5}, None], [True, 0]]

    async def write():
        async with stochelo.aatomic(using=alias):
            row = await rows.acreate(items=values, grid=grid)
            saved = await rows.aget(items__0__qty=3)
            assert saved.pk == row.pk
            assert saved.items == values
            assert saved.grid == grid
            assert await rows.aupdate(items=[None]) == 1
            sql_null = django.VERSION >= (6, 1)
            assert await rows.filter(items__0__isnull=True).aexists() is sql_null
            assert (await rows.filter(items=[None]).adelete())[0] == (0 if sql_null else 1)
            assert await rows.acount() == int(sql_null)

    with connections[alias].schema_editor() as editor:
        editor.create_model(Report)
    try:
        asyncio.run(write())
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Report)


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("custom_encoder", [False, True])
@isolate_apps()
def test_json_encoding_errors_respect_write_boundaries(pg_aliases, backend, custom_encoder):
    import json

    alias = pg_aliases[backend]
    calls = []
    commits = []

    class Encoder(json.JSONEncoder):
        def default(self, obj):
            calls.append(obj)
            return super().default(obj)

    class Item(models.Model):
        code = models.CharField(max_length=32, unique=True)
        payload = models.JSONField(null=True, encoder=Encoder if custom_encoder else None)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_json_errors"

    rows = Item.objects.using(alias)
    invalid = object()
    payload = {"value": invalid}

    async def write():
        async with stochelo.aatomic(using=alias):
            item = await rows.acreate(code="outer")
            transaction.on_commit(lambda: commits.append("outer"), using=alias)
            item.payload = payload
            assert await rows.none().aupdate(payload=payload) == 0
            assert await rows.none().abulk_update([item], ["payload"]) == 0
            with pytest.raises(TypeError, match="not JSON serializable"):
                await rows.abulk_create([Item(code="single", payload=payload)])
            assert await rows.acount() == 1
            for operation in ("create", "save", "update", "bulk_create", "bulk_update"):
                calls.clear()
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(code="pending")
                    transaction.on_commit(lambda: commits.append("pending"), using=alias)
                    with pytest.raises(TypeError, match="not JSON serializable"):
                        if operation == "create":
                            await rows.acreate(code="new", payload=payload)
                        elif operation == "save":
                            await item.asave(using=alias, update_fields=["payload"])
                        elif operation == "update":
                            await rows.aupdate(payload=payload)
                        elif operation == "bulk_create":
                            await rows.abulk_create(
                                [Item(code="first"), Item(code="last", payload=payload)], batch_size=1
                            )
                        else:
                            await rows.abulk_update([item], ["payload"])
                    with pytest.raises(TransactionManagementError):
                        await rows.acount()
                assert calls == ([invalid] if custom_encoder else [])
                assert await rows.acount() == 1

            calls.clear()
            async with stochelo.aatomic(using=alias):
                with pytest.raises(IntegrityError):
                    await rows.abulk_create(
                        [Item(code="outer"), Item(code="last", payload=payload)], batch_size=1
                    )
            assert calls == []

    with connections[alias].schema_editor() as editor:
        editor.create_model(Item)
    try:
        asyncio.run(write())
        assert list(rows.values_list("code", "payload")) == [("outer", None)]
        assert commits == ["outer"]
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Item)


@pytest.mark.parametrize("backend", ["stock", "uni"])
@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_json_bulk_update_order(pg_aliases, monkeypatch, backend, server_binding):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Item(models.Model):
        code = models.CharField(max_length=32, unique=True)
        qty = models.IntegerField()
        payload = models.JSONField(null=True)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_bulk_update_json"

    rows = Item.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            first = await rows.acreate(code="first", qty=1)
            second = await rows.acreate(code="second", qty=2)
            first.qty = models.F("qty") + 1
            first.payload = {"changed": True}
            assert await rows.abulk_update([first, second], ["qty", "payload"]) == 2
            second.payload = {"bad": object()}
            for conflict in (True, False):
                first.code = "second" if conflict else "first"
                first.qty = 5 if conflict else models.F("qty") + 1
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(code="pending", qty=0)
                    with pytest.raises(IntegrityError if conflict else TypeError):
                        await rows.abulk_update([first, second], ["code", "qty", "payload"], batch_size=1)
                    with pytest.raises(TransactionManagementError):
                        await rows.acount()
                assert await rows.acount() == 2

    with connections[alias].schema_editor() as editor:
        editor.create_model(Item)
    try:
        asyncio.run(write())
        assert list(rows.order_by("code").values_list("qty", "payload")) == [
            (2, {"changed": True}),
            (2, None),
        ]
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Item)


@pytest.mark.parametrize("backend", ["stock", "uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_time_parameters_use_transaction_cursor(pg_aliases, monkeypatch, backend, server_binding):
    from zoneinfo import ZoneInfo

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Shift(models.Model):
        starts = models.TimeField()

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_time_parameters"

    shifts = Shift.objects.using(alias)
    wall = datetime.time(12, 30, 45, 123456)
    fixed = wall.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    unknown = wall.replace(tzinfo=ZoneInfo("America/Toronto"))

    with closing(connections[pg_aliases["stock"]].copy()) as reference:
        reference.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
        with reference.cursor() as cursor:
            try:
                cursor.execute("SELECT unnest(%s::time[])", [[wall, fixed]])
                mixed = [row[0] for row in cursor.fetchall()]
            except DataError:
                mixed = []
            try:
                cursor.execute("SELECT %s::time", [unknown])
                expected_time = cursor.fetchone()[0]
                error = None
            except (DataError, AssertionError, TypeError) as exc:
                expected_time = wall.replace(hour=9)
                error = exc

    async def write():
        async with stochelo.aatomic(using=alias):
            first = await shifts.acreate(starts=fixed)
            assert (await shifts.aget(pk=first.pk)).starts == wall
            assert await shifts.filter(starts__lt=fixed.replace(hour=20)).aexists()
            await shifts.abulk_create([Shift(starts=fixed), Shift(starts=fixed)])
            with nullcontext() if mixed else pytest.raises(DataError):
                await shifts.abulk_create([Shift(starts=wall), Shift(starts=fixed)])
            assert await shifts.acount() == 3 + len(mixed)
            changed, created = await shifts.aupdate_or_create(
                pk=first.pk, defaults={"starts": fixed.replace(hour=9)}
            )
            assert not created and changed.pk == first.pk
            if error is None:
                assert await shifts.filter(pk=first.pk).aupdate(starts=unknown) == 1
            else:
                async with stochelo.aatomic(using=alias):
                    await shifts.acreate(starts=wall)
                    with pytest.raises(type(error)) as failure:
                        await shifts.filter(pk=first.pk).aupdate(starts=unknown)
                    assert str(failure.value) == str(error)
                    with pytest.raises(TransactionManagementError):
                        await shifts.acount()
            assert await shifts.acount() == 3 + len(mixed)

    with connections[alias].schema_editor() as editor:
        editor.create_model(Shift)
    try:
        asyncio.run(write())
        assert list(shifts.order_by("pk").values_list("starts", flat=True)) == [
            expected_time, wall, wall, *mixed,
        ]
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Shift)


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [False, True])
def test_async_bulk_create_expressions(pg_aliases, monkeypatch, backend, server_binding):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    rows = AsyncTxCategory.objects.using(alias)

    class InvalidExpression(models.Func):
        def as_sql(self, compiler, connection):
            raise RuntimeError("invalid expression")

    async def write():
        async with stochelo.aatomic(using=alias):
            old = await rows.acreate(slug="a", title="old")
            expression = RawSQL("pg_typeof(%s)::text", [[True, False, None]])
            changed = AsyncTxCategory(slug="a", title=expression)
            added = AsyncTxCategory(pk=90, slug="b", title=models.Value("added"))
            result = await rows.abulk_create(
                [changed, added], update_conflicts=True, update_fields=["title"], unique_fields=["slug"]
            )
            assert result == [changed, added]
            assert changed.title is expression and changed.pk == old.pk
            assert all(not obj._state.adding and obj._state.db == alias for obj in result)
            assert (await rows.aget(slug="a")).title == "boolean[]"
            assert (await rows.aget(pk=90)).title == "added"

            invalid = AsyncTxCategory(slug="bad", title=F("slug"))
            with pytest.raises(ValueError):
                await rows.abulk_create([invalid])
            assert await rows.acount() == 2
            async with stochelo.aatomic(using=alias):
                first = AsyncTxCategory(slug="c", title=models.Value("temporary"))
                invalid.title = InvalidExpression()
                with pytest.raises(RuntimeError, match="invalid expression"):
                    await rows.abulk_create([first, invalid], batch_size=1)
                with pytest.raises(TransactionManagementError):
                    await rows.acount()
            assert first.pk is None and first._state.adding
            assert await rows.acount() == 2

    asyncio.run(write())
    assert list(rows.values_list("title", flat=True)) == ["boolean[]", "added"]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("shape", ["single", "split", "mixed", "conflict"])
@isolate_apps()
def test_bulk_create_address_preparation_order(pg_aliases, monkeypatch, server_binding, shape):
    alias = pg_aliases["uni"]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Endpoint(models.Model):
        name = models.CharField(max_length=32, unique=True)
        address = models.GenericIPAddressField()

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_bulk_address_order"

    rows = Endpoint.objects.using(alias)
    batch_size = 2 if shape in ("split", "conflict") else None
    error = IntegrityError if shape == "conflict" else ValueError

    def objects():
        first = Endpoint(name="taken" if shape == "conflict" else "one", address="::1")
        if shape == "mixed":
            first.pk = 90
        return [
            first,
            Endpoint(name="two", address="::1"),
            Endpoint(name="three", address="::1"),
            Endpoint(name="bad", address="invalid"),
        ]

    def assert_state(batch):
        assert batch[0]._state.adding is (shape != "mixed")
        assert batch[0]._state.db == (alias if shape == "mixed" else None)
        assert all(obj._state.adding and obj.pk is None for obj in batch[1:])

    async def write():
        batch = objects()
        async with stochelo.aatomic(using=alias):
            await rows.aupdate(address="::2")
            with pytest.raises(error):
                await rows.abulk_create(batch, batch_size=batch_size)
            if shape == "single":
                assert await rows.acount() == 1
            else:
                with pytest.raises(TransactionManagementError):
                    await rows.acount()
        assert_state(batch)

    with connections[alias].schema_editor() as editor:
        editor.create_model(Endpoint)
    try:
        rows.create(name="taken", address="::1")
        batch = objects()
        with transaction.atomic(using=alias):
            rows.update(address="::2")
            with pytest.raises(error):
                rows.bulk_create(batch, batch_size=batch_size)
            assert transaction.get_rollback(using=alias) is (shape != "single")
        assert_state(batch)
        assert rows.get().address == ("::2" if shape == "single" else "::1")
        rows.update(address="::1")
        asyncio.run(write())
        assert rows.get().address == ("::2" if shape == "single" else "::1")
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Endpoint)


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("shape", ["one", "single_batch", "multiple", "mixed", "conflict"])
def test_async_bulk_create_conversion_error(pg_aliases, backend, shape):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)

    async def insert():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="existing", created_at=_base_dt())
            first = AsyncTxAccount(code="existing" if shape == "conflict" else "a", created_at=_base_dt())
            if shape in ("mixed", "conflict"):
                first.pk = 90
            second = AsyncTxAccount(code="b", balance="bad", created_at=_base_dt())
            objects = [second] if shape == "one" else [first, second]
            batch_size = 1 if shape == "multiple" else None
            atomic = shape in ("mixed", "conflict", "multiple")
            async with stochelo.aatomic(using=alias):
                await accounts.aupdate(note="pending")
                with pytest.raises(IntegrityError if shape == "conflict" else ValueError):
                    await accounts.abulk_create(objects, batch_size=batch_size)
                if atomic:
                    with pytest.raises(TransactionManagementError) as blocked:
                        await accounts.acount()
                    assert blocked.value.__cause__ is None
                else:
                    assert await accounts.acount() == 1
            assert (await accounts.aget()).note == ("" if atomic else "pending")
            assert first._state.adding == (shape != "mixed")
            assert first._state.db == (alias if shape == "mixed" else None)
            assert second._state.adding and second.pk is None

            second.balance = Decimal("9.5")
            await accounts.abulk_create([second])
            assert second.balance == Decimal("9.5")
            assert (await accounts.aget(pk=second.pk)).balance == 9

    asyncio.run(insert())
    assert list(accounts.order_by("code").values_list("code", flat=True)) == ["b", "existing"]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("operation", ["update", "save", "bulk"])
@pytest.mark.parametrize(
    "field, value",
    [
        (models.SmallIntegerField, 2**15),
        (models.IntegerField, -(2**31) - 1),
        (models.BigIntegerField, 2**63),
    ],
)
def test_async_integer_expression_binding(pg_aliases, monkeypatch, backend, operation, field, value):
    from django.db.models.functions import Cast

    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", True)
    rows = AsyncTxAccount.objects.using(alias)
    row = rows.create(code="a", note="original", created_at=_base_dt())
    error = type(integer_binding_error(pg_aliases["stock"], field(), value))
    label = Cast(models.Value(value, output_field=field()), models.TextField())

    async def write():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(error):
                await rows.annotate(label=label).values_list("label", flat=True).aget()
            assert await rows.aupdate(note="outer") == 1
            async with stochelo.aatomic(using=alias):
                await rows.aupdate(note="pending")
                with pytest.raises(error) as rejected:
                    if operation == "update":
                        await rows.aupdate(note=label)
                    elif operation == "save":
                        row.note = label
                        await row.asave(using=alias, update_fields=["note"])
                    else:
                        row.note = label
                        await rows.abulk_update([row], ["note"])
                with pytest.raises(TransactionManagementError) as blocked:
                    await rows.acount()
                assert blocked.value.__cause__ is rejected.value
            assert (await rows.aget()).note == "outer"

    asyncio.run(write())
    assert rows.get().note == "outer"


@pytest.mark.parametrize("server_binding", [False, True])
@isolate_apps()
def test_async_wide_foreign_key_comparisons(pg_aliases, monkeypatch, server_binding):
    alias = pg_aliases["uni"]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)

    class Parent(models.Model):
        id = models.SmallIntegerField(primary_key=True)

        class Meta:
            app_label = "contenttypes"

    class Child(models.Model):
        parent = models.ForeignKey(Parent, on_delete=models.DO_NOTHING, db_constraint=False)
        label = models.CharField(max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_tx_related_key"

    value = 2**16 - 5
    if server_binding:
        error = type(integer_binding_error(pg_aliases["stock"], Parent._meta.pk, value))
    rows = Child.objects.using(alias)

    async def compare():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(parent_id=-5, label="original")
            exact = rows.filter(parent=Parent(pk=value))
            below = rows.filter(parent_id__lt=str(value))
            if server_binding:
                with pytest.raises(error):
                    await exact.afirst()
                with pytest.raises(error):
                    await below.acount()
                assert await rows.acount() == 1
                async with stochelo.aatomic(using=alias):
                    await rows.aupdate(label="pending")
                    with pytest.raises(error):
                        await exact.aupdate(label="changed")
                assert (await rows.aget()).label == "original"
            else:
                assert await exact.afirst() is None
                assert await below.acount() == 1
                assert await exact.aupdate(label="changed") == 0
                assert await below.aupdate(label="changed") == 1
                assert (await rows.aget()).label == "changed"

    with connections[alias].schema_editor() as editor:
        editor.create_model(Child)
    try:
        asyncio.run(compare())
        assert get_async_wire_telemetry().async_wire_fallbacks == 0
    finally:
        with connections[alias].schema_editor() as editor:
            editor.delete_model(Child)


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("server_binding", [True, False])
@pytest.mark.parametrize("lookup", ["balance__range", "balance__in"])
def test_async_wide_integer_lookups(pg_aliases, monkeypatch, backend, server_binding, lookup):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    accounts = AsyncTxAccount.objects.using(alias)

    bounds = [2**31, 2**80]
    if server_binding:
        errors = {n: type(integer_binding_error(pg_aliases["stock"], models.IntegerField(), n)) for n in bounds}

    async def read():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="pending", created_at=_base_dt(), balance=1)
            for bound in bounds:
                rows = accounts.filter(**{lookup: [1, bound]})
                if server_binding:
                    with pytest.raises(errors[bound]):
                        await rows.acount()
                else:
                    assert await rows.acount() == 1
                assert await accounts.acount() == 1
            assert not await accounts.filter(balance__range=(None, 2)).aexists()

    reset_async_wire_telemetry()
    asyncio.run(read())
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("shape", ["one", "last", "mixed", "conflict", "split_conflict"])
@pytest.mark.parametrize("value", [2**31, "-2147483649", Decimal("2147483648.7")])
def test_async_bulk_create_integer_binding(pg_aliases, monkeypatch, backend, shape, value):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", True)
    accounts = AsyncTxAccount.objects.using(alias)

    conflict = shape in ("conflict", "split_conflict")
    expected = None if conflict else integer_binding_error(pg_aliases["stock"], models.IntegerField(), value)

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="existing", created_at=_base_dt())
            first = AsyncTxAccount(code="a", created_at=_base_dt())
            bad = AsyncTxAccount(code="b", created_at=_base_dt(), balance=value)
            objects = [bad]
            if shape == "last":
                objects = [first, AsyncTxAccount(code="c", created_at=_base_dt()), bad]
            elif shape == "split_conflict":
                first.code = "existing"
                objects = [first, bad]
            elif shape in ("mixed", "conflict"):
                first.pk = 90
                if shape == "conflict":
                    first.code = "existing"
                objects = [first, bad]
            async with stochelo.aatomic(using=alias):
                await accounts.aupdate(note="pending")
                error = IntegrityError if conflict else type(expected)
                with pytest.raises(error) as failure:
                    await accounts.abulk_create(objects, batch_size=1 if shape == "split_conflict" else 2)
                if conflict:
                    assert failure.value.__cause__.sqlstate == "23505"
                else:
                    assert str(failure.value) == str(expected)
                if shape == "one":
                    assert await accounts.acount() == 1
                else:
                    with pytest.raises(TransactionManagementError):
                        await accounts.acount()
            assert first._state.adding == (shape != "mixed")
            assert bad._state.adding
            assert (await accounts.aget()).note == ("pending" if shape == "one" else "")

    asyncio.run(write())
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("value", [2**31, 2**63])
def test_server_bound_async_inserts_validate_before_writing(pg_aliases, monkeypatch, backend, value):
    alias = pg_aliases[backend]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", True)
    accounts = AsyncTxAccount.objects.using(alias)
    error = type(integer_binding_error(pg_aliases["stock"], models.IntegerField(), value))

    async def write():
        async with stochelo.aatomic(using=alias):
            await accounts.acreate(code="existing", created_at=_base_dt())
            defaults = {"created_at": _base_dt(), "balance": value}
            with pytest.raises(error):
                await accounts.aget_or_create(code="new", defaults=defaults)
            with pytest.raises(error):
                await accounts.aupdate_or_create(code="new", create_defaults=defaults)
            assert await accounts.acount() == 1
            with pytest.raises(error):
                await accounts.aupdate_or_create(code="existing", defaults=defaults)
            obj, created = await accounts.aupdate_or_create(
                code="other", defaults=defaults, create_defaults={"created_at": _base_dt()}
            )
            assert created and obj.balance == 0
            for method in ("create", "save"):
                async with stochelo.aatomic(using=alias):
                    await accounts.aupdate(note="pending")
                    with pytest.raises(error):
                        if method == "create":
                            await accounts.acreate(code="new", **defaults)
                        else:
                            await AsyncTxAccount(code="new", **defaults).asave(using=alias, force_insert=True)
                    with pytest.raises(TransactionManagementError):
                        await accounts.acount()
                assert (await accounts.aget(code="existing")).note == ""

    asyncio.run(write())
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("balance", [3, Decimal("3.25"), "bad"])
def test_async_bulk_create_conflict_in_sync_parent(pg_aliases, balance):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.create(code="existing", created_at=_base_dt())
    objects = [
        AsyncTxAccount(pk=90, code="existing", created_at=_base_dt()),
        AsyncTxAccount(code="b", balance=balance, created_at=_base_dt()),
    ]
    with transaction.atomic(using=alias):
        with transaction.atomic(using=alias):
            accounts.update(note="pending")
            with pytest.raises(IntegrityError):
                async_to_sync(accounts.abulk_create)(objects)
            with pytest.raises(TransactionManagementError) as blocked:
                accounts.count()
            assert blocked.value.__cause__ is None
        assert accounts.get().note == ""
    assert all(obj._state.adding for obj in objects)
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


def test_aatomic_warm_update_validates_values_on_the_pinned_connection(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        accounts = AsyncTxAccount.objects.using(alias)
        seed = await accounts.acreate(code="seed", balance=12, created_at=_base_dt())
        empty = accounts.filter(pk=-1)
        with pytest.raises(DataError):
            async with stochelo.aatomic(using=alias):
                await accounts.filter(pk=seed.pk).aupdate(balance=99)
                for _ in range(8):
                    assert await empty.aupdate(amount=Decimal("1.00")) == 0
                await empty.aupdate(amount=Decimal("99999999.995"))

        async with stochelo.aatomic(using=alias):
            assert await accounts.filter(pk=seed.pk).aupdate(
                code="a'%%" * 16 + " ", amount=Decimal("12345678.124")
            ) == 1
            saved = await accounts.aget(pk=seed.pk)
            assert (saved.balance, saved.code, saved.amount) == (
                12, "a'%%" * 16, Decimal("12345678.12")
            )
        assert get_async_wire_telemetry().async_wire_fallbacks == 0

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["stock", "uni"])
@pytest.mark.parametrize("mode", ["shadow", "disabled", "circuit"])
def test_aatomic_keeps_fallback_on_its_worker(pg_aliases, monkeypatch, backend, mode):
    import stochelo.patch as patch

    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    def reset():
        stochelo.disable_shadow_check()
        stochelo.set_enabled(True)
        stochelo.reset_circuit_breaker()
        stochelo.configure_fail_open()

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="first", title="first")
            await sync_to_async(transaction.on_commit)(lambda: events.append("first"), using=alias)
            assert await rows.acount() == 1
            if mode == "shadow":
                assert stochelo.get_shadow_telemetry().checked > 0
            reset()
            with pytest.raises(ValueError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(slug="second", title="second")
                    assert await rows.acount() == 2
                    raise ValueError("undo")
            assert await rows.acount() == 1

    try:
        if mode == "shadow":
            stochelo.reset_shadow_telemetry()
            stochelo.enable_shadow_check(sample_rate=1.0, on_mismatch="raise")
        elif mode == "disabled":
            stochelo.set_enabled(False)
        else:
            def fail(*args, **kwargs):
                raise RuntimeError("native count failed")

            stochelo.configure_fail_open(enabled=True, threshold=1, cooldown=0)
            with monkeypatch.context() as scoped:
                scoped.setattr(patch, "_execute_native_count", fail)
                assert rows.count() == 0
            assert stochelo.is_circuit_breaker_open()
        asyncio.run(write())
    finally:
        reset()
    assert list(rows.values_list("slug", flat=True)) == events == ["first"]


def test_enabling_shadow_preserves_open_native_transaction(pg_aliases):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="before", title="before")
            with stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
                transaction.on_commit(lambda: events.append("after"), using=alias)
                assert await rows.acount() == 1
                await rows.acreate(slug="after", title="after")
            raise ValueError("rollback")

    with pytest.raises(ValueError, match="rollback"):
        asyncio.run(write())
    assert not rows.exists()
    assert not events


@pytest.mark.parametrize("backend", ["stock", "uni", "pgbouncer"])
def test_aatomic_commit_hooks_follow_savepoints(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    def committed():
        events.append(rows.get().slug)

    def broken():
        raise ValueError("callback failure")

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="committed", title="first")
            await sync_to_async(transaction.on_commit)(committed, using=alias)
            with pytest.raises(ValueError, match="savepoint"):
                async with stochelo.aatomic(using=alias):
                    transaction.on_commit(lambda: events.append("discard"), using=alias)
                    raise ValueError("savepoint")
            transaction.on_commit(broken, using=alias, robust=True)
            async with stochelo.aatomic(using=alias):
                transaction.on_commit(lambda: events.append("nested"), using=alias)
            transaction.on_commit(broken, using=alias)
            transaction.on_commit(lambda: events.append("unreachable"), using=alias)
            assert events == []

    with pytest.raises(ValueError, match="callback failure"):
        asyncio.run(write())
    assert events == ["committed", "nested"]
    assert rows.count() == 1


@pytest.mark.parametrize("nested", [False, True])
def test_aatomic_cancellation_before_commit(pg_aliases, nested):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    async def child():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="child", title="child")
            transaction.on_commit(lambda: events.append("child"), using=alias)
            asyncio.current_task().cancel()

    async def scenario():
        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(child())
            if nested:
                await rows.acreate(slug="kept", title="kept")
                transaction.on_commit(lambda: events.append("kept"), using=alias)

    asyncio.run(scenario())
    assert events == (["kept"] if nested else [])
    assert list(rows.values_list("slug", flat=True)) == events


def test_aatomic_cancellation_during_savepoint_release(pg_aliases, monkeypatch):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    async def child():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="child", title="child")
            transaction.on_commit(lambda: events.append("child"), using=alias)
            owner = asyncio.current_task()
            resolve = wire._resolve_future_ok

            def cancel(future, value):
                resolve(future, value)
                owner.cancel()

            monkeypatch.setattr(wire, "_resolve_future_ok", cancel)

    async def scenario():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(child())

    asyncio.run(scenario())
    assert events == []
    assert not rows.exists()


@pytest.mark.parametrize("when", ["confirmation", "dispatch"])
def test_aatomic_shutdown_finishes_confirmed_hooks(pg_aliases, monkeypatch, when):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    events = []

    def cancel_pending_tasks():
        for task in asyncio.all_tasks():
            task.cancel()

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="saved", title="saved")
            transaction.on_commit(lambda: events.append("first"), using=alias)
            transaction.on_commit(lambda: events.append("second"), using=alias)
            if when == "confirmation":
                resolve = wire._resolve_future_ok

                def confirm(future, value):
                    cancel_pending_tasks()
                    resolve(future, value)

                monkeypatch.setattr(wire, "_resolve_future_ok", confirm)
            else:
                dispatch = wire.sync_to_async

                def interrupt(func, **kwargs):
                    monkeypatch.setattr(wire, "sync_to_async", dispatch)

                    async def submit(*args):
                        cancel_pending_tasks()
                        await asyncio.sleep(0)
                        return await dispatch(func, **kwargs)(*args)

                    return submit

                monkeypatch.setattr(wire, "sync_to_async", interrupt)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(write())
    assert rows.filter(slug="saved").exists()
    assert events == ["first", "second"]


@pytest.mark.parametrize("outcome", ["rollback", "deferred", "cancel_after_commit"])
def test_aatomic_commit_hooks_require_confirmation(pg_aliases, monkeypatch, outcome):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    rows = AsyncTxAccount.objects.using(alias)
    events = []

    async def write():
        async with stochelo.aatomic(using=alias):
            transaction.on_commit(lambda: events.append("committed"), using=alias)
            await rows.acreate(
                code="account", created_at=_base_dt(),
                category_id=-1 if outcome == "deferred" else None,
            )
            if outcome == "rollback":
                raise ValueError("rollback")
            if outcome == "cancel_after_commit":
                owner = asyncio.current_task()
                resolve = wire._resolve_future_ok

                def cancel(future, value):
                    resolve(future, value)
                    if value is True:
                        owner.cancel()

                monkeypatch.setattr(wire, "_resolve_future_ok", cancel)

    expected = {"rollback": ValueError, "deferred": IntegrityError, "cancel_after_commit": asyncio.CancelledError}
    with pytest.raises(expected[outcome]):
        asyncio.run(write())
    assert events == (["committed"] if outcome == "cancel_after_commit" else [])
    assert rows.exists() == (outcome == "cancel_after_commit")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("operation", ["related", "bulk"])
def test_aatomic_rolls_back_a_cancelled_child_insert(pg_aliases, monkeypatch, nested, operation):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    account = AsyncTxAccount.objects.using(alias).create(code="a", created_at=_base_dt())
    tags = AsyncTxTag.objects.using(alias)
    committed = []

    async def scenario():
        resolve = wire._resolve_future_ok

        def cancel_after_insert(future, value):
            resolve(future, value)
            child.cancel()

        async with stochelo.aatomic(using=alias):
            await tags.acreate(code="prior", label="prior")
            transaction.on_commit(lambda: committed.append("prior"), using=alias)
            async with stochelo.aatomic(using=alias) if nested else nullcontext():
                transaction.on_commit(lambda: committed.append("child"), using=alias)
                if operation == "related":
                    write = account.tags.acreate(code="child", label="child")
                else:
                    write = tags.abulk_create([AsyncTxTag(code="child", label="child")])
                with monkeypatch.context() as patch:
                    patch.setattr(wire, "_resolve_future_ok", cancel_after_insert)
                    child = asyncio.create_task(write)
                    with pytest.raises(asyncio.CancelledError):
                        await child

    asyncio.run(scenario())
    expected = ["prior"] if nested else []
    assert list(tags.values_list("code", flat=True)) == expected
    assert committed == expected


def test_aatomic_unhandled_exception_rolls_back_all_writes(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        await AsyncTxAccount.objects.using(alias).acreate(
            code="seed-1", balance=50, created_at=_base_dt(0)
        )
        reset_async_wire_telemetry()

        with pytest.raises(RuntimeError, match="boom"):
            async with stochelo.aatomic(using=alias):
                await AsyncTxAccount.objects.using(alias).acreate(
                    code="rolled-back", balance=999, created_at=_base_dt(1)
                )
                await AsyncTxAccount.objects.using(alias).filter(code="seed-1").aupdate(balance=777)
                raise RuntimeError("boom")

        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions > 0, snap
        assert snap.async_wire_fallbacks == 0, snap

        rows = await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        assert [(r.code, r.balance) for r in rows] == [("seed-1", 50)]
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("operation", ["create", "save", "delete", "count", "iterate", "stream", "prefetch"])
def test_aatomic_guards_work_created_before_install(pg_aliases, operation):
    alias = pg_aliases["uni"]
    seed = AsyncTxCategory.objects.using(alias).create(slug="a", title="original")
    stochelo.uninstall()
    try:
        rows = AsyncTxCategory.objects.using(alias)
        if operation == "create":
            pending = rows.acreate(slug="b", title="new")
        elif operation == "save":
            pending = AsyncTxCategory(slug="b", title="new").asave(using=alias)
        elif operation == "delete":
            pending = seed.adelete()
        elif operation == "count":
            pending = rows.acount()
        elif operation == "prefetch":
            accounts = models.Prefetch("accounts", queryset=AsyncTxAccount.objects.using(alias))
            pending = rows.using(pg_aliases["aux"]).prefetch_related(accounts).aget(pk=seed.pk)
        elif operation == "iterate":
            pending = rows.__aiter__()
        else:
            pending = rows.aiterator()
    finally:
        stochelo.install()

    async def verify():
        with pytest.raises(NotSupportedError, match="aatomic"):
            async with stochelo.aatomic(using=alias):
                await AsyncTxCategory.objects.using(alias).acreate(slug="pending", title="pending")
                if operation == "prefetch":
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code="a", category=seed, created_at=_base_dt()
                    )
                if operation in ("iterate", "stream"):
                    await anext(pending)
                else:
                    await pending

    asyncio.run(verify())
    assert list(rows.values_list("slug", flat=True)) == ["a"]


def test_aatomic_requires_patched_orm(pg_aliases):
    async def _run():
        with pytest.raises(NotSupportedError, match="install"):
            async with stochelo.aatomic(using=pg_aliases["uni"]):
                pytest.fail("The unpatched ORM runs outside the async transaction")

    stochelo.uninstall()
    try:
        asyncio.run(_run())
        assert get_pool_stats().in_use_connections == 0
    finally:
        stochelo.install()


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("reverse", [False, True])
def test_aatomic_many_to_many_writes(pg_aliases, backend, reverse):
    alias = pg_aliases[backend]
    accounts = AsyncTxAccount.objects.using(alias)
    tags = AsyncTxTag.objects.using(alias)
    account = accounts.create(code="a", created_at=_base_dt())
    tag = tags.create(code="a", label="a")
    account.tags.add(tag)

    async def write():
        async with stochelo.aatomic(using=alias):
            if reverse:
                owner = await tags.prefetch_related("accounts").aget(pk=tag.pk)
                manager = owner.accounts
                defaults = {"created_at": _base_dt(), "note": "new"}
                other = await accounts.acreate(code="b", **defaults)
                current = account
            else:
                owner = await accounts.prefetch_related("tags").aget(pk=account.pk)
                manager = owner.tags
                defaults = {"label": "new"}
                other = await tags.acreate(code="b", **defaults)
                current = tag
            with pytest.raises(IntegrityError):
                await manager.aupdate_or_create(code="b", defaults=defaults)
            assert await manager.acount() == 1
            await manager.aadd(current, other.pk, other)
            assert await manager.acount() == 2
            assert await manager.aget_or_create(code="b", defaults=defaults) == (other, False)
            await manager.aremove(current.pk)
            assert [obj async for obj in manager.all()] == [other]
            new = await manager.acreate(code="c", **defaults)
            obj, created = await manager.aupdate_or_create(code="d", defaults=defaults)
            assert created and await manager.acount() == 3
            await manager.aset([current, new.pk, new])
            assert [item async for item in manager.order_by("code")] == [current, new]
            await manager.aset(manager.filter(code="c"), clear=True)
            assert [item async for item in manager.all()] == [new]
            await manager.aclear()
            assert not await manager.aexists()
            await manager.aadd(obj)

    asyncio.run(write())
    related = tag.accounts if reverse else account.tags
    assert list(related.values_list("code", flat=True)) == ["d"]
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("bulk", [False, True])
def test_aatomic_reverse_foreign_key_writes(pg_aliases, backend, bulk):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)
    accounts = AsyncTxAccount.objects.using(alias)
    category = categories.create(slug="x", title="first")
    other = categories.create(slug="y", title="second")
    first = accounts.create(code="a", created_at=_base_dt(), category=category)
    second = accounts.create(code="b", created_at=_base_dt(), category=other)

    async def write():
        async with stochelo.aatomic(using=alias):
            owner = await categories.prefetch_related("accounts").aget(pk=category.pk)
            manager = owner.accounts
            with pytest.raises(AsyncTxCategory.DoesNotExist):
                await manager.aremove(second, bulk=bulk)
            await manager.aadd(second, bulk=bulk)
            assert second.category is owner
            assert await manager.acount() == 2
            assert not await other.accounts.aexists()
            await manager.aremove(first, bulk=bulk)
            assert (await accounts.aget(pk=first.pk)).category_id is None
            obj = await manager.acreate(code="c", created_at=_base_dt())
            assert obj.category_id == owner.pk
            assert await manager.aget_or_create(code="c") == (obj, False)
            updated, new = await manager.aupdate_or_create(code="c", defaults={"note": "kept"})
            assert not new and updated.note == "kept"
            await manager.aset([first, obj], bulk=bulk)
            assert (await accounts.aget(pk=second.pk)).category_id is None
            await manager.aset(manager.filter(code="a"), clear=True, bulk=bulk)
            assert [item async for item in manager.all()] == [first]
            await manager.aclear(bulk=bulk)
            assert not await manager.aexists()
            await manager.aadd(second, bulk=bulk)

    asyncio.run(write())
    assert list(category.accounts.all()) == [second]
    assert accounts.get(code="c").note == "kept"
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("mode", ["one", "peers", "raise"])
def test_async_reverse_fk_remove_loads_deferred_key(pg_aliases, mode):
    if mode != "one" and not hasattr(models, "FETCH_PEERS"):
        pytest.skip("Fetch modes require Django 6.1")
    alias = pg_aliases["uni"]
    owner = AsyncTxCategory.objects.using(alias).create(slug="owner", title="category")
    accounts = AsyncTxAccount.objects.using(alias)
    for code in ("one", "two"):
        accounts.create(category=owner, code=code, created_at=_base_dt())

    async def remove():
        async with stochelo.aatomic(using=alias):
            source = accounts.only("code").order_by("code")
            if mode == "peers":
                source = source.fetch_mode(models.FETCH_PEERS)
            if mode == "raise":
                source = source.fetch_mode(models.FETCH_RAISE)
            first, second = [row async for row in source]
            assert "category_id" in first.get_deferred_fields()
            if mode == "raise":
                from django.core.exceptions import FieldFetchBlocked

                with pytest.raises(FieldFetchBlocked):
                    await owner.accounts.aremove(first)
                assert await owner.accounts.acount() == 2
            else:
                await owner.accounts.aremove(first)
                assert first.category_id == owner.pk
                assert ("category_id" not in second.get_deferred_fields()) == (mode == "peers")
                assert await owner.accounts.acount() == 1

    asyncio.run(remove())


@pytest.mark.parametrize("clear", [False, True])
def test_aatomic_reverse_fk_set_preserves_children_on_error(pg_aliases, clear):
    alias = pg_aliases["uni"]
    owner = AsyncTxCategory.objects.using(alias).create(slug="x", title="owner")
    child = owner.accounts.create(code="keep", created_at=_base_dt())

    async def write():
        async with stochelo.aatomic(using=alias):
            unsaved = AsyncTxAccount(code="next", created_at=_base_dt())
            with pytest.raises(ValueError):
                await owner.accounts.aadd(unsaved)
            assert await owner.accounts.acount() == 1
            async with stochelo.aatomic(using=alias):
                with pytest.raises(ValueError if clear else TypeError):
                    await owner.accounts.aset([unsaved], clear=clear)
                with pytest.raises(TransactionManagementError):
                    await owner.accounts.acount()
            assert [row async for row in owner.accounts.all()] == [child]
            await owner.accounts.aadd(unsaved, bulk=False)
            assert unsaved.pk is not None

    asyncio.run(write())
    assert list(owner.accounts.values_list("code", flat=True)) == ["keep", "next"]


@pytest.mark.parametrize("method", ["acreate", "aget_or_create", "aupdate_or_create"])
def test_aatomic_read_waits_for_many_to_many_creation(pg_aliases, method):
    alias = pg_aliases["uni"]
    account = AsyncTxAccount.objects.using(alias).create(code="owner", created_at=_base_dt())
    tags = AsyncTxTag.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            create = getattr(account.tags, method)
            _, owner = await asyncio.gather(
                create(code="new", label="new"),
                tags.values_list("accounts__code", flat=True).aget(code="new"),
            )
            assert owner == account.code

    asyncio.run(write())
    assert account.tags.get().code == "new"


def test_aatomic_concurrent_many_to_many_writes(pg_aliases):
    alias = pg_aliases["uni"]
    account = AsyncTxAccount.objects.using(alias).create(code="a", created_at=_base_dt())
    tags = AsyncTxTag.objects.using(alias).bulk_create(
        [AsyncTxTag(code=str(i), label="tag") for i in range(10)]
    )

    async def write():
        async with stochelo.aatomic(using=alias):
            await asyncio.gather(*(account.tags.aadd(tag) for tag in tags))
            assert await account.tags.acount() == len(tags)
            await asyncio.gather(*(account.tags.aremove(tag) for tag in tags[::2]))

    asyncio.run(write())
    assert list(account.tags.order_by("pk")) == tags[1::2]


@pytest.mark.parametrize("clear", [False, True])
def test_aatomic_failed_many_to_many_set_rolls_back_removals(pg_aliases, clear):
    alias = pg_aliases["uni"]
    account = AsyncTxAccount.objects.using(alias).create(code="keep", created_at=_base_dt())
    tag = AsyncTxTag.objects.using(alias).create(code="keep", label="keep")
    account.tags.add(tag)

    async def write():
        async with stochelo.aatomic(using=alias):
            async with stochelo.aatomic(using=alias):
                with pytest.raises(ValueError):
                    await account.tags.aset([AsyncTxTag()], clear=clear)
                with pytest.raises(TransactionManagementError):
                    await account.tags.acount()
            assert await account.tags.acount() == 1

    asyncio.run(write())
    assert list(account.tags.all()) == [tag]


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("relation", ["forward", "reverse", "foreign_key"])
def test_related_manager_writes_cannot_escape_aatomic(pg_aliases, backend, relation):
    alias = pg_aliases[backend]
    category = AsyncTxCategory.objects.using(alias).create(slug="cat", title="cat")
    accounts = AsyncTxAccount.objects.using(alias)
    tags = AsyncTxTag.objects.using(alias)
    account = accounts.create(code="a", created_at=_base_dt(), category=category)
    other_account = accounts.create(code="b", created_at=_base_dt())
    tag = tags.create(code="a", label="original")
    other_tag = tags.create(code="b", label="other")
    account.tags.add(tag)
    if relation == "forward":
        manager, current, other = account.tags, tag, other_tag
        defaults = {"label": "new"}
    else:
        manager = tag.accounts if relation == "reverse" else category.accounts
        current, other = account, other_account
        defaults = {"created_at": _base_dt()}

    async def write():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aadd(other)
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aremove(current)
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aclear()
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aset([other])
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.acreate(code="c", **defaults)
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aget_or_create(code="d", defaults=defaults)
            with pytest.raises(NotSupportedError, match="aatomic"):
                await manager.aupdate_or_create(code="e", defaults=defaults)
            assert await manager.acount() == 1

    def reject_change(**kwargs):
        pytest.fail("unexpected relationship signal")

    signal = pre_save if relation == "foreign_key" else m2m_changed
    sender = AsyncTxAccount if relation == "foreign_key" else AsyncTxAccount.tags.through
    signal.connect(reject_change, sender=sender)
    try:
        asyncio.run(write())
    finally:
        signal.disconnect(reject_change, sender=sender)
    assert list(manager.all()) == [current]
    assert accounts.count() == tags.count() == 2


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_related_manager_fallback_respects_connection_ownership(pg_aliases, backend):
    alias = pg_aliases[backend]
    aux = pg_aliases["aux"]
    account = AsyncTxAccount.objects.using(alias).create(code="a", created_at=_base_dt())
    other = AsyncTxAccount.objects.using(aux).create(code="b", created_at=_base_dt())
    tag = AsyncTxTag.objects.using(alias).create(code="a", label="new")
    other_tag = AsyncTxTag.objects.using(aux).get(pk=tag.pk)

    async def write():
        async with stochelo.aatomic(using=alias):
            await other.tags.aadd(other_tag)

    asyncio.run(write())
    assert list(other.tags.all()) == [tag]
    with transaction.atomic(using=alias):
        with pytest.raises(NotSupportedError, match="separate connection"):
            asyncio.run(account.tags.aadd(tag))
        async_to_sync(account.tags.aadd)(tag)
        assert list(account.tags.all()) == [tag]
        transaction.set_rollback(True, using=alias)
    assert not account.tags.exists()
    asyncio.run(account.tags.aadd(tag))
    assert list(account.tags.all()) == [tag]


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_overlapping_direct_drivers_preserve_rollback(pg_aliases, backend):
    from contextlib import ExitStack

    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    rows.create(slug="seed", title="original")
    fallback = rows.extra(where=["1=1"])
    stochelo.disable_direct_driver()
    try:
        with ExitStack() as first:
            first.enter_context(stochelo.direct_driver())
            with stochelo.direct_driver(), transaction.atomic(using=alias):
                first.close()
                with pytest.raises(NotSupportedError, match="separate connection"):
                    asyncio.run(fallback.aupdate(title="escaped"))
                assert async_to_sync(fallback.aupdate)(title="pending") == 1
                assert rows.get().title == "pending"
                transaction.set_rollback(True, using=alias)
        assert not stochelo.is_direct_driver_enabled()
        assert rows.get().title == "original"
    finally:
        stochelo.enable_direct_driver()


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_sync_atomic_blocks_asyncio_run_fallbacks(pg_aliases, backend):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)
    seed = categories.create(slug="seed", title="original")

    async def fallback_reads_and_writes():
        unsupported = AsyncTxCategory.objects.using(alias).extra(where=["1=1"])
        with pytest.raises(NotSupportedError, match="separate connection"):
            await unsupported.filter(pk=seed.pk).aupdate(title="escaped")
        with pytest.raises(NotSupportedError, match="separate connection"):
            await unsupported.filter(pk=seed.pk).adelete()
        with pytest.raises(NotSupportedError, match="separate connection"):
            await unsupported.acount()
        with pytest.raises(NotSupportedError, match="separate connection"):
            await stochelo.alist(unsupported)
        with pytest.raises(NotSupportedError, match="separate connection"):
            _ = [obj async for obj in unsupported.aiterator()]
        assert await unsupported.using(pg_aliases["aux"]).acount() == 1
        if backend == "uni":
            assert await AsyncTxCategory.objects.using(alias).acount() == 2

    async def same_connection():
        unsupported = AsyncTxCategory.objects.using(alias).extra(where=["1=1"])
        assert await unsupported.acount() == 2
        assert await unsupported.filter(pk=seed.pk).aupdate(title="temporary") == 1

    with transaction.atomic(using=alias):
        categories.create(slug="pending", title="pending")
        asyncio.run(fallback_reads_and_writes())
        async_to_sync(same_connection)()
        assert categories.get(pk=seed.pk).title == "temporary"
        transaction.set_rollback(True, using=alias)
    assert list(categories.values_list("title", flat=True)) == ["original"]


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_manual_transaction_blocks_asyncio_run_signal_fallbacks(pg_aliases, backend):
    alias = pg_aliases[backend]
    saved = []

    def record_save(sender, instance, **kwargs):
        saved.append(instance.slug)

    async def write():
        with pytest.raises(NotSupportedError, match="separate connection"):
            await AsyncTxCategory.objects.using(alias).acreate(slug="query", title="query")
        with pytest.raises(NotSupportedError, match="separate connection"):
            await AsyncTxCategory(slug="model", title="model").asave(using=alias)

    pre_save.connect(record_save, sender=AsyncTxCategory)
    transaction.set_autocommit(False, using=alias)
    try:
        asyncio.run(write())
    finally:
        transaction.rollback(using=alias)
        transaction.set_autocommit(True, using=alias)
        pre_save.disconnect(record_save, sender=AsyncTxCategory)
    assert saved == []
    assert not AsyncTxCategory.objects.using(alias).exists()


@sync_to_async
def _rollback_thread_transaction(block, alias):
    try:
        transaction.set_rollback(True, using=alias)
        block.__exit__(None, None, None)
    finally:
        connections[alias].close()


@pytest.mark.parametrize("operation", ["read", "write", "cursor"])
def test_native_transaction_rejects_synchronous_queries(pg_aliases, operation):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    other = AsyncTxCategory.objects.using(pg_aliases["stock"])

    def query():
        if operation == "read":
            return rows.exists()
        if operation == "write":
            return rows.create(slug="escaped", title="escaped")
        with connections[alias].cursor() as cursor:
            cursor.execute("INSERT INTO stochelo_async_tx_category (slug, title) VALUES ('raw', 'raw')")

    async def scenario():
        with pytest.raises(ValueError, match="abort"):
            async with stochelo.aatomic(using=alias):
                await rows.acreate(slug="pending", title="pending")
                with pytest.raises(NotSupportedError, match="native aatomic"):
                    await sync_to_async(query)()
                assert await rows.filter(slug="pending").aexists()
                await sync_to_async(other.create)(slug="independent", title="independent")
                raise ValueError("abort")

    asyncio.run(scenario())
    assert list(rows.values_list("slug", flat=True)) == ["independent"]


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_independent_worker_transactions_overlap(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)

    async def writer(slug, barrier):
        async with ThreadSensitiveContext():
            block = transaction.atomic(using=alias)
            await sync_to_async(block.__enter__)()
            try:
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(slug=slug, title=slug)
                    await barrier.wait()
                    assert await rows.acount() == 1
            finally:
                await _rollback_thread_transaction(block, alias)

    async def scenario():
        barrier = asyncio.Barrier(2)
        await asyncio.wait_for(asyncio.gather(writer("first", barrier), writer("second", barrier)), 5)

    asyncio.run(scenario())
    assert not rows.exists()


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_rejects_a_different_sync_worker(pg_aliases, backend):
    from django.db.models import Prefetch, aprefetch_related_objects

    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    other = rows.using(pg_aliases["aux"])
    block = transaction.atomic(using=alias)

    async def run():
        await sync_to_async(block.__enter__)()
        try:
            async with stochelo.aatomic(using=alias):
                pending = await rows.acreate(slug="pending", title="pending")
                account = AsyncTxAccount(category_id=pending.pk)
                async with ThreadSensitiveContext():
                    with pytest.raises(TransactionManagementError, match="worker"):
                        await rows.acreate(slug="escaped", title="escaped")
                    with pytest.raises(TransactionManagementError, match="worker"):
                        await rows.acount()
                    with pytest.raises(NotSupportedError, match="prefetch_related"):
                        await aprefetch_related_objects([account], Prefetch("category", queryset=rows))
                    assert await other.acount() == 0
                assert await rows.acount() == 1
        finally:
            await _rollback_thread_transaction(block, alias)

    asyncio.run(run())
    assert not rows.exists()


def test_worker_transaction_rejects_unrelated_tasks(pg_aliases):
    import contextvars

    alias = pg_aliases["stock"]
    rows = AsyncTxCategory.objects.using(alias)
    block = transaction.atomic(using=alias)

    async def unrelated():
        with pytest.raises(TransactionManagementError, match="another aatomic"):
            await rows.acount()
        with pytest.raises(TransactionManagementError, match="another aatomic"):
            await rows.acreate(slug="other", title="other")
        async with ThreadSensitiveContext():
            assert await rows.acount() == 0

    async def run():
        outside = contextvars.copy_context()
        await sync_to_async(block.__enter__)()
        try:
            async with stochelo.aatomic(using=alias):
                await rows.acreate(slug="pending", title="pending")
                await asyncio.create_task(unrelated(), context=outside)
                assert await rows.acount() == 1
        finally:
            await _rollback_thread_transaction(block, alias)
        assert await rows.acount() == 0

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["stock", "uni"])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_async_queries_share_thread_sensitive_transaction(pg_aliases, backend, scoped, nested):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    block = transaction.atomic(using=alias)

    async def run():
        async with ThreadSensitiveContext() if scoped else nullcontext():
            await sync_to_async(lambda: connections[alias].close())()
            assert await rows.acount() == 0
            await sync_to_async(block.__enter__)()
            try:
                await sync_to_async(rows.create)(slug="parent", title="parent")
                async with stochelo.aatomic(using=alias) if nested else nullcontext():
                    count = await rows.acount()
                    await rows.acreate(slug="child", title="child")
                    visible = await rows.filter(slug="parent").aexists()
            finally:
                await _rollback_thread_transaction(block, alias)
            reset_async_wire_telemetry()
            assert await rows.acount() == 0
            assert get_async_wire_telemetry().async_wire_executions == 1
            return count, visible

    result = asyncio.run(run())
    assert list(rows.values_list("slug", flat=True)) == []
    assert result == (1, True)


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_async_queries_wait_for_thread_sensitive_transaction(pg_aliases, backend):
    import threading

    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    block = transaction.atomic(using=alias)
    proceed = threading.Event()

    def begin():
        assert proceed.wait(5)
        block.__enter__()
        rows.create(slug="parent", title="parent")

    async def run():
        async with ThreadSensitiveContext():
            await sync_to_async(rows.count)()
            assert await rows.acount() == 0
            opening = asyncio.create_task(sync_to_async(begin)())
            await asyncio.sleep(0)
            read = asyncio.create_task(rows.acount())
            await asyncio.sleep(0)
            proceed.set()
            await opening
            try:
                return await read
            finally:
                await _rollback_thread_transaction(block, alias)

    assert asyncio.run(run()) == 1


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_uses_sync_parent_savepoints(pg_aliases, backend):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)

    async def nested():
        rows = AsyncTxCategory.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            assert await rows.filter(slug="pending").aexists()
            await rows.acreate(slug="nested", title="inner")
            with pytest.raises(ValueError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(slug="undo", title="inner")
                    raise ValueError("undo")
            assert await rows.extra(where=["1=1"]).acount() == 2

    with transaction.atomic(using=alias):
        categories.create(slug="pending", title="outer")
        async_to_sync(nested)()
        assert set(categories.values_list("slug", flat=True)) == {"pending", "nested"}
        transaction.set_rollback(True, using=alias)
    assert not categories.exists()


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_cancelled_worker_link_rolls_back(pg_aliases, backend):
    alias = pg_aliases[backend]
    account = AsyncTxAccount.objects.using(alias).create(code="a", created_at=_base_dt())
    tag = AsyncTxTag.objects.using(alias).create(code="t", label="tag")
    through = AsyncTxAccount.tags.through

    async def scenario():
        loop = asyncio.get_running_loop()

        def cancel(action, **kwargs):
            if action == "post_add":
                loop.call_soon_threadsafe(child.cancel)

        async with stochelo.aatomic(using=alias):
            m2m_changed.connect(cancel, sender=through)
            try:
                child = asyncio.create_task(account.tags.aadd(tag))
                with pytest.raises(asyncio.CancelledError):
                    await child
            finally:
                m2m_changed.disconnect(cancel, sender=through)

    with transaction.atomic(using=alias):
        async_to_sync(scenario)()
    assert not account.tags.exists()


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_respects_manual_sync_transaction(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)

    async def nested():
        async with stochelo.aatomic(using=alias):
            await AsyncTxCategory.objects.using(alias).acreate(slug="nested", title="inner")

    transaction.set_autocommit(False, using=alias)
    try:
        rows.create(slug="pending", title="outer")
        async_to_sync(nested)()
        assert rows.count() == 2
    finally:
        transaction.rollback(using=alias)
        transaction.set_autocommit(True, using=alias)
    assert not rows.exists()


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_rejects_unreachable_sync_transaction(pg_aliases, backend):
    alias = pg_aliases[backend]

    async def nested(using):
        async with stochelo.aatomic(using=using):
            await AsyncTxCategory.objects.using(using).acreate(slug="nested", title="inner")

    with transaction.atomic(using=alias):
        with pytest.raises(NotSupportedError, match="async_to_sync"):
            asyncio.run(nested(alias))
        asyncio.run(nested(pg_aliases["aux"]))
        transaction.set_rollback(True, using=alias)
    assert AsyncTxCategory.objects.using(alias).get().slug == "nested"


@pytest.mark.parametrize("nested", [False, True])
def test_aatomic_sync_parent_waits_for_unfinished_writes(pg_aliases, nested):
    import threading

    alias = pg_aliases["uni"]
    rows = AsyncTxTag.objects.using(alias)
    release = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def pause(execute, sql, params, many, context):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return execute(sql, params, many, context)

        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            child = None
            try:
                with pytest.raises(TransactionManagementError, match="write was still in progress"):
                    async with stochelo.aatomic(using=alias):
                        with connections[alias].execute_wrapper(pause):
                            child = asyncio.create_task(rows.acreate(code="child", label="child"))
                            child.add_done_callback(lambda _: started.set())
                            await started.wait()
                            assert not child.done()
                            loop.call_soon(release.set)
            finally:
                release.set()
                if child is not None:
                    await asyncio.gather(child, return_exceptions=True)

    with transaction.atomic(using=alias):
        rows.create(code="prior", label="prior")
        async_to_sync(scenario)()
        rows.create(code="later", label="later")
    assert list(rows.order_by("pk").values_list("code", flat=True)) == ["prior", "later"]


@pytest.mark.parametrize("backend", ["stock", "uni"])
def test_aatomic_sync_parent_rolls_back_out_of_order_blocks(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)

    async def scenario():
        ready = asyncio.Event()
        leave = asyncio.Event()

        async def nested():
            async with stochelo.aatomic(using=alias):
                await rows.acreate(slug="nested", title="nested")
                ready.set()
                await leave.wait()

        try:
            with pytest.raises(TransactionManagementError):
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(slug="outer", title="outer")
                    task = asyncio.create_task(nested())
                    task.add_done_callback(lambda _: ready.set())
                    await ready.wait()
                    with pytest.raises(TransactionManagementError):
                        await rows.extra(where=["1=1"]).acount()
        finally:
            leave.set()
            outcome = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(outcome[0], TransactionManagementError)

    with transaction.atomic(using=alias):
        rows.create(slug="prior", title="prior")
        async_to_sync(scenario)()
        assert list(rows.values_list("slug", flat=True)) == ["prior"]
    assert list(rows.values_list("slug", flat=True)) == ["prior"]


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("operation", ["insert", "read", "explain"])
def test_async_query_fallback_uses_transaction_connection(pg_aliases, backend, operation):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    sql = "SELECT * FROM stochelo_async_tx_category WHERE slug = %s"
    insert = "INSERT INTO stochelo_async_tx_category (slug, title) VALUES (%s, %s) RETURNING *"
    cached = rows.raw(sql, ["pending"])
    assert list(cached) == []
    pending = rows.raw(sql, ["pending"]).__aiter__()

    async def scenario():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="pending", title="pending")
            assert [obj async for obj in cached] == []
            assert [obj async for obj in rows.raw(sql, ["pending"], using=pg_aliases["aux"])] == []
            with pytest.raises(NotSupportedError, match="separate connection"):
                if operation == "insert":
                    await stochelo.alist(rows.raw(insert, ["escaped", "escaped"]))
                elif operation == "read":
                    _ = [obj async for obj in pending]
                else:
                    await rows.filter(slug="pending").aexplain(analyze=True)
            assert await rows.acount() == 1
            raise RuntimeError("roll back")

    with pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(scenario())
    assert not rows.exists()


@pytest.mark.parametrize("backend", ["uni", "stock"])
def test_async_query_fallback_reuses_sync_transaction(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)
    sql = "SELECT * FROM stochelo_async_tx_category WHERE slug = %s"

    async def read():
        return [obj.slug async for obj in rows.raw(sql, ["pending"])]

    with transaction.atomic(using=alias):
        rows.create(slug="pending", title="pending")
        with pytest.raises(NotSupportedError, match="separate connection"):
            asyncio.run(read())
        with pytest.raises(NotSupportedError, match="separate connection"):
            asyncio.run(rows.aexplain())
        assert async_to_sync(read)() == ["pending"]
        assert async_to_sync(rows.aexplain)()
        transaction.set_rollback(True, using=alias)
    assert not rows.exists()


def test_async_calls_started_after_patch_exit_use_django(pg_aliases):
    alias = pg_aliases["uni"]

    async def verify():
        with stochelo.patch_django():
            rows = AsyncTxCategory.objects.using(alias).order_by("pk")
            saved = AsyncTxCategory(slug="created", title="first")
            save = saved.asave(using=alias)
            count = rows.acount()
            query = rows.aget(slug="created")
            stream = rows.aiterator(chunk_size=1)
            update = rows.aupdate(title="second")

        assert not stochelo.is_installed()
        await save
        assert await count == 1
        assert await query == saved
        assert await update == 1
        assert [row.title async for row in stream] == ["second"]

    stochelo.uninstall()
    try:
        asyncio.run(verify())
        assert not stochelo.is_installed()
    finally:
        stochelo.install()


@pytest.mark.parametrize("cancel", [False, True])
def test_running_async_read_defers_patch_removal(pg_aliases, monkeypatch, cancel):
    import stochelo.patch as patch

    original = patch.patched_acount_impl

    async def verify():
        started = asyncio.Event()
        resume = asyncio.Event()

        async def pause(*args):
            started.set()
            await resume.wait()
            return await original(*args)

        monkeypatch.setattr(patch, "patched_acount_impl", pause)
        with stochelo.patch_django():
            rows = AsyncTxCategory.objects.using(pg_aliases["uni"])
            task = asyncio.create_task(rows.acount())
            await started.wait()
        try:
            assert stochelo.is_installed()
        finally:
            if cancel:
                task.cancel()
            resume.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await task == 0
        assert not stochelo.is_installed()

    stochelo.uninstall()
    try:
        asyncio.run(verify())
    finally:
        stochelo.install()


def test_open_async_iterator_defers_patch_removal_until_close(pg_aliases):
    rows = AsyncTxCategory.objects.using(pg_aliases["uni"])
    rows.create(slug="first", title="first")

    async def verify():
        with stochelo.patch_django():
            stream = rows.order_by("pk").aiterator(chunk_size=1)
            assert (await anext(stream)).slug == "first"
        try:
            assert stochelo.is_installed()
        finally:
            await stream.aclose()
        assert not stochelo.is_installed()

    stochelo.uninstall()
    try:
        asyncio.run(verify())
    finally:
        stochelo.install()


@pytest.mark.parametrize("scope", ["overlap", "transaction", "uninstall"])
def test_aatomic_keeps_patches_until_rollback(pg_aliases, scope):
    from contextlib import ExitStack

    alias = pg_aliases["uni"]

    class Rollback(Exception):
        pass

    async def write():
        with ExitStack() as first:
            if scope == "uninstall":
                stochelo.install()
                first.callback(stochelo.uninstall)
            else:
                first.enter_context(stochelo.patch_django())
            with stochelo.patch_django() if scope == "overlap" else nullcontext():
                with pytest.raises(Rollback):
                    async with stochelo.aatomic(using=alias):
                        first.close()
                        await AsyncTxCategory.objects.using(alias).acreate(slug="a", title="pending")
                        raise Rollback
                assert stochelo.is_installed() == (scope == "overlap")

    stochelo.uninstall()
    try:
        asyncio.run(write())
        assert not AsyncTxCategory.objects.using(alias).exists()
        assert not stochelo.is_installed()
    finally:
        stochelo.install()


def test_aatomic_prevents_fallback_writes_from_committing_elsewhere(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        seed = await categories.acreate(slug="seed", title="original")
        with pytest.raises(NotSupportedError, match="aatomic"):
            async with stochelo.aatomic(using=alias):
                await categories.acreate(slug="native", title="transactional")
                await categories.extra(where=["1=1"]).filter(pk=seed.pk).aupdate(title="escaped")
        assert await categories.acount() == 1
        assert (await categories.aget(pk=seed.pk)).title == "original"
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_guards_signal_fallbacks_for_queryset_and_model(pg_aliases):
    alias = pg_aliases["uni"]
    saved = []

    def record_save(sender, instance, **kwargs):
        saved.append(instance.slug)

    async def _run():
        pre_save.connect(record_save, sender=AsyncTxCategory)
        try:
            async with stochelo.aatomic(using=alias):
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await AsyncTxCategory.objects.using(alias).acreate(slug="direct", title="direct")
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await AsyncTxCategory(slug="model", title="model").asave(using=alias)
                assert saved == []
                await AsyncTxCategory.objects.using(pg_aliases["aux"]).acreate(slug="other", title="other")
            await AsyncTxCategory.objects.using(alias).acreate(slug="outside", title="outside")
            assert saved == ["other", "outside"]
        finally:
            pre_save.disconnect(record_save, sender=AsyncTxCategory)
        assert await AsyncTxCategory.objects.using(alias).acount() == 2

    asyncio.run(_run())


@pytest.mark.parametrize("sync_parent", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_standalone_async_prefetch_respects_transactions(pg_aliases, sync_parent, explicit):
    from django.db.models import Prefetch, aprefetch_related_objects

    alias, other = pg_aliases["uni"], pg_aliases["aux"]
    categories = AsyncTxCategory.objects.using(alias)
    category = categories.create(slug="a", title="committed")
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.create(code="a", category=category, created_at=_base_dt())
    sample = accounts.using(other if explicit else alias).get()
    cached = accounts.select_related("category").get()
    lookup = Prefetch("category", queryset=categories) if explicit else "category"

    async def read():
        await categories.aupdate(title="pending")
        await aprefetch_related_objects([cached], lookup)
        assert cached.category.title == "committed"
        with pytest.raises(NotSupportedError, match="prefetch_related"):
            await aprefetch_related_objects([sample], lookup)
        assert "category" not in sample._state.fields_cache
        independent = Prefetch("category", queryset=categories.using(other))
        await aprefetch_related_objects([sample], independent)
        assert (sample.category.title, sample.category._state.db) == ("committed", other)

    async def in_transaction():
        async with stochelo.aatomic(using=alias):
            await read()

    if sync_parent:
        with transaction.atomic(using=alias):
            asyncio.run(read())
            fresh = accounts.get()
            async_to_sync(aprefetch_related_objects)([fresh], lookup)
            assert fresh.category.title == "pending"
    else:
        asyncio.run(in_transaction())


@pytest.mark.parametrize("sync_parent", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_prefetch_fallback_checks_related_alias(pg_aliases, sync_parent, nested):
    from django.db.models import Prefetch

    alias, other = pg_aliases["uni"], pg_aliases["aux"]
    category = AsyncTxCategory.objects.using(alias).create(slug="a", title="committed")
    account = AsyncTxAccount.objects.using(alias).create(
        code="account", category=category, created_at=_base_dt(1)
    )
    account.tags.add(AsyncTxTag.objects.using(alias).create(code="tag", label="committed"))

    async def read():
        tags = AsyncTxTag.objects.using(alias)
        await tags.aupdate(label="pending")
        related = Prefetch("tags", queryset=tags.extra(where=["1=1"]))
        accounts = AsyncTxAccount.objects.using(other).prefetch_related(related)
        if nested:
            rows = AsyncTxCategory.objects.using(other).extra(where=["1=1"]).prefetch_related(
                Prefetch("accounts", queryset=accounts, to_attr="loaded")
            )
        else:
            rows = accounts
        assert await rows.acount() == 1
        with pytest.raises(NotSupportedError, match="prefetch_related"):
            await stochelo.alist(rows)
        with pytest.raises(NotSupportedError, match="prefetch_related"):
            _ = [row async for row in rows.aiterator()]
        assert (await tags.aget()).label == "pending"
        assert (await tags.using(other).aget()).label == "committed"

    async def in_transaction():
        async with stochelo.aatomic(using=alias):
            await read()

    if sync_parent:
        with transaction.atomic(using=alias):
            asyncio.run(read())
    else:
        asyncio.run(in_transaction())


@pytest.mark.parametrize("method", ["aupdate", "abulk_update"])
@pytest.mark.parametrize("shape", ["annotate", "order"])
@pytest.mark.parametrize("reader_active", [False, True])
def test_joined_async_writes_use_the_write_transaction(
    pg_aliases, monkeypatch, method, shape, reader_active
):
    from django.db import router
    from django.db.models.expressions import RawSQL

    writer, reader = pg_aliases["uni"], pg_aliases["aux"]
    category = AsyncTxCategory.objects.using(writer).create(slug="a", title="Original")
    accounts = AsyncTxAccount.objects.using(writer)
    account = accounts.create(code="routed", balance=10, category=category, created_at=_base_dt())

    class SplitRouter:
        def db_for_read(self, model, **hints):
            return reader

        def db_for_write(self, model, **hints):
            return writer

    monkeypatch.setattr(router, "routers", [SplitRouter()])
    rows = AsyncTxAccount.objects.filter(category__slug="a")
    title = RawSQL('"stochelo_async_tx_category"."title"', (), output_field=models.CharField())
    rows = rows.annotate(category_title=title) if shape == "annotate" else rows.order_by(title)

    class Rollback(Exception):
        pass

    async def write():
        async with stochelo.aatomic(using=reader) if reader_active else nullcontext():
            with pytest.raises(Rollback):
                async with stochelo.aatomic(using=writer):
                    if method == "aupdate":
                        assert await rows.aupdate(balance=20) == 1
                    else:
                        account.balance = 20
                        assert await rows.abulk_update([account], ["balance"]) == 1
                    pending = await accounts.values_list("balance", flat=True).aget(pk=account.pk)
                    raise Rollback()
        return pending

    pending = asyncio.run(write())
    assert accounts.get(pk=account.pk).balance == 10
    assert pending == 20


@pytest.mark.parametrize("sync_parent", [False, True])
def test_prefetch_fallback_respects_instance_router(pg_aliases, monkeypatch, sync_parent):
    from django.db import router

    alias, other = pg_aliases["uni"], pg_aliases["aux"]
    category = AsyncTxCategory.objects.using(alias).create(slug="a", title="committed")
    accounts = AsyncTxAccount.objects.using(alias)
    for code in ("routed", "local"):
        accounts.create(code=code, category=category, created_at=_base_dt())

    class CategoryRouter:
        def db_for_read(self, model, instance=None, **hints):
            if model is AsyncTxCategory and isinstance(instance, AsyncTxAccount):
                return alias if instance.code == "routed" else other

    monkeypatch.setattr(router, "routers", [CategoryRouter()])

    @sync_to_async
    def open_cursors():
        with connections[other].cursor() as cursor:
            cursor.execute("SELECT name FROM pg_cursors WHERE name <> ''")
            return set(cursor.fetchall())

    async def read():
        await AsyncTxCategory.objects.using(alias).aupdate(title="pending")
        rows = accounts.using(other).extra(where=["1=1"]).prefetch_related("category")
        routed = rows.filter(code="routed")
        before = await open_cursors()
        with pytest.raises(NotSupportedError, match="prefetch_related"):
            await stochelo.alist(routed)
        with pytest.raises(NotSupportedError, match="prefetch_related"):
            _ = [row async for row in routed.aiterator(chunk_size=1)]
        assert await open_cursors() == before
        stream = rows.filter(code="local").aiterator(chunk_size=1)
        local = await anext(stream)
        assert (local.category.title, local.category._state.db) == ("committed", other)
        await stream.aclose()
        assert await open_cursors() == before

    async def in_transaction():
        async with stochelo.aatomic(using=alias):
            await read()

    if sync_parent:
        with transaction.atomic(using=alias):
            asyncio.run(read())
    else:
        asyncio.run(in_transaction())


@pytest.mark.parametrize("method", ["update", "aupdate"])
@pytest.mark.parametrize("operation", ["empty", "invalid_field", "sliced"])
def test_update_keeps_django_routing_state(pg_aliases, monkeypatch, method, operation):
    from django.db import router

    writer, reader = pg_aliases["uni"], pg_aliases["aux"]
    AsyncTxCategory.objects.using(writer).create(slug="a", title="Original")

    class SplitRouter:
        def db_for_read(self, model, **hints):
            return reader

        def db_for_write(self, model, **hints):
            return writer

    monkeypatch.setattr(router, "routers", [SplitRouter()])
    rows = AsyncTxCategory.objects.filter(slug="a")
    if operation == "sliced":
        rows = rows[:1]
    assert list(rows)[0]._state.db == reader
    update = rows.update if method == "update" else async_to_sync(rows.aupdate)
    if operation == "empty":
        assert update() == 0
        assert list(rows)[0]._state.db == writer
    elif operation == "invalid_field":
        with pytest.raises(FieldDoesNotExist):
            update(pk=42)
    else:
        with pytest.raises(TypeError, match="slice"):
            update(title="replacement")
    expected = reader if operation == "sliced" else writer
    assert list(rows.all())[0]._state.db == expected


def test_aatomic_does_not_serve_stale_fallback_reads(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await categories.acreate(slug="pending", title="pending")
            unsupported = categories.extra(where=["1=1"])
            with pytest.raises(NotSupportedError, match="aatomic"):
                await unsupported.acount()
            with pytest.raises(NotSupportedError, match="aatomic"):
                await stochelo.alist(unsupported)
            with pytest.raises(NotSupportedError, match="aatomic"):
                _ = [row async for row in unsupported.aiterator()]
            assert await categories.acount() == 1
            assert await unsupported.using(pg_aliases["aux"]).acount() == 0
        assert await unsupported.acount() == 1

    asyncio.run(_run())


@pytest.mark.parametrize("shape", ["joined", "extra"])
@pytest.mark.parametrize("empty", [False, True])
def test_afirst_uses_ordered_cache_before_preparing_query(pg_aliases, shape, empty):
    from django.db.models.expressions import RawSQL

    alias = pg_aliases["uni"]
    category = AsyncTxCategory.objects.using(alias).create(slug="a", title="A")
    accounts = AsyncTxAccount.objects.using(alias)
    account = accounts.create(code="cached", balance=10, category=category, created_at=_base_dt())
    rows = accounts.filter(balance=20 if empty else 10).order_by("pk")
    if shape == "joined":
        title = RawSQL('"stochelo_async_tx_category"."title"', (), output_field=models.CharField())
        rows = rows.filter(category__slug="a").annotate(category_title=title).prefetch_related("category")
    else:
        rows = rows.extra(where=["balance > 0"])
    cached = list(rows)
    accounts.filter(pk=account.pk).update(balance=20)

    async def read():
        async with stochelo.aatomic(using=alias):
            assert await rows.afirst() is (None if empty else cached[0])

    asyncio.run(read())


@pytest.mark.parametrize("bypass", ["disabled", "breaker"])
@pytest.mark.parametrize("method", ["alist", "iter", "pending"])
def test_async_iteration_bypass_populates_the_source_cache(pg_aliases, monkeypatch, method, bypass):
    import stochelo.patch as patch

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    rows.create(slug="first", title="first")
    query = rows.order_by("pk")
    pending = query.__aiter__() if method == "pending" else None

    async def read():
        if method == "alist":
            return await stochelo.alist(query)
        return [row async for row in (pending if pending is not None else query)]

    try:
        if bypass == "disabled":
            stochelo.set_enabled(False)
        else:
            def fail(*args, **kwargs):
                raise RuntimeError("count failed")

            stochelo.configure_fail_open(enabled=True, threshold=1, cooldown=0)
            with monkeypatch.context() as scoped:
                scoped.setattr(patch, "_execute_native_count", fail)
                assert rows.count() == 1
            assert stochelo.is_circuit_breaker_open()
        reset_async_wire_telemetry()
        saved = asyncio.run(read())
        assert get_async_wire_telemetry().async_wire_executions == 0
    finally:
        stochelo.set_enabled(True)
        stochelo.reset_circuit_breaker()
        stochelo.configure_fail_open()

    rows.create(slug="second", title="second")
    assert [row.slug for row in saved] == ["first"]
    assert query[0] is saved[0]
    assert list(query) == saved
    assert query.all().count() == 2


def test_aatomic_uncommitted_visibility_reads_prefetch_and_isolation(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        cat = await AsyncTxCategory.objects.using(alias).acreate(slug="vis", title="Visible")
        tag = await AsyncTxTag.objects.using(alias).acreate(code="t1", label="Tag 1")
        seed = await AsyncTxAccount.objects.using(alias).acreate(
            code="a-seed", balance=10, category=cat, created_at=_base_dt(1)
        )
        await sync_to_async(seed.tags.add)(tag)
        reset_async_wire_telemetry()

        async with stochelo.aatomic(using=alias):
            created = await AsyncTxAccount.objects.using(alias).acreate(
                code="a-uncommitted",
                balance=40,
                amount=Decimal("40.00"),
                category=cat,
                created_at=_base_dt(10),
            )
            await AsyncTxAccount.objects.using(alias).filter(pk=seed.pk).aupdate(balance=25)

            listed = await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
            assert [(r.code, r.balance) for r in listed] == [
                ("a-seed", 25),
                ("a-uncommitted", 40),
            ]

            iterated = [r.code async for r in AsyncTxAccount.objects.using(alias).order_by("code")]
            assert iterated == ["a-seed", "a-uncommitted"]

            streamed = [
                r.code
                async for r in AsyncTxAccount.objects.using(alias).order_by("code").aiterator()
            ]
            assert streamed == ["a-seed", "a-uncommitted"]

            got = await AsyncTxAccount.objects.using(alias).aget(code="a-uncommitted")
            assert got.id == created.id
            first = await AsyncTxAccount.objects.using(alias).order_by("code").afirst()
            last = await AsyncTxAccount.objects.using(alias).order_by("code").alast()
            assert first is not None and first.code == "a-seed"
            assert last is not None and last.code == "a-uncommitted"
            assert await AsyncTxAccount.objects.using(alias).acount() == 2
            assert await AsyncTxAccount.objects.using(alias).filter(code="a-uncommitted").aexists()
            assert await AsyncTxAccount.objects.using(alias).acontains(created)

            in_bulk = await AsyncTxAccount.objects.using(alias).ain_bulk([seed.pk, created.pk])
            assert set(in_bulk.keys()) == {seed.pk, created.pk}
            assert in_bulk[seed.pk].balance == 25

            earliest = await AsyncTxAccount.objects.using(alias).aearliest()
            latest = await AsyncTxAccount.objects.using(alias).alatest()
            assert earliest.code == "a-seed"
            assert latest.code == "a-uncommitted"

            agg = await AsyncTxAccount.objects.using(alias).aaggregate(
                total=Sum("balance"), n=Count("id")
            )
            assert agg == {"total": 65, "n": 2}

            # Prefetch inside aatomic() must execute on the same pinned tx connection
            # so uncommitted rows are visible to forward FK, reverse FK, and M2M prefetches.
            cats = await stochelo.alist(
                AsyncTxCategory.objects.using(alias).prefetch_related("accounts")
            )
            assert len(cats) == 1
            assert sorted(a.code for a in cats[0].accounts.all()) == ["a-seed", "a-uncommitted"]

            accs = await stochelo.alist(
                AsyncTxAccount.objects.using(alias)
                .prefetch_related("category", "tags")
                .order_by("code")
            )
            assert [(a.code, a.category.slug, [t.code for t in a.tags.all()]) for a in accs] == [
                ("a-seed", "vis", ["t1"]),
                ("a-uncommitted", "vis", []),
            ]

            # Independent connection must NOT see uncommitted writes until commit.
            def _check_outside():
                with _open_psycopg_conn() as raw_conn:
                    return raw_conn.execute(
                        "SELECT code, balance FROM stochelo_async_tx_account ORDER BY code"
                    ).fetchall()

            outside_before = await asyncio.to_thread(_check_outside)
            assert outside_before == [("a-seed", 10)]

        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions > 0, snap
        assert snap.async_wire_fallbacks == 0, snap

        with _open_psycopg_conn() as raw_conn:
            outside_after = raw_conn.execute(
                "SELECT code, balance FROM stochelo_async_tx_account ORDER BY code"
            ).fetchall()
        assert outside_after == [("a-seed", 25), ("a-uncommitted", 40)]

    asyncio.run(_run())


def test_aatomic_nested_savepoint_true_and_false(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        reset_async_wire_telemetry()

        # savepoint=True recovers from both Python exceptions and DB IntegrityError
        async with stochelo.aatomic(using=alias):
            await AsyncTxAccount.objects.using(alias).acreate(
                code="outer-ok", balance=10, created_at=_base_dt(1)
            )
            with pytest.raises(ValueError, match="inner-python-err"):
                async with stochelo.aatomic(using=alias, savepoint=True):
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code="inner-rb-1", balance=20, created_at=_base_dt(2)
                    )
                    raise ValueError("inner-python-err")

            with pytest.raises(IntegrityError):
                async with stochelo.aatomic(using=alias, savepoint=True):
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code="inner-rb-2", balance=30, created_at=_base_dt(3)
                    )
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code="outer-ok", balance=99, created_at=_base_dt(4)
                    )

            async with stochelo.aatomic(using=alias, savepoint=True):
                await AsyncTxAccount.objects.using(alias).acreate(
                    code="inner-commit", balance=40, created_at=_base_dt(5)
                )

        rows = await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        assert [(r.code, r.balance) for r in rows] == [
            ("inner-commit", 40),
            ("outer-ok", 10),
        ]

        # savepoint=False: inner exception marks outer transaction for rollback
        async with stochelo.aatomic(using=alias):
            await AsyncTxAccount.objects.using(alias).acreate(
                code="outer-doomed", balance=100, created_at=_base_dt(6)
            )
            with pytest.raises(RuntimeError, match="no-sp-boom"):
                async with stochelo.aatomic(using=alias, savepoint=False):
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code="inner-doomed", balance=200, created_at=_base_dt(7)
                    )
                    raise RuntimeError("no-sp-boom")

            # Querying after catching an error from savepoint=False must raise TransactionManagementError
            with pytest.raises(TransactionManagementError):
                await AsyncTxAccount.objects.using(alias).acount()

        # Both outer-doomed and inner-doomed were rolled back when outer exited
        codes = [
            r.code
            for r in await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        ]
        assert codes == ["inner-commit", "outer-ok"]

        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions > 0, snap
        assert snap.async_wire_fallbacks == 0, snap
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
@pytest.mark.parametrize("operation", ["read", "bulk"])
def test_aatomic_aborted_statement(pg_aliases, backend, operation):
    from django.db import InternalError
    from django.db.models.expressions import RawSQL

    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="a", title="pending")
            with pytest.raises(InternalError) as release:
                async with stochelo.aatomic(using=alias):
                    await rows.aupdate(title="inner")
                    if operation == "read":
                        with pytest.raises(DataError):
                            await stochelo.alist(rows.annotate(bad=RawSQL("1/0", [])))
                    else:
                        with pytest.raises(IntegrityError):
                            await rows.abulk_create([AsyncTxCategory(slug="a", title="duplicate")])
                    with pytest.raises(InternalError) as follow_up:
                        await rows.acount()
                    assert follow_up.value.__cause__.sqlstate == "25P02"
                    with pytest.raises(InternalError) as nested:
                        async with stochelo.aatomic(using=alias):
                            pytest.fail("PostgreSQL cannot open this savepoint")
                    assert nested.value.__cause__.sqlstate == "25P02"
            assert release.value.__cause__.sqlstate == "25P02"
            assert (await rows.aget()).title == "pending"

    asyncio.run(write())
    assert rows.get().title == "pending"


def test_aatomic_caught_integrity_error_preserves_outer_writes(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await categories.acreate(slug="before", title="keep")
            async with stochelo.aatomic(using=alias):
                await categories.acreate(slug="inner", title="discard")
                with pytest.raises(IntegrityError):
                    await categories.acreate(slug="before", title="duplicate")
            await categories.acreate(slug="after", title="keep")
        assert await stochelo.alist(categories.order_by("slug").values_list("slug", flat=True)) == [
            "after", "before"
        ]
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("backend", ["uni", "stock"])
@pytest.mark.parametrize("savepoint", [True, False])
@pytest.mark.parametrize("force", [True, False])
@pytest.mark.parametrize("pk", [None, 99])
def test_aatomic_caught_save_error(pg_aliases, backend, savepoint, force, pk):
    alias = pg_aliases[backend]
    categories = AsyncTxCategory.objects.using(alias)
    options = {"force_update": True} if force else {"update_fields": ["title"]}
    error = ValueError if pk is None else AsyncTxCategory.NotUpdated

    async def save():
        async with stochelo.aatomic(using=alias):
            await categories.acreate(slug="outer", title="before")
            async with stochelo.aatomic(using=alias, savepoint=savepoint):
                await categories.acreate(slug="inner", title="discard")
                with pytest.raises(error):
                    await AsyncTxCategory(pk=pk, title="missing").asave(using=alias, **options)
                with pytest.raises(TransactionManagementError):
                    await categories.acount()
            if savepoint:
                assert await categories.acount() == 1
            else:
                with pytest.raises(TransactionManagementError):
                    await categories.acount()

    asyncio.run(save())
    assert list(categories.values_list("slug", flat=True)) == (["outer"] if savepoint else [])


def test_caught_async_save_error_in_sync_transaction(pg_aliases):
    alias = pg_aliases["uni"]
    categories = AsyncTxCategory.objects.using(alias)
    with transaction.atomic(using=alias):
        categories.create(slug="before", title="discard")
        missing = AsyncTxCategory(pk=99, title="missing")
        with pytest.raises(AsyncTxCategory.NotUpdated) as error:
            async_to_sync(missing.asave)(using=alias, force_update=True)
        with pytest.raises(TransactionManagementError) as broken:
            categories.count()
        assert broken.value.__cause__ is error.value
    assert not categories.exists()


@pytest.mark.parametrize("backend", ["uni", "pgbouncer"])
def test_aatomic_broken_transaction_allows_empty_querysets(pg_aliases, backend):
    alias = pg_aliases[backend]
    rows = AsyncTxCategory.objects.using(alias)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="a", title="pending")
            async with stochelo.aatomic(using=alias):
                with pytest.raises(IntegrityError) as duplicate:
                    await rows.acreate(slug="a", title="duplicate")
                empty = rows.filter(pk__in=[])
                assert not await empty.aexists()
                assert await rows.none().acount() == 0
                assert await stochelo.alist(rows[:0]) == []
                assert await empty.aupdate(title="unused") == 0
                assert await rows.none().adelete() == (0, {})
                with pytest.raises(AsyncTxCategory.DoesNotExist):
                    await empty.aget()
                with pytest.raises(TransactionManagementError) as blocked:
                    await rows.aupdate(title="blocked")
                assert blocked.value.__cause__ is duplicate.value
                with pytest.raises(TransactionManagementError) as follow_up:
                    await rows.acount()
                assert follow_up.value.__cause__ is blocked.value
            assert (await rows.aget()).title == "pending"

    asyncio.run(write())
    assert rows.get().title == "pending"


@pytest.mark.parametrize("savepoint", [True, False])
def test_aatomic_caught_database_error_blocks_queries_until_rollback(pg_aliases, savepoint):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await categories.acreate(slug="outer", title="outer")
            async with stochelo.aatomic(using=alias, savepoint=savepoint):
                with pytest.raises(IntegrityError):
                    await categories.acreate(slug="outer", title="duplicate")
                with pytest.raises(TransactionManagementError):
                    await categories.acount()
                async with stochelo.aatomic(using=alias):
                    with pytest.raises(TransactionManagementError):
                        await categories.acreate(slug="invalid", title="invalid")
            if savepoint:
                assert await categories.acount() == 1
            else:
                with pytest.raises(TransactionManagementError):
                    await categories.acount()
        assert await categories.acount() == int(savepoint)
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_decorator_forms(pg_aliases):
    alias = pg_aliases["uni"]

    @stochelo.aatomic(using=alias)
    async def create_pair(prefix: str, should_fail: bool = False):
        await AsyncTxAccount.objects.using(alias).acreate(
            code=f"{prefix}-1", balance=1, created_at=_base_dt(1)
        )
        await AsyncTxAccount.objects.using(alias).acreate(
            code=f"{prefix}-2", balance=2, created_at=_base_dt(2)
        )
        if should_fail:
            raise RuntimeError("decorator-rollback")
        return prefix

    async def _run():
        res = await asyncio.gather(
            create_pair("dec-a"),
            create_pair("dec-b"),
            create_pair("dec-c", should_fail=True),
            return_exceptions=True,
        )
        assert res[0] == "dec-a"
        assert res[1] == "dec-b"
        assert isinstance(res[2], RuntimeError)

        codes = [
            r.code
            for r in await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        ]
        assert codes == ["dec-a-1", "dec-a-2", "dec-b-1", "dec-b-2"]

        # Bare @stochelo.aatomic form (default alias) resolves AsyncAtomic cleanly
        @stochelo.aatomic
        async def bare_fn():
            return "ok"

        assert inspect.iscoroutinefunction(bare_fn)
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("method", ["get", "aget"])
@pytest.mark.parametrize("combined", [False, True])
def test_sliced_get_limits_locked_rows(pg_aliases, method, combined):
    from django.db.models.query import MAX_GET_RESULTS

    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    size = MAX_GET_RESULTS + 5
    accounts.bulk_create([
        AsyncTxAccount(code=str(i), balance=i, created_at=_base_dt()) for i in range(size)
    ])
    if combined:
        rows = accounts.filter(balance__lt=2).union(accounts.filter(balance__gte=2))
    else:
        rows = accounts.select_for_update()
    rows = rows.order_by("balance")[1:]

    def verify(error):
        if not combined:
            with _open_psycopg_conn() as observer:
                unlocked = observer.execute(
                    "SELECT balance FROM stochelo_async_tx_account ORDER BY balance FOR UPDATE SKIP LOCKED"
                )
                assert [row[0] for row in unlocked] == list(range(MAX_GET_RESULTS + 1, size))
        assert f"more than {MAX_GET_RESULTS - 1}" in str(error)

    async def read():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(AsyncTxAccount.MultipleObjectsReturned) as exc:
                await rows.aget()
            verify(exc.value)
            assert (await rows[:1].aget()).balance == 1

    if method == "aget":
        asyncio.run(read())
    else:
        with transaction.atomic(using=alias):
            with pytest.raises(AsyncTxAccount.MultipleObjectsReturned) as exc:
                rows.get()
            verify(exc.value)
            assert rows[:1].get().balance == 1


@pytest.mark.parametrize("sync_parent", [False, True])
@pytest.mark.parametrize("buffered", [False, True])
def test_aiterator_locks_only_fetched_batches(pg_aliases, sync_parent, buffered, monkeypatch):
    alias = pg_aliases["uni"]
    monkeypatch.setitem(connections[alias].settings_dict, "DISABLE_SERVER_SIDE_CURSORS", buffered)
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.bulk_create([AsyncTxAccount(code=c, created_at=_base_dt()) for c in "abcd"])

    with _open_psycopg_conn() as observer:
        observer.autocommit = True

        def available():
            return [
                row[0]
                for row in observer.execute(
                    "SELECT code FROM stochelo_async_tx_account ORDER BY code FOR UPDATE SKIP LOCKED"
                )
            ]

        async def iterate():
            locked = accounts.order_by("code").select_for_update(skip_locked=True)
            stream = locked.aiterator(chunk_size=2)
            try:
                assert (await anext(stream)).code == "a"
                assert available() == ([] if buffered else ["c", "d"])
                assert (await anext(stream)).code == "b"
            finally:
                await stream.aclose()
            assert available() == ([] if buffered else ["c", "d"])
            assert await accounts.acount() == 4

        async def in_transaction():
            async with stochelo.aatomic(using=alias):
                await iterate()

        if sync_parent:
            with transaction.atomic(using=alias):
                async_to_sync(iterate)()
                with connections[alias].cursor() as cursor:
                    cursor.execute("SELECT name FROM pg_cursors WHERE name <> '' AND NOT is_holdable")
                    assert cursor.fetchall() == []
        else:
            asyncio.run(in_transaction())
        assert available() == list("abcd")


@pytest.mark.parametrize("kind", ["array", "range", "json"])
@pytest.mark.parametrize("mode", ["sync", "async", "atomic"])
@isolate_apps()
def test_pg_prepared_writes_follow_column_type_change(pg_aliases, kind, mode):
    from django.contrib.postgres.fields import ArrayField, IntegerRangeField
    from psycopg.types.range import Range

    alias = pg_aliases["uni"]

    class Before(models.Model):
        value = models.CharField(max_length=20)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_changed_input"

    class After(models.Model):
        if kind == "range":
            value = IntegerRangeField(null=True)
        else:
            value = ArrayField(
                models.IntegerField() if kind == "array" else models.JSONField(), null=True
            )

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_changed_input"

    def insert(model, value):
        rows = model.objects.using(alias)

        async def write():
            async with stochelo.aatomic(using=alias) if mode == "atomic" else nullcontext():
                return await rows.acreate(value=value)

        return rows.create(value=value) if mode == "sync" else asyncio.run(write())

    close_async_wire_pools()
    with _open_psycopg_conn() as conn:
        conn.autocommit = True
        conn.execute(
            "CREATE TABLE stochelo_changed_input "
            "(id bigserial PRIMARY KEY, value varchar(20), writer integer DEFAULT pg_backend_pid())"
        )
        try:
            assert insert(Before, "one").pk == 1
            if kind == "array":
                conn.execute(
                    "ALTER TABLE stochelo_changed_input ALTER COLUMN value TYPE integer[] "
                    "USING ARRAY[length(value)]"
                )
                first, second = [3], [7, 8]
            elif kind == "json":
                conn.execute(
                    "ALTER TABLE stochelo_changed_input ALTER COLUMN value TYPE jsonb[] "
                    "USING ARRAY[to_jsonb(value)]"
                )
                first, second = ["one"], [{"k": 7}]
            else:
                conn.execute(
                    "ALTER TABLE stochelo_changed_input ALTER COLUMN value TYPE int4range "
                    "USING int4range(0, length(value))"
                )
                first, second = Range(0, 3), Range(7, 9)
            assert insert(After, None).pk == 2
            assert insert(After, second).pk == 3
            rows = conn.execute("SELECT value, writer FROM stochelo_changed_input ORDER BY id").fetchall()
            assert [value for value, _ in rows] == [first, None, second]
            assert len({writer for _, writer in rows}) == 1
        finally:
            conn.execute("DROP TABLE stochelo_changed_input")
            close_async_wire_pools()


@pytest.mark.parametrize("nested", [False, True])
@isolate_apps()
def test_aatomic_evicts_stale_plan_after_rollback(pg_aliases, nested):
    alias = pg_aliases["uni"]

    class Result(models.Model):
        code = models.CharField(max_length=12)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_async_tx_result"

    async def read():
        async with stochelo.aatomic(using=alias):
            row = await Result.objects.using(alias).aget()
            return row.pk, row.code

    async def recover():
        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            with pytest.raises(NotSupportedError) as caught:
                await read()
            assert caught.value.__cause__.sqlstate == "0A000"
            return await read()

    close_async_wire_pools()
    with _open_psycopg_conn() as conn:
        conn.autocommit = True
        conn.execute(
            "CREATE VIEW stochelo_async_tx_result AS SELECT pg_backend_pid() AS id, 'a'::text AS code"
        )
        try:
            pid, code = asyncio.run(read())
            assert code == "a"
            conn.execute("DROP VIEW stochelo_async_tx_result")
            conn.execute(
                "CREATE VIEW stochelo_async_tx_result AS SELECT pg_backend_pid() AS id, 'b'::varchar(12) AS code"
            )
            assert asyncio.run(recover()) == (pid, "b")
        finally:
            conn.execute("DROP VIEW IF EXISTS stochelo_async_tx_result")
            close_async_wire_pools()


def test_aiterator_nowait_fails_on_the_conflicting_batch(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.bulk_create([AsyncTxAccount(code=c, created_at=_base_dt()) for c in "ab"])

    async def iterate():
        async with stochelo.aatomic(using=alias):
            locked = accounts.order_by("code").select_for_update(nowait=True).values("code")
            stream = locked.aiterator(chunk_size=1)
            assert await anext(stream) == {"code": "a"}
            with pytest.raises(OperationalError, match="could not obtain lock"):
                await anext(stream)

    with _open_psycopg_conn() as holder:
        holder.execute("SELECT id FROM stochelo_async_tx_account WHERE code = 'b' FOR UPDATE")
        asyncio.run(iterate())


def test_aiterator_closes_after_savepoint_rollback_without_caching_cursor_names(pg_aliases):
    alias = pg_aliases["uni"]
    accounts = AsyncTxAccount.objects.using(alias)
    accounts.create(code="a", created_at=_base_dt())

    async def iterate():
        async with stochelo.aatomic(using=alias) as state:
            locked = accounts.select_for_update()
            stream = locked.aiterator(chunk_size=1)
            with pytest.raises(ValueError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    assert (await anext(stream)).code == "a"
                    raise ValueError("undo")
            await stream.aclose()
            assert [x.code async for x in locked.aiterator(chunk_size=1)] == ["a"]
            warmed = state.tx.cached_stmt_count
            assert [x.code async for x in locked.aiterator(chunk_size=1)] == ["a"]
            assert state.tx.cached_stmt_count == warmed

    asyncio.run(iterate())


@pytest.mark.parametrize("backend", ["uni", "stock", "pgbouncer"])
@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
def test_async_joined_upsert(pg_aliases, backend, method):
    alias = pg_aliases[backend]
    aux = pg_aliases["aux"]
    accounts = AsyncTxAccount.objects.using(alias)
    tag = AsyncTxTag.objects.using(alias).create(code="x", label="selected")
    match = accounts.create(code="match", note="old", created_at=_base_dt())
    match.tags.add(tag)
    other = accounts.create(code="other", note="other", created_at=_base_dt())
    through = AsyncTxAccount.tags.through
    updating = method == "aupdate_or_create"

    async def write():
        async with stochelo.aatomic(using=alias):
            rows = accounts.filter(tags__label="selected")
            upsert = getattr(rows, method)
            defaults = {"created_at": _base_dt(), "note": "new"}
            obj, created = await upsert(code="match", defaults=defaults)
            assert not created and obj.pk == match.pk
            assert obj.note == ("new" if updating else "old")
            async with stochelo.aatomic(using=aux):
                for model in (AsyncTxAccount, through, AsyncTxTag):
                    unlocked = model.objects.using(aux).select_for_update(skip_locked=True)
                    if model is AsyncTxAccount:
                        unlocked = unlocked.filter(pk=match.pk)
                    assert bool([row async for row in unlocked]) is not updating
            with pytest.raises(IntegrityError):
                await upsert(code="other", defaults=defaults)
            assert (await accounts.aget(pk=other.pk)).note == "other"
            obj, created = await upsert(code="missing", defaults=defaults)
            assert created and obj.note == "new"
            assert not await rows.filter(pk=obj.pk).aexists()

    asyncio.run(write())
    assert accounts.get(pk=match.pk).note == ("new" if updating else "old")
    assert accounts.get(pk=other.pk).note == "other"
    assert accounts.count() == 3
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize("cross_alias", [False, True])
def test_async_prefetch_locks_only_available_related_rows(pg_aliases, many, cross_alias):
    from django.db.models import Prefetch

    alias = pg_aliases["uni"]
    parent_alias = pg_aliases["aux"] if cross_alias else alias
    category = AsyncTxCategory.objects.using(alias).create(slug="a", title="category")
    accounts = AsyncTxAccount.objects.using(alias)
    first, second = accounts.bulk_create([
        AsyncTxAccount(code=code, category=category, created_at=_base_dt()) for code in "ab"
    ])
    parent = category
    if many:
        parent = AsyncTxTag.objects.using(alias).create(code="tag", label="tag")
        parent.accounts.add(first, second)

    with _open_psycopg_conn() as peer:
        peer.execute("SELECT id FROM stochelo_async_tx_account WHERE code = 'a' FOR UPDATE")

        def available():
            return peer.execute(
                "SELECT code FROM stochelo_async_tx_account ORDER BY code FOR UPDATE SKIP LOCKED"
            ).fetchall()

        async def read():
            async with stochelo.aatomic(using=alias):
                locked = accounts.select_for_update(skip_locked=True, of=("self",))
                rows = type(parent).objects.using(parent_alias).prefetch_related(
                    Prefetch("accounts", queryset=locked, to_attr="ready")
                )
                selected = await rows.aget(pk=parent.pk)
                assert selected.ready == [second]
                assert available() == [("a",)]

        asyncio.run(read())
        assert available() == [("a",), ("b",)]


def test_aatomic_select_for_update_locks_nowait_skip_locked_of_and_outside_error(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        cat = await AsyncTxCategory.objects.using(alias).acreate(slug="lock-cat", title="LockCat")
        a1 = await AsyncTxAccount.objects.using(alias).acreate(
            code="lock-1", balance=100, category=cat, created_at=_base_dt(1)
        )
        a2 = await AsyncTxAccount.objects.using(alias).acreate(
            code="lock-2", balance=200, category=cat, created_at=_base_dt(2)
        )

        # Outside aatomic() and atomic(), select_for_update() MUST raise TransactionManagementError
        # with async_wire_executions == 0.
        reset_async_wire_telemetry()
        with pytest.raises(TransactionManagementError):
            await AsyncTxAccount.objects.using(alias).select_for_update(nowait=True).aget(pk=a1.pk)
        snap_out = get_async_wire_telemetry()
        assert snap_out.async_wire_executions == 0, snap_out

        # Explicit select_for_update().aupdate_or_create() outside atomic falls back safely
        reset_async_wire_telemetry()
        uoc_obj, uoc_new = (
            await AsyncTxAccount.objects.using(alias)
            .select_for_update()
            .aupdate_or_create(code="lock-1", defaults={"note": "sfu-uoc"})
        )
        assert uoc_new is False and uoc_obj.note == "sfu-uoc"
        snap_uoc = get_async_wire_telemetry()
        assert snap_uoc.async_wire_executions == 0, snap_uoc
        assert snap_uoc.fallback_reasons.get("unsupported_upsert_plan", 0) >= 1, snap_uoc

        # Inside aatomic(): acquires an active PostgreSQL row lock on a1
        reset_async_wire_telemetry()
        lock_acquired = asyncio.Event()
        contender_done = asyncio.Event()
        contender_errors: list[BaseException] = []
        skipped_codes: list[str] = []

        async def _holder():
            async with stochelo.aatomic(using=alias):
                locked = (
                    await AsyncTxAccount.objects.using(alias)
                    .select_for_update(nowait=True)
                    .aget(pk=a1.pk)
                )
                assert locked.code == "lock-1"
                lock_acquired.set()
                await contender_done.wait()
                await AsyncTxAccount.objects.using(alias).filter(pk=a1.pk).aupdate(balance=111)

        async def _contender():
            await lock_acquired.wait()
            # Independent psycopg connection confirms row lock with 55P03 LockNotAvailable
            def _probe_raw_lock():
                with _open_psycopg_conn() as raw_conn:
                    with raw_conn.transaction():
                        raw_conn.execute(
                            "SELECT id FROM stochelo_async_tx_account WHERE id = %s FOR UPDATE NOWAIT",
                            (a1.pk,),
                        )

            with pytest.raises(psycopg.errors.LockNotAvailable) as raw_exc:
                await asyncio.to_thread(_probe_raw_lock)
            assert raw_exc.value.sqlstate == "55P03"

            # Independent aatomic() task also gets OperationalError wrapping LockNotAvailable (55P03)
            try:
                async with stochelo.aatomic(using=alias):
                    await (
                        AsyncTxAccount.objects.using(alias)
                        .select_for_update(nowait=True)
                        .aget(pk=a1.pk)
                    )
            except OperationalError as err:
                contender_errors.append(err)

            # skip_locked=True skips lock-1 and returns only lock-2
            async with stochelo.aatomic(using=alias):
                free_rows = await stochelo.alist(
                    AsyncTxAccount.objects.using(alias)
                    .select_for_update(skip_locked=True)
                    .order_by("code")
                )
                skipped_codes.extend(r.code for r in free_rows)

            contender_done.set()

        await asyncio.gather(_holder(), _contender())

        assert len(contender_errors) == 1
        assert isinstance(contender_errors[0].__cause__, psycopg.errors.LockNotAvailable)
        assert contender_errors[0].__cause__.sqlstate == "55P03"
        assert skipped_codes == ["lock-2"]

        # select_for_update(of=("self",)) with select_related("category") on nullable FK
        # locks only the account row and avoids PostgreSQL's nullable outer-join restriction
        async with stochelo.aatomic(using=alias):
            joined = (
                await AsyncTxAccount.objects.using(alias)
                .select_related("category")
                .select_for_update(nowait=True, of=("self",))
                .aget(pk=a2.pk)
            )
            assert joined.category.slug == "lock-cat"

        refreshed = await AsyncTxAccount.objects.using(alias).aget(pk=a1.pk)
        assert refreshed.balance == 111

        snap_in = get_async_wire_telemetry()
        assert snap_in.async_wire_executions > 0, snap_in
        assert snap_in.async_wire_fallbacks == 0, snap_in
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_overlapping_siblings_cannot_rollback_each_others_writes(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        entered = asyncio.Event()
        attempted = asyncio.Event()
        rolled_back = asyncio.Event()

        async def rollback_first():
            try:
                async with stochelo.aatomic(using=alias):
                    await categories.acreate(slug="first", title="roll back")
                    entered.set()
                    await attempted.wait()
                    raise ValueError("roll back first")
            except ValueError:
                pass
            finally:
                entered.set()
                rolled_back.set()

        async def overlap():
            await entered.wait()
            try:
                async with stochelo.aatomic(using=alias):
                    await categories.acreate(slug="second", title="commit")
                    attempted.set()
                    await rolled_back.wait()
            finally:
                attempted.set()

        async with stochelo.aatomic(using=alias):
            results = await asyncio.gather(rollback_first(), overlap(), return_exceptions=True)
            assert await categories.acount() == 0
            assert results[0] is None
            assert isinstance(results[1], TransactionManagementError)
            async with stochelo.aatomic(using=alias):
                await categories.acreate(slug="second", title="commit")
                assert await asyncio.gather(categories.acount(), categories.aexists()) == [1, True]
        assert await stochelo.alist(categories.values_list("slug", flat=True)) == ["second"]
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_rejects_queries_from_outside_the_current_savepoint(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        entered = asyncio.Event()
        leave = asyncio.Event()

        async def nested():
            async with stochelo.aatomic(using=alias):
                await categories.acreate(slug="nested", title="commit")
                entered.set()
                await leave.wait()

        async with stochelo.aatomic(using=alias):
            child = asyncio.create_task(nested())
            child.add_done_callback(lambda _: entered.set())
            await entered.wait()
            try:
                with pytest.raises(TransactionManagementError):
                    await categories.acreate(slug="sibling", title="outside savepoint")
            finally:
                leave.set()
                await child
            assert await categories.acount() == 1
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("eager", [False, True])
@pytest.mark.parametrize("close", [False, True])
def test_cancelled_generator_completion_rolls_back(pg_aliases, eager, close):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)

    async def stream():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="discard", title="discard")
            yield 1

    async def scenario():
        if eager:
            asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        async with stochelo.aatomic(using=alias) if close else nullcontext():
            generator = stream()
            assert await anext(generator) == 1
            finish = asyncio.create_task(generator.aclose() if close else generator.asend(None))
            await asyncio.sleep(0)
            assert finish.cancel()
            with pytest.raises(asyncio.CancelledError):
                await finish
            if close:
                await rows.acreate(slug="kept", title="kept")

    asyncio.run(scenario())
    assert get_pool_stats().in_use_connections == 0
    assert list(rows.values_list("slug", flat=True)) == (["kept"] if close else [])


def test_shutdown_closes_pending_generator_transaction(pg_aliases):
    block = stochelo.aatomic(using=pg_aliases["uni"])

    async def stream():
        async with block:
            yield 1

    async def scenario():
        generator = stream()
        assert await anext(generator) == 1
        return asyncio.create_task(generator.aclose())

    close = asyncio.run(scenario())
    assert close.done()
    assert get_pool_stats().in_use_connections == 0


@pytest.mark.parametrize("eager", [False, True])
def test_generator_cleanup_uses_its_own_transaction(pg_aliases, eager):
    import contextvars

    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    block = stochelo.aatomic(using=alias)

    async def stream(slug):
        async with block:
            await rows.acreate(slug=slug, title=slug)
            yield slug

    async def consume(slug, started, first_closed):
        generator = stream(slug)
        assert await anext(generator) == slug
        await started.wait()
        if slug == "second":
            await first_closed.wait()
            assert (await rows.aget()).slug == slug
        await asyncio.create_task(generator.aclose(), context=contextvars.Context())
        if slug == "first":
            first_closed.set()
        assert await rows.acount() == 0

    async def scenario():
        if eager:
            asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        barrier = asyncio.Barrier(2)
        closed = asyncio.Event()
        await asyncio.gather(consume("first", barrier, closed), consume("second", barrier, closed))
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert not rows.exists()


@pytest.mark.parametrize("nested", [False, True])
def test_aatomic_rolls_back_an_unfinished_relationship_write(pg_aliases, monkeypatch, nested):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    account = AsyncTxAccount.objects.using(alias).create(code="a", created_at=_base_dt())
    tags = AsyncTxTag.objects.using(alias)
    old = tags.create(code="old", label="old")
    new = tags.create(code="new", label="new")
    account.tags.add(old)

    async def scenario():
        deleted = asyncio.Event()
        resume = asyncio.Event()
        execute = wire._await_tx_op

        async def pause_after_delete(tx, name, *args):
            result = await execute(tx, name, *args)
            if name == "exec_write_async" and args[0].startswith("DELETE"):
                deleted.set()
                await resume.wait()
            return result

        monkeypatch.setattr(wire, "_await_tx_op", pause_after_delete)
        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            child = None
            try:
                with pytest.raises(TransactionManagementError, match="write was still in progress"):
                    async with stochelo.aatomic(using=alias):
                        child = asyncio.create_task(account.tags.aset([new], clear=True))
                        child.add_done_callback(lambda _: deleted.set())
                        await deleted.wait()
                        assert not child.done()
            finally:
                resume.set()
                if child is not None:
                    outcome = await asyncio.gather(child, return_exceptions=True)
            assert isinstance(outcome[0], TransactionManagementError)

    asyncio.run(scenario())
    assert list(account.tags.all()) == [old]
    assert get_pool_stats().in_use_connections == 0


def test_aatomic_rolls_back_if_a_nested_task_outlives_the_outer_block(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        categories = AsyncTxCategory.objects.using(alias)
        entered = asyncio.Event()
        leave = asyncio.Event()

        async def nested():
            async with stochelo.aatomic(using=alias):
                await categories.acreate(slug="unfinished", title="roll back")
                entered.set()
                await leave.wait()

        try:
            with pytest.raises(TransactionManagementError):
                async with stochelo.aatomic(using=alias):
                    child = asyncio.create_task(nested())
                    child.add_done_callback(lambda _: entered.set())
                    await entered.wait()
        finally:
            leave.set()
            outcome = await asyncio.gather(child, return_exceptions=True)
        assert isinstance(outcome[0], TransactionManagementError)
        assert await categories.acount() == 0
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_concurrent_8_tasks_strict_isolation(pg_aliases):
    alias = pg_aliases["uni"]

    async def _run():
        reset_async_wire_telemetry()
        entered_barrier = asyncio.Event()
        verified_barrier = asyncio.Event()
        entered = 0
        verified = 0

        async def _worker(idx: int):
            nonlocal entered, verified
            should_commit = idx % 2 == 0
            try:
                async with stochelo.aatomic(using=alias):
                    await AsyncTxAccount.objects.using(alias).acreate(
                        code=f"iso-{idx}",
                        balance=idx * 10,
                        created_at=_base_dt(idx),
                    )
                    entered += 1
                    if entered == 8:
                        entered_barrier.set()
                    await entered_barrier.wait()

                    # Every task sees ONLY its own uncommitted row before any task commits
                    visible = await stochelo.alist(
                        AsyncTxAccount.objects.using(alias).order_by("code")
                    )
                    assert [r.code for r in visible] == [f"iso-{idx}"], (
                        idx,
                        [r.code for r in visible],
                    )
                    verified += 1
                    if verified == 8:
                        verified_barrier.set()
                    await verified_barrier.wait()
                    if not should_commit:
                        raise RuntimeError(f"rollback-{idx}")
            except RuntimeError:
                assert not should_commit

        await asyncio.gather(*(_worker(i) for i in range(8)))

        committed = [
            (r.code, r.balance)
            for r in await stochelo.alist(AsyncTxAccount.objects.using(alias).order_by("code"))
        ]
        assert committed == [
            ("iso-0", 0),
            ("iso-2", 20),
            ("iso-4", 40),
            ("iso-6", 60),
        ]

        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions > 0, snap
        assert snap.async_wire_fallbacks == 0, snap
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


async def _wait_for_blocked_query(blocker):
    while not blocker.execute(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    ).fetchone()[0]:
        await asyncio.sleep(0.001)


@pytest.mark.parametrize("nested", [False, True])
def test_cancelling_queued_read_keeps_transaction(pg_aliases, monkeypatch, nested):
    from stochelo.async_wire import RustAsyncPgTx

    cancel_op = RustAsyncPgTx.cancel_op
    cancelled = []

    def cancel(tx, op_id):
        cancel_op(tx, op_id)
        cancelled.append(op_id)

    monkeypatch.setattr(RustAsyncPgTx, "cancel_op", cancel)
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    locked = rows.create(slug="locked", title="locked")
    events = []

    async def scenario():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="prior", title="prior")
            transaction.on_commit(lambda: events.append("prior"), using=alias)
            async with stochelo.aatomic(using=alias) if nested else nullcontext():
                active = asyncio.create_task(rows.select_for_update().aget(pk=locked.pk))
                try:
                    await asyncio.wait_for(_wait_for_blocked_query(blocker), 3)
                    queued = asyncio.create_task(rows.acount())
                    await asyncio.sleep(0)
                    assert queued.cancel("skip count")
                    assert len(cancelled) == 1
                    with pytest.raises(asyncio.CancelledError, match="skip count"):
                        await queued
                finally:
                    blocker.rollback()
                assert await active == locked
                assert await rows.acount() == 2

    with _open_psycopg_conn() as blocker:
        blocker.execute("SELECT id FROM stochelo_async_tx_category WHERE id = %s FOR UPDATE", (locked.pk,))
        asyncio.run(scenario())
    assert events == ["prior"]
    assert list(rows.values_list("slug", flat=True)) == ["locked", "prior"]
    assert get_pool_stats().in_use_connections == 0


@pytest.mark.parametrize("nested", [False, True])
def test_caught_read_cancellation_reports_broken_transaction(pg_aliases, nested):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    locked = rows.create(slug="locked", title="locked")
    events = []

    async def scenario():
        with pytest.raises(TransactionManagementError, match="connection was lost"):
            async with stochelo.aatomic(using=alias):
                await rows.acreate(slug="prior", title="prior")
                transaction.on_commit(lambda: events.append("prior"), using=alias)
                with pytest.raises(asyncio.CancelledError):
                    async with stochelo.aatomic(using=alias) if nested else nullcontext():
                        active = asyncio.create_task(rows.select_for_update().aget(pk=locked.pk))
                        try:
                            await asyncio.wait_for(_wait_for_blocked_query(blocker), 3)
                            assert active.cancel()
                            await active
                        finally:
                            blocker.rollback()
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="next", title="next")

    with _open_psycopg_conn() as blocker:
        blocker.execute("SELECT id FROM stochelo_async_tx_category WHERE id = %s FOR UPDATE", (locked.pk,))
        asyncio.run(scenario())
    assert events == []
    assert list(rows.values_list("slug", flat=True)) == ["locked", "next"]
    assert get_pool_stats().in_use_connections == 0


def test_discarded_transaction_wakes_blocked_queries(pg_aliases):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)
    locked = rows.create(slug="locked", title="locked")
    events = []
    waiting = []

    async def owner():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="discarded", title="discarded")
            transaction.on_commit(lambda: events.append("discarded"), using=alias)
            for _ in range(2):
                waiting.append(asyncio.create_task(rows.select_for_update().aget(pk=locked.pk)))
            await asyncio.sleep(0)
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            raise ValueError("abort")

    async def scenario():
        with pytest.raises(ValueError, match="abort"):
            await asyncio.create_task(owner())
        results = await asyncio.wait_for(asyncio.gather(*waiting, return_exceptions=True), 3)
        assert len(results) == 2
        assert all(isinstance(error, OperationalError) for error in results)
        async with stochelo.aatomic(using=alias):
            await rows.acreate(slug="next", title="next")

    with _open_psycopg_conn() as blocker:
        blocker.execute("SELECT id FROM stochelo_async_tx_category WHERE id = %s FOR UPDATE", (locked.pk,))
        asyncio.run(scenario())
    assert events == []
    assert list(rows.values_list("slug", flat=True)) == ["locked", "next"]
    assert get_pool_stats().in_use_connections == 0


@pytest.mark.parametrize("upsert", [False, True])
def test_aatomic_cancellation_between_queries_and_mid_io_no_slot_leak(pg_aliases, upsert):
    alias = pg_aliases["uni"]

    async def _run():
        row = await AsyncTxAccount.objects.using(alias).acreate(
            code="cancel-target", balance=10, created_at=_base_dt(0)
        )
        reset_pool_stats()

        # Case 1: Cancelled between queries inside aatomic()
        entered_1 = asyncio.Event()

        async def _task_between():
            async with stochelo.aatomic(using=alias):
                await AsyncTxAccount.objects.using(alias).acreate(
                    code="cancel-between", balance=1, created_at=_base_dt(1)
                )
                entered_1.set()
                await asyncio.sleep(30)

        t1 = asyncio.create_task(_task_between())
        await entered_1.wait()
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        assert not await AsyncTxAccount.objects.using(alias).filter(code="cancel-between").aexists()
        assert get_pool_stats().in_use_connections == 0

        # Case 2: Cancelled mid-I/O while blocked on a PostgreSQL row lock
        lock_ready = asyncio.Event()
        release_lock = asyncio.Event()
        waiter_started = asyncio.Event()

        async def _locker():
            async with stochelo.aatomic(using=alias):
                await (
                    AsyncTxAccount.objects.using(alias)
                    .select_for_update()
                    .aget(pk=row.pk)
                )
                lock_ready.set()
                await release_lock.wait()

        async def _blocked_waiter():
            await lock_ready.wait()
            async with stochelo.aatomic(using=alias):
                await AsyncTxAccount.objects.using(alias).acreate(
                    code="cancel-mid-io", balance=2, created_at=_base_dt(2)
                )
                waiter_started.set()
                # Blocks inside PostgreSQL waiting for _locker's row lock
                accounts = AsyncTxAccount.objects.using(alias)
                if upsert:
                    await accounts.aupdate_or_create(pk=row.pk, defaults={"balance": 20})
                else:
                    await accounts.select_for_update().aget(pk=row.pk)

        locker_task = asyncio.create_task(_locker())
        waiter_task = asyncio.create_task(_blocked_waiter())
        await waiter_started.wait()
        await asyncio.sleep(0.05)

        waiter_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_task

        release_lock.set()
        await locker_task

        # Uncommitted write from cancelled mid-I/O task is rolled back and zero pool slots leaked
        assert not await AsyncTxAccount.objects.using(alias).filter(code="cancel-mid-io").aexists()
        assert (await AsyncTxAccount.objects.using(alias).aget(pk=row.pk)).balance == 10
        stats = get_pool_stats()
        assert stats.in_use_connections == 0, stats

        # Pool remains completely healthy after discarding the broken cancelled connection
        async with stochelo.aatomic(using=alias):
            await AsyncTxAccount.objects.using(alias).filter(pk=row.pk).aupdate(balance=99)
        final_row = await AsyncTxAccount.objects.using(alias).aget(pk=row.pk)
        assert final_row.balance == 99
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


def test_aatomic_pgbouncer_prepare_threshold_none_and_isolation_level(pg_aliases):
    pgb = pg_aliases["pgbouncer"]
    rep = pg_aliases["repeatable"]

    async def _run():
        # PgBouncer mode (prepare_threshold=None): never prepares named statements
        async with stochelo.aatomic(using=pgb) as tx_state:
            await AsyncTxAccount.objects.using(pgb).acreate(
                code="pgb-1", balance=7, created_at=_base_dt(1)
            )
            for _ in range(5):
                got = await AsyncTxAccount.objects.using(pgb).aget(code="pgb-1")
                assert got.balance == 7
            assert tx_state.tx.cached_stmt_count == 0

        # REPEATABLE READ isolation level honored on BEGIN:
        # Once tx snapshot starts, an external committed update is invisible until tx ends.
        first_read = asyncio.Event()
        external_committed = asyncio.Event()

        async def _rr_reader():
            async with stochelo.aatomic(using=rep):
                a_before = await AsyncTxAccount.objects.using(rep).aget(code="pgb-1")
                assert a_before.balance == 7
                first_read.set()
                await external_committed.wait()
                a_after = await AsyncTxAccount.objects.using(rep).aget(code="pgb-1")
                assert a_after.balance == 7

        async def _external_writer():
            await first_read.wait()
            async with stochelo.aatomic(using=pgb):
                await AsyncTxAccount.objects.using(pgb).filter(code="pgb-1").aupdate(balance=77)
            external_committed.set()

        await asyncio.gather(_rr_reader(), _external_writer())

        final_val = await AsyncTxAccount.objects.using(rep).aget(code="pgb-1")
        assert final_val.balance == 77
        assert get_pool_stats().in_use_connections == 0

    asyncio.run(_run())


@pytest.mark.parametrize("operation", ["create", "save", "update"])
@pytest.mark.parametrize("nested", [False, True])
def test_sync_atomic_rolls_back_caught_async_write_errors(pg_aliases, operation, nested):
    alias = pg_aliases["uni"]
    rows = AsyncTxTag.objects.using(alias)
    rows.create(code="taken", label="original")
    committed = []

    async def fail():
        if operation == "create":
            await rows.acreate(code="taken", label="new")
        elif operation == "save":
            await AsyncTxTag(code="taken", label="new").asave(using=alias)
        else:
            await rows.filter(code="prior").aupdate(code="taken")

    with transaction.atomic(using=alias):
        rows.create(code="prior", label="prior")
        transaction.on_commit(lambda: committed.append("prior"), using=alias)
        with transaction.atomic(using=alias) if nested else nullcontext():
            transaction.on_commit(lambda: committed.append("scope"), using=alias)
            with pytest.raises(IntegrityError):
                asyncio.run(fail())
            assert transaction.get_rollback(using=alias)
        if nested:
            assert rows.count() == 2

    assert rows.filter(code="prior").exists() == nested
    assert committed == (["prior"] if nested else [])


def test_sync_atomic_on_rust_backend_executes_async_orm_natively(pg_aliases):
    uni = pg_aliases["uni"]

    # 1. Sync create -> async reads (alist, aget, acount, aaggregate, prefetch_related)
    #    via BOTH async_to_sync and asyncio.run, seeing uncommitted sync rows with zero fallbacks.
    cat = AsyncTxCategory.objects.using(uni).create(slug="sync-cat", title="SyncCat")
    reset_async_wire_telemetry()

    with transaction.atomic(using=uni):
        created_sync = AsyncTxAccount.objects.using(uni).create(
            code="sync-uncommitted",
            balance=123,
            category=cat,
            created_at=_base_dt(1),
        )

        async def _read_inside():
            listed = await stochelo.alist(AsyncTxAccount.objects.using(uni).order_by("code"))
            got = await AsyncTxAccount.objects.using(uni).aget(pk=created_sync.pk)
            cnt = await AsyncTxAccount.objects.using(uni).acount()
            agg = await AsyncTxAccount.objects.using(uni).aaggregate(total=Sum("balance"))
            cats = await stochelo.alist(
                AsyncTxCategory.objects.using(uni).prefetch_related("accounts")
            )
            return listed, got, cnt, agg, cats

        listed_a, got_a, cnt_a, agg_a, cats_a = async_to_sync(_read_inside)()
        assert [(r.code, r.balance) for r in listed_a] == [("sync-uncommitted", 123)]
        assert got_a.code == "sync-uncommitted"
        assert cnt_a == 1
        assert agg_a == {"total": 123}
        assert [a.code for a in cats_a[0].accounts.all()] == ["sync-uncommitted"]

        listed_b, got_b, cnt_b, agg_b, cats_b = asyncio.run(_read_inside())
        assert [(r.code, r.balance) for r in listed_b] == [("sync-uncommitted", 123)]
        assert got_b.id == created_sync.id
        assert cnt_b == 1
        assert agg_b == {"total": 123}
        assert [a.code for a in cats_b[0].accounts.all()] == ["sync-uncommitted"]

        # Async writes inside sync atomic() are visible to subsequent sync filter()
        async def _write_inside():
            await AsyncTxAccount.objects.using(uni).acreate(
                code="async-inside-sync",
                balance=456,
                category=cat,
                created_at=_base_dt(2),
            )
            await AsyncTxAccount.objects.using(uni).filter(code="sync-uncommitted").aupdate(
                balance=321
            )

        async_to_sync(_write_inside)()

        sync_rows = list(
            AsyncTxAccount.objects.using(uni).order_by("code").values_list("code", "balance")
        )
        assert sync_rows == [("async-inside-sync", 456), ("sync-uncommitted", 321)]

        # Nested sync savepoint rolls back async writes cleanly
        async def _create_nested_rb():
            await AsyncTxAccount.objects.using(uni).acreate(
                code="nested-async-rb",
                balance=999,
                category=cat,
                created_at=_base_dt(3),
            )

        with pytest.raises(ValueError, match="nested-sync-sp"):
            with transaction.atomic(using=uni):
                async_to_sync(_create_nested_rb)()
                raise ValueError("nested-sync-sp")

        assert not AsyncTxAccount.objects.using(uni).filter(code="nested-async-rb").exists()

    snap = get_async_wire_telemetry()
    assert snap.async_wire_executions > 0, snap
    assert snap.async_wire_fallbacks == 0, snap

    # Verify rollback of async writes when outer sync atomic() raises
    reset_async_wire_telemetry()

    async def _create_will_rb():
        await AsyncTxAccount.objects.using(uni).acreate(
            code="will-rollback",
            balance=888,
            category=cat,
            created_at=_base_dt(4),
        )

    with pytest.raises(RuntimeError, match="outer-sync-rb"):
        with transaction.atomic(using=uni):
            async_to_sync(_create_will_rb)()
            assert AsyncTxAccount.objects.using(uni).filter(code="will-rollback").exists()
            raise RuntimeError("outer-sync-rb")

    assert not AsyncTxAccount.objects.using(uni).filter(code="will-rollback").exists()
    snap_rb = get_async_wire_telemetry()
    assert snap_rb.async_wire_executions > 0, snap_rb
    assert snap_rb.async_wire_fallbacks == 0, snap_rb

    # Manual autocommit=False on stochelo.backends.postgresql also routes via RustPgSession
    # and honors transaction.rollback()
    reset_async_wire_telemetry()
    transaction.set_autocommit(False, using=uni)
    try:

        async def _manual_tx_ops():
            obj = await AsyncTxAccount.objects.using(uni).acreate(
                code="manual-no-ac",
                balance=77,
                category=cat,
                created_at=_base_dt(5),
            )
            got = await AsyncTxAccount.objects.using(uni).aget(pk=obj.pk)
            assert got.balance == 77

        async_to_sync(_manual_tx_ops)()
        snap_ac = get_async_wire_telemetry()
        assert snap_ac.async_wire_executions >= 2, snap_ac
        assert snap_ac.async_wire_fallbacks == 0, snap_ac
        transaction.rollback(using=uni)
    finally:
        transaction.set_autocommit(True, using=uni)
    assert not AsyncTxAccount.objects.using(uni).filter(code="manual-no-ac").exists()


@pytest.mark.parametrize("lookup", ["plain", "locked", "annotated"])
@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
def test_async_upserts_reuse_sync_transaction(pg_aliases, method, lookup):
    alias = pg_aliases["uni"]
    rows = AsyncTxCategory.objects.using(alias)

    async def upsert():
        await sync_to_async(lambda: None)()
        query = AsyncTxCategory.objects.using(alias)
        if lookup == "locked":
            query = query.select_for_update(nowait=True, of=("self",))
        elif lookup == "annotated":
            query = query.annotate(label=F("title"))
        write = getattr(query, method)
        existing, created = await write(slug="pending", defaults={"title": lambda: "updated"})
        assert not created
        if lookup == "annotated":
            assert existing.label == "uncommitted"
        extra, created = await write(slug="new", defaults={"title": lambda: "inserted"})
        assert created and extra.title == "inserted"

    with transaction.atomic(using=alias):
        rows.create(slug="pending", title="uncommitted")
        asyncio.run(upsert())
        expected = "updated" if method == "aupdate_or_create" else "uncommitted"
        assert list(rows.order_by("id").values_list("title", flat=True)) == [expected, "inserted"]
        transaction.set_rollback(True, using=alias)
    assert not rows.exists()
    assert get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("bridge", [False, True])
def test_sync_atomic_waits_for_a_cancelled_rust_write(pg_aliases, bridge):
    import threading

    alias = pg_aliases["uni"]
    rows = AsyncTxTag.objects.using(alias)
    release = threading.Event()
    committed = []

    async def write():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def pause(execute, sql, params, many, context):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return execute(sql, params, many, context)

        with connections[alias].execute_wrapper(pause):
            child = asyncio.create_task(rows.acreate(code="child", label="child"))
            child.add_done_callback(lambda _: started.set())
            await started.wait()
            assert child.cancel()
            try:
                await asyncio.sleep(0)
                finished_early = child.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await child
            assert not finished_early

    with transaction.atomic(using=alias):
        rows.create(code="prior", label="prior")
        with transaction.atomic(using=alias):
            transaction.on_commit(lambda: committed.append("child"), using=alias)
            if bridge:
                async_to_sync(write)()
            else:
                asyncio.run(write())

    assert list(rows.values_list("code", flat=True)) == ["prior"]
    assert committed == []


@pytest.mark.parametrize("bulk", [False, True])
def test_sync_atomic_rolls_back_when_cancelled_on_write_completion(pg_aliases, monkeypatch, bulk):
    import stochelo.async_wire as wire

    alias = pg_aliases["uni"]
    rows = AsyncTxTag.objects.using(alias)

    async def write():
        loop = asyncio.get_running_loop()
        executor = wire._get_async_executor()
        submit = executor.submit

        def cancel_on_completion(method, *args):
            job = submit(method, *args)
            if method.__name__ in ("exec_write", "exec_write_batch"):
                job.add_done_callback(lambda _: loop.call_soon_threadsafe(child.cancel))
            return job

        monkeypatch.setattr(executor, "submit", cancel_on_completion)
        if bulk:
            operation = rows.abulk_create([AsyncTxTag(code="b", label="b")])
        else:
            operation = rows.acreate(code="a", label="a")
        child = asyncio.create_task(operation)
        with pytest.raises(asyncio.CancelledError):
            await child

    with transaction.atomic(using=alias):
        asyncio.run(write())
    assert not rows.exists()


def test_sync_atomic_select_for_update_holds_live_lock_on_rust_session(pg_aliases):
    uni = pg_aliases["uni"]
    a1 = AsyncTxAccount.objects.using(uni).create(
        code="sync-lock-1", balance=10, created_at=_base_dt(1)
    )
    a2 = AsyncTxAccount.objects.using(uni).create(
        code="sync-lock-2", balance=20, created_at=_base_dt(2)
    )
    reset_async_wire_telemetry()

    async def _lock_a1():
        return (
            await AsyncTxAccount.objects.using(uni)
            .select_for_update(nowait=True)
            .aget(pk=a1.pk)
        )

    async def _update_a1():
        await AsyncTxAccount.objects.using(uni).filter(pk=a1.pk).aupdate(balance=77)

    with transaction.atomic(using=uni):
        locked = async_to_sync(_lock_a1)()
        assert locked.code == "sync-lock-1"

        # Independent PG connection proves row a1 is actively locked on RustPgSession's backend
        with _open_psycopg_conn() as raw_conn:
            with pytest.raises(psycopg.errors.LockNotAvailable) as exc_info:
                with raw_conn.transaction():
                    raw_conn.execute(
                        "SELECT id FROM stochelo_async_tx_account WHERE id = %s FOR UPDATE NOWAIT",
                        (a1.pk,),
                    )
            assert exc_info.value.sqlstate == "55P03"

            # skip_locked on independent connection skips locked a1 and sees a2
            with raw_conn.transaction():
                free_ids = [
                    r[0]
                    for r in raw_conn.execute(
                        "SELECT id FROM stochelo_async_tx_account ORDER BY id FOR UPDATE SKIP LOCKED"
                    ).fetchall()
                ]
            assert free_ids == [a2.pk]

        async_to_sync(_update_a1)()

    # After commit, lock is released and update is visible
    with _open_psycopg_conn() as raw_conn:
        with raw_conn.transaction():
            val = raw_conn.execute(
                "SELECT balance FROM stochelo_async_tx_account WHERE id = %s FOR UPDATE NOWAIT",
                (a1.pk,),
            ).fetchone()
        assert val == (77,)

    snap = get_async_wire_telemetry()
    assert snap.async_wire_executions > 0, snap
    assert snap.async_wire_fallbacks == 0, snap


def test_stock_psycopg_backend_sync_atomic_preserves_safe_delegation(pg_aliases):
    stock = pg_aliases["stock"]
    reset_async_wire_telemetry()

    async def _lock_stock(pk: int):
        return (
            await AsyncTxAccount.objects.using(stock)
            .select_for_update(nowait=True)
            .aget(pk=pk)
        )

    with transaction.atomic(using=stock):
        created = AsyncTxAccount.objects.using(stock).create(
            code="stock-sync-1", balance=50, created_at=_base_dt(1)
        )
        got = async_to_sync(_lock_stock)(created.pk)
        assert got.balance == 50

    snap = get_async_wire_telemetry()
    assert snap.async_wire_executions == 0, snap
    assert snap.fallback_reasons.get("in_atomic_block", 0) >= 1, snap


def test_benchmark_20_concurrent_async_transactions_vs_stock_django(pg_aliases):
    uni = pg_aliases["uni"]
    stock = pg_aliases["stock"]
    num_tasks = 20
    rounds = 5

    accounts = AsyncTxAccount.objects.using(uni).bulk_create(
        [
            AsyncTxAccount(
                code=f"bench-{i:02d}",
                balance=1000,
                amount=Decimal("10.00"),
                note="bench",
                created_at=_base_dt(i),
            )
            for i in range(num_tasks)
        ]
    )
    pks = [a.pk for a in accounts]

    async def _run_stochelo_aatomic_tx(pk: int) -> int:
        async with stochelo.aatomic(using=uni):
            row = (
                await AsyncTxAccount.objects.using(uni)
                .select_for_update()
                .aget(pk=pk)
            )
            await AsyncTxAccount.objects.using(uni).filter(pk=pk).aupdate(
                balance=F("balance") + 1
            )
            after = await AsyncTxAccount.objects.using(uni).aget(pk=pk)
            assert after.balance == row.balance + 1
            return after.balance

    def _sync_django_tx(pk: int) -> int:
        try:
            with transaction.atomic(using=stock):
                row = (
                    AsyncTxAccount.objects.using(stock)
                    .select_for_update()
                    .get(pk=pk)
                )
                AsyncTxAccount.objects.using(stock).filter(pk=pk).update(
                    balance=F("balance") + 1
                )
                after = AsyncTxAccount.objects.using(stock).get(pk=pk)
                assert after.balance == row.balance + 1
                return after.balance
        finally:
            connections[stock].close()

    async def _run_django_sync_to_async_tx(pk: int) -> int:
        return await sync_to_async(_sync_django_tx, thread_sensitive=False)(pk)

    async def _bench():
        # Warmup both paths
        await asyncio.gather(*(_run_stochelo_aatomic_tx(pk) for pk in pks))
        await asyncio.gather(*(_run_django_sync_to_async_tx(pk) for pk in pks))

        reset_async_wire_telemetry()
        stochelo_times: list[float] = []
        for _ in range(rounds):
            t0 = time.perf_counter()
            await asyncio.gather(*(_run_stochelo_aatomic_tx(pk) for pk in pks))
            stochelo_times.append((time.perf_counter() - t0) * 1000.0)
        snap = get_async_wire_telemetry()
        assert snap.async_wire_executions >= num_tasks * rounds * 3, snap
        assert snap.async_wire_fallbacks == 0, snap

        django_times: list[float] = []
        for _ in range(rounds):
            t0 = time.perf_counter()
            await asyncio.gather(*(_run_django_sync_to_async_tx(pk) for pk in pks))
            django_times.append((time.perf_counter() - t0) * 1000.0)

        return stochelo_times, django_times

    stochelo_ms, django_ms = asyncio.run(_bench())
    stochelo_med = statistics.median(stochelo_ms)
    django_med = statistics.median(django_ms)
    speedup = django_med / stochelo_med if stochelo_med > 0 else 0.0

    print(
        f"\n[BENCH 20 concurrent async transactions x {rounds} rounds] "
        f"stochelo.aatomic median={stochelo_med:.2f}ms (runs={[round(x, 2) for x in stochelo_ms]}) | "
        f"Django sync_to_async+atomic median={django_med:.2f}ms (runs={[round(x, 2) for x in django_ms]}) | "
        f"speedup={speedup:.2f}x"
    )

    # Verify every account balance matches exact expected increments (1 warmup + rounds each path)
    expected_balance = 1000 + (1 + rounds) * 2
    final_balances = list(
        AsyncTxAccount.objects.using(uni).order_by("id").values_list("balance", flat=True)
    )
    assert final_balances == [expected_balance] * num_tasks
    assert get_pool_stats().in_use_connections == 0
