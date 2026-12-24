"""Official Django tests that currently fail with stochelo installed.

Delete an entry once its test passes. New entries need a reason in the pull request.
"""

import re

_FAILED_TEST_PATTERN = re.compile(r"^(?:FAIL|ERROR): \S+ \(([\w.]+)\)", re.MULTILINE)

SQLITE_KNOWN_FAILURES = frozenset(
    {
        "serializers.test_json.JsonSerializerTestCase.test_serialize_no_only_pk_with_natural_keys",
        "serializers.test_json.JsonSerializerTestCase.test_serialize_only_pk",
        "serializers.test_jsonl.JsonlSerializerTestCase.test_serialize_no_only_pk_with_natural_keys",
        "serializers.test_jsonl.JsonlSerializerTestCase.test_serialize_only_pk",
        "serializers.test_xml.XmlSerializerTestCase.test_serialize_no_only_pk_with_natural_keys",
        "serializers.test_xml.XmlSerializerTestCase.test_serialize_only_pk",
    }
)

POSTGRES_KNOWN_FAILURES = frozenset(
    {
        "postgres_tests.test_aggregates.TestGeneralAggregate.test_array_agg_jsonfield",
        "postgres_tests.test_aggregates.TestGeneralAggregate.test_array_agg_jsonfield_order_by",
        "postgres_tests.test_ranges.TestRangeContainsLookup.test_datetime_range_contains",
    }
)

POSTGRES_BACKEND_KNOWN_FAILURES = frozenset(
    {
        "aggregation.tests.AggregateTestCase.test_group_by_nested_expression_with_params",
        "queries.tests.Queries5Tests.test_extra_select_literal_percent_s",
    }
)


def get_unexpected_failures(report: dict, known_failures: frozenset[str]) -> list[str]:
    """Return failures missing from `known_failures`, including any that cannot be identified."""
    failed_tests = _FAILED_TEST_PATTERN.findall(report["stderr"])
    unexpected = sorted(set(failed_tests) - known_failures)
    unidentified = report["failures"] - len(failed_tests)
    if unidentified > 0:
        unexpected.append(f"{unidentified} failure(s) without a test id")
    known_count = len(set(failed_tests) & known_failures)
    if known_count:
        print(f"[known failures] {known_count}")
    return unexpected
