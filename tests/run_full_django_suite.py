"""Run Django's whole test suite with and without stochelo and report tests that only stochelo breaks.

Tests that also fail on stock Django, for example because an optional service is missing, are
ignored. Retry the original shard once so order-dependent failures retain their context.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
DJANGO_TESTS_DIR = ROOT / "vendor" / "django" / "tests"
NOT_TEST_MODULES = {"data", "gis_tests", "import_error_package", "test_runner_apps"}
SLOW_MODULES = (
    "auth_tests",
    "admin_views",
    "servers",
    "migrations",
    "schema",
    "file_storage",
    "view_tests",
    "template_tests",
    "queries",
    "cache",
    "forms_tests",
    "httpwrappers",
    "test_runner",
    "i18n",
    "mail",
    "sessions_tests",
    "staticfiles_tests",
    "admin_scripts",
    "postgres_tests",
    "backends",
)
INTENTIONAL_DIFFERENCES = {
    "backends.postgresql.test_server_side_cursors.ServerSideCursorsPostgres.test_server_side_binding": (
        "Expects Django's SQL to be rejected under server-side binding. stochelo's SQL is valid there."
    ),
}
FAILED_TEST_PATTERN = re.compile(r"^(?:FAIL|ERROR): \S+ \(([\w.]+)\)", re.MULTILINE)
RUN_COUNT_PATTERN = re.compile(r"^Ran (\d+) tests?", re.MULTILINE)
SHARD_TIMEOUT_SECONDS = 1500
FINISHED_MARKER = "django suite shard finished"

SHARD_SCRIPT = f"""
import os, sys
sys.path[:0] = [sys.argv[1], os.getcwd()]
if "stochelo" in sys.argv[2]:
    import stochelo
    stochelo.install()
if "direct" in sys.argv[2]:
    stochelo.enable_direct_driver()
import runtests
if __name__ == "__main__":
    runtests.django_tests(
        verbosity=1, interactive=False, failfast=False, keepdb=False, reverse=False,
        test_labels=sys.argv[3:], debug_sql=False, parallel=1, tags=[],
        exclude_tags=["selenium"], test_name_patterns=None, start_at=None, start_after=None,
        pdb=False, buffer=False, timing=False, shuffle=False, durations=None,
    )
    print({FINISHED_MARKER!r})
