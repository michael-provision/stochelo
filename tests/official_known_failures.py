"""Official Django tests that currently fail with stochelo installed.

Delete an entry once its test passes. New entries need a reason in the pull request.
"""

import re

_FAILED_TEST_PATTERN = re.compile(r"^(?:FAIL|ERROR): \S+ \(([\w.]+)\)", re.MULTILINE)

SQLITE_KNOWN_FAILURES = frozenset(
    {
        "admin_changelist.tests.ChangeListTests.test_distinct_for_inherited_m2m_in_list_filter",
        "admin_changelist.tests.ChangeListTests.test_distinct_for_m2m_in_list_filter",
        "admin_changelist.tests.ChangeListTests.test_distinct_for_many_to_many_at_second_level_in_search_fields",
        "admin_changelist.tests.ChangeListTests.test_distinct_for_through_m2m_at_second_level_in_list_filter",
        "admin_changelist.tests.ChangeListTests.test_distinct_for_through_m2m_in_list_filter",
        "foreign_object.tests.MultiColumnFKTests.test_double_nested_query",
        "foreign_object.tests.MultiColumnFKTests.test_forward_in_lookup_filters_correctly",
        "foreign_object.tests.MultiColumnFKTests.test_get_fails_on_multicolumn_mismatch",
        "foreign_object.tests.MultiColumnFKTests.test_get_succeeds_on_multicolumn_match",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_forward_ignores_invalid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_forward_returns_valid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_on_self_ignores_mismatch_columns",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_on_self_works",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_reverse_ignores_invalid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_reverse_returns_valid_members",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_foreignobject_forward",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_foreignobject_reverse",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_related_m2m_forward_works",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_related_m2m_reverse_works",
        "foreign_object.tests.MultiColumnFKTests.test_refresh_foreign_object",
        "foreign_object.tests.MultiColumnFKTests.test_reverse_query_filters_correctly",
        "foreign_object.tests.MultiColumnFKTests.test_select_related_foreignkey_forward_works",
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
        "aggregation_regress.tests.AggregationTests.test_fobj_group_by",
        "foreign_object.tests.MultiColumnFKTests.test_double_nested_query",
        "foreign_object.tests.MultiColumnFKTests.test_forward_in_lookup_filters_correctly",
        "foreign_object.tests.MultiColumnFKTests.test_get_fails_on_multicolumn_mismatch",
        "foreign_object.tests.MultiColumnFKTests.test_get_succeeds_on_multicolumn_match",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_forward_ignores_invalid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_forward_returns_valid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_on_self_ignores_mismatch_columns",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_on_self_works",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_reverse_ignores_invalid_members",
        "foreign_object.tests.MultiColumnFKTests.test_m2m_through_reverse_returns_valid_members",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_foreignobject_forward",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_foreignobject_reverse",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_related_m2m_forward_works",
        "foreign_object.tests.MultiColumnFKTests.test_prefetch_related_m2m_reverse_works",
        "foreign_object.tests.MultiColumnFKTests.test_refresh_foreign_object",
        "foreign_object.tests.MultiColumnFKTests.test_reverse_query_filters_correctly",
        "foreign_object.tests.MultiColumnFKTests.test_select_related_foreignkey_forward_works",
        "model_inheritance_regress.tests.ModelInheritanceTest.test_create_new_instance_with_pk_equals_none",
        "model_inheritance_regress.tests.ModelInheritanceTest.test_inherited_unique_field_with_form",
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
