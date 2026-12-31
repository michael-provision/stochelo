import asyncio
from contextlib import nullcontext
import datetime
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-query-plans-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connections, models
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    FilteredRelation,
    IntegerField,
    OrderBy,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.functions import Coalesce, RowNumber, Substr
import pytest

import stochelo


class W9Group(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="subgroups")
    name = models.CharField(max_length=64)
    tier = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9p29_group"
        ordering = ["name", "id"]


class W9Item(models.Model):
    group = models.ForeignKey(W9Group, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=128)
    summary = models.TextField(default="")
    priority = models.CharField(max_length=16, default="LOW")
    score = models.IntegerField(null=True, default=None)
    updated_by_user = models.BooleanField(default=False)
    updated_at = models.DateTimeField()
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9p29_item"
        ordering = ["created_at", "id"]


class W9Child(models.Model):
    item = models.ForeignKey(W9Item, on_delete=models.CASCADE, related_name="children")
    label = models.CharField(max_length=64, default="")
    weight = models.IntegerField(default=0)
    updated_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9p29_child"


class W9GrandChild(models.Model):
    child = models.ForeignKey(W9Child, on_delete=models.CASCADE, related_name="grandchildren")
    updated_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9p29_grandchild"


W9_MODELS = (W9Group, W9Item, W9Child, W9GrandChild)
W9_DROP_TABLES = (
    "stochelo_w9p29_grandchild",
    "stochelo_w9p29_child",
    "stochelo_w9p29_item",
    "stochelo_w9p29_group",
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


def _pg_reachable() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER") or None,
            password=os.environ.get("PGPASSWORD") or None,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _setup_schema_and_seed(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for table in W9_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}"' + (" CASCADE" if is_pg else ""))
    with conn.schema_editor() as se:
        for model in W9_MODELS:
            se.create_model(model)

    t0 = datetime.datetime(2026, 2, 1, 0, 0, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2026, 2, 2, 0, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 2, 3, 0, 0, tzinfo=datetime.timezone.utc)
    t3 = datetime.datetime(2026, 2, 4, 0, 0, tzinfo=datetime.timezone.utc)
    t4 = datetime.datetime(2026, 2, 5, 0, 0, tzinfo=datetime.timezone.utc)
    t5 = datetime.datetime(2026, 2, 6, 0, 0, tzinfo=datetime.timezone.utc)

    g_root = W9Group.objects.using(alias).create(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        root=None,
        name="Alpha",
        tier=1,
    )
    g_child = W9Group.objects.using(alias).create(
        id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        root=g_root,
        name="Beta",
        tier=2,
    )
    g_other = W9Group.objects.using(alias).create(
        id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        root=None,
        name="Gamma",
        tier=3,
    )

    i1 = W9Item.objects.using(alias).create(
        group=g_root,
        title="Item One",
        summary="First item has a long descriptive summary for substring slicing checks.",
        priority="HIGH",
        score=10,
        updated_by_user=True,
        updated_at=t4,
        created_at=t0,
    )
    i2 = W9Item.objects.using(alias).create(
        group=g_child,
        title="Item Two",
        summary="Second item medium priority with null score.",
        priority="MEDIUM",
        score=None,
        updated_by_user=False,
        updated_at=t1,
        created_at=t1,
    )
    i3 = W9Item.objects.using(alias).create(
        group=g_root,
        title="Item Three",
        summary="Third item high priority duplicate group and priority.",
        priority="HIGH",
        score=30,
        updated_by_user=False,
        updated_at=t2,
        created_at=t2,
    )
    i4 = W9Item.objects.using(alias).create(
        group=g_other,
        title="Item Four",
        summary="Fourth item low priority with children.",
        priority="LOW",
        score=5,
        updated_by_user=True,
        updated_at=t1,
        created_at=t3,
    )
    i5 = W9Item.objects.using(alias).create(
        group=g_child,
        title="Item Five",
        summary="Fifth item medium priority no children.",
        priority="MEDIUM",
        score=20,
        updated_by_user=False,
        updated_at=t3,
        created_at=t4,
    )
    i6 = W9Item.objects.using(alias).create(
        group=g_other,
        title="Item Six",
        summary="Sixth item low priority null score.",
        priority="LOW",
        score=None,
        updated_by_user=True,
        updated_at=t5,
        created_at=t5,
    )

    c1 = W9Child.objects.using(alias).create(item=i1, label="Alpha", weight=10, updated_at=t2)
    c2 = W9Child.objects.using(alias).create(item=i1, label="extra", weight=5, updated_at=t1)
    c3 = W9Child.objects.using(alias).create(item=i2, label="Beta", weight=15, updated_at=t3)
    c4 = W9Child.objects.using(alias).create(item=i3, label="Alpha", weight=35, updated_at=t4)
    c5 = W9Child.objects.using(alias).create(item=i4, label="Gamma", weight=2, updated_at=t3)

    W9GrandChild.objects.using(alias).create(child=c1, updated_at=t3)
    W9GrandChild.objects.using(alias).create(child=c2, updated_at=t0)
    W9GrandChild.objects.using(alias).create(child=c3, updated_at=t4)
    W9GrandChild.objects.using(alias).create(child=c4, updated_at=t5)
    W9GrandChild.objects.using(alias).create(child=c5, updated_at=t1)


def _teardown_tables(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for table in W9_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}"' + (" CASCADE" if is_pg else ""))


@pytest.fixture(scope="module")
def sqlite_db():
    _setup_schema_and_seed("default")
    yield "default"
    _teardown_tables("default")


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "w9p29_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _setup_schema_and_seed(alias)
    yield alias
    stochelo.close_direct_connections()
    _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    if not _pg_reachable():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "w9p29_pg_std"
    _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
    _setup_schema_and_seed(alias)
    yield alias
    _teardown_tables(alias)
    _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "w9p29_pg_unified"
    _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    yield (alias, pg_db)
    stochelo.close_direct_connections()
    _unregister_alias(alias)


def _assert_parity(
    alias: str,
    fn,
    *,
    stock_alias: str | None = None,
    use_direct_driver: bool = False,
):
    stochelo.uninstall()
    stock_res = fn(stock_alias or alias)

    stochelo.install()
    if use_direct_driver:
        stochelo.enable_direct_driver()
    else:
        stochelo.disable_direct_driver()
    stochelo.reset_telemetry()
    try:
        native_res = fn(alias)
        snap = stochelo.get_telemetry()
    finally:
        stochelo.disable_direct_driver()
        stochelo.uninstall()

    assert native_res == stock_res, f"Parity mismatch:\n  stock:  {stock_res!r}\n  native: {native_res!r}"
    assert snap.fallback_executions == 0, (
        f"Expected 0 fallbacks, got {snap.fallback_executions}: {snap.fallback_reasons}"
    )
    assert snap.native_executions >= 1
    return native_res


def _run_post_slice_annotate_suite(
    alias: str, *, use_direct_driver: bool, stock_alias: str | None = None
) -> None:
    native_cases = [
        lambda db: [
            (o.id, o.short)
            for o in W9Item.objects.using(db).all()[:4].annotate(short=Substr("summary", 1, 15))
        ],
        lambda db: [
            (o.id, o.short)
            for o in W9Item.objects.using(db).all()[1:5].annotate(short=Substr("summary", 1, 12))
        ],
        lambda db: list(
            W9Item.objects.using(db)
            .all()[:4]
            .values("id", "priority")
            .annotate(summary=Substr("summary", 1, 14))
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .all()[:5]
            .annotate(x=Coalesce("score", Value(0)) + Value(10))
            .values("id", "x")
            .annotate(
                gname=F("group__name"),
                excerpt=Substr("summary", 1, 10),
            )
        ),
        lambda db: [
            (o.id, o.flag)
            for o in W9Item.objects.using(db)
            .all()[:5]
            .annotate(
                flag=Q(score__gt=15)
                | Exists(W9Child.objects.using(db).filter(item_id=OuterRef("pk"), weight__gte=15))
            )
        ],
        lambda db: [
            (o.id, o.ver_id, o.tier_tag, o.latest_ts)
            for o in W9Item.objects.using(db)
            .all()[:4]
            .annotate(
                ver_id=Coalesce("group__root_id", "group_id"),
                tier_tag=Case(
                    When(priority="HIGH", then=Value(0)),
                    When(priority="MEDIUM", then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                ),
                latest_ts=Subquery(
                    W9Child.objects.using(db)
                    .filter(item_id=OuterRef("pk"))
                    .order_by("-updated_at")
                    .values("updated_at")[:1]
                ),
            )
        ],
        lambda db: [
            (o.id, o.title)
            for o in W9Item.objects.using(db).all()[:3].alias(gname=F("group__name"))
        ],
        lambda db: [
            (o.id, o.fr_name)
            for o in W9Item.objects.using(db)
            .all()[:4]
            .annotate(
                top_grp=FilteredRelation("group", condition=Q(group__tier__lte=2)),
                fr_name=F("top_grp__name"),
            )
        ],
        lambda db: [
            (o.id, o.c)
            for o in W9Item.objects.using(db).all()[:3].annotate(c=Count("children"))
        ],
        lambda db: [
            (o.id, o.rn)
            for o in W9Item.objects.using(db)
            .all()[:3]
            .annotate(rn=Window(RowNumber(), order_by=["id"]))
        ],
        lambda db: [
            (o.id, o.clabel)
            for o in W9Item.objects.using(db).all()[:4].annotate(clabel=F("children__label"))
        ],
    ]
    for fn in native_cases:
        _assert_parity(
            alias, fn, stock_alias=stock_alias, use_direct_driver=use_direct_driver
        )

    # Shadowing a model field without values() raises ValueError identically to stock Django.
    stochelo.install()
    try:
        with pytest.raises(ValueError, match="conflicts with a field"):
            W9Item.objects.using(alias).all()[:2].annotate(summary=Substr("summary", 1, 5))
    finally:
        stochelo.uninstall()


def _run_post_qualify_scalar_suite(
    alias: str, *, use_direct_driver: bool, stock_alias: str | None = None
) -> None:
    cases = [
        lambda db: list(
            W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=1)
            .order_by("created_at", "id")
            .values_list("group_id", Substr("summary", 1, 18))
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=2)
            .order_by("created_at", "id")
            .values("group_id", excerpt=Substr("summary", 1, 14))
        ),
        lambda db: [
            (o.id, o.excerpt, o.gname)
            for o in W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=1)
            .annotate(excerpt=Substr("summary", 1, 12), gname=F("group__name"))
            .order_by("created_at", "id")
        ],
        lambda db: list(
            W9Item.objects.using(db)
            .annotate(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=2)
            .annotate(excerpt=Substr("summary", 1, 10))
            .order_by(F("score").asc(nulls_last=True), "id")
            .values_list("id", "rank", "excerpt")[:4]
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=1)
            .order_by("created_at", "id")
            .values_list(Substr("summary", 1, 9), flat=True)
        ),
        lambda db: [
            (row.group_id, row.substr1)
            for row in W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=1)
            .order_by("created_at", "id")
            .values_list("group_id", Substr("summary", 1, 9), named=True)
        ],
        lambda db: list(
            W9Item.objects.using(db)
            .alias(
                rank=Window(
                    RowNumber(),
                    partition_by=F("group_id"),
                    order_by=["created_at", "id"],
                )
            )
            .filter(rank__lte=2)
            .order_by("created_at", "id")
            .values_list("group_id", Substr("summary", 1, 16))
            .iterator(chunk_size=2)
        ),
        lambda db: W9Item.objects.using(db)
        .alias(
            rank=Window(
                RowNumber(),
                partition_by=F("group_id"),
                order_by=["created_at", "id"],
            )
        )
        .filter(rank__lte=1)
        .annotate(excerpt=Substr("summary", 1, 12))
        .count(),
        lambda db: W9Item.objects.using(db)
        .alias(
            rank=Window(
                RowNumber(),
                partition_by=F("group_id"),
                order_by=["created_at", "id"],
            )
        )
        .filter(rank__lte=1)
        .annotate(excerpt=Substr("summary", 1, 12))
        .exists(),
    ]
    for fn in cases:
        _assert_parity(alias, fn, stock_alias=stock_alias, use_direct_driver=use_direct_driver)


