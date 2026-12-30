import asyncio
from contextlib import ExitStack, contextmanager
import contextvars
import datetime
from decimal import Decimal
import functools
import logging
import os
import re
import time
from typing import Any, Iterator

from asgiref.sync import async_to_sync, sync_to_async
import django
from django.conf import settings
from postgres_test_database import POSTGRES_TEST_DATABASE

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-async-debug-wrappers-sqlite-aatomic",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import (
    DataError,
    DatabaseError,
    IntegrityError,
    NotSupportedError,
    ProgrammingError,
    connections,
    models,
    transaction,
)
from django.db.backends.utils import CursorDebugWrapper, CursorWrapper
from django.db.models import Avg, Count, F, Sum
from django.db.transaction import TransactionManagementError
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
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
from stochelo.wire import DirectWireCursorWrapper


class AsyncObsJson(models.Model):
    payload = models.JSONField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_json"


class AsyncObsGroup(models.Model):
    code = models.CharField(max_length=48, unique=True)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_group"
        ordering = ["id"]


class AsyncObsLinkedView(models.Model):
    group = models.ForeignKey(AsyncObsGroup, on_delete=models.DO_NOTHING, related_name="+")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_view"
        managed = False


class AsyncObsView(models.Model):
    code = models.CharField(max_length=48)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_view"
        managed = False


class PointStringField(models.Field):
    def db_type(self, connection):
        return "point"

    def from_db_value(self, value, expression, connection):
        return f"point {value}" if value is not None else None


class AsyncObsPoint(models.Model):
    code = PointStringField()
    payload = models.JSONField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_view"


class AsyncObsPointLink(models.Model):
    point = models.ForeignKey(AsyncObsPoint, null=True, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_point_link"


class AsyncObsTag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_tag"
        ordering = ["id"]


class AsyncObsItem(models.Model):
    group = models.ForeignKey(
        AsyncObsGroup,
        on_delete=models.SET_NULL,
        null=True,
        related_name="items",
    )
    tags = models.ManyToManyField(AsyncObsTag, related_name="items")
    code = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=96)
    score = models.IntegerField(default=0)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("10.00"))
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_aobs_item"
        ordering = ["id"]
        get_latest_by = "created_at"


OBS_MODELS = [AsyncObsGroup, AsyncObsTag, AsyncObsItem]
OBS_DROP_TABLES = [
    "stochelo_aobs_item_tags",
    "stochelo_aobs_item",
    "stochelo_aobs_tag",
    "stochelo_aobs_group",
]
_TIME_RE = re.compile(r"^\d+\.\d{3}$")


class AsyncWrapperBlockedError(RuntimeError):
    pass


def _base_dt(offset_secs: int = 0) -> datetime.datetime:
    return datetime.datetime(
        2026, 7, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
    ) + datetime.timedelta(seconds=offset_secs)


def _is_tx_control_sql(sql: Any) -> bool:
    if not isinstance(sql, str):
        return False
    return sql.strip().upper().startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK"))


def _pg_cfg(engine: str) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "OPTIONS": {},
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _register_alias(alias: str, cfg: dict[str, Any]) -> None:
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


def _seed_obs_data(alias: str) -> dict[str, Any]:
    g1 = AsyncObsGroup.objects.using(alias).create(code="grp-1", name="Core O'Group")
    g2 = AsyncObsGroup.objects.using(alias).create(code="grp-2", name="Edge")
    t1 = AsyncObsTag.objects.using(alias).create(slug="alpha", label="Alpha")
    t2 = AsyncObsTag.objects.using(alias).create(slug="beta", label="Beta")

    it1 = AsyncObsItem.objects.using(alias).create(
        group=g1,
        code="item-1",
        title="Wire O'Fast",
        score=80,
        price=Decimal("12.50"),
        active=True,
        created_at=_base_dt(1),
    )
    it2 = AsyncObsItem.objects.using(alias).create(
        group=g1,
        code="item-2",
        title="Second",
        score=20,
        price=Decimal("7.50"),
        active=True,
        created_at=_base_dt(2),
    )
    it3 = AsyncObsItem.objects.using(alias).create(
        group=g2,
        code="item-3",
        title="Archived",
        score=100,
        price=Decimal("25.00"),
        active=False,
        created_at=_base_dt(3),
    )
    it1.tags.set([t1, t2])
    it2.tags.set([t1])
    return {"groups": [g1, g2], "tags": [t1, t2], "items": [it1, it2, it3]}


@pytest.fixture(scope="module")
def pg_obs_aliases():
    uni = "aobs_pg_uni"
    std = "aobs_pg_std"
    _register_alias(uni, _pg_cfg("stochelo.backends.postgresql"))
    conn = connections[uni]
    try:
        with conn.cursor() as cur:
            for tbl in OBS_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_alias(uni)
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    configure_async_pool(max_size=24, acquire_timeout_secs=10.0)
    with conn.schema_editor() as ed:
        for mdl in OBS_MODELS:
            ed.create_model(mdl)

    _register_alias(std, _pg_cfg("django.db.backends.postgresql"))
    try:
        yield {"uni": uni, "std": std}
    finally:
        close_async_wire_pools()
        try:
            with connections[uni].cursor() as cur:
                for tbl in OBS_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(std)
            _unregister_alias(uni)


@pytest.fixture
def pg_seeded(pg_obs_aliases):
    uni = pg_obs_aliases["uni"]
    std = pg_obs_aliases["std"]
    with connections[uni].cursor() as cur:
        cur.execute(
            "TRUNCATE TABLE stochelo_aobs_item_tags, stochelo_aobs_item, "
            "stochelo_aobs_tag, stochelo_aobs_group RESTART IDENTITY CASCADE"
        )
    seeded = _seed_obs_data(uni)
    reset_async_wire_telemetry()
    reset_pool_stats()
    return {"uni": uni, "std": std, "seeded": seeded}


_SQLITE_ALIAS_SEQ = 0


@pytest.fixture(params=["stochelo.backends.sqlite3", "django.db.backends.sqlite3"])
def sqlite_file_alias(request, tmp_path):
    global _SQLITE_ALIAS_SEQ
    _SQLITE_ALIAS_SEQ += 1
    engine = request.param
    tag = "uni" if engine.startswith("stochelo") else "std"
    alias = f"aobs_sqlite_{tag}_{os.getpid()}_{_SQLITE_ALIAS_SEQ}"
    db_file = tmp_path / f"aobs_{tag}.sqlite3"
    _register_alias(alias, {"ENGINE": engine, "NAME": str(db_file)})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in OBS_MODELS:
            ed.create_model(mdl)
    seeded = _seed_obs_data(alias)
    reset_async_wire_telemetry()
    try:
        yield alias, engine, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@contextmanager
def _install_sentry_like_cursor_patch(
    spans: list[dict[str, Any]],
    *,
    events: list[str] | None = None,
) -> Iterator[None]:
    orig_execute = CursorWrapper.execute
    orig_executemany = CursorWrapper.executemany

    @functools.wraps(orig_execute)
    def _wrapped_execute(self: Any, sql: Any, params: Any = None) -> Any:
        if events is not None:
            events.append(f"sentry_enter:{len(self.db.queries_log)}")
        err: BaseException | None = None
        try:
            return orig_execute(self, sql, params)
        except BaseException as exc:
            err = exc
            raise
        finally:
            spans.append(
                {
                    "sql": sql,
                    "params": params,
                    "db_vendor": self.db.vendor,
                    "db_alias": self.db.alias,
                    "is_cursor_wrapper": isinstance(self, CursorWrapper),
                    "is_cursor_debug_wrapper": isinstance(self, CursorDebugWrapper),
                    "is_direct_wire_wrapper": isinstance(self, DirectWireCursorWrapper),
                    "rowcount": getattr(self, "rowcount", None),
                    "error": err,
                }
            )
            if events is not None:
                events.append(f"sentry_exit:{len(self.db.queries_log)}")

    @functools.wraps(orig_executemany)
    def _wrapped_executemany(self: Any, sql: Any, param_list: Any) -> Any:
        return orig_executemany(self, sql, param_list)

    CursorWrapper.execute = _wrapped_execute
    CursorWrapper.executemany = _wrapped_executemany
    try:
        yield
    finally:
        CursorWrapper.execute = orig_execute
        CursorWrapper.executemany = orig_executemany


async def _run_async_orm_surface(alias: str, seeded: dict[str, Any], prefix: str) -> dict[str, Any]:
    g1 = await AsyncObsGroup.objects.using(alias).aget(pk=seeded["groups"][0].pk)
    it1 = seeded["items"][0]
    it2 = seeded["items"][1]

    listed = await stochelo.alist(
        AsyncObsItem.objects.using(alias).filter(active=True).order_by("id")
    )
    sr = await stochelo.alist(
        AsyncObsItem.objects.using(alias).select_related("group").order_by("id")
    )
    pf_groups = await stochelo.alist(
        AsyncObsGroup.objects.using(alias).prefetch_related("items").order_by("id")
    )
    pf_items = await stochelo.alist(
        AsyncObsItem.objects.using(alias).prefetch_related("group", "tags").order_by("id")
    )
    got = await AsyncObsItem.objects.using(alias).aget(pk=it1.pk)
    cnt = await AsyncObsItem.objects.using(alias).filter(active=True).acount()
    ex = await AsyncObsItem.objects.using(alias).filter(code="item-3").aexists()
    first_item = await AsyncObsItem.objects.using(alias).filter(active=True).order_by("score").afirst()
    last_item = await AsyncObsItem.objects.using(alias).order_by("score").alast()
    agg = await AsyncObsItem.objects.using(alias).aaggregate(
        total=Sum("score"), avg=Avg("score"), n=Count("id")
    )
    vals = await stochelo.alist(
        AsyncObsItem.objects.using(alias).filter(active=True).values("code", "score").order_by("id")
    )
    flat_codes = await stochelo.alist(
        AsyncObsItem.objects.using(alias).order_by("id").values_list("code", flat=True)
    )
    in_bulk_map = await AsyncObsItem.objects.using(alias).ain_bulk([it1.pk, it2.pk])

    created = await AsyncObsItem.objects.using(alias).acreate(
        group=g1,
        code=f"{prefix}-c1",
        title="Created O'Row",
        score=11,
        price=Decimal("5.25"),
        active=True,
        created_at=_base_dt(10),
    )
    created.score = 19
    await created.asave(using=alias, update_fields=["score"])
    await created.arefresh_from_db(using=alias)
    upd_n = await AsyncObsItem.objects.using(alias).filter(pk=created.pk).aupdate(score=29)

    bulk_created = await AsyncObsItem.objects.using(alias).abulk_create(
        [
            AsyncObsItem(
                group=g1, code=f"{prefix}-b1", title="B1", score=1, created_at=_base_dt(11)
            ),
            AsyncObsItem(
                group=g1, code=f"{prefix}-b2", title="B2", score=2, created_at=_base_dt(12)
            ),
            AsyncObsItem(
                group=g1, code=f"{prefix}-b3", title="B3", score=3, created_at=_base_dt(13)
            ),
        ],
        batch_size=2,
    )
    bulk_created[0].score = 101
    bulk_created[1].score = 102
    bu_n = await AsyncObsItem.objects.using(alias).abulk_update(bulk_created[:2], ["score"])

    goc, goc_new = await AsyncObsItem.objects.using(alias).aget_or_create(
        code=f"{prefix}-goc",
        defaults={"group": g1, "title": "GOC", "score": 33, "created_at": _base_dt(14)},
    )
    uoc, uoc_new = await AsyncObsItem.objects.using(alias).aupdate_or_create(
        code=f"{prefix}-goc",
        defaults={"score": 44},
    )

    del_single_n, _ = await created.adelete(using=alias)
    del_bulk_n, _ = await AsyncObsItem.objects.using(alias).filter(
        code__startswith=f"{prefix}-"
    ).adelete()

    return {
        "listed": [x.code for x in listed],
        "sr": [(x.code, x.group.code if x.group else None) for x in sr],
        "pf_groups": [(g.code, [i.code for i in g.items.all()]) for g in pf_groups],
        "pf_items": [(i.code, [t.slug for t in i.tags.all()]) for i in pf_items],
        "got": got.code,
        "cnt": cnt,
        "ex": ex,
        "first": first_item.code if first_item else None,
        "last": last_item.code if last_item else None,
        "agg": agg,
        "vals": vals,
        "flat_codes": flat_codes,
        "in_bulk_keys": sorted(in_bulk_map.keys()),
        "refreshed_score": created.score,
        "upd_n": upd_n,
        "bulk_pks_set": all(o.pk is not None for o in bulk_created),
        "bu_n": bu_n,
        "goc_new": goc_new,
        "uoc": (uoc.score, uoc_new),
        "del_single_n": del_single_n,
        "del_bulk_n": del_bulk_n,
    }




@pytest.mark.parametrize(
    "sql, param, state",
    [
        ("%s::smallint::text", "-32769", "22003"),
        ("%s::integer::text", "\u00a01\u00a0", "22P02"),
        ("%s::bigint::text", "9223372036854775808", "22003"),
        ("%s::numeric::text", "invalid", "22P02"),
    ],
)
def test_pg_aatomic_preserves_numeric_text_errors(pg_seeded, sql, param, state):
    from django.db.models.expressions import RawSQL

    alias = pg_seeded["uni"]
    group = pg_seeded["seeded"]["groups"][0]
    query = AsyncObsGroup.objects.using(alias).filter(pk=group.pk)

    async def update():
        async with stochelo.aatomic(using=alias):
            await query.aupdate(name="pending")
            await query.aupdate(name=RawSQL(sql, [param], output_field=models.TextField()))

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(django.db.DataError) as raised:
            async_to_sync(update)()
    assert raised.value.__cause__.sqlstate == state
    assert query.get().name == group.name
