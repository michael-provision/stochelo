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
from django.db.models import Count
import stochelo


class S9BenchParent(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_bench_parents"


class S9BenchChild(models.Model):
    parent = models.ForeignKey(
        S9BenchParent, on_delete=models.CASCADE, null=True, related_name="children"
    )
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_bench_children"


class S9BenchTopic(models.Model):
    slug = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_bench_topics"


class S9BenchBook(models.Model):
    title = models.CharField(max_length=64)
    topics = models.ManyToManyField(S9BenchTopic, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_bench_books"


class S9BenchNumber(models.Model):
    num = models.IntegerField()
    other_num = models.IntegerField(default=0)
    tag = models.CharField(max_length=16, default="a")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_bench_numbers"


class S9BenchNumberProxy(S9BenchNumber):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-num"]


TABLES = [
    S9BenchBook.topics.through._meta.db_table,
    "stochelo_s9_bench_books",
    "stochelo_s9_bench_topics",
    "stochelo_s9_bench_children",
    "stochelo_s9_bench_parents",
    "stochelo_s9_bench_numbers",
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
        editor.create_model(S9BenchParent)
        editor.create_model(S9BenchChild)
        editor.create_model(S9BenchTopic)
        editor.create_model(S9BenchBook)
        editor.create_model(S9BenchNumber)

    try:
        parents = S9BenchParent.objects.bulk_create(
            [S9BenchParent(name=f"Parent_{i:04d}") for i in range(300)]
        )
        children = []
        for idx, p in enumerate(parents):
            if idx % 6 == 0:
                continue
            for j in range(3):
                children.append(
                    S9BenchChild(
                        parent=p,
                        score=((idx * 17 + j * 29) % 100) if (idx + j) % 8 != 0 else None,
                        active=((idx + j) % 3 != 0),
                    )
                )
        S9BenchChild.objects.bulk_create(children)

        topics = S9BenchTopic.objects.bulk_create(
            [S9BenchTopic(slug=f"topic_{i}") for i in range(12)]
        )
        books = S9BenchBook.objects.bulk_create(
            [S9BenchBook(title=f"Book_{i:04d}") for i in range(300)]
        )
        through_cls = S9BenchBook.topics.through
        links = []
        for idx, b in enumerate(books):
            if idx % 7 == 0:
                continue
            links.append(through_cls(s9benchbook_id=b.id, s9benchtopic_id=topics[idx % 12].id))
            links.append(
                through_cls(s9benchbook_id=b.id, s9benchtopic_id=topics[(idx + 3) % 12].id)
            )
        through_cls.objects.bulk_create(links)

        S9BenchNumber.objects.bulk_create(
            [
                S9BenchNumber(num=i, other_num=400 - i, tag=f"t{i % 5}")
                for i in range(400)
            ]
        )
        _vacuum_pg()

        is_sq = BACKEND == "sqlite"

        def run_antijoin_exclude():
            return [
                p.id
                for p in S9BenchParent.objects.exclude(
                    children__score__gte=80, children__active=True
                ).order_by("id")[:100]
            ]

        def run_m2m_filter():
            return [
                b.id
                for b in S9BenchBook.objects.filter(topics__slug="topic_0")
                .distinct()
                .order_by("id")[:100]
            ]

        def run_m2m_annotate_count():
            return [
                (b.id, b.n)
                for b in S9BenchBook.objects.annotate(n=Count("topics")).order_by("id")[:100]
            ]

        def run_m2m_values():
            return list(
                S9BenchBook.objects.order_by("id").values("id", "topics__slug")[:100]
            )

        def run_proxy_hydrate():
            return [
                (o.id, o.num)
                for o in S9BenchNumberProxy.objects.filter(num__lt=250)[:100]
            ]

        def run_combinator_union():
            q1 = S9BenchNumber.objects.filter(num__lt=80)
            q2 = S9BenchNumber.objects.filter(num__gte=320)
            return [o.num for o in q1.union(q2).order_by("-num")[:80]]

        def run_combinator_intersection_count():
            q1 = S9BenchNumber.objects.filter(num__lt=250)
            q2 = S9BenchNumber.objects.filter(num__gte=150)
            return q1.intersection(q2).count()

        def run_combinator_difference_values():
            q1 = S9BenchNumber.objects.filter(num__lt=200)
            q2 = S9BenchNumber.objects.filter(num__gte=100, num__lt=250)
            return list(
                q1.difference(q2).values_list("num", flat=True).order_by("num")[:80]
            )

        def run_combinator_empty_short_circuit():
            q = S9BenchNumber.objects.filter(id__in=[])
            return q.union(q).exists()

        workloads = [
            ("antijoin_exclude_rev_fk_100_rows", run_antijoin_exclude, 120 if is_sq else 60),
            ("m2m_filter_distinct_100_rows", run_m2m_filter, 200 if is_sq else 80),
            ("m2m_annotate_count_100_rows", run_m2m_annotate_count, 120 if is_sq else 60),
            ("m2m_values_two_hop_100_rows", run_m2m_values, 200 if is_sq else 80),
            ("proxy_model_filter_hydrate_100_rows", run_proxy_hydrate, 220 if is_sq else 100),
            ("combinator_union_order_slice_80_rows", run_combinator_union, 160 if is_sq else 80),
            ("combinator_intersection_count", run_combinator_intersection_count, 200 if is_sq else 80),
            ("combinator_difference_values_80_rows", run_combinator_difference_values, 180 if is_sq else 80),
            ("combinator_empty_short_circuit", run_combinator_empty_short_circuit, 500),
        ]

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

        out_path = Path(__file__).resolve().parent / f"results_rel_combinators_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        _drop_pg_tables()


if __name__ == "__main__":
    main()
