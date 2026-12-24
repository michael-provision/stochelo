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

from django.db import connection, models, transaction
import stochelo


class WriteBenchRow(models.Model):
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_write_bench_rows"


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(30, max(5, iterations // 10))):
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


def make_seed_rows(n: int) -> list[WriteBenchRow]:
    return [
        WriteBenchRow(
            name=f"row_{i:04d}",
            tag="x" if i % 2 == 0 else ("y" if i % 3 == 0 else None),
            score=(i % 100) if i % 7 != 0 else None,
            active=(i % 5 != 0),
        )
        for i in range(n)
    ]


def bench_create(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            obj = WriteBenchRow.objects.create(name="single", tag="x", score=42, active=True)
            assert obj.pk is not None
            transaction.set_rollback(True)

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_bulk_create(use_native: bool, batch_rows: int, iterations: int) -> dict:
    def run_once():
        objs = make_seed_rows(batch_rows)
        with transaction.atomic():
            res = WriteBenchRow.objects.bulk_create(objs)
            assert len(res) == batch_rows and res[-1].pk is not None
            transaction.set_rollback(True)

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_update(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            cnt = (
                WriteBenchRow.objects.filter(tag="x", score__gte=10)
                .exclude(active=False)
                .update(score=77)
            )
            assert cnt > 0
            transaction.set_rollback(True)

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_delete(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            cnt, _ = (
                WriteBenchRow.objects.filter(tag="x", score__gte=10)
                .exclude(active=False)
                .delete()
            )
            assert cnt > 0
            transaction.set_rollback(True)

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_empty_update(use_native: bool, iterations: int) -> dict:
    def run_once():
        assert WriteBenchRow.objects.filter(tag__in=[]).update(score=1) == 0

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_empty_short_circuits == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_empty_delete(use_native: bool, iterations: int) -> dict:
    def run_once():
        assert WriteBenchRow.objects.filter(tag__in=[]).delete() == (0, {})

    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert snap.native_empty_short_circuits == 1 and snap.fallback_executions == 0, snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def main() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_write_bench_rows" CASCADE')

    with connection.schema_editor() as editor:
        editor.create_model(WriteBenchRow)

    try:
        WriteBenchRow.objects.bulk_create(make_seed_rows(500))

        is_sq = BACKEND == "sqlite"
        specs = [
            ("create_single_model", lambda n: bench_create(n, 400 if is_sq else 120)),
            ("bulk_create_500_models", lambda n: bench_bulk_create(n, 500, 40 if is_sq else 25)),
            ("update_filtered_rows", lambda n: bench_update(n, 300 if is_sq else 100)),
            ("delete_filtered_rows", lambda n: bench_delete(n, 300 if is_sq else 100)),
            ("update_empty_in_short_circuit", lambda n: bench_empty_update(n, 2000)),
            ("delete_empty_in_short_circuit", lambda n: bench_empty_delete(n, 2000)),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, runner in specs:
            if BACKEND == "postgres":
                with connection.cursor() as cur:
                    cur.execute('VACUUM FULL ANALYZE "stochelo_write_bench_rows"')
            stock = runner(False)
            if BACKEND == "postgres":
                with connection.cursor() as cur:
                    cur.execute('VACUUM FULL ANALYZE "stochelo_write_bench_rows"')
            native = runner(True)
            results["workloads"][name] = {
                "django_stock": stock,
                "stochelo_native": native,
                "speedup_x": round(stock["median_us"] / native["median_us"], 2),
            }

        out_path = Path(__file__).resolve().parent / f"results_writes_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        if BACKEND == "postgres":
            with connection.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_write_bench_rows" CASCADE')


if __name__ == "__main__":
    main()