@pytest.mark.parametrize("backend_key", ["uni", "std"])
def test_pg_async_capture_queries_debug_true_and_assert_num_queries(pg_seeded, backend_key):
    alias = pg_seeded[backend_key]
    seeded = pg_seeded["seeded"]
    conn = connections[alias]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. CaptureQueriesContext over full async ORM surface via async_to_sync
        reset_async_wire_telemetry()
        with CaptureQueriesContext(conn) as ctx:
            out = async_to_sync(_run_async_orm_surface)(alias, seeded, f"cqc-{backend_key}")
        snap = get_async_wire_telemetry()

        assert out["listed"] == ["item-1", "item-2"]
        assert out["got"] == "item-1"
        assert out["cnt"] == 2
        assert out["ex"] is True
        assert out["first"] == "item-2"
        assert out["last"] == "item-3"
        assert out["agg"] == {"total": 200, "avg": 200 / 3, "n": 3}
        assert out["refreshed_score"] == 19
        assert out["upd_n"] == 1
        assert out["bulk_pks_set"] is True
        assert out["bu_n"] == 2
        assert out["goc_new"] is True
        assert out["uoc"] == (44, False)
        assert out["del_single_n"] == 1
        assert out["del_bulk_n"] == 4

        assert snap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0, snap
        assert snap.async_wire_fallbacks == 0, snap
        assert snap.async_wire_executions >= 24, snap

        orm_queries = [q for q in ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
        assert len(orm_queries) >= 26, orm_queries
        for entry in ctx.captured_queries:
            assert set(entry.keys()) == {"sql", "time"}
            assert isinstance(entry["sql"], str) and entry["sql"].strip()
            assert _TIME_RE.match(entry["time"]), entry
        assert any("O''Row" in q["sql"] for q in orm_queries)
        assert any("SELECT" in q["sql"].upper() for q in orm_queries)
        assert any("INSERT" in q["sql"].upper() for q in orm_queries)
        assert any("UPDATE" in q["sql"].upper() for q in orm_queries)
        assert any("DELETE" in q["sql"].upper() for q in orm_queries)

        # 2. TransactionTestCase.assertNumQueries on live PG 18
        tc = TransactionTestCase()
        reset_async_wire_telemetry()

        async def _six_queries():
            await stochelo.alist(AsyncObsItem.objects.using(alias).filter(active=True).order_by("id"))
            await AsyncObsItem.objects.using(alias).aget(code="item-1")
            await AsyncObsItem.objects.using(alias).acount()
            await AsyncObsItem.objects.using(alias).filter(code="item-2").aexists()
            await AsyncObsItem.objects.using(alias).order_by("id").afirst()
            await AsyncObsItem.objects.using(alias).aaggregate(total=Sum("score"))

        with tc.assertNumQueries(6, using=alias):
            async_to_sync(_six_queries)()
        snap_anq = get_async_wire_telemetry()
        assert snap_anq.async_wire_executions == 6, snap_anq
        assert snap_anq.async_wire_fallbacks == 0, snap_anq

        # 3. settings.DEBUG=True + concurrent asyncio.gather under asyncio.run
        reset_async_wire_telemetry()
        conn.queries_log.clear()

        async def _debug_true_gather():
            async def _task(idx: int):
                await AsyncObsItem.objects.using(alias).aget(code="item-1")
                await AsyncObsItem.objects.using(alias).acount()
                obj = await AsyncObsItem.objects.using(alias).acreate(
                    code=f"dbg-conc-{backend_key}-{idx}",
                    title=f"T{idx}",
                    score=idx,
                    created_at=_base_dt(20 + idx),
                )
                await AsyncObsItem.objects.using(alias).filter(pk=obj.pk).adelete()
                return list(connections[alias].queries)

            return await asyncio.gather(*(_task(i) for i in range(6)))

        with override_settings(DEBUG=True):
            per_task_logs = asyncio.run(_debug_true_gather())

        snap_dbg = get_async_wire_telemetry()
        assert snap_dbg.async_wire_executions == 24, snap_dbg
        assert snap_dbg.async_wire_fallbacks == 0, snap_dbg
        assert snap_dbg.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0
        # 6 tasks x (aget=1 + acount=1 + acreate=1 + M2M adelete=3) = 36 SQL statements
        orm_dbg_logs = [q for q in conn.queries_log if not _is_tx_control_sql(q["sql"])]
        assert len(orm_dbg_logs) == 36, len(orm_dbg_logs)
        assert all(
            len([q for q in tlog if not _is_tx_control_sql(q["sql"])]) == 6
            for tlog in per_task_logs
        )

        # 4. Task-local force_debug_cursor=True with DEBUG=False + django.db.backends logger
        log_records: list[logging.LogRecord] = []

        class _LogCapture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                log_records.append(record)

        db_logger = logging.getLogger("django.db.backends")
        prev_level = db_logger.level
        handler = _LogCapture(level=logging.DEBUG)
        db_logger.addHandler(handler)
        db_logger.setLevel(logging.DEBUG)
        try:
            reset_async_wire_telemetry()

            async def _fdc_task():
                tconn = connections[alias]
                tconn.queries_log.clear()
                tconn.force_debug_cursor = True
                try:
                    assert settings.DEBUG is False
                    await AsyncObsItem.objects.using(alias).acount()
                    await AsyncObsItem.objects.using(alias).aaggregate(s=Sum("score"))
                    return list(tconn.queries)
                finally:
                    tconn.force_debug_cursor = False

            fdc_queries = asyncio.run(_fdc_task())
        finally:
            db_logger.removeHandler(handler)
            db_logger.setLevel(prev_level)

        snap_fdc = get_async_wire_telemetry()
        assert len(fdc_queries) == 2
        assert len(log_records) == 2
        assert all(getattr(r, "alias", None) == alias for r in log_records)
        assert snap_fdc.async_wire_executions == 2
        assert snap_fdc.async_wire_fallbacks == 0






@pytest.mark.parametrize("backend", ["std", "uni"])
@pytest.mark.parametrize("mode", ["sync", "async", "async_tx"])
@pytest.mark.parametrize("adapter", ["load", "dump"])
@pytest.mark.parametrize("warm", [False, True])
def test_pg_reads_inherit_template_adapters(pg_seeded, monkeypatch, backend, mode, adapter, warm):
    from django.db.backends.postgresql import psycopg_any as pg
    import psycopg

    class Label(psycopg.adapt.Loader):
        def load(self, value):
            return "label:" + bytes(value).decode()

    class Redirect(psycopg.adapt.Dumper):
        def dump(self, value):
            return b"grp-1" if value == "grp-2" else value.encode()

    alias = pg_seeded[backend]
    conn = connections[alias]
    conn.close()
    defaults = psycopg.adapt.AdaptersMap(pg.adapters)

    async def read():
        if mode == "async_tx":
            async with stochelo.aatomic(using=alias):
                return await query.aget(code="grp-2")
        return await query.aget(code="grp-2")

    monkeypatch.setattr(pg, "adapters", defaults)
    pg.get_adapters_template.cache_clear()
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            query = AsyncObsGroup.objects.using(alias)
            if warm:
                assert query.get(code="grp-2").code == "grp-2"
                conn.close()
                defaults = pg.get_adapters_template(settings.USE_TZ, conn.timezone)
            if adapter == "load":
                defaults.register_loader("varchar", Label)
                expected = "label:grp-2"
            else:
                defaults.register_dumper(str, Redirect)
                expected = "grp-1"
            for _ in range(2):
                row = query.get(code="grp-2") if mode == "sync" else async_to_sync(read)()
                assert row.code == expected
    finally:
        conn.close()
        pg.get_adapters_template.cache_clear()
        stochelo.close_direct_connections()
@pytest.mark.parametrize("path", ["sync", "async", "async_tx"])
@pytest.mark.parametrize("warm", [False, True])
def test_direct_save_observes_psycopg_dumper(pg_seeded, path, warm):
    import psycopg

    class Redirect(psycopg.adapt.Dumper):
        def dump(self, value):
            return b"grp-1" if value == "grp-2" else value.encode()

    alias = pg_seeded["std"]
    conn = connections[alias]
    conn.ensure_connection()
    groups = AsyncObsGroup.objects.using(alias)

    async def save():
        group = await groups.aget(code="grp-2")
        group.name = "updated"
        await group.asave(using=alias, update_fields=["name"])

    async def in_transaction():
        async with stochelo.aatomic(using=alias):
            await save()

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            if warm:
                assert groups.get(code="grp-2").name == "Edge"
            conn.connection.adapters.register_dumper(str, Redirect)
            if path == "sync":
                group = groups.get(code="grp-2")
                group.name = "updated"
                group.save(using=alias, update_fields=["name"])
            else:
                async_to_sync(in_transaction if path == "async_tx" else save)()
        with connections[pg_seeded["uni"]].cursor() as observer:
            observer.execute("SELECT code, name FROM stochelo_aobs_group ORDER BY id")
            assert observer.fetchall() == [("grp-1", "updated"), ("grp-2", "Edge")]
    finally:
        conn.close()
        stochelo.close_direct_connections()


@pytest.mark.parametrize("use_async", [False, True])
def test_direct_reads_follow_psycopg_loader_registration(pg_seeded, use_async):
    import psycopg

    class Label(psycopg.adapt.Loader):
        def load(self, data):
            return "label:" + bytes(data).decode()

    alias = pg_seeded["std"]
    conn = connections[alias]
    conn.ensure_connection()

    def read():
        rows = AsyncObsGroup.objects.using(alias).values_list("code", flat=True)
        return async_to_sync(stochelo.alist)(rows) if use_async else list(rows)

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            assert read() == ["grp-1", "grp-2"]
            conn.connection.adapters.register_loader("varchar", Label)
            assert read() == ["label:grp-1", "label:grp-2"]
            conn.close()
            conn.ensure_connection()
            assert read() == ["grp-1", "grp-2"]
    finally:
        conn.close()
        stochelo.close_direct_connections()
def test_pg_async_aatomic_and_rust_session_debug_logging_and_errors(pg_seeded):
    uni = pg_seeded["uni"]
    seeded = pg_seeded["seeded"]
    g1 = seeded["groups"][0]
    conn = connections[uni]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. stochelo.aatomic() commit + nested savepoint commit & rollback under CaptureQueriesContext
        reset_async_wire_telemetry()

        async def _aatomic_flow():
            async with stochelo.aatomic(using=uni):
                await AsyncObsItem.objects.using(uni).acreate(
                    group=g1, code="aa-outer", title="Outer", score=10, created_at=_base_dt(30)
                )
                async with stochelo.aatomic(using=uni, savepoint=True):
                    await AsyncObsItem.objects.using(uni).acreate(
                        group=g1, code="aa-sp-ok", title="SpOk", score=20, created_at=_base_dt(31)
                    )
                with pytest.raises(IntegrityError):
                    async with stochelo.aatomic(using=uni, savepoint=True):
                        await AsyncObsItem.objects.using(uni).acreate(
                            group=g1,
                            code="item-1",
                            title="DupFail",
                            score=99,
                            created_at=_base_dt(32),
                        )
                cnt = await AsyncObsItem.objects.using(uni).acount()
                return cnt

        with CaptureQueriesContext(conn) as ctx:
            cnt = async_to_sync(_aatomic_flow)()

        snap = get_async_wire_telemetry()
        assert cnt == 5
        assert snap.async_wire_fallbacks == 0, snap
        assert snap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0
        sqls = [q["sql"] for q in ctx.captured_queries]
        assert sqls[0].startswith("BEGIN")
        assert sqls[-1] == "COMMIT"
        assert any(s.startswith("SAVEPOINT") for s in sqls)
        assert any(s.startswith("RELEASE SAVEPOINT") for s in sqls)
        assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in sqls)
        # Failed duplicate INSERT inside savepoint is logged once
        dup_inserts = [s for s in sqls if "DupFail" in s and "INSERT" in s.upper()]
        assert len(dup_inserts) == 1, sqls

        # 2. stochelo.aatomic() unhandled rollback logs BEGIN + queries + ROLLBACK
        reset_async_wire_telemetry()

        async def _aatomic_rb():
            async with stochelo.aatomic(using=uni):
                await AsyncObsItem.objects.using(uni).acreate(
                    group=g1, code="aa-rb", title="WillRollback", score=1, created_at=_base_dt(33)
                )
                raise RuntimeError("abort-tx")

        with CaptureQueriesContext(conn) as rb_ctx:
            with pytest.raises(RuntimeError, match="abort-tx"):
                async_to_sync(_aatomic_rb)()

        rb_sqls = [q["sql"] for q in rb_ctx.captured_queries]
        assert rb_sqls[0].startswith("BEGIN")
        assert any("WillRollback" in s for s in rb_sqls)
        assert rb_sqls[-1] == "ROLLBACK"
        assert not AsyncObsItem.objects.using(uni).filter(code="aa-rb").exists()
        assert get_async_wire_telemetry().async_wire_fallbacks == 0

        # 3. Top-level IntegrityError on pool write logs failed INSERT once
        reset_async_wire_telemetry()
        with CaptureQueriesContext(conn) as err_ctx:
            with pytest.raises(IntegrityError):
                async_to_sync(AsyncObsItem.objects.using(uni).acreate)(
                    group=g1, code="item-1", title="PoolDup", score=5, created_at=_base_dt(34)
                )
        assert len(err_ctx.captured_queries) == 1
        assert "PoolDup" in err_ctx.captured_queries[0]["sql"]
        assert get_async_wire_telemetry().fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0

        # 4. Sync transaction.atomic() on stochelo.backends.postgresql (rust_session) under CaptureQueriesContext
        reset_async_wire_telemetry()
        with CaptureQueriesContext(conn) as tx_ctx:
            with transaction.atomic(using=uni):
                async def _inside_sync_tx():
                    obj = await AsyncObsItem.objects.using(uni).acreate(
                        group=g1, code="rs-tx-1", title="RustTx", score=77, created_at=_base_dt(35)
                    )
                    got = await AsyncObsItem.objects.using(uni).aget(pk=obj.pk)
                    await AsyncObsItem.objects.using(uni).filter(pk=obj.pk).aupdate(score=88)
                    return got.score

                got_score = async_to_sync(_inside_sync_tx)()
                transaction.set_rollback(True, using=uni)

        assert got_score == 77
        assert not AsyncObsItem.objects.using(uni).filter(code="rs-tx-1").exists()
        tx_orm = [q for q in tx_ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
        assert len(tx_orm) == 3, tx_orm
        snap_tx = get_async_wire_telemetry()
        assert snap_tx.async_wire_executions == 3, snap_tx
        assert snap_tx.async_wire_fallbacks == 0, snap_tx

        # 5. Custom make_debug_cursor override defers safely
        override_hits: list[int] = []
        orig_mdc = conn.make_debug_cursor

        def _custom_mdc(cursor):
            override_hits.append(1)
            return orig_mdc(cursor)

        conn.make_debug_cursor = _custom_mdc
        try:
            reset_async_wire_telemetry()
            with CaptureQueriesContext(conn) as ov_ctx:
                cnt_ov = async_to_sync(AsyncObsItem.objects.using(uni).acount)()
            assert cnt_ov == 5
            assert len(ov_ctx.captured_queries) == 1
            assert len(override_hits) == 1
            snap_ov = get_async_wire_telemetry()
            assert snap_ov.async_wire_executions == 0
            assert snap_ov.fallback_reasons.get("debug_cursor_overridden") == 1
        finally:
            del conn.__dict__["make_debug_cursor"]

        assert get_pool_stats().in_use_connections == 0


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("order", ["ORDER BY %s", "ORDER /* sort */ BY fixed, ((%s))"])
def test_pg_cursor_parameter_as_sort_position(pg_obs_aliases, server_binding, order):
    def rows(alias, engine):
        cfg = _pg_cfg(engine)
        cfg["OPTIONS"]["server_side_binding"] = server_binding
        _register_alias(alias, cfg)
        try:
            with connections[alias].cursor() as cursor:
                cursor.execute(
                    "SELECT n, fixed FROM (VALUES (1, 0), (2, 0), (3, 0)) AS t(n, fixed) "
                    f"{order} DESC, n",
                    (1,),
                )
                return [n for n, _ in cursor.fetchall()]
        finally:
            _unregister_alias(alias)

    expected = rows("aobs_order_std", "django.db.backends.postgresql")
    assert expected == ([1, 2, 3] if server_binding else [3, 2, 1])
    assert rows("aobs_order_uni", "stochelo.backends.postgresql") == expected


@pytest.fixture
def pg_rewrite_alias(pg_seeded):
    alias = "aobs_rewrite"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"]["prepare_threshold"] = None
    cfg["TIME_ZONE"] = "America/Toronto"
    _register_alias(alias, cfg)
    try:
        connections[alias].ensure_connection()
        yield alias
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("mode", ["sync", "async", "async_tx"])
@pytest.mark.parametrize("operation", ["read", "update", "delete", "bulk"])
def test_pg_negative_raw_sql_keeps_literal_precedence(pg_seeded, mode, operation):
    from django.db.models.expressions import RawSQL

    alias = pg_seeded["uni"]
    original = pg_seeded["seeded"]["groups"]
    expression = RawSQL("%s::text", [-1], output_field=models.TextField())
    key = RawSQL("length(%s::text)", [Decimal("-0")], output_field=models.IntegerField())

    def execute():
        if operation == "read":
            return list(query.annotate(value=key).values_list("value", flat=True))
        if operation == "update":
            return query.update(name=expression)
        if operation == "delete":
            return query.filter(pk=key).delete()
        return query.bulk_update(batch, ["name"], batch_size=1)

    async def execute_async():
        if operation == "read":
            return await stochelo.alist(query.annotate(value=key).values_list("value", flat=True))
        if operation == "update":
            return await query.aupdate(name=expression)
        if operation == "delete":
            return await query.filter(pk=key).adelete()
        return await query.abulk_update(batch, ["name"], batch_size=1)

    async def transactional():
        async with stochelo.aatomic(using=alias):
            return await execute_async()

    with stochelo.patch_django(), stochelo.direct_driver():
        query = AsyncObsGroup.objects.using(alias)
        batch = [
            AsyncObsGroup(pk=original[0].pk, name="first"),
            AsyncObsGroup(pk=original[1].pk, name=expression),
        ]
        with pytest.raises(ProgrammingError) as raised:
            if mode == "sync":
                execute()
            else:
                async_to_sync(transactional if mode == "async_tx" else execute_async)()
        assert raised.value.__cause__.sqlstate == "42883"

    stock = pg_seeded["std"]
    groups = AsyncObsGroup.objects.using(stock).order_by("pk")
    items = AsyncObsItem.objects.using(stock).order_by("pk")
    assert list(groups.values_list("name", flat=True)) == [obj.name for obj in original]
    assert list(items.values_list("group_id", flat=True)) == [obj.group_id for obj in pg_seeded["seeded"]["items"]]


@pytest.mark.parametrize("backend", ["std", "uni"])
def test_pg_negative_raw_sql_keeps_wrapper_params_and_transaction(pg_seeded, backend):
    from django.db.models.expressions import RawSQL

    alias = pg_seeded[backend]
    calls = []

    def observe(execute, sql, params, many, context):
        if sql.startswith("UPDATE"):
            calls.append((sql, params))
        return execute(sql, params, many, context)

    async def write():
        async with stochelo.aatomic(using=alias):
            query = AsyncObsGroup.objects.using(alias)
            expr = RawSQL("(%s::float8)::text", [Decimal("-0")], output_field=models.TextField())
            assert await query.aupdate(name=expr) == 2
            assert await query.filter(name="-0").acount() == 2
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), connections[alias].execute_wrapper(observe):
        with pytest.raises(RuntimeError, match="roll back"):
            async_to_sync(write)()
    [(sql, params)] = calls
    assert "%s::float8" in sql
    assert str(params[0]) == "-0"
    assert not AsyncObsGroup.objects.using(pg_seeded["std"]).filter(name="-0").exists()


