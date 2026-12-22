import datetime
from decimal import Decimal
import os
import threading
import time
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.db import connections, models
from django.db.models import F, Lookup
from django.db.models.functions import Lower
from django.db.models.query import QuerySet
from django.db.models.signals import post_init, post_save, pre_init, pre_save
import pytest

import stochelo
from stochelo._native import RustPgSession
from stochelo.backends.postgresql.base import _normalize_pg_host
from stochelo.schema import can_fast_direct_create, can_hydrate_model_natively, get_native_schema
from stochelo.wire import COERCE_NONE


class Pr12UpperPrefixField(models.CharField):
    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return f"TAG:{value.upper()}"


class Pr12Workspace(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    code = models.CharField(max_length=64)
    opened_on = models.DateField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_workspace"
        ordering = ["-code"]


class Pr12Project(models.Model):
    workspace = models.ForeignKey(Pr12Workspace, on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=64)
    created_on = models.DateField(null=True)
    updated_at = models.DateTimeField(null=True)
    cutoff = models.TimeField(null=True)
    budget = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    metadata = models.JSONField(null=True)
    digest = models.BinaryField(null=True)
    tag_code = Pr12UpperPrefixField(max_length=64, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_project"
        ordering = ["id"]


class Pr12OrderedGroup(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_ordered_group"
        ordering = ["-label"]


class Pr12Task(models.Model):
    project = models.ForeignKey(Pr12Project, on_delete=models.CASCADE, null=True)
    group = models.ForeignKey(Pr12OrderedGroup, on_delete=models.CASCADE, null=True)
    title = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    small_rank = models.SmallIntegerField(null=True)
    weight = models.FloatField(null=True)
    active = models.BooleanField(default=True)
    external_uid = models.UUIDField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_task"
        ordering = ["id"]


class Pr12TrackedQuerySet(QuerySet):
    hook_calls: list[str] = []

    def _clone(self):
        self.__class__.hook_calls.append("_clone")
        return super()._clone()

    def _filter_or_exclude_inplace(self, negate, args, kwargs):
        self.__class__.hook_calls.append(f"_filter_or_exclude_inplace:{negate}")
        return super()._filter_or_exclude_inplace(negate, args, kwargs)


class Pr12CustomQsItem(models.Model):
    title = models.CharField(max_length=64)
    score = models.IntegerField(default=0)

    objects = Pr12TrackedQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_custom_qs_item"
        ordering = ["id"]


class Pr12SignalTarget(models.Model):
    title = models.CharField(max_length=64)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr12_signal_target"
        ordering = ["id"]


PR12_MODELS = [
    Pr12Workspace,
    Pr12Project,
    Pr12OrderedGroup,
    Pr12Task,
    Pr12CustomQsItem,
    Pr12SignalTarget,
]

PR12_DROP_ORDER = [
    "stochelo_pr12_signal_target",
    "stochelo_pr12_custom_qs_item",
    "stochelo_pr12_task",
    "stochelo_pr12_ordered_group",
    "stochelo_pr12_project",
    "stochelo_pr12_workspace",
]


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


def _pg_settings(engine: str) -> dict:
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


def _pg_dsn() -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    dbname = POSTGRES_TEST_DATABASE
    parts = [f"host='{host}'", f"port='{port}'", f"dbname='{dbname}'"]
    if os.environ.get("PGUSER"):
        parts.append(f"user='{os.environ['PGUSER']}'")
    if os.environ.get("PGPASSWORD"):
        parts.append(f"password='{os.environ['PGPASSWORD']}'")
    return " ".join(parts)


def _pg_is_available() -> bool:
    try:
        sess = RustPgSession(_pg_dsn())
        ok = sess.ping()
        sess.close()
        return bool(ok)
    except Exception:
        return False


def _seed_pr12_data(alias: str) -> dict:
    w1 = Pr12Workspace.objects.using(alias).create(
        id=uuid.UUID("11111111-aaaa-bbbb-cccc-000000000001"),
        code="WS-ALPHA",
        opened_on=datetime.date(2025, 1, 15),
    )
    w2 = Pr12Workspace.objects.using(alias).create(
        id=uuid.UUID("22222222-aaaa-bbbb-cccc-000000000002"),
        code="WS-BETA",
        opened_on=None,
    )

    p1 = Pr12Project.objects.using(alias).create(
        workspace=w1,
        name="Core",
        created_on=datetime.date(2026, 3, 10),
        updated_at=datetime.datetime(2026, 3, 10, 12, 34, 56, 654321),
        cutoff=datetime.time(9, 15, 30, 125000),
        budget=Decimal("1250.00"),
        metadata={"tier": "enterprise", "flags": [True, False, None, 3]},
        digest=b"\x01\x02pr12\xfe",
        tag_code="alpha",
    )
    p2 = Pr12Project.objects.using(alias).create(
        workspace=w2,
        name="Edge",
        created_on=datetime.date(2024, 2, 29),
        updated_at=datetime.datetime(2024, 2, 29, 23, 59, 59),
        cutoff=datetime.time(18, 0, 0),
        budget=Decimal("-42.50"),
        metadata=["list", "payload", 99],
        digest=b"",
        tag_code="beta",
    )
    p3 = Pr12Project.objects.using(alias).create(
        workspace=None,
        name="Nulls",
        created_on=None,
        updated_at=None,
        cutoff=None,
        budget=None,
        metadata=None,
        digest=None,
        tag_code=None,
    )

    g1 = Pr12OrderedGroup.objects.using(alias).create(label="A-first")
    g2 = Pr12OrderedGroup.objects.using(alias).create(label="Z-last")

    t1 = Pr12Task.objects.using(alias).create(
        project=p1,
        group=g1,
        title="Alpha",
        score=10,
        small_rank=1,
        weight=1.5,
        active=True,
        external_uid=uuid.UUID("aaaaaaaa-0000-1111-2222-333333333331"),
    )
    t2 = Pr12Task.objects.using(alias).create(
        project=p2,
        group=g2,
        title="beta",
        score=20,
        small_rank=2,
        weight=2.25,
        active=False,
        external_uid=uuid.UUID("bbbbbbbb-0000-1111-2222-333333333332"),
    )
    t3 = Pr12Task.objects.using(alias).create(
        project=p3,
        group=None,
        title="Gamma",
        score=20,
        small_rank=None,
        weight=None,
        active=True,
        external_uid=None,
    )
    t4 = Pr12Task.objects.using(alias).create(
        project=None,
        group=g1,
        title="Delta",
        score=30,
        small_rank=3,
        weight=0.0,
        active=False,
        external_uid=uuid.UUID("dddddddd-0000-1111-2222-333333333334"),
    )

    c1 = Pr12CustomQsItem.objects.using(alias).create(title="One", score=1)
    c2 = Pr12CustomQsItem.objects.using(alias).create(title="Two", score=2)

    s1 = Pr12SignalTarget.objects.using(alias).create(title="Sig1", score=7)
    s2 = Pr12SignalTarget.objects.using(alias).create(title="Sig2", score=9)

    return {
        "workspaces": [w1, w2],
        "projects": [p1, p2, p3],
        "groups": [g1, g2],
        "tasks": [t1, t2, t3, t4],
        "custom_items": [c1, c2],
        "signals": [s1, s2],
    }


def _create_sqlite_db(alias: str, engine: str, db_name: str):
    _register_alias(alias, {"ENGINE": engine, "NAME": db_name})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in PR12_MODELS:
            ed.create_model(mdl)
    seeded = _seed_pr12_data(alias)
    return alias, seeded


def _create_pg_db(alias: str, engine: str):
    if not _pg_is_available():
        pytest.skip("PostgreSQL 18 not reachable")
    _register_alias(alias, _pg_settings(engine))
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in PR12_DROP_ORDER:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with conn.schema_editor() as ed:
        for mdl in PR12_MODELS:
            ed.create_model(mdl)
    seeded = _seed_pr12_data(alias)
    return alias, seeded


def _drop_pg_tables(alias: str) -> None:
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in PR12_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception:
        pass


@pytest.fixture(scope="module")
def sqlite_stock_db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("pr12_sqlite_stock") / "db.sqlite3")
    alias, seeded = _create_sqlite_db("pr12_sqlite_stock", "django.db.backends.sqlite3", path)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def sqlite_unified_db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("pr12_sqlite_unified") / "db.sqlite3")
    alias, seeded = _create_sqlite_db(
        "pr12_sqlite_unified", "stochelo.backends.sqlite3", path
    )
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_stock_db():
    alias, seeded = _create_pg_db("pr12_pg_stock", "django.db.backends.postgresql")
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _drop_pg_tables(alias)
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db():
    alias, seeded = _create_pg_db("pr12_pg_unified", "stochelo.backends.postgresql")
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _drop_pg_tables(alias)
        _unregister_alias(alias)


def _normalize_bytes(val):
    if isinstance(val, memoryview):
        return bytes(val)
    return val


def _assert_rich_f_projections(alias: str, *, expect_wire: bool) -> None:
    def _run_queries():
        ws_vals = list(
            Pr12Task.objects.using(alias)
            .order_by("id")
            .values("id", ws_id=F("project__workspace_id"))
        )
        ann_objs = list(
            Pr12Task.objects.using(alias)
            .order_by("id")
            .annotate(uid_alias=F("external_uid"), ws_alias=F("project__workspace_id"))
        )
        ann_pairs = [(o.id, o.uid_alias, o.ws_alias) for o in ann_objs]
        proj_vals = list(
            Pr12Project.objects.using(alias)
            .order_by("id")
            .values(
                "id",
                d=F("created_on"),
                dt=F("updated_at"),
                tm=F("cutoff"),
                amt=F("budget"),
                meta=F("metadata"),
                raw=F("digest"),
                custom_tag=F("tag_code"),
            )
        )
        proj_norm = [
            {**row, "raw": _normalize_bytes(row["raw"])} for row in proj_vals
        ]
        proj_ann = [
            (o.id, o.d_ann, o.amt_ann, o.meta_ann, o.tag_ann)
            for o in Pr12Project.objects.using(alias)
            .order_by("id")
            .annotate(
                d_ann=F("created_on"),
                amt_ann=F("budget"),
                meta_ann=F("metadata"),
                tag_ann=F("tag_code"),
            )
        ]
        flat_uuids = list(
            Pr12Task.objects.using(alias)
            .order_by("id")
            .values_list(F("project__workspace_id"), flat=True)
        )
        return ws_vals, ann_pairs, proj_norm, proj_ann, flat_uuids

    stock_res = _run_queries()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        if expect_wire:
            with stochelo.direct_driver():
                stochelo.reset_wire_telemetry()
                native_res = _run_queries()
                wire_snap = stochelo.get_wire_telemetry()
        else:
            native_res = _run_queries()
            wire_snap = None
        tel_snap = stochelo.get_telemetry()

    assert tel_snap.fallback_executions == 0, f"Unexpected ORM fallback: {tel_snap}"
    assert tel_snap.native_executions == 5
    if expect_wire:
        assert wire_snap is not None
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions == 5

    ws_vals, ann_pairs, proj_norm, proj_ann, flat_uuids = native_res
    assert native_res == stock_res

    assert type(ws_vals[0]["ws_id"]) is uuid.UUID
    assert type(ws_vals[1]["ws_id"]) is uuid.UUID
    assert ws_vals[2]["ws_id"] is None
    assert ws_vals[3]["ws_id"] is None

    assert type(ann_pairs[0][1]) is uuid.UUID
    assert type(ann_pairs[0][2]) is uuid.UUID
    assert ann_pairs[2][1] is None
    assert ann_pairs[2][2] is None

    assert type(proj_norm[0]["d"]) is datetime.date
    assert type(proj_norm[0]["dt"]) is datetime.datetime
    assert type(proj_norm[0]["tm"]) is datetime.time
    assert type(proj_norm[0]["amt"]) is Decimal
    assert str(proj_norm[0]["amt"]) == "1250.00"
    assert proj_norm[0]["meta"] == {"tier": "enterprise", "flags": [True, False, None, 3]}
    assert proj_norm[0]["raw"] == b"\x01\x02pr12\xfe"
    assert proj_norm[0]["custom_tag"] == "TAG:ALPHA"

    assert proj_norm[1]["meta"] == ["list", "payload", 99]
    assert proj_norm[1]["custom_tag"] == "TAG:BETA"
    assert proj_norm[2]["d"] is None
    assert proj_norm[2]["meta"] is None
    assert proj_norm[2]["custom_tag"] is None

    assert type(proj_ann[0][1]) is datetime.date
    assert type(proj_ann[0][2]) is Decimal
    assert proj_ann[0][3] == {"tier": "enterprise", "flags": [True, False, None, 3]}
    assert proj_ann[0][4] == "TAG:ALPHA"

    assert type(flat_uuids[0]) is uuid.UUID
    assert flat_uuids[2] is None


def test_rich_type_f_projections_sqlite(sqlite_stock_db, sqlite_unified_db):
    stock_alias, _ = sqlite_stock_db
    unified_alias, _ = sqlite_unified_db
    _assert_rich_f_projections(stock_alias, expect_wire=False)
    _assert_rich_f_projections(stock_alias, expect_wire=True)
    _assert_rich_f_projections(unified_alias, expect_wire=True)


def test_rich_type_f_projections_postgres(pg_stock_db, pg_unified_db):
    stock_alias, _ = pg_stock_db
    unified_alias, _ = pg_unified_db
    _assert_rich_f_projections(stock_alias, expect_wire=False)
    _assert_rich_f_projections(stock_alias, expect_wire=True)
    _assert_rich_f_projections(unified_alias, expect_wire=True)


def test_fast_filter_and_order_by_equivalence(sqlite_unified_db):
    alias, seeded = sqlite_unified_db
    p1 = seeded["projects"][0]

    def _run_suite():
        out = {}
        out["eq_int"] = list(Pr12Task.objects.using(alias).filter(score=20).values_list("title", flat=True))
        out["ex_int"] = list(Pr12Task.objects.using(alias).exclude(score=20).values_list("title", flat=True))
        out["eq_str"] = list(Pr12Task.objects.using(alias).filter(title="Alpha").values_list("id", flat=True))
        out["ex_str"] = list(Pr12Task.objects.using(alias).exclude(title="Alpha").values_list("title", flat=True))
        out["eq_bool_t"] = list(Pr12Task.objects.using(alias).filter(active=True).values_list("title", flat=True))
        out["eq_bool_f"] = list(Pr12Task.objects.using(alias).filter(active=False).values_list("title", flat=True))
        out["ex_bool_t"] = list(Pr12Task.objects.using(alias).exclude(active=True).values_list("title", flat=True))
        out["eq_float"] = list(Pr12Task.objects.using(alias).filter(weight=1.5).values_list("title", flat=True))
        out["ex_float"] = list(Pr12Task.objects.using(alias).exclude(weight=1.5).values_list("title", flat=True))
        out["eq_none"] = list(Pr12Task.objects.using(alias).filter(small_rank=None).values_list("title", flat=True))
        out["ex_none"] = list(Pr12Task.objects.using(alias).exclude(small_rank=None).values_list("title", flat=True))
        out["ex_nullable_val"] = list(Pr12Task.objects.using(alias).exclude(small_rank=1).values_list("title", flat=True))
        out["fk_id_eq"] = list(Pr12Task.objects.using(alias).filter(project_id=p1.id).values_list("title", flat=True))
        out["fk_id_ex"] = list(Pr12Task.objects.using(alias).exclude(project_id=p1.id).values_list("title", flat=True))
        out["fk_id_none"] = list(Pr12Task.objects.using(alias).filter(project_id=None).values_list("title", flat=True))
        out["fk_id_ex_none"] = list(Pr12Task.objects.using(alias).exclude(project_id=None).values_list("title", flat=True))
        out["ord_asc"] = list(Pr12Task.objects.using(alias).order_by("score").values_list("score", flat=True))
        out["ord_desc"] = list(Pr12Task.objects.using(alias).order_by("-score").values_list("score", flat=True))
        out["ord_pk"] = list(Pr12Task.objects.using(alias).order_by("pk").values_list("id", flat=True))
        out["ord_neg_pk"] = list(Pr12Task.objects.using(alias).order_by("-pk").values_list("id", flat=True))
        out["ord_clear"] = sorted(Pr12Task.objects.using(alias).order_by().values_list("id", flat=True))
        out["ord_reset_expr"] = list(
            Pr12Task.objects.using(alias)
            .order_by(Lower("title"))
            .order_by("-score")
            .distinct()
            .values_list("score", flat=True)
        )
        out["ord_fk_meta"] = list(
            Pr12Task.objects.using(alias)
            .filter(group__isnull=False)
            .order_by("group", "id")
            .values_list("title", flat=True)
        )
        out["ord_fk_id"] = list(
            Pr12Task.objects.using(alias)
            .filter(group__isnull=False)
            .order_by("group_id", "id")
            .values_list("title", flat=True)
        )
        out["get_pk"] = Pr12Task.objects.using(alias).get(title="Alpha").score
        return out

    stock = _run_suite()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native = _run_suite()
        tel = stochelo.get_telemetry()
        wire = stochelo.get_wire_telemetry()

    assert native == stock
    assert tel.fallback_executions == 0, f"Unexpected ORM fallback: {tel}"
    assert wire.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire}"