"""


@dataclass(frozen=True)
class Configuration:
    stock_engine: str
    engine: str
    mode: str = "stochelo"


CONFIGURATIONS = {
    "sqlite": Configuration("django.db.backends.sqlite3", "django.db.backends.sqlite3"),
    "sqlite-backend": Configuration("django.db.backends.sqlite3", "stochelo.backends.sqlite3"),
    "postgres": Configuration("django.db.backends.postgresql", "django.db.backends.postgresql"),
    "postgres-backend": Configuration(
        "django.db.backends.postgresql", "stochelo.backends.postgresql"
    ),
    "postgres-direct": Configuration(
        "django.db.backends.postgresql", "stochelo.backends.postgresql", "stochelo-direct"
    ),
}


@dataclass(frozen=True)
class SuiteResult:
    failures: frozenset[str]
    test_count: int
    unfinished_output: tuple[str, ...]


def get_test_modules() -> list[str]:
    return sorted(
        path.parent.name
        for path in DJANGO_TESTS_DIR.glob("*/__init__.py")
        if path.parent.name not in NOT_TEST_MODULES
    )


def split_into_shards(modules: list[str], count: int) -> list[list[str]]:
    ordered = [m for m in SLOW_MODULES if m in modules]
    ordered += [m for m in modules if m not in SLOW_MODULES]
    return [shard for shard in (ordered[i::count] for i in range(count)) if shard]


def build_database_settings(engine: str, test_name: str) -> dict:
    if "sqlite3" in engine:
        return {"ENGINE": engine}
    return {
        "ENGINE": engine,
        "NAME": "postgres",
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "TEST": {"NAME": test_name},
    }


def build_settings_source(engine: str, run_name: str) -> str:
    databases = {
        alias: build_database_settings(engine, f"test_stochelo_{run_name}_{alias}")
        for alias in ("default", "other")
    }
    return (
        f"DATABASES = {databases!r}\n"
        "SECRET_KEY = 'django_tests_secret_key'\n"
        "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
        "USE_TZ = False\n"
    )


def run_shard(engine: str, mode: str, run_name: str, labels: list[str]) -> str:
    with tempfile.TemporaryDirectory(prefix="stochelo_django_") as raw_directory:
        directory = Path(raw_directory).resolve()
        (directory / "stochelo_full_settings.py").write_text(
            build_settings_source(engine, run_name)
        )
        script = directory / "run_shard.py"
        script.write_text(SHARD_SCRIPT)
        environment = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "stochelo_full_settings",
            "TMPDIR": str(directory),
        }
        environment.pop("PGDATABASE", None)
        try:
            return subprocess.run(
                [sys.executable, str(script), str(directory), mode, *labels],
                cwd=DJANGO_TESTS_DIR,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=SHARD_TIMEOUT_SECONDS,
            ).stdout
        except subprocess.TimeoutExpired as error:
            return f"{(error.stdout or b'').decode(errors='replace')}\nshard timed out"


def summarize_outputs(outputs: list[str]) -> SuiteResult:
    return SuiteResult(
        failures=frozenset(
            test for output in outputs for test in FAILED_TEST_PATTERN.findall(output)
        ),
        test_count=sum(
            int(count) for output in outputs for count in RUN_COUNT_PATTERN.findall(output)
        ),
        unfinished_output=tuple(o[-4000:] for o in outputs if FINISHED_MARKER not in o),
    )


def get_tracebacks(outputs: list[str], tests: set[str]) -> list[str]:
    separator = "=" * 70
    return [
        block.strip()
        for output in outputs
        for block in output.split(separator)[1:]
        if any(f"({test})" in block.strip().split("\n", 1)[0] for test in tests)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", choices=CONFIGURATIONS)
    parser.add_argument("labels", nargs="*", help="Django test modules; defaults to all of them")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    arguments = parser.parse_args()
    configuration = CONFIGURATIONS[arguments.configuration]
    slug = arguments.configuration.replace("-", "_")
    shards = split_into_shards(arguments.labels or get_test_modules(), arguments.jobs * 2)

    with ThreadPoolExecutor(arguments.jobs) as executor:
        stock_runs = [
            executor.submit(run_shard, configuration.stock_engine, "stock", f"{slug}_a{i}", shard)
            for i, shard in enumerate(shards)
        ]
        stochelo_runs = [
            executor.submit(
                run_shard, configuration.engine, configuration.mode, f"{slug}_b{i}", shard
            )
            for i, shard in enumerate(shards)
        ]
        stock = summarize_outputs([run.result() for run in stock_runs])
        outputs = [run.result() for run in stochelo_runs]
    result = summarize_outputs(outputs)

    suspects = result.failures - stock.failures - INTENTIONAL_DIFFERENCES.keys()
    new_failures: set[str] = set()
    if suspects:
        for index, output in enumerate(outputs):
            first = summarize_outputs([output])
            affected = first.failures & suspects
            if not affected:
                continue
            retry_output = run_shard(
                configuration.engine, configuration.mode, f"{slug}_b{index}", shards[index]
            )
            retry = summarize_outputs([retry_output])
            if retry.unfinished_output or retry.test_count != first.test_count:
                new_failures.update(affected)
                print(f"Incomplete retry of shard {index}, keeping its original failures")
            else:
                new_failures.update(retry.failures - stock.failures - INTENTIONAL_DIFFERENCES.keys())
                outputs[index] = retry_output

    print(f"stock Django: {stock.test_count} tests, {len(stock.failures)} failing here")
    print(f"with stochelo: {result.test_count} tests, {len(new_failures)} new failures")
    for test in sorted(result.failures & INTENTIONAL_DIFFERENCES.keys()):
        print(f"intentional difference: {test}: {INTENTIONAL_DIFFERENCES[test]}")
    for test in sorted(suspects - new_failures):
        print(f"passed when retried: {test}")
    for traceback in get_tracebacks(outputs, new_failures):
        print(f"\n{traceback}")
    for test in sorted(new_failures):
        print(f"new failure: {test}")
    for output in (*stock.unfinished_output, *result.unfinished_output):
        print(f"\nshard did not finish:\n{output}")

    is_complete = result.test_count == stock.test_count > 0
    if not is_complete:
        print("stock Django and stochelo ran different numbers of tests")
    has_unfinished = bool(stock.unfinished_output or result.unfinished_output)
    return int(bool(new_failures) or has_unfinished or not is_complete)


if __name__ == "__main__":
    sys.exit(main())