@pytest.mark.parametrize(
    "literal",
    [models.Value(3.5), models.Value(Decimal("5.25"), output_field=AsyncObsItem._meta.get_field("price"))],
)
def test_numeric_value_ordering(pg_seeded, literal):
    def read():
        items = AsyncObsItem.objects.using(pg_seeded["std"])
        named = items.annotate(weight=literal)
        return [
            list(items.order_by(literal, "-pk").values_list("pk", flat=True)),
            list(named.order_by("-weight", "-pk").values_list("pk", flat=True)),
            list(named.values("pk").order_by("weight", "-pk").values_list("pk", flat=True)),
        ]

    expected = read()
    assert expected == [[3, 2, 1]] * 3
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert read() == expected
        assert stochelo.get_telemetry().native_executions == 3


def test_async_inferred_decimal_ordering(pg_seeded):
    async def read():
        alias = pg_seeded["uni"]
        async with stochelo.aatomic(using=alias):
            items = AsyncObsItem.objects.using(alias)
            await items.acreate(code="extra", title="Extra", created_at=_base_dt())
            rows = items.order_by(models.Value(Decimal("3.25")), "-pk")
            return await stochelo.alist(rows.values_list("code", flat=True))

    with stochelo.patch_django(), stochelo.direct_driver():
        if django.VERSION < (6, 1):
            with pytest.raises(django.db.DataError):
                asyncio.run(read())
        else:
            assert asyncio.run(read())[0] == "extra"


@pytest.mark.parametrize("server_binding", [False, True])
def test_explicit_value_ordering(pg_seeded, server_binding):
    stock, native = "aobs_literal_std", "aobs_literal_uni"

    def queries(alias):
        items = AsyncObsItem.objects.using(alias).filter(pk__gt=0)
        position = models.Value(1)
        ordered = items.order_by(position.desc(), "pk")
        hidden = items.annotate(n=position).order_by(F("n").desc(), "pk")
        queries = [
            ordered[1:],
            ordered.values_list("id", flat=True),
            hidden.values_list("id", flat=True),
            ordered.annotate(n=position).values("id", "n"),
            items.order_by(position, "pk").values_list("id", flat=True),
        ]
        if not server_binding:
            queries.append(ordered.values("id").distinct())
        return queries

    async def verify(expected):
        async with stochelo.aatomic(using=native):
            for qs, rows in zip(queries(native), expected, strict=True):
                assert await stochelo.alist(qs) == rows

    for alias, engine in (
        (stock, "django.db.backends.postgresql"),
        (native, "stochelo.backends.postgresql"),
    ):
        cfg = _pg_cfg(engine)
        cfg["OPTIONS"]["server_side_binding"] = server_binding
        _register_alias(alias, cfg)
    try:
        expected = [list(qs) for qs in queries(stock)]
        assert expected[1] == ([1, 2, 3] if server_binding else [3, 2, 1])
        with stochelo.patch_django(), stochelo.direct_driver():
            assert [list(qs) for qs in queries(native)] == expected
            asyncio.run(verify(expected))
    finally:
        close_async_wire_pools()
        for alias in (stock, native):
            _unregister_alias(alias)


@pytest.mark.parametrize("wrapped", [False, True])
def test_distinct_cursor_keeps_only_requested_tuple_columns(pg_seeded, wrapped):
    from django.db.models.expressions import RawSQL

    alias = pg_seeded["uni"]

    def observe(execute, sql, params, many, context):
        return execute(sql, params, many, context)

    def queries(using):
        rows = (
            AsyncObsGroup.objects.using(using)
            .annotate(size=RawSQL("length(name)", [], output_field=models.IntegerField()))
            .order_by("-name", "pk")
            .distinct()
        )
        return rows.values_list("size"), rows.values_list("code", "size")[:1]

    expected = [list(qs) for qs in queries(pg_seeded["std"])]
    assert [len(rows[0]) for rows in expected] == [1, 2]

    async def read():
        async with stochelo.aatomic(using=alias):
            for qs, rows in zip(queries(alias), expected, strict=True):
                assert await stochelo.alist(qs) == rows
                assert [row async for row in qs.all().aiterator(chunk_size=1)] == rows

    with stochelo.patch_django(), stochelo.direct_driver(), ExitStack() as stack:
        if wrapped:
            stack.enter_context(connections[alias].execute_wrapper(observe))
        async_to_sync(read)()


@pytest.mark.parametrize("wrapped", [False, True])
def test_pg_negative_raw_sql_keeps_async_output_types(pg_seeded, wrapped):
    from django.db.models.expressions import RawSQL

    alias = pg_seeded["uni"]

    def observe(execute, sql, params, many, context):
        return execute(sql, params, many, context)

    async def read():
        async with stochelo.aatomic(using=alias):
            query = AsyncObsGroup.objects.using(alias).annotate(
                number=RawSQL("%s::numeric", [-1.5], output_field=models.FloatField()),
                size=RawSQL("%s::float8", [-1.5], output_field=models.IntegerField()),
                sign=RawSQL("%s::float8", [-0.0], output_field=models.FloatField()),
            )
            return await stochelo.alist(query.values_list("number", "size", "sign"))

    with stochelo.patch_django(), stochelo.direct_driver(), ExitStack() as stack:
        if wrapped:
            stack.enter_context(connections[alias].execute_wrapper(observe))
        rows = async_to_sync(read)()
    assert rows == [(-1.5, -1, -0.0)] * 2
    for number, size, sign in rows:
        assert type(number) is float
        assert type(size) is int
        assert str(sign) == "-0.0"


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("shape", ["models", "flat", "values", "count", "exists", "aggregate"])
def test_pg_pool_propagates_first_query_error(pg_seeded, pg_rewrite_alias, prepared, shape):
    alias = pg_seeded["uni"] if prepared else pg_rewrite_alias
    query = AsyncObsView.objects.using(alias)

    async def read():
        if shape == "count":
            return await query.acount()
        if shape == "exists":
            return await query.aexists()
        if shape == "aggregate":
            return await query.aaggregate(total=Sum("id"))
        if shape == "flat":
            return await stochelo.alist(query.values_list("code", flat=True))
        if shape == "values":
            return await stochelo.alist(query.values("code"))
        return await stochelo.alist(query)

    with connections[alias].cursor() as cur:
        cur.execute("CREATE SEQUENCE aobs_calls")
        try:
            cur.execute(
                "CREATE VIEW stochelo_aobs_view AS SELECT 1 AS id, 'ok'::text AS code "
                "WHERE 10 / (nextval('aobs_calls') - 1) > 0"
            )
            with stochelo.patch_django(), stochelo.direct_driver():
                with pytest.raises(DataError) as raised:
                    async_to_sync(read)()
                assert raised.value.__cause__.sqlstate == "22012"
                cur.execute("SELECT last_value FROM aobs_calls")
                assert cur.fetchone() == (1,)
                assert async_to_sync(query.acount)() == 1
                assert get_pool_stats().in_use_connections == 0
        finally:
            cur.execute("DROP VIEW IF EXISTS stochelo_aobs_view")
            cur.execute("DROP SEQUENCE aobs_calls")


@pytest.fixture(params=[None, 0])
def pg_direct_alias(pg_seeded, request):
    alias = "aobs_direct"
    cfg = _pg_cfg("django.db.backends.postgresql")
    cfg["OPTIONS"]["prepare_threshold"] = request.param
    _register_alias(alias, cfg)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize(
    "shape", ["models", "related", "flat", "values", "count", "exists", "aggregate"]
)
def test_pg_direct_propagates_first_query_error(pg_direct_alias, shape):
    query = AsyncObsLinkedView.objects.using(pg_direct_alias)

    def read():
        if shape == "count":
            return query.count()
        if shape == "exists":
            return query.exists()
        if shape == "aggregate":
            return query.aggregate(total=Sum("id"))
        if shape == "flat":
            return list(query.values_list("id", flat=True))
        if shape == "values":
            return list(query.values("id"))
        if shape == "related":
            return list(query.select_related("group"))
        return list(query)

    with connections[pg_direct_alias].cursor() as cur:
        cur.execute("CREATE SEQUENCE aobs_direct_calls")
        try:
            cur.execute(
                "CREATE VIEW stochelo_aobs_view AS SELECT 1 AS id, 1 AS group_id "
                "WHERE 10 / (nextval('aobs_direct_calls') - 1) > 0"
            )
            with stochelo.patch_django(), stochelo.direct_driver():
                with pytest.raises(DataError) as raised:
                    read()
                assert raised.value.__cause__.sqlstate == "22012"
                cur.execute("SELECT last_value FROM aobs_direct_calls")
                assert cur.fetchone() == (1,)
                assert query.count() == 1
        finally:
            cur.execute("DROP VIEW IF EXISTS stochelo_aobs_view")
            cur.execute("DROP SEQUENCE aobs_direct_calls")


@pytest.mark.parametrize("distinct_fields", [(), ("id",)])
def test_pg_sliced_distinct_exists_keeps_related_join(pg_seeded, distinct_fields):
    alias = pg_seeded["uni"]

    def rows():
        return (
            AsyncObsLinkedView.objects.using(alias)
            .select_related("group")
            .order_by("id")
            .distinct(*distinct_fields)
        )

    async def verify():
        async with stochelo.aatomic(using=alias):
            assert await rows().aexists()
            assert not await rows()[:1].aexists()
            assert not await rows().only("group__name")[:1].aexists()

    with connections[alias].cursor() as cursor:
        cursor.execute("CREATE VIEW stochelo_aobs_view AS SELECT 1 AS id, -1 AS group_id")
        try:
            assert rows().exists()
            assert not rows()[:1].exists()
            with stochelo.patch_django(), stochelo.direct_driver():
                assert rows().exists()
                assert not rows()[:1].exists()
                assert not rows().only("group__name")[:1].exists()
                asyncio.run(verify())
        finally:
            cursor.execute("DROP VIEW stochelo_aobs_view")


@pytest.mark.parametrize("negative", [False, True])
def test_pg_async_membership_with_column_expressions(pg_seeded, negative):
    alias = pg_seeded["uni"]
    condition = {"title__in": [F("code"), F("group__name"), "Archived"]}
    expected = ["item-2"] if negative else ["item-1", "item-3"]

    async def update():
        async with stochelo.aatomic(using=alias):
            rows = AsyncObsItem.objects.using(alias)
            assert await rows.filter(code="item-1").aupdate(title=F("code")) == 1
            selected = rows.exclude(**condition) if negative else rows.filter(**condition)
            assert [item.code async for item in selected] == expected
            assert await selected.aupdate(score=42) == len(expected)
            item, created = await rows.aupdate_or_create(
                code="item-1", title__in=[F("code")], defaults={"active": False}
            )
            assert not created and not item.active

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(update())
    saved = AsyncObsItem.objects.using(pg_seeded["std"])
    assert list(saved.filter(score=42).values_list("code", flat=True)) == expected
    assert not saved.get(code="item-1").active


