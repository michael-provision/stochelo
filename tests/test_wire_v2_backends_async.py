import asyncio
import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import struct
import subprocess
import uuid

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

from django.db import DataError, IntegrityError, NotSupportedError, connections, models, transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    Max,
    Min,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, Length, Lower, MD5, Repeat, Reverse, Upper
from django.db.models.signals import pre_delete
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.async_wire import evaluate_async_pg_route
from stochelo.wire import evaluate_wire_v2_route

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


class S13Org(models.Model):
    name = models.CharField(max_length=64, unique=True)
    region = models.CharField(max_length=32, null=True)
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_org"
        ordering = ["id"]


class S13Member(models.Model):
    org = models.ForeignKey(S13Org, on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=64)
    rank = models.SmallIntegerField(default=1)
    score = models.IntegerField(null=True)
    big_val = models.BigIntegerField(default=0)
    ratio = models.FloatField(null=True)
    active = models.BooleanField(default=True)
    flag = models.BooleanField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_member"
        ordering = ["id"]


class S13Item(models.Model):
    member = models.ForeignKey(S13Member, on_delete=models.CASCADE, null=True)
    title = models.CharField(max_length=80)
    note = models.TextField(null=True)
    points = models.IntegerField(null=True)
    weight = models.FloatField(null=True)
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_item"
        ordering = ["id"]


class S13CustomTagField(models.CharField):
    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return f"TAG:{value.upper()}"


class S13RichRecord(models.Model):
    name = models.CharField(max_length=64)
    created_on = models.DateField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    ext_id = models.UUIDField(null=True)
    payload = models.JSONField(null=True)
    custom_tag = S13CustomTagField(max_length=64, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_rich"
        ordering = ["id"]


S13_MODELS = [S13Org, S13Member, S13Item, S13RichRecord]
S13_TABLES_DROP_ORDER = [
    "stochelo_s13_item",
    "stochelo_s13_member",
    "stochelo_s13_org",
    "stochelo_s13_rich",
]


def _register_db_alias(alias: str, cfg: dict) -> None:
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


def _unregister_db_alias(alias: str) -> None:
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


def _seed_dataset(alias: str) -> dict[str, list]:
    o1 = S13Org.objects.using(alias).create(name="North", region="US", verified=True)
    o2 = S13Org.objects.using(alias).create(name="South", region=None, verified=False)

    m1 = S13Member.objects.using(alias).create(
        org=o1,
        name="Ada",
        rank=1,
        score=90,
        big_val=5_000_000_000,
        ratio=1.5,
        active=True,
        flag=True,
    )
    m2 = S13Member.objects.using(alias).create(
        org=o2,
        name="Grace",
        rank=2,
        score=45,
        big_val=6_000_000_000,
        ratio=-2.25,
        active=False,
        flag=False,
    )
    m3 = S13Member.objects.using(alias).create(
        org=None,
        name="Linus",
        rank=-3,
        score=None,
        big_val=0,
        ratio=None,
        active=True,
        flag=None,
    )

    items = S13Item.objects.using(alias).bulk_create(
        [
            S13Item(
                member=m1,
                title=f"Item_{i:02d}",
                note=f"note_{i}" if i % 3 != 0 else None,
                points=10 * (i + 1) if i % 5 != 0 else None,
                weight=round((i + 1) * 0.5, 2) if i % 4 != 0 else None,
                published=(i % 2 == 0),
            )
            for i in range(24)
        ]
    )
    items_extra = S13Item.objects.using(alias).bulk_create(
        [
            S13Item(
                member=m2,
                title="GraceItem",
                note="pg binary",
                points=40,
                weight=2.5,
                published=False,
            ),
            S13Item(
                member=m3,
                title="OrphanOrgItem",
                note="no org",
                points=None,
                weight=None,
                published=True,
            ),
            S13Item(
                member=None,
                title="NoMemberItem",
                note="",
                points=10,
                weight=-1.0,
                published=False,
            ),
        ]
    )

    rich = S13RichRecord.objects.using(alias).bulk_create(
        [
            S13RichRecord(
                name="R1",
                created_on=datetime.date(2026, 7, 4),
                amount=Decimal("42.75"),
                ext_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
                payload={"k": "v", "nums": [1, 2, 3]},
                custom_tag="hello",
            ),
            S13RichRecord(
                name="R2",
                created_on=None,
                amount=None,
                ext_id=None,
                payload=None,
                custom_tag=None,
            ),
        ]
    )
    return {
        "orgs": [o1, o2],
        "members": [m1, m2, m3],
        "items": list(items) + list(items_extra),
        "rich": list(rich),
    }


@pytest.fixture(scope="module")
def sqlite_mem_unified():
    alias = "s13_sqlite_mem_unified"
    _register_db_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for mdl in S13_MODELS:
            editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.fixture(scope="module")
def sqlite_file_unified(tmp_path_factory):
    alias = "s13_sqlite_file_unified"
    db_file = tmp_path_factory.mktemp("stochelo_s13") / "s13_unified.sqlite3"
    _register_db_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": str(db_file),
        },
    )
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for mdl in S13_MODELS:
            editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.fixture(scope="module")
