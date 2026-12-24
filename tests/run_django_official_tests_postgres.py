import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from official_known_failures import (
    POSTGRES_BACKEND_KNOWN_FAILURES,
    POSTGRES_KNOWN_FAILURES,
    get_unexpected_failures,
)
from postgres_test_database import POSTGRES_TEST_DATABASE

ROOT = Path(__file__).resolve().parent.parent
DJANGO_TESTS_DIR = ROOT / "vendor" / "django" / "tests"

DEFAULT_PG_SUITES = [
    "basic",
    "lookup",
    "ordering",
    "null_queries",
    "or_lookups",
    "select_related",
    "select_related_onetoone",
    "prefetch_related",
    "bulk_create",
    "update",
    "delete",
    "aggregation",
    "expressions",
    "expressions_case",
    "expressions_window",
    "defer",
    "select_for_update",
    "distinct_on_fields",
    "many_to_many",
    "proxy_models",
    "transactions",
]


def _pg_conn_params() -> dict[str, str]:
    params: dict[str, str] = {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": os.environ.get("PGPORT", "5432"),
        "dbname": POSTGRES_TEST_DATABASE,
    }
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    if user:
        params["user"] = user
    if password:
        params["password"] = password
    return params


def _drop_test_databases(db_names: list[str]) -> None:
    params = _pg_conn_params()
    conn = psycopg.connect(**params, autocommit=True)
    try:
        with conn.cursor() as cur:
            for name in db_names:
                quoted = '"' + name.replace('"', '""') + '"'
                cur.execute(f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)")
    finally:
        conn.close()


def _write_temp_pg_settings(
    settings_dir: Path,
    default_test_db: str,
    other_test_db: str,
    engine: str,
) -> str:
    module_name = "stochelo_pg_test_settings"
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    dbname = POSTGRES_TEST_DATABASE
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")

    settings_src = f"""
DATABASES = {{
    "default": {{
        "ENGINE": {engine!r},
        "NAME": {dbname!r},
        "USER": {user!r},
        "PASSWORD": {password!r},
        "HOST": {host!r},
        "PORT": {port!r},
        "TEST": {{
            "NAME": {default_test_db!r},
        }},
    }},
    "other": {{
        "ENGINE": {engine!r},
        "NAME": {dbname!r},
        "USER": {user!r},
        "PASSWORD": {password!r},
        "HOST": {host!r},
        "PORT": {port!r},
        "TEST": {{
            "NAME": {other_test_db!r},
        }},
    }},
}}

SECRET_KEY = "django_tests_secret_key"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

USE_TZ = False
"""
    (settings_dir / f"{module_name}.py").write_text(settings_src, encoding="utf-8")
    return module_name