def test_pg_unmanaged_annotated_counts(pg_seeded):
    alias = pg_seeded["uni"]

    def queries():
        groups = AsyncObsView.objects.using(alias).order_by("id").annotate(n=Count("pk"))
        return (
            groups,
            groups.filter(n__gt=1),
            groups[1:],
            groups.annotate(label=F("code")),
            groups.distinct(),
            groups.values("id", "code", "n"),
        )

    def totals(qs):
        return qs.count(), qs.aggregate(rows=Count("*"), total=Sum("n"))

    async def verify(expected):
        async with stochelo.aatomic(using=alias):
            for qs, (count, summary) in zip(queries(), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aaggregate(rows=Count("*"), total=Sum("n")) == summary

    with connections[alias].cursor() as cursor:
        cursor.execute(
            "CREATE VIEW stochelo_aobs_view(id, code) AS VALUES "
            "(1, 'a'::text), (1, 'b'), (2, 'b'), (2, 'b'), (3, 'z')"
        )
        try:
            expected = [totals(qs) for qs in queries()]
            assert [count for count, _ in expected] == [3, 2, 2, 4, 4, 4]
            with stochelo.patch_django(), stochelo.direct_driver():
                assert [totals(qs) for qs in queries()] == expected
                asyncio.run(verify(expected))
        finally:
            cursor.execute("DROP VIEW stochelo_aobs_view")


def test_pg_direct_refreshes_stale_plan_on_the_same_connection(pg_seeded):
    alias = pg_seeded["std"]

    def read():
        return list(AsyncObsView.objects.using(alias).values_list("id", "code"))

    with connections[alias].cursor() as cur, stochelo.patch_django(), stochelo.direct_driver():
        cur.execute("CREATE VIEW stochelo_aobs_view AS SELECT pg_backend_pid() AS id, 'a'::text AS code")
        try:
            [(pid, code)] = read()
            assert code == "a"
            cur.execute("SELECT pg_backend_pid()")
            assert cur.fetchone() != (pid,)
            cur.execute("DROP VIEW stochelo_aobs_view")
            cur.execute(
                "CREATE VIEW stochelo_aobs_view AS SELECT pg_backend_pid() AS id, 'b'::varchar(4) AS code"
            )
            assert read() == [(pid, "b")]
        finally:
            cur.execute("DROP VIEW IF EXISTS stochelo_aobs_view")
            stochelo.close_direct_connections()


@pytest.mark.parametrize("operation", ["count", "exists", "aggregate", "empty"])
def test_pg_invalid_deferred_summary_fields(pg_seeded, operation):
    from django.core.exceptions import FieldDoesNotExist

    alias = pg_seeded["uni"]

    def rows():
        items = AsyncObsItem.objects.using(alias)
        if operation == "empty":
            return items.defer("missing").none().distinct("id")
        return items.only("group__missing")

    expected = 0 if operation == "empty" else AsyncObsItem.objects.using(alias).count()
    args = (Count("pk"),) if operation == "aggregate" else ()

    def verify():
        with pytest.raises(FieldDoesNotExist, match="missing"):
            if operation == "empty":
                list(rows())
            else:
                getattr(rows(), operation)(*args)
        assert rows().values("id").count() == expected

    async def verify_async():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(FieldDoesNotExist, match="missing"):
                if operation == "empty":
                    await stochelo.alist(rows())
                else:
                    await getattr(rows(), f"a{operation}")(*args)
            assert await rows().values("id").acount() == expected

    verify()
    with stochelo.patch_django(), stochelo.direct_driver():
        verify()
        asyncio.run(verify_async())


def test_pg_deferred_distinct_row_counts(pg_seeded):
    alias = pg_seeded["uni"]

    def queries():
        rows = AsyncObsView.objects.using(alias).order_by("id")
        return (
            rows.only("id").distinct(),
            rows.defer("code").distinct()[2:],
            rows.only("id").annotate(n=Count("pk")).distinct(),
            rows.only("id").annotate(label=F("code")).distinct(),
        )

    def totals(qs):
        return qs.count(), qs.exists(), qs.aggregate(total=Count("*"))

    async def verify(expected):
        async with stochelo.aatomic(using=alias):
            for qs, (count, exists, summary) in zip(queries(), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await qs.aaggregate(total=Count("*")) == summary

    with connections[alias].cursor() as cursor:
        cursor.execute(
            "CREATE VIEW stochelo_aobs_view(id, code) AS VALUES "
            "(1, 'a'::text), (1, 'b'), (2, 'c')"
        )
        try:
            expected = [totals(qs) for qs in queries()]
            assert [count for count, _, _ in expected] == [2, 0, 2, 3]
            with stochelo.patch_django(), stochelo.direct_driver():
                assert [totals(qs) for qs in queries()] == expected
                asyncio.run(verify(expected))
        finally:
            cursor.execute("DROP VIEW stochelo_aobs_view")


def test_pg_pool_refreshes_stale_plan_on_the_same_connection(pg_seeded):
    alias = pg_seeded["uni"]

    async def read():
        return await stochelo.alist(AsyncObsView.objects.using(alias).values_list("id", "code"))

    with connections[alias].cursor() as cur, stochelo.patch_django(), stochelo.direct_driver():
        cur.execute("CREATE VIEW stochelo_aobs_view AS SELECT pg_backend_pid() AS id, 'a'::text AS code")
        try:
            [(pid, code)] = async_to_sync(read)()
            assert code == "a"
            cur.execute("DROP VIEW stochelo_aobs_view")
            cur.execute(
                "CREATE VIEW stochelo_aobs_view AS SELECT pg_backend_pid() AS id, 'b'::varchar(4) AS code"
            )
            assert async_to_sync(read)() == [(pid, "b")]
            assert get_pool_stats().in_use_connections == 0
        finally:
            cur.execute("DROP VIEW IF EXISTS stochelo_aobs_view")


def test_pg_grouped_select_related_point(pg_seeded):
    alias = pg_seeded["uni"]
    conn = connections[alias]

    def queries():
        links = AsyncObsPointLink.objects.using(alias).select_related("point").order_by("id")
        return (
            links.annotate(n=Count("pk")),
            links.only("id", "point__code").annotate(n=Count("point")).filter(n__gt=0),
        )

    def values(rows):
        return [(row.pk, row.point.code if row.point else None, row.n) for row in rows]

    async def verify(expected):
        async with stochelo.aatomic(using=alias):
            for qs, rows in zip(queries(), expected, strict=True):
                assert values(await stochelo.alist(qs)) == rows

    with conn.schema_editor() as editor:
        editor.create_model(AsyncObsPoint)
        editor.create_model(AsyncObsPointLink)
    try:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO stochelo_aobs_view (code, payload) VALUES (point(1, 2), '{}')")
        links = AsyncObsPointLink.objects.using(alias)
        links.create(point_id=1)
        links.create(point=None)
        expected = [values(qs) for qs in queries()]
        assert expected[0] == [(1, "point (1,2)", 1), (2, None, 1)]
        with stochelo.patch_django(), stochelo.direct_driver():
            assert [values(qs) for qs in queries()] == expected
            asyncio.run(verify(expected))
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(AsyncObsPointLink)
            editor.delete_model(AsyncObsPoint)


def test_pg_grouped_model_with_point_column(pg_seeded):
    alias = pg_seeded["uni"]
    conn = connections[alias]

    def queries():
        points = AsyncObsPoint.objects.using(alias).order_by("id")
        return (
            points.annotate(n=Count("pk")).values("id", "code", "n"),
            points.values("id", position=F("code")).annotate(n=Count("pk")),
            points.values("id", "code").annotate(n=Count("pk")).filter(n__gt=0)[:1],
        )

    def rows(qs):
        return qs.count(), qs.exists(), list(qs)

    async def verify(expected):
        async with stochelo.aatomic(using=alias):
            for qs, (count, exists, values) in zip(queries(), expected, strict=True):
                assert await qs.acount() == count
                assert await qs.aexists() == exists
                assert await stochelo.alist(qs) == values

    with conn.schema_editor() as editor:
        editor.create_model(AsyncObsPoint)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO stochelo_aobs_view (code, payload) VALUES (point(1, 2), '{}'), (point(3, 4), '{}')"
            )
        expected = [rows(qs) for qs in queries()]
        assert expected[0][0] == 2
        with stochelo.patch_django(), stochelo.direct_driver():
            assert [rows(qs) for qs in queries()] == expected
            asyncio.run(verify(expected))
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(AsyncObsPoint)


@pytest.mark.parametrize("path", ["sync", "pool", "sync_tx", "async_tx"])
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("model", [AsyncObsPoint, AsyncObsView])
def test_pg_reads_custom_columns_once(pg_rewrite_alias, path, observed, model):
    alias = pg_rewrite_alias
    conn = connections[alias]
    calls = []

    def observe(execute, sql, params, many, context):
        if not _is_tx_control_sql(sql):
            calls.append(sql)
        return execute(sql, params, many, context)

    async def read():
        if path == "async_tx":
            async with stochelo.aatomic(using=alias):
                return await stochelo.alist(query)
        return await stochelo.alist(query)

    with conn.cursor() as cur:
        cur.execute("CREATE SEQUENCE aobs_point_calls")
        try:
            cur.execute(
                "CREATE VIEW stochelo_aobs_view AS SELECT 1 AS id, "
                "point(nextval('aobs_point_calls'), 2) AS code, jsonb_build_object('a', 1) AS payload"
            )
            with stochelo.patch_django(), stochelo.direct_driver(), ExitStack() as stack:
                if observed:
                    stack.enter_context(conn.execute_wrapper(observe))
                if path == "sync_tx":
                    stack.enter_context(transaction.atomic(using=alias))
                query = model.objects.using(alias).filter(pk=1)
                if model is AsyncObsPoint:
                    query = query.values_list("code", "payload")
                    expected = [("point (1,2)", {"a": 1})]
                else:
                    query = query.values_list("code", flat=True)
                    expected = ["(1,2)"]
                result = list(query) if path == "sync" else async_to_sync(read)()
            cur.execute("SELECT last_value, is_called FROM aobs_point_calls")
            assert cur.fetchone() == (1, True)
            assert result == expected
            assert len(calls) == int(observed)
        finally:
            cur.execute("DROP VIEW IF EXISTS stochelo_aobs_view")
            cur.execute("DROP SEQUENCE aobs_point_calls")


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("projection", ["point", "jsonb"])
def test_pg_unmanaged_columns_follow_reopened_alias(pg_seeded, engine, projection):
    alias = "aobs_reopened"
    value = "nextval('aobs_view_calls')"
    expression = f"point({value}, 2)" if projection == "point" else f"to_jsonb({value})"
    with connections[pg_seeded["std"]].cursor() as observer:
        observer.execute("CREATE SEQUENCE aobs_view_calls")
        try:
            observer.execute(
                f"CREATE VIEW stochelo_aobs_view AS SELECT 1 AS id, {expression} AS code"
            )
            for threshold in (0, None, 2):
                cfg = _pg_cfg(engine)
                cfg["OPTIONS"]["prepare_threshold"] = threshold
                _register_alias(alias, cfg)
                try:
                    observer.execute("ALTER SEQUENCE aobs_view_calls RESTART WITH 1")
                    with stochelo.patch_django(), stochelo.direct_driver():
                        query = AsyncObsView.objects.using(alias)
                        first = list(query.values_list("code", flat=True))
                        second = [row.code for row in query.all()]
                    observer.execute("SELECT last_value FROM aobs_view_calls")
                    assert observer.fetchone() == (2,)
                    assert first == (["(1,2)"] if projection == "point" else ["1"])
                    assert second == (["(2,2)"] if projection == "point" else ["2"])
                finally:
                    stochelo.close_direct_connections()
                    _unregister_alias(alias)
        finally:
            observer.execute("DROP VIEW IF EXISTS stochelo_aobs_view")
            observer.execute("DROP SEQUENCE aobs_view_calls")


def _read_rewritten(alias, path, rewrite):
    async def read():
        query = AsyncObsItem.objects.using(alias).values_list("code", flat=True)
        if path == "async":
            async with stochelo.aatomic(using=alias):
                return await stochelo.alist(query)
        return await stochelo.alist(query)

    with stochelo.patch_django(), stochelo.direct_driver(), connections[alias].execute_wrapper(rewrite):
        if path == "sync":
            with transaction.atomic(using=alias):
                return async_to_sync(read)()
        return async_to_sync(read)()


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
def test_pg_async_wrapper_renders_composed_identifiers(pg_rewrite_alias, path):
    from psycopg import sql

    def rewrite(execute, statement, params, many, context):
        if _is_tx_control_sql(statement):
            return execute(statement, params, many, context)
        query = sql.SQL("SELECT {} FROM {} ORDER BY {}").format(
            sql.Identifier("code"), sql.Identifier("stochelo_aobs_group"), sql.Identifier("id")
        )
        return execute(query, None, many, context)

    assert _read_rewritten(pg_rewrite_alias, path, rewrite) == ["grp-1", "grp-2"]


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
def test_pg_async_wrapper_preserves_server_parameter_types(pg_rewrite_alias, path):
    from psycopg.types.numeric import Oid

    conn = connections[pg_rewrite_alias]
    conn.close()
    conn.settings_dict["OPTIONS"]["server_side_binding"] = True

    def rewrite(execute, statement, params, many, context):
        if _is_tx_control_sql(statement):
            return execute(statement, params, many, context)
        return execute("SELECT pg_typeof(%s)::text", (Oid(7),), many, context)

    assert _read_rewritten(pg_rewrite_alias, path, rewrite) == ["oid"]


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
def test_pg_async_wrapper_decodes_the_first_execution(pg_rewrite_alias, path):
    alias = pg_rewrite_alias
    group = AsyncObsGroup.objects.using(alias).first()
    calls = []

    def rewrite(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        calls.append(sql)
        return execute(
            "UPDATE stochelo_aobs_group SET name = name || %s WHERE id = %s RETURNING point(1, 2)",
            ("!", group.pk),
            many,
            context,
        )

    result = _read_rewritten(alias, path, rewrite)
    current = AsyncObsGroup.objects.using(alias).get(pk=group.pk)
    assert current.name == group.name + "!"
    assert result == ["(1,2)"]
    assert len(calls) == 1


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
@pytest.mark.parametrize(
    ("value", "params", "flag"),
    [("'100%'", (), False), ("%s", [("first",), ("second",)], True)],
)
def test_pg_async_wrapper_validates_before_writing(pg_rewrite_alias, path, value, params, flag):
    alias = pg_rewrite_alias

    def rewrite(execute, sql, args, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, args, many, context)
        return execute(
            f"INSERT INTO stochelo_aobs_group(code, name) VALUES ({value}, 'extra') RETURNING code",
            params,
            flag,
            context,
        )

    with pytest.raises(DatabaseError):
        _read_rewritten(alias, path, rewrite)
    assert not AsyncObsGroup.objects.using(alias).filter(name="extra").exists()


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
def test_pg_async_wrapper_keeps_result_timezone_and_statement_order(pg_rewrite_alias, path):
    alias = pg_rewrite_alias
    observed = []

    def rewrite(execute, sql, args, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, args, many, context)
        result = execute(
            "SELECT %(time value)s::timestamptz AS t; SELECT 1",
            {"time value": "2024-07-01 12:00+00"},
            many,
            context,
        )
        observed.append(context["cursor"].description[0].name)
        return result

    rows = _read_rewritten(alias, path, rewrite)
    assert [value.isoformat() for value in rows] == ["2024-07-01T08:00:00-04:00"]
    assert observed == ["t"]


@pytest.mark.parametrize("path", ["pool", "async"])
def test_pg_async_wrapper_uses_result_timezone_for_ranges(pg_rewrite_alias, path):
    def rewrite(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        return execute(
            "SELECT tstzrange('2026-01-15 17:00+00', '2026-07-15 16:00+00')",
            (),
            many,
            context,
        )

    [period] = _read_rewritten(pg_rewrite_alias, path, rewrite)
    assert period.lower.isoformat() == "2026-01-15T12:00:00-05:00"
    assert period.upper.isoformat() == "2026-07-15T12:00:00-04:00"


@pytest.mark.parametrize("path", ["pool", "async"])
@override_settings(USE_TZ=False, TIME_ZONE="UTC")
def test_pg_async_wrapper_uses_result_timezone_for_naive_values(pg_seeded, path):
    def rewrite(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        return execute(
            "SELECT timestamptz '2026-01-15 17:00+00', "
            "set_config('TimeZone', 'Asia/Kathmandu', false)",
            (),
            many,
            context,
        )

    [stamp] = _read_rewritten(pg_seeded["uni"], path, rewrite)
    assert stamp == datetime.datetime(2026, 1, 15, 22, 45)


@pytest.fixture
def pg_json_rows(pg_obs_aliases):
    alias = pg_obs_aliases["uni"]
    conn = connections[alias]
    with conn.schema_editor() as editor:
        editor.create_model(AsyncObsJson)
    try:
        yield AsyncObsJson.objects.using(alias)
    finally:
        with conn.schema_editor() as editor:
            editor.delete_model(AsyncObsJson)


@pytest.mark.parametrize("operation", ["create", "bulk_create", "update", "save", "bulk_update", "upsert"])
def test_async_json_expression_writes_in_transaction(pg_json_rows, operation):
    from django.db.models.functions import JSONArray, JSONObject

    rows = pg_json_rows
    alias = rows.db

    async def write():
        async with stochelo.aatomic(using=alias):
            value = JSONObject(numbers=JSONArray(models.Value(2), models.Value(3)))
            if operation == "create":
                await rows.acreate(pk=2, payload=value)
            elif operation == "bulk_create":
                await rows.abulk_create([AsyncObsJson(pk=2, payload=value)])
            elif operation == "update":
                assert await rows.aupdate(payload=value) == 1
            elif operation == "save":
                await AsyncObsJson(pk=1, payload=value).asave(using=alias, update_fields=["payload"])
            elif operation == "bulk_update":
                assert await rows.abulk_update([AsyncObsJson(pk=1, payload=value)], ["payload"]) == 1
            else:
                _, created = await rows.aupdate_or_create(pk=1, defaults={"payload": value})
                assert not created
            pk = 2 if operation in ("create", "bulk_create") else 1
            assert (await rows.aget(pk=pk)).payload == {"numbers": [2, 3]}
            raise RuntimeError("roll back")

    rows.create(pk=1, payload={"old": True})
    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(write())
    assert list(rows.values_list("payload", flat=True)) == [{"old": True}]


@pytest.mark.parametrize("invalid", ["untyped", "overflow"])
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_pg_json_array_rejects_invalid_write_filter(pg_json_rows, operation, invalid):
    from django.db.models.expressions import OutputFieldIsNoneError
    from django.db.models.functions import JSONArray

    rows = pg_json_rows
    rows.create(payload={"old": True})
    value = models.Value(None if invalid == "untyped" else 2**39)
    error = OutputFieldIsNoneError if invalid == "untyped" else DataError

    def filtered():
        match = rows.alias(items=JSONArray(value)).filter(items__isnull=False)
        return rows.filter(pk__in=match.values("pk")) if operation == "delete" else match

    async def write():
        async with stochelo.aatomic(using=rows.db):
            if operation == "delete":
                await filtered().adelete()
            else:
                await filtered().aupdate(payload={})

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(error), transaction.atomic(using=rows.db):
            if operation == "delete":
                filtered().delete()
            else:
                filtered().update(payload={})
        with pytest.raises(error):
            asyncio.run(write())
        assert list(rows.values_list("payload", flat=True)) == [{"old": True}]


def test_pg_json_array_casts_arguments_before_encoding(pg_json_rows):
    from django.db.models.functions import JSONArray

    rows = pg_json_rows
    rows.create(payload={})

    def arrays():
        return (
            rows.alias(short=models.Value("abcdef", output_field=models.CharField(max_length=3)))
            .annotate(
                items=JSONArray(
                    "short",
                    models.Value(Decimal("1.236"), output_field=models.DecimalField(max_digits=5, decimal_places=2)),
                    models.Value(2**39, output_field=models.BigIntegerField()),
                )
            )
            .values_list("items", flat=True)
        )

    expected = [["abc", 1.24, 2**39]]
    assert list(arrays()) == expected

    async def read():
        async with stochelo.aatomic(using=rows.db):
            return [items async for items in arrays()]

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(arrays()) == expected
        assert asyncio.run(read()) == expected


@pytest.mark.parametrize("operation", ["update", "bulk_update", "delete", "subquery_delete"])
def test_async_json_expression_filters_in_transaction(pg_json_rows, operation):
    from django.db.models.functions import JSONArray, JSONObject

    rows = pg_json_rows
    rows.bulk_create([AsyncObsJson(pk=i, payload={"value": i}) for i in (1, 2)])

    async def write():
        async with stochelo.aatomic(using=rows.db):
            if operation == "update":
                match = rows.alias(obj=JSONObject(key="pk")).filter(obj__key=1)
                assert await match.aupdate(payload={"value": 3}) == 1
            elif operation == "bulk_update":
                key = models.Case(models.When(pk=1, then=JSONArray("pk")), default=JSONArray(models.Value(0)))
                match = rows.alias(items=key).filter(items__0=1)
                batch = [AsyncObsJson(pk=i, payload={"value": 3}) for i in (1, 2)]
                assert await match.abulk_update(batch, ["payload"]) == 1
            else:
                match = rows.alias(items=JSONArray("pk")).filter(items__0=1)
                if operation == "subquery_delete":
                    match = rows.filter(pk__in=match.values("pk"))
                assert (await match.adelete())[0] == 1
            expected = [2] if operation.endswith("delete") else [3, 2]
            assert [v async for v in rows.order_by("pk").values_list("payload__value", flat=True)] == expected
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(write())
    assert list(rows.order_by("pk").values_list("payload__value", flat=True)) == [1, 2]


@pytest.mark.parametrize("path", ["pool", "sync", "async"])
def test_pg_async_wrapper_converts_json_after_reading(pg_rewrite_alias, path):
    alias = pg_rewrite_alias
    conn = connections[alias]
    query = AsyncObsJson.objects.using(alias).filter(pk=1)
    payload = {"key": "2", "count": 42}

    def instrument(execute, sql, params, many, context):
        if not _is_tx_control_sql(sql):
            sql += " /* instrumented */"
        return execute(sql, params, many, context)

    async def read():
        [obj] = await stochelo.alist(query.all())
        assert obj.payload == payload
        assert await stochelo.alist(query.values("payload")) == [{"payload": payload}]
        pairs = query.values_list("payload__key", "payload__count")
        assert await stochelo.alist(pairs) == [("2", 42)]

    async def read_in_transaction():
        async with stochelo.aatomic(using=alias):
            await read()

    with conn.cursor() as cur:
        cur.execute(
            "CREATE VIEW stochelo_aobs_json AS SELECT 1 AS id, "
            "jsonb_build_object('key', '2', 'count', 42) AS payload"
        )
        try:
            with stochelo.patch_django(), stochelo.direct_driver(), conn.execute_wrapper(instrument):
                if path == "sync":
                    with transaction.atomic(using=alias):
                        async_to_sync(read)()
                else:
                    async_to_sync(read_in_transaction if path == "async" else read)()
        finally:
            cur.execute("DROP VIEW stochelo_aobs_json")


@pytest.mark.parametrize("path", ["pool", "async"])
@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("date '2025-03-09'", datetime.date(2025, 3, 9)),
        ("interval '1 day 02:00:00'", datetime.timedelta(days=1, hours=2)),
    ],
)
def test_pg_async_wrapper_uses_result_connection_formats(pg_seeded, path, expr, expected):
    alias = "aobs_formats"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"]["options"] = "-c DateStyle=SQL,DMY -c IntervalStyle=postgres"

    def rewrite(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        return execute(f"SELECT {expr}", (), many, context)

    _register_alias(alias, cfg)
    try:
        connections[alias].ensure_connection()
        assert _read_rewritten(alias, path, rewrite) == [expected]
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("error", [False, True])
def test_pg_async_wrapper_never_lends_an_open_transaction(pg_rewrite_alias, error):
    alias = pg_rewrite_alias
    group = AsyncObsGroup.objects.using(alias).first()

    def rewrite(execute, sql, params, many, context):
        batch = (
            "SELECT 'ok'; /* second statement */ START TRANSACTION; "
            "UPDATE stochelo_aobs_group SET name = 'pending' WHERE id = %s"
        )
        if error:
            batch += "; SELECT 1 / 0"
        return execute(batch, (group.pk,), many, context)

    async def following():
        async with stochelo.aatomic(using=alias):
            return (await AsyncObsGroup.objects.using(alias).aget(pk=group.pk)).name

    try:
        if error:
            with pytest.raises(DatabaseError) as exc:
                _read_rewritten(alias, "pool", rewrite)
            assert exc.value.__cause__.sqlstate == "22012"
        else:
            assert _read_rewritten(alias, "pool", rewrite) == ["ok"]
        with stochelo.patch_django(), stochelo.direct_driver():
            assert async_to_sync(following)() == group.name
        assert AsyncObsGroup.objects.using(alias).get(pk=group.pk).name == group.name
    finally:
        close_async_wire_pools()


@pytest.mark.parametrize("path", ["pool", "async"])
def test_pg_async_wrapper_isolates_session_settings(pg_rewrite_alias, path):
    alias = pg_rewrite_alias

    def set_name(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        return execute("SELECT set_config('application_name', 'aobs_custom', false)", (), many, context)

    def read_name(execute, sql, params, many, context):
        return execute("SELECT current_setting('application_name')", (), many, context)

    try:
        before = _read_rewritten(alias, "pool", read_name)
        assert _read_rewritten(alias, path, set_name) == ["aobs_custom"]
        assert _read_rewritten(alias, "pool", read_name) == before
    finally:
        close_async_wire_pools()


@pytest.mark.parametrize("path", ["pool", "async"])
def test_pg_async_pool_isolates_settings_changed_by_function(pg_rewrite_alias, path):
    alias = pg_rewrite_alias

    def change(execute, sql, params, many, context):
        if _is_tx_control_sql(sql):
            return execute(sql, params, many, context)
        return execute("SELECT stochelo_aobs_set_zone()", (), many, context)

    def read(execute, sql, params, many, context):
        return execute("SELECT current_setting('TimeZone')", (), many, context)

    with connections[alias].cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION stochelo_aobs_set_zone() RETURNS text LANGUAGE SQL AS "
            "$$ SELECT set_config('TimeZone', 'Asia/Tokyo', false) $$"
        )
        try:
            assert _read_rewritten(alias, "pool", read) == ["America/Toronto"]
            assert _read_rewritten(alias, path, change) == ["Asia/Tokyo"]
            assert _read_rewritten(alias, "pool", read) == ["America/Toronto"]
        finally:
            close_async_wire_pools()
            cursor.execute("DROP FUNCTION stochelo_aobs_set_zone()")


def test_pg_async_execute_wrappers_single_stacked_combined_and_edge_cases(pg_seeded):
    uni = pg_seeded["uni"]
    seeded = pg_seeded["seeded"]
    g1 = seeded["groups"][0]
    conn = connections[uni]
    trace_var: contextvars.ContextVar[str] = contextvars.ContextVar("aobs_trace", default="none")

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Single execute_wrapper across full async ORM surface (pool)
        records: list[dict[str, Any]] = []

        def _observer(execute, sql, params, many, context):
            t0 = time.monotonic()
            err = None
            try:
                return execute(sql, params, many, context)
            except BaseException as exc:
                err = exc
                raise
            finally:
                records.append(
                    {
                        "sql": sql,
                        "params": params,
                        "many": many,
                        "alias": context["connection"].alias,
                        "rowcount": context["cursor"].rowcount,
                        "last_query": context["cursor"].last_query,
                        "duration": time.monotonic() - t0,
                        "trace": trace_var.get(),
                        "error": err,
                    }
                )

        reset_async_wire_telemetry()

        async def _run_with_trace():
            token = trace_var.set("trace-abc-123")
            try:
                return await _run_async_orm_surface(uni, seeded, "ew")
            finally:
                trace_var.reset(token)

        with conn.execute_wrapper(_observer):
            out = async_to_sync(_run_with_trace)()

        snap = get_async_wire_telemetry()
        assert out["cnt"] == 2
        assert out["bu_n"] == 2
        assert snap.fallback_reasons.get("execute_wrappers_active", 0) == 0, snap
        assert snap.async_wire_fallbacks == 0, snap
        assert snap.async_wire_executions >= 24, snap
        assert len(records) >= 26, records
        assert all(r["alias"] == uni for r in records)
        assert all(r["many"] is False for r in records)
        assert all(r["duration"] >= 0.0 for r in records)
        assert all(r["trace"] == "trace-abc-123" for r in records)
        assert all(r["error"] is None for r in records)

        # 2. Task-local execute_wrapper inside asyncio.run AND inside stochelo.aatomic()
        task_events: list[str] = []

        def _outer_wrp(execute, sql, params, many, context):
            task_events.append("enter:outer")
            try:
                return execute(f"{sql} /* outer_tag=1 */", params, many, context)
            finally:
                task_events.append("exit:outer")

        def _inner_wrp(execute, sql, params, many, context):
            task_events.append("enter:inner")
            assert sql.endswith("/* outer_tag=1 */")
            try:
                return execute(sql, params, many, context)
            finally:
                task_events.append("exit:inner")

        reset_async_wire_telemetry()

        async def _stacked_in_task():
            tconn = connections[uni]
            with tconn.execute_wrapper(_outer_wrp), tconn.execute_wrapper(_inner_wrp):
                c1 = await AsyncObsItem.objects.using(uni).acount()
                async with stochelo.aatomic(using=uni):
                    obj = await AsyncObsItem.objects.using(uni).acreate(
                        group=g1,
                        code="ew-tx-1",
                        title="InAatomic",
                        score=55,
                        created_at=_base_dt(40),
                    )
                    got = await AsyncObsItem.objects.using(uni).aget(pk=obj.pk)
                    await AsyncObsItem.objects.using(uni).filter(pk=obj.pk).adelete()
                return c1, got.score

        c1, got_score = asyncio.run(_stacked_in_task())
        assert c1 == 3 and got_score == 55
        # acount (1) + acreate (1) + aget (1) + M2M adelete (SELECT pk + DELETE through + DELETE item = 3) = 6 SQL queries
        assert task_events == [
            "enter:outer",
            "enter:inner",
            "exit:inner",
            "exit:outer",
        ] * 6
        snap_st = get_async_wire_telemetry()
        assert snap_st.async_wire_executions == 4, snap_st
        assert snap_st.async_wire_fallbacks == 0, snap_st

        # 3. Proof that SQL mutation reaches PostgreSQL server on Rust async wire
        marker = "/* async_wire_trace=00-deadbeef-01 */"
        pg_seen_hits: list[str] = []

        def _current_query_mutator(execute, sql, params, many, context):
            pg_seen_hits.append(sql)
            return execute(
                f'SELECT current_query() FROM "stochelo_aobs_item" LIMIT 1 {marker}',
                (),
                many,
                context,
            )

        reset_async_wire_telemetry()
        with conn.execute_wrapper(_current_query_mutator):
            seen_pg = async_to_sync(stochelo.alist)(
                AsyncObsItem.objects.using(uni).values_list("title", flat=True)[:1]
            )
        assert len(seen_pg) == 1 and marker in seen_pg[0]
        assert len(pg_seen_hits) == 1
        snap_mut = get_async_wire_telemetry()
        assert snap_mut.async_wire_executions == 1
        assert snap_mut.async_wire_fallbacks == 0

        # 4. Combined CaptureQueriesContext + DEBUG=True + stacked execute_wrapper + Sentry CursorWrapper patch
        #    verifying zero double-logging and zero double-firing
        comb_events: list[str] = []
        comb_spans: list[dict[str, Any]] = []
        comb_wrp_sqls: list[str] = []
        suffix = " /* traceparent=00-abcdef01-01 */"

        def _sqlcommenter(execute, sql, params, many, context):
            comb_events.append(f"ew_enter:{len(conn.queries_log)}")
            mutated = f"{sql}{suffix}"
            comb_wrp_sqls.append(mutated)
            try:
                return execute(mutated, params, many, context)
            finally:
                comb_events.append(f"ew_exit:{len(conn.queries_log)}")

        reset_async_wire_telemetry()
        conn.queries_log.clear()

        async def _comb_queries():
            rows = await stochelo.alist(
                AsyncObsItem.objects.using(uni).filter(active=True).order_by("id")
            )
            assert len(rows) == 2
            assert await AsyncObsItem.objects.using(uni).acount() == 3
            assert await AsyncObsItem.objects.using(uni).filter(code="item-1").aexists() is True
            assert await AsyncObsItem.objects.using(uni).aaggregate(s=Sum("score")) == {"s": 200}
            obj = await AsyncObsItem.objects.using(uni).acreate(
                group=g1, code="comb-1", title="Comb", score=9, created_at=_base_dt(41)
            )
            await AsyncObsItem.objects.using(uni).filter(pk=obj.pk).aupdate(score=19)
            await AsyncObsItem.objects.using(uni).filter(pk=obj.pk).adelete()

        with override_settings(DEBUG=True):
            with _install_sentry_like_cursor_patch(comb_spans, events=comb_events):
                with conn.execute_wrapper(_sqlcommenter):
                    with CaptureQueriesContext(conn) as comb_ctx:
                        async_to_sync(_comb_queries)()

        snap_comb = get_async_wire_telemetry()
        # alist(1) + acount(1) + aexists(1) + aaggregate(1) + acreate(1) + aupdate(1) + M2M adelete(3) = 9 SQL statements
        comb_orm_captured = [q for q in comb_ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
        assert len(comb_orm_captured) == 9, comb_orm_captured
        assert len(comb_spans) == 9, comb_spans
        assert len(comb_wrp_sqls) == 9, comb_wrp_sqls
        assert all(s["is_direct_wire_wrapper"] for s in comb_spans)
        assert all(s["is_cursor_debug_wrapper"] for s in comb_spans)
        assert all(suffix.strip() in q["sql"] for q in comb_orm_captured)
        assert snap_comb.async_wire_executions == 7, snap_comb
        assert snap_comb.async_wire_fallbacks == 0, snap_comb

        # 5. Exception propagation through wrapper + CaptureQueriesContext (no double log / double call)
        err_seen: list[BaseException] = []

        def _err_observer(execute, sql, params, many, context):
            try:
                return execute(sql, params, many, context)
            except BaseException as exc:
                err_seen.append(exc)
                raise

        with conn.execute_wrapper(_err_observer):
            with CaptureQueriesContext(conn) as dup_ctx:
                with pytest.raises(IntegrityError):
                    async_to_sync(AsyncObsItem.objects.using(uni).acreate)(
                        group=g1, code="item-1", title="WrpDup", score=1, created_at=_base_dt(42)
                    )
        assert len(err_seen) == 1 and isinstance(err_seen[0], IntegrityError)
        assert len(dup_ctx.captured_queries) == 1

        bad_calls: list[str] = []

        def _break_sql(execute, sql, params, many, context):
            bad_calls.append(sql)
            return execute("SELECT * FROM nonexistent_stochelo_aobs_xyz", (), many, context)

        with conn.execute_wrapper(_break_sql):
            with CaptureQueriesContext(conn) as bad_ctx:
                with pytest.raises(DatabaseError):
                    async_to_sync(AsyncObsItem.objects.using(uni).acount)()
        assert len(bad_calls) == 1
        assert len(bad_ctx.captured_queries) == 1
        assert "nonexistent_stochelo_aobs_xyz" in bad_ctx.captured_queries[0]["sql"]

        # 6. Dict-param mutation on pool, rust_session, and aatomic (zero double-invocation)
        dict_calls: list[str] = []

        def _dict_mutator(execute, sql, params, many, context):
            dict_calls.append(sql)
            return execute(
                'SELECT "stochelo_aobs_item"."code" FROM "stochelo_aobs_item" '
                'WHERE "stochelo_aobs_item"."code" = %(code)s',
                {"code": "item-2"},
                many,
                context,
            )

        with conn.execute_wrapper(_dict_mutator):
            with CaptureQueriesContext(conn) as dict_ctx:
                res_pool = async_to_sync(stochelo.alist)(
                    AsyncObsItem.objects.using(uni).values_list("code", flat=True)
                )
        assert res_pool == ["item-2"]
        assert len(dict_calls) == 1
        assert len(dict_ctx.captured_queries) == 1

        dict_calls.clear()

        async def _dict_in_aatomic():
            async with stochelo.aatomic(using=uni):
                return await stochelo.alist(
                    AsyncObsItem.objects.using(uni).values_list("code", flat=True)
                )

        with conn.execute_wrapper(_dict_mutator):
            res_tx = async_to_sync(_dict_in_aatomic)()
        assert res_tx == ["item-2"]
        assert len(dict_calls) == 1

        # 7. Wrapper blocker and silent short-circuit execute zero DB queries
        blocked: list[str] = []

        def _blocker(execute, sql, params, many, context):
            blocked.append(sql)
            raise AsyncWrapperBlockedError("denied")

        reset_async_wire_telemetry()
        with conn.execute_wrapper(_blocker):
            with pytest.raises(AsyncWrapperBlockedError):
                async_to_sync(stochelo.alist)(AsyncObsItem.objects.using(uni).all())
            with pytest.raises(AsyncWrapperBlockedError):
                async_to_sync(AsyncObsItem.objects.using(uni).acount)()
            with pytest.raises(AsyncWrapperBlockedError):
                async_to_sync(AsyncObsItem.objects.using(uni).filter(code="item-1").aupdate)(
                    score=999
                )
        assert len(blocked) == 3
        snap_blk = get_async_wire_telemetry()
        assert snap_blk.async_wire_executions == 0
        assert snap_blk.async_wire_fallbacks == 0

        silent_seen: list[str] = []

        def _silent(execute, sql, params, many, context):
            silent_seen.append(sql)
            return None

        reset_async_wire_telemetry()
        with conn.execute_wrapper(_silent):
            assert async_to_sync(stochelo.alist)(AsyncObsItem.objects.using(uni).all()) == []
            assert async_to_sync(AsyncObsItem.objects.using(uni).acount)() == 0
            assert async_to_sync(AsyncObsItem.objects.using(uni).aexists)() is False
            assert async_to_sync(AsyncObsItem.objects.using(uni).aaggregate)(
                total=Sum("score")
            ) == {"total": None}
            assert (
                async_to_sync(AsyncObsItem.objects.using(uni).filter(code="item-1").aupdate)(
                    score=555
                )
                == 0
            )
            assert async_to_sync(AsyncObsItem.objects.using(uni).filter(code="item-1").adelete)() == (
                0,
                {},
            )
        assert len(silent_seen) == 6
        snap_sil = get_async_wire_telemetry()
        assert snap_sil.async_wire_executions == 0
        # Confirm database state was untouched by silent short-circuit
        assert AsyncObsItem.objects.using(uni).get(code="item-1").score == 80

        # 8. execute_wrapper inside sync transaction.atomic() (rust_session path):
        #    reads, writes, dict-param mutation, and clean rollback
        rs_seen: list[str] = []

        def _rs_obs(execute, sql, params, many, context):
            rs_seen.append(sql)
            return execute(sql, params, many, context)

        reset_async_wire_telemetry()
        with conn.execute_wrapper(_rs_obs):
            with transaction.atomic(using=uni):
                async def _rs_work():
                    obj = await AsyncObsItem.objects.using(uni).acreate(
                        group=g1,
                        code="rs-wrp-1",
                        title="RsWrp",
                        score=31,
                        created_at=_base_dt(45),
                    )
                    got = await AsyncObsItem.objects.using(uni).aget(pk=obj.pk)
                    await AsyncObsItem.objects.using(uni).filter(pk=obj.pk).aupdate(score=32)
                    return got.score

                rs_score = async_to_sync(_rs_work)()
                transaction.set_rollback(True, using=uni)

        assert rs_score == 31
        assert not AsyncObsItem.objects.using(uni).filter(code="rs-wrp-1").exists()
        rs_orm_seen = [s for s in rs_seen if not _is_tx_control_sql(s)]
        assert len(rs_orm_seen) == 3, rs_orm_seen
        snap_rs = get_async_wire_telemetry()
        assert snap_rs.async_wire_executions == 3, snap_rs
        assert snap_rs.async_wire_fallbacks == 0, snap_rs

        # Dict-param mutation inside rust_session path executes on same session with zero double-call
        rs_dict_calls: list[str] = []

        def _rs_dict_mut(execute, sql, params, many, context):
            rs_dict_calls.append(sql)
            return execute(
                'SELECT "stochelo_aobs_item"."code" FROM "stochelo_aobs_item" '
                'WHERE "stochelo_aobs_item"."code" = %(code)s',
                {"code": "item-1"},
                many,
                context,
            )

        with transaction.atomic(using=uni):
            with conn.execute_wrapper(_rs_dict_mut):
                rs_dict_res = async_to_sync(stochelo.alist)(
                    AsyncObsItem.objects.using(uni).values_list("code", flat=True)
                )
        assert rs_dict_res == ["item-1"]
        assert len(rs_dict_calls) == 1

        # 9. Mid-I/O cancellation inside stochelo.aatomic() while execute_wrapper is active:
        #    wrapper finally runs, uncommitted write rolls back, zero pool slots leaked
        async def _mid_io_cancel_with_wrapper():
            target_pk = seeded["items"][0].pk
            lock_ready = asyncio.Event()
            release_lock = asyncio.Event()
            waiter_entered = asyncio.Event()
            wrp_exits: list[str] = []

            def _cancel_wrp(execute, sql, params, many, context):
                try:
                    return execute(sql, params, many, context)
                finally:
                    wrp_exits.append(sql)

            async def _holder():
                async with stochelo.aatomic(using=uni):
                    await (
                        AsyncObsItem.objects.using(uni)
                        .select_for_update()
                        .aget(pk=target_pk)
                    )
                    lock_ready.set()
                    await release_lock.wait()

            async def _waiter():
                await lock_ready.wait()
                with connections[uni].execute_wrapper(_cancel_wrp):
                    async with stochelo.aatomic(using=uni):
                        await AsyncObsItem.objects.using(uni).acreate(
                            group=g1,
                            code="cancel-wrp-row",
                            title="CancelWrp",
                            score=1,
                            created_at=_base_dt(46),
                        )
                        waiter_entered.set()
                        await (
                            AsyncObsItem.objects.using(uni)
                            .select_for_update()
                            .aget(pk=target_pk)
                        )

            t_holder = asyncio.create_task(_holder())
            t_waiter = asyncio.create_task(_waiter())
            await waiter_entered.wait()
            await asyncio.sleep(0.05)
            t_waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_waiter
            release_lock.set()
            await t_holder
            return wrp_exits

        cancel_exits = asyncio.run(_mid_io_cancel_with_wrapper())
        assert len(cancel_exits) >= 2
        assert not AsyncObsItem.objects.using(uni).filter(code="cancel-wrp-row").exists()

        # 10. Monkeypatched CursorDebugWrapper.execute detected and invoked cleanly in async
        orig_dbg_exec = CursorDebugWrapper.execute
        dbg_patch_hits: list[str] = []

        def _patched_dbg_exec(self, sql, params=None):
            dbg_patch_hits.append(str(sql))
            return orig_dbg_exec(self, sql, params)

        CursorDebugWrapper.execute = _patched_dbg_exec
        try:
            reset_async_wire_telemetry()
            with CaptureQueriesContext(conn) as dbg_p_ctx:
                cnt_dp = async_to_sync(AsyncObsItem.objects.using(uni).acount)()
            assert cnt_dp == 3
            assert len(dbg_patch_hits) == 1
            assert len(dbg_p_ctx.captured_queries) == 1
            snap_dp = get_async_wire_telemetry()
            assert snap_dp.async_wire_executions == 1
            assert snap_dp.async_wire_fallbacks == 0
        finally:
            CursorDebugWrapper.execute = orig_dbg_exec

        assert get_pool_stats().in_use_connections == 0


@pytest.mark.parametrize("installed", [False, True])
def test_sqlite_tuple_iterator_uses_transaction_worker(sqlite_file_alias, installed):
    alias, _, _ = sqlite_file_alias
    groups = AsyncObsGroup.objects.using(alias)

    async def read():
        async with stochelo.aatomic(using=alias):
            await groups.acreate(code="pending", name="first")
            await groups.acreate(code="pending2", name="second")
            pairs = groups.filter(code__startswith="pending").values_list("code", "name")
            assert [pair async for pair in pairs.aiterator(chunk_size=1)] == [
                ("pending", "first"), ("pending2", "second"),
            ]
            assert pairs._result_cache is None
            raise ValueError("rollback")

    with ExitStack() as stack:
        if installed:
            stack.enter_context(stochelo.patch_django())
        with pytest.raises(ValueError, match="rollback"):
            asyncio.run(read())
    assert not groups.filter(code__startswith="pending").exists()


def test_sqlite_async_get_or_create_reuses_atomic_connection(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    owner = connections[alias]
    calls = []

    def remember_owner():
        calls.append(connections[alias])
        transaction.on_commit(lambda: calls.append("committed"), using=alias)
        return "new"

    async def write():
        existing, created = await rows.aget_or_create(code="staged")
        assert not created and existing.name == "pending"
        obj, created = await rows.aget_or_create(code="added", defaults={"name": remember_owner})
        assert created and obj.name == "new"
        assert await sync_to_async(rows.get)(pk=obj.pk) == obj

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            rows.create(code="staged", name="pending")
            asyncio.run(write())
            assert calls == [owner]
            assert rows.get(code="added").name == "new"
            assert not owner.allow_thread_sharing
            transaction.set_rollback(True, using=alias)
        assert not rows.filter(code__in=["added", "staged"]).exists()
        assert calls == [owner]


def test_sqlite_async_iteration_inside_sync_savepoint(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def read():
        values = rows.filter(code__startswith="probe").order_by("code").values_list("id", "name")
        result = [pair async for pair in values]
        assert values._result_cache == result
        assert [pair async for pair in rows.filter(id__in=[]).values_list("id", "name")] == []
        return result

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        with transaction.atomic(using=alias):
            staged = rows.create(code="probe", name="pending")
            assert asyncio.run(read()) == [(staged.pk, staged.name)]
            transaction.set_rollback(True, using=alias)
        assert asyncio.run(read()) == []
        assert not connections[alias].allow_thread_sharing


def test_sqlite_async_worker_restores_connection_after_error_and_commit(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    owner = connections[alias]
    callbacks = []

    def get_connection():
        return connections[alias]

    def fail():
        assert get_connection() is owner
        transaction.on_commit(lambda: callbacks.append("failed"), using=alias)
        raise ValueError("stop")

    def read_and_register():
        assert get_connection() is owner
        transaction.on_commit(lambda: callbacks.append("saved"), using=alias)
        return rows.get(code="retry").name

    async def write():
        with pytest.raises(ValueError, match="stop"):
            await rows.aget_or_create(code="retry", defaults={"name": fail})
        assert not owner.allow_thread_sharing
        obj, created = await rows.aget_or_create(code="retry", defaults={"name": "committed"})
        assert created and await sync_to_async(read_and_register)() == obj.name
        assert await sync_to_async(get_connection, thread_sensitive=False)() is not owner

    with stochelo.patch_django(), stochelo.direct_driver():
        worker = asyncio.run(sync_to_async(get_connection)())
        with transaction.atomic(using=alias):
            asyncio.run(write())
            assert callbacks == []
        assert asyncio.run(sync_to_async(get_connection)()) is worker
        assert callbacks == ["saved"]
        assert not owner.allow_thread_sharing
        assert rows.get(code="retry").name == "committed"


def test_sqlite_cancelled_fallback_finishes_before_rollback(sqlite_file_alias):
    import threading

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    resume = threading.Event()

    async def write():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def pause():
            loop.call_soon_threadsafe(started.set)
            resume.wait()
            return "cancelled"

        task = asyncio.create_task(rows.aget_or_create(code="cancelled", defaults={"name": pause}))
        ready = asyncio.create_task(started.wait())
        try:
            await asyncio.wait((task, ready), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                await task
                pytest.fail("The write did not evaluate its default.")
            task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
            ready.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            asyncio.run(write())
            assert transaction.get_rollback(using=alias)
            assert not connections[alias].allow_thread_sharing
        assert not rows.filter(code="cancelled").exists()


def test_sqlite_worker_keeps_its_own_atomic_block(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def write():
        worker_block = transaction.atomic(using=alias)
        await sync_to_async(worker_block.__enter__)()
        try:
            with pytest.raises(TransactionManagementError, match="already owns"):
                await rows.aget_or_create(code="conflict", defaults={"name": "blocked"})
        finally:
            await sync_to_async(worker_block.__exit__)(None, None, None)

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        asyncio.run(write())
        assert not rows.filter(code="conflict").exists()


def test_sqlite_atomic_workers_serialize_concurrent_get_or_create(sqlite_file_alias):
    from asgiref.sync import SyncToAsync, ThreadSensitiveContext

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    original = SyncToAsync.__call__
    enter = transaction.Atomic.__enter__

    async def insert():
        async with ThreadSensitiveContext():
            row, created = await rows.aget_or_create(code="once", defaults={"name": "first"})
            return row.pk, created

    async def both():
        return await asyncio.gather(insert(), insert())

    with stochelo.patch_django(), stochelo.direct_driver():
        assert SyncToAsync.__call__ is original
        with transaction.atomic(using=alias):
            first, second = asyncio.run(both())
            assert first[0] == second[0]
            assert first[1] != second[1]
            assert not connections[alias].allow_thread_sharing
            transaction.set_rollback(True, using=alias)
        assert not rows.filter(code="once").exists()
    assert SyncToAsync.__call__ is original
    assert transaction.Atomic.__enter__ is enter


@pytest.mark.parametrize("reuse", [False, True])
def test_sqlite_expired_atomic_cannot_lend_a_new_transaction(sqlite_file_alias, reuse):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def read():
        return [row async for row in rows.all()]

    with stochelo.patch_django(), stochelo.direct_driver(), asyncio.Runner() as runner:
        block = transaction.atomic(using=alias)
        with block:
            assert runner.run(read())
        with block if reuse else transaction.atomic(using=alias):
            with pytest.raises(TransactionManagementError, match="no longer active"):
                runner.run(sync_to_async(rows.count)())
        assert not connections[alias].allow_thread_sharing


def test_sqlite_sync_atomic_blocks_asyncio_run_fallbacks(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def write():
        return await AsyncObsGroup.objects.using(alias).acreate(code="guard", name="guard")

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            with transaction.atomic(using="default"):
                with pytest.raises(NotSupportedError, match="separate connection"):
                    asyncio.run(rows.aget_or_create(code="multi"))
            with pytest.raises(NotSupportedError, match="separate connection"):
                asyncio.run(write())
            obj = async_to_sync(write)()
            assert rows.get(pk=obj.pk).name == "guard"
            transaction.set_rollback(True, using=alias)
        assert not rows.filter(code="guard").exists()


def _cancel_next_worker_call(monkeypatch):
    import stochelo.async_wire as wire

    dispatch = wire.sync_to_async

    def interrupt(func, **kwargs):
        monkeypatch.setattr(wire, "sync_to_async", dispatch)

        async def submit(*args):
            for task in asyncio.all_tasks():
                task.cancel()
            await asyncio.sleep(0)
            return await dispatch(func, **kwargs)(*args)

        return submit

    monkeypatch.setattr(wire, "sync_to_async", interrupt)


@pytest.mark.parametrize("when", ["enter", "nested", "write"])
def test_sqlite_repeated_cancellation_finishes_rollback(sqlite_file_alias, monkeypatch, when):
    from django.db.models.signals import post_save
    import stochelo.async_wire as wire

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []
    enter = wire._WorkerAtomic.__enter__

    async def scenario():
        loop = asyncio.get_running_loop()
        owner = asyncio.current_task()

        def cancel():
            _cancel_next_worker_call(monkeypatch)
            owner.cancel()

        def cancel_entry(block):
            result = enter(block)
            loop.call_soon_threadsafe(cancel)
            return result

        def cancel_write(**kwargs):
            loop.call_soon_threadsafe(cancel)

        if when == "enter":
            monkeypatch.setattr(wire._WorkerAtomic, "__enter__", cancel_entry)
        async with stochelo.aatomic(using=alias):
            if when == "enter":
                pytest.fail("cancelled entry succeeded")
            await sync_to_async(transaction.on_commit)(lambda: events.append("commit"), using=alias)
            if when == "nested":
                monkeypatch.setattr(wire._WorkerAtomic, "__enter__", cancel_entry)
                async with stochelo.aatomic(using=alias):
                    pytest.fail("cancelled nested entry succeeded")
            else:
                post_save.connect(cancel_write, sender=AsyncObsGroup)
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await rows.acreate(code="cancelled", name="cancelled")
                finally:
                    post_save.disconnect(cancel_write, sender=AsyncObsGroup)

    if when == "write":
        asyncio.run(scenario())
    else:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())
    assert asyncio.run(sync_to_async(transaction.get_autocommit)(using=alias))
    assert not rows.filter(code="cancelled").exists()
    assert events == []


@pytest.mark.parametrize("rollback", [False, True])
def test_sqlite_shutdown_closes_queued_transaction(sqlite_file_alias, monkeypatch, rollback):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="queued", name="queued")
            await sync_to_async(transaction.on_commit)(lambda: events.append("queued"), using=alias)
            _cancel_next_worker_call(monkeypatch)
            if rollback:
                raise ValueError("rollback")

    def next_request():
        assert transaction.get_autocommit(using=alias)
        assert not rows.filter(code="queued").exists()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(write())
    asyncio.run(sync_to_async(next_request)())
    assert events == []


@pytest.mark.parametrize("rollback", [False, True])
def test_worker_commit_hooks_from_event_loop_follow_savepoints(sqlite_file_alias, rollback):
    from asgiref.sync import ThreadSensitiveContext

    alias, _, _ = sqlite_file_alias
    events = []

    async def scenario():
        async with stochelo.aatomic(using=alias):
            transaction.on_commit(lambda: events.append("first"), using=alias)
            await sync_to_async(transaction.on_commit)(lambda: events.append("second"), using=alias)
            with pytest.raises(TypeError):
                transaction.on_commit(None, using=alias)
            async with ThreadSensitiveContext():
                with pytest.raises(TransactionManagementError):
                    transaction.on_commit(lambda: events.append("wrong"), using=alias)
            try:
                async with stochelo.aatomic(using=alias):
                    transaction.on_commit(lambda: events.append("nested"), using=alias)
                    if rollback:
                        raise ValueError("undo")
            except ValueError:
                pass
            transaction.on_commit(lambda: events.append("last"), using=alias)
            assert not events

    asyncio.run(scenario())
    assert events == (["first", "second"] if rollback else ["first", "second", "nested"]) + ["last"]


def test_worker_rolls_back_on_hook_registration_error(sqlite_file_alias, monkeypatch):
    from django.db.backends.base.base import BaseDatabaseWrapper

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []
    original = BaseDatabaseWrapper.on_commit

    def callback():
        events.append("unexpected")

    def register(conn, func, robust=False):
        original(conn, func, robust=robust)
        if func is callback:
            raise RuntimeError("cannot register")

    async def scenario():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="prior", name="prior")
            with pytest.raises(RuntimeError, match="cannot register"):
                async with stochelo.aatomic(using=alias):
                    await rows.acreate(code="discarded", name="discarded")
                    transaction.on_commit(callback, using=alias)
            transaction.on_commit(lambda: events.append("prior"), using=alias)

    monkeypatch.setattr(BaseDatabaseWrapper, "on_commit", register)
    with stochelo.patch_django():
        asyncio.run(scenario())
    assert events == ["prior"]
    assert list(rows.filter(code__in=["prior", "discarded"]).values_list("code", flat=True)) == events


def test_sqlite_on_commit_can_start_another_worker_transaction(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []

    async def committed():
        assert await rows.filter(code="first").aexists()
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="callback", name="callback")
        events.append("callback")

    async def scenario():
        ready = asyncio.Event()
        waiting = asyncio.Event()

        async def first():
            async with stochelo.aatomic(using=alias):
                await rows.acreate(code="first", name="first")
                await sync_to_async(transaction.on_commit)(async_to_sync(committed), using=alias)
                ready.set()
                await waiting.wait()
                assert not events

        async def second():
            await ready.wait()
            waiting.set()
            async with stochelo.aatomic(using=alias):
                assert await rows.filter(code="callback").aexists()
                events.append("second")

        await asyncio.wait_for(asyncio.gather(first(), second()), 5)

    with stochelo.patch_django():
        async_to_sync(scenario)()
    assert events == ["callback", "second"]


def test_shadow_transaction_registers_callbacks_on_the_worker(pg_seeded):
    alias = pg_seeded["uni"]
    rows = AsyncObsGroup.objects.using(alias)
    events = []

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="pending", name="pending")
            transaction.on_commit(lambda: events.append(rows.get(code="pending").name), using=alias)
            assert events == []

    with stochelo.patch_django(), stochelo.shadow_check(sample_rate=1.0):
        asyncio.run(write())
    assert events == ["pending"]


def test_postgres_worker_on_commit_preserves_other_transactions(pg_seeded):
    import psycopg

    alias = "aobs_commit_cursor"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"]["cursor_factory"] = psycopg.ClientCursor
    _register_alias(alias, cfg)
    groups = AsyncObsGroup.objects.using(alias)
    other = groups.using(pg_seeded["uni"])

    async def committed():
        assert await other.filter(code="pending").aexists()
        await groups.acreate(code="callback", name="callback")

    async def scenario():
        async with stochelo.aatomic(using=other.db):
            await other.acreate(code="pending", name="pending")
            async with stochelo.aatomic(using=alias):
                await sync_to_async(transaction.on_commit)(async_to_sync(committed), using=alias)
                assert not await groups.filter(code="callback").aexists()
            raise ValueError("rollback outer")

    try:
        with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(ValueError, match="rollback outer"):
            async_to_sync(scenario)()
        assert groups.filter(code="callback").exists()
        assert not other.filter(code="pending").exists()
    finally:
        _unregister_alias(alias)


def test_sqlite_aatomic_respects_sync_transaction(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def nested():
        async with stochelo.aatomic(using=alias):
            await AsyncObsGroup.objects.using(alias).acreate(code="nested", name="inner")

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=alias):
            with pytest.raises(NotSupportedError, match="async_to_sync"):
                asyncio.run(nested())
            rows.create(code="pending", name="outer")
            async_to_sync(nested)()
            assert rows.filter(code="nested").exists()
            transaction.set_rollback(True, using=alias)
        assert not rows.filter(code__in=["pending", "nested"]).exists()


@pytest.mark.parametrize("when", ["before_exit", "released", "rolled_back"])
def test_sqlite_cancellation_at_savepoint_exit(sqlite_file_alias, monkeypatch, when):
    import stochelo.async_wire as wire

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []

    async def child():
        async with stochelo.aatomic(using=alias) as state:
            await rows.acreate(code="child", name="child")
            await sync_to_async(transaction.on_commit)(lambda: events.append("child"), using=alias)
            owner = asyncio.current_task()
            if when == "before_exit":
                owner.cancel()
                return
            if when == "rolled_back":
                await sync_to_async(transaction.set_rollback)(True, using=alias)
            loop = asyncio.get_running_loop()
            target = state.sync_atomic_stack[-1]
            exit_block = wire._DjangoAtomic.__exit__

            def cancel(block, *args):
                result = exit_block(block, *args)
                if block is target:
                    loop.call_soon_threadsafe(owner.cancel)
                return result

            monkeypatch.setattr(wire._DjangoAtomic, "__exit__", cancel)

    async def scenario():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="kept", name="kept")
            await sync_to_async(transaction.on_commit)(lambda: events.append("kept"), using=alias)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(child())

    asyncio.run(scenario())
    assert events == ([] if when == "released" else ["kept"])
    assert list(rows.filter(code__in=["kept", "child"]).values_list("code", flat=True)) == events


def test_sqlite_cancelled_entry_releases_worker(sqlite_file_alias, monkeypatch):
    import stochelo.async_wire as wire

    alias, _, _ = sqlite_file_alias
    enter = wire._WorkerAtomic.__enter__

    async def scenario():
        loop = asyncio.get_running_loop()

        def cancel(block):
            result = enter(block)
            loop.call_soon_threadsafe(child.cancel)
            return result

        async def open_transaction():
            async with stochelo.aatomic(using=alias):
                pytest.fail("cancelled transaction entered")

        monkeypatch.setattr(wire._WorkerAtomic, "__enter__", cancel)
        child = asyncio.create_task(open_transaction())
        with pytest.raises(asyncio.CancelledError):
            await child
        assert await sync_to_async(transaction.get_autocommit)(using=alias)

    asyncio.run(scenario())


def test_sqlite_sync_queries_respect_worker_ownership(sqlite_file_alias):
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.utils import ConnectionHandler

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    get_connection = ConnectionHandler.__getitem__
    validate = BaseDatabaseWrapper.validate_no_broken_transaction

    async def scenario():
        resume = asyncio.Event()

        async def stale():
            await resume.wait()
            await sync_to_async(rows.create)(code="late", name="late")

        async with stochelo.aatomic(using=alias):
            with pytest.raises(TransactionManagementError):
                await sync_to_async(rows.create, thread_sensitive=False)(code="other", name="other")
            with pytest.raises(ValueError, match="abort"):
                async with stochelo.aatomic(using=alias):
                    child = asyncio.create_task(stale())
                    raise ValueError("abort")
            resume.set()
            with pytest.raises(TransactionManagementError):
                await child
            with pytest.raises(TransactionManagementError):
                await asyncio.create_task(
                    sync_to_async(rows.create)(code="foreign", name="foreign"),
                    context=contextvars.Context(),
                )
            await sync_to_async(rows.create)(code="owner", name="owner")

    asyncio.run(scenario())
    codes = rows.filter(code__in=["late", "other", "foreign", "owner"]).values_list("code", flat=True)
    assert list(codes) == ["owner"]
    assert ConnectionHandler.__getitem__ is get_connection
    assert BaseDatabaseWrapper.validate_no_broken_transaction is validate


@pytest.mark.parametrize("save", [False, True])
def test_sqlite_cancelled_worker_write_rolls_back_its_savepoint(sqlite_file_alias, save):
    from django.db.models.signals import post_save

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    committed = []

    async def scenario():
        loop = asyncio.get_running_loop()

        def cancel(**kwargs):
            loop.call_soon_threadsafe(child.cancel)

        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="kept", name="kept")
            async with stochelo.aatomic(using=alias):
                await sync_to_async(transaction.on_commit)(lambda: committed.append("child"), using=alias)
                post_save.connect(cancel, sender=AsyncObsGroup)
                try:
                    if save:
                        operation = AsyncObsGroup(code="child", name="child").asave(using=alias)
                    else:
                        operation = rows.acreate(code="child", name="child")
                    child = asyncio.create_task(operation)
                    with pytest.raises(asyncio.CancelledError):
                        await child
                finally:
                    post_save.disconnect(cancel, sender=AsyncObsGroup)
            assert not await rows.filter(code="child").aexists()

    asyncio.run(scenario())
    assert rows.filter(code="kept").exists()
    assert not rows.filter(code="child").exists()
    assert committed == []


@pytest.mark.parametrize("next_savepoint", [False, True])
def test_sqlite_cancellation_stays_with_the_original_block(sqlite_file_alias, next_savepoint):
    from contextlib import nullcontext
    import threading

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    release = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def pause(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return result

        child = None
        try:
            error = pytest.raises(TransactionManagementError, match="write was still in progress")
            with nullcontext() if next_savepoint else error:
                async with stochelo.aatomic(using=alias) as state:
                    with state.sync_connection.execute_wrapper(pause):
                        child = asyncio.create_task(rows.acreate(code="late", name="late"))
                        child.add_done_callback(lambda _: started.set())
                        await started.wait()
                        assert child.cancel()
                        release.set()
                    if next_savepoint:
                        async with stochelo.aatomic(using=alias):
                            with pytest.raises(asyncio.CancelledError):
                                await child
        finally:
            release.set()
            if child is not None:
                await asyncio.gather(child, return_exceptions=True)

    asyncio.run(scenario())
    assert not rows.filter(code="late").exists()


def test_sqlite_aatomic_rejects_a_different_sync_worker(sqlite_file_alias):
    from asgiref.sync import ThreadSensitiveContext

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def scenario():
        async with stochelo.aatomic(using=alias):
            async with ThreadSensitiveContext():
                with pytest.raises(TransactionManagementError, match="worker"):
                    await rows.acreate(code="escaped", name="escaped")
                with pytest.raises(TransactionManagementError, match="worker"):
                    async with stochelo.aatomic(using=alias):
                        pytest.fail("A savepoint must use the transaction's worker")
            await rows.acreate(code="kept", name="kept")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(scenario())
    assert rows.filter(code="kept").exists()
    assert not rows.filter(code="escaped").exists()


def test_sqlite_worker_transaction_rejects_unrelated_tasks(sqlite_file_alias):
    import contextvars

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def unrelated():
        with pytest.raises(TransactionManagementError, match="another aatomic"):
            await rows.acreate(code="lost", name="lost")
        with pytest.raises(TransactionManagementError, match="another aatomic"):
            await rows.filter(code="pending").aexists()

    async def scenario():
        outside = contextvars.copy_context()
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="pending", name="pending")
            await asyncio.create_task(unrelated(), context=outside)
            await rows.acreate(code="after", name="after")
        assert await rows.filter(code="after").aexists()

    with stochelo.patch_django():
        asyncio.run(scenario())
    assert set(rows.filter(code__in=["lost", "pending", "after"]).values_list("code", flat=True)) == {
        "pending", "after",
    }


@pytest.mark.parametrize("overlap", ["standalone", "install_inside", "uninstall_inside"])
def test_sqlite_standalone_worker_guards(sqlite_file_alias, overlap):
    from asgiref.sync import ThreadSensitiveContext
    from django.db.models import aprefetch_related_objects, base, query

    alias, _, seeded = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    obj = AsyncObsItem.objects.using(alias).get(pk=seeded["items"][0].pk)

    def bindings():
        return query.sync_to_async, base.sync_to_async, query.BaseIterable.__aiter__, query.QuerySet._fetch_all

    async def unrelated():
        with pytest.raises(TransactionManagementError):
            await rows.acreate(code="lost", name="lost")
        with pytest.raises(TransactionManagementError):
            await rows.filter(name="pending").aexists()
        with pytest.raises((TransactionManagementError, NotSupportedError)):
            await aprefetch_related_objects([obj], "group")

    async def scenario():
        outside = contextvars.copy_context()
        if overlap == "uninstall_inside":
            stochelo.install()
        async with stochelo.aatomic(using=alias):
            if overlap == "install_inside":
                with stochelo.patch_django():
                    assert stochelo.is_installed()
            if overlap == "uninstall_inside":
                stochelo.uninstall()
            assert not stochelo.is_installed()
            await rows.filter(pk=obj.group_id).aupdate(name="pending")
            await asyncio.create_task(unrelated(), context=outside)
            async with ThreadSensitiveContext():
                with pytest.raises(TransactionManagementError):
                    await rows.filter(name="pending").aexists()
            await aprefetch_related_objects([obj], "group")
            assert obj.group.name == "pending"

    original = bindings()
    try:
        asyncio.run(scenario())
    finally:
        stochelo.uninstall()
    assert bindings() == original
    assert not rows.filter(code="lost").exists()


def test_sqlite_aatomic_blocks_child_writes_during_savepoint_rollback(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def scenario():
        ready = asyncio.Event()

        async def late_write():
            await ready.wait()
            await rows.acreate(code="late", name="late")

        async with stochelo.aatomic(using=alias):
            with pytest.raises(ValueError, match="undo"):
                async with stochelo.aatomic(using=alias):
                    child = asyncio.create_task(late_write())
                    asyncio.get_running_loop().call_soon(ready.set)
                    raise ValueError("undo")
            with pytest.raises(TransactionManagementError):
                await child
            await rows.acreate(code="kept", name="kept")

    asyncio.run(scenario())
    assert not rows.filter(code="late").exists()
    assert rows.filter(code="kept").exists()


def test_sqlite_aatomic_blocks_tasks_after_exit(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias

    async def scenario():
        ready = asyncio.Event()
        leave = asyncio.Event()

        async def late_write():
            ready.set()
            await leave.wait()
            await AsyncObsGroup.objects.using(alias).acreate(code="late", name="late")

        async with stochelo.aatomic(using=alias):
            child = asyncio.create_task(late_write())
            await ready.wait()
        leave.set()
        with pytest.raises(TransactionManagementError):
            await child

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(scenario())
    assert not AsyncObsGroup.objects.using(alias).filter(code="late").exists()


@pytest.mark.parametrize("cancel_first_waiter", [False, True])
def test_sqlite_worker_transactions_on_separate_loops_take_turns(sqlite_file_alias, cancel_first_waiter):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)
    events = []

    async def write():
        async with stochelo.aatomic(using=alias):
            assert not await rows.filter(code="prior").aexists()
            await rows.acreate(code="next", name="next")
            await sync_to_async(transaction.on_commit)(lambda: events.append("next"), using=alias)

    async def contender(loop, waiting):
        try:
            if cancel_first_waiter:
                cancelled = asyncio.create_task(write())
                await asyncio.sleep(0)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
            task = asyncio.create_task(write())
            await asyncio.sleep(0)
        finally:
            loop.call_soon_threadsafe(waiting.set)
        await asyncio.wait_for(task, 5)

    async def scenario():
        loop = asyncio.get_running_loop()
        waiting = asyncio.Event()
        with pytest.raises(ValueError, match="undo"):
            async with stochelo.aatomic(using=alias):
                await rows.acreate(code="prior", name="prior")
                await sync_to_async(transaction.on_commit)(lambda: events.append("prior"), using=alias)
                other = loop.run_in_executor(None, contextvars.Context().run, asyncio.run, contender(loop, waiting))
                await asyncio.wait_for(waiting.wait(), 5)
                raise ValueError("undo")
        await asyncio.wait_for(other, 5)

    with stochelo.patch_django():
        asyncio.run(scenario())
    assert events == ["next"]
    assert list(rows.filter(code__in=["prior", "next"]).values_list("code", flat=True)) == events


def test_sqlite_independent_worker_transactions_overlap(sqlite_file_alias):
    from asgiref.sync import ThreadSensitiveContext

    alias, _, seeded = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def reader(barrier):
        async with ThreadSensitiveContext():
            try:
                async with stochelo.aatomic(using=alias):
                    assert await rows.acount() == len(seeded["groups"])
                    await barrier.wait()
            finally:
                await sync_to_async(lambda: connections[alias].close())()

    async def scenario():
        barrier = asyncio.Barrier(2)
        await asyncio.wait_for(asyncio.gather(reader(barrier), reader(barrier)), 5)

    with stochelo.patch_django():
        asyncio.run(scenario())


def test_sqlite_aatomic_commit_rollback_savepoints_durable_decorator(sqlite_file_alias):
    alias, _engine, seeded = sqlite_file_alias
    g1 = seeded["groups"][0]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Commit persists all writes and reads uncommitted data inside block
        async def _commit_flow():
            async with stochelo.aatomic(using=alias):
                created = await AsyncObsItem.objects.using(alias).acreate(
                    group=g1,
                    code="sq-c1",
                    title="SqCommit",
                    score=10,
                    created_at=_base_dt(50),
                )
                assert await AsyncObsItem.objects.using(alias).filter(code="sq-c1").aexists()
                await AsyncObsItem.objects.using(alias).filter(pk=created.pk).aupdate(score=25)
                await AsyncObsItem.objects.using(alias).abulk_create(
                    [
                        AsyncObsItem(
                            group=g1,
                            code="sq-c2",
                            title="SqBulk",
                            score=30,
                            created_at=_base_dt(51),
                        )
                    ]
                )
                await created.arefresh_from_db(using=alias)
                assert created.score == 25

        asyncio.run(_commit_flow())
        assert AsyncObsItem.objects.using(alias).get(code="sq-c1").score == 25
        assert AsyncObsItem.objects.using(alias).filter(code="sq-c2").exists()

        # 2. Unhandled exception rolls back all writes
        async def _rollback_flow():
            with pytest.raises(RuntimeError, match="sq-boom"):
                async with stochelo.aatomic(using=alias):
                    await AsyncObsItem.objects.using(alias).acreate(
                        group=g1,
                        code="sq-rb-1",
                        title="ShouldRollback",
                        score=999,
                        created_at=_base_dt(52),
                    )
                    await AsyncObsItem.objects.using(alias).filter(code="sq-c1").aupdate(score=888)
                    raise RuntimeError("sq-boom")

        asyncio.run(_rollback_flow())
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-rb-1").exists()
        assert AsyncObsItem.objects.using(alias).get(code="sq-c1").score == 25

        # 3. Nested savepoints: savepoint=True recovers Python & DB errors; savepoint=False dooms outer
        async def _nested_flow():
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-sp-outer", title="Outer", score=1, created_at=_base_dt(53)
                )
                with pytest.raises(ValueError, match="inner-err"):
                    async with stochelo.aatomic(using=alias, savepoint=True):
                        await AsyncObsItem.objects.using(alias).acreate(
                            group=g1,
                            code="sq-sp-rb1",
                            title="InnerRb1",
                            score=2,
                            created_at=_base_dt(54),
                        )
                        raise ValueError("inner-err")

                with pytest.raises(IntegrityError):
                    async with stochelo.aatomic(using=alias, savepoint=True):
                        await AsyncObsItem.objects.using(alias).acreate(
                            group=g1,
                            code="sq-sp-rb2",
                            title="InnerRb2",
                            score=3,
                            created_at=_base_dt(55),
                        )
                        await AsyncObsItem.objects.using(alias).acreate(
                            group=g1,
                            code="sq-sp-outer",
                            title="DupKey",
                            score=4,
                            created_at=_base_dt(56),
                        )

                async with stochelo.aatomic(using=alias, savepoint=True):
                    await AsyncObsItem.objects.using(alias).acreate(
                        group=g1, code="sq-sp-ok", title="InnerOk", score=5, created_at=_base_dt(57)
                    )

            # savepoint=False marks outer for rollback and raises TransactionManagementError on query
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-nosp-outer", title="Doomed", score=6, created_at=_base_dt(58)
                )
                with pytest.raises(RuntimeError, match="nosp-err"):
                    async with stochelo.aatomic(using=alias, savepoint=False):
                        await AsyncObsItem.objects.using(alias).acreate(
                            group=g1,
                            code="sq-nosp-inner",
                            title="DoomedInner",
                            score=7,
                            created_at=_base_dt(59),
                        )
                        raise RuntimeError("nosp-err")
                with pytest.raises(TransactionManagementError):
                    await AsyncObsItem.objects.using(alias).acount()

        asyncio.run(_nested_flow())
        assert AsyncObsItem.objects.using(alias).filter(code="sq-sp-outer").exists()
        assert AsyncObsItem.objects.using(alias).filter(code="sq-sp-ok").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-sp-rb1").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-sp-rb2").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-nosp-outer").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-nosp-inner").exists()

        # 4. durable=True checks (outer allowed, nested raises RuntimeError, sync atomic raises RuntimeError)
        async def _durable_flow():
            async with stochelo.aatomic(using=alias, durable=True):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-dur-ok", title="Durable", score=12, created_at=_base_dt(60)
                )
                async with stochelo.aatomic(using=alias, savepoint=True):
                    await AsyncObsItem.objects.using(alias).filter(code="sq-dur-ok").aupdate(
                        score=13
                    )

            async with stochelo.aatomic(using=alias):
                with pytest.raises(RuntimeError, match="durable"):
                    async with stochelo.aatomic(using=alias, durable=True):
                        pass

        asyncio.run(_durable_flow())
        assert AsyncObsItem.objects.using(alias).get(code="sq-dur-ok").score == 13

        with transaction.atomic(using=alias):
            async def _nested_durable_in_sync():
                async with stochelo.aatomic(using=alias, durable=True):
                    pass

            with pytest.raises(RuntimeError, match="durable"):
                async_to_sync(_nested_durable_in_sync)()

        # 5. Decorator form (@stochelo.aatomic(using=...)) with concurrent tasks
        @stochelo.aatomic(using=alias)
        async def _decorated_worker(tag: str, fail: bool = False) -> str:
            await AsyncObsItem.objects.using(alias).acreate(
                group=g1, code=f"sq-dec-{tag}-1", title="D1", score=1, created_at=_base_dt(61)
            )
            await asyncio.sleep(0.01)
            await AsyncObsItem.objects.using(alias).acreate(
                group=g1, code=f"sq-dec-{tag}-2", title="D2", score=2, created_at=_base_dt(62)
            )
            if fail:
                raise ValueError(f"fail-{tag}")
            return tag

        async def _run_decorators():
            return await asyncio.gather(
                _decorated_worker("a"),
                _decorated_worker("b", fail=True),
                _decorated_worker("c"),
                return_exceptions=True,
            )

        dec_res = asyncio.run(_run_decorators())
        assert dec_res[0] == "a"
        assert isinstance(dec_res[1], ValueError)
        assert dec_res[2] == "c"
        dec_codes = list(
            AsyncObsItem.objects.using(alias)
            .filter(code__startswith="sq-dec-")
            .order_by("code")
            .values_list("code", flat=True)
        )
        assert dec_codes == ["sq-dec-a-1", "sq-dec-a-2", "sq-dec-c-1", "sq-dec-c-2"]