def pg_unified():
    alias = "s13_pg_unified"
    cfg = {
        "ENGINE": "stochelo.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    _register_db_alias(alias, cfg)
    conn = connections[alias]
    try:
        with conn.cursor() as cur:
            for tbl in S13_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as editor:
        for mdl in S13_MODELS:
            editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in S13_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_db_alias(alias)


def _assert_unified_crud_select_related_annotate(alias: str, seeded: dict) -> None:
    conn = connections[alias]
    assert getattr(conn, "_stochelo_is_unified_backend", False) is True
    assert getattr(conn, "_stochelo_rust_session", None) is not None

    first_member_id = seeded["members"][0].id

    def run_reads():
        members = [
            (m.id, m.org_id, m.name, m.rank, m.score, m.big_val, m.ratio, m.active, type(m.active))
            for m in S13Member.objects.using(alias).order_by("id")
        ]
        one = S13Member.objects.using(alias).get(pk=first_member_id)
        sr_items = [
            (
                it.id,
                it.title,
                it.published,
                type(it.published),
                it._state.fields_cache["member"].name
                if it._state.fields_cache.get("member") is not None
                else None,
                it._state.fields_cache["member"]._state.fields_cache["org"].name
                if (
                    it._state.fields_cache.get("member") is not None
                    and it._state.fields_cache["member"]._state.fields_cache.get("org") is not None
                )
                else None,
            )
            for it in S13Item.objects.using(alias)
            .select_related("member", "member__org")
            .order_by("id")
        ]
        vals = list(
            S13Member.objects.using(alias)
            .values("id", "name", "active", "org__name")
            .order_by("id")
        )
        vlist_flat = list(
            S13Member.objects.using(alias).order_by("id").values_list("active", flat=True)
        )
        cnt = S13Item.objects.using(alias).filter(published=True).count()
        ex = S13Item.objects.using(alias).filter(points__gte=100).exists()
        agg = S13Member.objects.using(alias).aggregate(
            n=Count("id"),
            total_score=Sum("score"),
            avg_score=Avg("score"),
            min_rank=Min("rank"),
            max_ratio=Max("ratio"),
        )
        top_title = Subquery(
            S13Item.objects.filter(member_id=OuterRef("pk"), published=True)
            .order_by("-points", "id")
            .values("title")[:1]
        )
        has_high = Exists(S13Item.objects.filter(member_id=OuterRef("pk"), points__gte=100))
        annotated = [
            (m.id, m.tier, m.label, m.name_len, m.safe_score, m.top_title, m.has_high)
            for m in S13Member.objects.using(alias)
            .annotate(
                tier=Case(
                    When(score__gte=80, then=Value("gold")),
                    When(score__gte=40, then=Value("silver")),
                    default=Value("none"),
                ),
                label=Concat(Upper("name"), Value(":"), Lower("name")),
                name_len=Length("name"),
                safe_score=Coalesce("score", Value(0)),
                top_title=top_title,
                has_high=has_high,
            )
            .order_by("id")
        ]
        return (members, one.name, sr_items, vals, vlist_flat, cnt, ex, agg, annotated)

    stock_out = run_reads()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        wire_out = run_reads()
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert wire_out == stock_out
    assert snap.fallback_executions == 0
    assert wsnap.direct_wire_fallbacks == 0, wsnap
    assert wsnap.direct_wire_executions == 9, wsnap


def _assert_unified_atomic_savepoint_and_capture(alias: str) -> None:
    conn = connections[alias]
    base_org_count = S13Org.objects.using(alias).count()
    base_member_count = S13Member.objects.using(alias).count()

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Inside transaction.atomic(): direct wire MUST execute AND observe uncommitted writes
        stochelo.reset_wire_telemetry()
        with transaction.atomic(using=alias):
            outer_org = S13Org.objects.using(alias).create(
                name="TxOuterOrg", region="OUTER", verified=True
            )
            outer_member = S13Member.objects.using(alias).create(
                org=outer_org, name="TxOuterMember", rank=5, score=77, active=True
            )

            assert S13Org.objects.using(alias).count() == base_org_count + 1
            assert S13Org.objects.using(alias).filter(name="TxOuterOrg").exists() is True
            fetched_org = S13Org.objects.using(alias).get(pk=outer_org.pk)
            assert fetched_org.region == "OUTER"

            sr_m = (
                S13Member.objects.using(alias)
                .select_related("org")
                .get(pk=outer_member.pk)
            )
            assert sr_m.org.name == "TxOuterOrg"

            # Update inside atomic and observe immediately via direct wire
            updated = (
                S13Org.objects.using(alias)
                .filter(pk=outer_org.pk)
                .update(region="OUTER_V2")
            )
            assert updated == 1
            assert S13Org.objects.using(alias).get(pk=outer_org.pk).region == "OUTER_V2"

            # 2. Nested savepoint rollback: inner writes disappear, outer writes survive
            try:
                with transaction.atomic(using=alias):
                    inner_org = S13Org.objects.using(alias).create(
                        name="TxInnerOrg", region="INNER", verified=False
                    )
                    assert S13Org.objects.using(alias).count() == base_org_count + 2
                    assert S13Org.objects.using(alias).get(pk=inner_org.pk).name == "TxInnerOrg"
                    raise RuntimeError("trigger savepoint rollback")
            except RuntimeError:
                pass

            assert S13Org.objects.using(alias).count() == base_org_count + 1
            assert S13Org.objects.using(alias).filter(name="TxInnerOrg").exists() is False
            assert S13Org.objects.using(alias).filter(name="TxOuterOrg").exists() is True
            assert S13Org.objects.using(alias).get(pk=outer_org.pk).region == "OUTER_V2"

            wsnap_in_tx = stochelo.get_wire_telemetry()
            assert wsnap_in_tx.direct_wire_fallbacks == 0, wsnap_in_tx
            assert wsnap_in_tx.direct_wire_executions >= 12, wsnap_in_tx

            # 3. Outer rollback restores exact pre-transaction committed state
            transaction.set_rollback(True, using=alias)

        assert S13Org.objects.using(alias).count() == base_org_count
        assert S13Member.objects.using(alias).count() == base_member_count
        assert S13Org.objects.using(alias).filter(name="TxOuterOrg").exists() is False

        # 4. Commit promotes writes to committed state
        with transaction.atomic(using=alias):
            committed = S13Org.objects.using(alias).create(
                name="TxCommittedOrg", region="COMMIT", verified=True
            )
        try:
            stochelo.reset_wire_telemetry()
            assert S13Org.objects.using(alias).count() == base_org_count + 1
            assert S13Org.objects.using(alias).get(pk=committed.pk).region == "COMMIT"
            wsnap_commit = stochelo.get_wire_telemetry()
            assert wsnap_commit.direct_wire_executions == 2
            assert wsnap_commit.direct_wire_fallbacks == 0
        finally:
            deleted_cnt, _ = S13Org.objects.using(alias).filter(pk=committed.pk).delete()
            assert deleted_cnt == 1

        # 5. IntegrityError marks atomic block broken and raises TransactionManagementError
        with transaction.atomic(using=alias):
            with pytest.raises(IntegrityError):
                S13Org.objects.using(alias).create(name="North", region="DUP", verified=True)
            with pytest.raises(TransactionManagementError):
                _ = S13Org.objects.using(alias).count()
            transaction.set_rollback(True, using=alias)

        # 6. CaptureQueriesContext captures every query while staying on direct wire
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn) as ctx:
            _ = list(S13Org.objects.using(alias).all())
            _ = S13Org.objects.using(alias).count()
            _ = S13Org.objects.using(alias).exists()
            _ = S13Org.objects.using(alias).aggregate(n=Count("id"))
        assert len(ctx.captured_queries) == 4
        wsnap_dbg = stochelo.get_wire_telemetry()
        assert wsnap_dbg.direct_wire_executions == 4
        assert wsnap_dbg.direct_wire_fallbacks == 0

        # 7. Rich types + custom converter field execute via hybrid direct wire
        stochelo.reset_wire_telemetry()
        rich_rows = list(S13RichRecord.objects.using(alias).order_by("id"))
        assert len(rich_rows) == 2
        assert rich_rows[0].created_on == datetime.date(2026, 7, 4)
        assert rich_rows[0].amount == Decimal("42.75")
        assert rich_rows[0].ext_id == uuid.UUID("22222222-2222-2222-2222-222222222222")
        assert rich_rows[0].payload == {"k": "v", "nums": [1, 2, 3]}
        assert rich_rows[0].custom_tag == "TAG:HELLO"
        assert rich_rows[1].created_on is None
        assert rich_rows[1].amount is None
        assert rich_rows[1].ext_id is None
        assert rich_rows[1].payload is None
        assert rich_rows[1].custom_tag is None
        wsnap_rich = stochelo.get_wire_telemetry()
        assert wsnap_rich.direct_wire_executions == 1
        assert wsnap_rich.direct_wire_fallbacks == 0


