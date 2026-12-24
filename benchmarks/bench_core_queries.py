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
from django.db.models import Q
import stochelo


class BenchRecord(models.Model):
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bench_records"


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(100, max(10, iterations // 10))):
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


def main() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_bench_records" CASCADE')

    with connection.schema_editor() as editor:
        editor.create_model(BenchRecord)

    try:
        BenchRecord.objects.bulk_create(
            [
                BenchRecord(
                    name=f"record_{i:04d}",
                    tag="x" if i % 2 == 0 else ("y" if i % 3 == 0 else None),
                    score=(i % 100) if i % 7 != 0 else None,
                    active=(i % 5 != 0),
                )
                for i in range(500)
            ]
        )
        sample_pk = BenchRecord.objects.order_by("id").first().pk

        workloads = [
            (
                "filter_exclude_order_100_models",
                lambda: list(
                    BenchRecord.objects.filter(tag="x", score__gte=10)
                    .exclude(active=False)
                    .order_by("-score", "name")[:100]
                ),
                300 if BACKEND == "sqlite" else 150,
            ),
            (
                "complex_q_values_list_flat_100",
                lambda: list(
                    BenchRecord.objects.filter(Q(tag="x") | Q(score__gte=50))
                    .exclude(tag=None)
                    .order_by("id")
                    .values_list("name", flat=True)[:100]
                ),
                400 if BACKEND == "sqlite" else 150,
            ),
            (
                "get_by_pk_single_model",
                lambda: BenchRecord.objects.get(pk=sample_pk),
                1000 if BACKEND == "sqlite" else 300,
            ),
            (
                "count_filtered",
                lambda: BenchRecord.objects.filter(tag="x", score__gte=10).exclude(active=False).count(),
                1000 if BACKEND == "sqlite" else 300,
            ),
            (
                "exists_filtered",
                lambda: BenchRecord.objects.filter(tag="x", score__gte=50).exists(),
                1000 if BACKEND == "sqlite" else 300,
            ),
            (
                "empty_in_short_circuit",
                lambda: list(BenchRecord.objects.filter(tag__in=[])),
                2000,
            ),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, fn, iters in workloads:
            stock_val = fn()
            stock_metrics = measure(fn, iters)

            with stochelo.patch_django():
                stochelo.reset_telemetry()
                native_val = fn()
                snap = stochelo.get_telemetry()
                assert snap.native_executions == 1 and snap.fallback_executions == 0, (name, snap)
                if isinstance(stock_val, list) and stock_val and isinstance(stock_val[0], BenchRecord):
                    assert [(o.id, o.name, o.tag, o.score, o.active) for o in native_val] == [
                        (o.id, o.name, o.tag, o.score, o.active) for o in stock_val
                    ]
                elif isinstance(stock_val, BenchRecord):
                    assert native_val.id == stock_val.id and native_val.name == stock_val.name
                else:
                    assert native_val == stock_val
                native_metrics = measure(fn, iters)

            speedup = round(stock_metrics["median_us"] / native_metrics["median_us"], 2)
            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "strangler_native": native_metrics,
                "speedup_x": speedup,
            }

        out_path = Path(__file__).resolve().parent / f"results_core_queries_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        if BACKEND == "postgres":
            with connection.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_bench_records" CASCADE')


if __name__ == "__main__":
    main()