def _run_outerref_prior_ann_and_case_exists_suite(
    alias: str, *, use_direct_driver: bool, stock_alias: str | None = None
) -> None:
    def _stale_qs(db: str):
        sub_ts = Subquery(
            W9Child.objects.using(db)
            .filter(item_id=OuterRef("pk"))
            .order_by("-updated_at")
            .values("updated_at")[:1]
        )
        changed = W9Child.objects.using(db).filter(
            item_id=OuterRef("pk"),
            updated_at__gt=OuterRef("ann_ts"),
        )
        return (
            W9Item.objects.using(db)
            .annotate(ann_ts=sub_ts)
            .annotate(
                is_stale=Case(
                    When(updated_by_user=True, updated_at__gt=F("ann_ts"), then=Value(True)),
                    default=Exists(changed),
                )
            )
        )

    def _stale_with_earlier_ts_qs(db: str):
        # Use oldest child timestamp as ann_ts so i1 has a newer child with updated_at > ann_ts
        sub_ts = Subquery(
            W9Child.objects.using(db)
            .filter(item_id=OuterRef("pk"))
            .order_by("updated_at")
            .values("updated_at")[:1]
        )
        changed = W9Child.objects.using(db).filter(
            item_id=OuterRef("pk"),
            updated_at__gt=OuterRef("ann_ts"),
        )
        return (
            W9Item.objects.using(db)
            .annotate(ann_ts=sub_ts)
            .annotate(
                is_stale=Case(
                    When(updated_by_user=True, updated_at__gt=F("ann_ts"), then=Value(True)),
                    default=Exists(changed),
                )
            )
        )

    cases = [
        lambda db: [
            (o.id, o.ann_ts, o.is_stale)
            for o in _stale_qs(db).filter(Q(is_stale=True) | Q(score__gt=25)).order_by("id")
        ],
        lambda db: [
            (o.id, o.ann_ts, o.is_stale)
            for o in _stale_with_earlier_ts_qs(db).order_by("id")
        ],
        lambda db: [
            (o.id, o.is_stale)
            for o in _stale_with_earlier_ts_qs(db).filter(is_stale=True).order_by("id")
        ],
        lambda db: [
            (o.id, o.is_stale)
            for o in _stale_with_earlier_ts_qs(db).filter(is_stale=False).order_by("id")
        ],
        lambda db: [
            (o.id, o.is_stale)
            for o in _stale_with_earlier_ts_qs(db).exclude(is_stale=True).order_by("id")
        ],
        lambda db: list(
            _stale_with_earlier_ts_qs(db)
            .filter(Q(is_stale=True) | Q(priority="LOW"))
            .order_by("id")
            .values("id", "ann_ts", "is_stale")
        ),
        lambda db: _stale_with_earlier_ts_qs(db).filter(is_stale=True).count(),
        lambda db: _stale_with_earlier_ts_qs(db).filter(is_stale=True).exists(),
        # then=Exists(...) inside Case + OuterRef to arithmetic/Coalesce/joined scalar annotation.
        lambda db: [
            (o.id, o.matched)
            for o in W9Item.objects.using(db)
            .annotate(eff_score=Coalesce("score", Value(0)) + Value(5), grp_name=F("group__name"))
            .annotate(
                matched=Case(
                    When(
                        priority="HIGH",
                        then=Exists(
                            W9Child.objects.using(db).filter(
                                item_id=OuterRef("pk"),
                                weight__gte=OuterRef("eff_score"),
                                label=OuterRef("grp_name"),
                            )
                        ),
                    ),
                    default=Value(False),
                )
            )
            .order_by("id")
        ],
        # Two-level nested OuterRef(OuterRef("ann_ts")) inside Exists(Child.filter(Exists(GrandChild)))
        lambda db: [
            (o.id, o.has_newer_gc)
            for o in W9Item.objects.using(db)
            .annotate(
                ann_ts=Subquery(
                    W9Child.objects.using(db)
                    .filter(item_id=OuterRef("pk"))
                    .order_by("-updated_at")
                    .values("updated_at")[:1]
                )
            )
            .annotate(
                has_newer_gc=Exists(
                    W9Child.objects.using(db)
                    .filter(item_id=OuterRef("pk"))
                    .filter(
                        Exists(
                            W9GrandChild.objects.using(db).filter(
                                child_id=OuterRef("pk"),
                                updated_at__gt=OuterRef(OuterRef("ann_ts")),
                            )
                        )
                    )
                )
            )
            .order_by("id")
        ],
        # UUID Coalesce across annotate, values, order_by, and iterator.
        lambda db: list(
            W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by("version_id", "id")
            .values("id", "version_id")
        ),
        lambda db: [
            (o.id, o.version_id)
            for o in W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by("version_id", "id")
            .iterator(chunk_size=2)
        ],
    ]
    for fn in cases:
        _assert_parity(alias, fn, stock_alias=stock_alias, use_direct_driver=use_direct_driver)