def test_sqlite_memory_unified_backend_full(sqlite_mem_unified):
    alias, seeded = sqlite_mem_unified
    _assert_unified_crud_select_related_annotate(alias, seeded)
    _assert_unified_atomic_savepoint_and_capture(alias)


def test_sqlite_file_unified_backend_full(sqlite_file_unified):
    alias, seeded = sqlite_file_unified
    _assert_unified_crud_select_related_annotate(alias, seeded)
    _assert_unified_atomic_savepoint_and_capture(alias)


def test_postgres_live_unified_backend_full(pg_unified):
    alias, seeded = pg_unified
    _assert_unified_crud_select_related_annotate(alias, seeded)
    _assert_unified_atomic_savepoint_and_capture(alias)


def _assert_nested_savepoints_and_manual_autocommit(alias: str) -> None:
    base_count = S13Org.objects.using(alias).count()
    with stochelo.patch_django(), stochelo.direct_driver():
        # 2-level nested savepoint LIFO rollback
        stochelo.reset_wire_telemetry()
        with transaction.atomic(using=alias):
            o0 = S13Org.objects.using(alias).create(name="Lifo0", region="R0", verified=True)
            assert S13Org.objects.using(alias).count() == base_count + 1
            try:
                with transaction.atomic(using=alias):
                    o1 = S13Org.objects.using(alias).create(name="Lifo1", region="R1", verified=True)
                    assert S13Org.objects.using(alias).count() == base_count + 2
                    try:
                        with transaction.atomic(using=alias):
                            S13Org.objects.using(alias).create(
                                name="Lifo2", region="R2", verified=True
                            )
                            assert S13Org.objects.using(alias).count() == base_count + 3
                            raise RuntimeError("rollback inner sp2")
                    except RuntimeError:
                        pass
                    assert S13Org.objects.using(alias).count() == base_count + 2
                    assert S13Org.objects.using(alias).filter(pk=o1.pk).exists() is True
                    assert S13Org.objects.using(alias).filter(name="Lifo2").exists() is False
                    raise RuntimeError("rollback outer sp1")
            except RuntimeError:
                pass
            assert S13Org.objects.using(alias).count() == base_count + 1
            assert S13Org.objects.using(alias).filter(pk=o0.pk).exists() is True
            assert S13Org.objects.using(alias).filter(name="Lifo1").exists() is False
            transaction.set_rollback(True, using=alias)

        assert S13Org.objects.using(alias).count() == base_count
        wsnap = stochelo.get_wire_telemetry()
        assert wsnap.direct_wire_fallbacks == 0, wsnap
        assert wsnap.direct_wire_executions >= 10, wsnap

        # Manual autocommit=False transaction + direct wire visibility + rollback
        transaction.set_autocommit(False, using=alias)
        try:
            stochelo.reset_wire_telemetry()
            S13Org.objects.using(alias).create(name="ManualAutoOff", region="M", verified=True)
            assert S13Org.objects.using(alias).count() == base_count + 1
            assert S13Org.objects.using(alias).filter(name="ManualAutoOff").exists() is True
            wsnap_man = stochelo.get_wire_telemetry()
            assert wsnap_man.direct_wire_fallbacks == 0, wsnap_man
            assert wsnap_man.direct_wire_executions >= 2, wsnap_man
            transaction.rollback(using=alias)
        finally:
            transaction.set_autocommit(True, using=alias)
        assert S13Org.objects.using(alias).count() == base_count


