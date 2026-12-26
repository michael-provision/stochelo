import sys

import pytest

import run_full_django_suite as suite


@pytest.mark.parametrize(
    "retry, expected",
    [
        ("persistent", 1),
        ("transient", 0),
        ("short", 1),
        ("unfinished", 1),
        ("different", 1),
    ],
)
def test_retry_keeps_the_original_shard(monkeypatch, capsys, retry, expected):
    attempts = []

    def run_shard(engine, mode, run_name, labels):
        count = len(labels)
        failure = ""
        if mode != "stock" and "schema" in labels:
            attempts.append((run_name, labels))
            if len(attempts) == 1 or retry == "persistent":
                failure = "ERROR: test_field (schema.tests.SchemaTests.test_field)\n"
            elif retry == "short":
                count -= 1
            elif retry == "unfinished":
                return "shard timed out"
            elif retry == "different":
                failure = "FAIL: test_other (schema.tests.SchemaTests.test_other)\n"
        return f"{failure}Ran {count} tests\n{suite.FINISHED_MARKER}\n"

    monkeypatch.setattr(suite, "run_shard", run_shard)
    monkeypatch.setattr(
        sys, "argv", ["runner", "sqlite", "schema", "forms_tests", "queryset_pickle", "--jobs", "1"]
    )
    assert suite.main() == expected
    assert attempts == [("sqlite_b0", ["schema", "queryset_pickle"])] * 2
    report = capsys.readouterr().out
    if retry == "different":
        assert "new failure: schema.tests.SchemaTests.test_other" in report
    elif expected:
        assert "new failure: schema.tests.SchemaTests.test_field" in report
    else:
        assert "passed when retried: schema.tests.SchemaTests.test_field" in report