def test_fast_filter_guards_bool_int_bounds_nan_sticky_and_custom_qs(sqlite_unified_db):
    alias, _ = sqlite_unified_db

    # 1. bool vs int, small int bounds, and NaN fall back / match stock Django identically
    def _edge_queries():
        return {
            "bool_on_int": list(
                Pr12Task.objects.using(alias).filter(score=True).values_list("id", flat=True)
            ),
            "int_on_bool": list(
                Pr12Task.objects.using(alias).filter(active=1).values_list("id", flat=True)
            ),
            "small_overflow": list(
                Pr12Task.objects.using(alias).filter(small_rank=999999).values_list("id", flat=True)
            ),
            "sticky": list(
                Pr12Task.objects.using(alias)
                .filter(score=20)
                ._next_is_sticky()
                .filter(active=True)
                .values_list("title", flat=True)
            ),
        }

    stock_edges = _edge_queries()
    with stochelo.patch_django():
        native_edges = _edge_queries()
    assert native_edges == stock_edges

    # Non-finite float must not crash or diverge from stock Django
    try:
        stock_nan = list(
            Pr12Task.objects.using(alias).filter(weight=float("nan")).values_list("id", flat=True)
        )
        stock_nan_err = None
    except Exception as exc:
        stock_nan = None
        stock_nan_err = type(exc)

    with stochelo.patch_django():
        if stock_nan_err is not None:
            with pytest.raises(stock_nan_err):
                list(
                    Pr12Task.objects.using(alias)
                    .filter(weight=float("nan"))
                    .values_list("id", flat=True)
                )
        else:
            native_nan = list(
                Pr12Task.objects.using(alias)
                .filter(weight=float("nan"))
                .values_list("id", flat=True)
            )
            assert native_nan == stock_nan

    # 2. Custom QuerySet subclass overriding _clone / _filter_or_exclude_inplace is NOT bypassed
    with stochelo.patch_django():
        Pr12TrackedQuerySet.hook_calls.clear()
        res = list(
            Pr12CustomQsItem.objects.using(alias).filter(score=1).values_list("title", flat=True)
        )
        assert res == ["One"]
        assert "_clone" in Pr12TrackedQuerySet.hook_calls
        assert "_filter_or_exclude_inplace:False" in Pr12TrackedQuerySet.hook_calls

    # 3. Dynamic custom exact lookup registered on a field is NOT bypassed
    class _AlwaysFalseExact(Lookup):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    title_field = Pr12Task._meta.get_field("title")
    title_field.register_lookup(_AlwaysFalseExact)
    try:
        with stochelo.patch_django():
            assert list(Pr12Task.objects.using(alias).filter(title="Alpha")) == []
    finally:
        title_field._unregister_lookup(_AlwaysFalseExact)

    with stochelo.patch_django():
        assert len(list(Pr12Task.objects.using(alias).filter(title="Alpha"))) == 1


