import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

BACKEND = sys.argv[1] if len(sys.argv) > 1 else "sqlite"

_TEMP_DIR = None
if BACKEND == "postgres":
    db_cfg = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": "localhost",
        "PORT": "5432",
    }
else:
    _TEMP_DIR = tempfile.TemporaryDirectory(prefix="stochelo_s11_bench_")
    db_cfg = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(Path(_TEMP_DIR.name) / "bench.sqlite3"),
    }

settings.configure(
    DATABASES={"default": db_cfg},
    INSTALLED_APPS=["django.contrib.contenttypes"],
    USE_TZ=False,
)
django.setup()

from django.db import connection, models
from django.db.models import Avg, Count, Max, Min, Sum
import stochelo


class S11BenchOrg(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32)
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_bench_org"


class S11BenchMember(models.Model):
    org = models.ForeignKey(S11BenchOrg, on_delete=models.CASCADE)
    name = models.CharField(max_length=64)
    tier = models.CharField(max_length=16)
    score = models.IntegerField()
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_bench_member"


class S11BenchItem(models.Model):
    member = models.ForeignKey(S11BenchMember, on_delete=models.CASCADE)
    title = models.CharField(max_length=64)
    category = models.CharField(max_length=32)
    points = models.IntegerField()
    weight = models.FloatField()
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_bench_item"


TABLES = [
    "stochelo_s11_bench_item",
    "stochelo_s11_bench_member",
    "stochelo_s11_bench_org",
]


def _drop_pg_tables() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _vacuum_pg() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in reversed(TABLES):
                cur.execute(f'VACUUM FULL ANALYZE "{tbl}"')


def measure_three_way(fn, iterations: int, rounds: int = 9) -> tuple[dict, dict, dict]:
    warmup = min(40, max(8, iterations // 10))
    for _ in range(warmup):
        fn()
    with stochelo.patch_django():
        stochelo.disable_direct_driver()
        for _ in range(warmup):
            fn()
        stochelo.enable_direct_driver()
        for _ in range(warmup):
            fn()
        stochelo.disable_direct_driver()

    stock_samples: list[float] = []
    dbapi_samples: list[float] = []
    wire_samples: list[float] = []

    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        stock_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)

        with stochelo.patch_django():
            stochelo.disable_direct_driver()
            t0 = time.perf_counter_ns()
            for _ in range(iterations):
                fn()
            dbapi_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)

            stochelo.enable_direct_driver()
            t0 = time.perf_counter_ns()
            for _ in range(iterations):
                fn()
            wire_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)
            stochelo.disable_direct_driver()

    def _summarize(samples: list[float]) -> dict:
        med = statistics.median(samples)
        return {
            "median_us": round(med, 2),
            "ops_per_sec": round(1_000_000.0 / med, 1),
        }

    return _summarize(stock_samples), _summarize(dbapi_samples), _summarize(wire_samples)


