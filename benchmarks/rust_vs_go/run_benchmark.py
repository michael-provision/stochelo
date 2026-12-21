import ctypes
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import django
from django.conf import settings

ROOT = Path(__file__).resolve().parent
GO_LIB_PATH = ROOT / "go_bench" / "libgo_bench.dylib"

settings.configure(
    DATABASES={
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    },
    INSTALLED_APPS=["django.contrib.contenttypes"],
)
django.setup()

from django.db import connection, models
from django.db.models.base import ModelState
import rust_bench


class BenchItem(models.Model):
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=100, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"


def load_go_lib():
    lib = ctypes.CDLL(str(GO_LIB_PATH))
    lib.CompileSelectJSON.argtypes = [ctypes.c_char_p]
    lib.CompileSelectJSON.restype = ctypes.c_void_p
    lib.CompileSelectFlat.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_longlong,
        ctypes.c_longlong,
        ctypes.c_char_p,
    ]
    lib.CompileSelectFlat.restype = ctypes.c_void_p
    lib.FreeCString.argtypes = [ctypes.c_void_p]
    lib.FreeCString.restype = None
    lib.Ping.argtypes = []
    lib.Ping.restype = ctypes.c_longlong
    return lib


def bench_samples(func, iterations: int, rounds: int = 7) -> dict:
    for _ in range(min(500, iterations // 10)):
        func()
    per_call_us = []
    for _ in range(rounds):
        start = time.perf_counter_ns()
        for _ in range(iterations):
            func()
        elapsed_ns = time.perf_counter_ns() - start
        per_call_us.append((elapsed_ns / iterations) / 1000.0)
    median_us = statistics.median(per_call_us)
    return {
        "median_us": round(median_us, 3),
        "min_us": round(min(per_call_us), 3),
        "ops_per_sec": round(1_000_000.0 / median_us, 1),
    }


def measure_subprocess_footprint(mode: str) -> dict:
    script = {
        "baseline": "import os, time",
        "rust": "import rust_bench; assert rust_bench.ping() == 42",
        "go": (
            f"import ctypes; lib = ctypes.CDLL({str(GO_LIB_PATH)!r}); "
            "lib.Ping.restype = ctypes.c_longlong; assert lib.Ping() == 42"
        ),
    }[mode]
    code = (
        "import json, os, resource, subprocess, time\n"
        "t0 = time.perf_counter_ns()\n"
        f"{script}\n"
        "load_ms = (time.perf_counter_ns() - t0) / 1e6\n"
        "rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0\n"
        "ps_out = subprocess.check_output(['ps', '-M', '-p', str(os.getpid())], text=True)\n"
        "threads = max(0, len(ps_out.strip().splitlines()) - 1)\n"
        "print(json.dumps({'load_ms': round(load_ms, 3), 'rss_mb': round(rss_kb / 1024.0, 2), 'os_threads': threads}))\n"
    )
    out = subprocess.check_output([sys.executable, "-c", code], text=True)
    return json.loads(out.strip())


def measure_fork_safety(mode: str) -> dict:
    if mode == "rust":
        setup = (
            "import rust_bench; "
            "rust_bench.compile_select('t', ['id'], [('id', 'exact', 1, False, False)], [], 10, 0, '%s')"
        )
        child = (
            "for _ in range(500):\n"
            "        rust_bench.compile_select('t', ['id'], [('id', 'exact', 1, False, False)], [], 10, 0, '%s')"
        )
    else:
        setup = (
            f"import ctypes, json; lib = ctypes.CDLL({str(GO_LIB_PATH)!r}); "
            "lib.CompileSelectJSON.argtypes = [ctypes.c_char_p]; "
            "lib.CompileSelectJSON.restype = ctypes.c_void_p; "
            "lib.FreeCString.argtypes = [ctypes.c_void_p]; "
            "payload = json.dumps({'table':'t','columns':['id'],'filters':[{'column':'id','op':'exact','value':1,'negated':False,'nullable':False}],'order_by':[],'limit':10,'offset':0,'placeholder':'%s'}).encode(); "
            "p = lib.CompileSelectJSON(payload); lib.FreeCString(p)"
        )
        child = (
            "for _ in range(500):\n"
            "        p = lib.CompileSelectJSON(payload); lib.FreeCString(p)"
        )
    code = (
        "import os, sys\n"
        f"{setup}\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        f"    {child}\n"
        "    os._exit(0)\n"
        "_, status = os.waitpid(pid, 0)\n"
        "sys.exit(0 if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 else 1)\n"
    )
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            timeout=3.0,
            capture_output=True,
            text=True,
        )
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 1)
        return {
            "fork_safe": proc.returncode == 0,
            "status": "PASS" if proc.returncode == 0 else f"EXIT_{proc.returncode}",
            "elapsed_ms": elapsed_ms,
        }
    except subprocess.TimeoutExpired:
        return {
            "fork_safe": False,
            "status": "DEADLOCK_TIMEOUT_3S",
            "elapsed_ms": 3000.0,
        }