@pytest.mark.parametrize("installed", [False, True])
def test_sqlite_commit_hook_worker_ownership(sqlite_file_alias, installed):
    from asgiref.sync import ThreadSensitiveContext
    from contextlib import nullcontext
    from django.db.backends.base.base import BaseDatabaseWrapper

    alias, _, _ = sqlite_file_alias
    events = []

    async def register(name):
        await sync_to_async(transaction.on_commit)(lambda: events.append(name), using=alias)

    async def scenario():
        unrelated = contextvars.copy_context()
        async with stochelo.aatomic(using=alias):
            await register("owner")
            with pytest.raises(TransactionManagementError, match="another aatomic"):
                await asyncio.create_task(register("unrelated"), context=unrelated)
            async with ThreadSensitiveContext():
                with pytest.raises(TransactionManagementError, match="current aatomic"):
                    await register("different worker")
            assert not events
        assert events == ["owner"]

    original = BaseDatabaseWrapper.on_commit
    with stochelo.patch_django() if installed else nullcontext():
        asyncio.run(scenario())
    assert BaseDatabaseWrapper.on_commit is original


def test_sqlite_aatomic_bare_decorator_cancellation_and_query_logging(sqlite_file_alias):
    alias, _engine, seeded = sqlite_file_alias
    g1 = seeded["groups"][0]
    conn = connections[alias]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. CancelledError between queries, inside nested savepoint, and while waiter waits on lock
        async def _cancel_flow():
            entered = asyncio.Event()

            async def _victim():
                async with stochelo.aatomic(using=alias):
                    await AsyncObsItem.objects.using(alias).acreate(
                        group=g1,
                        code="sq-cancel-1",
                        title="Cancel1",
                        score=1,
                        created_at=_base_dt(70),
                    )
                    entered.set()
                    await asyncio.sleep(30)

            async def _waiter():
                await entered.wait()
                async with stochelo.aatomic(using=alias):
                    await AsyncObsItem.objects.using(alias).acreate(
                        group=g1,
                        code="sq-after-cancel",
                        title="AfterCancel",
                        score=2,
                        created_at=_base_dt(71),
                    )

            t_victim = asyncio.create_task(_victim())
            t_waiter = asyncio.create_task(_waiter())
            await entered.wait()
            await asyncio.sleep(0.02)
            t_victim.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_victim
            await t_waiter

            # Cancel inside nested savepoint also cleans up outer tx cleanly
            nested_entered = asyncio.Event()

            async def _nested_victim():
                async with stochelo.aatomic(using=alias):
                    await AsyncObsItem.objects.using(alias).acreate(
                        group=g1,
                        code="sq-cancel-outer",
                        title="CancelOuter",
                        score=3,
                        created_at=_base_dt(72),
                    )
                    async with stochelo.aatomic(using=alias, savepoint=True):
                        await AsyncObsItem.objects.using(alias).acreate(
                            group=g1,
                            code="sq-cancel-inner",
                            title="CancelInner",
                            score=4,
                            created_at=_base_dt(73),
                        )
                        nested_entered.set()
                        await asyncio.sleep(30)

            t_nested = asyncio.create_task(_nested_victim())
            await nested_entered.wait()
            t_nested.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_nested

            # Verify worker connection is completely clean (autocommit=True, not in atomic block)
            def _check_worker_clean():
                wconn = connections[alias]
                return (
                    wconn.get_autocommit(),
                    wconn.in_atomic_block,
                    wconn.needs_rollback,
                    wconn.force_debug_cursor,
                )

            return await sync_to_async(_check_worker_clean, thread_sensitive=True)()

        worker_state = asyncio.run(_cancel_flow())
        assert worker_state == (True, False, False, False)
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-cancel-1").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-cancel-outer").exists()
        assert not AsyncObsItem.objects.using(alias).filter(code="sq-cancel-inner").exists()
        assert AsyncObsItem.objects.using(alias).filter(code="sq-after-cancel").exists()

        # 2. CaptureQueriesContext via async_to_sync
        async def _logged_tx():
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-log-1", title="Log1", score=10, created_at=_base_dt(74)
                )
                async with stochelo.aatomic(using=alias, savepoint=True):
                    await AsyncObsItem.objects.using(alias).filter(code="sq-log-1").aupdate(
                        score=20
                    )
                return await AsyncObsItem.objects.using(alias).acount()

        with CaptureQueriesContext(conn) as cqc_a2s:
            cnt_a2s = async_to_sync(_logged_tx)()

        assert cnt_a2s >= 5
        sqls_a2s = [q["sql"] for q in cqc_a2s.captured_queries]
        assert sqls_a2s[0].startswith("BEGIN")
        assert any("INSERT" in s.upper() and "sq-log-1" in s for s in sqls_a2s)
        assert any(s.startswith("SAVEPOINT") for s in sqls_a2s)
        assert any("UPDATE" in s.upper() for s in sqls_a2s)
        assert any(s.startswith("RELEASE SAVEPOINT") for s in sqls_a2s)
        assert sqls_a2s[-1] == "COMMIT"

        # 3. CaptureQueriesContext via asyncio.run (mirrors worker queries back cleanly, zero leak)
        async def _logged_tx_run():
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-log-2", title="Log2", score=30, created_at=_base_dt(75)
                )
                await AsyncObsItem.objects.using(alias).filter(code="sq-log-2").adelete()

        with CaptureQueriesContext(conn) as cqc_run:
            asyncio.run(_logged_tx_run())

        sqls_run = [q["sql"] for q in cqc_run.captured_queries]
        assert sqls_run[0].startswith("BEGIN")
        assert any("INSERT" in s.upper() and "sq-log-2" in s for s in sqls_run)
        assert any("DELETE" in s.upper() for s in sqls_run)
        assert sqls_run[-1] == "COMMIT"

        # Confirm worker connection has restored queries_log and force_debug_cursor=False
        async def _verify_worker_restored():
            def _inspect():
                wconn = connections[alias]
                return (
                    type(wconn.queries_log).__name__,
                    wconn.force_debug_cursor,
                    wconn.in_atomic_block,
                )

            return await sync_to_async(_inspect, thread_sensitive=True)()

        qlog_type, w_fdc, w_atomic = asyncio.run(_verify_worker_restored())
        assert qlog_type == "deque"
        assert w_fdc is False
        assert w_atomic is False

        # 4. DEBUG=True inside asyncio.run logs queries on task connection too
        async def _debug_true_sqlite():
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).filter(code="item-1").aupdate(
                    score=F("score") + 1
                )
            return list(connections[alias].queries)

        with override_settings(DEBUG=True):
            dbg_sqls = [q["sql"] for q in asyncio.run(_debug_true_sqlite())]
        assert dbg_sqls[0].startswith("BEGIN")
        assert any("UPDATE" in s.upper() for s in dbg_sqls)
        assert dbg_sqls[-1] == "COMMIT"

        # 5. SQLite aatomic with execute_wrapper + CaptureQueriesContext combined
        sq_wrp_sqls: list[str] = []

        def _sq_obs(execute, sql, params, many, context):
            sq_wrp_sqls.append(sql)
            return execute(sql, params, many, context)

        async def _sq_wrapped_tx():
            async with stochelo.aatomic(using=alias):
                obj = await AsyncObsItem.objects.using(alias).acreate(
                    group=g1, code="sq-wrp-1", title="SqWrp", score=42, created_at=_base_dt(76)
                )
                await AsyncObsItem.objects.using(alias).filter(pk=obj.pk).adelete()

        with conn.execute_wrapper(_sq_obs):
            with CaptureQueriesContext(conn) as sq_wc_ctx:
                asyncio.run(_sq_wrapped_tx())
        assert any("INSERT" in s.upper() for s in sq_wrp_sqls)
        assert any("INSERT" in q["sql"].upper() and "sq-wrp-1" in q["sql"] for q in sq_wc_ctx.captured_queries)

    # 6. SQLite aatomic works cleanly even when stochelo.install() and direct_driver are off
    assert not stochelo.is_installed()

    async def _standalone_sqlite_aatomic():
        async with stochelo.aatomic(using=alias):
            await AsyncObsItem.objects.using(alias).acreate(
                group=g1, code="sq-standalone-ok", title="Standalone", score=7, created_at=_base_dt(77)
            )
        with pytest.raises(RuntimeError, match="standalone-rb"):
            async with stochelo.aatomic(using=alias):
                await AsyncObsItem.objects.using(alias).acreate(
                    group=g1,
                    code="sq-standalone-rb",
                    title="StandaloneRb",
                    score=8,
                    created_at=_base_dt(78),
                )
                raise RuntimeError("standalone-rb")

    asyncio.run(_standalone_sqlite_aatomic())
    assert AsyncObsItem.objects.using(alias).filter(code="sq-standalone-ok").exists()
    assert not AsyncObsItem.objects.using(alias).filter(code="sq-standalone-rb").exists()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("eager", [False, True])