def _run_distinct_unselected_order_and_annotations_suite(
    alias: str, *, use_direct_driver: bool, stock_alias: str | None = None
) -> None:
    prio_case = Case(
        When(priority="HIGH", then=Value(0)),
        When(priority="MEDIUM", then=Value(1)),
        default=Value(2),
        output_field=IntegerField(),
    )
    cases = [
        # Unselected explicit order_by column with values / values_list / flat / named.
        lambda db: list(
            W9Item.objects.using(db)
            .values("group_id", "priority")
            .order_by(Coalesce("score", Value(-1)), "id")
            .distinct()
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .values("group_id", "priority")
            .order_by("created_at")
            .distinct()
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .values_list("group_id", "priority")
            .order_by("created_at")
            .distinct()
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .values_list("priority", flat=True)
            .order_by("created_at")
            .distinct()
        ),
        lambda db: [
            (row.group_id, row.priority)
            for row in W9Item.objects.using(db)
            .values_list("group_id", "priority", named=True)
            .order_by("created_at")
            .distinct()
        ],
        # Unselected Meta.ordering on values().distinct() and sliced values().distinct()[:N].
        lambda db: list(W9Item.objects.using(db).values("group_id", "priority").distinct()),
        lambda db: list(W9Item.objects.using(db).values("group_id", "priority").distinct()[:3]),
        lambda db: list(W9Item.objects.using(db).values("group_id", "priority").distinct()[1:4]),
        # Selected annotations + distinct() on ModelIterable and ValuesIterable.
        lambda db: [
            (o.id, o.s2)
            for o in W9Item.objects.using(db)
            .annotate(s2=Coalesce("score", Value(0)) + Value(1))
            .distinct()
        ],
        lambda db: [
            (o.id, o.s2)
            for o in W9Item.objects.using(db)
            .annotate(s2=Coalesce("score", Value(0)) + Value(1))
            .order_by(prio_case, "id")
            .distinct()
        ],
        lambda db: list(
            W9Item.objects.using(db)
            .values("priority")
            .order_by(prio_case, "created_at")
            .distinct()
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .values("group_id")
            .annotate(s2=Coalesce("score", Value(0)) + Value(1))
            .distinct()
        ),
        # Deferred fields + distinct() with unselected Meta.ordering column.
        lambda db: [
            (o.id, o.priority, sorted(o.get_deferred_fields()))
            for o in W9Item.objects.using(db).only("priority").distinct()
        ],
        # distinct().count() unsliced + sliced + joined duplicate column names + annotations.
        lambda db: W9Item.objects.using(db)
        .values("group_id", "priority")
        .order_by("created_at")
        .distinct()[:3]
        .count(),
        lambda db: W9Item.objects.using(db)
        .values("priority")
        .order_by(prio_case, "created_at")
        .distinct()[1:4]
        .count(),
        lambda db: W9Item.objects.using(db)
        .values("id", "group__id")
        .distinct()
        .count(),
        lambda db: W9Item.objects.using(db)
        .annotate(s2=Coalesce("score", Value(0)) + Value(1))
        .distinct()
        .count(),
        lambda db: W9Item.objects.using(db)
        .annotate(s2=Coalesce("score", Value(0)) + Value(1))
        .order_by(prio_case, "id")
        .distinct()[:3]
        .count(),
        # distinct().exists() unsliced + sliced (testing distinct row boundary offsets!).
        lambda db: W9Item.objects.using(db).values("group_id", "priority").distinct().exists(),
        lambda db: W9Item.objects.using(db)
        .values("group_id", "priority")
        .order_by("created_at")
        .distinct()[:2]
        .exists(),
        lambda db: W9Item.objects.using(db)
        .annotate(s2=Coalesce("score", Value(0)) + Value(1))
        .distinct()[5:8]
        .exists(),
        lambda db: W9Item.objects.using(db)
        .annotate(s2=Coalesce("score", Value(0)) + Value(1))
        .distinct()[6:8]
        .exists(),
        # distinct() + iterator(chunk_size=...) across all iterable types.
        lambda db: list(
            W9Item.objects.using(db)
            .values("group_id", "priority")
            .order_by("created_at")
            .distinct()
            .iterator(chunk_size=2)
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .values_list("group_id", "priority")
            .order_by(prio_case, "created_at")
            .distinct()
            .iterator(chunk_size=2)
        ),
        lambda db: [
            (o.id, o.s2)
            for o in W9Item.objects.using(db)
            .annotate(s2=Coalesce("score", Value(0)) + Value(1))
            .order_by(prio_case, "id")
            .distinct()
            .iterator(chunk_size=2)
        ],
        # in_bulk() on distinct() with unselected joined ordering.
        lambda db: {
            k: v.title
            for k, v in W9Item.objects.using(db)
            .order_by("group__name", "id")
            .distinct()
            .in_bulk()
            .items()
        },
    ]
    for fn in cases:
        _assert_parity(alias, fn, stock_alias=stock_alias, use_direct_driver=use_direct_driver)

    def pages(db):
        return (
            W9Item.objects.using(db).values("group_id", "priority")
            .order_by("created_at").distinct()
        )

    def defaults(db):
        return W9Item.objects.using(db).values("group_id", "priority").distinct()

    selected = list(pages(stock_alias or alias))
    default_size = defaults(stock_alias or alias).count()
    with stochelo.patch_django(), stochelo.direct_driver() if use_direct_driver else nullcontext():
        stochelo.reset_telemetry()
        assert defaults(alias).count() == default_size
        assert pages(alias).count() == len(selected)
        for offset in (3, 4, len(selected)):
            assert pages(alias)[offset:6].exists() is bool(selected[offset:6])
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 4