def test_signal_receiver_short_circuit_and_runtime_monkeypatch(sqlite_unified_db):
    alias, _ = sqlite_unified_db
    schema = get_native_schema(Pr12SignalTarget)
    assert schema is not None

    with stochelo.patch_django(), stochelo.direct_driver():
        assert can_hydrate_model_natively(schema) is True
        assert can_fast_direct_create(schema) is True

        events: list[str] = []

        def _on_pre_init(sender, **kwargs):
            events.append("pre_init")

        def _on_post_init(sender, instance, **kwargs):
            events.append(f"post_init:{instance.title}")

        def _on_pre_save(sender, instance, **kwargs):
            events.append(f"pre_save:{instance.title}")

        def _on_post_save(sender, instance, created, **kwargs):
            events.append(f"post_save:{instance.title}:{created}")

        pre_init.connect(_on_pre_init, sender=Pr12SignalTarget)
        post_init.connect(_on_post_init, sender=Pr12SignalTarget)
        pre_save.connect(_on_pre_save, sender=Pr12SignalTarget)
        post_save.connect(_on_post_save, sender=Pr12SignalTarget)
        try:
            assert can_hydrate_model_natively(schema) is False
            assert can_fast_direct_create(schema) is False

            fetched = list(Pr12SignalTarget.objects.using(alias).order_by("id"))
            assert len(fetched) == 2
            assert events.count("pre_init") == 2
            assert "post_init:Sig1" in events
            assert "post_init:Sig2" in events

            events.clear()
            created_obj = Pr12SignalTarget.objects.using(alias).create(title="Sig3", score=11)
            try:
                assert "pre_init" in events
                assert "post_init:Sig3" in events
                assert "pre_save:Sig3" in events
                assert "post_save:Sig3:True" in events
            finally:
                Pr12SignalTarget.objects.using(alias).filter(pk=created_obj.pk).delete()
        finally:
            pre_init.disconnect(_on_pre_init, sender=Pr12SignalTarget)
            post_init.disconnect(_on_post_init, sender=Pr12SignalTarget)
            pre_save.disconnect(_on_pre_save, sender=Pr12SignalTarget)
            post_save.disconnect(_on_post_save, sender=Pr12SignalTarget)

        assert can_hydrate_model_natively(schema) is True
        assert can_fast_direct_create(schema) is True

        # Runtime monkey-patch of __init__ must still be detected immediately
        patched_calls = []
        orig_init = Pr12SignalTarget.__init__

        def _custom_init(self, *args, **kwargs):
            orig_init(self, *args, **kwargs)
            patched_calls.append(self.title)

        Pr12SignalTarget.__init__ = _custom_init
        try:
            assert can_hydrate_model_natively(schema) is False
            rows = list(Pr12SignalTarget.objects.using(alias).order_by("id"))
            assert len(rows) == 2
            assert patched_calls == ["Sig1", "Sig2"]
        finally:
            Pr12SignalTarget.__init__ = orig_init

        assert can_hydrate_model_natively(schema) is True