def test_nested_savepoints_and_manual_autocommit_all_backends(
    sqlite_mem_unified, sqlite_file_unified, pg_unified
):
    for alias, _ in (sqlite_mem_unified, sqlite_file_unified, pg_unified):
        _assert_nested_savepoints_and_manual_autocommit(alias)


def test_sqlite_unified_custom_django_functions(sqlite_mem_unified):
    alias, _ = sqlite_mem_unified
    rows = list(
        S13Org.objects.using(alias)
        .annotate(
            rep=Repeat("name", 2),
            rev=Reverse("name"),
            digest=MD5("name"),
        )
        .filter(name__regex=r"^N.*h$")
        .values("name", "rep", "rev", "digest")
    )
    assert len(rows) == 1
    assert rows[0]["name"] == "North"
    assert rows[0]["rep"] == "NorthNorth"
    assert rows[0]["rev"] == "htroN"
    assert len(rows[0]["digest"]) == 32


def test_async_wire_respects_ensure_connection(pg_unified, monkeypatch):
    from django.db.backends.base.base import BaseDatabaseWrapper

    alias, _ = pg_unified

    def reject(*args):
        raise RuntimeError("connection hook called")

    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(BaseDatabaseWrapper, "ensure_connection", reject)
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(RuntimeError, match="connection hook called"):
            asyncio.run(S13Item.objects.using(alias).acount())
        assert stochelo.get_async_wire_telemetry().async_wire_executions == 0


