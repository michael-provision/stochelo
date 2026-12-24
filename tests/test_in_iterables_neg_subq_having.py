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
        USE_TZ=True,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.db import connections, models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value, Window
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, Lag, Rank, RowNumber
import pytest

import stochelo


class FallbackRawSQL(RawSQL):
    """Keep the generator replay cases on Django's fallback path now that RawSQL is native."""


class IshProject(models.Model):
    name = models.CharField(max_length=64)
    code = models.IntegerField(null=True)
    created_at = models.DateTimeField()
    meta = models.JSONField(default=dict)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ish_project"
        ordering = ["id"]


class IshTag(models.Model):
    label = models.CharField(max_length=64)
    status = models.CharField(max_length=32, null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ish_tag"
        ordering = ["id"]


class IshTask(models.Model):
    project = models.ForeignKey(
        IshProject, null=True, on_delete=models.CASCADE, related_name="tasks"
    )
    title = models.CharField(max_length=64)
    page = models.IntegerField(default=1)
    weight = models.IntegerField(null=True)
    nonnull_code = models.IntegerField(default=0)
    opt_code = models.IntegerField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    deleted_at = models.DateTimeField(null=True)
    meta = models.JSONField(default=dict)
    tags = models.ManyToManyField(IshTag, related_name="tasks")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_ish_task"
        ordering = ["id"]


ISH_MODELS = (IshProject, IshTag, IshTask)
ISH_DROP_TABLES = (
    "stochelo_ish_task_tags",
    "stochelo_ish_task",
    "stochelo_ish_tag",
    "stochelo_ish_project",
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


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in ISH_MODELS:
            ed.create_model(mdl)


def _seed_ish_data(alias: str) -> dict[str, list[int]]:
    utc = datetime.timezone.utc
    ts_deleted = datetime.datetime(2025, 1, 15, 12, 0, tzinfo=utc)

    p1 = IshProject.objects.using(alias).create(
        name="alpha",
        code=10,
        created_at=datetime.datetime(2023, 5, 1, 8, 0, tzinfo=utc),
        meta={"tier": 1, "group": "a"},
    )
    p2 = IshProject.objects.using(alias).create(
        name="beta",
        code=20,
        created_at=datetime.datetime(2024, 6, 1, 8, 0, tzinfo=utc),
        meta={"tier": 2, "group": "b"},
    )
    p3 = IshProject.objects.using(alias).create(
        name="gamma",
        code=30,
        created_at=datetime.datetime(2025, 7, 1, 8, 0, tzinfo=utc),
        meta={"tier": 3, "group": "c"},
    )
    p4 = IshProject.objects.using(alias).create(
        name="delta",
        code=None,
        created_at=datetime.datetime(2025, 8, 1, 8, 0, tzinfo=utc),
        meta={"tier": 4, "group": "d"},
    )
    p5 = IshProject.objects.using(alias).create(
        name="epsilon",
        code=50,
        created_at=datetime.datetime(2026, 1, 1, 8, 0, tzinfo=utc),
        meta={"tier": 5, "group": "e"},
    )

    t_active1 = IshTag.objects.using(alias).create(label="a1", status="active", deleted_at=None)
    t_active2 = IshTag.objects.using(alias).create(label="a2", status="active", deleted_at=None)
    t_removed1 = IshTag.objects.using(alias).create(label="r1", status="removed", deleted_at=None)
    t_removed2 = IshTag.objects.using(alias).create(label="r2", status="removed", deleted_at=None)
    t_null_status = IshTag.objects.using(alias).create(label="n1", status=None, deleted_at=None)
    t_deleted_active = IshTag.objects.using(alias).create(
        label="da1", status="active", deleted_at=ts_deleted
    )
    t_deleted_removed = IshTag.objects.using(alias).create(
        label="dr1", status="removed", deleted_at=ts_deleted
    )

    # Task 1 (p1): 2 live active tags -> raw_total=2, raw_kept=2 -> KEPT
    k1 = IshTask.objects.using(alias).create(
        project=p1,
        title="k1_all_active",
        page=1,
        weight=100,
        nonnull_code=10,
        opt_code=10,
        amount=Decimal("25.00"),
        deleted_at=None,
        meta={"rank": 1, "k": 1},
    )
    k1.tags.add(t_active1, t_active2)

    # Task 2 (p1): 2 live removed tags -> raw_total=2, raw_kept=0 -> EXCLUDED by HAVING
    k2 = IshTask.objects.using(alias).create(
        project=p1,
        title="k2_all_removed",
        page=2,
        weight=80,
        nonnull_code=20,
        opt_code=None,
        amount=Decimal("15.00"),
        deleted_at=None,
        meta={"rank": 2, "k": 1},
    )
    k2.tags.add(t_removed1, t_removed2)

    # Task 3 (p1): 1 live removed + 1 live status=None -> raw_total=2, raw_kept=1 -> KEPT
    k3 = IshTask.objects.using(alias).create(
        project=p1,
        title="k3_removed_and_null_status",
        page=3,
        weight=None,
        nonnull_code=10,
        opt_code=10,
        amount=None,
        deleted_at=None,
        meta={"rank": 3, "k": 2},
    )
    k3.tags.add(t_removed1, t_null_status)

    # Task 4 (p2): 0 tags -> raw_total=0, raw_kept=0 -> KEPT
    k4 = IshTask.objects.using(alias).create(
        project=p2,
        title="k4_no_tags",
        page=1,
        weight=50,
        nonnull_code=20,
        opt_code=None,
        amount=None,
        deleted_at=None,
        meta={"rank": 4, "k": 1},
    )

    # Task 5 (p2): only soft-deleted tags -> raw_total=0, raw_kept=0 -> KEPT
    k5 = IshTask.objects.using(alias).create(
        project=p2,
        title="k5_only_deleted_tags",
        page=2,
        weight=50,
        nonnull_code=20,
        opt_code=None,
        amount=None,
        deleted_at=None,
        meta={"rank": 5, "k": 2},
    )
    k5.tags.add(t_deleted_active, t_deleted_removed)

    # Task 6 (p3): soft-deleted task -> excluded by WHERE deleted_at IS NULL
    k6 = IshTask.objects.using(alias).create(
        project=p3,
        title="k6_deleted_task",
        page=1,
        weight=200,
        nonnull_code=30,
        opt_code=30,
        amount=Decimal("40.00"),
        deleted_at=ts_deleted,
        meta={"rank": 6, "k": 1},
    )
    k6.tags.add(t_active1)

    # Task 7 (orphan, project=None): live active + deleted removed -> raw_total=1, raw_kept=1 -> KEPT
    k7 = IshTask.objects.using(alias).create(
        project=None,
        title="k7_orphan_active",
        page=1,
        weight=30,
        nonnull_code=99,
        opt_code=None,
        amount=Decimal("5.50"),
        deleted_at=None,
        meta={"rank": 7, "k": 1},
    )
    k7.tags.add(t_active1, t_deleted_removed)

    # Task 8 (p3): live active + live removed -> raw_total=2, raw_kept=1 -> KEPT
    k8 = IshTask.objects.using(alias).create(
        project=p3,
        title="k8_mixed_live",
        page=2,
        weight=10,
        nonnull_code=30,
        opt_code=20,
        amount=Decimal("12.50"),
        deleted_at=None,
        meta={"rank": 8, "k": 2},
    )
    k8.tags.add(t_active2, t_removed2)

    return {
        "projects": [p1.id, p2.id, p3.id, p4.id, p5.id],
        "tags": [
            t_active1.id,
            t_active2.id,
            t_removed1.id,
            t_removed2.id,
            t_null_status.id,
            t_deleted_active.id,
            t_deleted_removed.id,
        ],
        "tasks": [k1.id, k2.id, k3.id, k4.id, k5.id, k6.id, k7.id, k8.id],
    }


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    ids = _seed_ish_data(alias)
    yield alias, ids


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "ish_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    ids = _seed_ish_data(alias)
    try:
        yield alias, ids
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "ish_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in ISH_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        ids = _seed_ish_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias, ids
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in ISH_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    _, ids = pg_db
    alias = "ish_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unified unavailable: {exc}")
    try:
        yield alias, ids
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


class _CountingOneShotIterable:
    def __init__(self, items):
        self._items = list(items)
        self._idx = 0
        self.iter_calls = 0

    def __iter__(self):
        self.iter_calls += 1
        return self

    def __next__(self):
        if self._idx >= len(self._items):
            raise StopIteration
        val = self._items[self._idx]
        self._idx += 1
        return val


def _run_part1_native_suite(alias: str, ids: dict[str, list[int]]) -> dict[str, object]:
    p_ids = ids["projects"]
    t_ids = ids["tags"]
    k_ids = ids["tasks"]

    custom_iter = _CountingOneShotIterable([p_ids[0], p_ids[2]])
    d_map = {p_ids[1]: "b", p_ids[3]: "d"}

    out = {
        "gen_filter": list(
            IshProject.objects.using(alias)
            .filter(id__in=(x for x in [p_ids[0], p_ids[2], p_ids[4]]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "gen_exclude": list(
            IshProject.objects.using(alias)
            .exclude(code__in=(x for x in [10, 30]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "gen_empty": list(
            IshProject.objects.using(alias)
            .filter(id__in=(x for x in []))
            .values_list("name", flat=True)
        ),
        "gen_empty_exclude": list(
            IshProject.objects.using(alias)
            .exclude(code__in=(x for x in []))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "gen_with_none": list(
            IshProject.objects.using(alias)
            .filter(code__in=(x for x in [None, 10, None, 30]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "gen_only_none": list(
            IshProject.objects.using(alias)
            .filter(code__in=(x for x in [None, None]))
            .values_list("name", flat=True)
        ),
        "gen_q_or_not": list(
            IshProject.objects.using(alias)
            .filter(
                Q(id__in=(x for x in [p_ids[0]]))
                | ~Q(code__in=(x for x in [10, 20, 30]))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "range_filter": list(
            IshProject.objects.using(alias)
            .filter(code__in=range(10, 35, 10))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "map_filter": list(
            IshProject.objects.using(alias)
            .filter(code__in=map(lambda x: x * 10, [1, 5]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "filter_iter": list(
            IshProject.objects.using(alias)
            .filter(code__in=filter(lambda x: x >= 20, [10, 20, 50]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "custom_iter": list(
            IshProject.objects.using(alias)
            .filter(id__in=custom_iter)
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "dict_views": (
            list(
                IshProject.objects.using(alias)
                .filter(id__in=d_map)
                .order_by("id")
                .values_list("name", flat=True)
            ),
            list(
                IshProject.objects.using(alias)
                .filter(id__in=d_map.keys())
                .order_by("id")
                .values_list("name", flat=True)
            ),
            list(
                IshProject.objects.using(alias)
                .filter(code__in={"x": 10, "y": 50}.values())
                .order_by("id")
                .values_list("name", flat=True)
            ),
        ),
        "m2m_gen": list(
            IshTask.objects.using(alias)
            .filter(tags__in=(x for x in [t_ids[0], t_ids[4]]))
            .distinct()
            .order_by("id")
            .values_list("id", "title")
        ),
        "ann_gen": list(
            IshProject.objects.using(alias)
            .annotate(c_plus=Coalesce(F("code"), Value(0)) + 1)
            .filter(c_plus__in=(x for x in [1, 11, 51]))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "transform_range": list(
            IshProject.objects.using(alias)
            .filter(created_at__year__in=range(2023, 2025))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "json_gen": list(
            IshTask.objects.using(alias)
            .filter(meta__rank__in=(x for x in [1, 4, 7]))
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "get_gen": IshTask.objects.using(alias).get(id__in=(x for x in [k_ids[0]])).title,
        "agg_filter_gen": list(
            IshTask.objects.using(alias)
            .values("id")
            .annotate(
                sel_cnt=Count("tags", filter=Q(tags__id__in=(x for x in [t_ids[0], t_ids[1]])), distinct=True)
            )
            .filter(sel_cnt__gt=0)
            .order_by("id")
            .values_list("id", "sel_cnt")
        ),
    }
    assert custom_iter.iter_calls == 1
    return out


def _run_part2_native_suite(alias: str, ids: dict[str, list[int]]) -> dict[str, object]:
    return {
        "excl_pk_nonnull_filtered": list(
            IshProject.objects.using(alias)
            .exclude(
                pk__in=IshTask.objects.using(alias)
                .filter(project_id__isnull=False)
                .values("project_id")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_pk_nullable_with_null_row": list(
            IshProject.objects.using(alias)
            .exclude(pk__in=IshTask.objects.using(alias).values("project_id"))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_nullable_col_nonnull_rhs": list(
            IshProject.objects.using(alias)
            .exclude(code__in=IshTask.objects.using(alias).values("nonnull_code"))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_nullable_col_nullable_rhs_with_null": list(
            IshProject.objects.using(alias)
            .exclude(code__in=IshTask.objects.using(alias).values("opt_code"))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_nullable_col_nullable_rhs_filtered": list(
            IshProject.objects.using(alias)
            .exclude(
                code__in=IshTask.objects.using(alias)
                .filter(opt_code__isnull=False)
                .values("opt_code")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "not_q_pk_in_or_name": list(
            IshProject.objects.using(alias)
            .filter(
                ~Q(pk__in=IshTask.objects.using(alias).values("project_id"))
                | Q(name="alpha")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "not_q_code_in_or_name": list(
            IshProject.objects.using(alias)
            .filter(
                ~Q(code__in=IshTask.objects.using(alias).values("opt_code"))
                | Q(name="beta")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_pk_in_joined_subq": list(
            IshProject.objects.using(alias)
            .exclude(
                pk__in=IshTask.objects.using(alias)
                .filter(tags__status="active", project_id__isnull=False)
                .values("project_id")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_pk_in_joined_subq_with_null": list(
            IshProject.objects.using(alias)
            .exclude(
                pk__in=IshTask.objects.using(alias)
                .filter(tags__status="active")
                .values("project_id")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_ann_in_nullable_subq": list(
            IshProject.objects.using(alias)
            .annotate(c_ann=F("code"))
            .exclude(c_ann__in=IshTask.objects.using(alias).values("opt_code"))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_pk_in_empty_subq": list(
            IshProject.objects.using(alias)
            .exclude(pk__in=IshTask.objects.using(alias).none().values("project_id"))
            .order_by("id")
            .values_list("name", flat=True)
        ),
        "excl_joined_fk_col_in_nullable": list(
            IshTask.objects.using(alias)
            .exclude(project__code__in=IshTask.objects.using(alias).values("opt_code"))
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "excl_reverse_fk_in_nullable": list(
            IshProject.objects.using(alias)
            .exclude(
                tasks__in=IshTask.objects.using(alias)
                .filter(deleted_at__isnull=False)
                .values("id")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
    }


def _run_part3_native_suite(alias: str, ids: dict[str, list[int]]) -> dict[str, object]:
    grouped_qs = (
        IshTask.objects.using(alias)
        .filter(deleted_at__isnull=True)
        .values("id")
        .annotate(
            raw_total=Count(
                "tags",
                filter=Q(tags__deleted_at__isnull=True),
                distinct=True,
            ),
            raw_kept=Count(
                "tags",
                filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                distinct=True,
            ),
        )
        .exclude(Q(raw_total__gt=0) & Q(raw_kept=0))
    )
    eligible_ids_qs = grouped_qs.values("id")
    eligible_flat_qs = grouped_qs.values_list("id", flat=True)

    return {
        "grouped_rows": list(grouped_qs.order_by("id")),
        "grouped_count": grouped_qs.count(),
        "grouped_exists": grouped_qs.exists(),
        "outer_in_count": IshTask.objects.using(alias).filter(pk__in=eligible_ids_qs).count(),
        "outer_in_flat_count": IshTask.objects.using(alias).filter(pk__in=eligible_flat_qs).count(),
        "outer_in_agg": IshTask.objects.using(alias)
        .filter(pk__in=eligible_ids_qs)
        .aggregate(total_w=Sum("weight"), total_amt=Sum("amount")),
        "outer_in_titles": list(
            IshTask.objects.using(alias)
            .filter(pk__in=eligible_ids_qs)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "outer_excl_titles": list(
            IshTask.objects.using(alias)
            .exclude(pk__in=eligible_ids_qs)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "having_or_not": list(
            IshTask.objects.using(alias)
            .filter(deleted_at__isnull=True)
            .values("id")
            .annotate(
                raw_total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                raw_kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .filter(~Q(raw_total__gt=0) | Q(raw_kept__gt=0))
            .order_by("id")
            .values_list("id", flat=True)
        ),
        "having_agg_in_gen_and_agg_vs_agg": list(
            IshTask.objects.using(alias)
            .filter(deleted_at__isnull=True)
            .values("id")
            .annotate(
                raw_total=Count("tags", filter=Q(tags__deleted_at__isnull=True), distinct=True),
                raw_kept=Count(
                    "tags",
                    filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                    distinct=True,
                ),
            )
            .filter(raw_kept__in=(x for x in [1, 2]), raw_kept__lt=F("raw_total"))
            .order_by("id")
            .values_list("id", flat=True)
        ),
        "nullable_sum_single_exclude": list(
            IshProject.objects.using(alias)
            .values("name")
            .annotate(s=Sum("tasks__opt_code"))
            .exclude(s__gt=15)
            .order_by("name")
        ),
        "nullable_sum_compound_exclude": list(
            IshProject.objects.using(alias)
            .values("name")
            .annotate(s=Sum("tasks__opt_code"), c=Count("tasks"))
            .exclude(Q(s__gt=15) & Q(c__gt=0))
            .order_by("name")
        ),
        "nullable_sum_or_not": list(
            IshProject.objects.using(alias)
            .values("name")
            .annotate(s=Sum("tasks__opt_code"), c=Count("tasks"))
            .filter(~Q(s__gt=15) | Q(c=0))
            .order_by("name")
        ),
        "nullable_decimal_sum_exclude": list(
            IshProject.objects.using(alias)
            .values("name")
            .annotate(sd=Sum("tasks__amount"))
            .exclude(sd__gt=Decimal("20.00"))
            .order_by("name")
        ),
        "nullable_min_max_avg_exclude": list(
            IshProject.objects.using(alias)
            .values("name")
            .annotate(
                mn=Min("tasks__opt_code"),
                mx=Max("tasks__opt_code"),
                av=Avg("tasks__opt_code"),
            )
            .exclude(Q(mn__gte=10) & Q(mx__lte=20))
            .order_by("name")
        ),
        "top_level_agg_m2m_neg": IshTask.objects.using(alias)
        .filter(deleted_at__isnull=True)
        .aggregate(
            kept_tags=Count(
                "tags",
                filter=Q(tags__deleted_at__isnull=True) & ~Q(tags__status="removed"),
                distinct=True,
            )
        ),
    }


def _run_part4_native_suite(alias: str, ids: dict[str, list[int]]) -> dict[str, object]:
    base_win = (
        IshTask.objects.using(alias)
        .filter(deleted_at__isnull=True, project_id__isnull=False)
        .annotate(
            prior=Coalesce(F("weight"), Value(0)),
            rk=Window(
                expression=RowNumber(),
                partition_by=[F("project_id")],
                order_by=[F("prior").desc(), F("page").asc(), F("id").asc()],
            ),
        )
    )
    return {
        "qualify_models": [
            (obj.title, obj.prior, obj.rk)
            for obj in base_win.filter(rk__lte=2).order_by("rk", "id")
        ],
        "qualify_values": list(
            base_win.filter(rk__lte=2).order_by("rk", "id").values("title", "rk")
        ),
        "qualify_masked_values": list(
            base_win.filter(rk__lte=2).order_by("project_id", "rk", "id").values_list("title", flat=True)
        ),
        "qualify_alias_select_related": [
            (obj.title, obj.project.name)
            for obj in IshTask.objects.using(alias)
            .filter(deleted_at__isnull=True, project_id__isnull=False)
            .alias(
                prior=Coalesce(F("weight"), Value(0)),
                rk=Window(
                    expression=RowNumber(),
                    partition_by=[F("project_id")],
                    order_by=[F("prior").desc(), F("page").asc(), F("id").asc()],
                ),
            )
            .select_related("project")
            .filter(rk=1)
            .order_by("project_id", "id")
        ],
        "qualify_count_exists": (
            base_win.filter(rk__lte=2).count(),
            base_win.filter(rk__lte=2).exists(),
            base_win.filter(rk__gt=99).count(),
            base_win.filter(rk__gt=99).exists(),
        ),
        "qualify_sliced": list(
            base_win.filter(rk__lte=2).order_by("rk", "id").values_list("title", flat=True)[1:4]
        ),
        "qualify_sliced_count": base_win.filter(rk__lte=2).order_by("rk", "id")[1:4].count(),
        "qualify_exclude": list(
            base_win.exclude(rk__gt=1).order_by("id").values_list("title", flat=True)
        ),
        "qualify_compound_or": list(
            base_win.filter(Q(rk=1) | Q(rk=3)).order_by("id").values_list("title", flat=True)
        ),
        "qualify_in_gen": list(
            base_win.filter(rk__in=(x for x in [1, 3])).order_by("id").values_list("title", flat=True)
        ),
        "qualify_mixed_where_and_win": list(
            IshTask.objects.using(alias)
            .annotate(
                rk=Window(
                    expression=Rank(),
                    partition_by=[F("project_id")],
                    order_by=[F("page").asc()],
                )
            )
            .filter(rk=1, deleted_at__isnull=True)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "qualify_nullable_lag_exclude": list(
            IshTask.objects.using(alias)
            .filter(deleted_at__isnull=True, project_id__isnull=False)
            .annotate(
                prev_w=Window(
                    expression=Lag("weight", 1),
                    partition_by=[F("project_id")],
                    order_by=[F("id").asc()],
                )
            )
            .exclude(prev_w__gt=60)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        "qualify_first_last": (
            base_win.filter(rk__lte=2).order_by("rk", "id").first().title,
            base_win.filter(rk__lte=2).order_by("rk", "id").last().title,
        ),
    }


def _assert_suite_parity_zero_fallbacks(alias: str, ids: dict[str, list[int]], runner) -> dict[str, object]:
    stock = runner(alias, ids)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = runner(alias, ids)
        snap = stochelo.get_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"
    assert snap.native_executions > 0
    return native


def _assert_one_shot_fallback_and_error_parity(alias: str, ids: dict[str, list[int]]) -> None:
    p_ids = ids["projects"]
    t_ids = ids["tags"]
    k_ids = ids["tasks"]

    def _run_fallbacks():
        # 1. One-shot generator paired with unsupported sibling expression (RawSQL)
        fb_kw = list(
            IshTask.objects.using(alias)
            .filter(
                id__in=(x for x in [k_ids[0], k_ids[1], k_ids[3]]),
                meta__contains={"k": 1},
                page__gte=FallbackRawSQL("0", []),
            )
            .order_by("id")
            .values_list("title", flat=True)
        )
        # 2. One-shot generator inside Q paired with unsupported sibling Q
        fb_q = list(
            IshTask.objects.using(alias)
            .filter(
                Q(id__in=(x for x in [k_ids[0], k_ids[2], k_ids[6]]))
                & Q(meta__contains={"k": 1})
                & Q(page__gte=FallbackRawSQL("0", []))
            )
            .order_by("id")
            .values_list("title", flat=True)
        )
        # 3. One-shot generator inside get() paired with unsupported sibling expression
        fb_get = IshTask.objects.using(alias).get(
            id__in=(x for x in [k_ids[0]]), meta__contains={"k": 1}, page__gte=FallbackRawSQL("0", [])
        ).title
        # 4. One-shot generator preserved when _native_ops replays via .query access
        qs_replay = IshProject.objects.using(alias).filter(
            id__in=(x for x in [p_ids[0], p_ids[4]])
        )
        _ = qs_replay.query
        fb_replay = list(qs_replay.order_by("id").values_list("name", flat=True))
        # 5. One-shot generator inside Aggregate.filter paired with RawSQL sibling annotation
        fb_agg = list(
            IshTask.objects.using(alias)
            .values("id")
            .annotate(
                sel_cnt=Count("tags", filter=Q(tags__id__in=(x for x in [t_ids[0], t_ids[1]])), distinct=True),
                raw_one=FallbackRawSQL("1", []),
            )
            .filter(sel_cnt__gt=0)
            .order_by("id")
            .values_list("id", "sel_cnt", "raw_one")
        )
        # 6. str in __in falls back cleanly matching Django
        fb_str_in = list(
            IshTag.objects.using(alias)
            .filter(label__in="ab")
            .order_by("id")
            .values_list("label", flat=True)
        )
        return fb_kw, fb_q, fb_get, fb_replay, fb_agg, fb_str_in

    # Note: SQLite does not support JSONField contains lookup; use RawSQL/regex-like or distinct fallback for SQLite!
    conn = connections[alias]
    if conn.vendor == "sqlite":
        def _run_sqlite_fallbacks():
            fb_kw = list(
                IshTask.objects.using(alias)
                .filter(id__in=(x for x in [k_ids[0], k_ids[1], k_ids[3]]))
                .annotate(raw_one=FallbackRawSQL("1", []))
                .order_by("id")
                .values_list("title", flat=True)
            )
            fb_q = list(
                IshTask.objects.using(alias)
                .filter(Q(id__in=(x for x in [k_ids[0], k_ids[2], k_ids[6]])) & Q(weight__isnull=False))
                .annotate(raw_one=FallbackRawSQL("1", []))
                .order_by("id")
                .values_list("title", flat=True)
            )
            # Trigger immediate fallback INSIDE filter() via unsupported expression sibling RawSQL
            fb_same_filter = list(
                IshTask.objects.using(alias)
                .filter(id__in=(x for x in [k_ids[0], k_ids[1], k_ids[3]]), page=FallbackRawSQL("1", []))
                .order_by("id")
                .values_list("title", flat=True)
            )
            fb_same_q = list(
                IshTask.objects.using(alias)
                .filter(Q(id__in=(x for x in [k_ids[0], k_ids[1], k_ids[3]])) & Q(page=FallbackRawSQL("1", [])))
                .order_by("id")
                .values_list("title", flat=True)
            )
            fb_get = IshTask.objects.using(alias).get(
                id__in=(x for x in [k_ids[0], k_ids[1]]), page=FallbackRawSQL("1", [])
            ).title
            qs_replay = IshProject.objects.using(alias).filter(
                id__in=(x for x in [p_ids[0], p_ids[4]])
            )
            _ = qs_replay.query
            fb_replay = list(qs_replay.order_by("id").values_list("name", flat=True))
            fb_agg = list(
                IshTask.objects.using(alias)
                .values("id")
                .annotate(
                    sel_cnt=Count("tags", filter=Q(tags__id__in=(x for x in [t_ids[0], t_ids[1]])), distinct=True),
                    raw_one=FallbackRawSQL("1", []),
                )
                .filter(sel_cnt__gt=0)
                .order_by("id")
                .values_list("id", "sel_cnt", "raw_one")
            )
            fb_str_in = list(
                IshTag.objects.using(alias)
                .filter(label__in="ab")
                .order_by("id")
                .values_list("label", flat=True)
            )
            return fb_kw, fb_q, fb_same_filter, fb_same_q, fb_get, fb_replay, fb_agg, fb_str_in

        stock = _run_sqlite_fallbacks()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = _run_sqlite_fallbacks()
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.fallback_executions >= 6
        assert native[2] == ["k1_all_active", "k4_no_tags"]
        assert native[3] == ["k1_all_active", "k4_no_tags"]
        assert native[4] == "k1_all_active"
        assert native[5] == ["alpha", "epsilon"]
    else:
        stock = _run_fallbacks()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = _run_fallbacks()
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.fallback_executions >= 3
        assert native[0] == ["k1_all_active", "k2_all_removed", "k4_no_tags"]
        assert native[1] == ["k1_all_active", "k7_orphan_active"]
        assert native[2] == "k1_all_active"
        assert native[3] == ["alpha", "epsilon"]

    # Invalid element inside one-shot generator raises ValueError identically to stock Django
    with pytest.raises(ValueError):
        list(IshProject.objects.using(alias).filter(id__in=(x for x in ["not-an-int"])))
    with stochelo.patch_django():
        with pytest.raises(ValueError):
            list(IshProject.objects.using(alias).filter(id__in=(x for x in ["not-an-int"])))

    # Multi-column grouped values("id").annotate(...) passed to pk__in without trailing .values("id")
    multi_col_qs = (
        IshTask.objects.using(alias)
        .values("id")
        .annotate(c=Count("tags"))
        .exclude(c=0)
    )
    if django.VERSION < (6, 1):
        with pytest.raises(ValueError, match="must have 1 selected fields"):
            list(IshTask.objects.using(alias).filter(pk__in=multi_col_qs))
        with stochelo.patch_django():
            with pytest.raises(ValueError, match="must have 1 selected fields"):
                list(IshTask.objects.using(alias).filter(pk__in=multi_col_qs))
    else:
        from django.db import DatabaseError

        with pytest.raises(DatabaseError):
            list(IshTask.objects.using(alias).filter(pk__in=multi_col_qs))
        with stochelo.patch_django():
            with pytest.raises(DatabaseError):
                list(IshTask.objects.using(alias).filter(pk__in=multi_col_qs))


def test_ish_part1_iterables_sqlite_and_unified(sqlite_db, sqlite_unified_db):
    for alias, ids in (sqlite_db, sqlite_unified_db):
        res = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part1_native_suite)
        assert res["gen_filter"] == ["alpha", "gamma", "epsilon"]
        assert res["gen_empty"] == []
        assert res["gen_only_none"] == []
        assert res["range_filter"] == ["alpha", "beta", "gamma"]
        _assert_one_shot_fallback_and_error_parity(alias, ids)


def test_ish_part2_negated_in_subquery_sqlite_and_unified(sqlite_db, sqlite_unified_db):
    for alias, ids in (sqlite_db, sqlite_unified_db):
        res = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part2_native_suite)
        assert res["excl_pk_nonnull_filtered"] == ["delta", "epsilon"]
        assert res["excl_pk_nullable_with_null_row"] == []
        assert res["excl_nullable_col_nullable_rhs_with_null"] == ["delta"]
        assert res["not_q_pk_in_or_name"] == ["alpha"]


def test_ish_part3_m2m_agg_filter_neg_having_grouped_subq_sqlite_and_unified(
    sqlite_db, sqlite_unified_db
):
    for alias, ids in (sqlite_db, sqlite_unified_db):
        res = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part3_native_suite)
        assert res["outer_in_titles"] == [
            "k1_all_active",
            "k3_removed_and_null_status",
            "k4_no_tags",
            "k5_only_deleted_tags",
            "k7_orphan_active",
            "k8_mixed_live",
        ]
        assert res["outer_excl_titles"] == ["k2_all_removed", "k6_deleted_task"]
        assert res["outer_in_count"] == 6
        assert res["outer_in_flat_count"] == 6
        assert res["outer_in_agg"] == {"total_w": 240, "total_amt": Decimal("43.00")}


def test_ish_part4_window_qualify_sqlite_and_unified(sqlite_db, sqlite_unified_db):
    for alias, ids in (sqlite_db, sqlite_unified_db):
        res = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part4_native_suite)
        assert res["qualify_count_exists"] == (5, True, 0, False)
        assert res["qualify_alias_select_related"] == [
            ("k1_all_active", "alpha"),
            ("k4_no_tags", "beta"),
            ("k8_mixed_live", "gamma"),
        ]
        # Partition-boundary Lag is NULL -> excluded by exclude(prev_w__gt=60) under Django 3VL
        assert res["qualify_nullable_lag_exclude"] == ["k5_only_deleted_tags"]


def test_ish_all_parts_postgres_and_unified(pg_db, pg_unified_db):
    for alias, ids in (pg_db, pg_unified_db):
        r1 = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part1_native_suite)
        assert r1["gen_filter"] == ["alpha", "gamma", "epsilon"]
        _assert_one_shot_fallback_and_error_parity(alias, ids)

        r2 = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part2_native_suite)
        assert r2["excl_pk_nonnull_filtered"] == ["delta", "epsilon"]
        assert r2["excl_pk_nullable_with_null_row"] == []
        assert r2["excl_nullable_col_nullable_rhs_with_null"] == ["delta"]

        r3 = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part3_native_suite)
        assert r3["outer_in_count"] == 6
        assert r3["outer_excl_titles"] == ["k2_all_removed", "k6_deleted_task"]

        r4 = _assert_suite_parity_zero_fallbacks(alias, ids, _run_part4_native_suite)
        assert r4["qualify_count_exists"] == (5, True, 0, False)
        assert r4["qualify_nullable_lag_exclude"] == ["k5_only_deleted_tags"]