def test_pg_host_normalization():
    assert _normalize_pg_host("/tmp") == "/tmp"
    assert _normalize_pg_host("/var/run/postgresql/") == "/var/run/postgresql"
    assert _normalize_pg_host("/tmp/.s.PGSQL.5432") == "/tmp"
    assert _normalize_pg_host("db.example.internal") == "db.example.internal"


def test_postgres_rust_session_releases_gil_during_io():
    if not _pg_is_available():
        pytest.skip("PostgreSQL 18 not reachable")

    dsn = _pg_dsn()
    num_workers = 4
    sleep_secs = 0.12
    sessions = [RustPgSession(dsn) for _ in range(num_workers)]
    barrier = threading.Barrier(num_workers + 1)
    stop_cpu = threading.Event()
    cpu_iters = 0
    errors: list[BaseException] = []

    def _pg_worker(sess: RustPgSession):
        try:
            barrier.wait(timeout=5.0)
            rows = sess.exec_values_list(
                "SELECT 1::bigint FROM pg_sleep(%s)",
                (sleep_secs,),
                bytes([COERCE_NONE]),
                False,
            )
            assert rows is not None and len(rows) == 1 and rows[0][0] == 1
        except BaseException as exc:
            errors.append(exc)

    def _cpu_worker():
        nonlocal cpu_iters
        barrier.wait(timeout=5.0)
        local = 0
        while not stop_cpu.is_set():
            local += 1
        cpu_iters = local

    try:
        threads = [threading.Thread(target=_pg_worker, args=(s,)) for s in sessions]
        cpu_thread = threading.Thread(target=_cpu_worker)
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        cpu_thread.start()
        for t in threads:
            t.join(timeout=10.0)
        elapsed = time.perf_counter() - t0
        stop_cpu.set()
        cpu_thread.join(timeout=5.0)
    finally:
        for s in sessions:
            s.close()

    assert not errors, f"Worker errors: {errors}"
    # 4 concurrent 0.12s sleeps would take >= 0.48s if serialized on the GIL
    assert elapsed < sleep_secs * 2.5, (
        f"Expected concurrent PG I/O (< {sleep_secs * 2.5:.2f}s), took {elapsed:.3f}s"
    )
    assert cpu_iters > 1000, f"Python CPU thread was starved during PG I/O ({cpu_iters} iters)"


def test_postgres_unix_socket_connection_if_present():
    if not _pg_is_available():
        pytest.skip("PostgreSQL 18 not reachable")

    port = os.environ.get("PGPORT", "5432")
    sock_dir = None
    for candidate in ("/tmp", "/var/run/postgresql"):
        if os.path.exists(os.path.join(candidate, f".s.PGSQL.{port}")):
            sock_dir = candidate
            break
    if sock_dir is None:
        pytest.skip("No local PostgreSQL Unix socket found")

    alias = "pr12_pg_unix_sock"
    cfg = _pg_settings("stochelo.backends.postgresql")
    cfg["HOST"] = sock_dir
    _register_alias(alias, cfg)
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            cur.execute("SELECT 42")
            assert cur.fetchone() == (42,)
    finally:
        _unregister_alias(alias)