def run_suite_subprocess(
    suites: list[str],
    *,
    strangler_enabled: bool,
    test_db_prefix: str = "test_stochelo_djtest_pg",
    engine: str = "django.db.backends.postgresql",
    verbosity: int = 1,
) -> dict:
    if not DJANGO_TESTS_DIR.exists():
        raise SystemExit(
            f"Django 6.0.11 tests not found at {DJANGO_TESTS_DIR}. "
            "Clone with: git clone --depth 1 --branch 6.0.11 --filter=blob:none --sparse "
            "https://github.com/django/django.git vendor/django && "
            "git -C vendor/django sparse-checkout set tests django"
        )

    default_test_db = test_db_prefix
    other_test_db = f"{test_db_prefix}_other"

    _drop_test_databases([default_test_db, other_test_db])

    with tempfile.TemporaryDirectory(prefix="stochelo_pg_settings_") as tmp_dir:
        settings_dir = Path(tmp_dir)
        settings_module = _write_temp_pg_settings(
            settings_dir, default_test_db, other_test_db, engine
        )

        runner_code = f"""
import json
import os
import sys
import tempfile

sys.path.insert(0, {str(settings_dir)!r})
sys.path.insert(0, {str(DJANGO_TESTS_DIR)!r})
os.chdir({str(DJANGO_TESTS_DIR)!r})
os.environ.setdefault("TMPDIR", tempfile.gettempdir())
os.environ["DJANGO_SETTINGS_MODULE"] = {settings_module!r}

import stochelo
strangler_enabled = {strangler_enabled!r}
if strangler_enabled:
    stochelo.install()
    stochelo.reset_telemetry()

import runtests
failures = runtests.django_tests(
    verbosity={verbosity!r},
    interactive=False,
    failfast=False,
    keepdb=False,
    reverse=False,
    test_labels={suites!r},
    debug_sql=False,
    parallel=1,
    tags=[],
    exclude_tags=[],
    test_name_patterns=None,
    start_at=None,
    start_after=None,
    pdb=False,
    buffer=False,
    timing=False,
    shuffle=False,
    durations=None,
)
snap = stochelo.get_telemetry() if strangler_enabled else None
result = {{
    "strangler_enabled": strangler_enabled,
    "suites": {suites!r},
    "failures": failures,
    "telemetry": (
        {{
            "native_executions": snap.native_executions,
            "native_empty_short_circuits": snap.native_empty_short_circuits,
            "fallback_executions": snap.fallback_executions,
            "total_executions": snap.total_executions,
            "native_ratio": round(snap.native_ratio, 4),
            "fallback_reasons": snap.fallback_reasons,
        }}
        if snap is not None
        else None
    ),
}}
print("STRANGLER_PG_REPORT_JSON:" + json.dumps(result))
"""
        try:
            proc = subprocess.run(
                [sys.executable, "-c", runner_code],
                capture_output=True,
                text=True,
            )
        finally:
            _drop_test_databases([default_test_db, other_test_db])

    report = None
    for line in proc.stdout.splitlines():
        if line.startswith("STRANGLER_PG_REPORT_JSON:"):
            report = json.loads(line.split("STRANGLER_PG_REPORT_JSON:", 1)[1])
    if report is None:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise SystemExit(
            f"Django PostgreSQL test runner failed to emit report (rc={proc.returncode})"
        )
    stderr_lines = proc.stderr.splitlines()
    report["stderr"] = proc.stderr
    report["stderr_tail"] = "\n".join(stderr_lines[-200:])
    ran_line = next((ln for ln in reversed(stderr_lines) if ln.startswith("Ran ")), "")
    report["ran_summary"] = ran_line
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run official Django 6.0.11 ORM test suites against live PostgreSQL."
    )
    parser.add_argument(
        "suites",
        nargs="*",
        help="Optional list of Django test suite labels (defaults to core PostgreSQL ORM suites).",
    )
    parser.add_argument(
        "--skip-stock",
        action="store_true",
        help="Run only the Stochelo strangler pass (skip stock Django baseline pass).",
    )
    parser.add_argument(
        "--stochelo-backend",
        action="store_true",
        help="Run the Stochelo strangler pass on stochelo.backends.postgresql.",
    )
    parser.add_argument(
        "--test-db",
        default=os.environ.get("STOCHELO_PG_TEST_DB", "test_stochelo_djtest_pg"),
        help="Isolated PostgreSQL test database name.",
    )
    parser.add_argument(
        "-v",
        "--verbosity",
        type=int,
        default=1,
        help="Django test runner verbosity (0, 1, 2).",
    )
    args = parser.parse_args()
    suites = args.suites or DEFAULT_PG_SUITES

    print(
        f"Running {len(suites)} official Django 6.0.11 suites on PostgreSQL "
        f"(test DB: {args.test_db}): {suites}"
    )

    if not args.skip_stock:
        stock = run_suite_subprocess(
            suites,
            strangler_enabled=False,
            test_db_prefix=args.test_db,
            verbosity=args.verbosity,
        )
        print(f"[stock-pg]     failures={stock['failures']} ({stock['ran_summary']})")
        if stock["failures"] > 0:
            print("=== STOCK POSTGRES FAILURE DETAILS ===")
            print(stock["stderr_tail"])
            sys.exit(1)

    strangled = run_suite_subprocess(
        suites,
        strangler_enabled=True,
        test_db_prefix=args.test_db,
        engine=(
            "stochelo.backends.postgresql"
            if args.stochelo_backend
            else "django.db.backends.postgresql"
        ),
        verbosity=args.verbosity,
    )
    print(f"[strangler-pg] failures={strangled['failures']} ({strangled['ran_summary']})")
    print(f"[telemetry-pg] {json.dumps(strangled['telemetry'], indent=2)}")
    known_failures = (
        POSTGRES_BACKEND_KNOWN_FAILURES if args.stochelo_backend else POSTGRES_KNOWN_FAILURES
    )
    unexpected = get_unexpected_failures(strangled, known_failures)
    if unexpected:
        print("=== UNEXPECTED STRANGLER POSTGRES FAILURES ===")
        print("\n".join(unexpected))
        print(strangled["stderr"])
        sys.exit(1)


if __name__ == "__main__":
    main()
