import asyncio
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
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": "localhost",
            "PORT": "5432",
        },
        "unified": {
            "ENGINE": "stochelo.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": "localhost",
            "PORT": "5432",
        },
    }
else:
    _TEMP_DIR = tempfile.TemporaryDirectory(prefix="stochelo_s13_bench_")
    db_file = str(Path(_TEMP_DIR.name) / "bench_s13.sqlite3")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_file,
        },
        "unified": {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": db_file,
        },
        "mem_stock": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        },
        "mem_unified": {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    }

settings.configure(
    DATABASES=DATABASES,
    INSTALLED_APPS=["django.contrib.contenttypes"],
    USE_TZ=False,
)
django.setup()

from django.db import connections, models, transaction
from django.db.models import Avg, Count, Max, Min, Sum
import stochelo


class S13BenchOrg(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32)
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_bench_org"


class S13BenchMember(models.Model):
    org = models.ForeignKey(S13BenchOrg, on_delete=models.CASCADE)
    name = models.CharField(max_length=64)
    tier = models.CharField(max_length=16)
    score = models.IntegerField()
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_bench_member"


class S13BenchItem(models.Model):
    member = models.ForeignKey(S13BenchMember, on_delete=models.CASCADE)
    title = models.CharField(max_length=64)
    category = models.CharField(max_length=32)
    points = models.IntegerField()
    weight = models.FloatField()
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s13_bench_item"


TABLES = [
    "stochelo_s13_bench_item",
    "stochelo_s13_bench_member",
    "stochelo_s13_bench_org",
]


def _drop_pg_tables() -> None:
    if BACKEND == "postgres":
        with connections["default"].cursor() as cur:
            for tbl in TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _vacuum_pg() -> None:
    if BACKEND == "postgres":
        with connections["default"].cursor() as cur:
            for tbl in reversed(TABLES):
                cur.execute(f'VACUUM FULL ANALYZE "{tbl}"')


