import datetime
import os
import tempfile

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

from django.db import OperationalError, connections, models, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Concat, ExtractHour, ExtractYear, TruncDate
import pytest

import stochelo


class Pr9Workspace(models.Model):
    code = models.CharField(max_length=32)
    region = models.CharField(max_length=32, null=True)
    quota = models.IntegerField(default=10)
    limit_opt = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr9_workspaces"
        ordering = ["id"]


class Pr9Job(models.Model):
    workspace = models.ForeignKey(
        Pr9Workspace, null=True, on_delete=models.CASCADE, related_name="jobs"
    )
    run_key = models.CharField(max_length=64)
    status = models.CharField(max_length=32)
    raw_score = models.IntegerField(null=True)
    alt_score = models.IntegerField(null=True)
    priority = models.IntegerField(default=0)
    started_on = models.DateField(null=True)
    started_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr9_jobs"
        ordering = ["id"]


class Pr9Revision(models.Model):
    job = models.ForeignKey(Pr9Job, on_delete=models.CASCADE, related_name="revisions")
    rev_num = models.IntegerField(null=True)
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr9_revisions"
        ordering = ["id"]


class Pr9Ledger(models.Model):
    job = models.ForeignKey(Pr9Job, on_delete=models.CASCADE, related_name="ledgers")
    entry_type = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr9_ledgers"
        ordering = ["id"]