def test_async_wire_guards_fallback_cleanly(sqlite_file_unified, pg_unified):
    sq_alias, _ = sqlite_file_unified
    pg_alias, seeded_pg = pg_unified
    first_pk = seeded_pg["items"][0].pk

    with stochelo.patch_django(), stochelo.direct_driver():
        # SQLite falls back cleanly to Django's sync_to_async
        stochelo.reset_async_wire_telemetry()
        sq_cnt = asyncio.run(S13Org.objects.using(sq_alias).acount())
        assert sq_cnt == 2
        asnap_sq = stochelo.get_async_wire_telemetry()
        assert asnap_sq.async_wire_executions == 0
        assert asnap_sq.fallback_reasons.get("non_postgres_vendor") == 1

        # Task-local force_debug_cursor on PostgreSQL stays on async wire while logging queries
        async def run_under_debug_cursor():
            task_conn = connections[pg_alias]
            task_conn.queries_log.clear()
            task_conn.force_debug_cursor = True
            try:
                got = await S13Item.objects.using(pg_alias).aget(pk=first_pk)
                cnt = await S13Item.objects.using(pg_alias).acount()
                return got, cnt, len(task_conn.queries_log)
            finally:
                task_conn.force_debug_cursor = False

        stochelo.reset_async_wire_telemetry()
        got, cnt, logged_count = asyncio.run(run_under_debug_cursor())
        assert got.pk == first_pk
        assert cnt == len(seeded_pg["items"])
        assert logged_count == 2
        asnap_dbg = stochelo.get_async_wire_telemetry()
        assert asnap_dbg.async_wire_executions == 2
        assert asnap_dbg.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0

        # Global settings.DEBUG=True also stays on async wire while logging queries
        prev_debug = settings.DEBUG
        settings.DEBUG = True
        try:
            stochelo.reset_async_wire_telemetry()
            ex = asyncio.run(S13Item.objects.using(pg_alias).filter(pk=first_pk).aexists())
            assert ex is True
            asnap_global_dbg = stochelo.get_async_wire_telemetry()
            assert asnap_global_dbg.async_wire_executions == 1
            assert asnap_global_dbg.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0
        finally:
            settings.DEBUG = prev_debug


@pytest.mark.parametrize(
    "field,value",
    [("rank", 32768), ("rank", -32769), ("score", 2**31), ("big_val", 2**63), ("big_val", -(2**63) - 1)],
)
@pytest.mark.parametrize("batch_size", [None, 1])
def test_async_bulk_create_integer_array_overflow(pg_unified, field, value, batch_size):
    alias, _ = pg_unified

    class Rollback(Exception):
        pass

    async def write():
        members = S13Member.objects.using(alias)
        new = members.filter(name__in=["overflow-a", "overflow-b"])
        objects = [S13Member(name="overflow-a"), S13Member(name="overflow-b", **{field: value})]
        async with stochelo.aatomic(using=alias):
            with pytest.raises(DataError) as failure:
                async with stochelo.aatomic(using=alias):
                    await members.abulk_create(objects, batch_size=batch_size)
            assert failure.value.__cause__.sqlstate == "22003"
            assert not await new.aexists()
            assert all(obj._state.adding and obj.pk is None for obj in objects)
            setattr(objects[1], field, 32767)
            await members.abulk_create(objects, batch_size=batch_size)
            assert getattr(await members.aget(pk=objects[1].pk), field) == 32767
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(Rollback):
            asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("value", [2**63, str(-(2**63) - 1), Decimal(2**63)])
def test_async_oversized_integer_writes(pg_unified, value):
    alias, _ = pg_unified

    class Rollback(Exception):
        pass

    async def write():
        members = S13Member.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            obj = await members.acreate(name="wide", big_val=12)
            obj.big_val = value
            assert await members.none().aupdate(big_val=value) == 0
            with pytest.raises(DataError) as failure:
                async with stochelo.aatomic(using=alias):
                    await obj.asave(using=alias, update_fields=["big_val"])
            assert failure.value.__cause__.sqlstate == "22003"
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await members.filter(pk=obj.pk).aupdate(big_val=value)
            with pytest.raises(DataError):
                await members.aget_or_create(name="wide-new", defaults={"big_val": value})
            with pytest.raises(DataError):
                await members.aupdate_or_create(pk=obj.pk, defaults={"big_val": value})
            assert (await members.aget(pk=obj.pk)).big_val == 12
            assert not await members.filter(name="wide-new").aexists()
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(Rollback):
            asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "-Infinity"])
