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

TABLE_NAME = "stochelo_s8_bench_rows"


class S8BenchRow(models.Model):
    code = models.CharField(max_length=64, unique=True)
    tag = models.CharField(max_length=64, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = TABLE_NAME


def measure(fn, iterations: int, rounds: int = 9) -> dict:
    for _ in range(min(30, max(12, iterations // 2))):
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


def make_seed_rows(n: int, prefix: str = "row") -> list[S8BenchRow]:
    return [
        S8BenchRow(
            code=f"{prefix}_{i:04d}",
            tag="x" if i % 2 == 0 else ("y" if i % 3 == 0 else None),
            score=(i % 100) if i % 7 != 0 else None,
            active=(i % 5 != 0),
        )
        for i in range(n)
    ]


def _run_bench(use_native: bool, run_once, iterations: int, expected_native: int = 1) -> dict:
    if use_native:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            run_once()
            snap = stochelo.get_telemetry()
            assert (
                snap.native_executions == expected_native and snap.fallback_executions == 0
            ), snap
            return measure(run_once, iterations)
    return measure(run_once, iterations)


def bench_bulk_update(use_native: bool, seed_objs: list[S8BenchRow], iterations: int) -> dict:
    targets = seed_objs[:200]
    for idx, obj in enumerate(targets):
        obj.score = idx * 3
        obj.tag = f"upd_{idx % 5}"

    def run_once():
        with transaction.atomic():
            cnt = S8BenchRow.objects.bulk_update(targets, ["score", "tag"])
            assert cnt == 200
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_bulk_create_ignore(use_native: bool, iterations: int) -> dict:
    def run_once():
        mixed = make_seed_rows(100, prefix="row") + make_seed_rows(100, prefix="ign_new")
        with transaction.atomic():
            res = S8BenchRow.objects.bulk_create(mixed, ignore_conflicts=True)
            assert len(res) == 200
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_bulk_create_upsert(use_native: bool, iterations: int) -> dict:
    def run_once():
        mixed = [
            S8BenchRow(code=f"row_{i:04d}", tag="upserted", score=i + 500, active=True)
            for i in range(100)
        ] + make_seed_rows(100, prefix="ups_new")
        with transaction.atomic():
            res = S8BenchRow.objects.bulk_create(
                mixed,
                update_conflicts=True,
                unique_fields=["code"],
                update_fields=["score", "tag"],
            )
            assert len(res) == 200 and res[-1].pk is not None
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_get_or_create_hit(use_native: bool, iterations: int) -> dict:
    def run_once():
        obj, created = S8BenchRow.objects.get_or_create(
            code="row_0042", defaults={"tag": "x", "score": 1}
        )
        assert not created and obj.pk is not None

    return _run_bench(use_native, run_once, iterations)


def bench_get_or_create_miss(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            obj, created = S8BenchRow.objects.get_or_create(
                code="goc_miss_unique", defaults={"tag": "new", "score": 77, "active": True}
            )
            assert created and obj.pk is not None
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_update_or_create_existing(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            obj, created = S8BenchRow.objects.update_or_create(
                code="row_0042", defaults={"score": 999, "tag": "uoc"}
            )
            assert not created and obj.score == 999
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_model_save_insert(use_native: bool, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            obj = S8BenchRow(code="save_ins_unique", tag="sv", score=12, active=True)
            obj.save()
            assert obj.pk is not None
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_model_save_update(use_native: bool, target: S8BenchRow, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            target.score = 777
            target.save()
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_model_save_update_fields(use_native: bool, target: S8BenchRow, iterations: int) -> dict:
    def run_once():
        with transaction.atomic():
            target.score = 888
            target.save(update_fields=["score"])
            transaction.set_rollback(True)

    return _run_bench(use_native, run_once, iterations)


def bench_model_refresh_from_db(use_native: bool, target: S8BenchRow, iterations: int) -> dict:
    def run_once():
        target.refresh_from_db()

    return _run_bench(use_native, run_once, iterations)


def main() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS "{TABLE_NAME}" CASCADE')

    with connection.schema_editor() as editor:
        editor.create_model(S8BenchRow)

    try:
        seed_objs = S8BenchRow.objects.bulk_create(make_seed_rows(300))
        target = S8BenchRow.objects.get(code="row_0042")

        is_sq = BACKEND == "sqlite"
        specs = [
            ("bulk_update_200_rows_2_fields", lambda n: bench_bulk_update(n, seed_objs, 40 if is_sq else 20)),
            ("bulk_create_ignore_conflicts_200", lambda n: bench_bulk_create_ignore(n, 40 if is_sq else 25)),
            ("bulk_create_update_conflicts_200", lambda n: bench_bulk_create_upsert(n, 40 if is_sq else 25)),
            ("get_or_create_existing_hit", lambda n: bench_get_or_create_hit(n, 400 if is_sq else 120)),
            ("get_or_create_create_miss", lambda n: bench_get_or_create_miss(n, 300 if is_sq else 100)),
            ("update_or_create_existing", lambda n: bench_update_or_create_existing(n, 300 if is_sq else 100)),
            ("model_save_insert", lambda n: bench_model_save_insert(n, 400 if is_sq else 120)),
            ("model_save_update_full", lambda n: bench_model_save_update(n, target, 400 if is_sq else 120)),
            ("model_save_update_fields", lambda n: bench_model_save_update_fields(n, target, 400 if is_sq else 120)),
            ("model_refresh_from_db", lambda n: bench_model_refresh_from_db(n, target, 500 if is_sq else 150)),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, runner in specs:
            if BACKEND == "postgres":
                with connection.cursor() as cur:
                    cur.execute(f'VACUUM FULL ANALYZE "{TABLE_NAME}"')
            stock = runner(False)
            if BACKEND == "postgres":
                with connection.cursor() as cur:
                    cur.execute(f'VACUUM FULL ANALYZE "{TABLE_NAME}"')
            native = runner(True)
            results["workloads"][name] = {
                "django_stock": stock,
                "stochelo_native": native,
                "speedup_x": round(stock["median_us"] / native["median_us"], 2),
            }

        out_path = Path(__file__).resolve().parent / f"results_upserts_writes_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        if BACKEND == "postgres":
            with connection.cursor() as cur:
                cur.execute(f'DROP TABLE IF EXISTS "{TABLE_NAME}" CASCADE')


if __name__ == "__main__":
    main()