def _run_case_order_by_nulls_and_iterator_suite(
    alias: str, *, use_direct_driver: bool, stock_alias: str | None = None
) -> None:
    prio_case = Case(
        When(priority="HIGH", then=Value(0)),
        When(priority="MEDIUM", then=Value(1)),
        default=Value(2),
        output_field=IntegerField(),
    )
    nullable_case = Case(
        When(priority="HIGH", then=Value(0)),
        When(priority="MEDIUM", then=Value(1)),
        default=Value(None),
        output_field=IntegerField(),
    )
    cases = [
        # Exact pattern: Coalesce UUID + Case order_by via list() and iterator(chunk_size=...).
        lambda db: [
            (o.id, o.priority, o.version_id)
            for o in W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by(prio_case, "created_at", "id")
        ],
        lambda db: [
            (o.id, o.priority, o.version_id)
            for o in W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by(prio_case, "created_at", "id")
            .iterator(chunk_size=2)
        ],
        lambda db: [
            (o.id, o.priority, o.version_id)
            for o in W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by(prio_case, "created_at", "id")
            .iterator(chunk_size=100)
        ],
        lambda db: [
            (o.id, o.priority, o.version_id)
            for o in W9Item.objects.using(db)
            .annotate(version_id=Coalesce("group__root_id", "group_id"))
            .order_by(prio_case, "created_at", "id")
            .reverse()
        ],
        # Sliced exists() and count() with expression order_by.
        lambda db: W9Item.objects.using(db)
        .annotate(version_id=Coalesce("group__root_id", "group_id"))
        .order_by(prio_case, "created_at", "id")[:3]
        .exists(),
        lambda db: W9Item.objects.using(db)
        .annotate(version_id=Coalesce("group__root_id", "group_id"))
        .order_by(prio_case, "created_at", "id")[10:15]
        .exists(),
        lambda db: W9Item.objects.using(db)
        .annotate(version_id=Coalesce("group__root_id", "group_id"))
        .order_by(prio_case, "created_at", "id")[:4]
        .count(),
        # nulls_first / nulls_last on F(), Case(), Coalesce(), OrderBy() + reverse() + iterator().
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").asc(nulls_first=True), "id")
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").asc(nulls_first=True), "id")
            .reverse()
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").asc(nulls_last=True), "id")
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").desc(nulls_first=True), "id")
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").desc(nulls_last=True), "id")
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(F("score").desc(nulls_last=True), "id")
            .reverse()
            .values_list("id", "score")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(nullable_case.asc(nulls_first=True), "id")
            .values_list("id", "priority")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(nullable_case.desc(nulls_last=True), "id")
            .values_list("id", "priority")
            .iterator(chunk_size=2)
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(OrderBy(nullable_case, descending=False, nulls_last=True), "id")
            .reverse()
            .values_list("id", "priority")
        ),
        lambda db: list(
            W9Item.objects.using(db)
            .order_by(Coalesce("score", Value(None)).asc(nulls_last=True), "id")
            .values_list("id", "score")
            .iterator(chunk_size=3)
        ),
    ]
    for fn in cases:
        _assert_parity(alias, fn, stock_alias=stock_alias, use_direct_driver=use_direct_driver)