def test_sqlite_generator_cleanup_restores_owner(sqlite_file_alias, nested, eager):
    from contextlib import nullcontext

    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def stream():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="discard", name="discard")
            yield 1

    async def scenario():
        if eager:
            asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        async with stochelo.aatomic(using=alias) if nested else nullcontext():
            generator = stream()
            assert await anext(generator) == 1
            await asyncio.shield(generator.aclose())
            assert not await rows.filter(code="discard").aexists()
            await rows.acreate(code="kept", name="kept")

    with stochelo.patch_django():
        asyncio.run(scenario())
    assert rows.filter(code="kept").exists()
    assert not rows.filter(code="discard").exists()


def test_sqlite_shutdown_closes_generator_on_shared_worker(sqlite_file_alias):
    alias, _, _ = sqlite_file_alias
    rows = AsyncObsGroup.objects.using(alias)

    async def stream():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(code="discard", name="discard")
            yield 1

    async def scenario():
        generator = stream()
        assert await anext(generator) == 1
        return asyncio.create_task(generator.aclose())

    with stochelo.patch_django():
        close = asyncio.run(scenario())
        assert close.done()
        assert not asyncio.run(rows.filter(code="discard").aexists())
        asyncio.run(rows.acreate(code="kept", name="kept"))
    assert rows.filter(code="kept").exists()


def test_sqlite_aatomic_bare_decorator_on_default_memory_db():
    conn = connections["default"]
    with conn.schema_editor() as ed:
        for mdl in OBS_MODELS:
            try:
                ed.create_model(mdl)
            except Exception:
                pass

    @stochelo.aatomic
    async def _bare_create(code: str, should_fail: bool = False) -> None:
        await AsyncObsItem.objects.acreate(
            code=code, title=code, score=7, created_at=_base_dt(80)
        )
        if should_fail:
            raise RuntimeError("bare-rb")

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            async_to_sync(_bare_create)("mem-ok")
            with pytest.raises(RuntimeError, match="bare-rb"):
                async_to_sync(_bare_create)("mem-rb", should_fail=True)

        assert AsyncObsItem.objects.filter(code="mem-ok").exists()
        assert not AsyncObsItem.objects.filter(code="mem-rb").exists()
    finally:
        AsyncObsItem.objects.filter(code__in=["mem-ok", "mem-rb"]).delete()
