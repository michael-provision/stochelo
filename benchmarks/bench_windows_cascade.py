import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

BACKEND = sys.argv[1] if len(sys.argv) > 1 else "sqlite"

if BACKEND == "postgres":
    db_cfg = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": "localhost",
        "PORT": "5432",
    }
else:
    db_cfg = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }

settings.configure(
    DATABASES={"default": db_cfg},
    INSTALLED_APPS=["django.contrib.contenttypes"],
)
django.setup()

from django.db import connection, models
from django.db.models import Avg, CharField, F, RowRange, Sum, Value, Window
from django.db.models.functions import (
    Abs,
    Cast,
    DenseRank,
    FirstValue,
    Greatest,
    Lag,
    Least,
    Left,
    Rank,
    Replace,
    Right,
    RowNumber,
    Substr,
    Trim,
)
import stochelo


class S10BenchMetric(models.Model):
    dept = models.CharField(max_length=32)
    name = models.CharField(max_length=64)
    salary = models.IntegerField()
    bonus = models.IntegerField(null=True)
    delta = models.IntegerField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_metrics"


class S10BenchTag(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_tags"


class S10BenchOrg(models.Model):
    name = models.CharField(max_length=64)
    tags = models.ManyToManyField(
        S10BenchTag, related_name="bench_orgs", db_table="stochelo_s10_bench_org_tags"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_orgs"


class S10BenchTeam(models.Model):
    org = models.ForeignKey(S10BenchOrg, on_delete=models.CASCADE)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_teams"


class S10BenchTask(models.Model):
    team = models.ForeignKey(S10BenchTeam, on_delete=models.CASCADE)
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_tasks"


class S10BenchNote(models.Model):
    org = models.ForeignKey(S10BenchOrg, on_delete=models.SET_NULL, null=True)
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_bench_notes"


TABLES = [
    "stochelo_s10_bench_notes",
    "stochelo_s10_bench_tasks",
    "stochelo_s10_bench_teams",
    "stochelo_s10_bench_org_tags",
    "stochelo_s10_bench_orgs",
    "stochelo_s10_bench_tags",
    "stochelo_s10_bench_metrics",
]


def _drop_tables() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _vacuum_pg() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in reversed(TABLES):
                cur.execute(f'VACUUM FULL ANALYZE "{tbl}"')


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(30, max(6, iterations // 10))):
        fn()
    samples_us = []
    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        elapsed_ns = time.perf_counter_ns() - t0
        samples_us.append((elapsed_ns / iterations) / 1000.0)
    med = statistics.median(samples_us)
    return {
        "median_us": round(med, 2),
        "ops_per_sec": round(1_000_000.0 / med, 1),
    }


def _seed_cascade_batch(n_orgs: int, tags: list[S10BenchTag]) -> list[int]:
    S10BenchNote.objects.all().delete()
    S10BenchTask.objects.all().delete()
    S10BenchTeam.objects.all().delete()
    S10BenchOrg.tags.through.objects.all().delete()
    S10BenchOrg.objects.all().delete()

    orgs = S10BenchOrg.objects.bulk_create(
        [S10BenchOrg(name=f"Org_{i:04d}") for i in range(n_orgs)]
    )
    teams = S10BenchTeam.objects.bulk_create(
        [S10BenchTeam(org=o, name=f"Team_{j}") for o in orgs for j in range(3)]
    )
    S10BenchTask.objects.bulk_create(
        [S10BenchTask(team=t, title=f"Task_{k}") for t in teams for k in range(3)]
    )
    S10BenchNote.objects.bulk_create(
        [S10BenchNote(org=o, body=f"Note_{j}") for o in orgs for j in range(2)]
    )
    through = S10BenchOrg.tags.through
    through.objects.bulk_create(
        [through(s10benchorg_id=o.pk, s10benchtag_id=tg.pk) for o in orgs for tg in tags]
    )
    return [o.pk for o in orgs]


def measure_cascade_delete(n_orgs_per_round: int, rounds: int, tags: list[S10BenchTag], native: bool) -> tuple[dict, tuple]:
    samples_us = []
    first_result = None
    for r in range(rounds + 1):
        pks = _seed_cascade_batch(n_orgs_per_round, tags)
        _vacuum_pg()
        if native:
            with stochelo.patch_django():
                if r == 0:
                    stochelo.reset_telemetry()
                t0 = time.perf_counter_ns()
                for pk in pks:
                    res = S10BenchOrg.objects.filter(pk=pk).delete()
                    if first_result is None:
                        first_result = res
                elapsed_ns = time.perf_counter_ns() - t0
                if r == 0:
                    snap = stochelo.get_telemetry()
                    assert snap.native_executions == len(pks) and snap.fallback_executions == 0, snap
        else:
            t0 = time.perf_counter_ns()
            for pk in pks:
                res = S10BenchOrg.objects.filter(pk=pk).delete()
                if first_result is None:
                    first_result = res
            elapsed_ns = time.perf_counter_ns() - t0
        if r > 0:  # discard warmup round 0
            samples_us.append((elapsed_ns / len(pks)) / 1000.0)
    med = statistics.median(samples_us)
    return {
        "median_us": round(med, 2),
        "ops_per_sec": round(1_000_000.0 / med, 1),
    }, first_result


def main() -> None:
    _drop_tables()
    with connection.schema_editor() as editor:
        for m in (
            S10BenchMetric,
            S10BenchTag,
            S10BenchOrg,
            S10BenchTeam,
            S10BenchTask,
            S10BenchNote,
        ):
            editor.create_model(m)

    try:
        S10BenchMetric.objects.bulk_create(
            [
                S10BenchMetric(
                    dept=f"dept_{i % 8}",
                    name=f"  emp_{i:04d}_x  ",
                    salary=40000 + ((i * 17) % 60) * 1000,
                    bonus=(5000 + (i % 10) * 500) if i % 7 != 0 else None,
                    delta=((i % 21) - 10) * 100,
                )
                for i in range(400)
            ]
        )
        tags = S10BenchTag.objects.bulk_create([S10BenchTag(name="t1"), S10BenchTag(name="t2")])
        _vacuum_pg()

        is_sq = BACKEND == "sqlite"

        def run_window_rank_lag():
            return [
                (m.id, m.rn, m.rk, m.drk, m.prev_sal)
                for m in S10BenchMetric.objects.annotate(
                    rn=Window(RowNumber(), partition_by="dept", order_by=["salary", "id"]),
                    rk=Window(Rank(), partition_by="dept", order_by="salary"),
                    drk=Window(DenseRank(), partition_by="dept", order_by="salary"),
                    prev_sal=Window(
                        Lag("salary", offset=1, default=0),
                        partition_by="dept",
                        order_by=["salary", "id"],
                    ),
                )
                .order_by("dept", "salary", "id")[:100]
            ]

        def run_window_running_frame():
            return [
                (m.id, m.run_sum, m.dept_avg, m.first_sal)
                for m in S10BenchMetric.objects.annotate(
                    run_sum=Window(
                        Sum("salary"),
                        partition_by="dept",
                        order_by=["salary", "id"],
                        frame=RowRange(start=-2, end=0),
                    ),
                    dept_avg=Window(Avg("salary"), partition_by="dept"),
                    first_sal=Window(
                        FirstValue("salary"),
                        partition_by="dept",
                        order_by=["salary", "id"],
                    ),
                )
                .order_by("dept", "salary", "id")[:100]
            ]

        def run_ext_cast_greatest_least():
            return [
                (m.id, m.sal_str, m.hi, m.lo, m.abs_d)
                for m in S10BenchMetric.objects.annotate(
                    sal_str=Cast("salary", CharField(max_length=16)),
                    hi=Greatest("salary", "bonus"),
                    lo=Least("salary", Value(80000)),
                    abs_d=Abs("delta"),
                )
                .order_by("id")[:100]
            ]

        def run_ext_text_funcs():
            return [
                (m.id, m.tr, m.lf, m.rt, m.sb, m.rep)
                for m in S10BenchMetric.objects.annotate(
                    tr=Trim("name"),
                    lf=Left("name", 6),
                    rt=Right("name", 4),
                    sb=Substr("name", 3, 6),
                    rep=Replace("name", Value("_"), Value("-")),
                )
                .order_by("id")[:100]
            ]

        def run_update_ext_funcs():
            return S10BenchMetric.objects.filter(salary__gte=90000).update(
                delta=Abs("delta"),
                name=Replace("name", Value("z"), Value("z")),
            )

        def run_cascade_empty_short_circuit():
            return S10BenchOrg.objects.filter(pk__in=[]).delete()

        workloads = [
            ("window_row_number_rank_lag_100_rows", run_window_rank_lag, 140 if is_sq else 70, False),
            ("window_running_sum_avg_frame_100_rows", run_window_running_frame, 140 if is_sq else 70, False),
            ("ext_funcs_cast_greatest_least_100_rows", run_ext_cast_greatest_least, 180 if is_sq else 90, False),
            ("ext_funcs_text_trim_substr_replace_100_rows", run_ext_text_funcs, 160 if is_sq else 80, False),
            ("update_ext_funcs_targeted_rows", run_update_ext_funcs, 120 if is_sq else 40, True),
            ("cascade_delete_empty_short_circuit", run_cascade_empty_short_circuit, 500, False),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, fn, iters, is_write in workloads:
            if is_write:
                _vacuum_pg()
            stock_val = fn()
            stock_metrics = measure(fn, iters)

            if is_write:
                _vacuum_pg()
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                native_val = fn()
                snap = stochelo.get_telemetry()
                assert native_val == stock_val, name
                assert (
                    snap.native_executions >= 1 or snap.native_empty_short_circuits >= 1
                ) and snap.fallback_executions == 0, (name, snap)
                native_metrics = measure(fn, iters)

            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "stochelo_native": native_metrics,
                "speedup_x": round(stock_metrics["median_us"] / native_metrics["median_us"], 2),
            }

        # Multi-level cascade delete (1 Org -> 3 Teams -> 9 Tasks + 2 M2M rows + 2 SET_NULL Notes)
        n_orgs = 35 if is_sq else 20
        stock_casc_metrics, stock_casc_res = measure_cascade_delete(n_orgs, 5, tags, native=False)
        native_casc_metrics, native_casc_res = measure_cascade_delete(n_orgs, 5, tags, native=True)
        assert native_casc_res == stock_casc_res, (native_casc_res, stock_casc_res)
        results["workloads"]["cascade_delete_multilevel_m2m_set_null"] = {
            "django_stock": stock_casc_metrics,
            "stochelo_native": native_casc_metrics,
            "speedup_x": round(
                stock_casc_metrics["median_us"] / native_casc_metrics["median_us"], 2
            ),
        }

        out_path = Path(__file__).resolve().parent / f"results_windows_cascade_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        _drop_tables()


if __name__ == "__main__":
    main()