def test_async_postgres_nonfinite_float_writes(pg_unified, value):
    alias, _ = pg_unified
    expected = float(value).hex()

    class Rollback(Exception):
        pass

    async def write():
        members = S13Member.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            obj = await members.acreate(name="nonfinite", ratio=value)
            assert (await members.aget(pk=obj.pk)).ratio.hex() == expected
            pair = [S13Member(name="finite", ratio=0.5), S13Member(name="nonfinite", ratio=value)]
            await members.abulk_create(pair)
            assert (await members.aget(pk=pair[1].pk)).ratio.hex() == expected
            assert await members.filter(pk=obj.pk).aupdate(ratio=1.25) == 1
            obj.ratio = value
            await obj.asave(using=alias, update_fields=["ratio"])
            assert (await members.aget(pk=obj.pk)).ratio.hex() == expected
            pair[0].ratio = value
            pair[1].ratio = 2.5
            assert await members.abulk_update(pair, ["ratio"]) == 2
            assert (await members.aget(pk=pair[0].pk)).ratio.hex() == expected
            assert (await members.aget(pk=pair[1].pk)).ratio == 2.5
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(Rollback):
            asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("batch_size", [None, 1, 2])
def test_async_postgres_float_zero_sign(pg_unified, batch_size):
    alias, _ = pg_unified
    expected = {None: [-0.0] * 3, 1: [0.0] * 3, 2: [-0.0, -0.0, 0.0]}[batch_size]

    class Rollback(Exception):
        pass

    async def write():
        members = S13Member.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            rows = [S13Member(name="async", ratio=-0.0) for _ in range(3)]
            await members.abulk_create(rows, batch_size=batch_size)
            assert [(await members.aget(pk=obj.pk)).ratio.hex() for obj in rows] == [v.hex() for v in expected]
            assert all(obj.ratio.hex() == (-0.0).hex() for obj in rows)
            assert await members.abulk_update(rows, ["ratio"]) == 3
            assert [(await members.aget(pk=obj.pk)).ratio.hex() for obj in rows] == [0.0.hex()] * 3
            single = await members.acreate(name="single", ratio="-0.0")
            assert (await members.aget(pk=single.pk)).ratio.hex() == 0.0.hex()
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(Rollback):
            asyncio.run(write())


@pytest.mark.parametrize("shape", ["instance", "queryset", "join", "prefetch"])
def test_async_leaf_cascade(pg_unified, shape):
    alias, _ = pg_unified
    members = S13Member.objects.using(alias)
    items = S13Item.objects.using(alias)

    class Rollback(Exception):
        pass

    async def write():
        async with stochelo.aatomic(using=alias):
            obj = await members.acreate(name="leaf-cascade")
            pk = obj.pk
            other = await members.acreate(name="keep-leaf")
            await items.acreate(member=obj, title="delete-1")
            await items.acreate(member=obj, title="delete-2")
            await items.acreate(member=other, title="keep")
            orphan = await items.acreate(title="orphan")
            rows = members.filter(pk=pk)
            if shape == "instance":
                result = await obj.adelete(using=alias)
                assert obj.pk is None
            elif shape == "join":
                result = await rows.filter(s13item__title__startswith="delete-").adelete()
            elif shape == "prefetch":
                result = await rows.prefetch_related("s13item_set").adelete()
            else:
                result = await rows.adelete()
            assert result == (3, {S13Item._meta.label: 2, S13Member._meta.label: 1})
            assert not await rows.aexists()
            assert not await items.filter(member_id=pk).aexists()
            assert await items.filter(member=other).acount() == 1
            assert await items.filter(pk=orphan.pk).aexists()
            assert await rows.adelete() == (0, {})
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        with pytest.raises(Rollback):
            asyncio.run(write())
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0
    assert not members.filter(name="keep-leaf").exists()


@pytest.mark.parametrize("sender", [S13Member, S13Item])
def test_async_leaf_cascade_respects_new_signals(pg_unified, sender):
    alias, _ = pg_unified

    class Rollback(Exception):
        pass

    def reject_delete(**kwargs):
        pytest.fail("unexpected delete")

    async def write():
        async with stochelo.aatomic(using=alias):
            members = S13Member.objects.using(alias)
            items = S13Item.objects.using(alias)
            obj = await members.acreate(name="leaf-signals")
            await items.acreate(member=obj, title="keep")
            assert await members.filter(pk=-1).adelete() == (0, {})
            pre_delete.connect(reject_delete, sender=sender)
            try:
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await members.filter(pk=obj.pk).adelete()
                with pytest.raises(NotSupportedError, match="aatomic"):
                    await obj.adelete(using=alias)
                assert await items.filter(member=obj).acount() == 1
            finally:
                pre_delete.disconnect(reject_delete, sender=sender)
            assert (await obj.adelete(using=alias))[0] == 2
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(Rollback):
            asyncio.run(write())


