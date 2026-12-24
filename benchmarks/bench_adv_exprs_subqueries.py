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
from django.db.models import Case, Exists, F, OuterRef, Subquery, Value, When
from django.db.models.functions import Concat, Length, Lower, NullIf, Upper
import stochelo


class S6BenchMember(models.Model):
    name = models.CharField(max_length=64)
    tag = models.CharField(max_length=32, null=True)
    points = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s6_bench_members"


class S6BenchEntry(models.Model):
    member = models.ForeignKey(S6BenchMember, on_delete=models.CASCADE, null=True)
    title = models.CharField(max_length=64)
    score = models.IntegerField(null=True)
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s6_bench_entries"


TABLES = [
    "stochelo_s6_bench_entries",
    "stochelo_s6_bench_members",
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
        editor.create_model(S6BenchMember)
        editor.create_model(S6BenchEntry)

    try:
        members = S6BenchMember.objects.bulk_create(
            [
                S6BenchMember(
                    name=f"Member_{i:04d}",
                    tag=f"tier_{i % 5}" if i % 7 != 0 else None,
                    points=(i * 13) % 120 if i % 11 != 0 else None,
                    active=(i % 4 != 0),
                )
                for i in range(400)
            ]
        )
        entries = []
        for idx, m in enumerate(members):
            if idx % 5 == 0:
                continue
            for j in range(4):
                entries.append(
                    S6BenchEntry(
                        member=m,
                        title=f"Entry_{idx:04d}_{j}",
                        score=((idx * 7 + j * 23) % 100) if (idx + j) % 9 != 0 else None,
                        published=((idx + j) % 3 != 0),
                    )
                )
        S6BenchEntry.objects.bulk_create(entries)
        _vacuum_pg()

        is_sq = BACKEND == "sqlite"

        def run_case_when():
            return [
                (m.id, m.tier_label)
                for m in S6BenchMember.objects.annotate(
                    tier_label=Case(
                        When(points__gte=80, then=Value("gold")),
                        When(points__gte=40, then=Value("silver")),
                        When(active=True, then=Value("bronze")),
                        default=Value("inactive"),
                    )
                )
                .order_by("id")[:100]
            ]

        def run_string_null_funcs():
            return [
                (m.id, m.display, m.name_len, m.nz_points)
                for m in S6BenchMember.objects.annotate(
                    display=Concat(Upper("name"), Value(" ("), Lower("tag"), Value(")")),
                    name_len=Length("name"),
                    nz_points=NullIf("points", Value(0)),
                )
                .order_by("id")[:100]
            ]

        def run_correlated_subquery():
            top_title = Subquery(
                S6BenchEntry.objects.filter(member_id=OuterRef("pk"), published=True)
                .order_by("-score", "id")
                .values("title")[:1]
            )
            return [
                (m.id, m.top_title)
                for m in S6BenchMember.objects.annotate(top_title=top_title).order_by("id")[:100]
            ]

        def run_filter_exists():
            high_entry = S6BenchEntry.objects.filter(
                member_id=OuterRef("pk"), published=True, score__gte=75
            )
            return [
                m.id for m in S6BenchMember.objects.filter(Exists(high_entry)).order_by("id")[:100]
            ]

        def run_filter_in_subquery():
            qual_members = S6BenchEntry.objects.filter(published=True, score__gte=50).values(
                "member_id"
            )
            return [
                m.id
                for m in S6BenchMember.objects.filter(id__in=qual_members).order_by("id")[:100]
            ]

        def run_empty_exists_short_circuit():
            return list(S6BenchMember.objects.filter(Exists(S6BenchEntry.objects.none())))

        def run_update_case_when():
            return S6BenchMember.objects.filter(active=True).update(
                points=Case(
                    When(points__gte=60, then=F("points")),
                    default=F("points"),
                )
            )

        workloads = [
            ("annotate_case_when_100_rows", run_case_when, 200 if is_sq else 100, False),
            ("annotate_string_null_funcs_100_rows", run_string_null_funcs, 180 if is_sq else 100, False),
            ("annotate_correlated_subquery_100_rows", run_correlated_subquery, 100 if is_sq else 50, False),
            ("filter_exists_correlated_100_rows", run_filter_exists, 120 if is_sq else 70, False),
            ("filter_in_subquery_100_rows", run_filter_in_subquery, 150 if is_sq else 80, False),
            ("filter_exists_empty_short_circuit", run_empty_exists_short_circuit, 500, False),
            ("update_case_when_300_rows", run_update_case_when, 120 if is_sq else 40, True),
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

        out_path = Path(__file__).resolve().parent / f"results_adv_exprs_subqueries_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        _drop_pg_tables()


if __name__ == "__main__":
    main()
