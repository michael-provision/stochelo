from collections.abc import KeysView, ValuesView
from decimal import Decimal
import datetime
import json
import math
from typing import Any, Iterator
import uuid

from django.conf import settings
from django.db import NotSupportedError, models
from django.db.models.sql import compiler as django_sql_compiler
from django.db.transaction import TransactionManagementError
from django.db.models import Q
from django.db.models.base import ModelState
from django.db.models.expressions import BaseExpression, Combinable, Subquery
from django.db.models.fields.json import HasAnyKeys, HasKey, HasKeys, JSONExact, KeyTransform
from django.db.models.lookups import Lookup
from django.db.models.functions import (
    Abs,
    Chr,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractIsoWeekDay,
    ExtractIsoYear,
    ExtractMinute,
    ExtractMonth,
    ExtractQuarter,
    ExtractSecond,
    ExtractWeek,
    ExtractWeekDay,
    ExtractYear,
    LTrim,
    Length,
    Lower,
    Mod,
    Now,
    Power,
    RTrim,
    Repeat,
    Reverse,
    StrIndex,
    Trim,
    Trunc,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncQuarter,
    TruncSecond,
    TruncTime,
    TruncWeek,
    TruncYear,
    Upper,
)
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
    create_namedtuple_class,
)
from django.utils import timezone