def _seed_alias(alias: str) -> tuple[list, list, list]:
    orgs = S13BenchOrg.objects.using(alias).bulk_create(
        [
            S13BenchOrg(
                name=f"Org_{i:02d}",
                region=f"region_{i % 4}",
                verified=(i % 3 != 0),
            )
            for i in range(20)
        ]
    )
    members = S13BenchMember.objects.using(alias).bulk_create(
        [
            S13BenchMember(
                org=orgs[i % len(orgs)],
                name=f"Member_{i:03d}",
                tier=("gold" if i % 3 == 0 else "silver"),
                score=(i * 17) % 100,
                active=(i % 4 != 0),
            )
            for i in range(120)
        ]
    )
    items = S13BenchItem.objects.using(alias).bulk_create(
        [
            S13BenchItem(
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
    return list(orgs), list(members), list(items)


def _summarize(samples: list[float]) -> dict:
    med = statistics.median(samples)
    return {
        "median_us": round(med, 2),
        "ops_per_sec": round(1_000_000.0 / med, 1),
    }


def measure_sync_three_way(
    stock_fn,
    unified_fn,
    iterations: int,
    rounds: int = 9,
) -> tuple[dict, dict, dict]:
    warmup = min(30, max(5, iterations // 10))
    for _ in range(warmup):
        stock_fn()
    with stochelo.patch_django():
        stochelo.disable_direct_driver()
        for _ in range(warmup):
            stock_fn()
        stochelo.enable_direct_driver()
        for _ in range(warmup):
            unified_fn()
        stochelo.disable_direct_driver()

    stock_samples: list[float] = []
    direct_driver_samples: list[float] = []
    unified_samples: list[float] = []

    for _ in range(rounds):
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            stock_fn()
        stock_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)

        with stochelo.patch_django():
            stochelo.enable_direct_driver()
            t0 = time.perf_counter_ns()
            for _ in range(iterations):
                stock_fn()
            direct_driver_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)

            t0 = time.perf_counter_ns()
            for _ in range(iterations):
                unified_fn()
            unified_samples.append(((time.perf_counter_ns() - t0) / iterations) / 1000.0)
            stochelo.disable_direct_driver()

    return (
        _summarize(stock_samples),
        _summarize(direct_driver_samples),
        _summarize(unified_samples),
    )


def measure_async_two_way(
    stock_coro_factory,
    stochelo_coro_factory,
    iterations: int,
    rounds: int = 7,
) -> tuple[dict, dict]:
    async def _run_batch(factory, count: int) -> float:
        t0 = time.perf_counter_ns()
        for _ in range(count):
            await factory()
        return ((time.perf_counter_ns() - t0) / count) / 1000.0

    # Warmup
    asyncio.run(_run_batch(stock_coro_factory, 3))
    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(_run_batch(stochelo_coro_factory, 3))

    stock_samples: list[float] = []
    async_wire_samples: list[float] = []
    for _ in range(rounds):
        stock_samples.append(asyncio.run(_run_batch(stock_coro_factory, iterations)))
        with stochelo.patch_django(), stochelo.direct_driver():
            async_wire_samples.append(asyncio.run(_run_batch(stochelo_coro_factory, iterations)))

    return _summarize(stock_samples), _summarize(async_wire_samples)


def main() -> None:
    _drop_pg_tables()
    with connections["default"].schema_editor() as editor:
        editor.create_model(S13BenchOrg)
        editor.create_model(S13BenchMember)
        editor.create_model(S13BenchItem)

    try:
        orgs, members, items = _seed_alias("default")
        first_member_id = members[0].id
        sample_pks_20 = [items[i * 25].id for i in range(20)]
        _vacuum_pg()

        if BACKEND == "sqlite":
            for mem_alias in ("mem_stock", "mem_unified"):
                with connections[mem_alias].schema_editor() as editor:
                    editor.create_model(S13BenchOrg)
                    editor.create_model(S13BenchMember)
                    editor.create_model(S13BenchItem)
                _seed_alias(mem_alias)

        is_sq = BACKEND == "sqlite"

        def mk_atomic_select_100(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    return [
                        (x.id, x.title, x.points, x.weight, x.published)
                        for x in S13BenchItem.objects.using(alias)
                        .filter(published=True)
                        .order_by("id")[:100]
                    ]

            return _fn

        def mk_atomic_select_related_100(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    return [
                        (x.id, x.member.name, x.member.org.name)
                        for x in S13BenchItem.objects.using(alias)
                        .select_related("member", "member__org")
                        .filter(published=True)
                        .order_by("id")[:100]
                    ]

            return _fn

        def mk_atomic_read_write_cycle(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    created = S13BenchItem.objects.using(alias).create(
                        member_id=first_member_id,
                        title="TxTemp",
                        category="tx",
                        points=99,
                        weight=1.25,
                        published=True,
                    )
                    got = S13BenchItem.objects.using(alias).get(pk=created.pk)
                    S13BenchItem.objects.using(alias).filter(pk=created.pk).update(points=150)
                    got2 = S13BenchItem.objects.using(alias).get(pk=created.pk)
                    cnt = S13BenchItem.objects.using(alias).filter(category="tx").count()
                    S13BenchItem.objects.using(alias).filter(pk=created.pk).delete()
                    return (got.points, got2.points, cnt)

            return _fn

        def mk_atomic_values_list_flat_100(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    return list(
                        S13BenchItem.objects.using(alias)
                        .filter(published=True)
                        .order_by("id")
                        .values_list("title", flat=True)[:100]
                    )

            return _fn

        def mk_atomic_aggregate(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    return S13BenchItem.objects.using(alias).filter(published=True).aggregate(
                        n=Count("id"),
                        total_points=Sum("points"),
                        avg_points=Avg("points"),
                        min_points=Min("points"),
                        max_weight=Max("weight"),
                    )

            return _fn

        def mk_atomic_request_batch_5(alias: str):
            def _fn():
                with transaction.atomic(using=alias):
                    cnt = S13BenchItem.objects.using(alias).filter(published=True).count()
                    ex = S13BenchItem.objects.using(alias).filter(points__gte=150).exists()
                    titles = list(
                        S13BenchItem.objects.using(alias)
                        .filter(published=True)
                        .order_by("id")
                        .values_list("title", flat=True)[:50]
                    )
                    rows = [
                        (x.id, x.member.name, x.member.org.name)
                        for x in S13BenchItem.objects.using(alias)
                        .select_related("member", "member__org")
                        .filter(published=True)
                        .order_by("id")[:50]
                    ]
                    agg = S13BenchItem.objects.using(alias).filter(published=True).aggregate(
                        n=Count("id"),
                        total_points=Sum("points"),
                        avg_points=Avg("points"),
                    )
                    return (cnt, ex, len(titles), len(rows), agg["n"])

            return _fn

        sync_workloads = [
            (
                "atomic_select_models_100",
                mk_atomic_select_100("default"),
                mk_atomic_select_100("unified"),
                200 if is_sq else 100,
            ),
            (
                "atomic_select_related_100_rows_300_models",
                mk_atomic_select_related_100("default"),
                mk_atomic_select_related_100("unified"),
                120 if is_sq else 60,
            ),
            (
                "atomic_read_write_cycle",
                mk_atomic_read_write_cycle("default"),
                mk_atomic_read_write_cycle("unified"),
                150 if is_sq else 60,
            ),
            (
                "atomic_request_batch_5_queries",
                mk_atomic_request_batch_5("default"),
                mk_atomic_request_batch_5("unified"),
                120 if is_sq else 60,
            ),
            (
                "atomic_values_list_flat_100",
                mk_atomic_values_list_flat_100("default"),
                mk_atomic_values_list_flat_100("unified"),
                250 if is_sq else 120,
            ),
            (
                "atomic_aggregate_multi",
                mk_atomic_aggregate("default"),
                mk_atomic_aggregate("unified"),
                250 if is_sq else 120,
            ),
        ]

        if is_sq:
            def _mem_stock_select():
                return [
                    (x.id, x.title, x.points, x.weight, x.published)
                    for x in S13BenchItem.objects.using("mem_stock")
                    .filter(published=True)
                    .order_by("id")[:100]
                ]

            def _mem_unified_select():
                return [
                    (x.id, x.title, x.points, x.weight, x.published)
                    for x in S13BenchItem.objects.using("mem_unified")
                    .filter(published=True)
                    .order_by("id")[:100]
                ]

            sync_workloads.append(
                (
                    "memory_sqlite_select_models_100",
                    _mem_stock_select,
                    _mem_unified_select,
                    300,
                )
            )

        results: dict = {"backend": BACKEND, "workloads": {}, "async_workloads": {}}

        for name, stock_fn, unified_fn, iters in sync_workloads:
            stock_val = stock_fn()
            with stochelo.patch_django(), stochelo.direct_driver():
                stochelo.reset_telemetry()
                stochelo.reset_wire_telemetry()
                uni_val = unified_fn()
                snap = stochelo.get_telemetry()
                wsnap = stochelo.get_wire_telemetry()
                assert uni_val == stock_val, (name, "unified mismatch")
                assert snap.native_executions >= 1 and snap.fallback_executions == 0, (name, snap)
                assert wsnap.direct_wire_executions >= 1 and wsnap.direct_wire_fallbacks == 0, (
                    name,
                    wsnap,
                )

            stock_m, s11_m, uni_m = measure_sync_three_way(stock_fn, unified_fn, iters)
            results["workloads"][name] = {
                "django_stock_backend": stock_m,
                "stochelo_direct_driver_stock_backend": s11_m,
                "stochelo_unified_backend": uni_m,
                "unified_vs_stock_x": round(stock_m["median_us"] / uni_m["median_us"], 2),
                "unified_vs_direct_driver_x": round(s11_m["median_us"] / uni_m["median_us"], 2),
            }

        if BACKEND == "postgres":
            async def _async_20_aget_stock():
                objs = await asyncio.gather(
                    *[S13BenchItem.objects.using("default").aget(pk=pk) for pk in sample_pks_20]
                )
                return [(x.id, x.title, x.points, x.published) for x in objs]

            async def _async_20_aget_wire():
                objs = await asyncio.gather(
                    *[S13BenchItem.objects.using("unified").aget(pk=pk) for pk in sample_pks_20]
                )
                return [(x.id, x.title, x.points, x.published) for x in objs]

            async def _async_20_acount_stock():
                return list(
                    await asyncio.gather(
                        *[
                            S13BenchItem.objects.using("default")
                            .filter(published=True, points__gte=i * 5)
                            .acount()
                            for i in range(20)
                        ]
                    )
                )

            async def _async_20_acount_wire():
                return list(
                    await asyncio.gather(
                        *[
                            S13BenchItem.objects.using("unified")
                            .filter(published=True, points__gte=i * 5)
                            .acount()
                            for i in range(20)
                        ]
                    )
                )

            async def _async_20_aexists_stock():
                return list(
                    await asyncio.gather(
                        *[
                            S13BenchItem.objects.using("default")
                            .filter(published=True, points__gte=i * 10)
                            .aexists()
                            for i in range(20)
                        ]
                    )
                )

            async def _async_20_aexists_wire():
                return list(
                    await asyncio.gather(
                        *[
                            S13BenchItem.objects.using("unified")
                            .filter(published=True, points__gte=i * 10)
                            .aexists()
                            for i in range(20)
                        ]
                    )
                )

            async def _async_20_alist_sr_stock():
                async def _one():
                    return [
                        (x.id, x.member.name, x.member.org.name)
                        async for x in S13BenchItem.objects.using("default")
                        .select_related("member", "member__org")
                        .filter(published=True)
                        .order_by("id")[:25]
                    ]

                return list(await asyncio.gather(*[_one() for _ in range(20)]))

            async def _async_20_alist_sr_wire():
                async def _one():
                    objs = await stochelo.alist(
                        S13BenchItem.objects.using("unified")
                        .select_related("member", "member__org")
                        .filter(published=True)
                        .order_by("id")[:25]
                    )
                    return [(x.id, x.member.name, x.member.org.name) for x in objs]

                return list(await asyncio.gather(*[_one() for _ in range(20)]))

            async_workloads = [
                ("async_gather_20_aget", _async_20_aget_stock, _async_20_aget_wire, 30),
                ("async_gather_20_acount", _async_20_acount_stock, _async_20_acount_wire, 30),
                ("async_gather_20_aexists", _async_20_aexists_stock, _async_20_aexists_wire, 30),
                (
                    "async_gather_20_alist_select_related_25",
                    _async_20_alist_sr_stock,
                    _async_20_alist_sr_wire,
                    15,
                ),
            ]

            for name, stock_factory, wire_factory, iters in async_workloads:
                stock_val = asyncio.run(stock_factory())
                with stochelo.patch_django(), stochelo.direct_driver():
                    stochelo.reset_async_wire_telemetry()
                    wire_val = asyncio.run(wire_factory())
                    asnap = stochelo.get_async_wire_telemetry()
                    assert wire_val == stock_val, (name, "async wire mismatch")
                    assert asnap.async_wire_executions == 20 and asnap.async_wire_fallbacks == 0, (
                        name,
                        asnap,
                    )

                stock_m, wire_m = measure_async_two_way(stock_factory, wire_factory, iters)
                results["async_workloads"][name] = {
                    "django_stock_async": stock_m,
                    "stochelo_tokio_pg_async_wire": wire_m,
                    "async_wire_vs_stock_x": round(
                        stock_m["median_us"] / wire_m["median_us"], 2
                    ),
                }

        out_path = Path(__file__).resolve().parent / f"results_wire_v2_{BACKEND}.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(results, indent=2))
    finally:
        stochelo.close_direct_connections()
        _drop_pg_tables()
        for alias in list(DATABASES):
            try:
                connections[alias].close()
            except Exception:
                pass
        if _TEMP_DIR is not None:
            _TEMP_DIR.cleanup()


if __name__ == "__main__":
    main()
