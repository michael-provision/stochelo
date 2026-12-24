import datetime
from decimal import Decimal
import json
from pathlib import Path
import statistics
import sys
import time
import uuid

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

from django.db import connection, models, transaction
from django.db.models import Avg, F, Max, Min, Sum
import stochelo


class S7BenchRecord(models.Model):
    code = models.CharField(max_length=32, unique=True)
    tag = models.CharField(max_length=32, null=True)
    notes = models.TextField(default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    recorded_on = models.DateField(null=True)
    recorded_at = models.DateTimeField(null=True)
    ext_id = models.UUIDField(null=True)
    payload = models.JSONField(null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s7_bench_records"
        get_latest_by = ("recorded_on", "id")


TABLES = [
    "stochelo_s7_bench_records",
]


def _drop_pg_tables() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _vacuum_pg() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'VACUUM FULL ANALYZE "{tbl}"')


def measure(fn, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(40, max(8, iterations // 10))):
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
    _drop_pg_tables()
    with connection.schema_editor() as editor:
        editor.create_model(S7BenchRecord)

    try:
        base_date = datetime.date(2025, 1, 1)
        base_dt = datetime.datetime(2025, 1, 1, 8, 0, 0)
        uuids = [uuid.UUID(int=i + 1) for i in range(400)]
        rows = [
            S7BenchRecord(
                code=f"REC_{i:04d}",
                tag=f"group_{i % 12}",
                notes=("wide_note_payload_" * 16) + str(i),
                amount=Decimal(f"{((i * 37) % 10000) / 100:.2f}") if i % 13 != 0 else None,
                recorded_on=base_date + datetime.timedelta(days=i),
                recorded_at=base_dt + datetime.timedelta(hours=i),
                ext_id=uuids[i],
                payload={"idx": i, "bucket": i % 12, "flags": [True, False]},
                score=(i * 17) % 100,
                active=(i % 3 != 0),
            )
            for i in range(400)
        ]
        created = S7BenchRecord.objects.bulk_create(rows)
        _vacuum_pg()

        sample_ids = [o.id for o in created[:100]]
        sample_obj = created[150]
        target_uuid_slice = uuids[10:210]
        cutoff_date = base_date + datetime.timedelta(days=50)
        is_sq = BACKEND == "sqlite"

        def run_rich_filter_order():
            return [
                (o.id, o.amount, o.recorded_on, o.ext_id)
                for o in S7BenchRecord.objects.filter(
                    amount__gte=Decimal("25.00"),
                    recorded_on__gte=cutoff_date,
                    ext_id__in=target_uuid_slice[:40],
                )
                .order_by("-amount", "id")[:100]
            ]

        def run_rich_aggregates():
            return S7BenchRecord.objects.aggregate(
                sum_amt=Sum("amount"),
                avg_amt=Avg("amount"),
                min_d=Min("recorded_on"),
                max_dt=Max("recorded_at"),
            )

        def run_only_narrow():
            return [
                (o.id, o.code, o.amount)
                for o in S7BenchRecord.objects.only("code", "amount").order_by("id")[:100]
            ]

        def run_in_bulk_100():
            m = S7BenchRecord.objects.in_bulk(sample_ids)
            return len(m), m[sample_ids[0]].code, m[sample_ids[-1]].code

        def run_in_bulk_empty():
            return S7BenchRecord.objects.filter(active=True).in_bulk([])

        def run_named_values_list():
            return [
                (r.id, r.code, r.amount, r.active)
                for r in S7BenchRecord.objects.order_by("id").values_list(
                    "id", "code", "amount", "active", named=True
                )[:100]
            ]

        def run_alias_filter_order():
            return [
                (o.id, o.code)
                for o in S7BenchRecord.objects.alias(double_score=F("score") * 2)
                .filter(double_score__gte=80)
                .order_by("-double_score", "id")[:100]
            ]

        def run_contains_and_latest():
            return (
                S7BenchRecord.objects.filter(active=True).contains(sample_obj),
                S7BenchRecord.objects.latest().code,
            )

        workloads = [
            ("rich_types_filter_order_100_rows", run_rich_filter_order, 160 if is_sq else 70),
            ("rich_types_sum_decimal_aggregates", run_rich_aggregates, 200 if is_sq else 100),
            ("only_narrow_projection_100_rows", run_only_narrow, 200 if is_sq else 90),
            ("in_bulk_100_rows", run_in_bulk_100, 120 if is_sq else 60),
            ("in_bulk_empty_zero_query", run_in_bulk_empty, 800),
            ("values_list_named_100_rows", run_named_values_list, 200 if is_sq else 100),
            ("alias_filter_order_100_rows", run_alias_filter_order, 140 if is_sq else 70),
            ("contains_and_latest", run_contains_and_latest, 250 if is_sq else 100),
        ]

        if BACKEND == "postgres":
            def run_pg_for_update():
                with transaction.atomic():
                    return [
                        o.id
                        for o in S7BenchRecord.objects.select_for_update(nowait=True)
                        .order_by("id")[:50]
                    ]

            def run_pg_distinct_on():
                return [
                    (o.tag, o.code, o.amount)
                    for o in S7BenchRecord.objects.order_by("tag", "-amount", "id").distinct("tag")
                ]

            workloads.append(("pg_select_for_update_nowait_50_rows", run_pg_for_update, 50))
            workloads.append(("pg_distinct_on_12_groups", run_pg_distinct_on, 80))

        results = {"backend": BACKEND, "workloads": {}}
        for name, fn, iters in workloads:
            stock_val = fn()
            stock_metrics = measure(fn, iters)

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

        out_path = Path(__file__).resolve().parent / f"results_rich_types_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        _drop_pg_tables()


if __name__ == "__main__":
    main()