def test_postgres_live_concurrent_async_gather_parity(pg_unified):
    alias, seeded = pg_unified
    item_pks = [it.pk for it in seeded["items"][:20]]

    async def run_concurrent_suite():
        got_models = await asyncio.gather(
            *[S13Item.objects.using(alias).aget(pk=pk) for pk in item_pks]
        )
        got_counts = await asyncio.gather(
            *[S13Item.objects.using(alias).filter(points__gte=i * 10).acount() for i in range(1, 21)]
        )
        got_exists = await asyncio.gather(
            *[S13Item.objects.using(alias).filter(points__gte=i * 15).aexists() for i in range(1, 21)]
        )
        first_item = await S13Item.objects.using(alias).order_by("id").afirst()
        last_item = await S13Item.objects.using(alias).order_by("id").alast()
        listed_sr = await stochelo.alist(
            S13Item.objects.using(alias)
            .select_related("member", "member__org")
            .filter(published=True)
            .order_by("id")[:10]
        )
        listed_vals = await stochelo.alist(
            S13Member.objects.using(alias).values("id", "name", "active").order_by("id")
        )
        listed_flat = await stochelo.alist(
            S13Member.objects.using(alias).order_by("id").values_list("name", flat=True)
        )
        listed_tuples = await stochelo.alist(
            S13Member.objects.using(alias).order_by("id").values_list("id", "active")
        )
        return {
            "models": [(m.id, m.title, m.points, m.weight, m.published) for m in got_models],
            "counts": list(got_counts),
            "exists": list(got_exists),
            "first": (first_item.id, first_item.title) if first_item else None,
            "last": (last_item.id, last_item.title) if last_item else None,
            "sr": [
                (
                    x.id,
                    x.title,
                    x._state.fields_cache["member"].name
                    if x._state.fields_cache.get("member")
                    else None,
                    x._state.fields_cache["member"]._state.fields_cache["org"].name
                    if (
                        x._state.fields_cache.get("member")
                        and x._state.fields_cache["member"]._state.fields_cache.get("org")
                    )
                    else None,
                )
                for x in listed_sr
            ],
            "vals": listed_vals,
            "flat": listed_flat,
            "tuples": listed_tuples,
        }

    # Stock Django baseline (unpatched)
    stock_res = asyncio.run(run_concurrent_suite())

    # Stochelo native tokio-postgres async wire path
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        async_res = asyncio.run(run_concurrent_suite())
        asnap = stochelo.get_async_wire_telemetry()

        # Verify DoesNotExist & MultipleObjectsReturned semantics in async path
        async def check_async_errors():
            with pytest.raises(S13Item.DoesNotExist):
                await S13Item.objects.using(alias).aget(pk=-999999)
            with pytest.raises(S13Item.MultipleObjectsReturned):
                await S13Item.objects.using(alias).aget(published=True)

        asyncio.run(check_async_errors())

    assert async_res == stock_res
    assert asnap.async_wire_fallbacks == 0, asnap
    assert asnap.async_wire_executions == 66, asnap