@pytest.mark.parametrize("shape", ["aggregate", "window", "related", "grouped", "alias"])
def test_async_post_slice_annotations(pg_unified_db, shape):
    native, stock = pg_unified_db

    def project(alias):
        rows = W9Item.objects.using(alias)
        if shape == "related":
            page = rows.order_by("id", "children__id")[1:5]
            return page.annotate(x=F("children__label")).values_list("id", "x")
        if shape == "grouped":
            return rows.order_by("priority")[1:3].values("priority").annotate(x=Count("children"))
        page = rows.order_by("id")[1:5]
        if shape == "window":
            page = page.annotate(x=Window(RowNumber(), order_by=["id"]))
        elif shape == "alias":
            page = page.alias(n=Count("children")).annotate(x=F("n") + 1)
        else:
            page = page.annotate(x=Count("children"))
        return page.values_list("id", "x")

    expected = list(project(stock))
    assert expected
    if shape == "window":
        assert expected[0][1] == 2

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert await project(alias).acount() == len(expected)
            assert await project(alias).afirst() == expected[0]
            assert [r async for r in project(alias).aiterator(chunk_size=2)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        for alias in (stock, native):
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("shape", ["group", "double", "explicit", "related", "partial"])
def test_async_reverse_grouping(pg_unified_db, shape):
    native, stock = pg_unified_db

    def project(alias):
        rows = W9Item.objects.using(alias)
        if shape == "partial":
            return rows.values("priority").annotate(n=Count("id")).reverse()
        if shape == "related":
            return rows.annotate(n=Count("children")).reverse().values("id", "n")
        grouped = rows.values("id").annotate(n=Count("children")).reverse()
        if shape == "double":
            return grouped.reverse()
        if shape == "explicit":
            return grouped.order_by("id")
        return grouped

    expected = list(project(stock).order_by("id"))
    project_count = project(stock).count()
    if shape != "partial":
        first = project(stock).first()
        last = project(stock).last()

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = project(alias)
            assert await rows.acount() == project_count
            assert [obj async for obj in rows.order_by("id")] == expected
            if shape == "partial":
                with pytest.raises(TypeError, match="unordered queryset"):
                    await rows.afirst()
            else:
                assert await rows.afirst() == first
                assert await rows.alast() == last

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        for alias in (stock, native):
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("project_first", [False, True])
def test_sqlite_reverse_grouped_count(sqlite_db, project_first):
    def rows():
        grouped = W9Item.objects.using(sqlite_db).values("priority").annotate(n=Count("id"))
        if project_first:
            return grouped.values("n").reverse()
        return grouped.reverse().values("n")

    expected = len(list(rows()))
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert rows().count() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_w9p29_post_slice_annotate_sqlite(sqlite_db):
    _run_post_slice_annotate_suite(sqlite_db, use_direct_driver=False)


def test_w9p29_post_slice_annotate_sqlite_unified(sqlite_unified_db):
    _run_post_slice_annotate_suite(sqlite_unified_db, use_direct_driver=True)


def test_w9p29_post_slice_annotate_postgres(pg_db):
    _run_post_slice_annotate_suite(pg_db, use_direct_driver=False)


def test_w9p29_post_slice_annotate_postgres_unified(pg_unified_db):
    alias, stock_alias = pg_unified_db
    _run_post_slice_annotate_suite(alias, stock_alias=stock_alias, use_direct_driver=True)


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
def test_exact_get_reuses_the_projection_without_caching_results(request, fixture, monkeypatch):
    import stochelo.patch as patch

    db = request.getfixturevalue(fixture)
    alias = db[0] if isinstance(db, tuple) else db
    with stochelo.patch_django(), stochelo.direct_driver():
        items = W9Item.objects.using(alias).order_by("-score", "id")
        flat = items.values_list("title", flat=True)
        named = items.values_list("title", "priority", named=True)
        values = items.values("score")
        original = patch._clone_native_queryset
        cloned = []

        def observe(qs, *args, **kwargs):
            cloned.append(qs.model)
            return original(qs, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(patch, "_clone_native_queryset", observe)
            stochelo.reset_telemetry()
            assert flat.get(score=10) == "Item One"
            assert named.get(score=30).priority == "HIGH"
            assert values.get(title="Item One") == {"score": 10}
            with pytest.raises(W9Item.DoesNotExist):
                flat.get(score=-1)
            with pytest.raises(W9Item.MultipleObjectsReturned):
                flat.get(priority="HIGH")
            assert not cloned
            assert stochelo.get_telemetry().native_executions == 5
        assert flat._result_cache is None
        assert flat.get(score=30) == "Item Three"
        assert len(list(flat)) == 6


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
def test_all_fields_after_filtering_or_projecting(request, fixture):
    db = request.getfixturevalue(fixture)
    alias = db[0] if isinstance(db, tuple) else db

    def branches(alias):
        items = W9Item.objects.using(alias).filter(group__tier__gte=1).order_by("id")
        partial = items.values_list("title", "id")
        return (
            list(items.values_list()),
            list(items.values()),
            list(items.only("title").values_list()),
            list(items.defer("summary").values()),
            list(partial.values_list()),
            list(partial.values()),
            list(partial),
        )

    _assert_parity(alias, branches, use_direct_driver=True)


@pytest.mark.parametrize("db", ["sqlite_unified_db", "pg_unified_db"])
def test_projected_get_clears_only_ordering_joins(request, db):
    target = request.getfixturevalue(db)
    alias, stock = target if isinstance(target, tuple) else (target, target)

    def fetch(using):
        items = W9Item.objects.using(using).order_by("children__weight", "id")
        pk = items.order_by().values_list("pk", flat=True).get(title="Item One")
        titles = items.values_list("title", flat=True)
        title = titles.get(pk=pk)
        row = items.values("title", "priority").get(pk=pk)
        with pytest.raises(W9Item.MultipleObjectsReturned):
            items.values_list("children__label", flat=True).get(pk=pk)
        with pytest.raises(W9Item.MultipleObjectsReturned):
            titles.filter(children__weight__gt=0).get(pk=pk)
        return title, row, list(titles)

    title, row, ordered = _assert_parity(alias, fetch, stock_alias=stock, use_direct_driver=True)
    assert title == "Item One"
    assert row == {"title": "Item One", "priority": "HIGH"}
    assert ordered.count(title) == 2


@pytest.mark.parametrize("db", ["sqlite_unified_db", "pg_unified_db"])
def test_join_changes_stay_local_to_the_query_branch(request, db):
    target = request.getfixturevalue(db)
    alias, stock = target if isinstance(target, tuple) else (target, target)

    def branches(using):
        items = W9Item.objects.using(using).filter(group__tier__gte=1).order_by("id")
        sibling = items.values_list("title", "group__name")
        ancestor = items.filter(group__root__name="Alpha")
        related = items.values_list("title", "group__root__name")
        return (
            list(ancestor.values_list("title", flat=True)),
            list(related),
            list(sibling),
            list(items.values_list("title", flat=True)),
        )

    children, related, sibling, original = _assert_parity(
        alias, branches, stock_alias=stock, use_direct_driver=True
    )
    assert children == ["Item Two", "Item Five"]
    assert len(related) == len(sibling) == len(original) == 6


def test_filtering_a_clone_preserves_the_original_predicates(sqlite_db, sqlite_unified_db):
    def branches(alias):
        items = W9Item.objects.using(alias).filter(group__tier__gte=1).order_by("id")
        groups = (
            items.values("group_id")
            .annotate(total=Count("id"))
            .filter(total__gte=1)
            .order_by("group_id")
        )
        ranked = items.annotate(rank=Window(RowNumber(), order_by=["id"])).filter(rank__lte=3)
        return (
            list(items.filter(group__tier=1).values_list("id", flat=True)),
            list(groups.filter(total__gte=2)),
            list(ranked.filter(rank__gt=1).values_list("id", "rank")),
            list(items.values_list("id", flat=True)),
            list(groups),
            list(ranked.values_list("id", "rank")),
        )

    _assert_parity(sqlite_unified_db, branches, stock_alias=sqlite_db, use_direct_driver=True)


def test_w9p29_post_qualify_scalar_sqlite(sqlite_db):
    _run_post_qualify_scalar_suite(sqlite_db, use_direct_driver=False)


def test_w9p29_post_qualify_scalar_sqlite_unified(sqlite_unified_db):
    _run_post_qualify_scalar_suite(sqlite_unified_db, use_direct_driver=True)


def test_w9p29_post_qualify_scalar_postgres(pg_db):
    _run_post_qualify_scalar_suite(pg_db, use_direct_driver=False)


def test_w9p29_post_qualify_scalar_postgres_unified(pg_unified_db):
    alias, stock_alias = pg_unified_db
    _run_post_qualify_scalar_suite(alias, stock_alias=stock_alias, use_direct_driver=True)


def test_w9p29_outerref_prior_ann_and_case_exists_sqlite(sqlite_db):
    _run_outerref_prior_ann_and_case_exists_suite(sqlite_db, use_direct_driver=False)


def test_w9p29_outerref_prior_ann_and_case_exists_sqlite_unified(sqlite_unified_db):
    _run_outerref_prior_ann_and_case_exists_suite(sqlite_unified_db, use_direct_driver=True)


def test_w9p29_outerref_prior_ann_and_case_exists_postgres(pg_db):
    _run_outerref_prior_ann_and_case_exists_suite(pg_db, use_direct_driver=False)


def test_w9p29_outerref_prior_ann_and_case_exists_postgres_unified(pg_unified_db):
    alias, stock_alias = pg_unified_db
    _run_outerref_prior_ann_and_case_exists_suite(
        alias, stock_alias=stock_alias, use_direct_driver=True
    )


def test_w9p29_distinct_unselected_order_and_annotations_sqlite(sqlite_db):
    _run_distinct_unselected_order_and_annotations_suite(sqlite_db, use_direct_driver=False)


def test_w9p29_distinct_unselected_order_and_annotations_sqlite_unified(sqlite_unified_db):
    _run_distinct_unselected_order_and_annotations_suite(sqlite_unified_db, use_direct_driver=True)


def test_w9p29_distinct_unselected_order_and_annotations_postgres(pg_db):
    _run_distinct_unselected_order_and_annotations_suite(pg_db, use_direct_driver=False)


def test_w9p29_distinct_unselected_order_and_annotations_postgres_unified(pg_unified_db):
    alias, stock_alias = pg_unified_db
    _run_distinct_unselected_order_and_annotations_suite(
        alias, stock_alias=stock_alias, use_direct_driver=True
    )


def test_w9p29_case_order_by_nulls_and_iterator_sqlite(sqlite_db):
    _run_case_order_by_nulls_and_iterator_suite(sqlite_db, use_direct_driver=False)


def test_w9p29_case_order_by_nulls_and_iterator_sqlite_unified(sqlite_unified_db):
    _run_case_order_by_nulls_and_iterator_suite(sqlite_unified_db, use_direct_driver=True)


def test_w9p29_case_order_by_nulls_and_iterator_postgres(pg_db):
    _run_case_order_by_nulls_and_iterator_suite(pg_db, use_direct_driver=False)


def test_w9p29_case_order_by_nulls_and_iterator_postgres_unified(pg_unified_db):
    alias, stock_alias = pg_unified_db
    _run_case_order_by_nulls_and_iterator_suite(
        alias, stock_alias=stock_alias, use_direct_driver=True
    )