def main() -> None:
    _drop_pg_tables()
    with connection.schema_editor() as editor:
        editor.create_model(S11BenchOrg)
        editor.create_model(S11BenchMember)
        editor.create_model(S11BenchItem)

    try:
        orgs = S11BenchOrg.objects.bulk_create(
            [
                S11BenchOrg(
                    name=f"Org_{i:02d}",
                    region=f"region_{i % 4}",
                    verified=(i % 3 != 0),
                )
                for i in range(20)
            ]
        )
        members = S11BenchMember.objects.bulk_create(
            [
                S11BenchMember(
                    org=orgs[i % len(orgs)],
                    name=f"Member_{i:03d}",
                    tier=("gold" if i % 3 == 0 else "silver"),
                    score=(i * 17) % 100,
                    active=(i % 4 != 0),
                )
                for i in range(120)
            ]
        )
        items = S11BenchItem.objects.bulk_create(
            [
                S11BenchItem(
                    member=members[i % len(members)],
                    title=f"Item_{i:04d}",
                    category=f"cat_{i % 8}",
                    points=(i * 13) % 200,
                    weight=round(((i % 50) + 1) * 0.25, 2),
                    published=(i % 5 != 0),
                )
                for i in range(600)
            ]
        )
        target_pk = items[250].id
        _vacuum_pg()

        is_sq = BACKEND == "sqlite"

        def run_select_models_100():
            return [
                (x.id, x.title, x.points, x.weight, x.published)
                for x in S11BenchItem.objects.filter(published=True).order_by("id")[:100]
            ]

        def run_select_models_500():
            return [
                (x.id, x.title, x.points, x.weight, x.published)
                for x in S11BenchItem.objects.filter(points__gte=10).order_by("id")[:500]
            ]

        def run_select_related_100():
            return [
                (x.id, x.member.name, x.member.org.name)
                for x in S11BenchItem.objects.select_related("member", "member__org")
                .filter(published=True)
                .order_by("id")[:100]
            ]

        def run_values_list_flat_100():
            return list(
                S11BenchItem.objects.filter(published=True)
                .order_by("id")
                .values_list("title", flat=True)[:100]
            )

        def run_get_pk():
            x = S11BenchItem.objects.get(pk=target_pk)
            return (x.id, x.title, x.points, x.published)

        def run_count():
            return S11BenchItem.objects.filter(published=True, points__gte=50).count()

        def run_exists():
            return S11BenchItem.objects.filter(published=True, points__gte=150).exists()

        def run_aggregate():
            return S11BenchItem.objects.filter(published=True).aggregate(
                n=Count("id"),
                total_points=Sum("points"),
                avg_points=Avg("points"),
                min_points=Min("points"),
                max_weight=Max("weight"),
            )

        workloads = [
            ("select_models_100_rows", run_select_models_100, 300 if is_sq else 150),
            ("select_models_500_rows", run_select_models_500, 80 if is_sq else 50),
            ("select_related_100_rows_300_models", run_select_related_100, 150 if is_sq else 80),
            ("values_list_flat_100_rows", run_values_list_flat_100, 400 if is_sq else 200),
            ("get_by_pk", run_get_pk, 600 if is_sq else 250),
            ("count_filtered", run_count, 600 if is_sq else 250),
            ("exists_filtered", run_exists, 600 if is_sq else 250),
            ("aggregate_multi", run_aggregate, 500 if is_sq else 200),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, fn, iters in workloads:
            stock_val = fn()

            with stochelo.patch_django():
                stochelo.disable_direct_driver()
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                dbapi_val = fn()
                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
                assert dbapi_val == stock_val, (name, "dbapi mismatch")
                assert snap.native_executions >= 1 and snap.fallback_executions == 0, (name, snap)
                assert wsnap.direct_wire_executions == 0, (name, wsnap)

            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                wire_val = fn()
                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
                assert wire_val == stock_val, (name, "wire mismatch")
                assert snap.native_executions >= 1 and snap.fallback_executions == 0, (name, snap)
                assert wsnap.direct_wire_executions >= 1 and wsnap.direct_wire_fallbacks == 0, (
                    name,
                    wsnap,
                )

            stock_metrics, dbapi_metrics, wire_metrics = measure_three_way(fn, iters)

            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "stochelo_dbapi": dbapi_metrics,
                "stochelo_direct_wire": wire_metrics,
                "dbapi_vs_stock_x": round(
                    stock_metrics["median_us"] / dbapi_metrics["median_us"], 2
                ),
                "wire_vs_stock_x": round(
                    stock_metrics["median_us"] / wire_metrics["median_us"], 2
                ),
                "wire_vs_dbapi_x": round(
                    dbapi_metrics["median_us"] / wire_metrics["median_us"], 2
                ),
            }

        out_path = Path(__file__).resolve().parent / f"results_wire_driver_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        stochelo.close_direct_connections()
        _drop_pg_tables()
        if _TEMP_DIR is not None:
            connection.close()
            _TEMP_DIR.cleanup()


if __name__ == "__main__":
    main()
