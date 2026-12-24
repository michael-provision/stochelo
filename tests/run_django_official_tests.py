import json
from pathlib import Path
import subprocess
import sys

from official_known_failures import SQLITE_KNOWN_FAILURES, get_unexpected_failures

ROOT = Path(__file__).resolve().parent.parent
DJANGO_TESTS_DIR = ROOT / "vendor" / "django" / "tests"

DEFAULT_SUITES = [
    "basic",
    "lookup",
    "ordering",
    "null_queries",
    "or_lookups",
    "queries",
]


def run_suite_subprocess(suites: list[str], *, strangler_enabled: bool) -> dict:
    if not DJANGO_TESTS_DIR.exists():
        raise SystemExit(
            f"Django 6.0.11 tests not found at {DJANGO_TESTS_DIR}. "
            "Clone with: git clone --depth 1 --branch 6.0.11 --filter=blob:none --sparse "
            "https://github.com/django/django.git vendor/django && "
            "git -C vendor/django sparse-checkout set tests django"
        )

    runner_code = f"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, {str(DJANGO_TESTS_DIR)!r})
os.chdir({str(DJANGO_TESTS_DIR)!r})
os.environ.setdefault("TMPDIR", tempfile.gettempdir())
os.environ["DJANGO_SETTINGS_MODULE"] = "test_sqlite"

import stochelo
strangler_enabled = {strangler_enabled!r}
if strangler_enabled:
    stochelo.install()
    stochelo.reset_telemetry()

import runtests
old_stderr = sys.stderr
buf = io.StringIO()
failures = runtests.django_tests(
    verbosity=1,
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
print("STRANGLER_REPORT_JSON:" + json.dumps(result))
"""
    proc = subprocess.run(
        [sys.executable, "-c", runner_code],
        capture_output=True,
        text=True,
    )
    report = None
    for line in proc.stdout.splitlines():
        if line.startswith("STRANGLER_REPORT_JSON:"):
            report = json.loads(line.split("STRANGLER_REPORT_JSON:", 1)[1])
    if report is None:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise SystemExit(f"Django test runner failed to emit report (rc={proc.returncode})")
    report["stderr"] = proc.stderr
    report["stderr_tail"] = "\n".join(proc.stderr.splitlines()[-200:])
    ran_line = next((ln for ln in reversed(proc.stderr.splitlines()) if ln.startswith("Ran ")), "")
    report["ran_summary"] = ran_line
    return report


def main() -> None:
    suites = sys.argv[1:] or DEFAULT_SUITES
    print(f"Running official Django 6.0.11 suites: {suites}")
    stock = run_suite_subprocess(suites, strangler_enabled=False)
    print(f"[stock]     failures={stock['failures']} ({stock['ran_summary']})")
    strangled = run_suite_subprocess(suites, strangler_enabled=True)
    print(f"[strangler] failures={strangled['failures']} ({strangled['ran_summary']})")
    print(f"[telemetry] {json.dumps(strangled['telemetry'], indent=2)}")
    unexpected = get_unexpected_failures(strangled, SQLITE_KNOWN_FAILURES)
    if unexpected:
        print("=== UNEXPECTED STRANGLER FAILURES ===")
        print("\n".join(unexpected))
        print(strangled["stderr"])
        sys.exit(1)
    assert stock["failures"] == 0, f"Stock Django had failures: {stock['stderr_tail']}"


if __name__ == "__main__":
    main()
