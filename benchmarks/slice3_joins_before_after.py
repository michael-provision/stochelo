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
import stochelo


class JoinBenchAuthor(models.Model):
    name = models.CharField(max_length=100)
    country = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_join_bench_authors"


class JoinBenchPublisher(models.Model):
    name = models.CharField(max_length=100)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_join_bench_publishers"


class JoinBenchBook(models.Model):
    title = models.CharField(max_length=100)
    score = models.IntegerField(null=True)
    author = models.ForeignKey(JoinBenchAuthor, on_delete=models.SET_NULL, null=True)
    publisher = models.ForeignKey(JoinBenchPublisher, on_delete=models.CASCADE, null=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_join_bench_books"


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


def main() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_books" CASCADE')
            cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_authors" CASCADE')
            cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_publishers" CASCADE')

    with connection.schema_editor() as editor:
        editor.create_model(JoinBenchAuthor)
        editor.create_model(JoinBenchPublisher)
        editor.create_model(JoinBenchBook)

    try:
        authors = JoinBenchAuthor.objects.bulk_create(
            [
                JoinBenchAuthor(
                    name=f"Author_{i:03d}",
                    country="UK" if i % 2 == 0 else ("NL" if i % 3 == 0 else None),
                )
                for i in range(40)
            ]
        )
        publishers = JoinBenchPublisher.objects.bulk_create(
            [
                JoinBenchPublisher(name=f"Pub_{i:02d}", active=(i % 4 != 0))
                for i in range(10)
            ]
        )
        JoinBenchBook.objects.bulk_create(
            [
                JoinBenchBook(
                    title=f"Book_{i:04d}",
                    score=i % 100,
                    author=authors[i % len(authors)] if i % 5 != 0 else None,
                    publisher=publishers[i % len(publishers)],
                )
                for i in range(600)
            ]
        )
        sample_pk = JoinBenchBook.objects.filter(author__isnull=False).order_by("id").first().pk
        is_sq = BACKEND == "sqlite"

        workloads = [
            (
                "select_related_2_fks_100_rows_300_models",
                lambda: list(
                    JoinBenchBook.objects.select_related("author", "publisher")
                    .filter(author__country="UK")
                    .order_by("-id")[:100]
                ),
                200 if is_sq else 100,
            ),
            (
                "exclude_nullable_fk_order_by_fk_100_rows",
                lambda: list(
                    JoinBenchBook.objects.exclude(author__name="Author_000")
                    .order_by("author__name", "id")[:100]
                ),
                200 if is_sq else 100,
            ),
            (
                "select_related_get_single_pk",
                lambda: JoinBenchBook.objects.select_related("author", "publisher").get(
                    pk=sample_pk
                ),
                600 if is_sq else 200,
            ),
            (
                "joined_values_100_rows",
                lambda: list(
                    JoinBenchBook.objects.filter(publisher__active=True)
                    .order_by("id")
                    .values("title", "author__name", "publisher__name")[:100]
                ),
                300 if is_sq else 120,
            ),
            (
                "joined_count_filtered",
                lambda: JoinBenchBook.objects.filter(author__country="UK")
                .exclude(publisher__active=False)
                .count(),
                500 if is_sq else 200,
            ),
            (
                "joined_exists_filtered",
                lambda: JoinBenchBook.objects.filter(author__country="NL").exists(),
                600 if is_sq else 200,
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
                if isinstance(stock_val, list) and stock_val and isinstance(stock_val[0], JoinBenchBook):
                    assert [
                        (o.id, o.title, o.author_id, o.publisher_id) for o in native_val
                    ] == [(o.id, o.title, o.author_id, o.publisher_id) for o in stock_val]
                    if name.startswith("select_related"):
                        assert [
                            (o.author.name if o.author else None, o.publisher.name)
                            for o in native_val
                        ] == [
                            (o.author.name if o.author else None, o.publisher.name)
                            for o in stock_val
                        ]
                elif isinstance(stock_val, JoinBenchBook):
                    assert (
                        native_val.id == stock_val.id
                        and native_val.author.name == stock_val.author.name
                        and native_val.publisher.name == stock_val.publisher.name
                    )
                else:
                    assert native_val == stock_val
                native_metrics = measure(fn, iters)

            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "stochelo_native": native_metrics,
                "speedup_x": round(stock_metrics["median_us"] / native_metrics["median_us"], 2),
            }

        out_path = Path(__file__).resolve().parent / f"slice3_results_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        if BACKEND == "postgres":
            with connection.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_books" CASCADE')
                cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_authors" CASCADE')
                cur.execute('DROP TABLE IF EXISTS "stochelo_join_bench_publishers" CASCADE')


if __name__ == "__main__":
    main()
