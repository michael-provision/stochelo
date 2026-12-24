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
from django.db.models import Count, Prefetch, Sum
import stochelo


class MhBenchCountry(models.Model):
    code = models.CharField(max_length=8)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_countries"


class MhBenchHouse(models.Model):
    name = models.CharField(max_length=64)
    country = models.ForeignKey(MhBenchCountry, on_delete=models.CASCADE, null=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_houses"


class MhBenchWriter(models.Model):
    name = models.CharField(max_length=64)
    house = models.ForeignKey(MhBenchHouse, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_writers"


class MhBenchBio(models.Model):
    writer = models.OneToOneField(MhBenchWriter, on_delete=models.CASCADE, related_name="bio")
    summary = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_bios"


class MhBenchTopic(models.Model):
    slug = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_topics"


class MhBenchNovel(models.Model):
    title = models.CharField(max_length=64)
    pages = models.IntegerField(default=100)
    published = models.BooleanField(default=True)
    writer = models.ForeignKey(
        MhBenchWriter, on_delete=models.SET_NULL, null=True, related_name="novels"
    )
    topics = models.ManyToManyField(MhBenchTopic, related_name="novels")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_mh_bench_novels"


TABLES = [
    "stochelo_mh_bench_novels_topics",
    "stochelo_mh_bench_novels",
    "stochelo_mh_bench_topics",
    "stochelo_mh_bench_bios",
    "stochelo_mh_bench_writers",
    "stochelo_mh_bench_houses",
    "stochelo_mh_bench_countries",
]


def _drop_pg_tables() -> None:
    if BACKEND == "postgres":
        with connection.cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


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
        for mdl in (
            MhBenchCountry,
            MhBenchHouse,
            MhBenchWriter,
            MhBenchBio,
            MhBenchTopic,
            MhBenchNovel,
        ):
            editor.create_model(mdl)

    try:
        countries = MhBenchCountry.objects.bulk_create(
            [MhBenchCountry(code=f"C{i}", name=f"Country_{i}") for i in range(6)]
        )
        houses = MhBenchHouse.objects.bulk_create(
            [
                MhBenchHouse(name=f"House_{i}", country=countries[i % len(countries)])
                for i in range(15)
            ]
        )
        writers = MhBenchWriter.objects.bulk_create(
            [
                MhBenchWriter(
                    name=f"Writer_{i:03d}",
                    house=houses[i % len(houses)] if i % 6 != 0 else None,
                )
                for i in range(60)
            ]
        )
        MhBenchBio.objects.bulk_create(
            [
                MhBenchBio(writer=writers[i], summary=f"Bio_{i:03d}")
                for i in range(len(writers))
                if i % 4 != 0
            ]
        )
        topics = MhBenchTopic.objects.bulk_create(
            [MhBenchTopic(slug=f"topic_{i:02d}") for i in range(20)]
        )
        novels = MhBenchNovel.objects.bulk_create(
            [
                MhBenchNovel(
                    title=f"Novel_{i:04d}",
                    pages=100 + (i % 400),
                    published=(i % 3 != 0),
                    writer=writers[i % len(writers)] if i % 10 != 0 else None,
                )
                for i in range(600)
            ]
        )
        through = MhBenchNovel.topics.through
        through_rows = []
        for idx, novel in enumerate(novels):
            for offset in range(3):
                through_rows.append(
                    through(
                        mhbenchnovel_id=novel.pk,
                        mhbenchtopic_id=topics[(idx + offset) % len(topics)].pk,
                    )
                )
        through.objects.bulk_create(through_rows)

        if BACKEND == "postgres":
            with connection.cursor() as cur:
                for tbl in reversed(TABLES):
                    cur.execute(f'VACUUM ANALYZE "{tbl}"')

        is_sq = BACKEND == "sqlite"

        def run_prefetch_rev_fk():
            ws = list(MhBenchWriter.objects.prefetch_related("novels").order_by("id"))
            return [(w.id, len(list(w.novels.all()))) for w in ws]

        def run_prefetch_m2m():
            ns = list(MhBenchNovel.objects.prefetch_related("topics").order_by("id")[:100])
            return [(n.id, len(list(n.topics.all()))) for n in ns]

        def run_prefetch_custom_to_attr():
            ws = list(
                MhBenchWriter.objects.prefetch_related(
                    Prefetch(
                        "novels",
                        queryset=MhBenchNovel.objects.filter(published=True).order_by("-pages"),
                        to_attr="pub_novels",
                    )
                ).order_by("id")
            )
            return [(w.id, len(w.pub_novels)) for w in ws]

        workloads = [
            (
                "select_related_3hop_100_rows_400_models",
                lambda: [
                    (
                        n.id,
                        n.writer.name if n.writer else None,
                        n.writer.house.country.code if (n.writer and n.writer.house) else None,
                    )
                    for n in MhBenchNovel.objects.select_related("writer__house__country")
                    .order_by("id")[:100]
                ],
                150 if is_sq else 80,
            ),
            (
                "exclude_3hop_nullable_100_rows",
                lambda: [
                    n.id
                    for n in MhBenchNovel.objects.exclude(writer__house__country__code="C0")
                    .order_by("id")[:100]
                ],
                200 if is_sq else 100,
            ),
            (
                "reverse_o2o_select_related_60_rows",
                lambda: [
                    (w.id, getattr(w._state.fields_cache.get("bio"), "summary", None))
                    for w in MhBenchWriter.objects.select_related("bio").order_by("id")
                ],
                250 if is_sq else 120,
            ),
            (
                "reverse_fk_model_annotate_group_having",
                lambda: [
                    (w.id, w.n, w.total_pages)
                    for w in MhBenchWriter.objects.annotate(
                        n=Count("novels"),
                        total_pages=Sum("novels__pages"),
                    )
                    .filter(n__gte=1)
                    .order_by("-total_pages", "id")
                ],
                250 if is_sq else 100,
            ),
            (
                "prefetch_rev_fk_60_parents_540_children",
                run_prefetch_rev_fk,
                80 if is_sq else 50,
            ),
            (
                "prefetch_m2m_100_novels_300_topics",
                run_prefetch_m2m,
                100 if is_sq else 60,
            ),
            (
                "prefetch_custom_to_attr_60_parents",
                run_prefetch_custom_to_attr,
                100 if is_sq else 60,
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
                assert native_val == stock_val, name
                assert snap.native_executions >= 1 and snap.fallback_executions == 0, (name, snap)
                native_metrics = measure(fn, iters)

            results["workloads"][name] = {
                "django_stock": stock_metrics,
                "stochelo_native": native_metrics,
                "speedup_x": round(stock_metrics["median_us"] / native_metrics["median_us"], 2),
            }

        out_path = Path(__file__).resolve().parent / f"results_multihop_prefetch_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        _drop_pg_tables()


if __name__ == "__main__":
    main()