def _call_lean_oracle(payload: dict) -> dict:
    assert ORACLE_BIN.exists(), f"Lean oracle binary not found at {ORACLE_BIN}"
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_lean4_wire_v2_oracle_differential():
    float_bits = struct.unpack(">Q", struct.pack(">d", 3.25))[0]
    base_route = {
        "direct_driver_enabled": True,
        "supported_vendor": True,
        "is_unified_rust_backend": True,
        "not_in_atomic_block": False,
        "autocommit_enabled": False,
        "not_memory_sqlite": False,
        "not_debug_cursor": True,
        "not_queries_logged": True,
        "no_execute_wrappers": True,
        "primitive_columns_only": True,
        "no_custom_converters": True,
        "supported_params_only": True,
    }
    base_async_route = {
        "direct_driver_enabled": True,
        "is_postgres": True,
        "not_in_atomic_block": True,
        "autocommit_enabled": True,
        "not_debug_cursor": True,
        "not_queries_logged": True,
        "no_execute_wrappers": True,
        "primitive_columns_only": True,
        "no_custom_converters": True,
        "supported_params_only": True,
    }
    tx_trace = {
        "initial_ids": [1, 2],
        "ops": [
            {"op": "begin"},
            {"op": "write", "ids": [1, 2, 3]},
            {"op": "savepoint", "sid": "sp1"},
            {"op": "write", "ids": [1, 2, 3, 4]},
            {"op": "rollback_to_savepoint", "sid": "sp1"},
            {"op": "release_savepoint", "sid": "sp1"},
        ],
    }

    oracle = _call_lean_oracle(
        {
            "op": "wire_v2",
            "route_request": base_route,
            "async_route_request": base_async_route,
            "tx_trace": tx_trace,
            "specs": [
                {"attname": "id", "is_bool": False},
                {"attname": "ratio", "is_bool": False},
                {"attname": "active", "is_bool": True},
            ],
            "rows": [
                [
                    {"kind": "int", "value": 1},
                    {"kind": "float_bits", "value": float_bits},
                    {"kind": "int", "value": 1},
                ],
                [
                    {"kind": "int", "value": 2},
                    {"kind": "null"},
                    {"kind": "int", "value": 0},
                ],
            ],
            "concurrent_snapshot_ids": [1, 2, 3, 4, 5, 6],
        }
    )

    assert oracle["route_decision"] == "direct_wire"
    assert evaluate_wire_v2_route(**base_route) is True
    assert oracle["async_route_decision"] == "direct_wire"
    assert evaluate_async_pg_route(**base_async_route) is True
    assert oracle["committed_ids"] == [1, 2]
    assert oracle["django_ids"] == [1, 2, 3]
    assert oracle["wire_ids"] == [1, 2, 3]
    assert oracle["visibility_agree"] is True
    assert oracle["in_transaction"] is True
    assert oracle["savepoints"] == []
    assert oracle["async_sync_agree"] is True
    assert oracle["concurrent_order_independent"] is True
    assert oracle["concurrent_even_count"] == 3
    assert oracle["concurrent_gt_count"] == 4

    # Verify outer rollback trace restores exact initial committed state
    rb_oracle = _call_lean_oracle(
        {
            "op": "wire_v2",
            "route_request": base_route,
            "async_route_request": base_async_route,
            "tx_trace": {
                "initial_ids": [10, 20],
                "ops": [
                    {"op": "begin"},
                    {"op": "write", "ids": [10, 20, 30]},
                    {"op": "savepoint", "sid": "s1"},
                    {"op": "write", "ids": [10, 20, 30, 40]},
                    {"op": "rollback"},
                ],
            },
            "specs": [],
            "rows": [],
            "concurrent_snapshot_ids": [1, 2, 3],
        }
    )
    assert rb_oracle["committed_ids"] == [10, 20]
    assert rb_oracle["django_ids"] == [10, 20]
    assert rb_oracle["wire_ids"] == [10, 20]
    assert rb_oracle["in_transaction"] is False

    # Verify mandatory guards still reject even when is_unified_rust_backend = True
    for guard_key in (
        "direct_driver_enabled",
        "supported_vendor",
        "not_debug_cursor",
        "not_queries_logged",
        "no_execute_wrappers",
        "primitive_columns_only",
        "no_custom_converters",
        "supported_params_only",
    ):
        flipped = {**base_route, guard_key: False}
        res = _call_lean_oracle(
            {
                "op": "wire_v2",
                "route_request": flipped,
                "async_route_request": base_async_route,
                "tx_trace": {"initial_ids": [], "ops": []},
                "specs": [],
                "rows": [],
                "concurrent_snapshot_ids": [],
            }
        )
        assert res["route_decision"] == "dbapi_native", guard_key
        assert evaluate_wire_v2_route(**flipped) is False, guard_key

    # Verify non-unified backend rejects in_atomic_block, autocommit=False, and :memory: SQLite
    non_unified = {
        **base_route,
        "is_unified_rust_backend": False,
        "not_in_atomic_block": True,
        "autocommit_enabled": True,
        "not_memory_sqlite": True,
    }
    assert evaluate_wire_v2_route(**non_unified) is True
    for session_guard in ("not_in_atomic_block", "autocommit_enabled", "not_memory_sqlite"):
        flipped = {**non_unified, session_guard: False}
        res = _call_lean_oracle(
            {
                "op": "wire_v2",
                "route_request": flipped,
                "async_route_request": base_async_route,
                "tx_trace": {"initial_ids": [], "ops": []},
                "specs": [],
                "rows": [],
                "concurrent_snapshot_ids": [],
            }
        )
        assert res["route_decision"] == "dbapi_native", session_guard
        assert evaluate_wire_v2_route(**flipped) is False, session_guard

    # Verify async PG route guards match Lean 4 oracle
    for guard_key in base_async_route:
        flipped_async = {**base_async_route, guard_key: False}
        res = _call_lean_oracle(
            {
                "op": "wire_v2",
                "route_request": base_route,
                "async_route_request": flipped_async,
                "tx_trace": {"initial_ids": [], "ops": []},
                "specs": [],
                "rows": [],
                "concurrent_snapshot_ids": [],
            }
        )
        assert res["async_route_decision"] == "dbapi_native", guard_key
        assert evaluate_async_pg_route(**flipped_async) is False, guard_key