def run_all():
    go_lib = load_go_lib()

    with connection.schema_editor() as editor:
        editor.create_model(BenchItem)

    BenchItem.objects.bulk_create(
        [
            BenchItem(
                name=f"item_{i:04d}",
                tag="x" if i % 2 == 0 else ("y" if i % 3 == 0 else None),
                score=i % 100,
                active=(i % 5 != 0),
            )
            for i in range(500)
        ]
    )

    table = BenchItem._meta.db_table
    columns = ["id", "name", "tag", "score", "active"]
    attnames = ("id", "name", "tag", "score", "active")
    filters_rust = [
        ("tag", "exact", "x", False, True),
        ("score", "gte", 10, False, True),
        ("active", "exact", False, True, False),
    ]
    order_rust = [("score", True), ("name", False)]

    django_sql, django_params = (
        BenchItem.objects.filter(tag="x", score__gte=10)
        .exclude(active=False)
        .order_by("-score", "name")[10:60]
        .query.sql_with_params()
    )
    rust_sql, rust_params = rust_bench.compile_select(
        table, columns, filters_rust, order_rust, 50, 10, "%s"
    )

    go_json_payload = {
        "table": table,
        "columns": columns,
        "filters": [
            {"column": "tag", "op": "exact", "value": "x", "negated": False, "nullable": True},
            {"column": "score", "op": "gte", "value": 10, "negated": False, "nullable": True},
            {"column": "active", "op": "exact", "value": False, "negated": True, "nullable": False},
        ],
        "order_by": [
            {"column": "score", "descending": True},
            {"column": "name", "descending": False},
        ],
        "limit": 50,
        "offset": 10,
        "placeholder": "%s",
    }

    def run_django_compile():
        return (
            BenchItem.objects.filter(tag="x", score__gte=10)
            .exclude(active=False)
            .order_by("-score", "name")[10:60]
            .query.sql_with_params()
        )

    def run_rust_compile():
        return rust_bench.compile_select(
            table, columns, filters_rust, order_rust, 50, 10, "%s"
        )

    def run_go_json_compile():
        raw = json.dumps(go_json_payload).encode("utf-8")
        ptr = go_lib.CompileSelectJSON(raw)
        try:
            decoded = json.loads(ctypes.string_at(ptr))
            return decoded["sql"], tuple(decoded["params"])
        finally:
            go_lib.FreeCString(ptr)

    table_b = table.encode("utf-8")
    cols_b = b"id,name,tag,score,active"
    filters_b = b"tag:exact:0:1;score:gte:0:1;active:exact:1:0"
    order_b = b"-score,name"
    ph_b = b"%s"

    def run_go_flat_compile():
        ptr = go_lib.CompileSelectFlat(table_b, cols_b, filters_b, order_b, 50, 10, ph_b)
        try:
            return ctypes.string_at(ptr).decode("utf-8"), ("x", 10, False)
        finally:
            go_lib.FreeCString(ptr)

    go_json_sql, _ = run_go_json_compile()
    go_flat_sql, _ = run_go_flat_compile()
    assert rust_sql == go_json_sql == go_flat_sql, (rust_sql, go_json_sql, go_flat_sql)

    compile_results = {
        "django_python": bench_samples(run_django_compile, iterations=5_000),
        "go_cgo_json": bench_samples(run_go_json_compile, iterations=20_000),
        "go_cgo_flat_abi": bench_samples(run_go_flat_compile, iterations=50_000),
        "rust_pyo3": bench_samples(run_rust_compile, iterations=50_000),
    }

    def run_django_e2e():
        return list(
            BenchItem.objects.filter(tag="x", score__gte=10)
            .exclude(active=False)
            .order_by("-score", "name")[:100]
        )

    def run_rust_e2e():
        sql, params = rust_bench.compile_select(
            table, columns, filters_rust, order_rust, 100, None, "%s"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
        return rust_bench.hydrate_models(BenchItem, ModelState, "default", attnames, rows)

    def run_go_e2e():
        ptr = go_lib.CompileSelectFlat(table_b, cols_b, filters_b, order_b, 100, 0, ph_b)
        try:
            sql = ctypes.string_at(ptr).decode("utf-8")
        finally:
            go_lib.FreeCString(ptr)
        with connection.cursor() as cursor:
            cursor.execute(sql, ("x", 10, False))
            rows = cursor.fetchall()
        return [BenchItem.from_db("default", attnames, row) for row in rows]

    d_objs = run_django_e2e()
    r_objs = run_rust_e2e()
    g_objs = run_go_e2e()
    assert len(d_objs) == len(r_objs) == len(g_objs) == 100
    assert [(o.id, o.name, o.tag, o.score, o.active) for o in d_objs] == [
        (o.id, o.name, o.tag, o.score, o.active) for o in r_objs
    ]
    assert [(o.id, o.name, o.tag, o.score, o.active) for o in d_objs] == [
        (o.id, o.name, o.tag, o.score, o.active) for o in g_objs
    ]

    e2e_results = {
        "django_python": bench_samples(run_django_e2e, iterations=500),
        "go_cgo_flat_plus_python_hydrate": bench_samples(run_go_e2e, iterations=500),
        "rust_pyo3_compile_and_hydrate": bench_samples(run_rust_e2e, iterations=500),
    }

    with connection.cursor() as cursor:
        cursor.execute(django_sql.replace("LIMIT 50 OFFSET 10", "LIMIT 100"), django_params)
        sample_rows = cursor.fetchall()

    def run_django_hydrate_only():
        return [BenchItem.from_db("default", attnames, row) for row in sample_rows]

    def run_rust_hydrate_only():
        return rust_bench.hydrate_models(BenchItem, ModelState, "default", attnames, sample_rows)

    hydrate_results = {
        "django_from_db_100_rows": bench_samples(run_django_hydrate_only, iterations=2_000),
        "rust_pyo3_hydrate_100_rows": bench_samples(run_rust_hydrate_only, iterations=2_000),
    }

    rust_so_candidates = list((ROOT / "rust_bench" / "target" / "release").glob("librust_bench.*"))
    rust_lib_path = next(
        (p for p in rust_so_candidates if p.suffix in {".dylib", ".so"}),
        Path(rust_bench.__file__),
    )
    footprint = {
        "baseline_python": measure_subprocess_footprint("baseline"),
        "rust_pyo3": {
            **measure_subprocess_footprint("rust"),
            "binary_size_kb": round(rust_lib_path.stat().st_size / 1024.0, 1),
        },
        "go_c_shared": {
            **measure_subprocess_footprint("go"),
            "binary_size_kb": round(GO_LIB_PATH.stat().st_size / 1024.0, 1),
        },
    }

    fork_safety = {
        "rust_pyo3": measure_fork_safety("rust"),
        "go_c_shared": measure_fork_safety("go"),
    }

    report = {
        "compile_select": compile_results,
        "e2e_100_rows_sqlite": e2e_results,
        "hydrate_100_rows_only": hydrate_results,
        "footprint": footprint,
        "fork_safety": fork_safety,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    run_all()
