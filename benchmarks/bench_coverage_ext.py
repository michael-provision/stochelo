import datetime
from decimal import Decimal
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
    USE_TZ=False,
)
django.setup()

from django.db import connection, models
from django.db.models import BooleanField, ExpressionWrapper, Q, Sum
from django.db.models.functions import ExtractHour, ExtractMonth, ExtractYear, TruncDate
import stochelo


class S12BenchEvent(models.Model):
    title = models.CharField(max_length=64)
    bucket = models.CharField(max_length=16)
    event_date = models.DateField()
    event_dt = models.DateTimeField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payload = models.JSONField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_bench_events"
        ordering = ["id"]


class S12BenchPlace(models.Model):
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_bench_places"
        ordering = ["id"]


class S12BenchRestaurant(S12BenchPlace):
    serves_hot_dogs = models.BooleanField(default=False)
    rating = models.IntegerField(default=4)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s12_bench_restaurants"
        ordering = ["s12benchplace_ptr_id"]


BENCH_MODELS = [S12BenchEvent, S12BenchPlace, S12BenchRestaurant]
BENCH_TABLES = [m._meta.db_table for m in BENCH_MODELS]


def _drop_tables() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in reversed(BENCH_TABLES):
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _analyze_pg() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in BENCH_TABLES:
                cur.execute(f'ANALYZE "{tbl}"')


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(25, max(5, iterations // 10))):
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


def _seed_data() -> None:
    base_date = datetime.date(2022, 1, 1)
    events = []
    for i in range(400):
        d = base_date + datetime.timedelta(days=i * 3)
        dt = datetime.datetime(d.year, d.month, d.day, i % 24, (i * 7) % 60, (i * 13) % 60)
        events.append(
            S12BenchEvent(
                title=f"{'Alpha' if i % 4 == 0 else 'Beta'}-{i:04d}",
                bucket=f"b{i % 10}",
                event_date=d,
                event_dt=dt,
                amount=Decimal(f"{(i % 50) + 10}.25"),
                payload={
                    "kind": "pro" if i % 3 == 0 else "std",
                    "meta": {"tier": i % 5, "active": (i % 2 == 0)},
                    "tags": [f"t{i % 4}", "all"],
                },
            )
        )
    S12BenchEvent.objects.bulk_create(events)

    cities = ["Amsterdam", "Rotterdam", "Utrecht", "Delft"]
    for i in range(250):
        S12BenchRestaurant.objects.create(
            name=f"Bistro_{i:03d}",
            city=cities[i % len(cities)],
            serves_hot_dogs=(i % 2 == 0),
            rating=(i % 5) + 1,
        )


def main() -> None:
    _drop_tables()
    try:
        with connection.schema_editor() as se:
            for m in BENCH_MODELS:
                se.create_model(m)
        _seed_data()
        _analyze_pg()

        workloads = [
            (
                "datetime_extract_and_year_filter_100_rows",
                120 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchEvent.objects.filter(event_date__year=2023)
                    .annotate(
                        y=ExtractYear("event_dt"),
                        m=ExtractMonth("event_dt"),
                        h=ExtractHour("event_dt"),
                        td=TruncDate("event_dt"),
                    )
                    .order_by("id")[:100]
                ),
            ),
            (
                "regex_iregex_filter_100_rows",
                150 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchEvent.objects.filter(title__iregex=r"^alpha-0[0-9]{3}$").order_by("id")[:100]
                ),
            ),
            (
                "json_nested_path_and_has_key_100_rows",
                150 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchEvent.objects.filter(
                        payload__meta__tier__gte=2,
                        payload__tags__0="t0",
                        payload__has_key="kind",
                    ).order_by("id")[:100]
                ),
            ),
            (
                "mti_child_filter_and_hydrate_100_rows",
                150 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchRestaurant.objects.filter(city="Amsterdam", rating__gte=2).order_by("name")[:100]
                ),
            ),
            (
                "iterator_chunk_size_50_over_400_rows",
                80 if BACKEND == "sqlite" else 50,
                lambda: list(S12BenchEvent.objects.order_by("id").iterator(chunk_size=50)),
            ),
            (
                "expr_wrapper_q_annotate_100_rows",
                150 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchEvent.objects.annotate(
                        is_alpha=ExpressionWrapper(
                            Q(bucket="b0") | Q(bucket="b1"), output_field=BooleanField()
                        )
                    ).order_by("id")[:100]
                ),
            ),
            (
                "decimal_having_group_by_sum",
                150 if BACKEND == "sqlite" else 80,
                lambda: list(
                    S12BenchEvent.objects.values("bucket")
                    .annotate(total=Sum("amount"))
                    .filter(total__gt=Decimal("1000.00"))
                    .order_by("-total")
                ),
            ),
        ]

        results = {"backend": BACKEND, "workloads": {}}
        for name, iters, fn in workloads:
            stock_sample = fn()
            stock_stats = measure(fn, iters)

            with stochelo.patch_django():
                stochelo.reset_telemetry()
                native_sample = fn()
                snap = stochelo.get_telemetry()
                assert snap.native_executions >= 1 and snap.fallback_executions == 0, (
                    f"workload {name} fell back: {snap}"
                )
                assert len(native_sample) == len(stock_sample), f"mismatch on {name}"
                native_stats = measure(fn, iters)

            speedup = round(stock_stats["median_us"] / native_stats["median_us"], 2)
            results["workloads"][name] = {
                "django_stock": stock_stats,
                "stochelo_native": native_stats,
                "speedup_x": speedup,
            }
            print(
                f"[{BACKEND:8s}] {name:44s} "
                f"stock={stock_stats['median_us']:8.2f}us "
                f"native={native_stats['median_us']:8.2f}us "
                f"speedup={speedup:5.2f}x"
            )

        out_path = Path(__file__).resolve().parent / f"results_coverage_ext_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(f"Wrote {out_path}")
    finally:
        _drop_tables()


if __name__ == "__main__":
    main()