from stochelo._native import (
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    hydrate_models,
    hydrate_models_with_relations,
    hydrate_named_values_list,
    hydrate_values,
    hydrate_values_list,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution

DATE_TRANSFORM_PARTS = frozenset(
    {"year", "iso_year", "quarter", "month", "week", "day", "week_day", "iso_week_day"}
)
DATETIME_TRANSFORM_PARTS = frozenset(
    {
        "year",
        "iso_year",
        "quarter",
        "month",
        "week",
        "day",
        "week_day",
        "iso_week_day",
        "hour",
        "minute",
        "second",
        "date",
        "time",
    }
)
TIME_TRANSFORM_PARTS = frozenset({"hour", "minute", "second"})
EXTRACT_FUNC_MAP: dict[type, str] = {
    ExtractYear: "year",
    ExtractIsoYear: "iso_year",
    ExtractQuarter: "quarter",
    ExtractMonth: "month",
    ExtractWeek: "week",
    ExtractDay: "day",
    ExtractWeekDay: "week_day",
    ExtractIsoWeekDay: "iso_week_day",
    ExtractHour: "hour",
    ExtractMinute: "minute",
    ExtractSecond: "second",
}
TRUNC_FUNC_MAP: dict[type, str] = {
    TruncYear: "year",
    TruncQuarter: "quarter",
    TruncMonth: "month",
    TruncWeek: "week",
    TruncDay: "day",
    TruncHour: "hour",
    TruncMinute: "minute",
    TruncSecond: "second",
}
DATE_TRUNC_KINDS = frozenset({"year", "quarter", "month", "week", "day"})
DATETIME_TRUNC_KINDS = frozenset(
    {"year", "quarter", "month", "week", "day", "hour", "minute", "second"}
)
TIME_TRUNC_KINDS = frozenset({"hour", "minute", "second"})
_SLICE12_EXPR_TYPES = (
    *EXTRACT_FUNC_MAP.keys(),
    Extract,
    *TRUNC_FUNC_MAP.keys(),
    Trunc,
    TruncDate,
    TruncTime,
    Now,
    Repeat,
    Reverse,
    StrIndex,
    Chr,
    Mod,
    Power,
)
_SUPPORTED_STD_TRANSFORMS = frozenset(
    {
        *EXTRACT_FUNC_MAP.keys(),
        TruncDate,
        TruncTime,
        Lower,
        Upper,
        Length,
        Trim,
        LTrim,
        RTrim,
        Reverse,
        Abs,
        Chr,
    }
)
_TERMINAL_LOOKUPS = frozenset(
    {
        "exact",
        "iexact",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "range",
        "isnull",
        "contains",
        "icontains",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
        "regex",
        "iregex",
    }
)
_SYNTH_INT_FIELD = models.IntegerField()
_SYNTH_CHAR_FIELD = models.CharField()
_SYNTH_DATE_FIELD = models.DateField()
_SYNTH_TIME_FIELD = models.TimeField()
_SYNTH_DATETIME_FIELD = models.DateTimeField()
_SYNTH_FLOAT_FIELD = models.FloatField()
_SYNTH_DECIMAL_FIELD = models.DecimalField()
_SQLITE_JSON_DATATYPE_VALUES = frozenset({"null", "false", "true"})
_UNSUPPORTED_JSON_TERMINAL_LOOKUPS = frozenset(
    {
        "contains",
        "icontains",
        "contained_by",
        "iexact",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
        "regex",
        "iregex",
        "range",
    }
)
_SQLITE_WIRE_UNSAFE_MARKERS = (
    "django_date_extract(",
    "django_datetime_extract(",
    "django_time_extract(",
    "django_date_trunc(",
    "django_datetime_trunc(",
    "django_time_trunc(",
    "django_datetime_cast_date(",
    "django_datetime_cast_time(",
    " REGEXP ",
    "REPEAT(",
    "REVERSE(",
    "MOD(",
    "POWER(",
)
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1


def _is_datetime_tz_safe() -> bool:
    if not settings.USE_TZ:
        return True
    return (
        getattr(settings, "TIME_ZONE", None) == "UTC"
        and timezone.get_current_timezone_name() == "UTC"
    )


def is_slice12_expr(expr: Any) -> bool:
    return type(expr) in _SLICE12_EXPR_TYPES


def sql_uses_sqlite_custom_udf(sql_str: str) -> bool:
    return any(marker in sql_str for marker in _SQLITE_WIRE_UNSAFE_MARKERS)


def build_mti_parent_chain(
    model: type[models.Model],
    get_native_schema_fn: Any,
    join_edge_cls: type,
) -> tuple[tuple[Any, ...], dict[type[models.Model], str | None]] | None:
    """Resolve a linear concrete Multi-Table Inheritance chain (`Child -> Parent -> ...`)
    into ordered non-nullable `INNER JOIN` edges and a `model -> join_key` map.
    Returns `None` for multiple/diamond inheritance, abstract/proxy links, or non-local PKs."""
    meta = model._meta
    if not meta.parents or meta.proxy or meta.abstract:
        return None
    pk = meta.pk
    if pk is None or getattr(pk, "model", None) is not model:
        return None

    parent_joins: list[Any] = []
    join_key_by_model: dict[type[models.Model], str | None] = {model: None}
    seen: set[type[models.Model]] = {model}

    cur_model = model
    prev_key: str | None = None
    depth = 0
    while cur_model._meta.parents:
        parents_dict = cur_model._meta.parents
        if len(parents_dict) != 1:
            return None
        parent_model, ptr_field = next(iter(parents_dict.items()))
        if parent_model in seen or parent_model._meta.abstract or parent_model._meta.proxy:
            return None
        if (
            ptr_field is None
            or not isinstance(ptr_field, models.OneToOneField)
            or bool(ptr_field.null)
            or getattr(ptr_field, "column", None) is None
        ):
            return None
        target_field = getattr(ptr_field, "target_field", None)
        if target_field is None or getattr(target_field, "column", None) is None:
            return None
        parent_schema = get_native_schema_fn(parent_model)
        if parent_schema is None:
            return None

        join_key = f"__mti_{depth}"
        parent_joins.append(
            join_edge_cls(
                join_key=join_key,
                parent_join_key=prev_key,
                left_col=ptr_field.column,
                target_schema=parent_schema,
                right_col=target_field.column,
                nullable=False,
                is_multi_valued=False,
                cache_name=ptr_field.name,
                reverse_cache_name=None,
            )
        )
        join_key_by_model[parent_model] = join_key
        seen.add(parent_model)
        cur_model = parent_model
        prev_key = join_key
        depth += 1

    return tuple(parent_joins), join_key_by_model


def make_initial_plan(schema: Any) -> tuple[NativeQueryPlan, dict[str, Any]]:
    """Construct the initial `NativeQueryPlan` and join map for `schema`, automatically
    attaching linear MTI auto-parent `INNER JOIN` edges when `schema.is_mti` is True."""
    plan = NativeQueryPlan(schema.native_schema)
    if not schema.is_mti:
        return plan, {}
    joins: dict[str, Any] = {}
    for edge in schema.parent_joins:
        joins[edge.join_key] = edge
        plan = plan.with_join(
            edge.join_key,
            edge.left_col,
            edge.target_schema.table,
            edge.right_col,
            False,
            [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields],
            edge.parent_join_key,
        )
    plan = plan.with_select_columns(list(schema.select_refs))
    return plan, joins


def build_slice12_scalar_expr(
    bridge: Any,
    schema: Any,
    expr: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    *,
    allow_multi_valued: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
    allow_aggregates: bool = False,
) -> tuple[Any, str | None]:
    expr_type = type(expr)

    if expr_type is Now:
        if (
            getattr(expr, "extra", None)
            or expr.template != Now.template
            or getattr(expr, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "datetime":
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.now(),
                value_kind="datetime",
                is_col=False,
                nullable=False,
                coerce_kind="datetime",
            ),
            None,
        )

    if expr_type in EXTRACT_FUNC_MAP or expr_type is Extract:
        part = (
            EXTRACT_FUNC_MAP[expr_type]
            if expr_type in EXTRACT_FUNC_MAP
            else getattr(expr, "lookup_name", None)
        )
        if part not in (
            "year",
            "iso_year",
            "quarter",
            "month",
            "week",
            "day",
            "week_day",
            "iso_week_day",
            "hour",
            "minute",
            "second",
        ):
            return None, "has_annotations_or_expressions"
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or getattr(expr, "lookup_name", None) != part
            or getattr(expr, "tzinfo", None) is not None
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind == "date":
            if part not in DATE_TRANSFORM_PARTS:
                return None, "has_annotations_or_expressions"
            source_kind = "date"
        elif arg_meta.value_kind == "datetime":
            if not _is_datetime_tz_safe():
                return None, "has_annotations_or_expressions"
            source_kind = "datetime"
        elif arg_meta.value_kind == "time":
            if part not in TIME_TRANSFORM_PARTS:
                return None, "has_annotations_or_expressions"
            source_kind = "time"
        else:
            return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        use_utc_tz = source_kind == "datetime" and bool(settings.USE_TZ)
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.date_extract(part, source_kind, arg_meta.native_expr, use_utc_tz),
                value_kind="int",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (TruncDate, TruncTime):
        expected_out = "date" if expr_type is TruncDate else "time"
        if (
            not _is_datetime_tz_safe()
            or getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or getattr(expr, "tzinfo", None) is not None
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != expected_out:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind != "datetime":
            return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        use_utc_tz = bool(settings.USE_TZ)
        native = (
            NativeExpr.trunc_date(arg_meta.native_expr, use_utc_tz)
            if expr_type is TruncDate
            else NativeExpr.trunc_time(arg_meta.native_expr, use_utc_tz)
        )
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=expected_out,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=expected_out,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in TRUNC_FUNC_MAP or expr_type is Trunc:
        kind = (
            TRUNC_FUNC_MAP[expr_type]
            if expr_type in TRUNC_FUNC_MAP
            else getattr(expr, "kind", None)
        )
        if kind not in DATETIME_TRUNC_KINDS:
            return None, "has_annotations_or_expressions"
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or getattr(expr, "tzinfo", None) is not None
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        source_kind = arg_meta.value_kind
        if source_kind not in ("date", "datetime", "time"):
            return None, "has_annotations_or_expressions"
        if source_kind == "datetime" and not _is_datetime_tz_safe():
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is None:
            output_kind = source_kind
        else:
            output_kind = bridge._output_field_value_kind(explicit_out)
            if output_kind not in ("date", "datetime", "time"):
                return None, "has_annotations_or_expressions"
        if source_kind == "date" and (output_kind != "date" or kind not in DATE_TRUNC_KINDS):
            return None, "has_annotations_or_expressions"
        if source_kind == "time" and (output_kind != "time" or kind not in TIME_TRUNC_KINDS):
            return None, "has_annotations_or_expressions"
        if source_kind == "datetime":
            if output_kind == "date" and kind not in DATE_TRUNC_KINDS:
                return None, "has_annotations_or_expressions"
            if output_kind == "time" and kind not in TIME_TRUNC_KINDS:
                return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        use_utc_tz = source_kind == "datetime" and bool(settings.USE_TZ)
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.date_trunc(
                    kind, source_kind, output_kind, arg_meta.native_expr, use_utc_tz
                ),
                value_kind=output_kind,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=output_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Repeat:
        if (
            getattr(expr, "extra", None)
            or expr.template != Repeat.template
            or expr.function != Repeat.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind not in ("str", "null"):
            return None, s_reason or "has_annotations_or_expressions"
        n_meta, n_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if n_reason is not None or n_meta is None or n_meta.value_kind not in ("int", "null"):
            return None, n_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or n_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(s_meta, n_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.repeat(s_meta.native_expr, n_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=s_meta.nullable or n_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=s_meta.ungrouped_col_refs + n_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Reverse:
        if (
            getattr(expr, "extra", None)
            or expr.template != Reverse.template
            or expr.function != Reverse.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("str", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.reverse(arg_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is StrIndex:
        if (
            getattr(expr, "extra", None)
            or expr.template != StrIndex.template
            or expr.function != StrIndex.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind not in ("str", "null"):
            return None, s_reason or "has_annotations_or_expressions"
        sub_meta, sub_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if sub_reason is not None or sub_meta is None or sub_meta.value_kind not in ("str", "null"):
            return None, sub_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or sub_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(s_meta, sub_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.str_index(s_meta.native_expr, sub_meta.native_expr),
                value_kind="int",
                is_col=False,
                nullable=s_meta.nullable or sub_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=s_meta.ungrouped_col_refs + sub_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Chr:
        if (
            getattr(expr, "extra", None)
            or expr.template != Chr.template
            or expr.function != Chr.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("int", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.chr_func(arg_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="str",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (Mod, Power):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        a_meta, a_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if a_reason is not None or a_meta is None:
            return None, a_reason or "has_annotations_or_expressions"
        b_meta, b_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if b_reason is not None or b_meta is None:
            return None, b_reason or "has_annotations_or_expressions"
        allowed_num = ("int", "float", "decimal", "null")
        if a_meta.value_kind not in allowed_num or b_meta.value_kind not in allowed_num:
            return None, "has_annotations_or_expressions"
        non_null_kinds = {a_meta.value_kind, b_meta.value_kind} - {"null"}
        if expr_type is Power and "decimal" in non_null_kinds and "float" in non_null_kinds:
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            if not non_null_kinds:
                return None, "has_annotations_or_expressions"
            res_kind = "decimal" if "decimal" in non_null_kinds else "float"
        has_agg = a_meta.contains_agg or b_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(a_meta, b_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        if expr_type is Mod:
            native = NativeExpr.math_mod(
                a_meta.native_expr,
                b_meta.native_expr,
                a_meta.value_kind == "float",
                b_meta.value_kind == "float",
            )
        else:
            native = NativeExpr.math_power(a_meta.native_expr, b_meta.native_expr)
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=True,
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=a_meta.ungrouped_col_refs + b_meta.ungrouped_col_refs,
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def build_expr_wrapper_q(
    bridge: Any,
    schema: Any,
    q_expr: Q,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    *,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[Any, str | None]:
    if type(q_expr) is not Q:
        return None, "has_annotations_or_expressions"
    cond_wf, cond_hf, cond_joins, cond_reason, cond_empty = bridge.build_native_filter(
        schema,
        (q_expr,),
        {},
        annotations=annotations,
        under_negation=False,
        existing_multi_valued_joins=frozenset(),
        outer_ctx=outer_ctx,
        allow_antijoin=False,
        subquery_dbs=subquery_dbs,
    )
    if cond_reason is not None or cond_hf is not None:
        return None, cond_reason or "has_annotations_or_expressions"
    if any(edge.is_multi_valued for edge in cond_joins.values()):
        return None, "has_joins_or_relations"
    bridge._record_edges(required_joins, list(cond_joins.values()))
    if cond_empty or cond_wf is None:
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.bool_filter(NativeFilter.always_true()),
                value_kind="bool",
                is_col=False,
                nullable=False,
                coerce_kind="bool",
            ),
            None,
        )
    return (
        bridge.ScalarExprMeta(
            native_expr=NativeExpr.bool_filter(cond_wf),
            value_kind="bool",
            is_col=False,
            nullable=(not bool(q_expr.negated)),
            coerce_kind="bool",
        ),
        None,
    )


def _synth_field_for_kind(val_kind: str) -> models.Field | None:
    if val_kind == "int":
        return _SYNTH_INT_FIELD
    if val_kind == "str":
        return _SYNTH_CHAR_FIELD
    if val_kind == "date":
        return _SYNTH_DATE_FIELD
    if val_kind == "time":
        return _SYNTH_TIME_FIELD
    if val_kind == "datetime":
        return _SYNTH_DATETIME_FIELD
    if val_kind == "float":
        return _SYNTH_FLOAT_FIELD
    if val_kind == "decimal":
        return _SYNTH_DECIMAL_FIELD
    return None


def _is_standard_transform_class(field: models.Field, transform_name: str) -> type | None:
    tf = field.get_transform(transform_name)
    if tf is None:
        return None
    if tf in _SUPPORTED_STD_TRANSFORMS:
        return tf
    return None


def has_supported_transform(field: models.Field, transform_name: str) -> bool:
    return _is_standard_transform_class(field, transform_name) is not None


def _prep_transform_scalar(
    val_kind: str, value: Any, lookup_name: str, bridge: Any
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if val_kind == "int":
        if (type(value) is int or (isinstance(value, int) and not isinstance(value, bool))) and (
            _I64_MIN <= int(value) <= _I64_MAX
        ):
            return True, int(value)
        return False, None
    if val_kind == "float":
        if (type(value) in (float, int) or (isinstance(value, int) and not isinstance(value, bool))) and math.isfinite(float(value)):
            return True, float(value)
        return False, None
    if val_kind == "str":
        if type(value) is str:
            return True, value
        if isinstance(value, str):
            return True, str(value)
        if isinstance(value, uuid.UUID) or type(value) is int:
            return True, str(value)
        return False, None
    if val_kind == "date":
        if type(value) is datetime.date:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DATE_FIELD, value, lookup_name)
        return False, None
    if val_kind == "time":
        if type(value) is datetime.time and value.tzinfo is None:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_TIME_FIELD, value, lookup_name)
        return False, None
    if val_kind == "decimal":
        if isinstance(value, Decimal) and value.is_finite():
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DECIMAL_FIELD, value, lookup_name)
        if type(value) is int and _I64_MIN <= value <= _I64_MAX:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DECIMAL_FIELD, Decimal(value), lookup_name)
        return False, None
    return False, None


def apply_transform_chain_to_expr(
    initial_expr: NativeExpr,
    initial_kind: str,
    initial_field: models.Field,
    segments: list[str],
    *,
    allow_chr_under_negation_nullable: bool = True,
) -> tuple[NativeExpr, str, models.Field, list[tuple[type, str]], str | None] | None:
    if not segments:
        return None
    cur_expr = initial_expr
    cur_kind = initial_kind
    cur_field = initial_field
    cur_coerce: str | None = None
    tf_chain: list[tuple[type, str]] = []

    for seg in segments:
        tf = None
        if tf_chain:
            prev_tf = tf_chain[-1][0]
            found_prev = prev_tf.get_lookups().get(seg)
            if found_prev is not None:
                if found_prev in _SUPPORTED_STD_TRANSFORMS:
                    tf = found_prev
                else:
                    return None
        if tf is None:
            tf = _is_standard_transform_class(cur_field, seg)
        if tf is None:
            return None
        if tf in EXTRACT_FUNC_MAP:
            part = EXTRACT_FUNC_MAP[tf]
            if cur_kind == "date":
                if part not in DATE_TRANSFORM_PARTS:
                    return None
                src_kind = "date"
            elif cur_kind == "datetime":
                if not _is_datetime_tz_safe():
                    return None
                src_kind = "datetime"
            elif cur_kind == "time":
                if part not in TIME_TRANSFORM_PARTS:
                    return None
                src_kind = "time"
            else:
                return None
            use_utc_tz = src_kind == "datetime" and bool(settings.USE_TZ)
            cur_expr = NativeExpr.date_extract(part, src_kind, cur_expr, use_utc_tz)
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf is TruncDate:
            if cur_kind != "datetime" or not _is_datetime_tz_safe():
                return None
            cur_expr = NativeExpr.trunc_date(cur_expr, bool(settings.USE_TZ))
            cur_kind = "date"
            cur_field = _SYNTH_DATE_FIELD
            cur_coerce = "date"
        elif tf is TruncTime:
            if cur_kind != "datetime" or not _is_datetime_tz_safe():
                return None
            cur_expr = NativeExpr.trunc_time(cur_expr, bool(settings.USE_TZ))
            cur_kind = "time"
            cur_field = _SYNTH_TIME_FIELD
            cur_coerce = "time"
        elif tf in (Lower, Upper):
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.func("lower" if tf is Lower else "upper", cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Length:
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.func("length", cur_expr)
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf in (Trim, LTrim, RTrim):
            if cur_kind != "str":
                return None
            fn_name = "trim" if tf is Trim else ("ltrim" if tf is LTrim else "rtrim")
            cur_expr = NativeExpr.ext_unary(fn_name, cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Reverse:
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.reverse(cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Abs:
            if cur_kind not in ("int", "float", "decimal"):
                return None
            cur_expr = NativeExpr.ext_unary("abs", cur_expr)
            if cur_kind == "decimal":
                cur_expr = NativeExpr.cast_numeric(cur_expr)
                cur_coerce = "decimal"
            else:
                cur_coerce = None
        elif tf is Chr:
            if cur_kind != "int" or not allow_chr_under_negation_nullable:
                return None
            cur_expr = NativeExpr.chr_func(cur_expr)
            cur_kind = "str"
            cur_field = _SYNTH_CHAR_FIELD
            cur_coerce = None
        else:
            return None
        tf_chain.append((tf, seg))

    return cur_expr, cur_kind, cur_field, tf_chain, cur_coerce


def build_transform_chain_filter(
    bridge: Any,
    schema: Any,
    spec: Any | None,
    initial_expr: NativeExpr,
    initial_kind: str,
    initial_field: models.Field,
    initial_nullable: bool,
    segments: list[str],
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    under_negation: bool,
    outer_ctx: Any,
    *,
    guard_lhs_null: bool = True,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if not segments:
        return None, "has_unsupported_lookup"

    if len(segments) >= 2 and segments[-1] in _TERMINAL_LOOKUPS:
        tf_segments = segments[:-1]
        terminal_lookup = segments[-1]
    else:
        tf_segments = segments
        terminal_lookup = "exact"

    applied = apply_transform_chain_to_expr(
        initial_expr,
        initial_kind,
        initial_field,
        tf_segments,
        allow_chr_under_negation_nullable=not (under_negation and initial_nullable),
    )
    if applied is None:
        return None, "has_unsupported_lookup"
    cur_expr, cur_kind, cur_field, tf_chain, _ = applied

    last_tf = tf_chain[-1][0]
    tf_lookup_cls = last_tf.get_lookups().get(terminal_lookup)
    if tf_lookup_cls is not None:
        if not issubclass(tf_lookup_cls, Lookup) or getattr(tf_lookup_cls, "__module__", "") != "django.db.models.lookups":
            return None, "has_unsupported_lookup"
    elif not bridge._lookup_class_is_standard(cur_field, terminal_lookup):
        return None, "has_unsupported_lookup"

    # Match Django's index-friendly YearLookup bounds optimization for direct integer comparisons
    # on DateField / DateTimeField `year` and `iso_year` transforms.
    if (
        spec is not None
        and len(tf_chain) == 1
        and last_tf in (ExtractYear, ExtractIsoYear)
        and terminal_lookup in ("exact", "gt", "gte", "lt", "lte")
        and type(value) is int
    ):
        is_iso = last_tf is ExtractIsoYear
        max_year = 9998 if is_iso else 9999
        if not (1 <= value <= max_year):
            return None, "has_unsupported_lookup"
        target = spec.field.target_field if spec.is_foreign_key else spec.field
        if spec.is_date:
            if is_iso:
                start_d = datetime.date.fromisocalendar(value, 1, 1)
                finish_d = datetime.date.fromisocalendar(value + 1, 1, 1) - datetime.timedelta(days=1)
            else:
                start_d = datetime.date(value, 1, 1)
                finish_d = datetime.date(value, 12, 31)
            start_v = bridge.DeferredDbPrep(target, start_d, terminal_lookup)
            finish_v = bridge.DeferredDbPrep(target, finish_d, terminal_lookup)
        else:
            tz = datetime.timezone.utc if settings.USE_TZ else None
            if is_iso:
                start_dt = datetime.datetime.fromisocalendar(value, 1, 1)
                finish_dt = datetime.datetime.fromisocalendar(value + 1, 1, 1) - datetime.timedelta(
                    microseconds=1
                )
                if tz is not None:
                    start_dt = start_dt.replace(tzinfo=tz)
                    finish_dt = finish_dt.replace(tzinfo=tz)
            else:
                start_dt = datetime.datetime(value, 1, 1, 0, 0, 0, tzinfo=tz)
                finish_dt = datetime.datetime(value, 12, 31, 23, 59, 59, 999999, tzinfo=tz)
            start_v = bridge.DeferredDbPrep(target, start_dt, terminal_lookup)
            finish_v = bridge.DeferredDbPrep(target, finish_dt, terminal_lookup)
        if terminal_lookup == "exact":
            return NativeFilter.atom(spec.column, "range", (start_v, finish_v), join_key), None
        if terminal_lookup == "gt":
            return NativeFilter.atom(spec.column, "gt", finish_v, join_key), None
        if terminal_lookup == "gte":
            return NativeFilter.atom(spec.column, "gte", start_v, join_key), None
        if terminal_lookup == "lt":
            return NativeFilter.atom(spec.column, "lt", start_v, join_key), None
        return NativeFilter.atom(spec.column, "lte", finish_v, join_key), None

    if terminal_lookup == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        op = "isnull_true" if value else "isnull_false"
        return (
            NativeFilter.expr_cmp(
                cur_expr, op, None, guard_lhs_null=False, guard_rhs_null=False
            ),
            None,
        )

    if terminal_lookup == "exact" and value is None:
        return (
            NativeFilter.expr_cmp(
                cur_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
            ),
            None,
        )

    if terminal_lookup == "in" and isinstance(value, (QuerySet, Subquery)):
        sub_plan, sub_kind, sub_nullable, reason = bridge.build_native_subquery_plan(
            value,
            schema,
            annotations,
            required_joins,
            for_exists=False,
            for_in=True,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or sub_plan is None or sub_kind is None:
            return None, reason or "has_annotations_or_expressions"
        if not bridge._kinds_comparable(cur_kind, sub_kind):
            return None, "has_annotations_or_expressions"
        if under_negation and sub_nullable:
            return None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_in_subquery(cur_expr, sub_plan, guard_lhs_null=guard_lhs_null),
            None,
        )

    if isinstance(value, QuerySet):
        return None, "has_annotations_or_expressions"

    if isinstance(value, (BaseExpression, Combinable)):
        if terminal_lookup not in bridge.EXPR_CMP_LOOKUPS:
            return None, "has_annotations_or_expressions"
        rhs_meta, reason = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or rhs_meta is None or rhs_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        if rhs_meta.value_kind == "null":
            return None, "has_annotations_or_expressions"
        if not bridge._kinds_comparable(cur_kind, rhs_meta.value_kind):
            return None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_cmp(
                cur_expr,
                terminal_lookup,
                rhs_meta.native_expr,
                guard_lhs_null=guard_lhs_null,
                guard_rhs_null=(bridge._rhs_needs_null_guard(rhs_meta) if guard_lhs_null else False),
            ),
            None,
        )

    if terminal_lookup in bridge.EXPR_CMP_LOOKUPS:
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = _prep_transform_scalar(cur_kind, value, terminal_lookup, bridge)
        if not ok:
            return None, "has_unsupported_lookup"
        rhs_lit = NativeExpr.lit(prepped)
        if cur_kind == "decimal":
            rhs_lit = NativeExpr.cast_numeric(rhs_lit)
        return (
            NativeFilter.expr_cmp(
                cur_expr,
                terminal_lookup,
                rhs_lit,
                guard_lhs_null=guard_lhs_null,
                guard_rhs_null=False,
            ),
            None,
        )

    if terminal_lookup == "in":
        if cur_kind == "decimal":
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        prepped_items: list[Any] = []
        for item in value:
            if item is None:
                prepped_items.append(None)
                continue
            ok, prepped = _prep_transform_scalar(cur_kind, item, "in", bridge)
            if not ok:
                return None, "has_unsupported_lookup"
            prepped_items.append(prepped)
        return NativeFilter.expr_in_list(cur_expr, prepped_items, guard_lhs_null=guard_lhs_null), None

    if terminal_lookup == "range":
        if cur_kind == "decimal":
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if lo_raw is None or hi_raw is None:
            return None, "has_unsupported_lookup"
        ok_lo, lo = _prep_transform_scalar(cur_kind, lo_raw, "range", bridge)
        ok_hi, hi = _prep_transform_scalar(cur_kind, hi_raw, "range", bridge)
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.expr_range(cur_expr, lo, hi, guard_lhs_null=guard_lhs_null), None

    if terminal_lookup in bridge.TEXT_LOOKUPS:
        if cur_kind != "str":
            return None, "has_unsupported_lookup"
        if type(value) is str:
            val_str = value
        elif isinstance(value, str):
            val_str = str(value)
        elif isinstance(value, uuid.UUID) or type(value) is int:
            val_str = str(value)
        else:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_text_lookup(
                cur_expr, terminal_lookup, val_str, guard_lhs_null=guard_lhs_null
            ),
            None,
        )

    return None, "has_unsupported_lookup"


def build_datetime_transform_filter(
    bridge: Any,
    schema: Any,
    spec: Any,
    transform_name: str,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    under_negation: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    segments = [transform_name] if lookup_name == "exact" else [transform_name, lookup_name]
    return build_transform_chain_filter(
        bridge,
        schema,
        spec,
        NativeExpr.col(spec.column, join_key),
        bridge._field_value_kind(spec),
        spec.field,
        spec.nullable,
        segments,
        value,
        join_key,
        annotations,
        required_joins,
        under_negation,
        outer_ctx,
        guard_lhs_null=True,
        subquery_dbs=subquery_dbs,
    )


def build_json_path_filter(
    bridge: Any,
    spec: Any,
    segments: list[str],
    value: Any,
    join_key: str | None,
) -> tuple[NativeFilter | None, str | None]:
    if not segments or not spec.is_json:
        return None, "has_unsupported_lookup"
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return None, "has_annotations_or_expressions"
    if spec.field.get_lookup("exact") is not JSONExact:
        return None, "has_unsupported_lookup"

    target = spec.field.target_field if spec.is_foreign_key else spec.field
    last = segments[-1]
    is_nested = len(segments) >= 2

    if last == "has_key":
        if is_nested and KeyTransform.get_class_lookups().get("has_key") is not None:
            return None, "has_unsupported_lookup"
        if spec.field.get_lookup("has_key") is not HasKey:
            return None, "has_unsupported_lookup"
        if not isinstance(value, str):
            return None, "has_unsupported_lookup"
        key_str = value if type(value) is str else str.__str__(value)
        return NativeFilter.json_has_key(spec.column, segments[:-1], key_str, join_key), None

    if last in ("has_keys", "has_any_keys"):
        if is_nested and KeyTransform.get_class_lookups().get(last) is not None:
            return None, "has_unsupported_lookup"
        expected_cls = HasKeys if last == "has_keys" else HasAnyKeys
        if spec.field.get_lookup(last) is not expected_cls:
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple, set, frozenset, dict, KeysView, ValuesView)):
            return None, "has_unsupported_lookup"
        prepped_keys: list[str] = []
        for item in value:
            if isinstance(item, (BaseExpression, Combinable, QuerySet)):
                return None, "has_annotations_or_expressions"
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                return None, "has_unsupported_lookup"
            prepped_keys.append(str(item))
        if not prepped_keys:
            return None, "has_unsupported_lookup"
        ctor = NativeFilter.json_has_keys if last == "has_keys" else NativeFilter.json_has_any_keys
        return ctor(spec.column, segments[:-1], prepped_keys, join_key), None

    if last == "isnull" and is_nested:
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.json_isnull(spec.column, segments[:-1], value, join_key), None

    if getattr(target, "encoder", None) is not None:
        return None, "has_unsupported_lookup"

    if last in ("gt", "gte", "lt", "lte") and len(segments) >= 2:
        t = type(value)
        if t is int and _I64_MIN <= value <= _I64_MAX:
            sqlite_val = value
        elif t is float and math.isfinite(value):
            sqlite_val = value
        elif t is str:
            sqlite_val = value
        else:
            return None, "has_unsupported_lookup"
        pg_val = bridge.DeferredDbPrep(target, value, last)
        return NativeFilter.json_cmp(spec.column, segments[:-1], last, sqlite_val, pg_val, join_key), None

    if last == "in" and len(segments) >= 2:
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        sqlite_items: list[tuple[str, bool]] = []
        pg_vals: list[Any] = []
        for item in value:
            if item is None:
                continue
            if not bridge._is_valid_json_value(item):
                return None, "has_unsupported_lookup"
            jstr = json.dumps(item)
            sqlite_items.append((jstr, jstr in _SQLITE_JSON_DATATYPE_VALUES))
            pg_vals.append(bridge.DeferredDbPrep(target, item, "in"))
        return NativeFilter.json_in_list(spec.column, segments[:-1], sqlite_items, pg_vals, join_key), None

    if last in _UNSUPPORTED_JSON_TERMINAL_LOOKUPS:
        return None, "has_unsupported_lookup"

    if last == "exact" and len(segments) >= 2:
        path = segments[:-1]
    else:
        path = segments

    if not bridge._is_valid_json_value(value):
        return None, "has_unsupported_lookup"
    jstr = json.dumps(value)
    is_dt = jstr in _SQLITE_JSON_DATATYPE_VALUES
    pg_val = bridge.DeferredDbPrep(target, value, "exact")
    return NativeFilter.json_exact(spec.column, path, jstr, is_dt, pg_val, join_key), None


def _resolve_iterator_for_update(
    for_update: tuple[bool, bool, tuple[str, ...], bool] | None,
    conn: Any,
    iterable_cls: Any,
    plan: NativeQueryPlan,
    select_related_keys: tuple[str, ...],
) -> tuple[bool, tuple[bool, bool, bool, list[str | None]] | None, str | None]:
    if for_update is None or not conn.features.has_select_for_update:
        return True, None, None
    if plan.has_group_by() or plan.is_distinct():
        return False, None, "has_annotations_or_expressions"
    nowait, skip_locked, of, no_key = for_update
    of_join_keys: list[str | None] = []
    if of:
        if iterable_cls is not ModelIterable:
            return False, None, "has_annotations_or_expressions"
        sr_set = set(select_related_keys)
        for name in of:
            if name == "self":
                of_join_keys.append(None)
            elif name in sr_set:
                of_join_keys.append(name)
            else:
                return False, None, "has_joins_or_relations"
    return True, (nowait, skip_locked, no_key, of_join_keys), None


def _resolve_iterator_deferred_projection(
    schema: Any,
    deferred: tuple[frozenset[str], bool],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, Any],
) -> tuple[bool, tuple[Any, ...] | None, dict[str, tuple[Any, ...]] | None]:
    fields_set, is_defer = deferred
    if not fields_set:
        return (
            True,
            schema.concrete_fields,
            (
                {jk: joins_by_key[jk].target_schema.concrete_fields for jk in select_related_keys}
                if select_related_keys
                else {}
            ),
        )
    if schema.is_mti:
        return False, None, None

    sr_set = set(select_related_keys)
    base_names: set[str] = set()
    rel_names_by_key: dict[str, set[str]] = {jk: set() for jk in select_related_keys}

    for entry in fields_set:
        if "__" in entry:
            prefix, leaf = entry.rsplit("__", 1)
            if prefix not in sr_set:
                return False, None, None
            t_schema = joins_by_key[prefix].target_schema
            if is_defer and leaf == "pk" and t_schema.pk_spec.name != "pk":
                return False, None, None
            if leaf not in t_schema.fields_by_lookup_name:
                return False, None, None
            rel_names_by_key[prefix].add(leaf)
        else:
            if is_defer and entry == "pk" and schema.pk_spec.name != "pk":
                return False, None, None
            if entry not in schema.fields_by_lookup_name:
                return False, None, None
            base_names.add(entry)

    base_attnames = {schema.fields_by_lookup_name[n].attname for n in base_names}
    rel_attnames_by_key: dict[str, set[str]] = {
        jk: {joins_by_key[jk].target_schema.fields_by_lookup_name[n].attname for n in rel_names_by_key[jk]}
        for jk in select_related_keys
    }

    required_fk_by_parent: dict[str | None, set[str]] = {None: set()}
    for jk in select_related_keys:
        required_fk_by_parent[jk] = set()
    rel_full_load: set[str] = set()

    for jk in select_related_keys:
        edge = joins_by_key[jk]
        parent_jk = edge.parent_join_key
        parent_schema = schema if parent_jk is None else joins_by_key[parent_jk].target_schema
        parent_attnames = base_attnames if parent_jk is None else rel_attnames_by_key[parent_jk]
        fk = parent_schema.forward_fks_by_name.get(edge.cache_name)
        fk_att = fk.fk_attname if fk is not None else None
        if is_defer:
            if fk_att is not None and fk_att in parent_attnames:
                return False, None, None
        else:
            if fk is None:
                return False, None, None
            has_rel_sub = bool(rel_names_by_key[jk]) or any(
                other.startswith(f"{jk}__") and rel_names_by_key[other]
                for other in select_related_keys
            )
            fk_selected = (fk_att in parent_attnames) or (
                parent_jk is not None and parent_jk in rel_full_load
            )
            if not fk_selected and not has_rel_sub:
                return False, None, None
            if fk_selected and not has_rel_sub:
                rel_full_load.add(jk)
            required_fk_by_parent[parent_jk].add(fk_att)

    pk_att = schema.pk_spec.attname
    if is_defer:
        base_specs = tuple(
            s for s in schema.concrete_fields if s.attname == pk_att or s.attname not in base_attnames
        )
    else:
        keep_base = base_attnames | required_fk_by_parent[None] | {pk_att}
        base_specs = tuple(s for s in schema.concrete_fields if s.attname in keep_base)

    rel_specs_by_key: dict[str, tuple[Any, ...]] = {}
    for jk in select_related_keys:
        t_schema = joins_by_key[jk].target_schema
        t_pk_att = t_schema.pk_spec.attname
        t_atts = rel_attnames_by_key[jk]
        if is_defer:
            rel_specs_by_key[jk] = tuple(
                s for s in t_schema.concrete_fields if s.attname == t_pk_att or s.attname not in t_atts
            )
        elif jk in rel_full_load:
            rel_specs_by_key[jk] = t_schema.concrete_fields
        else:
            keep_rel = t_atts | required_fk_by_parent[jk] | {t_pk_att}
            rel_specs_by_key[jk] = tuple(
                s for s in t_schema.concrete_fields if s.attname in keep_rel
            )

    return True, base_specs, rel_specs_by_key


def native_queryset_iterator(
    qs: QuerySet,
    chunk_size: int | None,
    orig_iterator: Any,
    patch_mod: Any,
) -> Iterator[Any]:
    if chunk_size is None:
        if qs._prefetch_related_lookups:
            raise ValueError(
                "chunk_size must be provided when using QuerySet.iterator() after "
                "prefetch_related()."
            )
    elif chunk_size <= 0:
        raise ValueError("Chunk size must be strictly positive.")

    if getattr(qs, "_native_combinator_plan", None) is not None:
        record_fallback_execution("has_annotations_or_expressions")
        return orig_iterator(qs, chunk_size=chunk_size)

    ok, reason, conn = patch_mod._can_execute_plan(qs)
    select_related_keys: tuple[str, ...] = getattr(qs, "_native_select_related", ())
    joins_by_key: dict[str, Any] = getattr(qs, "_native_joins", {})
    annotations: dict[str, Any] = getattr(qs, "_native_annotations", {})
    selected_annotations = {k: v for k, v in annotations.items() if v.selected}
    has_expr_order: bool = getattr(qs, "_native_has_expr_order", False)
    deferred: tuple[frozenset[str], bool] = getattr(qs, "_native_deferred", (frozenset(), True))
    for_update = getattr(qs, "_native_for_update", None)

    base_specs: tuple[Any, ...] | None = None
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None = None
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None = None

    if ok:
        plan_check: NativeQueryPlan = qs._native_plan
        iterable_cls = qs._iterable_class
        schema = qs._native_schema
        if qs._prefetch_related_lookups and iterable_cls is not ModelIterable:
            ok = False
            reason = "has_joins_or_relations"
        if ok and plan_check.has_distinct_on():
            if conn.features.can_distinct_on_fields and (
                plan_check.has_group_by() or getattr(qs, "_native_has_agg_annotations", False)
            ):
                ok = False
                reason = "distinct_on_fields"
        if ok and plan_check.is_distinct() and not plan_check.has_distinct_on() and (
            selected_annotations or has_expr_order
        ):
            ok = False
            reason = "distinct_on_fields"
        if ok:
            ok_fu, for_update_args, fu_reason = _resolve_iterator_for_update(
                for_update, conn, iterable_cls, plan_check, select_related_keys
            )
            if not ok_fu:
                ok = False
                reason = fu_reason
        if ok and iterable_cls is ModelIterable:
            is_deferred_active = bool(deferred[0])
            if is_deferred_active and plan_check.has_group_by():
                ok = False
                reason = "has_annotations_or_expressions"
            else:
                ok_def, base_specs, rel_specs_by_key = _resolve_iterator_deferred_projection(
                    schema, deferred, select_related_keys, joins_by_key
                )
                if not ok_def:
                    ok = False
                    reason = "has_unsupported_lookup"
        elif ok and iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"
        if ok and plan_check.is_distinct() and not plan_check.has_distinct_on():
            if iterable_cls is ModelIterable:
                assert base_specs is not None and rel_specs_by_key is not None
                selected_set = {(s.parent_join_key, s.column) for s in base_specs}
                for jk in select_related_keys:
                    for t_spec in rel_specs_by_key[jk]:
                        selected_set.add((jk, t_spec.column))
            else:
                selected_set = set(qs._native_select_refs)
            if any(ref not in selected_set for ref in plan_check.effective_order_refs()):
                ok = False
                reason = "distinct_on_fields"

    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return orig_iterator(qs, chunk_size=chunk_size)

    return _stream_native_iterator(
        qs,
        conn,
        chunk_size,
        select_related_keys,
        joins_by_key,
        selected_annotations,
        deferred,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        patch_mod,
    )


def _stream_native_iterator(
    qs: QuerySet,
    conn: Any,
    chunk_size: int | None,
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, Any],
    selected_annotations: dict[str, Any],
    deferred: tuple[frozenset[str], bool],
    base_specs: tuple[Any, ...] | None,
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None,
    patch_mod: Any,
) -> Iterator[Any]:
    plan: NativeQueryPlan = qs._native_plan
    schema = qs._native_schema
    iterable_cls = qs._iterable_class
    is_sqlite = conn.vendor == "sqlite"
    is_deferred_active = bool(deferred[0])

    rel_offsets: list[tuple[str, Any, int, int | None, tuple[Any, ...]]] = []
    ann_aliases: tuple[str, ...] = ()

    if iterable_cls is ModelIterable:
        assert base_specs is not None and rel_specs_by_key is not None
        if selected_annotations or select_related_keys or is_deferred_active:
            model_items: list[tuple[str, Any]] = [
                ("col", (spec.parent_join_key, spec.column)) for spec in base_specs
            ]
            ann_names_list: list[str] = []
            for alias, ann in selected_annotations.items():
                ann_names_list.append(alias)
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            ann_aliases = tuple(ann_names_list)

            key_to_rel_idx: dict[str, int] = {}
            extra_group_cols: list[tuple[str | None, str]] = []
            for idx, join_key in enumerate(select_related_keys):
                edge = joins_by_key[join_key]
                key_to_rel_idx[join_key] = idx
                parent_rel_idx = (
                    None
                    if edge.parent_join_key is None
                    else key_to_rel_idx.get(edge.parent_join_key)
                )
                col_start = len(model_items)
                t_specs = rel_specs_by_key[join_key]
                rel_offsets.append((join_key, edge, col_start, parent_rel_idx, t_specs))
                for t_spec in t_specs:
                    model_items.append(("col", (join_key, t_spec.column)))
                    if plan.has_group_by():
                        extra_group_cols.append((join_key, t_spec.column))
            exec_items = tuple(model_items)
            exec_plan = plan.with_select_items(patch_mod._to_rust_select_items(exec_items))
            if extra_group_cols:
                full_group = [
                    (spec.parent_join_key, spec.column) for spec in base_specs
                ] + extra_group_cols
                exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_items = ()
            exec_plan = plan
    else:
        exec_items = qs._native_select_items
        exec_plan = plan

    exec_plan, joins_by_key = patch_mod.attach_default_ordering_joins(
        exec_plan,
        schema,
        joins_by_key,
        bool(getattr(qs, "_native_order_explicit", False)),
    )

    if for_update_args is not None:
        exec_plan = exec_plan.with_for_update(*for_update_args)

    is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return

    if exec_plan.has_distinct_on() and not conn.features.can_distinct_on_fields:
        raise NotSupportedError(
            "DISTINCT ON fields is not supported by this database backend"
        )

    if for_update_args is not None and conn.get_autocommit():
        raise TransactionManagementError(
            "select_for_update cannot be used outside of a transaction."
        )

    if (
        iterable_cls is ModelIterable
        and not selected_annotations
        and not select_related_keys
        and not is_deferred_active
    ):
        bool_mask_t, converters = patch_mod.resolve_colref_converters(
            schema, qs._native_select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        coercions: list[tuple[int, str]] = []
    else:
        bool_mask, converters, coercions = patch_mod._resolve_items_converters(
            schema, exec_items, joins_by_key, conn
        )

    base_field_attnames: tuple[str, ...] = ()
    base_attnames: tuple[str, ...] = ()
    rel_payload: list[Any] = []
    base_bool: list[bool] = bool_mask
    named_tuple_cls = None
    use_rust_hydrate = True

    if iterable_cls is ModelIterable:
        assert base_specs is not None
        use_rust_hydrate = patch_mod.can_hydrate_model_natively(schema) and all(
            patch_mod.can_hydrate_model_natively(joins_by_key[jk].target_schema)
            for jk in select_related_keys
        )
        base_field_attnames = (
            tuple(s.attname for s in base_specs) if is_deferred_active else schema.attnames
        )
        base_attnames = base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
        if rel_offsets:
            base_len = len(base_attnames)
            base_bool = bool_mask[:base_len]
            for _join_key, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
                target_schema = edge.target_schema
                t_len = len(t_specs)
                t_bool = bool_mask[col_start : col_start + t_len]
                t_attnames = tuple(s.attname for s in t_specs)
                t_pk_idx = next(
                    i for i, s in enumerate(t_specs) if s.attname == target_schema.pk_spec.attname
                )
                rel_payload.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        t_attnames,
                        t_bool,
                        col_start,
                        col_start + t_pk_idx,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
    elif iterable_cls is NamedValuesListIterable:
        named_tuple_cls = create_namedtuple_class(*qs._native_select_keys)

    db_alias = qs.db
    model_cls = qs.model
    select_keys = qs._native_select_keys
    prefetch_lookups = tuple(qs._prefetch_related_lookups) if qs._prefetch_related_lookups else ()

    def _hydrate_batch(rows: list[tuple[Any, ...]]) -> list[Any]:
        if converters:
            rows = patch_mod.apply_row_converters(rows, converters, conn)
        if coercions:
            rows = patch_mod.apply_row_coercions(rows, coercions, is_sqlite, conn=conn)
        if iterable_cls is ModelIterable:
            if not use_rust_hydrate:
                batch = patch_mod.hydrate_models_from_db(
                    model_cls,
                    db_alias,
                    base_field_attnames,
                    bool_mask,
                    rows,
                    ann_aliases=ann_aliases,
                    rel_payload=rel_payload if rel_payload else None,
                )
            elif rel_payload:
                batch = hydrate_models_with_relations(
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_bool,
                    rel_payload,
                    rows,
                )
            else:
                batch = hydrate_models(
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    bool_mask,
                    rows,
                )
            if qs._known_related_objects and batch:
                patch_mod._apply_known_related_objects(qs, batch)
            if prefetch_lookups and batch:
                patch_mod.run_native_prefetch_related(batch, prefetch_lookups, db_alias)
            return batch
        if iterable_cls is ValuesIterable:
            return hydrate_values(select_keys, bool_mask, rows)
        if iterable_cls is FlatValuesListIterable:
            return hydrate_values_list(bool_mask, True, rows)
        if iterable_cls is NamedValuesListIterable:
            return hydrate_named_values_list(named_tuple_cls, bool_mask, rows)
        return hydrate_values_list(bool_mask, False, rows)

    effective_chunk_size = 2000 if chunk_size is None else chunk_size
    use_chunked_fetch = not conn.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
    cursor = conn.chunked_cursor() if use_chunked_fetch else conn.cursor()
    try:
        cursor.execute(sql_str, patch_mod.resolve_db_params(params, conn))
    except Exception:
        cursor.close()
        raise

    record_native_execution(empty_short_circuit=False)
    sentinel = conn.features.empty_fetchmany_value
    chunks = django_sql_compiler.cursor_iter(cursor, sentinel, None, effective_chunk_size)

    def _emit_chunks(chunk_iter: Iterator[list[tuple[Any, ...]]]) -> Iterator[Any]:
        if not prefetch_lookups:
            for rows in chunk_iter:
                yield from _hydrate_batch(rows)
            return
        buf: list[tuple[Any, ...]] = []
        for rows in chunk_iter:
            if not buf and len(rows) == effective_chunk_size:
                yield from _hydrate_batch(rows)
                continue
            buf.extend(rows)
            while len(buf) >= effective_chunk_size:
                yield from _hydrate_batch(buf[:effective_chunk_size])
                del buf[:effective_chunk_size]
        if buf:
            yield from _hydrate_batch(buf)

    if not use_chunked_fetch or not conn.features.can_use_chunked_reads:
        try:
            materialized = list(chunks)
        finally:
            chunks.close()
        yield from _emit_chunks(iter(materialized))
        return

    try:
        yield from _emit_chunks(chunks)
    finally:
        chunks.close()