PR9_MODELS = (Pr9Workspace, Pr9Job, Pr9Revision, Pr9Ledger)
PR9_DROP_ORDER = (
    "stochelo_pr9_ledgers",
    "stochelo_pr9_revisions",
    "stochelo_pr9_jobs",
    "stochelo_pr9_workspaces",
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


def _seed_pr9_data(alias: str) -> None:
    ws1 = Pr9Workspace.objects.using(alias).create(
        code="WS-01", region="us", quota=10, limit_opt=10
    )
    ws2 = Pr9Workspace.objects.using(alias).create(
        code="WS-02", region=None, quota=20, limit_opt=None
    )

    utc = datetime.timezone.utc
    j1 = Pr9Job.objects.using(alias).create(
        workspace=ws1,
        run_key="RUN-001",
        status="open",
        raw_score=10,
        alt_score=10,
        priority=10,
        started_on=datetime.date(2025, 3, 15),
        started_at=datetime.datetime(2025, 3, 15, 14, 30, tzinfo=utc),
    )
    j2 = Pr9Job.objects.using(alias).create(
        workspace=ws1,
        run_key="run-002",
        status="open",
        raw_score=10,
        alt_score=None,
        priority=5,
        started_on=datetime.date(2025, 4, 20),
        started_at=datetime.datetime(2025, 4, 20, 9, 0, tzinfo=utc),
    )
    j3 = Pr9Job.objects.using(alias).create(
        workspace=ws2,
        run_key="RUN-003",
        status="done",
        raw_score=None,
        alt_score=None,
        priority=0,
        started_on=datetime.date(2024, 3, 10),
        started_at=datetime.datetime(2024, 3, 10, 14, 0, tzinfo=utc),
    )
    j4 = Pr9Job.objects.using(alias).create(
        workspace=None,
        run_key="ALPHA-99",
        status="done",
        raw_score=20,
        alt_score=10,
        priority=10,
        started_on=None,
        started_at=None,
    )
    j5 = Pr9Job.objects.using(alias).create(
        workspace=ws2,
        run_key="RUN-005",
        status="open",
        raw_score=None,
        alt_score=20,
        priority=20,
        started_on=datetime.date(2025, 3, 25),
        started_at=datetime.datetime(2025, 3, 25, 14, 45, tzinfo=utc),
    )
    j6 = Pr9Job.objects.using(alias).create(
        workspace=ws1,
        run_key="MISC",
        status="done",
        raw_score=30,
        alt_score=30,
        priority=1,
        started_on=datetime.date(2023, 11, 1),
        started_at=datetime.datetime(2023, 11, 1, 7, 15, tzinfo=utc),
    )

    # j1: rev_num=1, has ledger
    Pr9Revision.objects.using(alias).create(job=j1, rev_num=1, label="r1")
    Pr9Ledger.objects.using(alias).create(job=j1, entry_type="debit")

    # j2: rev_num=1, NO ledger (raw_score=10, rev_num=1)
    Pr9Revision.objects.using(alias).create(job=j2, rev_num=1, label="r1")

    # j3: NO revision -> subquery returns NULL (raw_score=None, rev_num=None, priority=0 -> bucket="u")
    # j4: revision with rev_num=None -> subquery returns NULL (raw_score=20, rev_num=None)
    Pr9Revision.objects.using(alias).create(job=j4, rev_num=None, label="r-null")

    # j5: rev_num=2, NO ledger (raw_score=None, rev_num=2)
    Pr9Revision.objects.using(alias).create(job=j5, rev_num=2, label="r2")

    # j6: rev_num=3, has ledger
    Pr9Revision.objects.using(alias).create(job=j6, rev_num=3, label="r3")
    Pr9Ledger.objects.using(alias).create(job=j6, entry_type="credit")


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in PR9_MODELS:
            ed.create_model(mdl)
    _seed_pr9_data(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "pr9_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in PR9_MODELS:
            ed.create_model(mdl)
    _seed_pr9_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def sqlite_file_db():
    alias = "pr9_sqlite_file"
    fd, path = tempfile.mkstemp(prefix="stochelo_pr9_", suffix=".sqlite3")
    os.close(fd)
    _register_alias(alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": path})
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in PR9_MODELS:
            ed.create_model(mdl)
    _seed_pr9_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)
        try:
            os.unlink(path)
        except OSError:
            pass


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


@pytest.fixture(scope="module")
def pg_db():
    alias = "pr9_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in PR9_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        with conn.schema_editor() as ed:
            for mdl in PR9_MODELS:
                ed.create_model(mdl)
        _seed_pr9_data(alias)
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
                for tbl in PR9_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "pr9_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        conn.ensure_connection()
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"Unified PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_parity(fn, *, use_direct_wire: bool = False):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected ORM fallback: {snap}"
    assert snap.native_executions > 0
    if use_direct_wire:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions > 0
    return native, snap, wire_snap


def _run_negated_3vl_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    def _rev_subq():
        return Subquery(
            Pr9Revision.objects.using(alias)
            .filter(job_id=OuterRef("pk"))
            .order_by("id")
            .values("rev_num")[:1],
            output_field=IntegerField(),
        )

    def _has_ledger():
        return Exists(Pr9Ledger.objects.using(alias).filter(job_id=OuterRef("pk")))

    def run_all():
        # 1. Negated Subquery annotation comparisons: NULL rows MUST be excluded (Django 6.0.11 3VL)
        excl_subq_eq = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count=1)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        not_q_subq_eq = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .filter(~Q(revision_count=1))
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_gt = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__gt=1)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_in_list = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__in=[1, 2])
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_in_with_none = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__in=[1, None])
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_in_empty = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__in=[])
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_range = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__range=(1, 2))
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_in_nonnull_subq = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(
                revision_count__in=Pr9Workspace.objects.using(alias).values("quota")
            )
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_subq_isnull_false = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .exclude(revision_count__isnull=False)
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        # 2. Exists annotation negation + compound ~Q(raw_score__isnull=False, revision_count=1)
        not_q_has_ledger_false = list(
            Pr9Job.objects.using(alias)
            .annotate(has_ledger=_has_ledger())
            .filter(~Q(has_ledger=False))
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        compound_not_q = list(
            Pr9Job.objects.using(alias)
            .annotate(revision_count=_rev_subq())
            .filter(~Q(raw_score__isnull=False, revision_count=1))
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        # 3. Count(distinct=True, filter=...) with negated Subquery / Exists / Case annotations
        agg_count_simple = (
            Pr9Job.objects.using(alias)
            .annotate(
                revision_count=_rev_subq(),
                logical_run_key=Concat(
                    F("status"), Value(":"), F("run_key"), output_field=CharField()
                ),
            )
            .aggregate(
                cnt=Count(
                    "logical_run_key",
                    distinct=True,
                    filter=~Q(revision_count=1),
                )
            )
        )
        agg_count_compound = (
            Pr9Job.objects.using(alias)
            .annotate(
                has_ledger=_has_ledger(),
                revision_count=_rev_subq(),
                case_ann=Case(
                    When(priority=0, then=Value("u")),
                    When(priority__gte=10, then=Value("hi")),
                    output_field=CharField(),
                ),
                logical_run_key=Concat(
                    F("status"), Value(":"), F("run_key"), output_field=CharField()
                ),
            )
            .aggregate(
                cnt=Count(
                    "logical_run_key",
                    distinct=True,
                    filter=Q(has_ledger=False)
                    & (~Q(raw_score__isnull=False, revision_count=1) | Q(case_ann="u")),
                )
            )
        )
        grouped_count_compound = list(
            Pr9Job.objects.using(alias)
            .annotate(
                has_ledger=_has_ledger(),
                revision_count=_rev_subq(),
                case_ann=Case(
                    When(priority=0, then=Value("u")),
                    When(priority__gte=10, then=Value("hi")),
                    output_field=CharField(),
                ),
                logical_run_key=Concat(
                    F("status"), Value(":"), F("run_key"), output_field=CharField()
                ),
            )
            .values("status")
            .annotate(
                cnt=Count(
                    "logical_run_key",
                    distinct=True,
                    filter=Q(has_ledger=False)
                    & (~Q(raw_score__isnull=False, revision_count=1) | Q(case_ann="u")),
                )
            )
            .order_by("status")
        )

        # 4. Nullable Case & arithmetic annotations under exclude
        excl_nullable_case = list(
            Pr9Job.objects.using(alias)
            .annotate(
                bucket=Case(
                    When(priority__gte=10, then=Value(1)),
                    When(priority=5, then=Value(2)),
                    output_field=IntegerField(),
                )
            )
            .exclude(bucket=1)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_nullable_arith = list(
            Pr9Job.objects.using(alias)
            .annotate(adj=F("raw_score") + 1)
            .exclude(adj=11)
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        # 5. Nullable column referenced via annotation vs direct column filter
        excl_col_direct = list(
            Pr9Job.objects.using(alias)
            .exclude(raw_score=10)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_col_via_ann = list(
            Pr9Job.objects.using(alias)
            .annotate(score_alias=F("raw_score"))
            .exclude(score_alias=10)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_ann_vs_nullable_col = list(
            Pr9Job.objects.using(alias)
            .annotate(score_alias=F("raw_score"))
            .exclude(score_alias=F("alt_score"))
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        # 6. Column-vs-expression filters under exclude: LHS guarded, RHS guarded iff nullable Col
        excl_col_vs_subq = list(
            Pr9Job.objects.using(alias)
            .exclude(raw_score=_rev_subq())
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_nonnull_col_vs_subq = list(
            Pr9Job.objects.using(alias)
            .exclude(priority=_rev_subq())
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_col_vs_case = list(
            Pr9Job.objects.using(alias)
            .exclude(
                raw_score=Case(
                    When(priority__gte=10, then=F("alt_score")),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_col_vs_arith = list(
            Pr9Job.objects.using(alias)
            .exclude(raw_score=F("alt_score") + 0)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_nonnull_col_vs_louter_nonnull_col = list(
            Pr9Job.objects.using(alias)
            .exclude(priority=F("workspace__quota"))
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_nonnull_col_vs_louter_null_col = list(
            Pr9Job.objects.using(alias)
            .exclude(priority=F("workspace__limit_opt"))
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_nonnull_col_vs_trimmed_nullable_fk = list(
            Pr9Job.objects.using(alias)
            .exclude(priority=F("workspace__id"))
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        # 7. Subquery with inner exclude against OuterRef vs local nullable Col
        subq_excl_outer = Subquery(
            Pr9Job.objects.using(alias)
            .exclude(raw_score=OuterRef("alt_score"))
            .order_by("id")
            .values("run_key")[:1],
            output_field=CharField(),
        )
        subq_excl_local = Subquery(
            Pr9Job.objects.using(alias)
            .exclude(raw_score=F("alt_score"))
            .order_by("id")
            .values("run_key")[:1],
            output_field=CharField(),
        )
        with_inner_excls = list(
            Pr9Job.objects.using(alias)
            .annotate(o=subq_excl_outer, l=subq_excl_local)
            .order_by("id")
            .values_list("run_key", "o", "l")
        )

        # 8. Datetime transform vs nullable arithmetic under exclude
        excl_dt_hour_expr = list(
            Pr9Job.objects.using(alias)
            .exclude(started_at__hour=F("alt_score") + 4)
            .order_by("id")
            .values_list("run_key", flat=True)
        )

        return (
            excl_subq_eq,
            not_q_subq_eq,
            excl_subq_gt,
            excl_subq_in_list,
            excl_subq_in_with_none,
            excl_subq_in_empty,
            excl_subq_range,
            excl_subq_in_nonnull_subq,
            excl_subq_isnull_false,
            not_q_has_ledger_false,
            compound_not_q,
            agg_count_simple,
            agg_count_compound,
            grouped_count_compound,
            excl_nullable_case,
            excl_nullable_arith,
            excl_col_direct,
            excl_col_via_ann,
            excl_ann_vs_nullable_col,
            excl_col_vs_subq,
            excl_nonnull_col_vs_subq,
            excl_col_vs_case,
            excl_col_vs_arith,
            excl_nonnull_col_vs_louter_nonnull_col,
            excl_nonnull_col_vs_louter_null_col,
            excl_nonnull_col_vs_trimmed_nullable_fk,
            with_inner_excls,
            excl_dt_hour_expr,
        )

    res, snap, _ = _assert_parity(run_all, use_direct_wire=use_direct_wire)
    assert snap.native_executions == 28

    # Sanity-check exact 3VL outcomes on key cases
    # j1(rev=1), j2(rev=1), j3(rev=NULL), j4(rev=NULL), j5(rev=2), j6(rev=3)
    assert res[0] == ["RUN-005", "MISC"]
    assert res[1] == ["RUN-005", "MISC"]
    assert res[3] == ["MISC"]
    assert res[5] == ["RUN-001", "run-002", "RUN-003", "ALPHA-99", "RUN-005", "MISC"]
    assert res[8] == ["RUN-003", "ALPHA-99"]
    assert res[9] == ["RUN-001", "MISC"]
    # ~Q(raw_score__isnull=False, revision_count=1):
    # j1(10,1)->excl, j2(10,1)->excl, j3(None,None)->incl, j4(20,None)->excl (NULL!), j5(None,2)->incl, j6(30,3)->incl
    assert res[10] == ["RUN-003", "RUN-005", "MISC"]
    assert res[11] == {"cnt": 2}
    # Count distinct with has_ledger=False & (~Q(raw_score__isnull=False, rev=1) | Q(case_ann="u")):
    # Eligible non-ledger rows: j2(excl), j3(incl), j4(excl: rev=None, case_ann="hi"), j5(incl)
    assert res[12] == {"cnt": 2}
    # Direct exclude(raw_score=10) includes NULL rows (j3, j5), whereas annotation exclude omits them!
    assert res[16] == ["RUN-003", "ALPHA-99", "RUN-005", "MISC"]
    assert res[17] == ["ALPHA-99", "MISC"]


def test_sqlite_negated_annotation_3vl(sqlite_db):
    _run_negated_3vl_suite(sqlite_db, use_direct_wire=False)
    # Also verify Case with literal Value(10) and implicit NULL default on SQLite
    _assert_parity(
        lambda: list(
            Pr9Job.objects.using(sqlite_db)
            .exclude(
                raw_score=Case(
                    When(priority__gte=10, then=Value(10)),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
            .values_list("run_key", flat=True)
        )
    )


def test_sqlite_unified_direct_wire_negated_annotation_3vl(sqlite_unified_db):
    _run_negated_3vl_suite(sqlite_unified_db, use_direct_wire=True)
    _assert_parity(
        lambda: list(
            Pr9Job.objects.using(sqlite_unified_db)
            .exclude(
                raw_score=Case(
                    When(priority__gte=10, then=Value(10)),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
            .values_list("run_key", flat=True)
        ),
        use_direct_wire=True,
    )


def test_pg_negated_annotation_3vl(pg_db):
    _run_negated_3vl_suite(pg_db, use_direct_wire=False)
    _assert_parity(
        lambda: list(
            Pr9Job.objects.using(pg_db)
            .exclude(
                raw_score=Case(
                    When(priority__gte=10, then=Value(10)),
                    output_field=IntegerField(),
                )
            )
            .order_by("id")
            .values_list("run_key", flat=True)
        )
    )


def test_pg_unified_direct_wire_negated_annotation_3vl(pg_unified_db):
    _run_negated_3vl_suite(pg_unified_db, use_direct_wire=True)


def test_unified_sqlite_direct_wire_regexp_and_date_udfs(sqlite_unified_db):
    alias = sqlite_unified_db

    def run_udf_reads():
        re_models = [
            j.run_key
            for j in Pr9Job.objects.using(alias)
            .filter(run_key__regex=r"^RUN-\d+$")
            .order_by("id")
        ]
        ire_values = list(
            Pr9Job.objects.using(alias)
            .filter(run_key__iregex=r"^run-\d+$")
            .order_by("id")
            .values("run_key", "status")
        )
        excl_re = list(
            Pr9Job.objects.using(alias)
            .exclude(run_key__regex=r"^RUN-\d+$")
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        excl_ire = list(
            Pr9Job.objects.using(alias)
            .exclude(run_key__iregex=r"^run-\d+$")
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        re_count = Pr9Job.objects.using(alias).filter(run_key__regex=r"^RUN-\d+$").count()
        re_exists = Pr9Job.objects.using(alias).filter(run_key__iregex=r"^alpha-\d+$").exists()
        re_agg = (
            Pr9Job.objects.using(alias)
            .filter(run_key__iregex=r"^run-\d+$")
            .aggregate(n=Count("id"))
        )
        years = list(
            Pr9Job.objects.using(alias)
            .annotate(y=ExtractYear("started_on"))
            .order_by("id")
            .values_list("run_key", "y")
        )
        hours = list(
            Pr9Job.objects.using(alias)
            .annotate(h=ExtractHour("started_at"))
            .filter(started_at__hour=14)
            .order_by("id")
            .values_list("run_key", "h")
        )
        trunc_dates = list(
            Pr9Job.objects.using(alias)
            .annotate(d=TruncDate("started_at"))
            .order_by("id")
            .values_list("run_key", "d")
        )
        month_filter = list(
            Pr9Job.objects.using(alias)
            .filter(started_on__month=3)
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        return (
            re_models,
            ire_values,
            excl_re,
            excl_ire,
            re_count,
            re_exists,
            re_agg,
            years,
            hours,
            trunc_dates,
            month_filter,
        )

    res, snap, wire_snap = _assert_parity(run_udf_reads, use_direct_wire=True)
    assert snap.native_executions == 11
    assert wire_snap.direct_wire_executions == 11
    assert wire_snap.direct_wire_fallbacks == 0
    assert res[0] == ["RUN-001", "RUN-003", "RUN-005"]
    assert [r["run_key"] for r in res[1]] == ["RUN-001", "run-002", "RUN-003", "RUN-005"]
    assert res[2] == ["run-002", "ALPHA-99", "MISC"]
    assert res[3] == ["ALPHA-99", "MISC"]
    assert res[4] == 3
    assert res[5] is True
    assert res[6] == {"n": 4}
    assert res[7][0] == ("RUN-001", 2025)
    assert res[7][3] == ("ALPHA-99", None)
    assert res[8] == [("RUN-001", 14), ("RUN-003", 14), ("RUN-005", 14)]
    assert res[9][0] == ("RUN-001", datetime.date(2025, 3, 15))
    assert res[9][3] == ("ALPHA-99", None)
    assert res[10] == ["RUN-001", "RUN-003", "RUN-005"]

    # Direct-wire UPDATE with REGEXP predicate inside atomic rollback
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        try:
            with transaction.atomic(using=alias):
                updated = (
                    Pr9Job.objects.using(alias)
                    .filter(run_key__regex=r"^RUN-\d+$")
                    .update(status="matched")
                )
                assert updated == 3
                matched_keys = list(
                    Pr9Job.objects.using(alias)
                    .filter(status="matched")
                    .order_by("id")
                    .values_list("run_key", flat=True)
                )
                assert matched_keys == ["RUN-001", "RUN-003", "RUN-005"]
                raise RuntimeError("rollback_pr9_regexp_update")
        except RuntimeError:
            pass
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2

    # Invalid regex syntax still raises OperationalError cleanly like stock Django
    with pytest.raises(OperationalError):
        list(Pr9Job.objects.using(alias).filter(run_key__regex="[invalid"))
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(OperationalError):
            list(Pr9Job.objects.using(alias).filter(run_key__regex="[invalid"))


def test_standalone_sqlite_direct_wire_falls_back_safely_on_custom_udfs(sqlite_file_db):
    alias = sqlite_file_db

    stock_re = list(
        Pr9Job.objects.using(alias)
        .filter(run_key__regex=r"^RUN-\d+$")
        .order_by("id")
        .values_list("run_key", flat=True)
    )
    stock_year = list(
        Pr9Job.objects.using(alias)
        .annotate(y=ExtractYear("started_on"))
        .order_by("id")
        .values_list("y", flat=True)
    )
    stock_cnt = Pr9Job.objects.using(alias).filter(run_key__iregex=r"^run-\d+$").count()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()

        # Plain non-UDF query runs over standalone direct wire
        plain = list(
            Pr9Job.objects.using(alias)
            .filter(status="open")
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        assert plain == ["RUN-001", "run-002", "RUN-005"]
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1
        assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

        # Custom-UDF queries safely fall back to DB-API with reason "sqlite_custom_udf"
        nat_re = list(
            Pr9Job.objects.using(alias)
            .filter(run_key__regex=r"^RUN-\d+$")
            .order_by("id")
            .values_list("run_key", flat=True)
        )
        nat_year = list(
            Pr9Job.objects.using(alias)
            .annotate(y=ExtractYear("started_on"))
            .order_by("id")
            .values_list("y", flat=True)
        )
        nat_cnt = Pr9Job.objects.using(alias).filter(run_key__iregex=r"^run-\d+$").count()

        orm_snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert nat_re == stock_re
    assert nat_year == stock_year
    assert nat_cnt == stock_cnt
    assert orm_snap.fallback_executions == 0
    assert orm_snap.native_executions == 4
    assert wire_snap.direct_wire_executions == 1
    assert wire_snap.direct_wire_fallbacks == 3
    assert wire_snap.fallback_reasons == {"sqlite_custom_udf": 3}
