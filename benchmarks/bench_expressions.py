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
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value
from django.db.models.functions import Coalesce
import stochelo


class ExprBenchMetric(models.Model):
    label = models.CharField(max_length=64)
    tag = models.CharField(max_length=32, null=True)
    score = models.IntegerField(null=True)
    bonus = models.IntegerField(null=True)
    base = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_expr_bench_metrics"


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(60, max(10, iterations // 10))):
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


def _vacuum_pg() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute('VACUUM FULL ANALYZE "stochelo_expr_bench_metrics"')


def main() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_expr_bench_metrics" CASCADE')

    with connection.schema_editor() as editor:
        editor.create_model(ExprBenchMetric)

    try:
        ExprBenchMetric.objects.bulk_create(
            [
                ExprBenchMetric(
                    label=f"m_{i:04d}",
                    tag=f"t{i % 10}" if i % 15 != 0 else None,
                    score=(i % 100) if i % 7 != 0 else None,
                    bonus=((i * 3) % 100) if i % 9 != 0 else None,
                    base=i % 50,
                    active=(i % 3 != 0),
                )
                for i in range(600)
            ]
        )
        _vacuum_pg()
        is_sq = BACKEND == "sqlite"

        read_workloads = [
            (
                "aggregate_multi_metric_600_rows",
                lambda: ExprBenchMetric.objects.aggregate(
                    total_rows=Count("*"),
                    distinct_tags=Count("tag", distinct=True),
                    active_rows=Count("id", filter=Q(active=True)),
                    sum_score=Sum("score"),
                    avg_score=Avg("score"),
                    min_score=Min("score"),
                    max_score=Max("score"),
                ),
                400 if is_sq else 150,
            ),
            (
                "group_by_having_order_by",
                lambda: list(
                    ExprBenchMetric.objects.values("tag")
                    .annotate(n=Count("id"), total=Sum("score"), avg_s=Avg("score"))
                    .filter(n__gt=20)
                    .order_by("-total")
                ),
                400 if is_sq else 150,
            ),
            (
                "annotate_exprs_hydrate_100_models",
                lambda: list(
                    ExprBenchMetric.objects.annotate(
                        total=F("score") + F("bonus"),
                        safe=Coalesce("score", Value(0)),
                    )
                    .filter(safe__gte=20)
                    .order_by("-safe", "id")[:100]
                ),
                200 if is_sq else 100,
            ),
            (
                "exclude_f_nullable_100_rows",
                lambda: list(
                    ExprBenchMetric.objects.exclude(score=F("bonus")).order_by("id")[:100]
                ),
                250 if is_sq else 120,
            ),
            (
                "empty_aggregate_short_circuit",
                lambda: ExprBenchMetric.objects.none().aggregate(
                    n=Count("id"),
                    s=Sum("score", default=0),
                    a=Avg("score"),
                ),
                1500 if is_sq else 1500,
            ),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, fn, iters in read_workloads:
            stock_val = fn()
            stock_metrics = measure(fn, iters)

            with stochelo.patch_django():
                stochelo.reset_telemetry()
                native_val = fn()
                snap = stochelo.get_telemetry()
                assert snap.native_executions == 1 and snap.fallback_executions == 0, (name, snap)
                if isinstance(stock_val, list) and stock_val and isinstance(stock_val[0], ExprBenchMetric):
                    if name == "annotate_exprs_hydrate_100_models":
                        assert [(o.id, o.total, o.safe) for o in native_val] == [
                            (o.id, o.total, o.safe) for o in stock_val
                        ]
                    else:
                        assert [(o.id, o.score, o.bonus) for o in native_val] == [
                            (o.id, o.score, o.bonus) for o in stock_val
                        ]
                else:
                    assert native_val == stock_val
                native_metrics = measure(fn, iters)

            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "stochelo_native": native_metrics,
                "speedup_x": round(stock_metrics["median_us"] / native_metrics["median_us"], 2),
            }

        # Update with F() arithmetic benchmark (reset + VACUUM FULL ANALYZE between engines)
        update_iters = 300 if is_sq else 100
        update_fn = lambda: ExprBenchMetric.objects.filter(tag="t0").update(base=F("base") + 1)

        ExprBenchMetric.objects.filter(tag="t0").update(base=0)
        _vacuum_pg()
        stock_cnt = update_fn()
        stock_upd_metrics = measure(update_fn, update_iters)

        ExprBenchMetric.objects.filter(tag="t0").update(base=0)
        _vacuum_pg()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native_cnt = update_fn()
            snap = stochelo.get_telemetry()
            assert native_cnt == stock_cnt
            assert snap.native_executions == 1 and snap.fallback_executions == 0, snap
            native_upd_metrics = measure(update_fn, update_iters)

        results["workloads"]["update_f_arithmetic_60_rows"] = {
            "django_stock": stock_upd_metrics,
            "stochelo_native": native_upd_metrics,
            "speedup_x": round(
                stock_upd_metrics["median_us"] / native_upd_metrics["median_us"], 2
            ),
        }

        out_path = Path(__file__).resolve().parent / f"results_expressions_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        if BACKEND == "postgres":
            with connection.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_expr_bench_metrics" CASCADE')


if __name__ == "__main__":
    main()
