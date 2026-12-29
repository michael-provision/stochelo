from collections.abc import Callable, Iterable, KeysView, ValuesView
from dataclasses import dataclass, replace
import datetime
from decimal import Context as DecimalContext, Decimal, InvalidOperation
import json
import math
import os
import sys
import threading
from typing import Any, Literal, cast
import uuid
import warnings
import weakref

from stochelo.oplog import _OPS_EMPTY, _has_op_kind, _iter_ops, _ordering_terms, _push_op
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query

import django
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import File
from django.db import NotSupportedError, models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value, sql
from django.db.models.aggregates import (
    AggregateFilter,
    AggregateOrderBy,
    StringAgg as DbStringAgg,
    StringAggDelimiter,
)
try:
    from django.contrib.postgres.aggregates import (
        ArrayAgg as PgArrayAgg,
        BoolAnd as PgBoolAnd,
        BoolOr as PgBoolOr,
        JSONBAgg as PgJSONBAgg,
        StringAgg as PgStringAgg,
    )
    from django.contrib.postgres.fields.array import ArrayField as _PgArrayField
except Exception:
    PgArrayAgg = None
    PgBoolAnd = None
    PgBoolOr = None
    PgJSONBAgg = None
    PgStringAgg = None
    _PgArrayField = None
from django.db.backends.utils import split_tzname_delta
from django.db.models.expressions import (
    BaseExpression,
    Case,
    Col,
    Combinable,
    CombinedExpression,
    _resolve_combined_type,
    DatabaseDefault,
    Exists,
    ExpressionWrapper,
    NegatedExpression,
    OrderBy,
    OuterRef,
    RawSQL,
    ResolvedOuterRef,
    Sliced,
    Star,
    Subquery,
    When,
)
from django.db.models.lookups import Lookup
from django.db.models.fields.files import FieldFile
from django.db.models.fields.json import (
    HasAnyKeys,
    HasKey,
    HasKeys,
    JSONExact,
    KeyTextTransform,
    KeyTransform,
    KeyTransformFactory,
)
from django.db.models.functions import (
    Cast,
    Coalesce,
    Concat,
    ConcatPair,
    ExtractIsoYear,
    ExtractYear,
    JSONObject,
    Length,
    Lower,
    NullIf,
    Random,
    Upper,
)
from django.db.models.query import FlatValuesListIterable, QuerySet
from django.db.models.query_utils import FilteredRelation, RegisterLookupMixin, refs_expression
from django.db.models.sql.query import FORBIDDEN_ALIAS_PATTERN
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time

from stochelo._native import (
    FUNCTION_ANY_VALUE,
    FUNCTION_UUID4,
    FUNCTION_UUID7,
    FUNCTION_UUID7_SHIFT,
    FastFilterTypes,
    NativeAgg,
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    is_valid_json_value as _native_is_valid_json_value,
    rows_match_coercions,
)
from stochelo.combinators import (
    _can_use_combined_in_ordering,
    build_antijoin_exists_filter,
    has_set_returning_default,
    has_set_returning_rows,
)
from stochelo.coverage_ext import (
    _TUPLE_CMP_LOOKUP_MAP,
    _TupleIn,
    _TupleIsNull,
    _pg_array_cast_type,
    _prep_raw_sql_param,
    _synth_field_for_kind,
    apply_transform_chain_to_expr,
    build_composite_pk_filter,
    build_expr_wrapper_q,
    build_foreign_object_filter,
    build_json_expr_extract_meta,
    build_json_path_filter,
    build_pg_array_filter,
    build_pg_hstore_filter,
    build_pg_range_filter,
    build_pg_scalar_range_contained_by,
    build_pg_search_lookup,
    build_pg_trigram_lookup,
    build_ext_scalar_expr,
    build_standard_lookup_filter,
    build_transform_chain_filter,
    build_tuple_lookup_filter,
    has_supported_transform,
    is_ext_scalar_expr,
    make_initial_plan,
    prep_pg_array_value,
    prep_pg_hstore_value,
    prep_pg_range_value,
)
from stochelo.related_defer import resolve_deferred_projection
from stochelo.schema import (
    BitAndCls as _BitAnd,
    BitOrCls as _BitOr,
    BitXorCls as _BitXor,
    STANDARD_LOOKUP_CLASSES,
    FieldSpec,
    ForwardFkSpec,
    JoinEdge,
    ModelNativeSchema,
    MultiColJoinEdge,
    _chain_target_ordering,
    _int_field_safe_bounds,
    build_mti_target_parent_edges,
    can_join_mti_target,
    compute_auto_now_value,
    get_m2m_foreign_objects_by_query_name,
    get_m2m_rels_by_query_name,
    get_native_schema,
    get_reverse_foreign_objects_by_query_name,
    get_reverse_rels_by_accessor,
    get_reverse_rels_by_query_name,
    get_rust_schema_meta,
    has_nested_datetime,
    is_json_null,
    resolve_const_db_default,
    resolve_m2m_hop_edges,
    resolve_mti_join_key,
    reverse_join_edge,
)
from stochelo.windows import (
    SCALAR_FUNCTION_TYPES,
    _merge_win_flags,
    _resolve_cast_target,
    build_window_or_func_scalar_expr,
    is_window_or_func_expr,
)

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
I32_MIN = -(1 << 31)
I32_MAX = (1 << 31) - 1


def _pg_float_lit(value: float) -> NativeExpr:
    return NativeExpr.lit(DeferredDbPrep(_SYNTH_FLOAT_FIELD, value, "lit"))


def _pg_int_lit(iv: int, field: models.Field | None = None) -> NativeExpr:
    if not I32_MIN <= iv <= I32_MAX or (
        field is not None and isinstance(field, (models.SmallIntegerField, models.BigIntegerField))
    ):
        return NativeExpr.lit(DeferredDbPrep(field or _SYNTH_INTEGER_FIELD, iv, "lit"))
    return NativeExpr.pg_type_cast(NativeExpr.lit(iv), "integer")

TEXT_LOOKUPS = frozenset(
    {
        "iexact",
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

EXPR_CMP_LOOKUPS = frozenset({"exact", "gt", "gte", "lt", "lte"})
NUMERIC_KINDS = frozenset({"int", "float"})
COMPARABLE_NUMERIC_KINDS = NUMERIC_KINDS | {"decimal"}
TEXT_ASSIGNMENT_KINDS = COMPARABLE_NUMERIC_KINDS | {"raw"}
RICH_VALUE_KINDS = frozenset({"decimal", "date", "datetime", "time", "uuid", "duration"})
CONCAT_SCALAR_KINDS = frozenset({"str", "int", "float", "decimal", "uuid", "bool"})
BITWISE_OPS = frozenset({"&", "|", "#", "<<", ">>"})
ARITH_OPS = frozenset({"+", "-", "*", "/", "%%", "^"}) | BITWISE_OPS
_STRING_AGG_TYPES: tuple[type, ...] = tuple(
    t for t in (DbStringAgg, PgStringAgg) if t is not None
)
_PG_ONLY_AGG_TYPES: tuple[type, ...] = tuple(
    t for t in (PgArrayAgg, PgJSONBAgg, PgBoolAnd, PgBoolOr) if t is not None
)
_BIT_AGG_TYPES: tuple[type, ...] = tuple(
    t for t in (_BitAnd, _BitOr, _BitXor) if t is not None
)
SUPPORTED_AGG_TYPES = (
    Count,
    Sum,
    Min,
    Max,
    Avg,
    *_STRING_AGG_TYPES,
    *_PG_ONLY_AGG_TYPES,
    *_BIT_AGG_TYPES,
)
_SUPPORTED_AGG_TYPE_SET = frozenset(SUPPORTED_AGG_TYPES)
_STRING_AGG_TYPE_SET = frozenset(_STRING_AGG_TYPES)
_PG_ONLY_AGG_TYPE_SET = frozenset(_PG_ONLY_AGG_TYPES)
_BIT_AGG_TYPE_SET = frozenset(_BIT_AGG_TYPES)
_NO_ITER_LEAF_EXPR_TYPES = frozenset({F, Value, Col, Star})

_REUSABLE_IN_ITERABLE_TYPES = (list, tuple, set, frozenset, dict, KeysView, ValuesView, range)
_NON_IN_ITERABLE_TYPES = (
    str,
    bytes,
    bytearray,
    memoryview,
    QuerySet,
    BaseExpression,
    Combinable,
    models.Model,
    FieldFile,
)


def is_supported_in_iterable(value: Any) -> bool:
    if isinstance(value, _REUSABLE_IN_ITERABLE_TYPES):
        return True
    if isinstance(value, _NON_IN_ITERABLE_TYPES):
        return False
    return isinstance(value, Iterable)


def _materialize_in_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, _REUSABLE_IN_ITERABLE_TYPES) or isinstance(value, _NON_IN_ITERABLE_TYPES):
        return value, False
    if isinstance(value, Iterable):
        return list(value), True
    return value, False


def _coerce_ext_in_value(last_part: str, value: Any) -> Any:
    if (
        last_part == "in"
        and is_supported_in_iterable(value)
        and not isinstance(value, (list, tuple, set, frozenset))
    ):
        return list(value)
    return value


def materialize_q_in_iterables(q_obj: Any) -> tuple[Any, bool]:
    if type(q_obj) is not Q:
        return q_obj, False
    changed = False
    new_children: list[Any] | None = None
    for idx, child in enumerate(q_obj.children):
        new_child = child
        child_changed = False
        if type(child) is Q:
            new_child, child_changed = materialize_q_in_iterables(child)
        elif isinstance(child, tuple) and len(child) == 2:
            k, v = child
            if isinstance(k, str) and k.endswith(("__in", "__range")):
                mat_v, child_changed = _materialize_in_value(v)
                if child_changed:
                    new_child = (k, mat_v)
        if child_changed:
            if new_children is None:
                new_children = list(q_obj.children[:idx])
            changed = True
        if new_children is not None:
            new_children.append(new_child)
    if not changed or new_children is None:
        return q_obj, False
    return Q.create(new_children, connector=q_obj.connector, negated=q_obj.negated), True


_SNAPSHOT_FUNCTIONS = frozenset({
    *SCALAR_FUNCTION_TYPES,
    Coalesce, Concat, ConcatPair, Length, Lower, NullIf, Upper,
})
_SNAPSHOT_EXPRESSIONS = _SUPPORTED_AGG_TYPE_SET | _SNAPSHOT_FUNCTIONS | {
    Value, CombinedExpression, Case, When, AggregateFilter, AggregateOrderBy
}


def _freeze_nested_refs(value: Any) -> Any:
    if type(value) is OuterRef and type(value.name) is OuterRef:
        return OuterRef(value.name.copy())
    if type(value) is Q:
        children = [
            (child[0], _freeze_nested_refs(child[1])) if type(child) is tuple else _freeze_nested_refs(child)
            for child in value.children
        ]
        return Q.create(children, connector=value.connector, negated=value.negated)
    return value


def snapshot_nested_in(qs: QuerySet) -> QuerySet:
    """Freeze the next OuterRef when Django would resolve the inner queryset."""
    ops = _OPS_EMPTY
    for kind, payload in _iter_ops(qs._native_ops, include_validated=True):
        if kind in ("filter", "filter_sticky"):
            negate, args, kwargs = payload
            args = tuple(map(_freeze_nested_refs, args))
            kwargs = {k: _freeze_nested_refs(v) for k, v in kwargs.items()}
            payload = negate, args, kwargs
        ops = _push_op(ops, kind, payload)
    clone = QuerySet._clone(qs)
    clone._native_ops = ops
    return clone


def _snapshot_query_value(value: Any, lookup: str = "") -> Any:
    cls = type(value)
    if value is None or cls is int or cls is str or cls is bool or cls is float:
        return value
    if cls is F:
        return F(value.name)
    if cls is Q:
        children = []
        for child in value.children:
            if isinstance(child, tuple):
                key, rhs = child
                child = (key, _snapshot_query_value(rhs, key))
            else:
                child = _snapshot_query_value(child)
            children.append(child)
        return Q.create(children, connector=value.connector, negated=value.negated)
    if cls is FilteredRelation:
        snapshot = value.clone()
        snapshot.condition = _snapshot_query_value(value.condition)
        return snapshot
    if cls in _SNAPSHOT_EXPRESSIONS:
        snapshot = object.__new__(cls)
        state = value.__getstate__()
        if "extra" in state:
            state["extra"] = state["extra"].copy()
        snapshot.__dict__ = state
        if cls is Value:
            return snapshot
        if cls in _SUPPORTED_AGG_TYPE_SET:
            snapshot.source_expressions = [
                _snapshot_query_value(item) for item in value.source_expressions
            ]
            if value.filter is not None:
                snapshot.filter = _snapshot_query_value(value.filter)
            if value.order_by is not None:
                snapshot.order_by = _snapshot_query_value(value.order_by)
            if value.default is not None:
                snapshot.default = _snapshot_query_value(value.default)
            return snapshot
    elif isinstance(value, QuerySet):
        if lookup.endswith("__in") and getattr(value, "_native_has_outer_ref", False):
            return snapshot_nested_in(value)
        return QuerySet._clone(value)
    elif isinstance(value, models.Model):
        snapshot = object.__new__(cls)
        snapshot.__dict__ = value.__dict__.copy()
        return snapshot
    elif isinstance(value, (F, Subquery)):
        return value.copy()
    elif isinstance(value, BaseExpression):
        snapshot = value.copy()
    elif lookup.endswith(("__in", "__range")) and is_supported_in_iterable(value):
        return tuple(_snapshot_query_value(item) for item in value)
    else:
        return value
    sources = value.get_source_expressions()
    if sources or cls in _SNAPSHOT_FUNCTIONS:
        snapshot.set_source_expressions([_snapshot_query_value(item) for item in sources])
    return snapshot


def snapshot_query_args(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    saved_args = tuple(_snapshot_query_value(arg) for arg in args) if args else args
    return saved_args, {key: _snapshot_query_value(value, key) for key, value in kwargs.items()}


def snapshot_filter_payload(
    negate: bool, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[bool, tuple[Any, ...], dict[str, Any]]:
    return negate, *snapshot_query_args(args, kwargs)


def materialize_filter_args_kwargs(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    args_changed = False
    new_args_list: list[Any] | None = None
    if args:
        for idx, arg in enumerate(args):
            if type(arg) is Q:
                mat_arg, c = materialize_q_in_iterables(arg)
                if c:
                    if new_args_list is None:
                        new_args_list = list(args[:idx])
                    args_changed = True
                    new_args_list.append(mat_arg)
                    continue
            if new_args_list is not None:
                new_args_list.append(arg)
    kwargs_changed = False
    new_kwargs: dict[str, Any] | None = None
    if kwargs:
        for k, v in kwargs.items():
            if isinstance(k, str) and k.endswith(("__in", "__range")):
                mat_v, c = _materialize_in_value(v)
                if c:
                    if new_kwargs is None:
                        new_kwargs = dict(kwargs)
                    new_kwargs[k] = mat_v
                    kwargs_changed = True
    return (
        tuple(new_args_list) if args_changed and new_args_list is not None else args,
        new_kwargs if kwargs_changed and new_kwargs is not None else kwargs,
    )


def materialize_expr_in_iterables(expr: Any) -> tuple[Any, bool]:
    et = type(expr)
    if et in _NO_ITER_LEAF_EXPR_TYPES:
        return expr, False
    if et is Q:
        return materialize_q_in_iterables(expr)
    if et in _SUPPORTED_AGG_TYPE_SET:
        raw_flt = expr.filter
        src = expr.source_expressions
        if raw_flt is None:
            if not src:
                return expr, False
            if len(src) == 1 and type(src[0]) in _NO_ITER_LEAF_EXPR_TYPES:
                return expr, False
        changed = False
        cloned = expr
        if (
            raw_flt is not None
            and isinstance(raw_flt, AggregateFilter)
            and len(raw_flt.source_expressions) == 1
            and type(raw_flt.source_expressions[0]) is Q
        ):
            mat_q, flt_changed = materialize_q_in_iterables(raw_flt.source_expressions[0])
            if flt_changed:
                cloned = expr.copy()
                flt_copy = raw_flt.copy()
                flt_copy.set_source_expressions([mat_q])
                cloned.filter = flt_copy
                changed = True
        if src:
            src_changed = False
            new_src: list[Any] | None = None
            for idx, sub in enumerate(src):
                if type(sub) in _NO_ITER_LEAF_EXPR_TYPES:
                    if new_src is not None:
                        new_src.append(sub)
                    continue
                m_sub, c_sub = materialize_expr_in_iterables(sub)
                if c_sub:
                    if new_src is None:
                        new_src = list(src[:idx])
                    src_changed = True
                if new_src is not None:
                    new_src.append(m_sub)
            if src_changed and new_src is not None:
                if not changed:
                    cloned = cloned.copy()
                cloned.source_expressions = new_src
                changed = True
        return cloned, changed
    if et is Case:
        changed = False
        new_cases: list[Any] | None = None
        for idx, when_obj in enumerate(expr.cases):
            new_when = when_obj
            when_changed = False
            if type(when_obj) is When and type(when_obj.condition) is Q:
                mat_q, when_changed = materialize_q_in_iterables(when_obj.condition)
                if when_changed:
                    new_when = when_obj.copy()
                    new_when.condition = mat_q
            if when_changed:
                if new_cases is None:
                    new_cases = list(expr.cases[:idx])
                changed = True
            if new_cases is not None:
                new_cases.append(new_when)
        if changed and new_cases is not None:
            cloned = expr.copy()
            cloned.cases = new_cases
            return cloned, True
        return expr, False
    if isinstance(expr, FilteredRelation):
        if type(expr.condition) is Q:
            mat_q, changed = materialize_q_in_iterables(expr.condition)
            if changed:
                cloned = expr.clone()
                cloned.condition = mat_q
                return cloned, True
        return expr, False
    if et is ExpressionWrapper:
        if type(expr.expression) is Q:
            mat_q, changed = materialize_q_in_iterables(expr.expression)
            if changed:
                cloned = expr.copy()
                cloned.expression = mat_q
                return cloned, True
        inner_mat, changed = materialize_expr_in_iterables(expr.expression)
        if changed:
            cloned = expr.copy()
            cloned.expression = inner_mat
            return cloned, True
        return expr, False
    if et is CombinedExpression:
        l_mat, l_c = materialize_expr_in_iterables(expr.lhs)
        r_mat, r_c = materialize_expr_in_iterables(expr.rhs)
        if l_c or r_c:
            cloned = expr.copy()
            cloned.lhs = l_mat
            cloned.rhs = r_mat
            return cloned, True
        return expr, False
    if et is Coalesce:
        src = getattr(expr, "source_expressions", None)
        if src:
            changed = False
            new_src: list[Any] | None = None
            for idx, sub in enumerate(src):
                m_sub, c_sub = materialize_expr_in_iterables(sub)
                if c_sub:
                    if new_src is None:
                        new_src = list(src[:idx])
                    changed = True
                if new_src is not None:
                    new_src.append(m_sub)
            if changed and new_src is not None:
                cloned = expr.copy()
                cloned.set_source_expressions(new_src)
                return cloned, True
        return expr, False
    if et is NegatedExpression:
        inner_mat, changed = materialize_expr_in_iterables(expr.expression)
        if changed:
            cloned = expr.copy()
            cloned.expression = inner_mat
            return cloned, True
        return expr, False
    return expr, False


def materialize_annotate_args_kwargs(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    args_changed = False
    new_args_list: list[Any] | None = None
    if args:
        for idx, arg in enumerate(args):
            mat_arg, c = materialize_expr_in_iterables(arg)
            if c:
                if new_args_list is None:
                    new_args_list = list(args[:idx])
                args_changed = True
                new_args_list.append(mat_arg)
                continue
            if new_args_list is not None:
                new_args_list.append(arg)
    kwargs_changed = False
    new_kwargs: dict[str, Any] | None = None
    if kwargs:
        for k, v in kwargs.items():
            mat_v, c = materialize_expr_in_iterables(v)
            if c:
                if new_kwargs is None:
                    new_kwargs = dict(kwargs)
                new_kwargs[k] = mat_v
                kwargs_changed = True
    return (
        tuple(new_args_list) if args_changed and new_args_list is not None else args,
        new_kwargs if kwargs_changed and new_kwargs is not None else kwargs,
    )

_SQLITE_DECIMAL_CTX = DecimalContext(prec=15)
_SYNTH_TEXT_FIELD = models.TextField()
_SYNTH_INTEGER_FIELD = models.IntegerField()
_SYNTH_FLOAT_FIELD = models.FloatField()
_SYNTH_DECIMAL_FIELD = models.DecimalField()
_SYNTH_DATE_FIELD = models.DateField()
_SYNTH_DATETIME_FIELD = models.DateTimeField()
_SYNTH_TIME_FIELD = models.TimeField()
_SYNTH_UUID_FIELD = models.UUIDField()
_SYNTH_DURATION_FIELD = models.DurationField()
_AGGREGATE_DEFAULT_FIELDS = {
    "int": _SYNTH_INTEGER_FIELD,
    "float": _SYNTH_FLOAT_FIELD,
    "decimal": _SYNTH_DECIMAL_FIELD,
    "bool": models.BooleanField(),
    "str": models.TextField(),
}


@dataclass(frozen=True)
class DeferredDbPrep:
    field: models.Field
    value: Any
    lookup_name: str
    for_save: bool = False

    def prepare_save(self, conn: Any) -> Any:
        value = self.field.get_db_prep_save(self.value, connection=conn)
        if self.lookup_name != "array_save":
            return value
        return _pg_array_text(value, conn)


def _pg_array_text(value: list[Any], conn: Any) -> str:
    from psycopg.adapt import PyFormat, Transformer

    with conn.wrap_database_errors:
        (data,) = Transformer().dump_sequence([value], [PyFormat.TEXT])
    return bytes(data).decode()


@dataclass(frozen=True, slots=True)
class DeferredFloat:
    value: float


@dataclass(frozen=True)
class DeferredIExact:
    value: Any


@dataclass(frozen=True)
class DeferredYearBound:
    year: int
    iso_year: bool
    index: int


@dataclass(frozen=True)
class DeferredTzParam:
    tzinfo: Any
    role: str


_CACHED_ENSURE_NATIVE_PLAN: Any = None


def _bridge_flush_deferred_filter(qs: Any) -> Any:
    global _CACHED_ENSURE_NATIVE_PLAN
    fn = _CACHED_ENSURE_NATIVE_PLAN
    if fn is None:
        from stochelo.patch import _ensure_native_plan as fn

        _CACHED_ENSURE_NATIVE_PLAN = fn
    return fn(qs)


_DJANGO_61 = django.VERSION >= (6, 1)

_BRIDGE_FAST_FILTER_TYPES = FastFilterTypes(
    DeferredDbPrep,
    Q,
    models.Model,
    QuerySet,
    Exists,
    NegatedExpression,
    F,
    OuterRef,
    uuid.UUID,
    datetime.datetime,
    datetime.date,
    Decimal,
    _bridge_flush_deferred_filter,
    _DJANGO_61,
    _can_use_combined_in_ordering,
)


def resolve_db_params(params: tuple[Any, ...], conn: Any) -> tuple[Any, ...]:
    if not params:
        return params
    has_deferred = False
    for p in params:
        tp = type(p)
        if (
            tp is DeferredDbPrep
            or tp is DeferredFloat
            or tp is DeferredTzParam
            or tp is DeferredIExact
            or tp is DeferredYearBound
            or tp is ResolvedOuterRef
        ):
            has_deferred = True
            break
    if not has_deferred:
        return params
    out: list[Any] = []
    year_bounds = None
    for p in params:
        tp = type(p)
        if tp is DeferredDbPrep:
            if (
                conn.vendor == "sqlite"
                and p.lookup_name in ("wide_integer", "lit")
                and type(p.value) is int
                and not I64_MIN <= p.value <= I64_MAX
            ):
                raise OverflowError("Python int too large to convert to SQLite INTEGER")
            if p.lookup_name == "wide_integer":
                if conn.vendor == "postgresql" and conn.settings_dict["OPTIONS"].get("server_side_binding"):
                    _validate_pg_integer_param(conn, p.field, p.value)
                out.append(p.value)
                continue
            if p.lookup_name == "json_text_number" and conn.vendor == "sqlite":
                out.append(json.loads(p.value))
                continue
            if p.lookup_name == "json_exact_none":
                from django.utils.deprecation import RemovedInDjango2028Warning, django_file_prefixes

                warnings.warn(
                    "Using None as the right-hand side of an exact lookup on JSONField to "
                    "mean JSON scalar 'null' is deprecated. Use JSONNull() instead (or use "
                    "the __isnull lookup if you meant SQL NULL).",
                    RemovedInDjango2028Warning,
                    skip_file_prefixes=(*django_file_prefixes(), os.path.dirname(__file__) + os.sep),
                )
            if p.lookup_name == "array_default":
                values = [p.field.get_db_prep_value(v, connection=conn, prepared=True) for v in p.value]
                out.append(_pg_array_text(values, conn))
            elif p.for_save:
                out.append(p.prepare_save(conn))
            else:
                out.append(p.field.get_db_prep_value(p.value, connection=conn, prepared=False))
        elif tp is ResolvedOuterRef:
            p.as_sql(None, conn)
        elif tp is DeferredFloat:
            out.append(Decimal(str(p.value)) if conn.vendor == "postgresql" else p.value)
        elif tp is DeferredIExact:
            value, = resolve_db_params((p.value,), conn)
            out.append(conn.ops.prep_for_iexact_query(value))
        elif tp is DeferredYearBound:
            if year_bounds is None:
                year_bounds = {}
            key = (p.year, p.iso_year)
            if key not in year_bounds:
                year_bounds[key] = conn.ops.year_lookup_bounds_for_datetime_field(*key)
            out.append(year_bounds[key][p.index])
        elif tp is DeferredTzParam:
            if p.role == "sqlite_conn_tz":
                out.append(conn.timezone_name)
            else:
                tzname = (
                    timezone.get_current_timezone_name()
                    if p.tzinfo is None
                    else timezone._get_timezone_name(p.tzinfo)
                )
                if p.role == "pg_tz":
                    prep_delta = getattr(conn.ops, "_prepare_tzname_delta", None)
                    if prep_delta is not None:
                        tzname = prep_delta(tzname)
                    else:
                        base_tz, sign, offset = split_tzname_delta(tzname)
                        if offset:
                            tzname = f"{base_tz}{'-' if sign == '+' else '+'}{offset}"
                out.append(tzname)
        else:
            out.append(p)
    return tuple(out)


_is_valid_json_value = _native_is_valid_json_value


@dataclass(frozen=True)
class ScalarExprMeta:
    native_expr: NativeExpr
    value_kind: str
    is_col: bool
    nullable: bool
    col_ref: tuple[str | None, str] | None = None
    coerce_kind: str | tuple[Any, ...] | None = None
    contains_window: bool = False
    has_frame_exclusion: bool = False
    has_bounded_value_range: bool = False
    is_literal: bool = False
    contains_agg: bool = False
    ungrouped_col_refs: tuple[tuple[str | None, str], ...] = ()
    col_target_nullable: bool = False
    json_key: tuple[FieldSpec, tuple[str | None, str], tuple[str, ...], bool] | None = None
    needs_output_field: bool = False
    output_type: type[models.Field] | None = None
    is_year_lookup: bool = False
    year_lookup_explicit_tz: bool = False
    pg_search_config: Any = None
    is_raw_sql: bool = False
    raw_sql_needs_cursor: bool = False
    trimmed_join: str | None = None
    is_empty_subquery: bool = False
    is_uncorrelated_subquery: bool = False
    column_spec: FieldSpec | None = None

    def requires_lookup_fallback(self, lookup_name: str) -> bool:
        return self.contains_window or (
            lookup_name == "exact" and self.native_expr.needs_exact_lookup_validation()
        )

    def __post_init__(self) -> None:
        if self.is_col or self.value_kind not in NUMERIC_KINDS:
            return
        if self.output_type in _AUTO_OUTPUT_FIELD_TYPES:
            if self.coerce_kind == "int":
                object.__setattr__(self, "coerce_kind", None)
        elif self.coerce_kind is None:
            object.__setattr__(self, "coerce_kind", self.value_kind)


def _transform_meta(
    applied: tuple[NativeExpr, str, models.Field, list[tuple[type, str]], str | None],
    nullable: bool,
    ungrouped_col_refs: tuple[tuple[str | None, str], ...] = (),
) -> ScalarExprMeta:
    expr, kind, _, chain, coerce = applied
    return ScalarExprMeta(
        native_expr=expr,
        value_kind=kind,
        is_col=False,
        nullable=nullable,
        coerce_kind=coerce,
        ungrouped_col_refs=ungrouped_col_refs,
        is_year_lookup=chain[-1][0] in (ExtractYear, ExtractIsoYear),
    )


def _rhs_needs_null_guard(rhs_meta: ScalarExprMeta) -> bool:
    return rhs_meta.is_col and rhs_meta.col_ref is not None and rhs_meta.col_target_nullable


@dataclass(frozen=True)
class FilteredJoinEdge(JoinEdge):
    extra_on: Any = None
    reference_field: FieldSpec | None = None


@dataclass(frozen=True)
class FilteredRelationMeta:
    alias: str
    relation_name: str
    edges: tuple[JoinEdge, ...]
    target_schema: ModelNativeSchema
    has_multi_valued: bool


_FR_TLS = threading.local()


def _get_active_filtered_relations(
    explicit: dict[str, FilteredRelationMeta] | None,
) -> dict[str, FilteredRelationMeta] | None:
    if explicit is not None:
        return explicit or None
    return getattr(_FR_TLS, "current", None)


@dataclass
class OuterRefContext:
    schema: ModelNativeSchema
    annotations: dict[str, "AnnotationMeta"]
    required_joins: dict[str, JoinEdge]
    parent: "OuterRefContext | None" = None
    filtered_relations: dict[str, FilteredRelationMeta] | None = None


def _unwrap_outer_ref(expr: OuterRef) -> tuple[int, str] | None:
    depth = 1
    cur: Any = expr.name
    while type(cur) is OuterRef:
        depth += 1
        cur = cur.name
    if isinstance(cur, str) and cur:
        return depth, cur
    return None


_AUTO_OUTPUT_FIELD_TYPES = (models.AutoField, models.BigAutoField, models.SmallAutoField)
_INT_OUTPUT_FIELD_TYPES = (
    models.IntegerField,
    models.BigIntegerField,
    models.SmallIntegerField,
    models.PositiveIntegerField,
    models.PositiveSmallIntegerField,
    models.PositiveBigIntegerField,
    *_AUTO_OUTPUT_FIELD_TYPES,
)
_STR_OUTPUT_FIELD_TYPES = (
    models.CharField,
    models.TextField,
    models.SlugField,
    models.EmailField,
    models.URLField,
)
_FLOAT_OUTPUT_FIELD_TYPES = (models.FloatField,)
_BOOL_OUTPUT_FIELD_TYPES = (models.BooleanField,)


def _output_field_value_kind(field: Any) -> str | None:
    ft = type(field)
    if ft in _INT_OUTPUT_FIELD_TYPES:
        return "int"
    if ft in _FLOAT_OUTPUT_FIELD_TYPES:
        return "float"
    if ft in _STR_OUTPUT_FIELD_TYPES:
        return "str"
    if ft in _BOOL_OUTPUT_FIELD_TYPES:
        return "bool"
    if ft is models.DecimalField:
        return "decimal"
    if ft is models.DateField:
        return "date"
    if ft is models.DateTimeField:
        return "datetime"
    if ft is models.TimeField:
        return "time"
    if ft is models.UUIDField:
        return "uuid"
    if ft is models.DurationField:
        return "duration"
    if (
        ft is models.JSONField
        and getattr(field, "decoder", None) is None
        and getattr(field, "encoder", None) is None
    ):
        return "json"
    if _PgArrayField is not None and isinstance(field, _PgArrayField):
        return "pg_array"
    return None


def _get_explicit_output_field(expr: Any) -> Any:
    if "output_field" in expr.__dict__:
        return expr.__dict__["output_field"]
    ctor = getattr(expr, "_constructor_args", None)
    if ctor is not None and len(ctor) == 2 and isinstance(ctor[1], dict):
        return ctor[1].get("output_field")
    return None


def _column_output_type(spec: FieldSpec) -> type[models.Field]:
    field = spec.field
    while isinstance(field, models.ForeignKey):
        field = field.target_field
    return type(field)


def _infer_output_type(
    metas: Iterable[ScalarExprMeta], explicit: models.Field | None, *, concat: bool = False
) -> tuple[type[models.Field] | None, bool]:
    if explicit is not None:
        return type(explicit), True
    first = previous = None
    for meta in metas:
        if meta.needs_output_field:
            return None, False
        current = meta.output_type
        if current is None:
            continue
        if first is None:
            first = current
        elif not issubclass(previous if concat else first, current):
            return None, False
        previous = current
    return first, True


def _flatten_concat_args(node: Any) -> list[Any] | None:
    if type(node) is ConcatPair:
        if getattr(node, "extra", None) or node.template != ConcatPair.template:
            return None
        out: list[Any] = []
        for sub in node.source_expressions:
            flat = _flatten_concat_args(sub)
            if flat is None:
                return None
            out.extend(flat)
        return out
    return [node]


@dataclass(frozen=True)
class AggMeta:
    alias: str
    native_agg: NativeAgg
    coerce_kind: str
    empty_default: Any
    nullable: bool
    value_kind: str
    pg_only: bool = False
    requires_distinct_multi_arg: bool = False
    bit_agg_name: str | None = None
    bit_agg_has_default: bool = False
    output_type: type[models.Field] | None = None


@dataclass(frozen=True)
class AggregateItemMeta:
    alias: str
    kind: str
    native_agg: NativeAgg | None
    native_expr: NativeExpr | None
    coerce_kind: str
    empty_default: Any
    nullable: bool
    value_kind: str
    elidable: bool = True
    pg_only: bool = False
    requires_distinct_multi_arg: bool = False
    bit_agg_name: str | None = None
    bit_agg_has_default: bool = False


def validate_function_features(flags: int, conn: Any) -> bool:
    feats = conn.features
    if flags & FUNCTION_ANY_VALUE and not feats.supports_any_value:
        raise NotSupportedError("ANY_VALUE is not supported on this database backend.")
    has_uuid4 = bool(flags & FUNCTION_UUID4)
    has_uuid7 = bool(flags & FUNCTION_UUID7)
    has_uuid7_shift = bool(flags & FUNCTION_UUID7_SHIFT)
    if has_uuid4 and not getattr(feats, "supports_uuid4_function", False):
        raise NotSupportedError("UUID4 is not supported on this database backend.")
    if has_uuid7:
        if not getattr(feats, "supports_uuid7_function", False):
            if conn.vendor == "postgresql":
                raise NotSupportedError("UUID7 requires PostgreSQL version 18 or later.")
            if conn.vendor == "sqlite":
                raise NotSupportedError(
                    "UUID7 on SQLite requires Python version 3.14 or later."
                )
            raise NotSupportedError("UUID7 is not supported on this database backend.")
        if has_uuid7_shift and not getattr(feats, "supports_uuid7_function_shift", False):
            raise NotSupportedError(
                "The shift argument to UUID7 is not supported on this database backend."
            )
    return bool(
        has_uuid4
        and conn.vendor == "postgresql"
        and not getattr(feats, "is_postgresql_18", False)
    )


def validate_bit_agg_features(
    bit_name: str | None, has_default: bool, conn: Any
) -> None:
    if not bit_name:
        return
    feats = conn.features
    if not getattr(feats, "supports_bit_aggregations", False):
        raise NotSupportedError(f"{bit_name} is not supported on {conn.vendor}.")
    if has_default and not getattr(feats, "supports_default_in_bit_aggregations", False):
        raise NotSupportedError(
            f"{bit_name} does not support the default parameter on {conn.vendor}."
        )


def _agg_meta_to_scalar_meta(agg_meta: AggMeta) -> ScalarExprMeta:
    agg_expr = NativeExpr.from_agg(agg_meta.native_agg)
    if agg_meta.value_kind == "decimal":
        agg_expr = NativeExpr.cast_numeric(agg_expr)
    if agg_meta.coerce_kind == "count":
        agg_coerce: str | None = "int"
    elif agg_meta.coerce_kind == "avg_float":
        agg_coerce = "float"
    elif agg_meta.coerce_kind == "sum_int":
        agg_coerce = "int"
    elif agg_meta.coerce_kind == "sum_float":
        agg_coerce = "float"
    elif agg_meta.coerce_kind in ("bool_sqlite", "bool"):
        agg_coerce = "bool"
    elif agg_meta.coerce_kind in ("str", "json", "array", "json_array", "datetime_array"):
        agg_coerce = agg_meta.coerce_kind
    elif agg_meta.coerce_kind in RICH_VALUE_KINDS:
        agg_coerce = agg_meta.coerce_kind
    else:
        agg_coerce = None
    return ScalarExprMeta(
        native_expr=agg_expr,
        value_kind=agg_meta.value_kind,
        output_type=agg_meta.output_type,
        is_col=False,
        nullable=agg_meta.nullable,
        coerce_kind=agg_coerce,
        contains_agg=True,
    )


def expr_empty_result_set_value(expr: Any) -> Any:
    et = type(expr)
    if et is Count:
        return 0
    if (
        et in (Sum, Min, Max, Avg)
        or et in _STRING_AGG_TYPE_SET
        or et in _PG_ONLY_AGG_TYPE_SET
        or et in _BIT_AGG_TYPE_SET
    ):
        raw_def = getattr(expr, "default", None)
        if raw_def is None:
            return None
        if isinstance(raw_def, Value):
            v = raw_def.value
            return list(v) if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v)
        return list(raw_def) if isinstance(raw_def, list) else (dict(raw_def) if isinstance(raw_def, dict) else raw_def)
    if isinstance(expr, Value):
        return expr.value
    if et is Coalesce:
        for sub in getattr(expr, "source_expressions", ()):
            res = expr_empty_result_set_value(sub)
            if res is NotImplemented or res is not None:
                return res
        return None
    return NotImplemented


@dataclass(frozen=True)
class AnnotationMeta:
    alias: str
    is_agg: bool
    scalar: ScalarExprMeta | None = None
    agg: AggMeta | None = None
    selected: bool = True
    uses_joins: bool = False
    literal: Value | None = None
    order_source: BaseExpression | None = None


def joined_order_source(
    expr: Any, annotations: dict[str, AnnotationMeta], joins: dict[str, JoinEdge]
) -> BaseExpression | None:
    if type(expr) is F:
        ref = annotations.get(expr.name)
        return ref.order_source if ref else None
    if joins and isinstance(expr, BaseExpression) and any(
        edge.is_multi_valued for edge in joins.values()
    ):
        return expr
    return None


def mask_unselected_annotations(
    annotations: dict[str, AnnotationMeta], fields: tuple[Any, ...]
) -> None:
    if not annotations or not fields:
        return
    for alias, ann in annotations.items():
        if ann.selected and alias not in fields:
            annotations[alias] = replace(ann, selected=False)


def _field_value_kind(spec: FieldSpec) -> str:
    if spec.is_fast_int:
        return "int"
    if spec.is_fast_float:
        return "float"
    if spec.is_fast_str or spec.is_file:
        return "str"
    if spec.is_boolean:
        return "bool"
    if spec.is_decimal:
        return "decimal"
    if spec.is_date:
        return "date"
    if spec.is_datetime:
        return "datetime"
    if spec.is_time:
        return "time"
    if spec.is_uuid:
        return "uuid"
    if spec.is_duration:
        return "duration"
    if spec.is_pg_array:
        return "pg_array"
    if spec.is_pg_range:
        return "pg_range"
    if spec.is_pg_hstore:
        return "pg_hstore"
    if spec.is_pg_search_vector:
        return "search_vector"
    return "other"


def _has_explicit_output_field(expr: Any) -> bool:
    ctor = getattr(expr, "_constructor_args", None)
    if ctor is not None and len(ctor) == 2 and isinstance(ctor[1], dict):
        if ctor[1].get("output_field") is not None:
            return True
    return False


def _kinds_comparable(left_kind: str, right_kind: str) -> bool:
    if left_kind == "other" or right_kind == "other":
        return False
    if left_kind == "raw" or right_kind == "raw":
        other = right_kind if left_kind == "raw" else left_kind
        return other not in ("null", "other", "pg_array", "pg_range", "pg_hstore", "search_vector")
    if left_kind in COMPARABLE_NUMERIC_KINDS and right_kind in COMPARABLE_NUMERIC_KINDS:
        return True
    if left_kind in ("date", "datetime") and right_kind in ("date", "datetime"):
        return True
    return left_kind == right_kind


def _prep_kind_value(kind: str, value: Any, *, allow_str: bool = True) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if kind == "raw":
        return _prep_raw_sql_param(sys.modules[__name__], value)
    if kind == "int":
        if type(value) is int or (isinstance(value, int) and not isinstance(value, bool)):
            iv = value if type(value) is int else int(value)
            if I64_MIN <= iv <= I64_MAX:
                return True, iv
            return False, None
        if isinstance(value, str) and len(value) <= 64:
            try:
                iv = int(value)
            except ValueError:
                return False, None
            if I64_MIN <= iv <= I64_MAX:
                return True, iv
            return False, None
        if type(value) is float and math.isfinite(value):
            return True, value
        return False, None
    if kind == "float":
        if (type(value) in (float, int) or (isinstance(value, int) and not isinstance(value, bool))) and math.isfinite(float(value)):
            return True, float(value)
        return False, None
    if kind == "str":
        if type(value) is str:
            return True, value
        if issubclass(type(value), str):
            return True, str.__str__(value)
        if isinstance(value, uuid.UUID) or type(value) is int:
            return True, str(value)
        return False, None
    if kind == "bool":
        if type(value) is bool:
            return True, value
        return False, None
    if kind == "decimal":
        if type(value) is not Decimal and isinstance(value, Decimal):
            value = Decimal(value)
        if type(value) is Decimal and value.is_finite():
            return True, DeferredDbPrep(_SYNTH_DECIMAL_FIELD, value, "exact")
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, DeferredDbPrep(_SYNTH_DECIMAL_FIELD, Decimal(value), "exact")
        if allow_str and type(value) is float and math.isfinite(value):
            return True, DeferredDbPrep(_SYNTH_DECIMAL_FIELD, Decimal(str(value)), "exact")
        if allow_str and isinstance(value, str):
            try:
                dec_v = Decimal(value)
            except (InvalidOperation, ValueError, TypeError):
                return False, None
            if dec_v.is_finite():
                return True, DeferredDbPrep(_SYNTH_DECIMAL_FIELD, dec_v, "exact")
        return False, None
    if kind == "date":
        if type(value) is datetime.date:
            return True, DeferredDbPrep(_SYNTH_DATE_FIELD, value, "exact")
        if allow_str and isinstance(value, str):
            try:
                parsed_d = parse_date(value)
            except ValueError:
                return False, None
            if parsed_d is not None:
                return True, DeferredDbPrep(_SYNTH_DATE_FIELD, parsed_d, "exact")
        return False, None
    if kind == "datetime":
        if type(value) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(value):
                return False, None
            if not settings.USE_TZ and timezone.is_aware(value):
                return False, None
            return True, DeferredDbPrep(_SYNTH_DATETIME_FIELD, value, "exact")
        if allow_str and isinstance(value, str):
            try:
                parsed_dt = parse_datetime(value)
            except ValueError:
                return False, None
            if parsed_dt is None and not settings.USE_TZ:
                try:
                    parsed_d = parse_date(value)
                except ValueError:
                    return False, None
                if parsed_d is not None:
                    parsed_dt = datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
            if parsed_dt is not None:
                if settings.USE_TZ and timezone.is_naive(parsed_dt):
                    return False, None
                if not settings.USE_TZ and timezone.is_aware(parsed_dt):
                    return False, None
                return True, DeferredDbPrep(_SYNTH_DATETIME_FIELD, parsed_dt, "exact")
        return False, None
    if kind == "time":
        if type(value) is datetime.time and value.tzinfo is None:
            return True, DeferredDbPrep(_SYNTH_TIME_FIELD, value, "exact")
        if allow_str and isinstance(value, str):
            try:
                parsed_t = parse_time(value)
            except ValueError:
                return False, None
            if parsed_t is not None and parsed_t.tzinfo is None:
                return True, DeferredDbPrep(_SYNTH_TIME_FIELD, parsed_t, "exact")
        return False, None
    if kind == "uuid":
        if isinstance(value, uuid.UUID):
            return True, DeferredDbPrep(_SYNTH_UUID_FIELD, value, "exact")
        if allow_str and isinstance(value, str):
            try:
                parsed_uuid = uuid.UUID(hex=value)
            except (ValueError, AttributeError):
                return False, None
            return True, DeferredDbPrep(_SYNTH_UUID_FIELD, parsed_uuid, "exact")
        return False, None
    if kind == "duration":
        if isinstance(value, datetime.timedelta):
            return True, DeferredDbPrep(_SYNTH_DURATION_FIELD, value, "exact")
        return False, None
    return False, None


def _coerce_json_array_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, list):
        return [_coerce_json_array_value(item) for item in val]
    if isinstance(val, str):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    return val


def _array_output_field_is_json(field: Any) -> tuple[bool, bool]:
    if _PgArrayField is None or not isinstance(field, _PgArrayField):
        return True, False
    leaf = field.base_field
    depth = 0
    while _PgArrayField is not None and isinstance(leaf, _PgArrayField):
        depth += 1
        if depth > 7:
            return False, False
        leaf = leaf.base_field
    if type(leaf) is models.JSONField:
        if getattr(leaf, "decoder", None) is not None:
            return False, False
        return True, True
    if hasattr(leaf, "from_db_value"):
        return False, False
    return True, False


def coerce_output_value(val: Any, coerce_kind: Any, is_sqlite: bool, conn: Any = None) -> Any:
    if val is None:
        return 0 if coerce_kind == "count" else None
    if isinstance(coerce_kind, tuple):
        if coerce_kind[0] == "trunc_date":
            if isinstance(val, datetime.datetime):
                return val.date()
            return coerce_output_value(val, "date", is_sqlite, conn)
        if coerce_kind[0] == "trunc_datetime":
            if isinstance(val, str):
                parsed_dt = parse_datetime(val)
                if parsed_dt is None:
                    parsed_d = parse_date(val)
                    if parsed_d is not None:
                        parsed_dt = datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
                val = parsed_dt
                if val is None:
                    return None
            if isinstance(val, datetime.datetime) and settings.USE_TZ:
                return timezone.make_aware(val.replace(tzinfo=None), coerce_kind[1])
            return val
        return val
    if coerce_kind == "count":
        return int(val)
    if coerce_kind == "avg_float":
        return float(val)
    if coerce_kind in ("sum_int", "int"):
        return int(val)
    if coerce_kind in ("sum_float", "float"):
        return float(val)
    if coerce_kind == "bool":
        return bool(val)
    if coerce_kind in ("bool_cast", "bool_sqlite"):
        return bool(val) if is_sqlite and val in (1, 0) else val
    if coerce_kind == "decimal":
        if isinstance(val, Decimal):
            return val
        if isinstance(val, (int, float)):
            if not is_sqlite or (_DJANGO_61 and isinstance(val, int)):
                return Decimal(val)
            return _SQLITE_DECIMAL_CTX.create_decimal_from_float(val)
        return Decimal(str(val))
    if coerce_kind == "date":
        if is_sqlite and conn is not None:
            return conn.ops.convert_datefield_value(val, None, conn)
        if isinstance(val, datetime.date):
            return val
        if isinstance(val, str):
            parsed_d = parse_date(val)
            if parsed_d is not None:
                return parsed_d
            parsed_dt = parse_datetime(val)
            if parsed_dt is not None:
                return parsed_dt.date()
            return datetime.date.fromisoformat(val)
        return val
    if coerce_kind == "datetime":
        if is_sqlite and conn is not None:
            return conn.ops.convert_datetimefield_value(val, None, conn)
        if isinstance(val, (str, datetime.datetime)):
            if conn is not None:
                conv = getattr(conn.ops, "convert_datetimefield_value", None)
                if conv is not None:
                    if isinstance(val, str) and parse_datetime(val) is None:
                        parsed_d = parse_date(val)
                        if parsed_d is not None:
                            val = datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
                    return conv(val, None, conn)
            if isinstance(val, str):
                parsed_dt = parse_datetime(val)
                if parsed_dt is not None:
                    return parsed_dt
                parsed_d = parse_date(val)
                if parsed_d is not None:
                    return datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
                return datetime.datetime.fromisoformat(val)
        return val
    if coerce_kind == "time":
        if is_sqlite and conn is not None:
            return conn.ops.convert_timefield_value(val, None, conn)
        if type(val) is datetime.time:
            return val
        if isinstance(val, datetime.datetime):
            return val.time()
        if isinstance(val, str):
            return datetime.time.fromisoformat(val)
        return val
    if coerce_kind == "uuid":
        if isinstance(val, uuid.UUID):
            return val
        if isinstance(val, str):
            return uuid.UUID(val)
        return val
    if coerce_kind == "duration":
        if isinstance(val, datetime.timedelta):
            return val
        if isinstance(val, (int, float)):
            return datetime.timedelta(0, 0, val)
        return val
    if coerce_kind in ("json", "json_key"):
        if not isinstance(val, str):
            return val
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    if coerce_kind == "json_array":
        return _coerce_json_array_value(val)
    return val


_LOOKUP_SUBCLASS_CACHE: dict[tuple[type, type], bool] = {}
_LOOKUP_STD_CACHE: dict[tuple[type, str], tuple[dict[str, Any], bool]] = {}


def _lookup_class_is_standard(field: models.Field, lookup_name: str) -> bool:
    expected = STANDARD_LOOKUP_CLASSES.get(lookup_name)
    if expected is None:
        return False
    field_cls = type(field)
    use_class_cache = False
    class_lookups: dict[str, Any] | None = None
    if field_cls.get_lookup is RegisterLookupMixin.get_lookup:
        inst_lookups = field.__dict__.get("instance_lookups")
        if inst_lookups and lookup_name in inst_lookups:
            actual = inst_lookups[lookup_name]
        else:
            class_lookups = field_cls.get_class_lookups()
            std_key = (field_cls, lookup_name)
            cached_std = _LOOKUP_STD_CACHE.get(std_key)
            if cached_std is not None and cached_std[0] is class_lookups:
                return cached_std[1]
            actual = class_lookups.get(lookup_name)
            use_class_cache = True
    else:
        actual = field.get_lookup(lookup_name)
    if actual is None:
        ok = False
    elif actual is expected:
        ok = True
    else:
        cache_key = (actual, expected)
        cached = _LOOKUP_SUBCLASS_CACHE.get(cache_key)
        if cached is not None:
            ok = cached
        else:
            ok = issubclass(actual, expected) and actual.__module__ in (
                "django.db.models.lookups",
                "django.db.models.fields.related_lookups",
            )
            if len(_LOOKUP_SUBCLASS_CACHE) < 1024:
                _LOOKUP_SUBCLASS_CACHE[cache_key] = ok
    if use_class_cache and class_lookups is not None:
        if len(_LOOKUP_STD_CACHE) >= 2048:
            _LOOKUP_STD_CACHE.clear()
        _LOOKUP_STD_CACHE[(field_cls, lookup_name)] = (class_lookups, ok)
    return ok


def _prep_scalar_value(
    spec: FieldSpec,
    value: Any,
    lookup_name: str,
    *,
    tuple_component: bool = False,
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None

    if spec.is_foreign_key:
        if isinstance(value, tuple) and len(value) == 1 and lookup_name == "exact":
            value = value[0]
        fk = spec.field
        if isinstance(value, models.Model):
            if not isinstance(value, fk.related_model._meta.concrete_model):
                return False, None
            if value.pk is None:
                return False, None
            pk_val = getattr(value, fk.target_field.attname)
            if pk_val is None:
                return False, None
            value = pk_val

    if spec.is_fast_int:
        iv: int | None = None
        if type(value) is int:
            iv = value
        elif tuple_component and type(value) in (str, bytes, tuple, list, bytearray, memoryview):
            return True, DeferredDbPrep(spec.field, value, lookup_name)
        elif (
            isinstance(value, int)
            or type(value) in (float, Decimal, bytes, bytearray, memoryview)
            or (isinstance(value, str) and len(value) <= 64)
        ):
            try:
                iv = int(value)
            except (TypeError, ValueError, OverflowError):
                return False, None
        if iv is not None:
            if (
                I64_MIN <= iv <= I64_MAX
                and (spec.int_min is None or iv >= spec.int_min)
                and (spec.int_max is None or iv <= spec.int_max)
            ):
                return True, iv
            if spec.is_foreign_key or lookup_name in ("in", "range"):
                return True, DeferredDbPrep(spec.field, iv, "wide_integer")
        return False, None

    if spec.is_fast_str:
        if type(value) is str:
            return True, value
        if issubclass(type(value), str):
            return True, str.__str__(value)
        if isinstance(value, uuid.UUID) or type(value) is int:
            return True, str(value)
        return False, None

    if spec.is_boolean:
        if type(value) is bool:
            if spec.fast_type_tag != 3:
                target = spec.field.target_field if spec.is_foreign_key else spec.field
                return True, DeferredDbPrep(target, value, lookup_name)
            return True, value
        return False, None

    if spec.is_fast_float:
        if type(value) in (float, int) and math.isfinite(float(value)):
            return True, float(value)
        return False, None

    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field

    if spec.is_decimal:
        if type(value) is not Decimal and isinstance(value, Decimal):
            value = Decimal(value)
        if type(value) is Decimal and value.is_finite():
            return True, DeferredDbPrep(target, value, lookup_name)
        if type(value) is int:
            return True, DeferredDbPrep(target, Decimal(value), lookup_name)
        if type(value) is float and math.isfinite(value):
            return True, DeferredDbPrep(target, value, lookup_name)
        if isinstance(value, str):
            try:
                dec_v = Decimal(value)
            except (InvalidOperation, ValueError, TypeError):
                return False, None
            if dec_v.is_finite():
                return True, DeferredDbPrep(target, dec_v, lookup_name)
        return False, None

    if spec.is_date:
        if type(value) is datetime.date:
            return True, DeferredDbPrep(target, value, lookup_name)
        if type(value) is datetime.datetime:
            return True, DeferredDbPrep(target, value, lookup_name)
        if isinstance(value, str):
            try:
                parsed_d = parse_date(value)
            except ValueError:
                return False, None
            if parsed_d is not None:
                return True, DeferredDbPrep(target, parsed_d, lookup_name)
        return False, None

    if spec.is_datetime:
        if type(value) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(value):
                return False, None
            if not settings.USE_TZ and timezone.is_aware(value):
                return False, None
            return True, DeferredDbPrep(target, value, lookup_name)
        if isinstance(value, str):
            try:
                parsed_dt = parse_datetime(value)
            except ValueError:
                return False, None
            if parsed_dt is None and not settings.USE_TZ:
                try:
                    parsed_d = parse_date(value)
                except ValueError:
                    return False, None
                if parsed_d is not None:
                    parsed_dt = datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
            if parsed_dt is not None:
                if settings.USE_TZ and timezone.is_naive(parsed_dt):
                    return False, None
                if not settings.USE_TZ and timezone.is_aware(parsed_dt):
                    return False, None
                return True, DeferredDbPrep(target, parsed_dt, lookup_name)
        return False, None

    if spec.is_time:
        if type(value) is datetime.time and value.tzinfo is None:
            return True, DeferredDbPrep(target, value, lookup_name)
        if isinstance(value, str):
            try:
                parsed_t = parse_time(value)
            except ValueError:
                return False, None
            if parsed_t is not None and parsed_t.tzinfo is None:
                return True, DeferredDbPrep(target, parsed_t, lookup_name)
        return False, None

    if spec.is_uuid:
        if isinstance(value, uuid.UUID):
            return True, DeferredDbPrep(target, value, lookup_name)
        if isinstance(value, str):
            try:
                parsed_uuid = uuid.UUID(value)
            except (ValueError, AttributeError):
                return False, None
            return True, DeferredDbPrep(target, parsed_uuid, lookup_name)
        return False, None

    if spec.is_binary:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return True, DeferredDbPrep(target, value, lookup_name)
        return False, None

    if spec.is_ip:
        if isinstance(value, str):
            return True, DeferredDbPrep(target, value, lookup_name)
        return False, None

    if spec.is_duration:
        if isinstance(value, datetime.timedelta):
            return True, DeferredDbPrep(target, value, lookup_name)
        return False, None

    if spec.is_file:
        if type(value) is str:
            return True, value
        if isinstance(value, str):
            return True, str(value)
        if isinstance(value, FieldFile):
            return True, value.name or ""
        return False, None

    return False, None


def _prep_target_pk_value(
    target_schema: ModelNativeSchema,
    value: Any,
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if isinstance(value, models.Model):
        if not isinstance(value, target_schema.model):
            return False, None
        pk_val = getattr(value, target_schema.pk_spec.attname)
        if pk_val is None:
            return False, None
        value = pk_val
    return _prep_scalar_value(target_schema.pk_spec, value, "exact")


def _build_multi_col_extra_on(
    left_join_keys: list[str | None] | tuple[str | None, ...],
    left_cols: list[str] | tuple[str, ...],
    right_join_key: str,
    right_cols: list[str] | tuple[str, ...],
) -> NativeFilter | None:
    if len(left_cols) <= 1:
        return None
    acc: NativeFilter | None = None
    for l_jk, l_col, r_col in zip(left_join_keys[1:], left_cols[1:], right_cols[1:]):
        eq_node = NativeFilter.expr_cmp(
            NativeExpr.col(l_col, l_jk),
            "exact",
            NativeExpr.col(r_col, right_join_key),
            guard_lhs_null=False,
            guard_rhs_null=False,
        )
        acc = eq_node if acc is None else NativeFilter.combine_and(acc, eq_node)
    return acc


def resolve_join_path(
    base_schema: ModelNativeSchema,
    segments: list[str] | tuple[str, ...],
    *,
    allow_multi_valued: bool,
    for_select_related: bool,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
) -> tuple[
    tuple[JoinEdge, ...] | list[JoinEdge] | None,
    ModelNativeSchema | None,
    str | None,
    bool,
    str | None,
]:
    """Walk an arbitrary-length relation path (`a__b__c`) across forward FKs/O2Os,
    reverse O2Os, `FilteredRelation` aliases, and (when `allow_multi_valued=True`) reverse FKs/M2Ms."""
    active_fr = _get_active_filtered_relations(filtered_relations)
    use_cache = not active_fr and bool(segments)
    cache_key: tuple[tuple[str, ...], bool, bool] | None = None
    jp_cache: dict[Any, Any] | None = None
    if use_cache:
        seg_t = segments if type(segments) is tuple else tuple(segments)
        cache_key = (seg_t, allow_multi_valued, for_select_related)
        jp_cache = base_schema.__dict__.get("_join_path_cache")
        if jp_cache is not None:
            cached = jp_cache.get(cache_key)
            if cached is not None:
                c_edges, c_target, c_key, c_mv, c_wrefs, c_rel_snaps = cached
                valid = True
                for w in c_wrefs:
                    ts = w()
                    if ts is None or get_native_schema(ts.model) is not ts:
                        valid = False
                        break
                if valid and c_rel_snaps:
                    for mw, r_obj, m_obj in c_rel_snaps:
                        ms = mw()
                        if (
                            ms is None
                            or ms.model._meta.related_objects is not r_obj
                            or ms.model._meta.many_to_many is not m_obj
                        ):
                            valid = False
                            break
                if valid:
                    return c_edges, c_target, c_key, c_mv, None
                del jp_cache[cache_key]

    cur_schema = base_schema
    cur_key: str | None = None
    edges: list[JoinEdge] = []
    rel_hop_schemas: list[ModelNativeSchema] = []
    has_multi_valued = False
    start_idx = 0

    if active_fr and segments and segments[0] in active_fr:
        if for_select_related:
            return None, None, None, False, "has_joins_or_relations"
        fr_meta = active_fr[segments[0]]
        if fr_meta.has_multi_valued and not allow_multi_valued:
            return None, None, None, False, "has_joins_or_relations"
        edges.extend(fr_meta.edges)
        has_multi_valued = fr_meta.has_multi_valued
        cur_schema = fr_meta.target_schema
        cur_key = fr_meta.alias
        start_idx = 1

    for seg in segments[start_idx:]:
        fk = cur_schema.forward_fks_by_name.get(seg)
        if fk is not None:
            if for_select_related and fk.is_parent_link:
                return None, None, None, False, "model_inheritance_or_proxy"
            target_schema = get_native_schema(fk.target_model)
            if target_schema is None or not can_join_mti_target(target_schema, fk.target_join_col):
                return None, None, None, False, "model_inheritance_or_proxy"
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            edge_parent_key = resolve_mti_join_key(cur_key, fk.parent_join_key)
            edges.append(
                JoinEdge(
                    join_key=next_key,
                    parent_join_key=edge_parent_key,
                    left_col=fk.fk_col,
                    target_schema=target_schema,
                    right_col=fk.target_join_col,
                    nullable=fk.nullable,
                    is_multi_valued=False,
                    cache_name=fk.fk_name,
                    reverse_cache_name=fk.reverse_cache_name,
                )
            )
            if target_schema.is_mti:
                edges.extend(
                    build_mti_target_parent_edges(
                        target_schema,
                        next_key,
                        path_is_left=any(e.nullable for e in edges),
                    )
                )
            cur_schema = target_schema
            cur_key = next_key
            continue

        rev_map = (
            get_reverse_rels_by_accessor(cur_schema)
            if for_select_related
            else get_reverse_rels_by_query_name(cur_schema)
        )
        rev = rev_map.get(seg)
        if rev is not None:
            if not rev.is_one_to_one:
                if for_select_related or not allow_multi_valued:
                    return None, None, None, False, "has_joins_or_relations"
                has_multi_valued = True
            target_schema = get_native_schema(rev.target_model)
            if target_schema is None or not can_join_mti_target(target_schema, rev.target_fk_col):
                return None, None, None, False, "model_inheritance_or_proxy"
            rel_hop_schemas.append(cur_schema)
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            edges.append(reverse_join_edge(rev, next_key, cur_key, target_schema))
            if target_schema.is_mti:
                edges.extend(
                    build_mti_target_parent_edges(
                        target_schema,
                        next_key,
                        path_is_left=True,
                    )
                )
            cur_schema = target_schema
            cur_key = next_key
            continue

        m2m_edges, m2m_target, m2m_key, m2m_reason = resolve_m2m_hop_edges(
            cur_schema,
            seg,
            cur_key,
            allow_multi_valued=allow_multi_valued,
            for_select_related=for_select_related,
        )
        if m2m_reason is not None:
            return None, None, None, False, m2m_reason
        if m2m_edges is not None and m2m_target is not None and m2m_key is not None:
            rel_hop_schemas.append(cur_schema)
            edges.extend(m2m_edges)
            has_multi_valued = True
            cur_schema = m2m_target
            cur_key = m2m_key
            continue

        fo_spec = cur_schema.forward_foreign_objects_by_name.get(seg)
        if fo_spec is not None:
            target_schema = get_native_schema(fo_spec.target_model)
            if target_schema is None or not all(
                can_join_mti_target(target_schema, tcol) for tcol in fo_spec.to_cols
            ):
                return None, None, None, False, "model_inheritance_or_proxy"
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            left_jks = [
                resolve_mti_join_key(cur_key, sp.parent_join_key) for sp in fo_spec.from_specs
            ]
            left_cols = [sp.column for sp in fo_spec.from_specs]
            extra_on = _build_multi_col_extra_on(left_jks, left_cols, next_key, fo_spec.to_cols)
            edges.append(
                MultiColJoinEdge(
                    join_key=next_key,
                    parent_join_key=left_jks[0],
                    left_col=left_cols[0],
                    target_schema=target_schema,
                    right_col=fo_spec.to_cols[0],
                    nullable=fo_spec.nullable,
                    is_multi_valued=False,
                    cache_name=fo_spec.name,
                    reverse_cache_name=fo_spec.reverse_cache_name if for_select_related else None,
                    extra_on=extra_on,
                )
            )
            if target_schema.is_mti:
                edges.extend(
                    build_mti_target_parent_edges(
                        target_schema,
                        next_key,
                        path_is_left=any(e.nullable for e in edges),
                    )
                )
            cur_schema = target_schema
            cur_key = next_key
            continue

        if not for_select_related:
            rev_fo = get_reverse_foreign_objects_by_query_name(cur_schema).get(seg)
            if rev_fo is not None:
                if not rev_fo.is_one_to_one:
                    if not allow_multi_valued:
                        return None, None, None, False, "has_joins_or_relations"
                    has_multi_valued = True
                target_schema = get_native_schema(rev_fo.target_model)
                if target_schema is None or not all(
                    can_join_mti_target(target_schema, tcol) for tcol in rev_fo.target_cols
                ):
                    return None, None, None, False, "model_inheritance_or_proxy"
                rel_hop_schemas.append(cur_schema)
                next_key = seg if cur_key is None else f"{cur_key}__{seg}"
                left_jks = [
                    resolve_mti_join_key(cur_key, sjk) for sjk in rev_fo.source_join_keys
                ]
                extra_on = _build_multi_col_extra_on(
                    left_jks, rev_fo.source_cols, next_key, rev_fo.target_cols
                )
                edges.append(
                    MultiColJoinEdge(
                        join_key=next_key,
                        parent_join_key=left_jks[0],
                        left_col=rev_fo.source_cols[0],
                        target_schema=target_schema,
                        right_col=rev_fo.target_cols[0],
                        nullable=True,
                        is_multi_valued=(not rev_fo.is_one_to_one),
                        cache_name=rev_fo.cache_name,
                        reverse_cache_name=None,
                        extra_on=extra_on,
                    )
                )
                if target_schema.is_mti:
                    edges.extend(
                        build_mti_target_parent_edges(
                            target_schema,
                            next_key,
                            path_is_left=True,
                        )
                    )
                cur_schema = target_schema
                cur_key = next_key
                continue

            m2m_fo = get_m2m_foreign_objects_by_query_name(cur_schema).get(seg)
            if m2m_fo is not None:
                if not allow_multi_valued:
                    return None, None, None, False, "has_joins_or_relations"
                through_schema = get_native_schema(m2m_fo.through_model)
                target_schema = get_native_schema(m2m_fo.target_model)
                if (
                    through_schema is None
                    or through_schema.is_mti
                    or target_schema is None
                    or not all(
                        can_join_mti_target(target_schema, tcol) for tcol in m2m_fo.target_cols
                    )
                ):
                    return None, None, None, False, "model_inheritance_or_proxy"
                rel_hop_schemas.append(cur_schema)
                next_key = seg if cur_key is None else f"{cur_key}__{seg}"
                through_key = f"{next_key}__through"
                left_jks_1 = [
                    resolve_mti_join_key(cur_key, sjk) for sjk in m2m_fo.source_join_keys
                ]
                extra_on_1 = _build_multi_col_extra_on(
                    left_jks_1, m2m_fo.source_cols, through_key, m2m_fo.through_from_cols
                )
                extra_on_2 = _build_multi_col_extra_on(
                    [through_key] * len(m2m_fo.through_to_cols),
                    m2m_fo.through_to_cols,
                    next_key,
                    m2m_fo.target_cols,
                )
                edges.append(
                    MultiColJoinEdge(
                        join_key=through_key,
                        parent_join_key=left_jks_1[0],
                        left_col=m2m_fo.source_cols[0],
                        target_schema=through_schema,
                        right_col=m2m_fo.through_from_cols[0],
                        nullable=True,
                        is_multi_valued=True,
                        cache_name=through_key,
                        reverse_cache_name=None,
                        extra_on=extra_on_1,
                    )
                )
                edges.append(
                    MultiColJoinEdge(
                        join_key=next_key,
                        parent_join_key=through_key,
                        left_col=m2m_fo.through_to_cols[0],
                        target_schema=target_schema,
                        right_col=m2m_fo.target_cols[0],
                        nullable=m2m_fo.through_to_nullable,
                        is_multi_valued=False,
                        cache_name=m2m_fo.query_name,
                        reverse_cache_name=None,
                        extra_on=extra_on_2,
                    )
                )
                if target_schema.is_mti:
                    edges.extend(
                        build_mti_target_parent_edges(
                            target_schema,
                            next_key,
                            path_is_left=True,
                        )
                    )
                has_multi_valued = True
                cur_schema = target_schema
                cur_key = next_key
                continue

        return None, None, None, False, "has_joins_or_relations"

    edges_t = tuple(edges)
    if use_cache and cache_key is not None and edges_t:
        if jp_cache is None:
            jp_cache = {}
            base_schema.__dict__["_join_path_cache"] = jp_cache
        if len(jp_cache) >= 256:
            jp_cache.clear()
        target_wrefs = tuple(weakref.ref(e.target_schema) for e in edges_t)
        rel_snaps = tuple(
            (weakref.ref(hs), hs.model._meta.related_objects, hs.model._meta.many_to_many)
            for hs in rel_hop_schemas
        )
        jp_cache[cache_key] = (
            edges_t,
            cur_schema,
            cur_key,
            has_multi_valued,
            target_wrefs,
            rel_snaps,
        )
    return edges_t, cur_schema, cur_key, has_multi_valued, None


def _lookup_join_key(key: str, target: FieldSpec) -> str:
    return f"{key}__{target.name}" if target.is_foreign_key else key


def _trim_projected_column(
    schema: ModelNativeSchema,
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
    join_key: str,
    target: FieldSpec,
) -> tuple[list[JoinEdge] | tuple[JoinEdge, ...], str | None, FieldSpec]:
    while edges and edges[-1].join_key == join_key:
        edge = edges[-1]
        if type(edge) is not JoinEdge:
            return _trim_foreign_object_column(schema, edges, join_key, target)
        if (
            edge.is_mti_parent
            or edge.is_multi_valued
            or target.parent_join_key is not None
            or edge.right_col != target.column
        ):
            break
        parent = schema if len(edges) == 1 else edges[-2].target_schema
        fk = parent.forward_fks_by_name.get(edge.cache_name)
        if fk is None or fk.fk_col != edge.left_col or fk.is_parent_link:
            break
        target = parent.fields_by_column[fk.fk_col]
        edges = edges[:-1]
        join_key = edges[-1].join_key if edges else None
    return edges, join_key, target


def _trim_foreign_object_column(
    schema: ModelNativeSchema,
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
    join_key: str,
    target: FieldSpec,
) -> tuple[list[JoinEdge] | tuple[JoinEdge, ...], str | None, FieldSpec]:
    if edges and isinstance(edges[-1], MultiColJoinEdge):
        edge = edges[-1]
        parent = schema if len(edges) == 1 else edges[-2].target_schema
        relation = parent.forward_foreign_objects_by_name.get(edge.cache_name)
        if (
            relation is not None
            and edge.join_key == join_key
            and not edge.is_multi_valued
            and target.column in relation.to_cols
        ):
            source = relation.from_specs[relation.to_cols.index(target.column)]
            parent_key = None if len(edges) == 1 else edges[-2].join_key
            return edges[:-1], parent_key, source
    return edges, join_key, target


def _relation_reference(
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
) -> tuple[list[JoinEdge] | tuple[JoinEdge, ...], str, FieldSpec] | None:
    if edges and isinstance(edges[-1], FilteredJoinEdge) and edges[-1].reference_field is not None:
        return edges, edges[-1].join_key, edges[-1].reference_field
    if (
        len(edges) >= 2
        and type(edges[-1]) is JoinEdge
        and edges[-2].is_multi_valued
        and edges[-2].cache_name == f"{edges[-1].join_key}__through"
        and edges[-1].parent_join_key == edges[-2].join_key
    ):
        field = edges[-2].target_schema.fields_by_column.get(edges[-1].left_col)
        if field is not None:
            return edges[:-1], edges[-2].join_key, field
    return None


def _relation_value_column(
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
    target_schema: ModelNativeSchema,
    target_join_key: str,
) -> tuple[list[JoinEdge] | tuple[JoinEdge, ...], str, FieldSpec]:
    return _relation_reference(edges) or (edges, target_join_key, target_schema.pk_spec)


def _rewrite_filtered_rel_expr(
    expr: Any,
    prefix: str,
    replacement: str,
) -> tuple[Any, bool]:
    if isinstance(expr, QuerySet):
        return None, False
    if isinstance(expr, Q):
        rewritten, reason = _rewrite_filtered_rel_q(expr, prefix, replacement)
        return rewritten, reason is None
    if type(expr) is F:
        if not isinstance(expr.name, str):
            return None, False
        copied = expr.copy()
        if copied.name == prefix:
            copied.name = replacement
        elif copied.name.startswith(prefix + "__"):
            copied.name = replacement + copied.name[len(prefix) :]
        return copied, True
    if type(expr) is Value:
        return expr, True
    if hasattr(expr, "resolve_expression") and hasattr(expr, "get_source_expressions"):
        copied = expr.copy()
        new_sources = []
        for child in copied.get_source_expressions():
            if child is None:
                new_sources.append(None)
                continue
            rewritten, ok = _rewrite_filtered_rel_expr(child, prefix, replacement)
            if not ok:
                return None, False
            new_sources.append(rewritten)
        copied.set_source_expressions(new_sources)
        return copied, True
    return expr, True


def _rewrite_filtered_rel_q(
    q_obj: Q,
    prefix: str,
    replacement: str,
) -> tuple[Q | None, str | None]:
    if type(q_obj) is not Q or q_obj.connector not in (Q.AND, Q.OR, Q.XOR):
        return None, "has_annotations_or_expressions"
    new_children: list[Any] = []
    prefix_sep = prefix + "__"
    for child in q_obj.children:
        if isinstance(child, Q):
            sub_q, reason = _rewrite_filtered_rel_q(child, prefix, replacement)
            if reason is not None or sub_q is None:
                return None, reason or "has_annotations_or_expressions"
            new_children.append(sub_q)
        elif isinstance(child, tuple) and len(child) == 2:
            lhs, rhs = child
            if not isinstance(lhs, str) or not lhs:
                return None, "has_annotations_or_expressions"
            if isinstance(rhs, QuerySet):
                return None, "has_annotations_or_expressions"
            if lhs == prefix:
                new_lhs = replacement
            elif lhs.startswith(prefix_sep):
                new_lhs = replacement + lhs[len(prefix) :]
            else:
                new_lhs = lhs
            if type(rhs) is F:
                if not isinstance(rhs.name, str):
                    return None, "has_annotations_or_expressions"
                copied_rhs = rhs.copy()
                if copied_rhs.name == prefix:
                    copied_rhs.name = replacement
                elif copied_rhs.name.startswith(prefix_sep):
                    copied_rhs.name = replacement + copied_rhs.name[len(prefix) :]
                new_rhs = copied_rhs
            elif hasattr(rhs, "resolve_expression"):
                new_rhs, ok = _rewrite_filtered_rel_expr(rhs, prefix, replacement)
                if not ok:
                    return None, "has_annotations_or_expressions"
            else:
                new_rhs = rhs
            new_children.append((new_lhs, new_rhs))
        elif hasattr(child, "resolve_expression"):
            new_child, ok = _rewrite_filtered_rel_expr(child, prefix, replacement)
            if not ok or new_child is None:
                return None, "has_annotations_or_expressions"
            new_children.append(new_child)
        else:
            return None, "has_annotations_or_expressions"
    return Q.create(new_children, connector=q_obj.connector, negated=bool(q_obj.negated)), None


def build_native_filtered_relation(
    schema: ModelNativeSchema,
    alias: str,
    fr_obj: FilteredRelation,
    existing_filtered_relations: dict[str, FilteredRelationMeta],
    existing_annotations: dict[str, "AnnotationMeta"],
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[FilteredRelationMeta | None, str | None]:
    if type(fr_obj) is not FilteredRelation:
        return None, "has_annotations_or_expressions"
    if not isinstance(alias, str) or not alias or not alias.isascii() or not alias.isidentifier():
        return None, "has_annotations_or_expressions"
    if alias in existing_annotations:
        return None, "has_annotations_or_expressions"
    rel_name = fr_obj.relation_name
    if not isinstance(rel_name, str) or not rel_name:
        return None, "has_annotations_or_expressions"
    cond = fr_obj.condition
    if type(cond) is not Q:
        return None, "has_annotations_or_expressions"

    rel_parts = rel_name.split("__")
    rel_edges, target_schema, _, has_mv, reason = resolve_join_path(
        schema,
        rel_parts,
        allow_multi_valued=True,
        for_select_related=False,
        filtered_relations=existing_filtered_relations,
    )
    if reason is not None or not rel_edges or target_schema is None:
        return None, reason or "has_joins_or_relations"
    if target_schema.is_mti or any(e.is_mti_parent for e in rel_edges):
        return None, "model_inheritance_or_proxy"

    last_edge = rel_edges[-1]
    if getattr(last_edge, "extra_on", None) is not None:
        return None, "has_joins_or_relations"
    prefix_edges = list(rel_edges[:-1])
    final_parent_key = last_edge.parent_join_key
    source = prefix_edges[-1].target_schema if prefix_edges else schema
    reference = None
    if (
        last_edge.right_col != target_schema.pk_column
        and last_edge.cache_name in source.forward_fks_by_name
    ):
        field = source.fields_by_column.get(last_edge.left_col)
        if field is not None and field.is_foreign_key:
            reference = replace(field, column=last_edge.right_col)

    placeholder_final = FilteredJoinEdge(
        join_key=alias,
        parent_join_key=final_parent_key,
        left_col=last_edge.left_col,
        target_schema=target_schema,
        right_col=last_edge.right_col,
        nullable=last_edge.nullable,
        is_multi_valued=last_edge.is_multi_valued,
        cache_name=alias,
        reverse_cache_name=None,
        extra_on=None,
        reference_field=reference,
    )
    placeholder_edges = tuple(prefix_edges + [placeholder_final])
    extra_on_filter: NativeFilter | None = None

    if cond.children:
        rewritten_q, rw_reason = _rewrite_filtered_rel_q(cond, rel_name, alias)
        if rw_reason is not None or rewritten_q is None:
            return None, rw_reason or "has_annotations_or_expressions"
        temp_fr = dict(existing_filtered_relations)
        temp_fr[alias] = FilteredRelationMeta(
            alias=alias,
            relation_name=rel_name,
            edges=placeholder_edges,
            target_schema=target_schema,
            has_multi_valued=has_mv,
        )
        wf, hf, cond_joins, flt_reason, flt_empty = build_native_filter(
            schema,
            (rewritten_q,),
            {},
            annotations=existing_annotations,
            under_negation=False,
            existing_multi_valued_joins=frozenset(),
            outer_ctx=outer_ctx,
            allow_antijoin=False,
            subquery_dbs=subquery_dbs,
            filtered_relations=temp_fr,
            for_join_on=True,
        )
        if flt_reason is not None or hf is not None:
            return None, flt_reason or "has_annotations_or_expressions"
        allowed_keys = {e.join_key for e in placeholder_edges}
        if any(jk not in allowed_keys for jk in cond_joins):
            return None, "has_joins_or_relations"
        if not flt_empty:
            extra_on_filter = wf

    final_edge = replace(placeholder_final, extra_on=extra_on_filter)
    return (
        FilteredRelationMeta(
            alias=alias,
            relation_name=rel_name,
            edges=tuple(prefix_edges + [final_edge]),
            target_schema=target_schema,
            has_multi_valued=has_mv,
        ),
        None,
    )


def _record_edges(
    required_joins: dict[str, JoinEdge],
    edges: list[JoinEdge],
) -> None:
    for edge in edges:
        if edge.join_key not in required_joins:
            required_joins[edge.join_key] = edge


def _mv_edge_entry(edge: JoinEdge) -> tuple[str, str | None, str, str, str]:
    return (
        edge.join_key,
        edge.parent_join_key,
        edge.left_col,
        edge.target_schema.table,
        edge.right_col,
    )


def _rename_scalar_meta(
    sm: ScalarExprMeta,
    remap: dict[str, str],
) -> ScalarExprMeta:
    new_col_ref = (
        (remap.get(sm.col_ref[0], sm.col_ref[0]) if sm.col_ref[0] is not None else None, sm.col_ref[1])
        if sm.col_ref is not None
        else None
    )
    new_ungrouped = tuple(
        (remap.get(jk, jk) if jk is not None else None, col)
        for jk, col in sm.ungrouped_col_refs
    )
    new_json_key = None
    if sm.json_key is not None:
        j_spec, j_ref, j_path, j_as_text = sm.json_key
        new_j_ref = (remap.get(j_ref[0], j_ref[0]) if j_ref[0] is not None else None, j_ref[1])
        new_json_key = (j_spec, new_j_ref, j_path, j_as_text)
    return replace(
        sm,
        native_expr=sm.native_expr.rename_join_keys(remap),
        col_ref=new_col_ref,
        ungrouped_col_refs=new_ungrouped,
        json_key=new_json_key,
        trimmed_join=remap.get(sm.trimmed_join, sm.trimmed_join) if sm.trimmed_join else None,
    )


def _rename_agg_meta(
    am: AggMeta,
    remap: dict[str, str],
) -> AggMeta:
    return replace(am, native_agg=am.native_agg.rename_join_keys(remap))


def retire_overlapping_mv_joins(
    plan: NativeQueryPlan,
    existing_joins: dict[str, JoinEdge],
    existing_mv: frozenset[Any],
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    select_items: tuple[tuple[str, Any], ...] = (),
    select_refs: tuple[tuple[str | None, str], ...] = (),
    group_by: tuple[tuple[str, Any], ...] = (),
) -> tuple[
    bool,
    NativeQueryPlan,
    dict[str, JoinEdge],
    frozenset[Any],
    dict[str, AnnotationMeta],
    tuple[tuple[str, Any], ...],
    tuple[tuple[str | None, str], ...],
    tuple[tuple[str, Any], ...],
    bool,
] | None:
    """Retire existing multi-valued join subtrees that overlap `required_joins`
    to unique suffixed join keys (`<key>#1`, `<key>#2`, ...) so the new filter
    takes the canonical join keys (matching Django's `reuse_aliases[-1]`)."""
    if not existing_mv or not required_joins:
        return (
            False,
            plan,
            existing_joins,
            existing_mv,
            annotations,
            select_items,
            select_refs,
            group_by,
            False,
        )

    roots_to_retire: set[str] = set()
    for jk, edge in required_joins.items():
        if not edge.is_multi_valued:
            continue
        if not _mv_edges_overlap((edge,), existing_mv):
            continue
        if jk not in existing_joins:
            return None
        if isinstance(edge, FilteredJoinEdge) or getattr(edge, "extra_on", None) is not None:
            return None
        roots_to_retire.add(jk)

    if not roots_to_retire:
        return (
            False,
            plan,
            existing_joins,
            existing_mv,
            annotations,
            select_items,
            select_refs,
            group_by,
            False,
        )

    to_retire: set[str] = set(roots_to_retire)
    changed = True
    while changed:
        changed = False
        for ejk, edge in existing_joins.items():
            if ejk not in to_retire and edge.parent_join_key in to_retire:
                to_retire.add(ejk)
                changed = True

    for ejk in to_retire:
        edge = existing_joins[ejk]
        if isinstance(edge, FilteredJoinEdge) or getattr(edge, "extra_on", None) is not None:
            return None

    if plan.has_distinct_on():
        for d_jk in plan.distinct_on_join_keys():
            if d_jk in to_retire and d_jk not in required_joins:
                return None

    used_keys = set(existing_joins)
    remap: dict[str, str] = {}
    for old_k in sorted(to_retire):
        n = 1
        while (cand := f"{old_k}#{n}") in used_keys:
            n += 1
        used_keys.add(cand)
        remap[old_k] = cand

    renamed_joins: dict[str, JoinEdge] = {}
    for ejk, edge in existing_joins.items():
        if ejk in remap:
            new_k = remap[ejk]
            new_p = (
                remap.get(edge.parent_join_key, edge.parent_join_key)
                if edge.parent_join_key is not None
                else None
            )
            renamed_joins[new_k] = JoinEdge(
                join_key=new_k,
                parent_join_key=new_p,
                left_col=edge.left_col,
                target_schema=edge.target_schema,
                right_col=edge.right_col,
                nullable=edge.nullable,
                is_multi_valued=edge.is_multi_valued,
                cache_name=edge.cache_name,
                reverse_cache_name=edge.reverse_cache_name,
            )
        else:
            renamed_joins[ejk] = edge

    kept_mv = {
        entry
        for entry in existing_mv
        if not (isinstance(entry, tuple) and entry[0] in remap)
    }
    for new_k in remap.values():
        r_edge = renamed_joins[new_k]
        if r_edge.is_multi_valued:
            kept_mv.add(_mv_edge_entry(r_edge))
    renamed_mv = frozenset(kept_mv)

    renamed_plan = plan.rename_join_keys(remap)

    annotations_changed = False
    if annotations:
        renamed_annotations: dict[str, AnnotationMeta] = {}
        for alias, ann in annotations.items():
            if ann.uses_joins or ann.is_agg:
                annotations_changed = True
                renamed_annotations[alias] = replace(
                    ann,
                    scalar=(
                        _rename_scalar_meta(ann.scalar, remap)
                        if ann.scalar is not None
                        else None
                    ),
                    agg=(
                        _rename_agg_meta(ann.agg, remap)
                        if ann.agg is not None
                        else None
                    ),
                )
            else:
                renamed_annotations[alias] = ann
    else:
        renamed_annotations = annotations

    if select_items:
        new_sel_items: list[tuple[str, Any]] = []
        for kind, payload in select_items:
            if kind == "col":
                jk, col = payload
                new_jk = remap.get(jk, jk) if jk is not None else None
                new_sel_items.append(("col", (new_jk, col)))
            elif kind == "expr":
                e_alias, sm = payload
                r_ann = renamed_annotations.get(e_alias)
                if r_ann is not None and r_ann.scalar is not None:
                    new_sel_items.append(("expr", (e_alias, r_ann.scalar)))
                else:
                    new_sel_items.append(("expr", (e_alias, _rename_scalar_meta(sm, remap))))
            elif kind == "agg":
                r_ann = renamed_annotations.get(payload.alias)
                if r_ann is not None and r_ann.agg is not None:
                    new_sel_items.append(("agg", r_ann.agg))
                else:
                    new_sel_items.append(("agg", _rename_agg_meta(payload, remap)))
            else:
                new_sel_items.append((kind, payload))
        renamed_select_items = tuple(new_sel_items)
    else:
        renamed_select_items = select_items

    if select_refs:
        renamed_select_refs = tuple(
            (remap.get(jk, jk) if jk is not None else None, col)
            for jk, col in select_refs
        )
    else:
        renamed_select_refs = select_refs

    if group_by:
        new_gb: list[tuple[str, Any]] = []
        for kind, payload in group_by:
            if kind == "col":
                jk, col = payload
                new_jk = remap.get(jk, jk) if jk is not None else None
                new_gb.append(("col", (new_jk, col)))
            elif kind == "expr":
                e_alias, sm = payload
                r_ann = renamed_annotations.get(e_alias)
                if r_ann is not None and r_ann.scalar is not None:
                    new_gb.append(("expr", (e_alias, r_ann.scalar)))
                else:
                    new_gb.append(("expr", (e_alias, _rename_scalar_meta(sm, remap))))
            else:
                new_gb.append((kind, payload))
        renamed_group_by = tuple(new_gb)
    else:
        renamed_group_by = group_by

    return (
        True,
        renamed_plan,
        renamed_joins,
        renamed_mv,
        renamed_annotations,
        renamed_select_items,
        renamed_select_refs,
        renamed_group_by,
        annotations_changed,
    )


def _attach_joins_local(
    plan: NativeQueryPlan,
    existing_joins: dict[str, JoinEdge],
    new_joins: dict[str, JoinEdge],
    existing_mv: frozenset[Any] = frozenset(),
) -> tuple[NativeQueryPlan, dict[str, JoinEdge], frozenset[Any]]:
    if not new_joins:
        return plan, existing_joins, existing_mv
    merged = dict(existing_joins)
    mv_set = set(existing_mv)
    next_plan = plan
    for join_key, edge in new_joins.items():
        if edge.is_multi_valued:
            mv_set.add(_mv_edge_entry(edge))
        if join_key not in merged:
            merged[join_key] = edge
            next_plan = next_plan.with_join(
                edge.join_key,
                edge.left_col,
                edge.target_schema.table,
                edge.right_col,
                edge.nullable,
                [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields],
                edge.parent_join_key,
                getattr(edge, "extra_on", None),
            )
    return next_plan, merged, frozenset(mv_set)


def attach_select_related_joins(
    qs: QuerySet,
    plan: NativeQueryPlan,
    joins: dict[str, JoinEdge],
) -> tuple[NativeQueryPlan, dict[str, JoinEdge]]:
    plan, merged, _ = _attach_joins_local(plan, joins, qs._native_related_joins)
    return plan, merged


def prepare_distinct_model_projection(
    qs: QuerySet, plan: NativeQueryPlan, *, exists: bool
) -> NativeQueryPlan | None:
    selected = {name: ann for name, ann in qs._native_annotations.items() if ann.selected}
    deferred = qs._native_deferred
    related = qs._native_select_related if exists else ()
    if not (deferred[0] or related or (selected and not plan.has_group_by())):
        return plan

    schema = qs._native_schema
    refs = schema.select_refs
    if deferred[0] or related:
        joins = qs._native_joins
        if related:
            plan, joins = attach_select_related_joins(qs, plan, joins)
        ok, specs, related_specs = resolve_deferred_projection(
            schema,
            deferred,
            related,
            joins,
            select_related_restricted=qs._native_select_related_restricted,
            filtered_relations=qs._native_filtered_relations,
        )
        if not ok or specs is None or related_specs is None:
            return None
        refs = tuple((spec.parent_join_key, spec.column) for spec in specs)
        refs += tuple(
            (resolve_mti_join_key(key, spec.parent_join_key), spec.column)
            for key in related
            for spec in related_specs[key]
        )
    items: list[tuple[str, Any]] = [("col", ref) for ref in refs]
    for name, ann in selected.items():
        if ann.is_agg and ann.agg is not None:
            items.append(("agg", ann.agg))
        elif ann.scalar is not None:
            items.append(("expr", (name, ann.scalar)))
    plan = plan.with_select_items(_select_items_to_rust(tuple(items)))
    if (deferred[0] or related) and plan.has_group_by():
        base_keys = {spec.parent_join_key for spec in schema.concrete_fields}
        groups: list[tuple[str, Any]] = [("col", ref) for ref in refs]
        for kind, payload in qs._native_group_by:
            if kind == "expr" or (kind == "col" and payload[0] not in base_keys):
                groups.append((kind, payload))
        plan = plan.with_group_by_items(_group_by_items_to_rust(groups))
    return plan


def validate_distinct_projection(qs: QuerySet) -> None:
    for name in qs._native_distinct_fields:
        ann = qs._native_annotations.get(name)
        if ann is None or ann.selected:
            continue
        from stochelo.patch import _build_django_query_from_native

        query = _build_django_query_from_native(qs)
        query.get_compiler(using=qs.db).get_distinct()
        break


def needs_membership_subquery(qs: QuerySet, plan: NativeQueryPlan | None) -> bool:
    if plan is not None:
        return not plan.is_sliced() and (
            plan.has_qualify() or plan.has_distinct_on() or "pk" in qs._native_annotations
        )
    query = qs._query
    return bool(
        query is not None and not query.combinator and not query.is_sliced
        and (query.distinct_fields or query.where.contains_over_clause or "pk" in query.annotations)
    )


def model_membership_query(qs: QuerySet, pk: Any) -> QuerySet:
    """Compare stored keys after window filters and DISTINCT ON have chosen the rows."""
    outer = QuerySet(model=qs.model, using=qs.db).order_by()
    return outer.filter(pk=pk, pk__in=qs)


def can_clear_native_get_ordering(plan: NativeQueryPlan) -> bool:
    return not (
        plan.is_sliced() or plan.has_distinct_on() or plan.has_group_by() or plan.has_qualify()
    )


def can_clear_get_ordering(query: sql.Query) -> bool:
    """Ordering can supply grouping keys or joins consumed by window filters."""
    return (
        query.can_filter() and not query.distinct_fields
        and query.group_by is None and not query.where.contains_over_clause
        and not has_set_returning_rows(query)
    )


def _needs_exists_ordering(plan: NativeQueryPlan) -> bool:
    return plan.has_group_by() or plan.is_sliced() or plan.has_qualify()


def _exists_ordering(
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
    joins: dict[str, JoinEdge],
    order_explicit: bool,
    order_joins: dict[str, JoinEdge],
) -> NativeQueryPlan | None:
    if not order_explicit and schema.has_unsupported_default_ordering:
        return None
    if not order_explicit and not plan.is_distinct():
        if schema.has_multi_valued_default_ordering:
            plan, _ = attach_default_ordering_joins(plan, schema, joins, False)
        return plan
    plan, _ = attach_default_ordering_joins(plan, schema, joins, order_explicit, order_joins)
    if not order_explicit and plan.has_group_by() and schema.default_ordering:
        plan = plan.with_order_by(schema.default_ordering)
    if plan.has_group_by():
        plan = plan.with_ordering_columns_in_group_by(False)
    return plan


def prepare_exists_plan(qs: QuerySet, plan: NativeQueryPlan) -> NativeQueryPlan | None:
    """Keep expressions and joins that determine groups or distinct rows."""
    if (
        qs._fields is not None
        and qs._native_group_by
        and not (plan.is_distinct() and plan.is_sliced())
        and plan.has_subquery()
    ):
        plan = plan.with_group_by_items(_group_by_items_to_rust(qs._native_group_by))
    if _needs_exists_ordering(plan) and not plan.has_distinct_on():
        plan = _exists_ordering(
            plan, qs._native_schema, qs._native_joins, qs._native_order_explicit, qs._native_order_joins
        )
        if plan is None:
            return None
    if qs._fields is None and plan.is_distinct() and (
        plan.is_sliced() or (plan.has_distinct_on() and qs._native_annotations)
    ):
        return prepare_distinct_model_projection(qs, plan, exists=plan.is_sliced())
    return plan


def count_function_flags(qs: QuerySet, plan: NativeQueryPlan) -> int:
    flags = plan.function_flags()
    if qs._native_annotations and qs._fields is None and plan.is_sliced():
        for ann in qs._native_annotations.values():
            if ann.selected and ann.scalar is not None:
                flags |= ann.scalar.native_expr.function_flags() & (
                    FUNCTION_UUID7 | FUNCTION_UUID7_SHIFT
                )
    return flags


def with_multi_valued_ordering_joins(qs: QuerySet, plan: NativeQueryPlan) -> NativeQueryPlan:
    """Keep joins that can return several rows for one model, even after removing the sort."""
    joins = qs._native_order_joins
    if not qs._native_order_explicit and qs._native_schema.has_multi_valued_default_ordering:
        plan, _ = attach_default_ordering_joins(plan, qs._native_schema, qs._native_joins, False)
    elif qs._native_order_explicit and joins and any(edge.is_multi_valued for edge in joins.values()):
        plan, _, _ = _attach_joins_local(plan, qs._native_joins, joins)
    return plan


def prepare_count_plan(qs: QuerySet, plan: NativeQueryPlan) -> NativeQueryPlan:
    if (
        qs._fields is None
        and qs._native_has_agg_annotations
        and plan.has_group_by()
        and not plan.is_distinct()
        and not qs._native_schema.model._meta.concrete_model._meta.managed
        and not qs._native_schema.is_composite_pk
    ):
        pk = (None, qs._native_schema.pk_column)
        items: list[tuple[str, Any]] = [("col", pk)]
        for name, ann in qs._native_annotations.items():
            if not ann.selected:
                continue
            if ann.agg is not None:
                items.append(("agg", ann.agg))
            elif ann.scalar is not None:
                items.append(("expr", (name, ann.scalar)))
        plan = plan.with_group_by([pk]).with_select_items(_select_items_to_rust(tuple(items)))
    if plan.is_distinct() and not (qs._native_order_explicit or plan.is_sliced() or plan.has_distinct_on()):
        return plan.with_order_by([])
    preserve_groups = qs._native_order_explicit and plan.has_group_by()
    if preserve_groups:
        has_order_by_wrapper = False
        if plan.is_distinct() and not plan.is_sliced():
            has_order_by_wrapper = any(
                isinstance(field, OrderBy) for field in _ordering_terms(qs._native_ops)
            )
        plan = plan.with_ordering_columns_in_group_by(has_order_by_wrapper)
    if (
        (preserve_groups or plan.is_distinct() or plan.is_sliced() or plan.has_distinct_on())
        and (
            (qs._native_schema.default_ordering_edges and not qs._native_order_explicit)
            or qs._native_order_joins
        )
    ):
        plan, _ = attach_default_ordering_joins(
            plan,
            qs._native_schema,
            qs._native_joins,
            qs._native_order_explicit,
            qs._native_order_joins,
        )
    elif qs._native_order_joins or qs._native_schema.has_multi_valued_default_ordering:
        plan = with_multi_valued_ordering_joins(qs, plan)
    return plan


def attach_default_ordering_joins(
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
    existing_joins: dict[str, JoinEdge],
    order_explicit: bool,
    order_joins: dict[str, JoinEdge] | None = None,
) -> tuple[NativeQueryPlan, dict[str, JoinEdge]]:
    if not order_explicit:
        if not schema.default_ordering_edges or (
            plan.has_group_by() and not plan.is_distinct()
            and not schema.has_multi_valued_default_ordering
        ):
            return plan, existing_joins
        if not plan.has_projected_default_ordering():
            order_joins = {edge.join_key: edge for edge in schema.default_ordering_edges}
    if not order_joins:
        return plan, existing_joins
    next_plan, merged_joins, _ = _attach_joins_local(plan, existing_joins, order_joins)
    return next_plan, merged_joins


def _validate_group_ordering(qs: QuerySet, method: str) -> None:
    """Use Django's grouping when HAVING or a subquery may add extra SQL columns."""
    schema = qs._native_schema
    if (
        schema is not None
        and not _has_op_kind(qs._native_ops, ("filter", "filter_sticky", "combine"))
        and not qs._native_plan.has_subquery()
        and all(("col", (pk.parent_join_key, pk.column)) in qs._native_group_by for pk in schema.pk_specs)
    ):
        return
    qs._check_ordering_first_last_queryset_aggregation(method=method)


def _group_by_items_to_rust(
    items: list[tuple[str, Any]] | tuple[tuple[str, Any], ...],
    joins: dict[str, JoinEdge] | None = None,
) -> list[tuple[str, Any]]:
    rust_items: list[tuple[str, Any]] = []
    for kind, payload in items:
        if kind == "col":
            key, column = payload
            if joins and key is not None and key in joins:
                target = joins[key].target_schema
                if column == target.pk_column and target.can_group_by_pk:
                    kind = "pk"
            rust_items.append((kind, payload))
        elif kind == "expr":
            _, scalar_meta = payload
            rust_items.append(("expr", scalar_meta.native_expr))
    return rust_items


def _group_by_identity_keys(
    items: list[tuple[str, Any]] | tuple[tuple[str, Any], ...],
) -> set[tuple[str, Any]]:
    keys: set[tuple[str, Any]] = set()
    for kind, payload in items:
        if kind == "col":
            keys.add(("col", payload))
        elif kind == "expr":
            keys.add(("expr", payload[0]))
    return keys


def _select_items_to_rust(items: tuple[tuple[str, Any], ...]) -> list[tuple[str, Any]]:
    rust_items: list[tuple[str, Any]] = []
    for kind, payload in items:
        if kind == "col":
            rust_items.append(("col", payload))
        elif kind == "expr":
            alias, scalar_meta = payload
            rust_items.append(("expr", (alias, scalar_meta.native_expr)))
        elif kind == "agg":
            rust_items.append(("agg", payload.native_agg))
    return rust_items


@dataclass(frozen=True, slots=True)
class _SubqueryColumn:
    value_kind: str
    nullable: bool
    output_type: type[models.Field] | None


def _single_select_item_meta(
    inner_schema: ModelNativeSchema,
    item: tuple[str, Any],
    inner_joins: dict[str, JoinEdge],
) -> _SubqueryColumn | None:
    kind, payload = item
    if kind == "col":
        jk, col = payload
        if jk is None:
            spec = inner_schema.local_fields_by_column[col]
            vk = _field_value_kind(spec)
            if vk == "other":
                return None
            return _SubqueryColumn(vk, spec.nullable, _column_output_type(spec))
        edge = inner_joins[jk]
        spec = edge.target_schema.local_fields_by_column[col]
        vk = _field_value_kind(spec)
        if vk == "other":
            return None
        eff_null = spec.nullable or edge.nullable
        cur_parent = edge.parent_join_key
        while cur_parent is not None and not eff_null:
            p_edge = inner_joins[cur_parent]
            eff_null = eff_null or p_edge.nullable
            cur_parent = p_edge.parent_join_key
        return _SubqueryColumn(vk, eff_null, _column_output_type(spec))
    if kind == "expr":
        _, scalar_meta = payload
        if scalar_meta.value_kind in ("other", "null"):
            return None
        return _SubqueryColumn(scalar_meta.value_kind, scalar_meta.nullable, scalar_meta.output_type)
    if kind == "agg":
        agg_meta: AggMeta = payload
        if agg_meta.value_kind == "other":
            return None
        return _SubqueryColumn(agg_meta.value_kind, agg_meta.nullable, agg_meta.output_type)
    return None


def projected_model_groups(
    schema: ModelNativeSchema,
    groups: tuple[tuple[str, Any], ...],
    annotations: dict[str, AnnotationMeta],
    required: Iterable[tuple[str | None, str]],
) -> tuple[tuple[str, Any], ...]:
    columns = set(schema.select_refs)
    columns.update(required)
    for ann in annotations.values():
        if not ann.selected or ann.scalar is None:
            continue
        if ann.is_agg:
            columns.update(ann.scalar.ungrouped_col_refs)
        elif ann.scalar.col_ref is not None:
            columns.add(ann.scalar.col_ref)

    def selected(kind, payload):
        if kind == "col":
            return payload in columns
        return annotations[payload[0]].selected

    return tuple(item for item in groups if selected(*item))


def post_agg_projection_fallback(
    select_items: tuple[tuple[str, Any], ...],
    group_by_items: tuple[tuple[str, Any], ...],
    schema: ModelNativeSchema,
    annotations: dict[str, AnnotationMeta],
    plan: NativeQueryPlan,
    prev_select_items: tuple[tuple[str, Any], ...],
    has_expr_order: bool,
) -> str | None:
    if not group_by_items:
        return "has_annotations_or_expressions"
    if not has_expr_order:
        for kind, _ in select_items:
            if kind not in ("col", "agg"):
                break
        else:
            return None
    group_by_col_set = {payload for kind, payload in group_by_items if kind == "col"}
    group_by_expr_aliases = {payload[0] for kind, payload in group_by_items if kind == "expr"}
    all_base_grouped = all(ref in group_by_col_set for ref in schema.select_refs)
    for kind, payload in select_items:
        if kind in ("col", "agg"):
            continue
        elif kind == "expr":
            alias, scalar_meta = payload
            if alias in group_by_expr_aliases:
                continue
            if scalar_meta.contains_agg:
                if all(u_ref in group_by_col_set for u_ref in scalar_meta.ungrouped_col_refs):
                    continue
                return "has_annotations_or_expressions"
            ann = annotations.get(alias)
            if (
                ann is None
                or scalar_meta.contains_window
                or (
                    ann.uses_joins
                    and (
                        not all_base_grouped
                        or NativeQueryPlan(schema.native_schema)
                        .with_select_items([("expr", ("_s", scalar_meta.native_expr))])
                        .has_subquery()
                        or not all(
                            u_ref in group_by_col_set for u_ref in scalar_meta.ungrouped_col_refs
                        )
                    )
                )
            ):
                return "has_annotations_or_expressions"
        else:
            return "has_annotations_or_expressions"
    if has_expr_order:
        group_by_expr_aliases.update(
            p[0] for k, p in prev_select_items
            if k == "expr" and not p[1].contains_agg and not p[1].is_literal
        )
        if group_by_expr_aliases:
            new_expr_aliases = {p[0] for k, p in select_items if k == "expr"}
            if not group_by_expr_aliases.issubset(new_expr_aliases) and plan.has_subquery():
                return "masked_subquery_ordering"
    return None


def _can_reuse_exists_plan(qs: QuerySet, payload: Any) -> bool:
    """Only the first filter may still need binding to the enclosing query."""
    if (
        not qs._native_annotations
        or qs._native_multi_valued_joins
        or qs._native_filtered_relations
        or qs._native_has_agg_annotations
        or qs._native_state_mask & 64
        or qs._native_plan.has_group_by()
        or qs._native_plan.has_qualify()
    ):
        return False
    node = qs._native_ops
    while node is not None and node[1] in ("filter", "annotate", "alias", "values", "slice"):
        node = node[0]
    if node is None or node[1] != "validated":
        return False
    first = node[0]
    return first[0] is None and first[1] == "filter" and first[2] is payload


def _replay_inner_ops_with_outer(
    inner_qs: QuerySet,
    inner_schema: ModelNativeSchema,
    outer_ctx: OuterRefContext,
    subquery_dbs: set[str] | None = None,
    *,
    for_exists: bool = False,
) -> tuple[
    NativeQueryPlan | None,
    tuple[tuple[str, Any], ...] | None,
    dict[str, JoinEdge],
    dict[str, JoinEdge],
    bool,
    bool,
    bool,
    str | None,
]:
    if (
        for_exists
        and not (inner_qs._native_state_mask & (64 | 128))
        and not inner_qs._native_annotations
        and not inner_qs._native_filtered_relations
        and not inner_qs._native_order_explicit
        and not outer_ctx.filtered_relations
        and not inner_qs._native_plan.is_distinct()
    ):
        bound = inner_qs._native_plan.bind_exists_outer_refs(
            get_rust_schema_meta(outer_ctx.schema), _BRIDGE_FAST_FILTER_TYPES, outer_ctx.annotations
        )
        if bound is not None:
            plan, edges = bound
            if edges:
                _record_edges(outer_ctx.required_joins, list(edges.values()))
            return (
                plan, inner_qs._native_select_items, inner_qs._native_joins, {},
                inner_qs._fields is not None, False, False, None,
            )
    plan, joins = make_initial_plan(inner_schema)
    order_joins: dict[str, JoinEdge] = {}
    mv_joins: frozenset[str] = frozenset()
    sticky_mv: frozenset[str] = frozenset()
    annotations: dict[str, AnnotationMeta] = {}
    filtered_relations: dict[str, FilteredRelationMeta] = {}
    select_items: tuple[tuple[str, Any], ...] = tuple(("col", ref) for ref in inner_schema.select_refs)
    select_keys: tuple[str, ...] = inner_schema.attnames
    group_by_items: tuple[tuple[str, Any], ...] = ()
    having_columns: set[tuple[str | None, str]] = set()
    masked_columns: set[tuple[str | None, str]] = set()
    has_values = False
    has_agg = False
    order_explicit = False
    order_fields: tuple[Any, ...] = ()
    has_expr_order = False

    skip_order = for_exists and not _needs_exists_ordering(inner_qs._native_plan)
    for op_kind, payload in _iter_ops(getattr(inner_qs, "_native_ops", _OPS_EMPTY)):
        if skip_order and op_kind in ("order_by", "reverse"):
            continue
        refresh_order = False
        if op_kind in ("filter", "filter_sticky"):
            negate, f_args, f_kwargs = payload
            cur_sticky_mv = sticky_mv if op_kind == "filter_sticky" else frozenset()
            wf, hf, req_joins, reason, is_empty = build_native_filter(
                inner_schema,
                f_args,
                f_kwargs,
                annotations=annotations,
                under_negation=negate,
                existing_multi_valued_joins=mv_joins,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                filtered_relations=filtered_relations,
                sticky_multi_valued_joins=cur_sticky_mv,
                allow_split_mv=not cur_sticky_mv,
            )
            if reason is None and cur_sticky_mv and _mv_edges_overlap(
                tuple(req_joins.values()), cur_sticky_mv
            ):
                reason = "has_joins_or_relations"
            if reason is not None:
                return None, None, {}, {}, False, False, False, reason
            if (
                for_exists and not is_empty and wf is not None and hf is None and not req_joins
                and _can_reuse_exists_plan(inner_qs, payload)
            ):
                bound = inner_qs._native_plan.with_filter(wf, negate, prepend=True)
                return (
                    bound, inner_qs._native_select_items, inner_qs._native_joins, {},
                    inner_qs._fields is not None, False, False, None,
                )
            if not is_empty:
                if mv_joins and req_joins and not cur_sticky_mv:
                    retire_res = retire_overlapping_mv_joins(
                        plan,
                        joins,
                        mv_joins,
                        req_joins,
                        annotations,
                        select_items,
                        (),
                        group_by_items,
                    )
                    if retire_res is None:
                        return None, None, {}, {}, False, False, False, "has_joins_or_relations"
                    (
                        did_split,
                        plan,
                        joins,
                        mv_joins,
                        annotations,
                        select_items,
                        _,
                        group_by_items,
                        ann_changed,
                    ) = retire_res
                    refresh_order = did_split and order_explicit and (ann_changed or has_values)
                    if did_split and ann_changed:
                        wf, hf, req_joins, reason, is_empty = build_native_filter(
                            inner_schema,
                            f_args,
                            f_kwargs,
                            annotations=annotations,
                            under_negation=negate,
                            existing_multi_valued_joins=mv_joins,
                            outer_ctx=outer_ctx,
                            subquery_dbs=subquery_dbs,
                            filtered_relations=filtered_relations,
                            sticky_multi_valued_joins=cur_sticky_mv,
                            allow_split_mv=True,
                        )
                        if reason is not None:
                            return None, None, {}, {}, False, False, False, reason
                        if any(
                            edge.is_multi_valued and jk in joins
                            for jk, edge in req_joins.items()
                        ):
                            return None, None, {}, {}, False, False, False, "has_joins_or_relations"
                plan, joins, mv_joins = _attach_joins_local(plan, joins, req_joins, mv_joins)
                if wf is not None:
                    plan = plan.with_filter(wf, negate)
                if hf is not None:
                    plan = plan.with_having(hf, negate)
                    if not has_values:
                        having_columns.update(hf.ungrouped_col_refs())
                    elif masked_columns:
                        restored = tuple(
                            ("col", ref) for ref in hf.ungrouped_col_refs() if ref in masked_columns
                        )
                        if restored:
                            masked_columns.difference_update(ref for _, ref in restored)
                            group_by_items += restored
                            plan = plan.with_group_by_items(_group_by_items_to_rust(group_by_items))
                new_mv = frozenset(
                    _mv_edge_entry(edge) for edge in req_joins.values() if edge.is_multi_valued
                )
                sticky_mv = cur_sticky_mv | new_mv
        elif op_kind == "order_by":
            order_fields = payload
            refresh_order = True
        elif op_kind == "reverse":
            if (plan.has_group_by() and not order_explicit) or (
                inner_schema.has_unsupported_default_ordering and not order_explicit
            ):
                return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
            plan = plan.with_reversed()
        elif op_kind == "distinct":
            if payload:
                return None, None, {}, {}, False, False, False, "distinct_on_fields"
            plan = plan.with_distinct()
        elif op_kind == "slice":
            start, stop = payload
            plan = plan.with_slice(start, stop)
        elif op_kind == "empty":
            plan = plan.with_empty()
        elif op_kind == "values":
            fields = payload
            if not fields and inner_qs._iterable_class is FlatValuesListIterable:
                keys = (inner_schema.concrete_fields[0].attname,)
                items: tuple[tuple[str, Any], ...] = (
                    ("col", inner_schema.select_refs[0]),
                )
                req_joins = {}
                reason = None
            else:
                if inner_schema.is_composite_pk and fields == ("pk",):
                    fields = tuple(spec.attname for spec in inner_schema.pk_specs)
                keys, items, req_joins, reason = build_native_select_fields(
                    inner_schema, fields, annotations, filtered_relations=filtered_relations
                )
            if reason is not None or keys is None or items is None:
                return None, None, {}, {}, False, False, False, reason or "has_joins_or_relations"
            if has_agg and post_agg_projection_fallback(
                items,
                group_by_items,
                inner_schema,
                annotations,
                plan,
                select_items,
                has_expr_order,
            ):
                return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
            plan, joins, mv_joins = _attach_joins_local(plan, joins, req_joins, mv_joins)
            if all(k == "col" for k, _ in items):
                plan = plan.with_select_columns([p for _, p in items])
            else:
                plan = plan.with_select_items(_select_items_to_rust(items))
            mask_unselected_annotations(annotations, fields)
            if not has_values and len(group_by_items) > len(inner_schema.select_refs):
                projected = projected_model_groups(
                    inner_schema, group_by_items, annotations, having_columns
                )
                if projected != group_by_items:
                    masked_columns = {
                        ref for kind, ref in group_by_items
                        if kind == "col" and (kind, ref) not in projected
                    }
                    group_by_items = projected
                    plan = plan.with_group_by_items(_group_by_items_to_rust(projected))
            select_keys = keys
            select_items = items
            has_values = True
            refresh_order = order_explicit and bool(mv_joins)
        elif op_kind in ("annotate", "alias"):
            is_selected = op_kind == "annotate"
            is_post_slice = plan.is_sliced()
            if is_post_slice and (has_agg or plan.has_group_by()):
                return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
            a_args, a_kwargs = payload
            incoming: dict[str, Any] = {}
            for a_arg in a_args:
                try:
                    alias = a_arg.default_alias
                except (AttributeError, TypeError):
                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                incoming[alias] = a_arg
            incoming.update(a_kwargs)
            refresh_order = order_explicit and (
                not incoming.keys().isdisjoint(annotations)
                or (is_selected and has_expr_order and bool(mv_joins))
            )
            req_joins = {}
            added_agg = False
            added_fr_aliases: set[str] = set()
            for alias, a_expr in incoming.items():
                if not isinstance(alias, str) or not alias.isascii() or not alias.isidentifier():
                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                if isinstance(a_expr, FilteredRelation):
                    fr_meta, fr_reason = build_native_filtered_relation(
                        inner_schema,
                        alias,
                        a_expr,
                        filtered_relations,
                        annotations,
                        outer_ctx=outer_ctx,
                        subquery_dbs=subquery_dbs,
                    )
                    if fr_reason is not None or fr_meta is None:
                        return None, None, {}, {}, False, False, False, fr_reason or "has_annotations_or_expressions"
                    if is_post_slice and fr_meta.has_multi_valued:
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    filtered_relations[alias] = fr_meta
                    added_fr_aliases.add(alias)
                    continue
                if (
                    is_selected
                    and type(a_expr) is F
                    and a_expr.name == alias
                    and alias in annotations
                    and not annotations[alias].selected
                ):
                    existing_ann = annotations[alias]
                    if is_post_slice and (
                        existing_ann.is_agg
                        or (
                            existing_ann.scalar is not None
                            and (
                                existing_ann.scalar.contains_agg
                                or existing_ann.scalar.contains_window
                            )
                        )
                    ):
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    annotations[alias] = replace(existing_ann, selected=True)
                    if existing_ann.is_agg:
                        added_agg = True
                    continue
                if type(a_expr) in SUPPORTED_AGG_TYPES:
                    if is_post_slice:
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    agg_m, reason = build_native_agg(
                        inner_schema,
                        alias,
                        a_expr,
                        annotations,
                        req_joins,
                        allow_multi_valued=True,
                        outer_ctx=outer_ctx,
                        subquery_dbs=subquery_dbs,
                        filtered_relations=filtered_relations,
                    )
                    if reason is not None or agg_m is None:
                        return None, None, {}, {}, False, False, False, reason or "has_annotations_or_expressions"
                    annotations[alias] = AnnotationMeta(
                        alias=alias, is_agg=True, agg=agg_m, selected=is_selected
                    )
                    added_agg = True
                else:
                    expr_joins: dict[str, JoinEdge] = {}
                    sc_m, reason = build_native_scalar_expr(
                        inner_schema,
                        a_expr,
                        annotations,
                        expr_joins,
                        allow_multi_valued=True,
                        outer_ctx=outer_ctx,
                        subquery_dbs=subquery_dbs,
                        allow_aggregates=True,
                        filter_annotations=annotations,
                        filtered_relations=filtered_relations,
                    )
                    if (
                        reason is not None
                        or sc_m is None
                        or sc_m.value_kind == "null"
                        or sc_m.needs_output_field
                    ):
                        return None, None, {}, {}, False, False, False, reason or "has_annotations_or_expressions"
                    if is_post_slice and (
                        sc_m.contains_agg
                        or sc_m.contains_window
                        or any(edge.is_multi_valued for edge in expr_joins.values())
                    ):
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    _record_edges(req_joins, list(expr_joins.values()))
                    is_expr_agg = sc_m.contains_agg
                    prior_joined = any(
                        a.uses_joins for a in annotations.values() if not a.is_agg
                    )
                    annotations[alias] = AnnotationMeta(
                        alias=alias,
                        is_agg=is_expr_agg,
                        scalar=sc_m,
                        selected=is_selected,
                        uses_joins=bool(expr_joins) or prior_joined,
                        literal=a_expr if type(a_expr) is Value else None,
                        order_source=joined_order_source(a_expr, annotations, expr_joins),
                    )
                    if is_expr_agg:
                        added_agg = True
            was_agg = has_agg
            has_agg = has_agg or added_agg
            plan, joins, mv_joins = _attach_joins_local(plan, joins, req_joins, mv_joins)
            if has_values:
                keys_list = list(select_keys)
                items_list = list(select_items)
                if is_selected:
                    for alias in incoming:
                        if alias in added_fr_aliases:
                            continue
                        ann = annotations[alias]
                        new_item = (
                            ("agg", ann.agg)
                            if (ann.is_agg and ann.agg is not None)
                            else ("expr", (alias, ann.scalar))
                        )
                        if alias in keys_list:
                            items_list[keys_list.index(alias)] = new_item
                        else:
                            keys_list.append(alias)
                            items_list.append(new_item)
                if was_agg and not added_agg and any(
                    k == "expr" and p[1].contains_window for k, p in items_list
                ):
                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                if added_agg:
                    group_terms: list[tuple[str, Any]] = []
                    seen_cols: set[tuple[str | None, str]] = set()
                    seen_expr_aliases: set[str] = set()
                    agg_expr_metas: list[Any] = []
                    for k_i, p_i in items_list:
                        if k_i == "col":
                            if p_i not in seen_cols:
                                seen_cols.add(p_i)
                                group_terms.append(("col", p_i))
                        elif k_i == "expr":
                            e_alias, expr_meta = p_i
                            if expr_meta.contains_agg:
                                agg_expr_metas.append(expr_meta)
                            else:
                                if expr_meta.contains_window:
                                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                                if expr_meta.is_literal or expr_meta.is_uncorrelated_subquery or (
                                    expr_meta.is_col and expr_meta.col_ref is None
                                ):
                                    continue
                                if e_alias not in seen_expr_aliases:
                                    seen_expr_aliases.add(e_alias)
                                    group_terms.append(("expr", (e_alias, expr_meta)))
                    for expr_meta in agg_expr_metas:
                        for u_ref in expr_meta.ungrouped_col_refs:
                            if u_ref not in seen_cols:
                                if seen_expr_aliases:
                                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                                seen_cols.add(u_ref)
                                group_terms.append(("col", u_ref))
                    if not group_terms:
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    if (
                        was_agg
                        and not is_selected
                        and _group_by_identity_keys(group_terms) != _group_by_identity_keys(group_by_items)
                    ):
                        return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                    if all(k == "col" for k, _ in group_terms):
                        plan = plan.with_group_by([p for _, p in group_terms])
                    else:
                        plan = plan.with_group_by_items(_group_by_items_to_rust(group_terms))
                    group_by_items = tuple(group_terms)
                    masked_columns.clear()
                select_keys = tuple(keys_list)
                select_items = tuple(items_list)
                plan = plan.with_select_items(_select_items_to_rust(select_items))
            elif has_agg:
                if any(
                    a.selected
                    and not a.is_agg
                    and (a.scalar is None or a.scalar.contains_window)
                    for a in annotations.values()
                ):
                    return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"
                grp_terms: list[tuple[str, Any]] = [("col", ref) for ref in inner_schema.select_refs]
                seen_grp_cols = set(inner_schema.select_refs)
                m_items: list[tuple[str, Any]] = [("col", ref) for ref in inner_schema.select_refs]
                for a_alias, ann in annotations.items():
                    if ann.is_agg and ann.scalar is not None:
                        for u_ref in ann.scalar.ungrouped_col_refs:
                            if u_ref not in seen_grp_cols:
                                seen_grp_cols.add(u_ref)
                                grp_terms.append(("col", u_ref))
                    elif ann.selected and ann.scalar is not None and not ann.scalar.is_literal:
                        if ann.scalar.col_ref is not None:
                            if ann.scalar.col_ref not in seen_grp_cols:
                                seen_grp_cols.add(ann.scalar.col_ref)
                                grp_terms.append(("col", ann.scalar.col_ref))
                        else:
                            grp_terms.append(("expr", (a_alias, ann.scalar)))
                    if not ann.selected:
                        continue
                    if ann.agg is not None:
                        m_items.append(("agg", ann.agg))
                    elif ann.scalar is not None:
                        m_items.append(("expr", (a_alias, ann.scalar)))
                if all(k == "col" for k, _ in grp_terms):
                    plan = plan.with_group_by([p for _, p in grp_terms])
                else:
                    plan = plan.with_group_by_items(_group_by_items_to_rust(grp_terms))
                plan = plan.with_select_items(_select_items_to_rust(tuple(m_items)))
                group_by_items = tuple(grp_terms)
        elif op_kind in ("only", "defer"):
            if op_kind == "defer" and payload == (None,):
                continue
            for field_name in payload:
                if not isinstance(field_name, str):
                    return None, None, {}, {}, False, False, False, "has_unsupported_lookup"
                if field_name != "pk" and field_name not in inner_schema.fields_by_lookup_name:
                    return None, None, {}, {}, False, False, False, "has_unsupported_lookup"
        elif op_kind == "select_related":
            continue
        else:
            return None, None, {}, {}, False, False, False, "has_annotations_or_expressions"

        if refresh_order:
            selected_agg_aliases = (
                frozenset(
                    payload_i.alias if kind_i == "agg" else payload_i[0]
                    for kind_i, payload_i in select_items
                    if kind_i == "agg" or (kind_i == "expr" and payload_i[1].contains_agg)
                )
                if has_values
                else frozenset(a for a, m in annotations.items() if m.is_agg and m.selected)
            )
            if selected_agg_aliases and inner_qs._fields is not None:
                selected_agg_aliases = selected_agg_aliases.intersection(inner_qs._fields)
            allowed_grp_exprs: frozenset[str] | None = None
            grp_col_set = None
            if plan.has_group_by():
                grp_col_set = {p for k, p in group_by_items if k == "col"}
                if not all(ref in grp_col_set for ref in inner_schema.select_refs):
                    selected_expr_aliases = {
                        p[0] for k, p in select_items if k == "expr" and not p[1].contains_agg
                    }
                    grp_expr_aliases = {p[0] for k, p in group_by_items if k == "expr"}
                    allowed_grp_exprs = frozenset(selected_expr_aliases & grp_expr_aliases)
            order_items, req_joins, reason, non_col = build_native_order_by(
                inner_schema,
                order_fields,
                annotations,
                selected_agg_aliases,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allowed_grouped_expr_aliases=allowed_grp_exprs,
                grouped_columns=grp_col_set,
                selected_fields=inner_qs._fields or (),
                selected_columns=(
                    selected_join_columns(select_keys, select_items) if has_values and mv_joins else None
                ),
                filtered_relations=filtered_relations,
            )
            if reason is not None or order_items is None:
                return None, None, {}, {}, False, False, False, reason or "has_annotations_or_expressions"
            order_joins = dict(req_joins)
            if non_col:
                plan = plan.with_order_by_items(order_items)
            else:
                plan = plan.with_order_by([(ref[0], ref[1], desc) for _, ref, desc in order_items])
            order_explicit = True
            has_expr_order = non_col

    if for_exists and plan.is_distinct() and plan.is_sliced():
        plan = _distinct_exists_subquery(inner_qs, plan, annotations)
    return plan, select_items, joins, order_joins, has_values, order_explicit, has_expr_order, None


_SUBQUERY_WIN_TLS = threading.local()


def get_subquery_window_seq() -> int:
    return getattr(_SUBQUERY_WIN_TLS, "seq", 0)


def _distinct_exists_subquery(
    qs: QuerySet,
    plan: NativeQueryPlan,
    annotations: dict[str, AnnotationMeta],
) -> NativeQueryPlan:
    if qs._fields is not None or not annotations:
        return plan
    _, items, _, _ = build_native_select_fields(qs._native_schema, (), annotations)
    return plan.with_select_items(_select_items_to_rust(items)) if items is not None else plan


def _is_uncorrelated_subquery(expr: Subquery | QuerySet) -> bool:
    qs = expr if isinstance(expr, QuerySet) else expr._native_subquery_qs
    return not getattr(qs, "_native_has_outer_ref", False)


def build_native_subquery_plan(
    subq_or_qs: Any,
    outer_schema: ModelNativeSchema,
    outer_annotations: dict[str, AnnotationMeta],
    outer_required_joins: dict[str, JoinEdge],
    *,
    for_exists: bool,
    for_in: bool,
    outer_ctx: OuterRefContext | None = None,
    in_target_column: str | None = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeQueryPlan | None, _SubqueryColumn | None, str | None]:
    explicit_out: Any = None
    if isinstance(subq_or_qs, Subquery):
        if type(subq_or_qs) not in (Subquery, Exists):
            return None, None, "has_annotations_or_expressions"
        if getattr(subq_or_qs, "extra", None):
            return None, None, "has_annotations_or_expressions"
        if subq_or_qs.template != type(subq_or_qs).template:
            return None, None, "has_annotations_or_expressions"
        if "query" in subq_or_qs.__dict__:
            return None, None, "has_annotations_or_expressions"
        inner_qs = subq_or_qs.__dict__.get("_native_subquery_qs")
        if inner_qs is None:
            return None, None, "has_annotations_or_expressions"
        if type(subq_or_qs) is Subquery:
            explicit_out = _get_explicit_output_field(subq_or_qs)
    elif isinstance(subq_or_qs, QuerySet):
        inner_qs = subq_or_qs
    else:
        return None, None, "has_annotations_or_expressions"

    if (
        getattr(inner_qs, "_deferred_filter", None) is not None
        and getattr(inner_qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(inner_qs)
    ):
        _neg, _f_args, _f_kwargs = inner_qs._deferred_filter
        inner_qs._deferred_filter = None
        inner_qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)

    if has_non_shadow_query(inner_qs):
        from stochelo.query_recovery import can_recover_queryset

        if can_recover_queryset(inner_qs) is not None:
            recovered_inner = QuerySet._clone(inner_qs)
            if getattr(recovered_inner, "_native_plan", None) is not None:
                inner_qs = recovered_inner
            else:
                return None, None, "direct_query_access"
        else:
            if for_in and type(inner_qs) is QuerySet:
                reason = getattr(inner_qs._query, "_stochelo_fallback_reason", None)
                if reason in (
                    "has_joins_or_relations", "has_annotations_or_expressions",
                    "has_unsupported_lookup", "distinct_on_fields",
                ):
                    return None, None, reason
            return None, None, "direct_query_access"

    inner_plan: NativeQueryPlan | None = getattr(inner_qs, "_native_plan", None)
    inner_schema: ModelNativeSchema | None = getattr(inner_qs, "_native_schema", None)
    if inner_plan is None or inner_schema is None:
        return None, None, "has_annotations_or_expressions"

    local_sub_dbs: set[str] = set()
    inner_db = getattr(inner_qs, "_db", None)
    if inner_db is not None:
        local_sub_dbs.add(inner_db)
    inner_nested_dbs = getattr(inner_qs, "_native_subquery_dbs", ())
    if inner_nested_dbs:
        local_sub_dbs.update(inner_nested_dbs)

    if getattr(inner_qs, "_native_has_outer_ref", False):
        local_outer_joins: dict[str, JoinEdge] = {}
        next_outer_ctx = OuterRefContext(
            schema=outer_schema,
            annotations=outer_annotations,
            required_joins=local_outer_joins,
            parent=outer_ctx,
            filtered_relations=_get_active_filtered_relations(None),
        )
        (
            inner_plan,
            inner_select_items,
            inner_joins,
            inner_order_joins,
            has_values,
            order_explicit,
            has_expr_order,
            reason,
        ) = _replay_inner_ops_with_outer(
            inner_qs, inner_schema, next_outer_ctx, subquery_dbs=local_sub_dbs, for_exists=for_exists
        )
        if reason is not None or inner_plan is None or inner_select_items is None:
            return None, None, reason or "has_annotations_or_expressions"
        if (not for_exists or _needs_exists_ordering(inner_plan)) and (
            not for_in or inner_plan.is_sliced()
        ):
            ordering = inner_order_joins.values() if order_explicit else inner_schema.default_ordering_edges
            if ordering and any(
                edge.target_schema.table == outer_schema.table
                and edge.join_key not in inner_joins
                and not inner_plan.has_trimmed_join(edge.join_key)
                for edge in ordering
            ):
                return None, None, "has_joins_or_relations"
        _record_edges(outer_required_joins, list(local_outer_joins.values()))
    else:
        inner_plan = inner_plan.clone_plan()
        inner_select_items = getattr(inner_qs, "_native_select_items", ())
        inner_joins = getattr(inner_qs, "_native_joins", {})
        inner_order_joins = getattr(inner_qs, "_native_order_joins", {})
        has_values = inner_qs._fields is not None
        order_explicit = bool(getattr(inner_qs, "_native_order_explicit", False))
        has_expr_order = bool(getattr(inner_qs, "_native_has_expr_order", False))

    if local_sub_dbs and subquery_dbs is None:
        return None, None, "has_annotations_or_expressions"

    if inner_plan.subquery_depth() > sys.getrecursionlimit() // 16:
        raise RecursionError("Maximum recursion depth exceeded: too many subqueries.")

    if inner_plan.has_distinct_on():
        return None, None, "distinct_on_fields"
    if inner_plan.has_qualify():
        return None, None, "has_annotations_or_expressions"
    if (getattr(inner_qs, "_native_state_mask", 0) & 64) or (
        getattr(inner_qs, "_native_has_outer_ref", False)
        and inner_plan.window_feature_flags()[0]
    ):
        _SUBQUERY_WIN_TLS.seq = getattr(_SUBQUERY_WIN_TLS, "seq", 0) + 1

    if for_exists:
        if _needs_exists_ordering(inner_plan):
            inner_plan = _exists_ordering(
                inner_plan, inner_schema, inner_joins, order_explicit, inner_order_joins
            )
            if inner_plan is None:
                return None, None, "has_annotations_or_expressions"
            if (
                inner_plan.is_distinct()
                and inner_plan.is_sliced()
                and not getattr(inner_qs, "_native_has_outer_ref", False)
            ):
                inner_plan = _distinct_exists_subquery(inner_qs, inner_plan, inner_qs._native_annotations)
        if local_sub_dbs and subquery_dbs is not None:
            subquery_dbs.update(local_sub_dbs)
        return inner_plan, _SubqueryColumn("bool", False, models.BooleanField), None

    grouped = inner_plan.has_group_by()
    if not order_explicit and (
        (
            inner_schema.has_unsupported_default_ordering
            and (grouped or inner_plan.is_sliced() or not for_in or has_set_returning_default(inner_qs))
        )
        or (grouped and inner_plan.is_distinct() and inner_schema.default_ordering)
    ):
        return None, None, "has_annotations_or_expressions"

    if for_in:
        if not inner_plan.is_sliced() and not grouped:
            inner_plan = inner_plan.with_order_by([])
            inner_order_joins = {}
            order_explicit = True
        else:
            inner_plan, inner_joins = attach_default_ordering_joins(
                inner_plan, inner_schema, inner_joins, order_explicit, inner_order_joins
            )
        if not has_values:
            if in_target_column is not None:
                target_spec = inner_schema.fields_by_column.get(in_target_column)
                if target_spec is None:
                    return None, None, "has_annotations_or_expressions"
            else:
                target_spec = inner_schema.pk_spec
            target_ref = (target_spec.parent_join_key, target_spec.column)
            inner_plan = inner_plan.with_select_columns([target_ref])
            target_kind = _field_value_kind(target_spec)
            if target_kind == "other":
                return None, None, "has_annotations_or_expressions"
            if local_sub_dbs and subquery_dbs is not None:
                subquery_dbs.update(local_sub_dbs)
            column = _SubqueryColumn(
                target_kind, target_spec.nullable, _column_output_type(target_spec)
            )
            return inner_plan, column, None
        if len(inner_select_items) != 1:
            return None, None, "has_annotations_or_expressions"
        meta = _single_select_item_meta(inner_schema, inner_select_items[0], inner_joins)
        if meta is None:
            return None, None, "has_annotations_or_expressions"
        if local_sub_dbs and subquery_dbs is not None:
            subquery_dbs.update(local_sub_dbs)
        return inner_plan, meta, None

    # Scalar Subquery(qs)
    if not has_values or len(inner_select_items) != 1:
        return None, None, "has_annotations_or_expressions"
    inner_plan, inner_joins = attach_default_ordering_joins(
        inner_plan, inner_schema, inner_joins, order_explicit, inner_order_joins
    )
    meta = _single_select_item_meta(inner_schema, inner_select_items[0], inner_joins)
    if meta is None:
        return None, None, "has_annotations_or_expressions"
    if explicit_out is not None:
        out_kind = _output_field_value_kind(explicit_out)
        if out_kind is None:
            return None, None, "has_annotations_or_expressions"
        meta = _SubqueryColumn(out_kind, meta.nullable, type(explicit_out))
    if local_sub_dbs and subquery_dbs is not None:
        subquery_dbs.update(local_sub_dbs)
    return inner_plan, meta, None


_SQLITE_JSON_DATATYPE_STRINGS = frozenset({"null", "false", "true"})


def _is_standard_json_field(spec: FieldSpec) -> bool:
    if not spec.is_json:
        return False
    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field
    if getattr(target, "decoder", None) is not None:
        return False
    return spec.field.get_lookup("exact") is JSONExact


def _is_json_key_segment(spec: FieldSpec, seg: str) -> bool:
    return isinstance(spec.field.get_transform(seg), KeyTransformFactory)


def _make_json_extract_meta(
    spec: FieldSpec,
    col_ref: tuple[str | None, str],
    path: list[str],
    as_text: bool,
) -> ScalarExprMeta:
    jk, col = col_ref
    native = NativeExpr.json_extract(col, path, as_text, jk)
    if as_text:
        return ScalarExprMeta(
            native_expr=native,
            value_kind="str",
            is_col=False,
            nullable=True,
            coerce_kind=None,
            ungrouped_col_refs=(col_ref,),
            json_key=(spec, col_ref, tuple(path), True),
        )
    return ScalarExprMeta(
        native_expr=native,
        value_kind="json",
        is_col=False,
        nullable=True,
        coerce_kind="json_key",
        ungrouped_col_refs=(col_ref,),
        json_key=(spec, col_ref, tuple(path), False),
    )


def _resolve_json_col_and_prefix(
    schema: ModelNativeSchema,
    name: str,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    *,
    allow_multi_valued: bool,
    active_fr: dict[str, FilteredRelationMeta] | None,
    require_path: bool,
) -> tuple[FieldSpec | None, tuple[str | None, str] | None, list[str] | None, str | None]:
    if name in annotations:
        ann = annotations[name]
        if ann.is_agg or ann.scalar is None or ann.scalar.contains_window:
            return None, None, None, "has_annotations_or_expressions"
        if ann.scalar.json_key is not None:
            j_spec, j_col_ref, j_path, j_as_text = ann.scalar.json_key
            if j_as_text:
                return None, None, None, "has_annotations_or_expressions"
            if require_path and not j_path:
                return None, None, None, "has_annotations_or_expressions"
            return j_spec, j_col_ref, list(j_path), None
        if ann.scalar.is_col and ann.scalar.col_ref is not None and not require_path:
            c_jk, c_col = ann.scalar.col_ref
            if c_jk is None:
                c_spec = schema.fields_by_column.get(c_col)
                if c_spec is not None and _is_standard_json_field(c_spec):
                    return c_spec, ann.scalar.col_ref, [], None
        return None, None, None, "has_annotations_or_expressions"

    if "__" not in name:
        if require_path:
            return None, None, None, "has_joins_or_relations"
        spec = schema.fields_by_lookup_name.get(name)
        if spec is not None and _is_standard_json_field(spec):
            return spec, (spec.parent_join_key, spec.column), [], None
        return None, None, None, "has_annotations_or_expressions"

    parts = name.split("__")
    if parts[0] in annotations:
        ann = annotations[parts[0]]
        if (
            not ann.is_agg
            and ann.scalar is not None
            and not ann.scalar.contains_window
            and ann.scalar.json_key is not None
        ):
            j_spec, j_col_ref, j_path, j_as_text = ann.scalar.json_key
            if not j_as_text and _is_json_key_segment(j_spec, parts[1]):
                return j_spec, j_col_ref, list(j_path) + parts[1:], None

    eff_allow_mv = allow_multi_valued or bool(active_fr and parts[0] in active_fr)

    if not require_path:
        edges, target_schema, join_key, _, reason = resolve_join_path(
            schema,
            parts[:-1],
            allow_multi_valued=eff_allow_mv,
            for_select_related=False,
            filtered_relations=active_fr or {},
        )
        if reason is None and edges is not None and target_schema is not None and join_key is not None:
            target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
            if target_spec is not None and _is_standard_json_field(target_spec):
                _record_edges(required_joins, edges)
                return (
                    target_spec,
                    (resolve_mti_join_key(join_key, target_spec.parent_join_key), target_spec.column),
                    [],
                    None,
                )

    base_spec = schema.fields_by_lookup_name.get(parts[0])
    if (
        base_spec is not None
        and not base_spec.is_foreign_key
        and _is_standard_json_field(base_spec)
        and _is_json_key_segment(base_spec, parts[1])
    ):
        return base_spec, (base_spec.parent_join_key, base_spec.column), parts[1:], None

    for split_idx in range(len(parts) - 2, 0, -1):
        j_edges, j_schema, j_key, _, j_reason = resolve_join_path(
            schema,
            parts[:split_idx],
            allow_multi_valued=eff_allow_mv,
            for_select_related=False,
            filtered_relations=active_fr or {},
        )
        if j_reason is not None or j_edges is None or j_schema is None or j_key is None:
            continue
        j_spec = j_schema.fields_by_lookup_name.get(parts[split_idx])
        if (
            j_spec is None
            or j_spec.is_foreign_key
            or not _is_standard_json_field(j_spec)
            or not _is_json_key_segment(j_spec, parts[split_idx + 1])
        ):
            continue
        _record_edges(required_joins, j_edges)
        return (
            j_spec,
            (resolve_mti_join_key(j_key, j_spec.parent_join_key), j_spec.column),
            parts[split_idx + 1 :],
            None,
        )

    return None, None, None, "has_joins_or_relations"


def _build_key_transform_scalar_expr(
    schema: ModelNativeSchema,
    expr: KeyTransform,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    *,
    allow_multi_valued: bool,
    active_fr: dict[str, FilteredRelationMeta] | None,
) -> tuple[ScalarExprMeta | None, str | None]:
    outer_type = type(expr)
    if outer_type not in (KeyTransform, KeyTextTransform):
        return None, "has_annotations_or_expressions"
    if getattr(expr, "extra", None):
        return None, "has_annotations_or_expressions"
    as_text = outer_type is KeyTextTransform
    explicit_out = _get_explicit_output_field(expr)
    if explicit_out is not None:
        explicit_kind = _output_field_value_kind(explicit_out)
        expected_kt_kind = "str" if as_text else "json"
        if explicit_kind != expected_kt_kind:
            return None, "has_annotations_or_expressions"

    keys: list[str] = [expr.key_name]
    cur: Any = expr.lhs
    while isinstance(cur, KeyTransform):
        if type(cur) not in (KeyTransform, KeyTextTransform) or getattr(cur, "extra", None):
            return None, "has_annotations_or_expressions"
        keys.insert(0, cur.key_name)
        cur = cur.lhs

    if type(cur) is not F or not isinstance(cur.name, str) or not cur.name:
        return None, "has_annotations_or_expressions"

    spec, col_ref, prefix_path, reason = _resolve_json_col_and_prefix(
        schema,
        cur.name,
        annotations,
        required_joins,
        allow_multi_valued=allow_multi_valued,
        active_fr=active_fr,
        require_path=False,
    )
    if reason is not None or spec is None or col_ref is None or prefix_path is None:
        return None, reason or "has_annotations_or_expressions"

    full_path = prefix_path + keys
    return _make_json_extract_meta(spec, col_ref, full_path, as_text), None


def _json_in_items(value: Iterable[Any]) -> Iterable[Any]:
    items, _ = _materialize_in_value(value)
    try:
        return dict.fromkeys(items)
    except TypeError:
        return items


def _json_text_values(column, path, values, join_key):
    try:
        from sqlite3 import sqlite_version_info
    except ImportError:
        sqlite_version_info = ()
    return NativeFilter.json_text_values(
        column, list(path), values, sqlite_version_info >= (3, 42), join_key
    )


def _build_json_key_annotation_filter(
    spec: FieldSpec,
    col_ref: tuple[str | None, str],
    base_path: tuple[str, ...],
    lookup_name: str,
    value: Any,
) -> tuple[NativeFilter | None, str | None]:
    j_jk, j_col = col_ref
    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field
    path_list = list(base_path)

    if lookup_name == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.json_isnull(j_col, path_list, value, j_jk, guard_col_null=False), None

    if lookup_name in TEXT_LOOKUPS and lookup_name != "contains":
        text_lhs = NativeExpr.json_extract(j_col, path_list, True, j_jk)
        if type(value) is str:
            val_str = value
        elif isinstance(value, (str, uuid.UUID)) or type(value) is int:
            if lookup_name == "iexact":
                return _build_typed_iexact(text_lhs, value, guard_lhs_null=False), None
            val_str = str(value)
        else:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_text_lookup(text_lhs, lookup_name, val_str, guard_lhs_null=False),
            None,
        )

    if lookup_name == "has_key":
        if path_list and KeyTransform.get_class_lookups().get("has_key") is not None:
            return None, "has_unsupported_lookup"
        if spec.field.get_lookup("has_key") is not HasKey or not isinstance(value, str):
            return None, "has_unsupported_lookup"
        key_str = value if type(value) is str else str.__str__(value)
        return (
            NativeFilter.json_has_key(j_col, path_list, key_str, j_jk, guard_col_null=False),
            None,
        )

    if lookup_name in ("has_keys", "has_any_keys"):
        if path_list and KeyTransform.get_class_lookups().get(lookup_name) is not None:
            return None, "has_unsupported_lookup"
        expected_cls = HasKeys if lookup_name == "has_keys" else HasAnyKeys
        if spec.field.get_lookup(lookup_name) is not expected_cls:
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
        ctor = NativeFilter.json_has_keys if lookup_name == "has_keys" else NativeFilter.json_has_any_keys
        return ctor(j_col, path_list, prepped_keys, j_jk, guard_col_null=False), None

    if getattr(target, "encoder", None) is not None:
        return None, "has_unsupported_lookup"

    if lookup_name in ("gt", "gte", "lt", "lte"):
        t = type(value)
        if t is int and I64_MIN <= value <= I64_MAX:
            sqlite_val: Any = value
        elif t is float and math.isfinite(value):
            sqlite_val = value
        elif t is str:
            sqlite_val = value
        else:
            return None, "has_unsupported_lookup"
        pg_val = DeferredDbPrep(target, value, lookup_name)
        return (
            NativeFilter.json_cmp(
                j_col, path_list, lookup_name, sqlite_val, pg_val, j_jk, guard_col_null=False
            ),
            None,
        )

    if lookup_name == "in":
        if not is_supported_in_iterable(value):
            return None, "has_unsupported_lookup"
        sqlite_items: list[tuple[str, bool]] = []
        pg_vals: list[Any] = []
        for item in _json_in_items(value):
            if item is None:
                continue
            if not _is_valid_json_value(item):
                return None, "has_unsupported_lookup"
            jstr = json.dumps(item)
            sqlite_items.append((jstr, jstr in _SQLITE_JSON_DATATYPE_STRINGS))
            pg_vals.append(DeferredDbPrep(target, item, "in"))
        return (
            NativeFilter.json_in_list(
                j_col, path_list, sqlite_items, pg_vals, j_jk, guard_col_null=False
            ),
            None,
        )

    if lookup_name == "exact":
        if not _is_valid_json_value(value):
            return None, "has_unsupported_lookup"
        jstr = json.dumps(value)
        is_dt = jstr in _SQLITE_JSON_DATATYPE_STRINGS
        pg_val = DeferredDbPrep(target, value, "exact")
        return (
            NativeFilter.json_exact(
                j_col, path_list, jstr, is_dt, pg_val, j_jk, guard_col_null=False
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def _is_scalar_subclass(value: Any) -> bool:
    cls = type(value)
    return cls not in (str, int, float, bool, Decimal) and issubclass(cls, (str, int, float, Decimal))


def has_typed_literal(expr: Any, *, include_strings: bool = False) -> bool:
    if type(expr) is F:
        return False
    if type(expr) in _SUPPORTED_AGG_TYPE_SET and expr.filter is None and expr.order_by is None:
        sources = expr.source_expressions
        if len(sources) == 1 and type(sources[0]) in (F, Star):
            return False
    pending = [expr]
    while pending:
        node = pending.pop()
        if type(node) is not Value:
            if isinstance(node, Q):
                pending.extend(c[1] if isinstance(c, tuple) else c for c in node.children)
            elif isinstance(node, BaseExpression) and not isinstance(node, Subquery):
                pending.extend(node.get_source_expressions())
            continue
        value = node.value
        if not _is_scalar_subclass(value) and not (include_strings and type(value) is str):
            continue
        field = _get_explicit_output_field(node)
        kind = _output_field_value_kind(field) if field is not None else None
        if isinstance(value, str) and kind in (None, "str"):
            continue
        if isinstance(value, int) and kind in (None, "int") and type(value).__int__ is int.__int__:
            continue
        if isinstance(value, Decimal) and kind in (None, "decimal"):
            continue
        if field is None or kind in ("int", "float", "str", "bool", "decimal", "date", "datetime", "time", "uuid"):
            return True
    return False


def _local_column_expression(
    schema: ModelNativeSchema, spec: FieldSpec, allow_other_col: bool
) -> tuple[ScalarExprMeta | None, str | None]:
    kind = _field_value_kind(spec)
    if kind == "other" and not allow_other_col:
        return None, "has_annotations_or_expressions"
    ref = (spec.parent_join_key, spec.column)
    output_type = _column_output_type(spec)
    cache = schema.__dict__.get("_local_column_expressions")
    if cache is None:
        cache = schema.__dict__["_local_column_expressions"] = {}
    meta = cache.get(ref)
    if meta is None or meta.column_spec is not spec or meta.output_type is not output_type:
        meta = ScalarExprMeta(
            native_expr=NativeExpr.col(spec.column, spec.parent_join_key),
            value_kind=kind,
            is_col=True,
            nullable=spec.nullable,
            col_ref=ref,
            ungrouped_col_refs=(ref,),
            col_target_nullable=spec.nullable,
            output_type=output_type,
            column_spec=spec,
        )
        cache[ref] = meta
    return meta, None


def build_native_scalar_expr(
    schema: ModelNativeSchema,
    expr: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    allow_other_col: bool = False,
    allow_multi_valued: bool = False,
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
    allow_aggregates: bool | Literal["annotation", "terminal"] = False,
    filter_annotations: dict[str, AnnotationMeta] | None = None,
    allow_mixed_concat: bool = False,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
    allow_composite_pk_rel: bool = False,
    allow_empty_subquery: bool = False,
) -> tuple[ScalarExprMeta | None, str | None]:
    if filtered_relations or (
        filtered_relations is not None and getattr(_FR_TLS, "current", None) is not None
    ):
        prev_fr = getattr(_FR_TLS, "current", None)
        _FR_TLS.current = filtered_relations or None
        try:
            return build_native_scalar_expr(
                schema,
                expr,
                annotations,
                required_joins,
                allow_other_col=allow_other_col,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                filter_annotations=filter_annotations,
                allow_mixed_concat=allow_mixed_concat,
                allow_composite_pk_rel=allow_composite_pk_rel,
                allow_empty_subquery=allow_empty_subquery,
            )
        finally:
            _FR_TLS.current = prev_fr

    active_fr = getattr(_FR_TLS, "current", None)
    expr_type = type(expr)

    if expr_type in SUPPORTED_AGG_TYPES:
        if not allow_aggregates:
            return None, "has_annotations_or_expressions"
        agg_meta, reason = build_native_agg(
            schema,
            "_agg",
            expr,
            annotations,
            required_joins,
            allow_multi_valued=True,
            outer_ctx=outer_ctx,
            filter_annotations=filter_annotations,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or agg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if (
            allow_aggregates == "annotation" and expr.filter is not None
            and agg_meta.native_agg.may_raise_empty_result()
        ):
            return None, "has_annotations_or_expressions"
        return _agg_meta_to_scalar_meta(agg_meta), None

    if expr_type in (KeyTransform, KeyTextTransform):
        return _build_key_transform_scalar_expr(
            schema,
            expr,
            annotations,
            required_joins,
            allow_multi_valued=allow_multi_valued,
            active_fr=active_fr,
        )

    if expr_type is Q:
        if not expr.children:
            return None, "has_annotations_or_expressions"
        return build_expr_wrapper_q(
            sys.modules[__name__],
            schema,
            expr,
            annotations,
            required_joins,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )

    if expr_type is Col:
        if (
            getattr(expr, "alias", None) == schema.table
            and hasattr(expr, "target")
            and getattr(expr.target, "column", None) in schema.local_fields_by_column
            and not _has_explicit_output_field(expr)
        ):
            spec = schema.local_fields_by_column[expr.target.column]
            return _local_column_expression(schema, spec, allow_other_col)
        return None, "has_annotations_or_expressions"

    if expr_type is OuterRef:
        unwrapped = _unwrap_outer_ref(expr)
        if unwrapped is None:
            return None, "has_annotations_or_expressions"
        depth, ref_name = unwrapped
        target_ctx = outer_ctx
        for _ in range(depth - 1):
            if target_ctx is None:
                break
            target_ctx = target_ctx.parent
        if target_ctx is None:
            return None, "has_outer_ref"
        if ref_name in target_ctx.annotations:
            ann = target_ctx.annotations[ref_name]
            if ann.is_agg or ann.scalar is None or ann.scalar.contains_window:
                return None, "has_annotations_or_expressions"
            if ann.scalar.col_ref is not None:
                outer_jk, outer_col = ann.scalar.col_ref
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.outer_col(outer_col, outer_jk, depth),
                        value_kind=ann.scalar.value_kind,
                        is_col=True,
                        nullable=ann.scalar.nullable,
                        coerce_kind=ann.scalar.coerce_kind,
                    ),
                    None,
                )
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.outer_expr(ann.scalar.native_expr, depth),
                    value_kind=ann.scalar.value_kind,
                    is_col=False,
                    nullable=ann.scalar.nullable,
                    coerce_kind=ann.scalar.coerce_kind,
                ),
                None,
            )
        if "__" in ref_name:
            parts = ref_name.split("__")
            outer_fr = target_ctx.filtered_relations or {}
            edges, target_schema, join_key, _, reason = resolve_join_path(
                target_ctx.schema,
                parts[:-1],
                allow_multi_valued=bool(parts[0] in outer_fr),
                for_select_related=False,
                filtered_relations=outer_fr,
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
            ):
                target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
                if target_spec is not None:
                    edges, join_key, target_spec = _trim_projected_column(
                        target_ctx.schema, edges, join_key, target_spec
                    )
                    kind = _field_value_kind(target_spec)
                    if kind == "other" and not allow_other_col:
                        return None, "has_annotations_or_expressions"
                    _record_edges(target_ctx.required_joins, edges)
                    eff_nullable = any(e.nullable for e in edges) or target_spec.nullable
                    eff_jk = resolve_mti_join_key(join_key, target_spec.parent_join_key)
                    return (
                        ScalarExprMeta(
                            native_expr=NativeExpr.outer_col(target_spec.column, eff_jk, depth),
                            value_kind=kind,
                            is_col=True,
                            nullable=eff_nullable,
                        ),
                        None,
                    )
            base_spec = target_ctx.schema.fields_by_lookup_name.get(parts[0])
            if base_spec is not None and not base_spec.is_foreign_key:
                base_kind = _field_value_kind(base_spec)
                applied = apply_transform_chain_to_expr(
                    NativeExpr.outer_col(base_spec.column, base_spec.parent_join_key, depth),
                    base_kind,
                    base_spec.field,
                    parts[1:],
                )
                if applied is not None:
                    return _transform_meta(applied, base_spec.nullable), None
            return None, reason or "has_joins_or_relations"
        spec = target_ctx.schema.fields_by_lookup_name.get(ref_name)
        if spec is not None:
            kind = _field_value_kind(spec)
            if kind == "other" and not allow_other_col:
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.outer_col(spec.column, spec.parent_join_key, depth),
                    value_kind=kind,
                    is_col=True,
                    nullable=spec.nullable,
                ),
                None,
            )
        return None, "has_joins_or_relations"

    if expr_type is F:
        name = expr.name
        if not isinstance(name, str) or not name:
            return None, "has_annotations_or_expressions"
        if name in annotations:
            ann = annotations[name]
            if ann.is_agg:
                if not allow_aggregates:
                    return None, "has_annotations_or_expressions"
                if ann.agg is not None:
                    if allow_aggregates == "annotation" and ann.agg.native_agg.may_raise_empty_result():
                        return None, "has_annotations_or_expressions"
                    return _agg_meta_to_scalar_meta(ann.agg), None
                if ann.scalar is not None:
                    return ann.scalar, None
                return None, "has_annotations_or_expressions"
            if ann.scalar is None or ann.scalar.is_empty_subquery:
                return None, "has_annotations_or_expressions"
            if ann.scalar.value_kind == "other" and not allow_other_col:
                return None, "has_annotations_or_expressions"
            return ann.scalar, None

        if "__" in name:
            parts = name.split("__")
            eff_allow_mv = allow_multi_valued or bool(active_fr and parts[0] in active_fr)
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=eff_allow_mv,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
            ):
                target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
                if target_spec is not None:
                    original_key = _lookup_join_key(join_key, target_spec)
                    edges, join_key, target_spec = _trim_projected_column(
                        schema, edges, join_key, target_spec
                    )
                    kind = _field_value_kind(target_spec)
                    if kind == "other" and not allow_other_col:
                        return None, "has_annotations_or_expressions"
                    _record_edges(required_joins, edges)
                    eff_nullable = any(e.nullable for e in edges) or target_spec.nullable
                    last_edge = edges[-1] if edges else None
                    parent_schema = schema if len(edges) < 2 else edges[-2].target_schema
                    is_trimmed_fk = (
                        last_edge is not None
                        and target_spec.parent_join_key is None
                        and not last_edge.is_mti_parent
                        and not isinstance(last_edge, FilteredJoinEdge)
                        and last_edge.cache_name in parent_schema.forward_fks_by_name
                        and target_spec.column == last_edge.right_col
                    )
                    col_target_nullable = (
                        last_edge.nullable if is_trimmed_fk else target_spec.nullable
                    )
                    eff_jk = resolve_mti_join_key(join_key, target_spec.parent_join_key)
                    return (
                        ScalarExprMeta(
                            native_expr=NativeExpr.col(target_spec.column, eff_jk),
                            value_kind=kind,
                            is_col=True,
                            nullable=eff_nullable,
                            col_ref=(eff_jk, target_spec.column),
                            output_type=_column_output_type(target_spec),
                            column_spec=target_spec,
                            ungrouped_col_refs=((eff_jk, target_spec.column),),
                            col_target_nullable=col_target_nullable,
                            trimmed_join=original_key if original_key != join_key else None,
                        ),
                        None,
                    )
            # Check if the full path terminates at a reverse relation (e.g. Count("author__books"))
            edges_full, target_schema_full, join_key_full, _, reason_full = resolve_join_path(
                schema,
                parts,
                allow_multi_valued=eff_allow_mv,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason_full is None
                and edges_full is not None
                and target_schema_full is not None
                and join_key_full is not None
                and allow_other_col
                and (not target_schema_full.is_composite_pk or allow_composite_pk_rel)
            ):
                trimmed_edges, eff_jk, value_spec = _relation_value_column(
                    edges_full, target_schema_full, join_key_full
                )
                eff_col = value_spec.column
                kind = _field_value_kind(value_spec)
                _record_edges(required_joins, trimmed_edges)
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.col(eff_col, eff_jk),
                        value_kind=kind,
                        is_col=True,
                        nullable=True,
                        col_ref=(eff_jk, eff_col),
                        ungrouped_col_refs=((eff_jk, eff_col),),
                    ),
                    None,
                )
            if parts[0] in annotations:
                t_ann = annotations[parts[0]]
                if (
                    not t_ann.is_agg
                    and t_ann.scalar is not None
                    and not t_ann.scalar.contains_window
                ):
                    t_field = _synth_field_for_kind(t_ann.scalar.value_kind)
                    if t_field is not None:
                        applied = apply_transform_chain_to_expr(
                            t_ann.scalar.native_expr,
                            t_ann.scalar.value_kind,
                            t_field,
                            parts[1:],
                        )
                        if applied is not None:
                            return _transform_meta(
                                applied, t_ann.scalar.nullable, t_ann.scalar.ungrouped_col_refs
                            ), None
            base_spec = schema.fields_by_lookup_name.get(parts[0])
            if base_spec is not None and not base_spec.is_foreign_key:
                base_kind = _field_value_kind(base_spec)
                applied = apply_transform_chain_to_expr(
                    NativeExpr.col(base_spec.column, base_spec.parent_join_key),
                    base_kind,
                    base_spec.field,
                    parts[1:],
                )
                if applied is not None:
                    return _transform_meta(
                        applied, base_spec.nullable, ((base_spec.parent_join_key, base_spec.column),)
                    ), None
            for split_idx in range(len(parts) - 2, 0, -1):
                j_edges, j_schema, j_key, _, j_reason = resolve_join_path(
                    schema,
                    parts[:split_idx],
                    allow_multi_valued=eff_allow_mv,
                    for_select_related=False,
                    filtered_relations=active_fr or {},
                )
                if j_reason is not None or j_edges is None or j_schema is None or j_key is None:
                    continue
                j_spec = j_schema.fields_by_lookup_name.get(parts[split_idx])
                if j_spec is None or j_spec.is_foreign_key:
                    continue
                j_kind = _field_value_kind(j_spec)
                eff_j_jk = resolve_mti_join_key(j_key, j_spec.parent_join_key)
                applied = apply_transform_chain_to_expr(
                    NativeExpr.col(j_spec.column, eff_j_jk),
                    j_kind,
                    j_spec.field,
                    parts[split_idx + 1 :],
                )
                if applied is not None:
                    _record_edges(required_joins, j_edges)
                    eff_nullable = any(e.nullable for e in j_edges) or j_spec.nullable
                    return _transform_meta(
                        applied, eff_nullable, ((eff_j_jk, j_spec.column),)
                    ), None
            j_spec_f, j_col_ref_f, j_path_f, j_reason_f = _resolve_json_col_and_prefix(
                schema,
                name,
                annotations,
                required_joins,
                allow_multi_valued=allow_multi_valued,
                active_fr=active_fr,
                require_path=True,
            )
            if j_reason_f is None and j_spec_f is not None and j_col_ref_f is not None and j_path_f:
                return _make_json_extract_meta(j_spec_f, j_col_ref_f, j_path_f, False), None
            return None, reason or "has_joins_or_relations"

        spec = schema.fields_by_lookup_name.get(name)
        if spec is not None:
            return _local_column_expression(schema, spec, allow_other_col)

        # Single-segment reverse relation or FilteredRelation in Count("books") / F("filtered_alias")
        if allow_other_col or (active_fr and name in active_fr):
            eff_allow_mv_single = allow_multi_valued or bool(active_fr and name in active_fr)
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                [name],
                allow_multi_valued=eff_allow_mv_single,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
                and (not target_schema.is_composite_pk or allow_composite_pk_rel)
            ):
                trimmed_edges, eff_jk, value_spec = _relation_value_column(
                    edges, target_schema, join_key
                )
                eff_col = value_spec.column
                kind = _field_value_kind(value_spec)
                _record_edges(required_joins, trimmed_edges)
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.col(eff_col, eff_jk),
                        value_kind=kind,
                        is_col=True,
                        nullable=True,
                        col_ref=(eff_jk, eff_col),
                        ungrouped_col_refs=((eff_jk, eff_col),),
                    ),
                    None,
                )
        return None, "has_joins_or_relations"

    if is_json_null(expr):
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.pg_type_cast(NativeExpr.lit("null"), "jsonb"),
                value_kind="json",
                is_col=False,
                nullable=True,
                coerce_kind="json",
                is_literal=True,
            ),
            None,
        )

    if expr_type is Value:
        explicit_out = _get_explicit_output_field(expr)
        explicit_kind: str | None = None
        if explicit_out is not None:
            explicit_kind = _output_field_value_kind(explicit_out)
            if explicit_kind is None:
                return None, "has_annotations_or_expressions"
        literal_type = type(explicit_out) if explicit_out is not None else None
        val = expr.value
        if val is None:
            if explicit_kind is not None:
                null_expr = NativeExpr.lit(None)
                if explicit_kind == "decimal":
                    null_expr = NativeExpr.cast_numeric(null_expr)
                elif explicit_kind == "date":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "date")
                elif explicit_kind == "datetime":
                    null_expr = NativeExpr.pg_type_cast(
                        null_expr, "timestamptz" if settings.USE_TZ else "timestamp"
                    )
                elif explicit_kind == "time":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "time")
                elif explicit_kind == "duration":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "interval")
                elif explicit_kind == "uuid":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "uuid")
                elif explicit_kind == "int":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "integer")
                elif explicit_kind == "float":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "double precision")
                elif explicit_kind == "bool":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "boolean")
                elif explicit_kind == "str":
                    null_expr = NativeExpr.pg_type_cast(null_expr, "text")
                return (
                    ScalarExprMeta(
                        native_expr=null_expr,
                        value_kind=explicit_kind,
                        output_type=literal_type,
                        is_col=False,
                        nullable=True,
                        coerce_kind=explicit_kind,
                        is_literal=True,
                    ),
                    None,
                )
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(None),
                    value_kind="null",
                    is_col=False,
                    nullable=True,
                    is_literal=True,
                ),
                None,
            )
        if type(val) is bool:
            if explicit_kind is None or explicit_kind == "bool":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.pg_type_cast(NativeExpr.lit(val), "boolean"),
                        value_kind="bool",
                        output_type=literal_type or models.BooleanField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="bool",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "int":
                return (
                    ScalarExprMeta(
                        native_expr=_pg_int_lit(int(val), explicit_out),
                        value_kind="int",
                        output_type=literal_type or models.IntegerField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="int",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "str":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.lit(str(val)),
                        value_kind="str",
                        output_type=literal_type or models.CharField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="str",
                        is_literal=True,
                    ),
                    None,
                )
            return None, "has_annotations_or_expressions"
        if _is_scalar_subclass(val):
            if isinstance(val, str) and explicit_kind in (None, "str"):
                val = str.__str__(val)
            elif isinstance(val, Decimal) and explicit_kind in (None, "decimal"):
                val = Decimal(val)
            elif isinstance(val, int) and explicit_kind in (None, "int") and type(val).__int__ is int.__int__:
                val = int(val)
            elif explicit_kind in (None, "int", "float", "str", "decimal"):
                from stochelo.upserts import _is_nested_fallback

                if _is_nested_fallback():
                    return None, "has_annotations_or_expressions"
                field = explicit_out or expr.output_field
                kind = _output_field_value_kind(field)
                if kind is None:
                    return None, "has_annotations_or_expressions"
                literal = NativeExpr.lit(DeferredDbPrep(field, val, "lit"))
                if kind == "decimal":
                    literal = NativeExpr.cast_numeric(literal)
                return (
                    ScalarExprMeta(
                        native_expr=literal,
                        value_kind=kind,
                        output_type=type(field),
                        is_col=False,
                        nullable=False,
                        coerce_kind=kind,
                        is_literal=True,
                    ),
                    None,
                )
        if (type(val) is int or (isinstance(val, int) and not isinstance(val, bool))) and (
            I64_MIN <= int(val) <= I64_MAX or explicit_kind in (None, "int")
        ):
            iv = int(val)
            if explicit_kind == "decimal":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.cast_numeric(
                            NativeExpr.lit(
                                DeferredDbPrep(
                                    explicit_out or _SYNTH_DECIMAL_FIELD, Decimal(iv), "lit"
                                )
                            )
                        ),
                        value_kind="decimal",
                        output_type=literal_type or models.DecimalField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="decimal",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "float":
                return (
                    ScalarExprMeta(
                        native_expr=_pg_float_lit(float(iv)),
                        value_kind="float",
                        output_type=literal_type or models.FloatField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="float",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "str":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.lit(str(iv)),
                        value_kind="str",
                        output_type=literal_type or models.CharField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="str",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "bool" and iv in (0, 1):
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.pg_type_cast(NativeExpr.lit(bool(iv)), "boolean"),
                        value_kind="bool",
                        output_type=literal_type or models.BooleanField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="bool",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind is not None and explicit_kind != "int":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=_pg_int_lit(iv, explicit_out),
                    value_kind="int",
                    output_type=literal_type or models.IntegerField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="int",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is float and math.isfinite(val):
            if explicit_kind == "decimal":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.cast_numeric(
                            NativeExpr.lit(
                                DeferredDbPrep(explicit_out or _SYNTH_DECIMAL_FIELD, val, "lit")
                            )
                        ),
                        value_kind="decimal",
                        output_type=literal_type or models.DecimalField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="decimal",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "str":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.lit(str(val)),
                        value_kind="str",
                        output_type=literal_type or models.CharField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="str",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind is not None and explicit_kind != "float":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=_pg_float_lit(val),
                    value_kind="float",
                    output_type=literal_type or models.FloatField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="float",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is str or (isinstance(val, str) and not isinstance(val, (BaseExpression, Combinable))):
            sv = val if type(val) is str else str(val)
            if explicit_kind is None or explicit_kind == "str":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.lit(sv),
                        value_kind="str",
                        output_type=literal_type or models.CharField,
                        is_col=False,
                        nullable=False,
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "int":
                try:
                    iv_s = int(sv)
                except ValueError:
                    return None, "has_annotations_or_expressions"
                return (
                    ScalarExprMeta(
                        native_expr=_pg_int_lit(iv_s, explicit_out),
                        value_kind="int",
                        output_type=literal_type or models.IntegerField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="int",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "float":
                try:
                    fv_s = float(sv)
                except ValueError:
                    return None, "has_annotations_or_expressions"
                if not math.isfinite(fv_s):
                    return None, "has_annotations_or_expressions"
                return (
                    ScalarExprMeta(
                        native_expr=_pg_float_lit(fv_s),
                        value_kind="float",
                        output_type=literal_type or models.FloatField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="float",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "decimal":
                try:
                    dv_s = Decimal(sv)
                except Exception:
                    return None, "has_annotations_or_expressions"
                if not dv_s.is_finite():
                    return None, "has_annotations_or_expressions"
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.cast_numeric(
                            NativeExpr.lit(
                                DeferredDbPrep(explicit_out or _SYNTH_DECIMAL_FIELD, dv_s, "lit")
                            )
                        ),
                        value_kind="decimal",
                        output_type=literal_type or models.DecimalField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="decimal",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "uuid":
                try:
                    uv_s = uuid.UUID(sv)
                except (ValueError, AttributeError):
                    return None, "has_annotations_or_expressions"
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.pg_type_cast(
                            NativeExpr.lit(
                                DeferredDbPrep(explicit_out or _SYNTH_UUID_FIELD, uv_s, "lit")
                            ),
                            "uuid",
                        ),
                        value_kind="uuid",
                        output_type=literal_type or models.UUIDField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="uuid",
                        is_literal=True,
                    ),
                    None,
                )
            return None, "has_annotations_or_expressions"
        if isinstance(val, Decimal) and val.is_finite():
            if explicit_kind == "float":
                fv_d = float(val)
                if not math.isfinite(fv_d):
                    return None, "has_annotations_or_expressions"
                return (
                    ScalarExprMeta(
                        native_expr=_pg_float_lit(fv_d),
                        value_kind="float",
                        output_type=literal_type or models.FloatField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="float",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind == "str":
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.lit(str(val)),
                        value_kind="str",
                        output_type=literal_type or models.CharField,
                        is_col=False,
                        nullable=False,
                        coerce_kind="str",
                        is_literal=True,
                    ),
                    None,
                )
            if explicit_kind is not None and explicit_kind != "decimal":
                return None, "has_annotations_or_expressions"
            literal = NativeExpr.lit(DeferredDbPrep(explicit_out or _SYNTH_DECIMAL_FIELD, val, "lit"))
            return (
                ScalarExprMeta(
                    native_expr=(
                        NativeExpr.func("sqlite_cast_real", literal)
                        if _DJANGO_61
                        else NativeExpr.cast_numeric(literal)
                    ),
                    value_kind="decimal",
                    output_type=literal_type or models.DecimalField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="decimal",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is datetime.date:
            if explicit_kind is not None and explicit_kind != "date":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.pg_type_cast(
                        NativeExpr.lit(
                            DeferredDbPrep(explicit_out or _SYNTH_DATE_FIELD, val, "lit")
                        ),
                        "date",
                    ),
                    value_kind="date",
                    output_type=literal_type or models.DateField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="date",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is datetime.datetime and not (settings.USE_TZ and timezone.is_naive(val)):
            if explicit_kind is not None and explicit_kind != "datetime":
                return None, "has_annotations_or_expressions"
            dt_pg_type = "timestamptz" if settings.USE_TZ else "timestamp"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.pg_type_cast(
                        NativeExpr.lit(
                            DeferredDbPrep(explicit_out or _SYNTH_DATETIME_FIELD, val, "lit")
                        ),
                        dt_pg_type,
                    ),
                    value_kind="datetime",
                    output_type=literal_type or models.DateTimeField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="datetime",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is datetime.time and val.tzinfo is None:
            if explicit_kind is not None and explicit_kind != "time":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.pg_type_cast(
                        NativeExpr.lit(
                            DeferredDbPrep(explicit_out or _SYNTH_TIME_FIELD, val, "lit")
                        ),
                        "time",
                    ),
                    value_kind="time",
                    output_type=literal_type or models.TimeField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="time",
                    is_literal=True,
                ),
                None,
            )
        if isinstance(val, uuid.UUID):
            if explicit_kind is not None and explicit_kind != "uuid":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.pg_type_cast(
                        NativeExpr.lit(
                            DeferredDbPrep(explicit_out or _SYNTH_UUID_FIELD, val, "lit")
                        ),
                        "uuid",
                    ),
                    value_kind="uuid",
                    output_type=literal_type or models.UUIDField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="uuid",
                    is_literal=True,
                ),
                None,
            )
        if type(val) is datetime.timedelta:
            if explicit_kind is not None and explicit_kind != "duration":
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.pg_type_cast(
                        NativeExpr.lit(
                            DeferredDbPrep(explicit_out or _SYNTH_DURATION_FIELD, val, "lit")
                        ),
                        "interval",
                    ),
                    value_kind="duration",
                    output_type=literal_type or models.DurationField,
                    is_col=False,
                    nullable=False,
                    coerce_kind="duration",
                    is_literal=True,
                ),
                None,
            )
        return None, "has_annotations_or_expressions"

    if expr_type is Sliced:
        if _has_explicit_output_field(expr):
            return None, "has_annotations_or_expressions"
        start = getattr(expr, "start", None)
        length = getattr(expr, "length", None)
        if type(start) is not int or start < 1:
            return None, "has_annotations_or_expressions"
        if length is not None and (type(length) is not int or length < 0):
            return None, "has_annotations_or_expressions"
        inner_meta, reason = build_native_scalar_expr(
            schema,
            expr.obj,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or inner_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if inner_meta.value_kind != "str":
            return None, "has_annotations_or_expressions"
        if inner_meta.is_col and inner_meta.col_ref is not None:
            c_jk, c_col = inner_meta.col_ref
            c_schema = (
                schema
                if c_jk is None
                else (required_joins[c_jk].target_schema if c_jk in required_joins else None)
            )
            c_spec = c_schema.fields_by_column.get(c_col) if c_schema is not None else None
            if c_spec is None:
                return None, "has_annotations_or_expressions"
            target_f = c_spec.field.target_field if c_spec.is_foreign_key else c_spec.field
            if type(target_f).slice_expression not in (
                models.CharField.slice_expression,
                models.TextField.slice_expression,
            ):
                return None, "has_annotations_or_expressions"
        hw, he, hb = _merge_win_flags(inner_meta)
        if hw and inner_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        pos_expr = _pg_int_lit(start)
        len_expr = _pg_int_lit(length) if length is not None else None
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.substr(inner_meta.native_expr, pos_expr, len_expr),
                output_type=models.CharField,
                value_kind="str",
                is_col=False,
                nullable=inner_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=inner_meta.contains_agg,
                ungrouped_col_refs=inner_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is CombinedExpression:
        explicit_out = _get_explicit_output_field(expr)
        explicit_kind: str | None = None
        if explicit_out is not None:
            explicit_kind = _output_field_value_kind(explicit_out)
            if explicit_kind is None:
                return None, "has_annotations_or_expressions"
        op = expr.connector
        if op not in ARITH_OPS:
            return None, "has_annotations_or_expressions"
        left_meta, reason = build_native_scalar_expr(
            schema,
            expr.lhs,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or left_meta is None:
            return None, reason or "has_annotations_or_expressions"
        right_meta, reason = build_native_scalar_expr(
            schema,
            expr.rhs,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or right_meta is None:
            return None, reason or "has_annotations_or_expressions"
        has_agg = left_meta.contains_agg or right_meta.contains_agg
        hw, he, hb = _merge_win_flags(left_meta, right_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        lk = left_meta.value_kind
        rk = right_meta.value_kind
        needs_out = left_meta.needs_output_field or right_meta.needs_output_field
        if op in BITWISE_OPS and (lk != "int" or rk != "int"):
            return None, "has_annotations_or_expressions"
        if op == "^" and lk != rk:
            return None, "has_annotations_or_expressions"
        if op in ("+", "-") and lk == "duration" and rk == "duration":
            res_kind = "duration"
            out_coerce: str | None = "duration"
            comb_expr = NativeExpr.bin_op(op, left_meta.native_expr, right_meta.native_expr)
        elif (
            op == "+"
            and (
                (lk in ("date", "datetime") and rk == "duration")
                or (lk == "duration" and rk in ("date", "datetime"))
            )
        ) or (op == "-" and lk in ("date", "datetime") and rk == "duration"):
            res_kind = "datetime"
            out_coerce = "datetime"
            comb_expr = NativeExpr.duration_arith(op, left_meta.native_expr, right_meta.native_expr)
        elif (
            op == "+"
            and ((lk == "time" and rk == "duration") or (lk == "duration" and rk == "time"))
        ) or (op == "-" and lk == "time" and rk == "duration"):
            res_kind = "time"
            out_coerce = "time"
            comb_expr = NativeExpr.duration_arith(op, left_meta.native_expr, right_meta.native_expr)
        elif (
            op == "*"
            and (
                (lk == "duration" and rk in ("int", "float", "decimal"))
                or (rk == "duration" and lk in ("int", "float", "decimal"))
            )
        ) or (op == "/" and lk == "duration" and rk in ("int", "float", "decimal")):
            res_kind = "duration"
            out_coerce = "duration"
            needs_out = True
            comb_expr = NativeExpr.duration_arith(op, left_meta.native_expr, right_meta.native_expr)
        elif op == "-" and lk == rk and lk in ("date", "datetime", "time"):
            res_kind = "duration"
            out_coerce = "duration"
            comb_expr = NativeExpr.temporal_sub(lk, left_meta.native_expr, right_meta.native_expr)
        elif lk == "decimal" or rk == "decimal":
            if lk not in ("decimal", "int") or rk not in ("decimal", "int"):
                return None, "has_annotations_or_expressions"
            res_kind = "decimal"
            out_coerce = "decimal"
            comb_expr = NativeExpr.cast_numeric(
                NativeExpr.bin_op(op, left_meta.native_expr, right_meta.native_expr)
            )
        elif lk in NUMERIC_KINDS and rk in NUMERIC_KINDS:
            res_kind = "float" if (lk == "float" or rk == "float") else "int"
            out_coerce = res_kind if has_agg else None
            comb_expr = NativeExpr.bin_op(op, left_meta.native_expr, right_meta.native_expr)
        elif (lk == "null" and rk in ("int", "float", "decimal")) or (
            rk == "null" and lk in ("int", "float", "decimal")
        ):
            res_kind = rk if lk == "null" else lk
            out_coerce = res_kind if (res_kind == "decimal" or has_agg) else None
            comb_expr = NativeExpr.bin_op(op, left_meta.native_expr, right_meta.native_expr)
            if res_kind == "decimal":
                comb_expr = NativeExpr.cast_numeric(comb_expr)
        else:
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if explicit_kind != res_kind and not (
                explicit_kind == "date" and res_kind == "datetime"
            ):
                return None, "has_annotations_or_expressions"
            res_kind = explicit_kind
            out_coerce = explicit_kind
            needs_out = False
        output_type = type(explicit_out) if explicit_out is not None else None
        if output_type is None and left_meta.output_type and right_meta.output_type:
            output_type = _resolve_combined_type(
                expr.connector, left_meta.output_type, right_meta.output_type
            )
        res_nullable = (op in ("/", "%%", "^")) or left_meta.nullable or right_meta.nullable
        return (
            ScalarExprMeta(
                native_expr=comb_expr,
                output_type=output_type,
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
                coerce_kind=out_coerce,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=left_meta.ungrouped_col_refs + right_meta.ungrouped_col_refs,
                needs_output_field=needs_out,
            ),
            None,
        )

    if expr_type is Coalesce:
        if getattr(expr, "extra", None) or expr.template != Coalesce.template:
            return None, "has_annotations_or_expressions"
        explicit_out = _get_explicit_output_field(expr)
        explicit_kind: str | None = None
        if explicit_out is not None:
            explicit_kind = _output_field_value_kind(explicit_out)
            if explicit_kind is None:
                return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) < 2:
            return None, "has_annotations_or_expressions"
        parsed: list[ScalarExprMeta] = []
        for sub in src_exprs:
            sub_meta, reason = build_native_scalar_expr(
                schema,
                sub,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                filter_annotations=filter_annotations,
            )
            if reason is not None or sub_meta is None:
                return None, reason or "has_annotations_or_expressions"
            parsed.append(sub_meta)
        non_null_kinds = {p.value_kind for p in parsed if p.value_kind != "null"}
        if "other" in non_null_kinds:
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if non_null_kinds:
                if explicit_kind in NUMERIC_KINDS:
                    if not non_null_kinds.issubset(NUMERIC_KINDS):
                        return None, "has_annotations_or_expressions"
                elif explicit_kind == "decimal":
                    if not (
                        non_null_kinds.issubset({"decimal", "int"})
                        and "decimal" in non_null_kinds
                    ):
                        return None, "has_annotations_or_expressions"
                elif non_null_kinds != {explicit_kind}:
                    return None, "has_annotations_or_expressions"
            res_kind = explicit_kind
        else:
            if len(non_null_kinds) != 1:
                return None, "has_annotations_or_expressions"
            res_kind = next(iter(non_null_kinds))
        has_agg = any(p.contains_agg for p in parsed)
        hw, he, hb = _merge_win_flags(*parsed)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        res_nullable = all(p.nullable for p in parsed)
        out_coerce = explicit_kind or (
            "json_key"
            if res_kind == "json"
            else (
                "json_array"
                if (res_kind == "pg_array" and any(p.coerce_kind == "json_array" for p in parsed))
                else (
                    res_kind
                    if res_kind in RICH_VALUE_KINDS
                    else (res_kind if (has_agg and res_kind in NUMERIC_KINDS) else None)
                )
            )
        )
        if explicit_out is not None and _PgArrayField is not None and isinstance(explicit_out, _PgArrayField):
            arr_ok, arr_is_json = _array_output_field_is_json(explicit_out)
            if not arr_ok:
                return None, "has_annotations_or_expressions"
            out_coerce = "json_array" if arr_is_json else "array"
        coal_expr = NativeExpr.coalesce([p.native_expr for p in parsed])
        if res_kind == "decimal":
            coal_expr = NativeExpr.cast_numeric(coal_expr)
        output_type, compatible = _infer_output_type(parsed, explicit_out)
        if not compatible:
            return None, "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=coal_expr,
                output_type=output_type,
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
                coerce_kind=out_coerce,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(r for p in parsed for r in p.ungrouped_col_refs),
            ),
            None,
        )

    if expr_type in (Lower, Upper, Length):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        expected_out = "int" if expr_type is Length else "str"
        explicit_out = _get_explicit_output_field(expr)
        if explicit_out is not None and _output_field_value_kind(explicit_out) != expected_out:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind != "str":
            return None, "has_annotations_or_expressions"
        func_name = "lower" if expr_type is Lower else ("upper" if expr_type is Upper else "length")
        hw, he, hb = _merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.func(func_name, arg_meta.native_expr),
                value_kind=expected_out,
                output_type=(
                    type(explicit_out)
                    if explicit_out is not None
                    else models.IntegerField if expr_type is Length else arg_meta.output_type
                ),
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

    if expr_type is NullIf:
        if (
            getattr(expr, "extra", None)
            or expr.template != NullIf.template
            or expr.function != NullIf.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        a_meta, reason = build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or a_meta is None:
            return None, reason or "has_annotations_or_expressions"
        b_meta, reason = build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or b_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if a_meta.value_kind in ("other", "null"):
            return None, "has_annotations_or_expressions"
        if b_meta.value_kind != "null" and b_meta.value_kind != a_meta.value_kind:
            return None, "has_annotations_or_expressions"
        has_agg = a_meta.contains_agg or b_meta.contains_agg
        hw, he, hb = _merge_win_flags(a_meta, b_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        explicit_out = _get_explicit_output_field(expr)
        coerce_kind: str | None = (
            "json_key"
            if a_meta.value_kind == "json"
            else (
                "json_array"
                if a_meta.coerce_kind == "json_array"
                else (
                    a_meta.value_kind
                    if a_meta.value_kind in RICH_VALUE_KINDS
                    else (
                        a_meta.value_kind
                        if (has_agg and a_meta.value_kind in NUMERIC_KINDS)
                        else None
                    )
                )
            )
        )
        if explicit_out is not None:
            ek = _output_field_value_kind(explicit_out)
            if ek != a_meta.value_kind:
                return None, "has_annotations_or_expressions"
            if _PgArrayField is not None and isinstance(explicit_out, _PgArrayField):
                arr_ok, arr_is_json = _array_output_field_is_json(explicit_out)
                if not arr_ok:
                    return None, "has_annotations_or_expressions"
                coerce_kind = "json_array" if arr_is_json else "array"
            else:
                coerce_kind = ek
        ni_expr = NativeExpr.null_if(a_meta.native_expr, b_meta.native_expr)
        if a_meta.value_kind == "decimal":
            ni_expr = NativeExpr.cast_numeric(ni_expr)
        output_type, compatible = _infer_output_type((a_meta, b_meta), explicit_out)
        if not compatible:
            return None, "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=ni_expr,
                output_type=output_type,
                value_kind=a_meta.value_kind,
                is_col=False,
                nullable=True,
                coerce_kind=coerce_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=a_meta.ungrouped_col_refs + b_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Concat:
        if getattr(expr, "extra", None) or expr.template != Concat.template:
            return None, "has_annotations_or_expressions"
        explicit_out = _get_explicit_output_field(expr)
        if explicit_out is not None and _output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        flat_args = _flatten_concat_args(src_exprs[0])
        if not flat_args or len(flat_args) < 2:
            return None, "has_annotations_or_expressions"
        parsed_concat: list[ScalarExprMeta] = []
        concat_exprs: list[NativeExpr] = []
        has_str = False
        for arg in flat_args:
            arg_meta, reason = build_native_scalar_expr(
                schema,
                arg,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                filter_annotations=filter_annotations,
            )
            if reason is not None or arg_meta is None:
                return None, reason or "has_annotations_or_expressions"
            if arg_meta.value_kind not in CONCAT_SCALAR_KINDS:
                return None, "has_annotations_or_expressions"
            if arg_meta.value_kind == "str":
                has_str = True
                concat_exprs.append(arg_meta.native_expr)
            else:
                if explicit_out is None and not allow_mixed_concat:
                    return None, "has_annotations_or_expressions"
                concat_exprs.append(NativeExpr.cast(arg_meta.native_expr, "text", "text"))
            parsed_concat.append(arg_meta)
        if not has_str and explicit_out is None and not allow_mixed_concat:
            return None, "has_annotations_or_expressions"
        has_agg = any(m.contains_agg for m in parsed_concat)
        hw, he, hb = _merge_win_flags(*parsed_concat)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        output_type, compatible = _infer_output_type(
            parsed_concat, explicit_out, concat=True
        )
        if not compatible and not allow_mixed_concat:
            return None, "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.concat(concat_exprs),
                output_type=output_type,
                value_kind="str",
                is_col=False,
                nullable=False,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(r for m in parsed_concat for r in m.ungrouped_col_refs),
            ),
            None,
        )

    if expr_type is Case:
        if getattr(expr, "extra", None) or expr.template != Case.template:
            return None, "has_annotations_or_expressions"
        explicit_out = _get_explicit_output_field(expr)
        explicit_kind = None
        if explicit_out is not None:
            explicit_kind = _output_field_value_kind(explicit_out)
            if explicit_kind is None:
                return None, "has_annotations_or_expressions"
        parsed_branches: list[tuple[NativeFilter, ScalarExprMeta]] = []
        cond_has_agg = False
        cond_ungrouped_refs: list[tuple[str | None, str]] = []
        for when_obj in expr.cases:
            if type(when_obj) is not When or getattr(when_obj, "extra", None):
                return None, "has_annotations_or_expressions"
            cond_wf, cond_joins, cond_reason = _build_expression_filter(
                schema,
                when_obj.condition,
                filter_annotations if filter_annotations is not None else annotations,
                allow_multi_valued,
                outer_ctx,
                subquery_dbs,
                merge_having_into_where=bool(allow_aggregates),
            )
            if cond_reason is not None or cond_wf is None:
                return None, cond_reason or "has_annotations_or_expressions"
            fr_edge_keys = (
                {e.join_key for m in active_fr.values() for e in m.edges} if active_fr else ()
            )
            if not allow_multi_valued and any(
                edge.is_multi_valued and jk not in fr_edge_keys
                for jk, edge in cond_joins.items()
            ):
                return None, "has_joins_or_relations"
            if cond_wf.contains_agg():
                cond_has_agg = True
            for u_ref in cond_wf.ungrouped_col_refs():
                if u_ref not in cond_ungrouped_refs:
                    cond_ungrouped_refs.append(u_ref)
            then_meta, then_reason = build_native_scalar_expr(
                schema,
                when_obj.result,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                filter_annotations=filter_annotations,
                allow_mixed_concat=(explicit_kind == "str"),
            )
            if then_reason is not None or then_meta is None:
                return None, then_reason or "has_annotations_or_expressions"
            _record_edges(required_joins, list(cond_joins.values()))
            parsed_branches.append((cond_wf, then_meta))

        default_meta, def_reason = build_native_scalar_expr(
            schema,
            expr.default,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
            allow_mixed_concat=(explicit_kind == "str"),
        )
        if def_reason is not None or default_meta is None:
            return None, def_reason or "has_annotations_or_expressions"

        all_metas = [m for _, m in parsed_branches] + [default_meta]
        non_null_kinds = {m.value_kind for m in all_metas if m.value_kind != "null"}
        if "other" in non_null_kinds:
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if non_null_kinds:
                if explicit_kind in NUMERIC_KINDS:
                    if not non_null_kinds.issubset(NUMERIC_KINDS):
                        return None, "has_annotations_or_expressions"
                elif explicit_kind == "decimal":
                    if not (
                        non_null_kinds.issubset({"decimal", "int"})
                        and "decimal" in non_null_kinds
                    ):
                        return None, "has_annotations_or_expressions"
                elif non_null_kinds != {explicit_kind} and not (
                    type(explicit_out) in (models.CharField, models.TextField)
                    and non_null_kinds <= TEXT_ASSIGNMENT_KINDS | {"str"}
                ):
                    return None, "has_annotations_or_expressions"
            res_kind = explicit_kind
        else:
            if len(non_null_kinds) != 1:
                return None, "has_annotations_or_expressions"
            res_kind = next(iter(non_null_kinds))
        has_agg = cond_has_agg or any(m.contains_agg for m in all_metas)
        hw, he, hb = _merge_win_flags(*all_metas)
        if has_agg and hw:
            return None, "has_annotations_or_expressions"
        res_nullable = default_meta.nullable or any(m.nullable for _, m in parsed_branches)
        out_coerce = explicit_kind or (
            "json_key"
            if res_kind == "json"
            else (
                "json_array"
                if (res_kind == "pg_array" and any(m.coerce_kind == "json_array" for m in all_metas))
                else (
                    res_kind
                    if res_kind in RICH_VALUE_KINDS
                    else (res_kind if (has_agg and res_kind in NUMERIC_KINDS) else None)
                )
            )
        )
        if explicit_out is not None and _PgArrayField is not None and isinstance(explicit_out, _PgArrayField):
            arr_ok, arr_is_json = _array_output_field_is_json(explicit_out)
            if not arr_ok:
                return None, "has_annotations_or_expressions"
            out_coerce = "json_array" if arr_is_json else "array"
        case_expr = NativeExpr.case_when(
            [(wf, m.native_expr) for wf, m in parsed_branches],
            default_meta.native_expr,
        )
        index = case_expr.constant_case_index()
        if index is not None:
            selected = expr.default if index == len(expr.cases) else expr.cases[index].result
            if isinstance(selected, Value):
                target = _resolve_cast_target(selected._output_field_or_none)
                if target is not None:
                    case_expr = NativeExpr.cast(all_metas[index].native_expr, target[0], target[1])
        if res_kind == "decimal":
            case_expr = NativeExpr.cast_numeric(case_expr)
        merged_ungrouped: list[tuple[str | None, str]] = list(cond_ungrouped_refs)
        for m in all_metas:
            for r in m.ungrouped_col_refs:
                if r not in merged_ungrouped:
                    merged_ungrouped.append(r)
        output_type, compatible = _infer_output_type(all_metas, explicit_out)
        if not compatible:
            return None, "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=case_expr,
                output_type=output_type,
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
                coerce_kind=out_coerce,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(merged_ungrouped),
            ),
            None,
        )

    if expr_type is ExpressionWrapper:
        out_field = _get_explicit_output_field(expr)
        if out_field is None:
            return None, "has_annotations_or_expressions"
        out_kind = _output_field_value_kind(out_field)
        if out_kind is None:
            return None, "has_annotations_or_expressions"
        if out_kind == "bool" and type(expr.expression) is Q:
            return build_expr_wrapper_q(
                sys.modules[__name__],
                schema,
                expr.expression,
                annotations,
                required_joins,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
        inner_meta, reason = build_native_scalar_expr(
            schema,
            expr.expression,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if reason is not None or inner_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if inner_meta.value_kind != "null" and inner_meta.value_kind != out_kind:
            if (
                not (out_kind in NUMERIC_KINDS and inner_meta.value_kind in NUMERIC_KINDS)
                and not (out_kind in NUMERIC_KINDS and inner_meta.value_kind == "decimal")
                and not (out_kind == "decimal" and inner_meta.value_kind == "int")
                and not (out_kind == "date" and inner_meta.value_kind == "datetime")
            ):
                return None, "has_annotations_or_expressions"
        hw, he, hb = _merge_win_flags(inner_meta)
        if hw and inner_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        wrapped_expr = inner_meta.native_expr
        if (
            allow_aggregates == "terminal"
            and type(expr.expression) in SUPPORTED_AGG_TYPES
            and expr.expression.filter is not None
        ):
            wrapped_expr = NativeExpr.unaliased(wrapped_expr)
        if out_kind == "decimal" and inner_meta.value_kind != "decimal":
            wrapped_expr = NativeExpr.cast_numeric(wrapped_expr)
        return (
            ScalarExprMeta(
                native_expr=wrapped_expr,
                output_type=type(out_field),
                value_kind=out_kind,
                is_col=False,
                nullable=inner_meta.nullable,
                coerce_kind=out_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                is_literal=inner_meta.is_literal,
                contains_agg=inner_meta.contains_agg,
                ungrouped_col_refs=inner_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Subquery or isinstance(expr, QuerySet):
        sub_plan, column, reason = build_native_subquery_plan(
            expr,
            schema,
            annotations,
            required_joins,
            for_exists=False,
            for_in=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or sub_plan is None or column is None:
            return None, reason or "has_annotations_or_expressions"
        sub_kind = column.value_kind
        explicit_out = _get_explicit_output_field(expr) if expr_type is Subquery else None
        is_empty = sub_plan.is_known_empty()
        if is_empty and (not allow_empty_subquery or explicit_out is not None):
            return None, "has_annotations_or_expressions"
        coerce_kind = (
            _output_field_value_kind(explicit_out)
            if explicit_out is not None
            else (
                "json_key"
                if sub_kind == "json"
                else (
                    sub_kind
                    if (sub_kind in ("int", "float", "bool") or sub_kind in RICH_VALUE_KINDS)
                    else None
                )
            )
        )
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.subquery(sub_plan),
                is_empty_subquery=is_empty,
                is_uncorrelated_subquery=_is_uncorrelated_subquery(expr),
                output_type=column.output_type,
                value_kind=sub_kind,
                is_col=False,
                nullable=True,
                coerce_kind=coerce_kind,
            ),
            None,
        )

    if expr_type is Exists:
        sub_plan, _, reason = build_native_subquery_plan(
            expr,
            schema,
            annotations,
            required_joins,
            for_exists=True,
            for_in=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or sub_plan is None:
            return None, reason or "has_annotations_or_expressions"
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.exists(sub_plan),
                is_uncorrelated_subquery=_is_uncorrelated_subquery(expr),
                value_kind="bool",
                is_col=False,
                nullable=False,
            ),
            None,
        )

    if expr_type is NegatedExpression:
        if type(expr.expression) is Exists:
            sub_plan, _, reason = build_native_subquery_plan(
                expr.expression,
                schema,
                annotations,
                required_joins,
                for_exists=True,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None:
                return None, reason or "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.case_when(
                        [(NativeFilter.exists(sub_plan), NativeExpr.lit(False))],
                        NativeExpr.lit(True),
                    ),
                    value_kind="bool",
                    is_col=False,
                    nullable=False,
                ),
                None,
            )
        inner_meta, inner_reason = build_native_scalar_expr(
            schema,
            expr.expression,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
            filter_annotations=filter_annotations,
        )
        if (
            inner_reason is not None
            or inner_meta is None
            or inner_meta.value_kind != "bool"
            or inner_meta.contains_window
        ):
            return None, inner_reason or "has_annotations_or_expressions"
        neg_flt = NativeFilter.negate(
            NativeFilter.expr_cmp(
                inner_meta.native_expr,
                "exact",
                NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
                guard_lhs_null=False,
                guard_rhs_null=False,
            )
        )
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.bool_filter(neg_flt),
                value_kind="bool",
                is_col=False,
                nullable=inner_meta.nullable,
                coerce_kind="bool",
                contains_agg=inner_meta.contains_agg,
                ungrouped_col_refs=inner_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is JSONObject:
        if (
            getattr(expr, "extra", None)
            or expr.template != JSONObject.template
            or expr.function != JSONObject.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = _get_explicit_output_field(expr)
        if explicit_out is not None and _output_field_value_kind(explicit_out) != "json":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if src_exprs is None or len(src_exprs) % 2 != 0:
            return None, "has_annotations_or_expressions"
        pairs: list[tuple[str, NativeExpr]] = []
        parsed_vals: list[ScalarExprMeta] = []
        json_joins: dict[str, JoinEdge] = {}
        for idx in range(0, len(src_exprs), 2):
            k_expr = src_exprs[idx]
            v_expr = src_exprs[idx + 1]
            if type(k_expr) is not Value or type(k_expr.value) is not str:
                return None, "has_annotations_or_expressions"
            v_meta, v_reason = build_native_scalar_expr(
                schema,
                v_expr,
                annotations,
                json_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                filter_annotations=filter_annotations,
            )
            if v_reason is not None or v_meta is None:
                return None, v_reason or "has_annotations_or_expressions"
            if v_meta.value_kind == "other":
                is_std_json = False
                if v_meta.is_col and v_meta.col_ref is not None:
                    c_jk, c_col = v_meta.col_ref
                    if c_jk is None:
                        c_spec = schema.fields_by_column.get(c_col)
                    elif c_jk in json_joins:
                        c_spec = json_joins[c_jk].target_schema.fields_by_column.get(c_col)
                    elif c_jk in required_joins:
                        c_spec = required_joins[c_jk].target_schema.fields_by_column.get(c_col)
                    else:
                        c_spec = None
                    is_std_json = bool(c_spec is not None and _is_standard_json_field(c_spec))
                if not is_std_json:
                    return None, "has_annotations_or_expressions"
            v_native = v_meta.native_expr
            if v_meta.value_kind == "str" and not v_meta.is_col:
                v_native = NativeExpr.pg_type_cast(v_native, "text")
            pairs.append((k_expr.value, v_native))
            parsed_vals.append(v_meta)
        has_agg = any(m.contains_agg for m in parsed_vals)
        hw, he, hb = _merge_win_flags(*parsed_vals)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        _record_edges(required_joins, list(json_joins.values()))
        merged_ungrouped: list[tuple[str | None, str]] = []
        for m in parsed_vals:
            for r in m.ungrouped_col_refs:
                if r not in merged_ungrouped:
                    merged_ungrouped.append(r)
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.json_object(pairs),
                value_kind="json",
                is_col=False,
                nullable=False,
                coerce_kind="json",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(merged_ungrouped),
            ),
            None,
        )

    if expr_type is Cast:
        cast_meta, cast_reason = build_window_or_func_scalar_expr(
            sys.modules[__name__],
            schema,
            expr,
            annotations,
            required_joins,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if cast_reason is None and cast_meta is not None:
            return cast_meta, None
        if (
            not getattr(expr, "extra", None)
            and expr.template == Cast.template
            and expr.function == Cast.function
        ):
            out_field = _get_explicit_output_field(expr)
            target = _resolve_cast_target(out_field) if out_field is not None else None
            src_exprs = getattr(expr, "source_expressions", None)
            if target is not None and target[2] == "str" and src_exprs and len(src_exprs) == 1:
                sqlite_type, pg_type, vk, ck = target
                cast_joins: dict[str, JoinEdge] = {}
                inner_meta, inner_reason = build_native_scalar_expr(
                    schema,
                    src_exprs[0],
                    annotations,
                    cast_joins,
                    allow_other_col=True,
                    allow_multi_valued=allow_multi_valued,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                    allow_aggregates=allow_aggregates,
                    filter_annotations=filter_annotations,
                )
                if inner_reason is None and inner_meta is not None:
                    is_json_source = inner_meta.value_kind == "json"
                    if not is_json_source and inner_meta.is_col and inner_meta.col_ref is not None:
                        c_jk, c_col = inner_meta.col_ref
                        if c_jk is None:
                            c_spec = schema.fields_by_column.get(c_col)
                        elif c_jk in cast_joins:
                            c_spec = cast_joins[c_jk].target_schema.fields_by_column.get(c_col)
                        elif c_jk in required_joins:
                            c_spec = required_joins[c_jk].target_schema.fields_by_column.get(c_col)
                        else:
                            c_spec = None
                        is_json_source = bool(c_spec is not None and c_spec.is_json)
                    if is_json_source:
                        hw, he, hb = _merge_win_flags(inner_meta)
                        if not (hw and inner_meta.contains_agg):
                            _record_edges(required_joins, list(cast_joins.values()))
                            return (
                                ScalarExprMeta(
                                    native_expr=NativeExpr.cast(
                                        inner_meta.native_expr, sqlite_type, pg_type
                                    ),
                                    value_kind=vk,
                                    is_col=False,
                                    nullable=inner_meta.nullable,
                                    coerce_kind=ck,
                                    contains_window=hw,
                                    has_frame_exclusion=he,
                                    has_bounded_value_range=hb,
                                    contains_agg=inner_meta.contains_agg,
                                    ungrouped_col_refs=inner_meta.ungrouped_col_refs,
                                ),
                                None,
                            )
        return None, cast_reason or "has_annotations_or_expressions"

    if is_window_or_func_expr(expr):
        return build_window_or_func_scalar_expr(
            sys.modules[__name__],
            schema,
            expr,
            annotations,
            required_joins,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )

    if is_ext_scalar_expr(expr):
        return build_ext_scalar_expr(
            sys.modules[__name__],
            schema,
            expr,
            annotations,
            required_joins,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )

    return None, "has_annotations_or_expressions"


def _build_expression_filter(
    schema: ModelNativeSchema,
    condition: Any,
    annotations: dict[str, AnnotationMeta],
    allow_multi_valued: bool,
    outer_ctx: OuterRefContext | None,
    subquery_dbs: set[str] | None,
    *,
    merge_having_into_where: bool = False,
) -> tuple[NativeFilter | None, dict[str, JoinEdge], str | None]:
    if type(condition) is Q and outer_ctx is None and not _get_active_filtered_relations(None):
        rust_meta = schema.__dict__.get("_rust_schema_meta")
        if rust_meta is None:
            rust_meta = get_rust_schema_meta(schema)
        for _ in range(2):
            result = rust_meta.compile_q_filter_fast(
                condition,
                _BRIDGE_FAST_FILTER_TYPES,
                annotations or None,
                allow_multi_valued,
                subquery_dbs is not None,
            )
            if result is not None or not rust_meta.is_stale():
                break
            rust_meta = get_rust_schema_meta(schema)
        if result is not None:
            where, joins, dbs, has_window = result
            if dbs is not None and subquery_dbs is not None:
                subquery_dbs.update(dbs)
            if has_window:
                _SUBQUERY_WIN_TLS.seq = getattr(_SUBQUERY_WIN_TLS, "seq", 0) + 1
            return where, joins or {}, None

    where, having, joins, reason, empty = build_native_filter(
        schema,
        (condition,),
        {},
        annotations=annotations,
        outer_ctx=outer_ctx,
        allow_antijoin=False,
        subquery_dbs=subquery_dbs,
        for_join_on=allow_multi_valued,
        merge_having_into_where=merge_having_into_where,
    )
    if reason is not None or having is not None:
        return None, {}, reason or "has_annotations_or_expressions"
    return None if empty else where, joins, None


def build_native_agg(
    schema: ModelNativeSchema,
    alias: str,
    agg_obj: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    allow_multi_valued: bool = True,
    outer_ctx: OuterRefContext | None = None,
    filter_annotations: dict[str, AnnotationMeta] | None = None,
    subquery_dbs: set[str] | None = None,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
    pg_terminal: bool = False,
) -> tuple[AggMeta | None, str | None]:
    if filtered_relations or (
        filtered_relations is not None and getattr(_FR_TLS, "current", None) is not None
    ):
        prev_fr = getattr(_FR_TLS, "current", None)
        _FR_TLS.current = filtered_relations or None
        try:
            return build_native_agg(
                schema,
                alias,
                agg_obj,
                annotations,
                required_joins,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                filter_annotations=filter_annotations,
                subquery_dbs=subquery_dbs,
                pg_terminal=pg_terminal,
            )
        finally:
            _FR_TLS.current = prev_fr

    agg_type = type(agg_obj)
    if agg_type not in SUPPORTED_AGG_TYPES:
        return None, "has_annotations_or_expressions"
    if getattr(agg_obj, "extra", None):
        return None, "has_annotations_or_expressions"

    is_string_agg = agg_type in _STRING_AGG_TYPE_SET
    is_array_agg = PgArrayAgg is not None and agg_type is PgArrayAgg
    is_jsonb_agg = PgJSONBAgg is not None and agg_type is PgJSONBAgg
    is_bool_and = PgBoolAnd is not None and agg_type is PgBoolAnd
    is_bool_or = PgBoolOr is not None and agg_type is PgBoolOr
    is_bit_and = _BitAnd is not None and agg_type is _BitAnd
    is_bit_or = _BitOr is not None and agg_type is _BitOr
    is_bit_xor = _BitXor is not None and agg_type is _BitXor
    is_bit_agg = is_bit_and or is_bit_or or is_bit_xor

    raw_order_by = getattr(agg_obj, "order_by", None)
    order_by_terms: list[tuple[NativeExpr, bool, bool | None]] | None = None
    if raw_order_by is not None:
        if not (is_string_agg or is_array_agg or is_jsonb_agg):
            return None, "has_annotations_or_expressions"
        if not isinstance(raw_order_by, AggregateOrderBy):
            return None, "has_annotations_or_expressions"
        ob_srcs = getattr(raw_order_by, "source_expressions", None)
        if not ob_srcs:
            return None, "has_annotations_or_expressions"
        parsed_ob: list[tuple[NativeExpr, bool, bool | None]] = []
        for ob_item in ob_srcs:
            if isinstance(ob_item, OrderBy):
                ob_inner = ob_item.expression
                ob_desc = bool(ob_item.descending)
                if ob_item.nulls_first is True:
                    nf: bool | None = True
                elif ob_item.nulls_last is True:
                    nf = False
                elif ob_item.nulls_first is None and ob_item.nulls_last is None:
                    nf = None
                else:
                    return None, "has_annotations_or_expressions"
            elif isinstance(ob_item, (BaseExpression, Combinable)):
                ob_inner = ob_item
                ob_desc = False
                nf = None
            else:
                return None, "has_annotations_or_expressions"
            ob_meta, ob_reason = build_native_scalar_expr(
                schema,
                ob_inner,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if ob_reason is not None or ob_meta is None or ob_meta.contains_window:
                return None, ob_reason or "has_annotations_or_expressions"
            parsed_ob.append((ob_meta.native_expr, ob_desc, nf))
        order_by_terms = parsed_ob

    explicit_out = _get_explicit_output_field(agg_obj)
    explicit_kind: str | None = None
    if explicit_out is not None:
        if (
            isinstance(explicit_out, models.DecimalField)
            and explicit_out.decimal_places is not None
            and not pg_terminal
        ):
            return None, "has_annotations_or_expressions"
        explicit_kind = _output_field_value_kind(explicit_out)
        if explicit_kind is None:
            return None, "has_annotations_or_expressions"

    src_exprs = getattr(agg_obj, "source_expressions", None)
    expected_arity = 2 if is_string_agg else 1
    if not src_exprs or len(src_exprs) != expected_arity:
        return None, "has_annotations_or_expressions"

    is_distinct = bool(getattr(agg_obj, "distinct", False))
    if (
        agg_type not in (Count, Sum, Avg)
        and not (is_string_agg or is_array_agg or is_jsonb_agg)
        and is_distinct
    ):
        return None, "has_annotations_or_expressions"

    raw_default = getattr(agg_obj, "default", None)
    def_val: Any = None
    has_default = False
    if raw_default is not None:
        if agg_type is Count:
            return None, "has_annotations_or_expressions"
        if type(raw_default) is Value:
            if _has_explicit_output_field(raw_default) and not (is_array_agg or is_jsonb_agg):
                return None, "has_annotations_or_expressions"
            def_val = raw_default.value
        elif isinstance(raw_default, (BaseExpression, Combinable, QuerySet)):
            return None, "has_annotations_or_expressions"
        else:
            def_val = raw_default
        has_default = True

    native_agg_filter: NativeFilter | None = None
    raw_filter = getattr(agg_obj, "filter", None)
    if raw_filter is not None:
        if (
            not isinstance(raw_filter, AggregateFilter)
            or len(raw_filter.source_expressions) != 1
            or not isinstance(raw_filter.source_expressions[0], Q)
        ):
            return None, "has_annotations_or_expressions"
        q_cond = raw_filter.source_expressions[0]
        native_agg_filter, flt_joins, flt_reason = _build_expression_filter(
            schema,
            q_cond,
            filter_annotations if filter_annotations is not None else annotations,
            allow_multi_valued,
            outer_ctx,
            subquery_dbs,
        )
        if flt_reason is not None:
            return None, flt_reason
        if not allow_multi_valued and any(edge.is_multi_valued for edge in flt_joins.values()):
            return None, "has_joins_or_relations"
        if native_agg_filter is not None:
            for key, edge in flt_joins.items():
                required_joins.setdefault(key, edge)

    src0 = src_exprs[0]

    if agg_type is Count:
        if isinstance(src0, Star):
            if is_distinct:
                return None, "has_annotations_or_expressions"
            native_agg = NativeAgg.make(alias, "count_star", None, False, None, native_agg_filter)
        elif (
            schema.is_composite_pk
            and type(src0) is F
            and src0.name == "pk"
            and schema.pk_specs
        ):
            if is_distinct:
                return None, "has_annotations_or_expressions"
            first_pk = schema.pk_specs[0]
            native_agg = NativeAgg.make(
                alias,
                "count",
                NativeExpr.col(first_pk.column, first_pk.parent_join_key),
                False,
                None,
                native_agg_filter,
            )
        else:
            src_meta, reason = build_native_scalar_expr(
                schema,
                src0,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_composite_pk_rel=(not is_distinct),
            )
            if reason is not None or src_meta is None or src_meta.contains_window:
                return None, reason or "has_annotations_or_expressions"
            native_agg = NativeAgg.make(
                alias, "count", src_meta.native_expr, is_distinct, None, native_agg_filter
            )
        if explicit_kind is None or explicit_kind == "int":
            cnt_coerce, cnt_vk = "count", "int"
        elif explicit_kind == "float":
            cnt_coerce, cnt_vk = "avg_float", "float"
        elif explicit_kind == "decimal":
            cnt_coerce, cnt_vk = "decimal", "decimal"
        elif pg_terminal and explicit_kind in ("str", "bool"):
            cnt_coerce, cnt_vk = "none", explicit_kind
        else:
            return None, "has_annotations_or_expressions"
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=cnt_coerce,
                empty_default=agg_obj.empty_result_set_value,
                nullable=False,
                value_kind=cnt_vk,
                output_type=type(explicit_out) if explicit_out is not None else models.IntegerField,
            ),
            None,
        )

    if is_string_agg:
        src_meta, reason = build_native_scalar_expr(
            schema,
            src0,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or src_meta is None or src_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        raw_delim = src_exprs[1]
        if isinstance(raw_delim, StringAggDelimiter):
            d_srcs = getattr(raw_delim, "source_expressions", None)
            if not d_srcs or len(d_srcs) != 1:
                return None, "has_annotations_or_expressions"
            raw_delim = d_srcs[0]
        delim_meta, d_reason = build_native_scalar_expr(
            schema,
            raw_delim,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if d_reason is not None or delim_meta is None or delim_meta.value_kind != "str":
            return None, d_reason or "has_annotations_or_expressions"
        if explicit_kind is not None and explicit_kind != "str":
            return None, "has_annotations_or_expressions"
        empty_def: Any = None
        def_param: Any = None
        if has_default:
            if not isinstance(def_val, str):
                return None, "has_annotations_or_expressions"
            empty_def = str(def_val)
            def_param = empty_def
        native_agg = NativeAgg.make(
            alias,
            "string_agg",
            src_meta.native_expr,
            is_distinct,
            def_param,
            native_agg_filter,
            delim_meta.native_expr,
            order_by_terms,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="str",
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind="str",
                pg_only=False,
                requires_distinct_multi_arg=is_distinct,
            ),
            None,
        )

    if is_array_agg:
        src_meta, reason = build_native_scalar_expr(
            schema,
            src0,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or src_meta is None or src_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        if explicit_kind is not None and explicit_kind != "pg_array":
            return None, "has_annotations_or_expressions"
        c_spec = None
        c_field = None
        if src_meta.is_col and src_meta.col_ref is not None:
            c_jk, c_col = src_meta.col_ref
            c_spec = (
                schema.fields_by_column.get(c_col)
                if c_jk is None
                else (
                    required_joins[c_jk].target_schema.fields_by_column.get(c_col)
                    if c_jk in required_joins
                    else None
                )
            )
            if c_spec is not None:
                c_field = c_spec.field.target_field if c_spec.is_foreign_key else c_spec.field
                if getattr(c_field, "generated", False):
                    c_field = getattr(c_field, "output_field", c_field)
        if src_meta.value_kind in ("pg_range", "pg_hstore", "duration", "search_vector"):
            return None, "has_annotations_or_expressions"
        if c_spec is not None and (c_spec.is_binary or c_spec.is_ip):
            return None, "has_annotations_or_expressions"
        src_is_json = src_meta.value_kind == "json"
        if c_spec is not None and c_field is not None:
            if c_spec.is_json:
                if (
                    getattr(c_field, "decoder", None) is not None
                    or type(c_field).from_db_value is not models.JSONField.from_db_value
                ):
                    return None, "has_annotations_or_expressions"
                src_is_json = True
            elif explicit_out is None and hasattr(c_field, "from_db_value"):
                return None, "has_annotations_or_expressions"
        if _PgArrayField is not None and isinstance(explicit_out, _PgArrayField):
            arr_ok, is_json_array = _array_output_field_is_json(explicit_out)
            if not arr_ok:
                return None, "has_annotations_or_expressions"
        else:
            is_json_array = src_is_json
        array_kind = "json_array" if is_json_array else "array"
        if src_meta.value_kind == "datetime" or (
            src_meta.value_kind == "pg_array" and c_field is not None and has_nested_datetime(c_field)
        ):
            array_kind = "datetime_array"
        default_pg_cast = None
        def_param = None
        default_elems = None
        empty_def = None
        if has_default:
            if _PgArrayField is None or not isinstance(def_val, (list, tuple)):
                return None, "has_annotations_or_expressions"
            if any(isinstance(el, (BaseExpression, Combinable, QuerySet, DatabaseDefault)) for el in def_val):
                return None, "has_annotations_or_expressions"
            default_field = raw_default._output_field_or_none if type(raw_default) is Value else None
            if default_field is None:
                default_field = explicit_out
            if default_field is not None:
                if type(default_field) is not _PgArrayField:
                    return None, "has_annotations_or_expressions"
                base = default_field.base_field
            elif c_field is not None:
                base = c_field
            else:
                from django.core.exceptions import FieldError
                from django.db.models.sql import Query

                try:
                    base = src0.resolve_expression(Query(schema.model)).output_field
                except FieldError:
                    return None, "has_annotations_or_expressions"
            if type(base) is models.JSONField:
                default_pg_cast = "jsonb[]"
            elif type(base) in _AUTO_OUTPUT_FIELD_TYPES:
                default_pg_cast = {
                    models.AutoField: "integer[]",
                    models.BigAutoField: "bigint[]",
                    models.SmallAutoField: "smallint[]",
                }[type(base)]
            else:
                default_pg_cast = _pg_array_cast_type(base)
            if default_pg_cast is None:
                return None, "has_annotations_or_expressions"
            if def_val:
                prepared = [base.get_prep_value(el) for el in def_val]
                def_param = DeferredDbPrep(base, prepared, "array_default")
            else:
                default_elems = []
            empty_def = expr_empty_result_set_value(agg_obj)
        native_agg = NativeAgg.make(
            alias,
            "array_agg",
            src_meta.native_expr,
            is_distinct,
            def_param,
            native_agg_filter,
            None,
            order_by_terms,
            default_pg_cast,
            default_elems,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=array_kind,
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind="pg_array",
                pg_only=True,
            ),
            None,
        )

    if is_jsonb_agg:
        src_meta, reason = build_native_scalar_expr(
            schema,
            src0,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or src_meta is None or src_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        if explicit_kind is not None and explicit_kind != "json":
            return None, "has_annotations_or_expressions"
        empty_def = None
        def_param = None
        if has_default:
            field = raw_default._output_field_or_none if type(raw_default) is Value else None
            if field is not None and (type(field) is not models.JSONField or field.encoder is not None):
                return None, "has_annotations_or_expressions"
            if not _is_valid_json_value(def_val):
                return None, "has_annotations_or_expressions"
            def_param = json.dumps(def_val)
            empty_def = expr_empty_result_set_value(agg_obj)
        native_agg = NativeAgg.make(
            alias,
            "jsonb_agg",
            src_meta.native_expr,
            is_distinct,
            def_param,
            native_agg_filter,
            None,
            order_by_terms,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="json",
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind="json",
                pg_only=True,
            ),
            None,
        )

    if is_bool_and or is_bool_or:
        src_meta, reason = build_native_scalar_expr(
            schema,
            src0,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or src_meta is None or src_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        if src_meta.value_kind != "bool":
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None and explicit_kind != "bool":
            return None, "has_annotations_or_expressions"
        empty_def = None
        def_param = None
        if has_default:
            if type(def_val) is not bool:
                return None, "has_annotations_or_expressions"
            empty_def = def_val
            def_param = def_val
        native_agg = NativeAgg.make(
            alias,
            "bool_and" if is_bool_and else "bool_or",
            src_meta.native_expr,
            False,
            def_param,
            native_agg_filter,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="bool",
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind="bool",
                pg_only=True,
            ),
            None,
        )

    if is_bit_agg:
        src_meta, reason = build_native_scalar_expr(
            schema,
            src0,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or src_meta is None or src_meta.contains_window:
            return None, reason or "has_annotations_or_expressions"
        if src_meta.value_kind != "int":
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None and explicit_kind != "int":
            return None, "has_annotations_or_expressions"
        empty_def = None
        def_param = None
        if has_default:
            if type(def_val) is not int or not (I64_MIN <= def_val <= I64_MAX):
                return None, "has_annotations_or_expressions"
            empty_def = def_val
            def_param = def_val
        bit_fn = "bit_and" if is_bit_and else ("bit_or" if is_bit_or else "bit_xor")
        native_agg = NativeAgg.make(
            alias,
            bit_fn,
            src_meta.native_expr,
            False,
            def_param,
            native_agg_filter,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="int",
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind="int",
                pg_only=False,
                bit_agg_name=getattr(agg_obj, "name", agg_type.__name__),
                bit_agg_has_default=has_default,
            ),
            None,
        )

    src_meta, reason = build_native_scalar_expr(
        schema,
        src0,
        annotations,
        required_joins,
        allow_other_col=False,
        allow_multi_valued=allow_multi_valued,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
    )
    if reason is not None or src_meta is None or src_meta.contains_window:
        return None, reason or "has_annotations_or_expressions"

    if (
        pg_terminal
        and agg_type in (Sum, Avg, Min, Max)
        and src_meta.value_kind in ("int", "float", "decimal", "str", "bool", "raw")
        and explicit_kind in (None, "int", "float", "decimal", "str", "bool")
        and (
            explicit_kind in ("str", "bool")
            or src_meta.value_kind in ("str", "bool", "raw")
            or (has_default and type(def_val) not in (int, float, Decimal))
        )
    ):
        kind = explicit_kind or src_meta.value_kind
        if agg_type is Avg and explicit_kind is None and kind == "int":
            kind = "float"
        def_param = None
        if has_default:
            value = def_val
            if type(raw_default) is not Value and kind != "raw":
                field = explicit_out or _AGGREGATE_DEFAULT_FIELDS[kind]
                value = field.get_prep_value(value)
            ok, def_param = _prep_raw_sql_param(sys.modules[__name__], value)
            if not ok:
                return None, "has_annotations_or_expressions"
        return (
            AggMeta(
                alias=alias,
                native_agg=NativeAgg.make(
                    alias, agg_type.function.lower(), src_meta.native_expr, is_distinct,
                    def_param, native_agg_filter,
                ),
                coerce_kind=kind if kind in COMPARABLE_NUMERIC_KINDS else "none",
                empty_default=def_val,
                nullable=def_val is None,
                value_kind=src_meta.value_kind if kind in COMPARABLE_NUMERIC_KINDS else kind,
                output_type=type(explicit_out) if explicit_out is not None else src_meta.output_type,
            ),
            None,
        )

    if agg_type in (Sum, Avg) and src_meta.value_kind != "duration":
        if src_meta.value_kind not in ("int", "float", "decimal"):
            return None, "has_annotations_or_expressions"
        target_kind = explicit_kind or src_meta.value_kind
        if agg_type is Avg and explicit_kind is None and target_kind != "decimal":
            target_kind = "float"
        func_name = "sum" if agg_type is Sum else "avg"
        if target_kind == "decimal":
            def_param = None
            if has_default:
                ok, def_param = _prep_kind_value("decimal", def_val, allow_str=False)
                if not ok:
                    return None, "has_annotations_or_expressions"
            native_agg = NativeAgg.make(
                alias, func_name, src_meta.native_expr, is_distinct, def_param, native_agg_filter,
                sqlite_decimal_default_as_real=_DJANGO_61 and isinstance(def_val, Decimal),
            )
            return (
                AggMeta(
                    alias=alias,
                    native_agg=native_agg,
                    coerce_kind="decimal",
                    empty_default=def_val,
                    nullable=(not has_default) or (def_val is None),
                    value_kind="decimal",
                ),
                None,
            )
        if target_kind not in NUMERIC_KINDS:
            return None, "has_annotations_or_expressions"
        def_param = def_val
        if has_default:
            if type(def_val) is int and I64_MIN <= def_val <= I64_MAX:
                if target_kind == "float" and type(raw_default) is not Value:
                    def_param = float(def_val)
            elif type(def_val) is float and math.isfinite(def_val):
                if target_kind == "int":
                    if type(raw_default) is Value:
                        def_param = DeferredDbPrep(_SYNTH_DECIMAL_FIELD, Decimal(str(def_val)), "exact")
                    else:
                        def_param = int(def_val)
                        if not I64_MIN <= def_param <= I64_MAX:
                            return None, "has_annotations_or_expressions"
            else:
                return None, "has_annotations_or_expressions"
            if target_kind == "float" and src_meta.value_kind != "float" and type(def_param) is float:
                def_param = DeferredFloat(def_param)
        output_type = (
            type(explicit_out)
            if explicit_out is not None
            else models.FloatField if agg_type is Avg else src_meta.output_type
        )
        if output_type in _AUTO_OUTPUT_FIELD_TYPES:
            coerce_kind = "none"
        elif target_kind == "int":
            coerce_kind = "sum_int"
        else:
            coerce_kind = "sum_float" if agg_type is Sum else "avg_float"
        native_agg = NativeAgg.make(
            alias,
            func_name,
            src_meta.native_expr,
            is_distinct,
            def_param,
            native_agg_filter,
            sqlite_decimal_default_as_real=True if isinstance(def_param, DeferredDbPrep) else None,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=coerce_kind,
                empty_default=def_val,
                nullable=(not has_default) or (def_val is None),
                value_kind=target_kind,
                output_type=output_type,
            ),
            None,
        )

    if agg_type in (Min, Max) or (
        agg_type in (Sum, Avg) and src_meta.value_kind == "duration"
    ):
        if src_meta.value_kind not in (
            "int",
            "float",
            "str",
            "bool",
            "decimal",
            "date",
            "datetime",
            "time",
            "duration",
        ):
            return None, "has_annotations_or_expressions"
        out_kind = src_meta.value_kind
        if explicit_kind is not None:
            if explicit_kind == src_meta.value_kind or (
                explicit_kind in ("int", "float", "decimal")
                and src_meta.value_kind in ("int", "float", "decimal")
            ):
                out_kind = explicit_kind
            else:
                return None, "has_annotations_or_expressions"
        empty_def = def_val if has_default else None
        if has_default:
            ok_def, prepped_def = _prep_kind_value(out_kind, def_val, allow_str=False)
            if not ok_def:
                return None, "has_annotations_or_expressions"
            if out_kind == "int" and type(def_val) is not int:
                return None, "has_annotations_or_expressions"
            if out_kind == "float" and src_meta.value_kind != "float":
                def_val = DeferredFloat(prepped_def)
            else:
                def_val = prepped_def
        func_name = agg_type.function.lower()
        output_type = type(explicit_out) if explicit_out is not None else src_meta.output_type
        if output_type in _AUTO_OUTPUT_FIELD_TYPES:
            coerce_kind = "none"
        elif out_kind == "bool":
            coerce_kind = "bool_sqlite"
        elif out_kind == "json":
            coerce_kind = "json_key"
        elif out_kind in NUMERIC_KINDS or out_kind in RICH_VALUE_KINDS:
            coerce_kind = out_kind
        elif explicit_kind is not None and out_kind != src_meta.value_kind:
            coerce_kind = out_kind
        else:
            coerce_kind = "none"
        native_agg = NativeAgg.make(
            alias,
            func_name,
            src_meta.native_expr,
            is_distinct,
            def_val if has_default else None,
            native_agg_filter,
            sqlite_decimal_default_as_real=(
                _DJANGO_61 and isinstance(empty_def, Decimal) if out_kind == "decimal" else None
            ),
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=coerce_kind,
                empty_default=empty_def,
                nullable=(not has_default) or (empty_def is None),
                value_kind=out_kind,
                output_type=output_type,
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def _build_typed_iexact(
    lhs: NativeExpr, value: Any, *, guard_lhs_null: bool, strip_hyphens_sqlite: bool = False
) -> NativeFilter:
    if isinstance(value, str):
        value = DeferredDbPrep(_SYNTH_TEXT_FIELD, value, "iexact")
    return NativeFilter.expr_text_lookup_expr(
        lhs,
        "iexact",
        NativeExpr.lit(value),
        guard_lhs_null=guard_lhs_null,
        strip_hyphens_sqlite=strip_hyphens_sqlite,
    )


def _integer_overflow_filter(
    spec: FieldSpec, lookup_name: str, value: Any, join_key: str | None
) -> tuple[NativeFilter | None, str | None]:
    if not spec.is_fast_int or spec.is_foreign_key or type(value) not in (
        int, float, Decimal, str, bytes, bytearray, memoryview
    ):
        return None, "has_unsupported_lookup"
    try:
        number = int(value)
    except (ValueError, OverflowError, TypeError):
        return None, "has_unsupported_lookup"
    low = spec.int_min if spec.int_min is not None else I64_MIN
    high = spec.int_max if spec.int_max is not None else I64_MAX
    if low <= number <= high:
        return None, "has_unsupported_lookup"
    matches_all = (
        lookup_name in ("gt", "gte") if number < low else lookup_name in ("lt", "lte")
    )
    sqlite_low = 0 if low == 0 else I64_MIN
    sqlite_value = number if sqlite_low <= number <= I64_MAX else None
    return NativeFilter.integer_overflow(
        spec.column, lookup_name, matches_all, sqlite_value, join_key, nullable=spec.nullable
    ), None


def _build_json_exact_filter(
    spec: FieldSpec,
    value: Any,
    join_key: str | None,
    *,
    guard_col_null: bool,
) -> tuple[NativeFilter | None, str | None]:
    if spec.field.get_lookup("exact") is not JSONExact:
        return None, "has_unsupported_lookup"
    prep_lookup = "json_exact_none" if _DJANGO_61 and value is None else "exact"
    if is_json_null(value):
        value = None
    elif isinstance(value, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return None, "has_annotations_or_expressions"
    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field
    if target.encoder is None and not _is_valid_json_value(value):
        return None, "has_unsupported_lookup"
    param = DeferredDbPrep(target, value, prep_lookup)
    if not guard_col_null:
        return NativeFilter.expr_cmp(
            NativeExpr.col(spec.column, join_key),
            "exact",
            NativeExpr.lit(param),
            guard_lhs_null=False,
            guard_rhs_null=False,
        ), None
    return NativeFilter.atom(spec.column, "exact", param, join_key), None


def _has_custom_integer_conversion(value: Any) -> bool:
    cls = type(value)
    if cls in (int, str, bool, float, Decimal):
        return False
    conversion = getattr(cls, "__int__", None)
    return conversion is not None and conversion is not int.__int__


def _needs_integer_preparation(lookup: str, value: Any) -> bool:
    if lookup in ("in", "range"):
        return isinstance(value, _REUSABLE_IN_ITERABLE_TYPES) and any(
            _has_custom_integer_conversion(item) for item in value
        )
    return lookup in EXPR_CMP_LOOKUPS and _has_custom_integer_conversion(value)


def _build_lookup_atom(
    spec: FieldSpec,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    *,
    current_negated: bool = False,
    path_nullable: bool = False,
) -> tuple[NativeFilter | None, str | None]:
    if spec.is_json:
        if lookup_name == "isnull":
            if spec.field.get_lookup("isnull") is not STANDARD_LOOKUP_CLASSES["isnull"]:
                return None, "has_unsupported_lookup"
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            return NativeFilter.atom(spec.column, "isnull", value, join_key), None
        if lookup_name == "exact":
            return _build_json_exact_filter(
                spec, value, join_key, guard_col_null=not (value is None and current_negated)
            )
        return None, "has_unsupported_lookup"

    if spec.is_fast_int and _needs_integer_preparation(lookup_name, value):
        return None, "custom_integer_conversion"

    if spec.is_binary and lookup_name not in ("exact", "isnull", "in"):
        return None, "has_unsupported_lookup"

    if lookup_name not in STANDARD_LOOKUP_CLASSES:
        if spec.is_foreign_key:
            return None, "has_joins_or_relations"
        return None, "has_unsupported_lookup"

    if not _lookup_class_is_standard(spec.field, lookup_name):
        return None, "has_unsupported_lookup"

    if lookup_name == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "isnull", value, join_key), None

    if lookup_name == "exact":
        if value is None:
            return NativeFilter.atom(spec.column, "exact", None, join_key), None
        ok, prepped = _prep_scalar_value(spec, value, "exact")
        if not ok:
            return _integer_overflow_filter(spec, lookup_name, value, join_key)
        return NativeFilter.atom(spec.column, "exact", prepped, join_key), None

    if lookup_name in ("gt", "gte", "lt", "lte"):
        if value is None:
            return None, "has_unsupported_lookup"
        if (
            spec.is_fast_int
            and not spec.is_foreign_key
            and type(value) is float
            and lookup_name in ("gte", "lt")
            and math.isfinite(value)
        ):
            value = math.ceil(value)
        ok, prepped = _prep_scalar_value(spec, value, lookup_name)
        if not ok:
            return _integer_overflow_filter(spec, lookup_name, value, join_key)
        return NativeFilter.atom(spec.column, lookup_name, prepped, join_key), None

    if lookup_name in TEXT_LOOKUPS:
        if spec.is_uuid:
            if type(value) is str:
                val_str = value
            elif isinstance(value, str):
                val_str = str(value)
            elif isinstance(value, uuid.UUID):
                if lookup_name == "iexact":
                    return _build_typed_iexact(
                        NativeExpr.col(spec.column, join_key),
                        value,
                        guard_lhs_null=True,
                        strip_hyphens_sqlite=True,
                    ), None
                val_str = str(value)
            else:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.expr_text_lookup(
                    NativeExpr.col(spec.column, join_key),
                    lookup_name,
                    val_str,
                    guard_lhs_null=True,
                    strip_hyphens_sqlite=(lookup_name not in ("regex", "iregex")),
                ),
                None,
            )
        if not (spec.is_fast_str or spec.is_file):
            return None, "has_unsupported_lookup"
        if type(value) is str:
            val_str = value
        elif (
            (spec.is_file and isinstance(value, FieldFile))
            or isinstance(value, (str, uuid.UUID))
            or type(value) is int
        ):
            if lookup_name == "iexact":
                return _build_typed_iexact(
                    NativeExpr.col(spec.column, join_key), value, guard_lhs_null=True
                ), None
            val_str = (value.name or "") if isinstance(value, FieldFile) else str(value)
        else:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, lookup_name, val_str, join_key), None

    if lookup_name == "in":
        if not is_supported_in_iterable(value):
            return None, "has_unsupported_lookup"
        prepped_items: list[Any] = []
        has_null = False
        for item in value:
            if item is None:
                has_null = True
                prepped_items.append(None)
                continue
            ok, prepped = _prep_scalar_value(spec, item, "in")
            if not ok:
                return None, "has_unsupported_lookup"
            prepped_items.append(prepped)
        if _DJANGO_61 and current_negated and has_null and (spec.nullable or path_nullable):
            non_nulls = [x for x in prepped_items if x is not None]
            is_null_node = NativeFilter.atom(spec.column, "isnull", True, join_key)
            if not non_nulls:
                return is_null_node, None
            return (
                NativeFilter.combine_or(
                    NativeFilter.atom(spec.column, "in", non_nulls, join_key),
                    is_null_node,
                ),
                None,
            )
        return NativeFilter.atom(spec.column, "in", prepped_items, join_key), None

    if lookup_name == "range":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if not spec.is_fast_int and (lo_raw is None or hi_raw is None):
            return None, "has_unsupported_lookup"
        ok_lo, lo = (True, None) if lo_raw is None else _prep_scalar_value(spec, lo_raw, "range")
        ok_hi, hi = (True, None) if hi_raw is None else _prep_scalar_value(spec, hi_raw, "range")
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "range", (lo, hi), join_key), None

    return None, "has_unsupported_lookup"


def _build_lex_tuple_expr_cmp(
    lhs_exprs: list[NativeExpr],
    lookup_name: str,
    rhs_exprs: list[NativeExpr],
) -> NativeFilter:
    def component(index: int, op: str) -> NativeFilter:
        return NativeFilter.expr_cmp(
            lhs_exprs[index], op, rhs_exprs[index], guard_lhs_null=True, guard_rhs_null=False
        )

    result = component(-1, lookup_name)
    strict_op = "gt" if lookup_name in ("gt", "gte") else "lt"
    for index in range(len(lhs_exprs) - 2, -1, -1):
        result = NativeFilter.combine_and(component(index, "exact"), result)
        if lookup_name != "exact":
            result = NativeFilter.combine_or(component(index, strict_op), result)
    return result


def _build_tuple_in_subquery_filter(
    lhs_cols: list[tuple[str | None, str]],
    lhs_specs: tuple[FieldSpec, ...],
    value: Any,
    under_negation: bool,
    subquery_dbs: set[str] | None,
    *,
    allowed_target_model: type[models.Model] | None = None,
    expected_to_cols: tuple[str, ...] | None = None,
    outer: OuterRefContext | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if isinstance(value, Subquery):
        if type(value) is not Subquery:
            return None, "has_annotations_or_expressions"
        if getattr(value, "extra", None) or value.template != Subquery.template or "query" in value.__dict__:
            return None, "has_annotations_or_expressions"
        inner_qs = value.__dict__.get("_native_subquery_qs")
        if inner_qs is None:
            return None, "has_annotations_or_expressions"
    elif isinstance(value, QuerySet):
        inner_qs = value
    else:
        return None, "has_annotations_or_expressions"

    if (
        getattr(inner_qs, "_deferred_filter", None) is not None
        and getattr(inner_qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(inner_qs)
    ):
        _neg, _f_args, _f_kwargs = inner_qs._deferred_filter
        inner_qs._deferred_filter = None
        inner_qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)

    if has_non_shadow_query(inner_qs):
        from stochelo.query_recovery import can_recover_queryset

        if can_recover_queryset(inner_qs) is not None:
            recovered_inner = QuerySet._clone(inner_qs)
            if getattr(recovered_inner, "_native_plan", None) is not None:
                inner_qs = recovered_inner
            else:
                return None, "direct_query_access"
        else:
            return None, "direct_query_access"

    inner_plan: NativeQueryPlan | None = getattr(inner_qs, "_native_plan", None)
    inner_schema: ModelNativeSchema | None = getattr(inner_qs, "_native_schema", None)
    if inner_plan is None or inner_schema is None:
        return None, "has_annotations_or_expressions"

    local_sub_dbs: set[str] = set()
    if getattr(inner_qs, "_native_has_outer_ref", False):
        if outer is None:
            return None, "has_annotations_or_expressions"
        (
            inner_plan,
            inner_select_items,
            inner_joins,
            inner_order_joins,
            _,
            order_explicit,
            has_expr_order,
            reason,
        ) = _replay_inner_ops_with_outer(inner_qs, inner_schema, outer, subquery_dbs=local_sub_dbs)
        if reason is not None or inner_plan is None or inner_select_items is None:
            return None, reason or "has_annotations_or_expressions"
    else:
        inner_select_items = getattr(inner_qs, "_native_select_items", ())
        inner_joins = getattr(inner_qs, "_native_joins", {})
        inner_order_joins = getattr(inner_qs, "_native_order_joins", {})
        order_explicit = bool(getattr(inner_qs, "_native_order_explicit", False))
        has_expr_order = bool(getattr(inner_qs, "_native_has_expr_order", False))

    if (
        inner_plan.has_group_by()
        or bool(getattr(inner_qs, "_native_has_agg_annotations", False))
        or inner_plan.has_qualify()
        or inner_plan.has_distinct_on()
        or inner_plan.window_feature_flags()[0]
    ):
        return None, "has_annotations_or_expressions"

    inner_db = getattr(inner_qs, "_db", None)
    if inner_db is not None:
        local_sub_dbs.add(inner_db)
    inner_nested_dbs = getattr(inner_qs, "_native_subquery_dbs", ())
    if inner_nested_dbs:
        local_sub_dbs.update(inner_nested_dbs)
    if local_sub_dbs and subquery_dbs is None:
        return None, "has_annotations_or_expressions"

    arity = len(lhs_cols)
    rhs_entries: list[tuple[NativeExpr, str, bool]] = []
    fields = inner_qs._fields
    if isinstance(value, Subquery) and (fields != ("pk",) or "output_field" in value.__dict__):
        return None, "has_annotations_or_expressions"
    if fields is not None and fields != ("pk",) and (
        len(fields) != arity or len(set(fields)) != arity or inner_qs._native_tuple_packs
    ):
        return None, "has_annotations_or_expressions"

    if fields is None:
        if allowed_target_model is not None and not issubclass(
            inner_qs.model, allowed_target_model._meta.concrete_model
        ):
            return None, "has_joins_or_relations"
        if expected_to_cols is not None:
            if len(expected_to_cols) != arity:
                return None, "has_annotations_or_expressions"
            for t_col in expected_to_cols:
                t_sp = inner_schema.fields_by_column.get(t_col)
                if t_sp is None:
                    return None, "has_annotations_or_expressions"
                rk = _field_value_kind(t_sp)
                if rk == "other":
                    return None, "has_annotations_or_expressions"
                rhs_entries.append((NativeExpr.col(t_sp.column, t_sp.parent_join_key), rk, t_sp.nullable))
        elif inner_schema.is_composite_pk and len(inner_schema.pk_specs) == arity:
            for pks in inner_schema.pk_specs:
                rk = _field_value_kind(pks)
                if rk == "other":
                    return None, "has_annotations_or_expressions"
                rhs_entries.append((NativeExpr.col(pks.column, pks.parent_join_key), rk, pks.nullable))
        else:
            return None, "has_annotations_or_expressions"
    else:
        if len(inner_select_items) != arity:
            return None, "has_annotations_or_expressions"
        for kind, payload in inner_select_items:
            if kind == "col":
                col_jk, col_name = payload
                if col_jk is not None:
                    return None, "has_joins_or_relations"
                t_sp = inner_schema.fields_by_column.get(col_name)
                if t_sp is None:
                    return None, "has_annotations_or_expressions"
                rk = _field_value_kind(t_sp)
                if rk == "other":
                    return None, "has_annotations_or_expressions"
                rhs_entries.append((NativeExpr.col(col_name, col_jk), rk, t_sp.nullable))
            elif kind == "expr":
                _, expr_meta = payload
                if inner_joins or (
                    _DJANGO_61 and any(k == "col" for k, _ in inner_select_items)
                ):
                    return None, "has_annotations_or_expressions"
                if expr_meta is None or expr_meta.contains_window or expr_meta.contains_agg:
                    return None, "has_annotations_or_expressions"
                if expr_meta.value_kind in ("other", "null"):
                    return None, "has_annotations_or_expressions"
                rhs_entries.append((expr_meta.native_expr, expr_meta.value_kind, expr_meta.nullable))
            else:
                return None, "has_annotations_or_expressions"

    use_row = inner_plan.is_sliced()
    for l_sp, (_, r_kind, r_null) in zip(lhs_specs, rhs_entries):
        l_kind = _field_value_kind(l_sp)
        if l_kind == "other" or not _kinds_comparable(l_kind, r_kind):
            return None, "has_annotations_or_expressions"
        if under_negation and l_sp.nullable:
            return None, "has_annotations_or_expressions"
        if under_negation and r_null:
            use_row = True

    if use_row:
        if (
            outer is None
            or any(jk is not None for jk, _ in lhs_cols)
            or any(s.nullable for s in lhs_specs)
        ):
            return None, "has_annotations_or_expressions"
        if fields is None:
            inner_plan = inner_plan.with_select_columns(
                [(s.parent_join_key, s.column) for s in inner_schema.pk_specs]
            )
        if inner_plan.is_sliced():
            if inner_plan.is_distinct():
                return None, "distinct_on_fields"
            if has_expr_order or (
                inner_schema.has_unsupported_default_ordering and not order_explicit
            ):
                return None, "has_annotations_or_expressions"
            inner_plan, _ = attach_default_ordering_joins(
                inner_plan, inner_schema, inner_joins, order_explicit, inner_order_joins
            )
        else:
            inner_plan = inner_plan.with_order_by([])
        if local_sub_dbs and subquery_dbs is not None:
            subquery_dbs.update(local_sub_dbs)
        return NativeFilter.tuple_in_subquery(lhs_cols, inner_plan), None

    corr_filter: NativeFilter | None = None
    for (l_jk, l_col), l_sp, (r_expr, _, _) in zip(lhs_cols, lhs_specs, rhs_entries):
        eq_atom = NativeFilter.expr_cmp(
            r_expr,
            "exact",
            NativeExpr.outer_col(l_col, l_jk, 1),
            guard_lhs_null=True,
            guard_rhs_null=l_sp.nullable,
        )
        corr_filter = eq_atom if corr_filter is None else NativeFilter.combine_and(corr_filter, eq_atom)

    assert corr_filter is not None
    sub_plan = inner_plan.clone_plan().with_order_by([]).with_filter(corr_filter, False)
    if local_sub_dbs and subquery_dbs is not None:
        subquery_dbs.update(local_sub_dbs)
    return NativeFilter.exists(sub_plan), None


def _build_composite_pk_filter_ext(
    outer_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    under_negation: bool,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    outer_ctx: OuterRefContext | None,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if not target_schema.is_composite_pk or not target_schema.pk_specs:
        return None, "has_unsupported_lookup"

    pk_specs = target_schema.pk_specs
    arity = len(pk_specs)
    cols = [(resolve_mti_join_key(join_key, s.parent_join_key), s.column) for s in pk_specs]

    def tuple_element(expr: Any, kind: str) -> tuple[NativeExpr | None, str | None]:
        nodes = expr.flatten() if isinstance(expr, BaseExpression) else (expr,)
        for node in nodes:
            if isinstance(node, OuterRef):
                ref = node.resolve_expression()
                if not isinstance(ref, ResolvedOuterRef):
                    return None, "has_annotations_or_expressions"
                return NativeExpr.lit(ref), None
        meta, reason = build_native_scalar_expr(
            outer_schema,
            expr,
            annotations,
            required_joins,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if (
            reason is not None
            or meta is None
            or meta.contains_window
            or meta.value_kind == "null"
            or not _kinds_comparable(kind, meta.value_kind)
        ):
            return None, reason or "has_annotations_or_expressions"
        if meta.is_literal:
            return meta.native_expr, None
        return NativeExpr.unaliased(meta.native_expr), None

    if lookup_name in ("exact", "gt", "gte", "lt", "lte"):
        if type(value) is OuterRef:
            if outer_ctx is None:
                return None, "has_outer_ref"
            unwrapped = _unwrap_outer_ref(value)
            if unwrapped is None:
                return None, "has_unsupported_lookup"
            depth, outer_name = unwrapped
            cur_outer: OuterRefContext | None = outer_ctx
            for _ in range(depth - 1):
                if cur_outer is None:
                    return None, "has_unsupported_lookup"
                cur_outer = cur_outer.parent
            if cur_outer is None:
                return None, "has_unsupported_lookup"
            if (
                outer_name == "pk"
                and cur_outer.schema.is_composite_pk
                and len(cur_outer.schema.pk_specs) == arity
            ):
                lhs_exprs = [NativeExpr.col(col, jk) for jk, col in cols]
                rhs_exprs: list[NativeExpr] = []
                for l_sp, o_sp in zip(pk_specs, cur_outer.schema.pk_specs):
                    l_k = _field_value_kind(l_sp)
                    o_k = _field_value_kind(o_sp)
                    if l_k == "other" or o_k == "other" or not _kinds_comparable(l_k, o_k):
                        return None, "has_unsupported_lookup"
                    rhs_exprs.append(NativeExpr.outer_col(o_sp.column, o_sp.parent_join_key, depth))
                return _build_lex_tuple_expr_cmp(lhs_exprs, lookup_name, rhs_exprs), None
            return None, "has_unsupported_lookup"

        if (
            isinstance(value, (tuple, list))
            and len(value) == arity
            and any(isinstance(el, (BaseExpression, Combinable)) for el in value)
        ):
            lhs_exprs = [NativeExpr.col(col, jk) for jk, col in cols]
            rhs_exprs = []
            for sp, raw_el in zip(pk_specs, value):
                l_k = _field_value_kind(sp)
                if l_k == "other":
                    return None, "has_annotations_or_expressions"
                if isinstance(raw_el, (BaseExpression, Combinable)):
                    element, reason = tuple_element(raw_el, l_k)
                    if element is None:
                        return None, reason
                    rhs_exprs.append(element)
                else:
                    if raw_el is None:
                        return None, "has_unsupported_lookup"
                    ok_v, pv = _prep_scalar_value(sp, raw_el, lookup_name)
                    if not ok_v:
                        return None, "has_unsupported_lookup"
                    lit_e = NativeExpr.lit(pv)
                    if l_k == "decimal":
                        lit_e = NativeExpr.cast_numeric(lit_e)
                    rhs_exprs.append(lit_e)
            return _build_lex_tuple_expr_cmp(lhs_exprs, lookup_name, rhs_exprs), None

    if lookup_name == "in":
        if isinstance(value, (QuerySet, Subquery)):
            return _build_tuple_in_subquery_filter(
                cols,
                pk_specs,
                value,
                under_negation,
                subquery_dbs,
                outer=OuterRefContext(
                    schema=outer_schema,
                    annotations=annotations,
                    required_joins=required_joins,
                    parent=outer_ctx,
                    filtered_relations=_get_active_filtered_relations(None),
                ),
            )
        if is_supported_in_iterable(value):
            mat_rows = list(value)
            has_expr_el = any(
                isinstance(row, (tuple, list))
                and len(row) == arity
                and any(isinstance(el, (BaseExpression, Combinable)) for el in row)
                for row in mat_rows
            )
            if has_expr_el:
                if not mat_rows:
                    return NativeFilter.always_false(), None
                lhs_exprs = [NativeExpr.col(col, jk) for jk, col in cols]
                row_filters: list[NativeFilter] = []
                for row in mat_rows:
                    if not isinstance(row, (tuple, list)) or len(row) != arity:
                        return None, "has_unsupported_lookup"
                    r_exprs: list[NativeExpr] = []
                    row_has_none = False
                    for sp, raw_el in zip(pk_specs, row):
                        l_k = _field_value_kind(sp)
                        if l_k == "other":
                            return None, "has_annotations_or_expressions"
                        if raw_el is None:
                            row_has_none = True
                            break
                        if isinstance(raw_el, (BaseExpression, Combinable)):
                            element, reason = tuple_element(raw_el, l_k)
                            if element is None:
                                return None, reason
                            r_exprs.append(element)
                        else:
                            ok_v, pv = _prep_scalar_value(sp, raw_el, "in")
                            if not ok_v:
                                return None, "has_unsupported_lookup"
                            lit_e = NativeExpr.lit(pv)
                            if l_k == "decimal":
                                lit_e = NativeExpr.cast_numeric(lit_e)
                            r_exprs.append(lit_e)
                    if not row_has_none:
                        row_filters.append(
                            _build_lex_tuple_expr_cmp(lhs_exprs, "exact", r_exprs)
                        )
                if not row_filters:
                    return NativeFilter.always_false(), None
                out_f = row_filters[0]
                for rf in row_filters[1:]:
                    out_f = NativeFilter.combine_or(out_f, rf)
                return out_f, None
            value = mat_rows

    return build_composite_pk_filter(
        sys.modules[__name__], target_schema, lookup_name, value, join_key, under_negation
    )


def _build_foreign_object_filter_ext(
    fo_spec: Any,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    under_negation: bool,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if lookup_name == "in" and isinstance(value, (QuerySet, Subquery)) and len(fo_spec.from_specs) >= 2:
        cols = [
            (resolve_mti_join_key(join_key, s.parent_join_key), s.column)
            for s in fo_spec.from_specs
        ]
        wf, reason = _build_tuple_in_subquery_filter(
            cols,
            fo_spec.from_specs,
            value,
            under_negation,
            subquery_dbs,
            allowed_target_model=fo_spec.target_model,
            expected_to_cols=fo_spec.to_cols,
        )
    else:
        wf, reason = build_foreign_object_filter(
            sys.modules[__name__], fo_spec, lookup_name, value, join_key, under_negation
        )
    if wf is not None:
        key = f"{join_key}__{fo_spec.name}" if join_key else fo_spec.name
        wf = wf.with_trimmed_join(key, _is_null_lookup(lookup_name, value))
    return wf, reason


def _is_null_lookup(name: str, value: Any) -> bool:
    return (name == "isnull" and value is True) or (name == "exact" and value is None)


def _build_reverse_rel_atom(
    target_schema: ModelNativeSchema,
    join_key: str,
    lookup_name: str,
    value: Any,
    *,
    current_negated: bool = False,
    path_nullable: bool = False,
) -> tuple[NativeFilter | None, str | None]:
    if target_schema.is_composite_pk and target_schema.pk_specs:
        pk_specs = target_schema.pk_specs
        arity = len(pk_specs)
        cols = [(resolve_mti_join_key(join_key, s.parent_join_key), s.column) for s in pk_specs]
        concrete_target = target_schema.model._meta.concrete_model
        if lookup_name == "isnull":
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            atoms = [NativeFilter.atom(col, "isnull", value, jk) for jk, col in cols]
            combined = atoms[0]
            for atom in atoms[1:]:
                combined = (
                    NativeFilter.combine_or(combined, atom)
                    if value
                    else NativeFilter.combine_and(combined, atom)
                )
            return combined, None
        if lookup_name in ("exact", "gt", "gte", "lt", "lte"):
            if value is None and lookup_name == "exact":
                atoms = [NativeFilter.atom(col, "isnull", True, jk) for jk, col in cols]
                combined = atoms[0]
                for atom in atoms[1:]:
                    combined = NativeFilter.combine_or(combined, atom)
                return combined, None
            if isinstance(value, concrete_target):
                if not value._is_pk_set():
                    return None, "has_unsupported_lookup"
                raw_vals = tuple(getattr(value, s.attname) for s in pk_specs)
            elif isinstance(value, (tuple, list)) and len(value) == arity:
                raw_vals = tuple(value)
            else:
                return None, "has_unsupported_lookup"
            prepped_vals: list[Any] = []
            for sp, raw_v in zip(pk_specs, raw_vals):
                if raw_v is None:
                    prepped_vals.append(None)
                    continue
                ok_v, pv = _prep_scalar_value(sp, raw_v, lookup_name)
                if not ok_v:
                    return None, "has_unsupported_lookup"
                prepped_vals.append(pv)
            return NativeFilter.tuple_cmp(cols, lookup_name, prepped_vals, guard_null=True), None
        if lookup_name == "in":
            if not is_supported_in_iterable(value):
                return None, "has_unsupported_lookup"
            prepped_rows: list[list[Any]] = []
            for item in value:
                if item is None:
                    prepped_rows.append([None] * arity)
                    continue
                if isinstance(item, concrete_target):
                    if not item._is_pk_set():
                        return None, "has_unsupported_lookup"
                    row_raw = tuple(getattr(item, s.attname) for s in pk_specs)
                elif isinstance(item, (tuple, list)) and len(item) == arity:
                    row_raw = tuple(item)
                else:
                    return None, "has_unsupported_lookup"
                p_row: list[Any] = []
                for sp, raw_v in zip(pk_specs, row_raw):
                    if raw_v is None:
                        p_row.append(None)
                        continue
                    ok_v, pv = _prep_scalar_value(sp, raw_v, "in")
                    if not ok_v:
                        return None, "has_unsupported_lookup"
                    p_row.append(pv)
                prepped_rows.append(p_row)
            return NativeFilter.tuple_in(cols, prepped_rows, guard_null=True), None
        return None, "has_unsupported_lookup"

    pk_spec = target_schema.pk_spec
    if lookup_name == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(pk_spec.column, "isnull", value, join_key), None
    if lookup_name == "exact":
        if value is None:
            return NativeFilter.atom(pk_spec.column, "isnull", True, join_key), None
        ok, prepped = _prep_target_pk_value(target_schema, value)
        if not ok:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(pk_spec.column, "exact", prepped, join_key), None
    if lookup_name in ("gt", "gte", "lt", "lte"):
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = _prep_target_pk_value(target_schema, value)
        if not ok:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(pk_spec.column, lookup_name, prepped, join_key), None
    if lookup_name == "in":
        if not is_supported_in_iterable(value):
            return None, "has_unsupported_lookup"
        items: list[Any] = []
        has_null = False
        for item in value:
            if item is None:
                has_null = True
                items.append(None)
                continue
            ok, prepped = _prep_target_pk_value(target_schema, item)
            if not ok:
                return None, "has_unsupported_lookup"
            items.append(prepped)
        if _DJANGO_61 and current_negated and has_null and (pk_spec.nullable or path_nullable):
            non_nulls = [x for x in items if x is not None]
            is_null_node = NativeFilter.atom(pk_spec.column, "isnull", True, join_key)
            if not non_nulls:
                return is_null_node, None
            return (
                NativeFilter.combine_or(
                    NativeFilter.atom(pk_spec.column, "in", non_nulls, join_key),
                    is_null_node,
                ),
                None,
            )
        return NativeFilter.atom(pk_spec.column, "in", items, join_key), None
    return None, "has_unsupported_lookup"


def _field_name_exists_on_related(spec: FieldSpec, candidate: str) -> bool:
    if not spec.is_foreign_key:
        return False
    if candidate == "pk":
        return True
    try:
        spec.field.related_model._meta.get_field(candidate)
        return True
    except Exception:
        return False


def _lookup_propagates_null(value: Any) -> bool:
    if type(value) in (F, Value):
        return True
    if type(value) in (CombinedExpression, Lower, Upper, Length, Cast, ExpressionWrapper):
        return all(_lookup_propagates_null(child) for child in value.get_source_expressions())
    return False


def _build_lookup_rhs(
    schema: ModelNativeSchema,
    value: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    *,
    allow_multi_valued: bool,
    outer_ctx: OuterRefContext | None,
    subquery_dbs: set[str] | None,
    allow_aggregates: bool | Literal["annotation", "terminal"] = False,
) -> tuple[ScalarExprMeta | None, str | None]:
    """Let Django choose joins when an expression can match a missing related row."""
    rhs_joins = required_joins if _lookup_propagates_null(value) else {}
    meta, reason = build_native_scalar_expr(
        schema,
        value,
        annotations,
        rhs_joins,
        allow_multi_valued=allow_multi_valued,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
        allow_aggregates=allow_aggregates,
    )
    if meta is not None and rhs_joins is not required_joins and rhs_joins:
        if not meta.is_col and any(edge.nullable for edge in rhs_joins.values()):
            return None, "has_joins_or_relations"
        _record_edges(required_joins, list(rhs_joins.values()))
    return meta, reason


def _build_col_vs_expr_filter(
    schema: ModelNativeSchema,
    spec: FieldSpec,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
    allow_aggregates: bool | Literal["annotation", "terminal"] = False,
    allow_multi_valued: bool = False,
) -> tuple[NativeFilter | None, str | None]:
    if lookup_name not in EXPR_CMP_LOOKUPS and lookup_name not in TEXT_LOOKUPS:
        return None, "has_annotations_or_expressions"
    if not _lookup_class_is_standard(spec.field, lookup_name):
        return None, "has_unsupported_lookup"
    lhs_kind = _field_value_kind(spec)
    if lhs_kind == "other":
        return None, "has_annotations_or_expressions"
    rhs_meta, reason = _build_lookup_rhs(
        schema,
        value,
        annotations,
        required_joins,
        allow_multi_valued=allow_multi_valued,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
        allow_aggregates=allow_aggregates,
    )
    if reason is not None or rhs_meta is None or rhs_meta.requires_lookup_fallback(lookup_name):
        return None, reason or "has_annotations_or_expressions"
    if rhs_meta.value_kind == "null":
        return None, "has_annotations_or_expressions"
    lhs_expr = NativeExpr.col(spec.column, join_key)
    if lookup_name in TEXT_LOOKUPS:
        if lhs_kind not in ("str", "uuid") or rhs_meta.value_kind != "str":
            return None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_text_lookup_expr(
                lhs_expr,
                lookup_name,
                rhs_meta.native_expr,
                guard_lhs_null=True,
                guard_rhs_null=_rhs_needs_null_guard(rhs_meta),
                strip_hyphens_sqlite=(lhs_kind == "uuid" and lookup_name not in ("regex", "iregex")),
            ),
            None,
        )
    if not _kinds_comparable(lhs_kind, "raw" if rhs_meta.is_raw_sql else rhs_meta.value_kind):
        return None, "has_annotations_or_expressions"
    predicate = NativeFilter.expr_cmp(
        lhs_expr,
        lookup_name,
        rhs_meta.native_expr,
        guard_lhs_null=True,
        guard_rhs_null=_rhs_needs_null_guard(rhs_meta),
    )
    if rhs_meta.trimmed_join is not None:
        predicate = predicate.with_trimmed_join(rhs_meta.trimmed_join, None)
    return predicate, None


def _build_combinator_in_subquery_filter(
    col: str,
    lhs_kind: str,
    value: QuerySet,
    join_key: str | None,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if has_non_shadow_query(value):
        return None, "direct_query_access"
    comb_plan = getattr(value, "_native_combinator_plan", None)
    inner_schema: ModelNativeSchema | None = getattr(value, "_native_schema", None)
    if comb_plan is None or inner_schema is None:
        return None, "has_annotations_or_expressions"
    if getattr(value, "_result_cache", None) is not None:
        return None, "has_annotations_or_expressions"
    if value._fields is None or not _can_use_combined_in_ordering(value):
        return None, "has_annotations_or_expressions"
    select_items = getattr(value, "_native_select_items", ())
    if len(select_items) != 1:
        return None, "has_annotations_or_expressions"
    kind, payload = select_items[0]
    if kind == "col":
        sel_jk, sel_col = payload
        if sel_jk is not None:
            inner_joins = getattr(value, "_native_joins", {})
            edge = inner_joins.get(sel_jk)
            if edge is None:
                return None, "has_annotations_or_expressions"
            sel_spec = edge.target_schema.fields_by_column.get(sel_col)
        else:
            sel_spec = inner_schema.fields_by_column.get(sel_col)
        if sel_spec is None:
            return None, "has_annotations_or_expressions"
        sub_kind = _field_value_kind(sel_spec)
    elif kind == "expr":
        sub_kind = payload[1].value_kind
    elif kind == "agg":
        sub_kind = payload.value_kind
    else:
        return None, "has_annotations_or_expressions"
    if not _kinds_comparable(lhs_kind, sub_kind):
        return None, "has_annotations_or_expressions"

    local_sub_dbs: set[str] = set()
    inner_db = getattr(value, "_db", None)
    if inner_db is not None:
        local_sub_dbs.add(inner_db)
    inner_nested_dbs = getattr(value, "_native_subquery_dbs", ())
    if inner_nested_dbs:
        local_sub_dbs.update(inner_nested_dbs)
    if local_sub_dbs:
        if subquery_dbs is None:
            return None, "has_annotations_or_expressions"
        subquery_dbs.update(local_sub_dbs)

    if _DJANGO_61:
        comb_plan = comb_plan.clear_ordering_recursive()
    return NativeFilter.in_combinator_subquery(col, comb_plan, join_key), None


def _build_col_range_expr_filter(
    schema: ModelNativeSchema,
    spec: FieldSpec,
    value: Any,
    join_key: str | None,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if not _lookup_class_is_standard(spec.field, "range"):
        return None, "has_unsupported_lookup"
    lhs_kind = _field_value_kind(spec)
    if lhs_kind == "other":
        return None, "has_annotations_or_expressions"
    lo_raw, hi_raw = value
    if lo_raw is None or hi_raw is None:
        return None, "has_unsupported_lookup"
    bound_exprs: list[NativeExpr] = []
    for raw_b in (lo_raw, hi_raw):
        if isinstance(raw_b, QuerySet):
            return None, "has_annotations_or_expressions"
        if isinstance(raw_b, (BaseExpression, Combinable)):
            b_meta, b_reason = _build_lookup_rhs(
                schema,
                raw_b,
                annotations,
                required_joins,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if (
                b_reason is not None
                or b_meta is None
                or b_meta.contains_window
                or b_meta.value_kind == "null"
                or not _kinds_comparable(lhs_kind, b_meta.value_kind)
            ):
                return None, b_reason or "has_annotations_or_expressions"
            bound_exprs.append(b_meta.native_expr)
        else:
            ok_b, prepped_b = _prep_scalar_value(spec, raw_b, "range")
            if not ok_b:
                return None, "has_unsupported_lookup"
            b_expr = NativeExpr.lit(prepped_b)
            if lhs_kind == "decimal":
                b_expr = NativeExpr.cast_numeric(b_expr)
            bound_exprs.append(b_expr)
    return (
        NativeFilter.expr_range_expr(
            NativeExpr.col(spec.column, join_key),
            bound_exprs[0],
            bound_exprs[1],
            guard_lhs_null=True,
        ),
        None,
    )


def _build_col_in_subquery_filter(
    schema: ModelNativeSchema,
    spec: FieldSpec,
    value: Any,
    join_key: str | None,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if not _lookup_class_is_standard(spec.field, "in"):
        return None, "has_unsupported_lookup"
    in_target_column = None
    if spec.is_foreign_key and isinstance(value, QuerySet) and value._fields is None:
        if not issubclass(value.model, spec.field.related_model):
            return None, "has_joins_or_relations"
        in_target_column = spec.field.target_field.column
    lhs_kind = _field_value_kind(spec)
    if lhs_kind == "other":
        return None, "has_annotations_or_expressions"
    if isinstance(value, QuerySet) and getattr(value, "_native_combinator_plan", None) is not None:
        return _build_combinator_in_subquery_filter(
            spec.column, lhs_kind, value, join_key, subquery_dbs
        )
    sub_plan, column, reason = build_native_subquery_plan(
        value,
        schema,
        annotations,
        required_joins,
        for_exists=False,
        for_in=True,
        outer_ctx=outer_ctx,
        in_target_column=in_target_column,
        subquery_dbs=subquery_dbs,
    )
    if reason is not None or sub_plan is None or column is None:
        return None, reason or "has_annotations_or_expressions"
    if not _kinds_comparable(lhs_kind, column.value_kind):
        return None, "has_annotations_or_expressions"
    return NativeFilter.in_subquery(spec.column, sub_plan, join_key), None


def _build_reverse_rel_in_subquery(
    schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    value: Any,
    join_key: str | None,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if target_schema.is_composite_pk and target_schema.pk_specs:
        cols = [
            (resolve_mti_join_key(join_key, s.parent_join_key), s.column)
            for s in target_schema.pk_specs
        ]
        return _build_tuple_in_subquery_filter(
            cols,
            target_schema.pk_specs,
            value,
            under_negation,
            subquery_dbs,
            allowed_target_model=target_schema.model,
        )
    if (
        isinstance(value, QuerySet)
        and value._fields is None
        and not issubclass(value.model, target_schema.model)
    ):
        return None, "has_joins_or_relations"
    pk_spec = target_schema.pk_spec
    lhs_kind = _field_value_kind(pk_spec)
    if lhs_kind == "other":
        return None, "has_annotations_or_expressions"
    if isinstance(value, QuerySet) and getattr(value, "_native_combinator_plan", None) is not None:
        return _build_combinator_in_subquery_filter(
            pk_spec.column, lhs_kind, value, join_key, subquery_dbs
        )
    sub_plan, column, reason = build_native_subquery_plan(
        value,
        schema,
        annotations,
        required_joins,
        for_exists=False,
        for_in=True,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
    )
    if reason is not None or sub_plan is None or column is None:
        return None, reason or "has_annotations_or_expressions"
    if not _kinds_comparable(lhs_kind, column.value_kind):
        return None, "has_annotations_or_expressions"
    return NativeFilter.in_subquery(pk_spec.column, sub_plan, join_key), None


def _prep_annotation_value(
    meta: ScalarExprMeta | AggMeta, value: Any, lookup_name: str
) -> tuple[bool, Any]:
    if (
        isinstance(meta, ScalarExprMeta)
        and meta.column_spec is not None
        and meta.column_spec.is_boolean
    ):
        return _prep_scalar_value(meta.column_spec, value, lookup_name)
    if meta.value_kind == "float" and not (isinstance(meta, ScalarExprMeta) and meta.is_col):
        ok, prepared = _prep_kind_value("float", value)
        return (True, DeferredFloat(prepared)) if ok else (False, None)
    if meta.value_kind != "int":
        return _prep_kind_value(meta.value_kind, value)
    if type(value) is float and math.isfinite(value):
        value = math.ceil(value) if lookup_name in ("gte", "lt") else int(value)
    ok, prepared = _prep_kind_value("int", value)
    if ok and lookup_name in EXPR_CMP_LOOKUPS:
        lo, hi = _int_field_safe_bounds(meta.output_type)
        if (lo is not None and prepared < lo) or (hi is not None and prepared > hi):
            return False, None
    return ok, prepared


def _build_annotation_filter(
    schema: ModelNativeSchema,
    ann: AnnotationMeta,
    lookup_name: str,
    value: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
    qualify_refs: dict[str, NativeExpr] | None = None,
) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None]:
    scalar_meta: ScalarExprMeta | None = ann.scalar
    if ann.is_agg and ann.agg is not None:
        if lookup_name == "isnull":
            if type(value) is not bool:
                return None, None, None, "has_unsupported_lookup"
            op = "isnull_true" if value else "isnull_false"
            return None, NativeFilter.agg_cmp(ann.agg.native_agg, op, None), None, None
        if lookup_name == "exact" and value is None:
            return None, NativeFilter.agg_cmp(ann.agg.native_agg, "isnull_true", None), None, None
        if lookup_name in EXPR_CMP_LOOKUPS and not isinstance(
            value, (BaseExpression, Combinable, QuerySet)
        ):
            if value is None:
                return None, None, None, "has_annotations_or_expressions"
            if ann.agg.value_kind == "decimal":
                ok, prepped = _prep_kind_value("decimal", value)
                if not ok:
                    return None, None, None, "has_annotations_or_expressions"
                if under_negation and ann.agg.nullable:
                    lhs_dec = NativeExpr.cast_numeric(NativeExpr.from_agg(ann.agg.native_agg))
                    rhs_dec = NativeExpr.cast_numeric(NativeExpr.lit(prepped))
                    return (
                        None,
                        NativeFilter.expr_cmp(
                            lhs_dec,
                            lookup_name,
                            rhs_dec,
                            guard_lhs_null=False,
                            guard_rhs_null=False,
                        ),
                        None,
                        None,
                    )
                return (
                    None,
                    NativeFilter.decimal_agg_cmp(ann.agg.native_agg, lookup_name, prepped),
                    None,
                    None,
                )
            ok, prepped = _prep_annotation_value(ann.agg, value, lookup_name)
            if not ok:
                return None, None, None, "has_annotations_or_expressions"
            return None, NativeFilter.agg_cmp(ann.agg.native_agg, lookup_name, prepped), None, None
        if lookup_name in ("in", "range") or isinstance(value, (BaseExpression, Combinable)):
            scalar_meta = _agg_meta_to_scalar_meta(ann.agg)
        else:
            return None, None, None, "has_annotations_or_expressions"

    if scalar_meta is not None:
        is_qualify = bool(scalar_meta.contains_window)
        if is_qualify:
            if (
                qualify_refs is None
                or ann.is_agg
                or outer_ctx is not None
                or ann.alias.startswith("__q")
            ):
                return None, None, None, "has_annotations_or_expressions"
            lhs_expr = NativeExpr.col(ann.alias, None)
            if scalar_meta.value_kind == "decimal":
                lhs_expr = NativeExpr.cast_numeric(lhs_expr)
            is_having = False
        else:
            lhs_expr = scalar_meta.native_expr
            is_having = ann.is_agg

        def _route(
            flt: NativeFilter,
        ) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None]:
            if is_qualify:
                assert qualify_refs is not None
                qualify_refs[ann.alias] = scalar_meta.native_expr
                return (None, None, flt, None)
            return (None, flt, None, None) if is_having else (flt, None, None, None)

        if scalar_meta.value_kind == "search_vector" and lookup_name in ("exact", "search"):
            if is_qualify or is_having:
                return None, None, None, "has_annotations_or_expressions"
            wf_sv, r_sv = build_pg_search_lookup(
                sys.modules[__name__],
                schema,
                lhs_expr,
                "search_vector",
                scalar_meta.pg_search_config,
                lookup_name,
                value,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
                guard_lhs_null=False,
            )
            return wf_sv, None, None, r_sv

        if (
            lookup_name == "exact"
            and scalar_meta.column_spec is not None
            and scalar_meta.column_spec.is_json
            and scalar_meta.col_ref is not None
        ):
            flt, reason = _build_json_exact_filter(
                scalar_meta.column_spec, value, scalar_meta.col_ref[0], guard_col_null=False
            )
            return flt, None, None, reason

        if scalar_meta.json_key is not None and not scalar_meta.json_key[3]:
            if is_qualify or is_having:
                return None, None, None, "has_annotations_or_expressions"
            j_spec, j_col_ref, j_path, _ = scalar_meta.json_key
            if isinstance(value, (BaseExpression, Combinable)):
                if lookup_name not in EXPR_CMP_LOOKUPS or isinstance(value, QuerySet):
                    return None, None, None, "has_annotations_or_expressions"
                rhs_meta, reason = build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                    allow_aggregates=False,
                )
                if (
                    reason is not None
                    or rhs_meta is None
                    or rhs_meta.value_kind != "json"
                    or rhs_meta.requires_lookup_fallback(lookup_name)
                ):
                    return None, None, None, reason or "has_annotations_or_expressions"
                return (
                    NativeFilter.expr_cmp(
                        lhs_expr,
                        lookup_name,
                        rhs_meta.native_expr,
                        guard_lhs_null=False,
                        guard_rhs_null=False,
                    ),
                    None,
                    None,
                    None,
                )
            wf_j, r_j = _build_json_key_annotation_filter(
                j_spec, j_col_ref, j_path, lookup_name, value
            )
            return wf_j, None, None, r_j

        text_key = scalar_meta.json_key
        if text_key is not None and lookup_name in EXPR_CMP_LOOKUPS:
            if lookup_name == "exact" and value is None:
                value = "null"
            elif lookup_name == "exact" or not _DJANGO_61:
                if (
                    type(value) is Value
                    and type(value.value) is str
                    and type(value.output_field) in (models.CharField, models.TextField)
                ):
                    value = value.value
                elif isinstance(value, (BaseExpression, Combinable, QuerySet)) and type(value) is not F:
                    return None, None, None, "has_annotations_or_expressions"

        if (
            scalar_meta.is_year_lookup
            and lookup_name in ("exact", "gt", "gte", "lt", "lte")
            and value is not None
            and not isinstance(value, (BaseExpression, Combinable, QuerySet))
        ):
            if type(value) is float and math.isfinite(value):
                value = int(value)
            ok_year, year = _prep_kind_value("int", value)
            if (
                scalar_meta.year_lookup_explicit_tz
                or not ok_year
                or not datetime.MINYEAR < year < datetime.MAXYEAR
            ):
                return None, None, None, "has_annotations_or_expressions"
            value = year
        if lookup_name == "isnull":
            if type(value) is not bool:
                return None, None, None, "has_unsupported_lookup"
            op = "isnull_true" if value else "isnull_false"
            return _route(
                NativeFilter.expr_cmp(
                    lhs_expr,
                    op,
                    None,
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                )
            )
        if lookup_name == "exact" and value is None:
            return _route(
                NativeFilter.expr_cmp(
                    lhs_expr,
                    "isnull_true",
                    None,
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                )
            )
        if lookup_name == "in":
            if isinstance(value, (QuerySet, Subquery)):
                if is_qualify and isinstance(value, QuerySet) and getattr(
                    value, "_native_has_outer_ref", False
                ):
                    return None, None, None, "has_annotations_or_expressions"
                sub_plan, column, reason = build_native_subquery_plan(
                    value,
                    schema,
                    annotations,
                    required_joins,
                    for_exists=False,
                    for_in=True,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if reason is not None or sub_plan is None or column is None:
                    return None, None, None, reason or "has_annotations_or_expressions"
                if not _kinds_comparable(scalar_meta.value_kind, column.value_kind):
                    return None, None, None, "has_annotations_or_expressions"
                return _route(
                    NativeFilter.expr_in_subquery(
                        lhs_expr,
                        sub_plan,
                        guard_lhs_null=False,
                    )
                )
            if not is_supported_in_iterable(value):
                return None, None, None, "has_unsupported_lookup"
            if (is_having or is_qualify) and scalar_meta.value_kind == "decimal":
                return None, None, None, "has_annotations_or_expressions"
            prepped_items: list[Any] = []
            for item in value:
                if item is None:
                    prepped_items.append(None)
                    continue
                ok, prepped = _prep_annotation_value(scalar_meta, item, lookup_name)
                if not ok:
                    return None, None, None, "has_annotations_or_expressions"
                prepped_items.append(prepped)
            if text_key is not None:
                _, (join_key, column), path, _ = text_key
                texts = [item for item in prepped_items if item is not None]
                return _route(_json_text_values(column, path, texts, join_key))
            return _route(
                NativeFilter.expr_in_list(
                    lhs_expr,
                    prepped_items,
                    guard_lhs_null=False,
                )
            )
        if lookup_name == "range":
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                return None, None, None, "has_unsupported_lookup"
            if (is_having or is_qualify) and scalar_meta.value_kind == "decimal":
                return None, None, None, "has_annotations_or_expressions"
            lo_raw, hi_raw = value
            if lo_raw is None or hi_raw is None:
                return None, None, None, "has_unsupported_lookup"
            if isinstance(lo_raw, (BaseExpression, Combinable)) or isinstance(
                hi_raw, (BaseExpression, Combinable)
            ):
                if is_qualify:
                    return None, None, None, "has_annotations_or_expressions"
                bound_exprs: list[NativeExpr] = []
                for raw_b in (lo_raw, hi_raw):
                    if isinstance(raw_b, QuerySet):
                        return None, None, None, "has_annotations_or_expressions"
                    if isinstance(raw_b, (BaseExpression, Combinable)):
                        b_meta, b_reason = build_native_scalar_expr(
                            schema,
                            raw_b,
                            annotations,
                            required_joins,
                            allow_multi_valued=False,
                            outer_ctx=outer_ctx,
                            subquery_dbs=subquery_dbs,
                            allow_aggregates=is_having,
                        )
                        if (
                            b_reason is not None
                            or b_meta is None
                            or b_meta.contains_window
                            or b_meta.value_kind == "null"
                            or not _kinds_comparable(scalar_meta.value_kind, b_meta.value_kind)
                        ):
                            return None, None, None, b_reason or "has_annotations_or_expressions"
                        bound_exprs.append(b_meta.native_expr)
                    else:
                        ok_b, prepped_b = _prep_annotation_value(scalar_meta, raw_b, lookup_name)
                        if not ok_b:
                            return None, None, None, "has_annotations_or_expressions"
                        b_expr = NativeExpr.lit(prepped_b)
                        if scalar_meta.value_kind == "decimal":
                            b_expr = NativeExpr.cast_numeric(b_expr)
                        bound_exprs.append(b_expr)
                return _route(
                    NativeFilter.expr_range_expr(
                        lhs_expr,
                        bound_exprs[0],
                        bound_exprs[1],
                        guard_lhs_null=False,
                    )
                )
            ok_lo, lo = _prep_annotation_value(scalar_meta, lo_raw, lookup_name)
            ok_hi, hi = _prep_annotation_value(scalar_meta, hi_raw, lookup_name)
            if not (ok_lo and ok_hi):
                return None, None, None, "has_annotations_or_expressions"
            return _route(
                NativeFilter.expr_range(
                    lhs_expr,
                    lo,
                    hi,
                    guard_lhs_null=False,
                )
            )
        if lookup_name in TEXT_LOOKUPS:
            if not is_having and scalar_meta.value_kind in ("str", "uuid", "raw"):
                strip_hy = scalar_meta.value_kind == "uuid" and lookup_name not in ("regex", "iregex")
                if isinstance(value, (BaseExpression, Combinable)):
                    if is_qualify or isinstance(value, QuerySet):
                        return None, None, None, "has_annotations_or_expressions"
                    rhs_meta, reason = build_native_scalar_expr(
                        schema,
                        value,
                        annotations,
                        required_joins,
                        allow_multi_valued=False,
                        outer_ctx=outer_ctx,
                        subquery_dbs=subquery_dbs,
                        allow_aggregates=False,
                    )
                    if (
                        reason is not None
                        or rhs_meta is None
                        or rhs_meta.value_kind != "str"
                        or rhs_meta.contains_window
                    ):
                        return None, None, None, reason or "has_annotations_or_expressions"
                    return _route(
                        NativeFilter.expr_text_lookup_expr(
                            lhs_expr,
                            lookup_name,
                            rhs_meta.native_expr,
                            guard_lhs_null=False,
                            guard_rhs_null=False,
                            strip_hyphens_sqlite=strip_hy,
                        )
                    )
                if type(value) is str:
                    val_str = value
                elif isinstance(value, (str, uuid.UUID)) or (
                    scalar_meta.value_kind == "str" and type(value) is int
                ):
                    if lookup_name == "iexact":
                        return _route(
                            _build_typed_iexact(
                                lhs_expr, value, guard_lhs_null=False, strip_hyphens_sqlite=strip_hy
                            )
                        )
                    val_str = str(value)
                else:
                    return None, None, None, "has_unsupported_lookup"
                if (
                    not is_qualify
                    and scalar_meta.value_kind == "str"
                    and scalar_meta.is_col
                    and scalar_meta.col_ref is not None
                    and not (under_negation and scalar_meta.nullable)
                ):
                    col_jk, col_name = scalar_meta.col_ref
                    return NativeFilter.atom(col_name, lookup_name, val_str, col_jk), None, None, None
                return _route(
                    NativeFilter.expr_text_lookup(
                        lhs_expr,
                        lookup_name,
                        val_str,
                        guard_lhs_null=False,
                        strip_hyphens_sqlite=strip_hy,
                    )
                )
            return None, None, None, "has_annotations_or_expressions"
        if lookup_name not in EXPR_CMP_LOOKUPS:
            return None, None, None, "has_annotations_or_expressions"
        if isinstance(value, (BaseExpression, Combinable)):
            if is_qualify or isinstance(value, QuerySet):
                return None, None, None, "has_annotations_or_expressions"
            rhs_meta, reason = build_native_scalar_expr(
                schema,
                value,
                annotations,
                required_joins,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=is_having,
            )
            if (
                reason is not None
                or rhs_meta is None
                or rhs_meta.value_kind == "null"
                or rhs_meta.requires_lookup_fallback(lookup_name)
            ):
                return None, None, None, reason or "has_annotations_or_expressions"
            if not _kinds_comparable(scalar_meta.value_kind, "raw" if rhs_meta.is_raw_sql else rhs_meta.value_kind):
                return None, None, None, "has_annotations_or_expressions"
            if text_key is not None and not rhs_meta.is_col and (lookup_name == "exact" or not _DJANGO_61):
                return None, None, None, "has_annotations_or_expressions"
            return _route(
                NativeFilter.expr_cmp(
                    lhs_expr,
                    lookup_name,
                    rhs_meta.native_expr,
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                )
            )
        if value is None:
            return None, None, None, "has_annotations_or_expressions"
        ok, prepped = _prep_annotation_value(scalar_meta, value, lookup_name)
        if not ok:
            return None, None, None, "has_annotations_or_expressions"
        if text_key is not None:
            if lookup_name == "exact":
                _, (join_key, column), path, _ = text_key
                return _route(_json_text_values(column, path, [prepped], join_key))
            prepped = DeferredDbPrep(KeyTextTransform.output_field, prepped, "json_text_number")
        rhs_lit = NativeExpr.lit(prepped)
        if scalar_meta.value_kind == "decimal":
            rhs_lit = NativeExpr.cast_numeric(rhs_lit)
        return _route(
            NativeFilter.expr_cmp(
                lhs_expr,
                lookup_name,
                rhs_lit,
                guard_lhs_null=False,
                guard_rhs_null=False,
            )
        )

    return None, None, None, "has_annotations_or_expressions"


def _mv_edges_overlap(
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
    mv_keys: frozenset[Any],
) -> bool:
    if not mv_keys:
        return False
    for edge in edges:
        if not edge.is_multi_valued:
            continue
        jk = edge.join_key
        sig = (edge.parent_join_key, edge.left_col, edge.target_schema.table, edge.right_col)
        prefix = f"{jk}__"
        for entry in mv_keys:
            if isinstance(entry, tuple):
                e_jk = entry[0]
                if e_jk == jk or e_jk.startswith(prefix) or entry[1:] == sig:
                    return True
            elif entry == jk or entry.startswith(prefix):
                return True
    return False


def _check_multi_valued_allowed(
    edges: list[JoinEdge] | tuple[JoinEdge, ...],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
) -> bool:
    for edge in edges:
        if edge.is_multi_valued:
            if under_negation:
                return False
    return not _mv_edges_overlap(edges, existing_multi_valued_joins)


def _build_atom_filter(
    schema: ModelNativeSchema,
    key: str,
    value: Any,
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
    outer_ctx: OuterRefContext | None = None,
    negated_mv_roots: set[str] | None = None,
    allow_antijoin: bool = True,
    subquery_dbs: set[str] | None = None,
    for_join_on: bool = False,
    qualify_refs: dict[str, NativeExpr] | None = None,
    sticky_multi_valued_joins: frozenset[str] = frozenset(),
    allow_split_mv: bool = False,
    current_negated: bool | None = None,
    allow_having: bool = False,
) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None]:
    if not isinstance(key, str) or not key:
        return None, None, None, "has_unsupported_lookup"
    eff_cur_neg = under_negation if current_negated is None else current_negated

    is_subq_rhs = isinstance(value, (QuerySet, Subquery))
    parts = key.split("__")
    if annotations and len(parts) > 1:
        alias, lookups = refs_expression(parts, annotations)
        if alias is not None:
            parts = [alias, *lookups]

    if annotations and parts[0] in annotations:
        ann = annotations[parts[0]]
        if ann.scalar is not None and ann.scalar.is_empty_subquery:
            return None, None, None, "has_annotations_or_expressions"
        if len(parts) in (1, 2):
            lookup_name = "exact" if len(parts) == 1 else parts[1]
            meta = ann.agg if ann.is_agg else ann.scalar
            if (
                meta is not None
                and meta.value_kind == "int"
                and _needs_integer_preparation(lookup_name, value)
            ):
                return None, None, None, "custom_integer_conversion"
            wf_a, hf_a, qf_a, r_a = _build_annotation_filter(
                schema,
                ann,
                lookup_name,
                value,
                annotations,
                required_joins,
                under_negation,
                outer_ctx,
                subquery_dbs=subquery_dbs,
                qualify_refs=qualify_refs,
            )
            if r_a is None or r_a == "has_outer_ref" or len(parts) == 1:
                return wf_a, hf_a, qf_a, r_a
        if not ann.is_agg and ann.scalar is not None and not ann.scalar.contains_window:
            if ann.scalar.json_key is not None and len(parts) >= 2:
                j_spec, j_col_ref, j_path, j_as_text = ann.scalar.json_key
                if not j_as_text and not isinstance(value, (BaseExpression, Combinable, QuerySet)):
                    last_seg = parts[-1]
                    if (
                        last_seg in KeyTransform.get_class_lookups()
                        or j_spec.field.get_lookup(last_seg) is not None
                    ):
                        extra_path = parts[1:-1]
                        j_lookup = last_seg
                    else:
                        extra_path = parts[1:]
                        j_lookup = "exact"
                    if extra_path and all(_is_json_key_segment(j_spec, seg) for seg in extra_path):
                        wf_j, r_j = _build_json_key_annotation_filter(
                            j_spec,
                            j_col_ref,
                            j_path + tuple(extra_path),
                            j_lookup,
                            value,
                        )
                        if r_j is None:
                            return wf_j, None, None, None
            synth_field = _synth_field_for_kind(ann.scalar.value_kind)
            if synth_field is not None and has_supported_transform(synth_field, parts[1]):
                wf_t, r_t = build_transform_chain_filter(
                    sys.modules[__name__],
                    schema,
                    None,
                    ann.scalar.native_expr,
                    ann.scalar.value_kind,
                    synth_field,
                    ann.scalar.nullable,
                    parts[1:],
                    _coerce_ext_in_value(parts[-1], value),
                    None,
                    annotations,
                    required_joins,
                    under_negation,
                    outer_ctx,
                    guard_lhs_null=False,
                    subquery_dbs=subquery_dbs,
                )
                return wf_t, None, None, r_t
        return None, None, None, "has_annotations_or_expressions"

    is_expr_rhs = isinstance(value, (BaseExpression, Combinable))
    is_plain_qs_in = (
        isinstance(value, QuerySet)
        and not getattr(value, "_native_has_outer_ref", False)
        and parts[-1] == "in"
    )
    has_range_expression = (
        parts[-1] == "range"
        and isinstance(value, (list, tuple))
        and len(value) == 2
        and any(isinstance(bound, (BaseExpression, Combinable)) for bound in value)
    )
    can_antijoin = (
        not for_join_on
        and allow_antijoin
        and under_negation
        and not is_expr_rhs
        and not has_range_expression
        and (not is_subq_rhs or is_plain_qs_in)
    )
    allow_mv = for_join_on or (not under_negation) or can_antijoin

    def _build_field_filter(
        target_spec: FieldSpec,
        lookup_name: str,
        jk: str | None,
        *,
        in_cur_neg: bool | None = None,
        path_nullable: bool = False,
        allow_aggregates: bool | Literal["annotation", "terminal"] = False,
    ) -> tuple[NativeFilter | None, str | None]:
        if lookup_name == "in" and is_subq_rhs:
            return _build_col_in_subquery_filter(
                schema,
                target_spec,
                value,
                jk,
                annotations,
                required_joins,
                under_negation,
                outer_ctx,
                subquery_dbs=subquery_dbs,
            )
        if isinstance(value, QuerySet):
            return None, "has_annotations_or_expressions"
        if target_spec.is_pg_range:
            return build_pg_range_filter(
                sys.modules[__name__],
                schema,
                target_spec,
                [lookup_name],
                value,
                jk,
                annotations,
                required_joins,
                eff_cur_neg if in_cur_neg is None else in_cur_neg,
                outer_ctx,
                subquery_dbs,
            )
        if target_spec.is_pg_hstore:
            return build_pg_hstore_filter(
                sys.modules[__name__],
                schema,
                target_spec,
                [lookup_name],
                value,
                jk,
                annotations,
                required_joins,
                eff_cur_neg if in_cur_neg is None else in_cur_neg,
                outer_ctx,
                subquery_dbs,
            )
        if target_spec.is_pg_search_vector and lookup_name in ("exact", "search"):
            return build_pg_search_lookup(
                sys.modules[__name__],
                schema,
                NativeExpr.col(target_spec.column, jk),
                "search_vector",
                None,
                lookup_name,
                value,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
                field=target_spec.field,
                guard_lhs_null=True,
            )
        if lookup_name == "search" and _field_value_kind(target_spec) == "str":
            return build_pg_search_lookup(
                sys.modules[__name__],
                schema,
                NativeExpr.col(target_spec.column, jk),
                "str",
                None,
                lookup_name,
                value,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
                field=target_spec.field,
                guard_lhs_null=True,
            )
        if lookup_name in (
            "trigram_similar",
            "trigram_word_similar",
            "trigram_strict_word_similar",
        ):
            return build_pg_trigram_lookup(
                sys.modules[__name__],
                schema,
                target_spec,
                lookup_name,
                value,
                jk,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
            )
        if is_expr_rhs:
            if target_spec.is_json and is_json_null(value):
                if lookup_name == "exact":
                    return _build_lookup_atom(
            target_spec,
            lookup_name,
            value,
            jk,
            current_negated=(eff_cur_neg if in_cur_neg is None else in_cur_neg),
            path_nullable=path_nullable,
        )
                return build_json_path_filter(
                    sys.modules[__name__],
                    target_spec,
                    [lookup_name],
                    value,
                    jk,
                    schema=schema,
                    annotations=annotations,
                    required_joins=required_joins,
                    under_negation=under_negation,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
            if target_spec.is_json and lookup_name in ("contains", "contained_by"):
                return build_json_path_filter(
                    sys.modules[__name__],
                    target_spec,
                    [lookup_name],
                    value,
                    jk,
                    schema=schema,
                    annotations=annotations,
                    required_joins=required_joins,
                    under_negation=under_negation,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
            if not target_spec.is_foreign_key and has_supported_transform(
                target_spec.field, lookup_name
            ):
                return build_transform_chain_filter(
                    sys.modules[__name__],
                    schema,
                    target_spec,
                    NativeExpr.col(target_spec.column, jk),
                    _field_value_kind(target_spec),
                    target_spec.field,
                    target_spec.nullable,
                    [lookup_name],
                    value,
                    jk,
                    annotations,
                    required_joins,
                    under_negation,
                    outer_ctx,
                    guard_lhs_null=True,
                    subquery_dbs=subquery_dbs,
                )
            return _build_col_vs_expr_filter(
                schema,
                target_spec,
                lookup_name,
                value,
                jk,
                annotations,
                required_joins,
                under_negation,
                outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
                allow_multi_valued=for_join_on,
            )
        if target_spec.is_json and lookup_name not in ("isnull", "exact"):
            return build_json_path_filter(
                sys.modules[__name__], target_spec, [lookup_name], value, jk
            )
        if target_spec.is_pg_array and lookup_name in ("exact", "contains", "contained_by", "overlap"):
            return build_pg_array_filter(target_spec, lookup_name, value, jk)
        if (
            lookup_name == "contained_by"
            and not target_spec.is_json
            and not target_spec.is_pg_array
        ):
            return build_pg_scalar_range_contained_by(target_spec, value, jk)
        if not target_spec.is_foreign_key and has_supported_transform(
            target_spec.field, lookup_name
        ):
            return build_transform_chain_filter(
                sys.modules[__name__],
                schema,
                target_spec,
                NativeExpr.col(target_spec.column, jk),
                _field_value_kind(target_spec),
                target_spec.field,
                target_spec.nullable,
                [lookup_name],
                value,
                jk,
                annotations,
                required_joins,
                under_negation,
                outer_ctx,
                guard_lhs_null=True,
                subquery_dbs=subquery_dbs,
            )
        if lookup_name == "range" and has_range_expression:
            return _build_col_range_expr_filter(
                schema,
                target_spec,
                value,
                jk,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs=subquery_dbs,
            )
        return _build_lookup_atom(
            target_spec,
            lookup_name,
            value,
            jk,
            current_negated=(eff_cur_neg if in_cur_neg is None else in_cur_neg),
            path_nullable=path_nullable,
        )

    def _build_local_filter(
        spec: FieldSpec, name: str, lookup: str
    ) -> tuple[NativeFilter | None, NativeFilter | None, None, str | None]:
        aggregate_rhs = allow_having and is_expr_rhs and lookup in EXPR_CMP_LOOKUPS
        wf, reason = _build_field_filter(
            spec, lookup, spec.parent_join_key, allow_aggregates=aggregate_rhs
        )
        if wf is not None and spec.is_foreign_key and spec.name in schema.forward_fks_by_name:
            wf = wf.with_trimmed_join(spec.name, _is_null_lookup(lookup, value))
        if aggregate_rhs and wf is not None and wf.contains_agg():
            return None, wf, None, reason
        return wf, None, None, reason

    def _trim_lookup_column(
        edges: list[JoinEdge] | tuple[JoinEdge, ...],
        key: str,
        target: FieldSpec,
    ) -> tuple[list[JoinEdge] | tuple[JoinEdge, ...], str | None, FieldSpec]:
        edges, parent_key, source = _trim_projected_column(schema, edges, key, target)
        if source is not target and source.is_foreign_key:
            source = replace(
                target, column=source.column, nullable=source.nullable, parent_join_key=source.parent_join_key
            )
        return edges, parent_key, source

    def _finalize_joined_atom(
        edges: list[JoinEdge] | tuple[JoinEdge, ...],
        target_join_key: str | None,
        has_mv: bool,
        lookup_name: str,
        build_fn: Any,
        *,
        original_key: str | None = None,
    ) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None]:
        if not for_join_on:
            if has_mv and under_negation:
                if not can_antijoin or _mv_edges_overlap(edges, sticky_multi_valued_joins):
                    return None, None, None, "has_joins_or_relations"
                wf, aj_reason = build_antijoin_exists_filter(
                    schema,
                    edges,
                    lookup_name,
                    value,
                    build_fn,
                    negated_mv_roots,
                    target_join_key=target_join_key,
                )
                return wf, None, None, aj_reason
            if not _check_multi_valued_allowed(edges, under_negation, existing_multi_valued_joins):
                if (
                    not allow_split_mv
                    or under_negation
                    or _mv_edges_overlap(edges, sticky_multi_valued_joins)
                    or any(
                        isinstance(e, FilteredJoinEdge) or getattr(e, "extra_on", None) is not None
                        for e in edges
                    )
                ):
                    return None, None, None, "has_joins_or_relations"
        wf, atom_reason = build_fn(target_join_key)
        if atom_reason is not None:
            return None, None, None, atom_reason
        if original_key is not None and original_key != target_join_key and wf is not None:
            wf = wf.with_trimmed_join(original_key, _is_null_lookup(lookup_name, value))
        _record_edges(required_joins, edges)
        return wf, None, None, None

    def _build_relation_reference(
        reference: tuple[list[JoinEdge] | tuple[JoinEdge, ...], str, FieldSpec],
        original_key: str,
        has_mv: bool,
        lookup: str,
    ) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None]:
        if lookup not in ("exact", "in", "lt", "lte", "gt", "gte", "isnull"):
            return None, None, None, "has_unsupported_lookup"
        edges, key, field = reference
        return _finalize_joined_atom(
            edges,
            key,
            has_mv,
            lookup,
            lambda jk: _build_field_filter(
                field,
                lookup,
                jk,
                in_cur_neg=False if has_mv and not for_join_on and under_negation else eff_cur_neg,
                path_nullable=True,
            ),
            original_key=original_key,
        )

    if len(parts) == 1:
        if schema.is_composite_pk and parts[0] == "pk":
            wf, reason = _build_composite_pk_filter_ext(
                schema,
                schema,
                "exact",
                value,
                None,
                under_negation,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
            )
            return wf, None, None, reason
        spec = schema.fields_by_lookup_name.get(parts[0])
        if spec is not None:
            return _build_local_filter(spec, parts[0], "exact")
        fo_spec = schema.forward_foreign_objects_by_name.get(parts[0])
        if fo_spec is not None:
            wf, reason = _build_foreign_object_filter_ext(
                fo_spec, "exact", value, None, under_negation, subquery_dbs
            )
            return wf, None, None, reason
        # Check reverse O2O, reverse FK, or M2M exact match (e.g. filter(profile=p) / filter(books=b) / filter(books=Subquery(...)))
        if not isinstance(value, QuerySet):
            edges, target_schema, join_key, has_mv, reason = resolve_join_path(
                schema, parts, allow_multi_valued=allow_mv, for_select_related=False
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
            ):
                if reference := _relation_reference(edges):
                    return _build_relation_reference(reference, join_key, has_mv, "exact")
                if is_expr_rhs:
                    if target_schema.is_composite_pk:
                        return None, None, None, "has_annotations_or_expressions"
                    return _finalize_joined_atom(
                        edges,
                        join_key,
                        has_mv,
                        "exact",
                        lambda jk: _build_col_vs_expr_filter(
                            schema,
                            target_schema.pk_spec,
                            "exact",
                            value,
                            jk,
                            annotations,
                            required_joins,
                            under_negation,
                            outer_ctx,
                            subquery_dbs=subquery_dbs,
                        ),
                    )
                return _finalize_joined_atom(
                    edges,
                    join_key,
                    has_mv,
                    "exact",
                    lambda jk: _build_reverse_rel_atom(target_schema, jk, "exact", value),
                )
        return None, None, None, "has_joins_or_relations"

    # Fast check for base field + lookup (e.g. score__gt=10 or fk__isnull=True when part1 is not a field on fk)
    if len(parts) == 2:
        part0, part1 = parts
        if schema.is_composite_pk and part0 == "pk":
            wf, reason = _build_composite_pk_filter_ext(
                schema,
                schema,
                part1,
                _coerce_ext_in_value(part1, value),
                None,
                under_negation,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
            )
            return wf, None, None, reason
        fk_spec = schema.forward_fks_by_name.get(part0)
        if fk_spec is not None:
            edges_fk, target_schema, fk_jk, _, fk_reason = resolve_join_path(
                schema,
                (part0,),
                allow_multi_valued=False,
                for_select_related=False,
            )
            if (
                fk_reason is None
                and edges_fk
                and target_schema is not None
                and fk_jk is not None
                and part1 in target_schema.fields_by_lookup_name
            ):
                target_spec = target_schema.fields_by_lookup_name[part1]
                original_key = _lookup_join_key(fk_jk, target_spec)
                edges_fk, fk_jk, target_spec = _trim_lookup_column(edges_fk, fk_jk, target_spec)
                eff_fk_jk = resolve_mti_join_key(fk_jk, target_spec.parent_join_key)
                wf, reason = _build_field_filter(
                    target_spec,
                    "exact",
                    eff_fk_jk,
                    path_nullable=any(e.nullable for e in edges_fk),
                )
                if reason is not None:
                    return None, None, None, reason
                if wf is not None and original_key != fk_jk:
                    wf = wf.with_trimmed_join(original_key, value is None)
                _record_edges(required_joins, edges_fk)
                return wf, None, None, None
            if (
                fk_reason is None
                and edges_fk
                and target_schema is not None
                and fk_jk is not None
                and part1 == "pk"
                and target_schema.is_composite_pk
            ):
                wf, reason = _build_composite_pk_filter_ext(
                    schema,
                    target_schema,
                    "exact",
                    value,
                    fk_jk,
                    under_negation,
                    annotations,
                    required_joins,
                    outer_ctx,
                    subquery_dbs,
                )
                if reason is not None:
                    return None, None, None, reason
                _record_edges(required_joins, edges_fk)
                return wf, None, None, None
            base_fk_field_spec = schema.fields_by_lookup_name[part0]
            if not _field_name_exists_on_related(base_fk_field_spec, part1):
                return _build_local_filter(base_fk_field_spec, part0, part1)
        else:
            fo_spec = schema.forward_foreign_objects_by_name.get(part0)
            if fo_spec is not None:
                edges_fo, target_schema_fo, fo_jk, _, fo_reason = resolve_join_path(
                    schema,
                    (part0,),
                    allow_multi_valued=False,
                    for_select_related=False,
                )
                if (
                    fo_reason is None
                    and edges_fo
                    and target_schema_fo is not None
                    and fo_jk is not None
                    and part1 in target_schema_fo.fields_by_lookup_name
                ):
                    target_spec_fo = target_schema_fo.fields_by_lookup_name[part1]
                    edges_fo, fo_jk, target_spec_fo = _trim_foreign_object_column(
                        schema, edges_fo, fo_jk, target_spec_fo
                    )
                    eff_fo_jk = resolve_mti_join_key(fo_jk, target_spec_fo.parent_join_key)
                    wf, reason = _build_field_filter(
                        target_spec_fo,
                        "exact",
                        eff_fo_jk,
                        path_nullable=any(e.nullable for e in edges_fo),
                    )
                    if reason is not None:
                        return None, None, None, reason
                    if not edges_fo and wf is not None:
                        wf = wf.with_trimmed_join(part0, value is None)
                    _record_edges(required_joins, edges_fo)
                    return wf, None, None, None
                if (
                    fo_reason is None
                    and edges_fo
                    and target_schema_fo is not None
                    and fo_jk is not None
                    and part1 == "pk"
                    and target_schema_fo.is_composite_pk
                ):
                    wf, reason = _build_composite_pk_filter_ext(
                        schema,
                        target_schema_fo,
                        "exact",
                        value,
                        fo_jk,
                        under_negation,
                        annotations,
                        required_joins,
                        outer_ctx,
                        subquery_dbs,
                    )
                    if reason is not None:
                        return None, None, None, reason
                    _record_edges(required_joins, edges_fo)
                    return wf, None, None, None
                if (
                    target_schema_fo is None
                    or (
                        part1 not in target_schema_fo.fields_by_lookup_name
                        and not (part1 == "pk" and target_schema_fo.is_composite_pk)
                        and part1 not in target_schema_fo.forward_foreign_objects_by_name
                        and part1 not in get_reverse_rels_by_query_name(target_schema_fo)
                        and part1 not in get_m2m_rels_by_query_name(target_schema_fo)
                        and part1 not in get_reverse_foreign_objects_by_query_name(target_schema_fo)
                        and part1 not in get_m2m_foreign_objects_by_query_name(target_schema_fo)
                    )
                ):
                    wf, reason = _build_foreign_object_filter_ext(
                        fo_spec,
                        part1,
                        _coerce_ext_in_value(part1, value),
                        None,
                        under_negation,
                        subquery_dbs,
                    )
                    return wf, None, None, reason
            spec = schema.fields_by_lookup_name.get(part0)
            if spec is not None and not (
                spec.is_foreign_key and _field_name_exists_on_related(spec, part1)
            ):
                return _build_local_filter(spec, part0, part1)

    # Base JSONField nested path (e.g. payload__nested__key=val, payload__arr__0=val, payload__k__isnull=True)
    # and base transform chains (e.g. dt__year__gt=2020, dt__date__range=(d1, d2), title__lower__startswith="a")
    if len(parts) >= 3:
        base_spec = schema.fields_by_lookup_name.get(parts[0])
        if base_spec is not None and not base_spec.is_foreign_key:
            if base_spec.is_pg_range:
                wf, reason = build_pg_range_filter(
                    sys.modules[__name__],
                    schema,
                    base_spec,
                    parts[1:],
                    _coerce_ext_in_value(parts[-1], value),
                    base_spec.parent_join_key,
                    annotations,
                    required_joins,
                    eff_cur_neg,
                    outer_ctx,
                    subquery_dbs,
                )
                return wf, None, None, reason
            if base_spec.is_pg_hstore:
                wf, reason = build_pg_hstore_filter(
                    sys.modules[__name__],
                    schema,
                    base_spec,
                    parts[1:],
                    _coerce_ext_in_value(parts[-1], value),
                    base_spec.parent_join_key,
                    annotations,
                    required_joins,
                    eff_cur_neg,
                    outer_ctx,
                    subquery_dbs,
                )
                return wf, None, None, reason
            if base_spec.is_json:
                wf, reason = build_json_path_filter(
                    sys.modules[__name__],
                    base_spec,
                    parts[1:],
                    _coerce_ext_in_value(parts[-1], value),
                    base_spec.parent_join_key,
                    schema=schema,
                    annotations=annotations,
                    required_joins=required_joins,
                    under_negation=under_negation,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                return wf, None, None, reason
            if has_supported_transform(base_spec.field, parts[1]):
                wf, reason = build_transform_chain_filter(
                    sys.modules[__name__],
                    schema,
                    base_spec,
                    NativeExpr.col(base_spec.column, base_spec.parent_join_key),
                    _field_value_kind(base_spec),
                    base_spec.field,
                    base_spec.nullable,
                    parts[1:],
                    _coerce_ext_in_value(parts[-1], value),
                    base_spec.parent_join_key,
                    annotations,
                    required_joins,
                    under_negation,
                    outer_ctx,
                    guard_lhs_null=True,
                    current_negated=eff_cur_neg,
                    subquery_dbs=subquery_dbs,
                )
                return wf, None, None, reason

    # General multi-hop path resolution (supports 1..N hops across forward FKs, reverse O2Os, reverse FKs, M2Ms):
    # Priority 1: parts[:-1] is a join path and parts[-1] is a concrete field on the final model (exact).
    edges1, target_schema1, join_key1, has_mv1, reason1 = resolve_join_path(
        schema, parts[:-1], allow_multi_valued=allow_mv, for_select_related=False
    )
    if (
        reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] in target_schema1.fields_by_lookup_name
    ):
        target_spec = target_schema1.fields_by_lookup_name[parts[-1]]
        original_key = _lookup_join_key(join_key1, target_spec)
        edges1, join_key1, target_spec = _trim_lookup_column(
            edges1, join_key1, target_spec
        )
        return _finalize_joined_atom(
            edges1,
            join_key1,
            has_mv1,
            "exact",
            lambda jk: _build_field_filter(
                target_spec,
                "exact",
                resolve_mti_join_key(jk, target_spec.parent_join_key),
            ),
            original_key=original_key,
        )

    if (
        reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] == "pk"
        and target_schema1.is_composite_pk
    ):
        return _finalize_joined_atom(
            edges1,
            join_key1,
            has_mv1,
            "exact",
            lambda jk, ts=target_schema1: _build_composite_pk_filter_ext(
                schema,
                ts,
                "exact",
                value,
                jk,
                under_negation,
                annotations,
                required_joins,
                outer_ctx,
                subquery_dbs,
            ),
        )

    if (
        reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] in target_schema1.forward_foreign_objects_by_name
    ):
        target_fo1 = target_schema1.forward_foreign_objects_by_name[parts[-1]]
        return _finalize_joined_atom(
            edges1,
            join_key1,
            has_mv1,
            "exact",
            lambda jk, fo=target_fo1: _build_foreign_object_filter_ext(
                fo, "exact", value, jk, under_negation, subquery_dbs
            ),
        )

    # Priority 2: parts[:-1] is a join path ending in a reverse/M2M relation + lookup (e.g. profile__isnull=True, books__in=[...], books__in=qs)
    if (
        reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] in ("isnull", "exact", "in", "gt", "gte", "lt", "lte")
        and parts[-1] not in target_schema1.fields_by_lookup_name
        and not (len(edges1) >= 2 and parts[-2] in edges1[-2].target_schema.forward_fks_by_name)
    ):
        if (
            parts[-1] not in get_reverse_rels_by_query_name(target_schema1)
            and parts[-1] not in get_m2m_rels_by_query_name(target_schema1)
            and parts[-1] not in get_reverse_foreign_objects_by_query_name(target_schema1)
            and parts[-1] not in get_m2m_foreign_objects_by_query_name(target_schema1)
            and parts[-1] not in target_schema1.forward_foreign_objects_by_name
        ):
            if reference := _relation_reference(edges1):
                return _build_relation_reference(reference, join_key1, has_mv1, parts[-1])
            if parts[-1] == "in" and is_subq_rhs:
                sub_under_neg = (
                    False if (not for_join_on and has_mv1 and under_negation) else under_negation
                )
                return _finalize_joined_atom(
                    edges1,
                    join_key1,
                    has_mv1,
                    "in",
                    lambda jk: _build_reverse_rel_in_subquery(
                        schema,
                        target_schema1,
                        value,
                        jk,
                        annotations,
                        required_joins,
                        sub_under_neg,
                        outer_ctx,
                        subquery_dbs=subquery_dbs,
                    ),
                )
            if (
                parts[-1] == "exact"
                and is_expr_rhs
                and not isinstance(value, QuerySet)
                and not target_schema1.is_composite_pk
            ):
                return _finalize_joined_atom(
                    edges1,
                    join_key1,
                    has_mv1,
                    "exact",
                    lambda jk: _build_col_vs_expr_filter(
                        schema,
                        target_schema1.pk_spec,
                        "exact",
                        value,
                        jk,
                        annotations,
                        required_joins,
                        under_negation,
                        outer_ctx,
                        subquery_dbs=subquery_dbs,
                    ),
                )
            if not is_expr_rhs and not is_subq_rhs:
                in_antijoin1 = not for_join_on and has_mv1 and under_negation
                path_null1 = any(e.nullable for e in edges1)
                return _finalize_joined_atom(
                    edges1,
                    join_key1,
                    has_mv1,
                    parts[-1],
                    lambda jk, ia=in_antijoin1, pn=path_null1: _build_reverse_rel_atom(
                        target_schema1,
                        jk,
                        parts[-1],
                        value,
                        current_negated=(False if ia else eff_cur_neg),
                        path_nullable=pn,
                    ),
                )

    # Priority 3: parts[:-2] is a join path, parts[-2] is a concrete field, parts[-1] is a lookup
    if len(parts) >= 3:
        edges2, target_schema2, join_key2, has_mv2, reason2 = resolve_join_path(
            schema, parts[:-2], allow_multi_valued=allow_mv, for_select_related=False
        )
        if (
            reason2 is None
            and edges2 is not None
            and target_schema2 is not None
            and join_key2 is not None
        ):
            target_field_name = parts[-2]
            lookup_name = parts[-1]
            if target_field_name == "pk" and target_schema2.is_composite_pk:
                return _finalize_joined_atom(
                    edges2,
                    join_key2,
                    has_mv2,
                    lookup_name,
                    lambda jk, ts=target_schema2, lkp=lookup_name: _build_composite_pk_filter_ext(
                        schema,
                        ts,
                        lkp,
                        _coerce_ext_in_value(lkp, value),
                        jk,
                        under_negation,
                        annotations,
                        required_joins,
                        outer_ctx,
                        subquery_dbs,
                    ),
                )
            target_spec = target_schema2.fields_by_lookup_name.get(target_field_name)
            if target_spec is not None and not (
                target_spec.is_foreign_key
                and _field_name_exists_on_related(target_spec, lookup_name)
            ):
                original_key = _lookup_join_key(join_key2, target_spec)
                edges2, join_key2, target_spec = _trim_lookup_column(
                    edges2, join_key2, target_spec
                )
                in_antijoin2 = not for_join_on and has_mv2 and under_negation
                path_null2 = any(e.nullable for e in edges2)
                return _finalize_joined_atom(
                    edges2,
                    join_key2,
                    has_mv2,
                    lookup_name,
                    lambda jk, ia=in_antijoin2, pn=path_null2: _build_field_filter(
                        target_spec,
                        lookup_name,
                        resolve_mti_join_key(jk, target_spec.parent_join_key),
                        in_cur_neg=(False if ia else eff_cur_neg),
                        path_nullable=pn,
                    ),
                    original_key=original_key,
                )
            target_fo2 = target_schema2.forward_foreign_objects_by_name.get(target_field_name)
            if target_fo2 is not None and lookup_name in (
                "exact",
                "gt",
                "gte",
                "lt",
                "lte",
                "in",
                "isnull",
            ):
                return _finalize_joined_atom(
                    edges2,
                    join_key2,
                    has_mv2,
                    lookup_name,
                    lambda jk, fo=target_fo2, lkp=lookup_name: _build_foreign_object_filter_ext(
                        fo,
                        lkp,
                        _coerce_ext_in_value(lkp, value),
                        jk,
                        under_negation,
                        subquery_dbs,
                    ),
                )

    # Priority 3b: joined JSON nested path or joined date/datetime transform + lookup
    if len(parts) >= 4:
        for split_idx in range(1, len(parts) - 1):
            edges_j, target_schema_j, join_key_j, has_mv_j, reason_j = resolve_join_path(
                schema, parts[:split_idx], allow_multi_valued=allow_mv, for_select_related=False
            )
            if (
                reason_j is not None
                or edges_j is None
                or target_schema_j is None
                or join_key_j is None
            ):
                continue
            t_spec_j = target_schema_j.fields_by_lookup_name.get(parts[split_idx])
            if t_spec_j is None or t_spec_j.is_foreign_key:
                continue
            tail_j = parts[split_idx + 1 :]
            if t_spec_j.is_pg_range and len(tail_j) >= 2:
                return _finalize_joined_atom(
                    edges_j,
                    join_key_j,
                    has_mv_j,
                    tail_j[-1],
                    lambda jk, sp=t_spec_j, tl=tail_j: build_pg_range_filter(
                        sys.modules[__name__],
                        schema,
                        sp,
                        tl,
                        _coerce_ext_in_value(tl[-1], value),
                        resolve_mti_join_key(jk, sp.parent_join_key),
                        annotations,
                        required_joins,
                        eff_cur_neg and not has_mv_j,
                        outer_ctx,
                        subquery_dbs,
                    ),
                )
            if t_spec_j.is_pg_hstore and len(tail_j) >= 2:
                return _finalize_joined_atom(
                    edges_j,
                    join_key_j,
                    has_mv_j,
                    tail_j[-1],
                    lambda jk, sp=t_spec_j, tl=tail_j: build_pg_hstore_filter(
                        sys.modules[__name__],
                        schema,
                        sp,
                        tl,
                        _coerce_ext_in_value(tl[-1], value),
                        resolve_mti_join_key(jk, sp.parent_join_key),
                        annotations,
                        required_joins,
                        eff_cur_neg and not has_mv_j,
                        outer_ctx,
                        subquery_dbs,
                    ),
                )
            if t_spec_j.is_json and len(tail_j) >= 2:
                return _finalize_joined_atom(
                    edges_j,
                    join_key_j,
                    has_mv_j,
                    tail_j[-1],
                    lambda jk, sp=t_spec_j, tl=tail_j: build_json_path_filter(
                        sys.modules[__name__],
                        sp,
                        tl,
                        _coerce_ext_in_value(tl[-1], value),
                        resolve_mti_join_key(jk, sp.parent_join_key),
                        schema=schema,
                        annotations=annotations,
                        required_joins=required_joins,
                        under_negation=under_negation,
                        outer_ctx=outer_ctx,
                        subquery_dbs=subquery_dbs,
                    ),
                )
            if has_supported_transform(t_spec_j.field, tail_j[0]):
                return _finalize_joined_atom(
                    edges_j,
                    join_key_j,
                    has_mv_j,
                    tail_j[-1],
                    lambda jk, sp=t_spec_j, tl=tail_j: build_transform_chain_filter(
                        sys.modules[__name__],
                        schema,
                        sp,
                        NativeExpr.col(sp.column, resolve_mti_join_key(jk, sp.parent_join_key)),
                        _field_value_kind(sp),
                        sp.field,
                        sp.nullable,
                        tl,
                        _coerce_ext_in_value(tl[-1], value),
                        resolve_mti_join_key(jk, sp.parent_join_key),
                        annotations,
                        required_joins,
                        under_negation,
                        outer_ctx,
                        guard_lhs_null=True,
                        current_negated=eff_cur_neg and not has_mv_j,
                        subquery_dbs=subquery_dbs,
                    ),
                )

    # Priority 4: entire `parts` is a multi-hop reverse/M2M relation exact filter (e.g. author__profile=p / author__books=Subquery(...))
    if not isinstance(value, QuerySet):
        edges3, target_schema3, join_key3, has_mv3, reason3 = resolve_join_path(
            schema, parts, allow_multi_valued=allow_mv, for_select_related=False
        )
        if (
            reason3 is None
            and edges3 is not None
            and target_schema3 is not None
            and join_key3 is not None
        ):
            if reference := _relation_reference(edges3):
                return _build_relation_reference(reference, join_key3, has_mv3, "exact")
            if is_expr_rhs:
                return _finalize_joined_atom(
                    edges3,
                    join_key3,
                    has_mv3,
                    "exact",
                    lambda jk: _build_col_vs_expr_filter(
                        schema,
                        target_schema3.pk_spec,
                        "exact",
                        value,
                        jk,
                        annotations,
                        required_joins,
                        under_negation,
                        outer_ctx,
                        subquery_dbs=subquery_dbs,
                    ),
                )
            return _finalize_joined_atom(
                edges3,
                join_key3,
                has_mv3,
                "exact",
                lambda jk: _build_reverse_rel_atom(target_schema3, jk, "exact", value),
            )

    return None, None, None, "has_joins_or_relations"


def _combine_filters(filters: list[NativeFilter], connector: str) -> NativeFilter:
    if connector == Q.XOR:
        return filters[0] if len(filters) == 1 else NativeFilter.combine_xor(filters)
    combined = filters[0]
    for nxt in filters[1:]:
        if connector == Q.AND:
            combined = NativeFilter.combine_and(combined, nxt)
        else:
            combined = NativeFilter.combine_or(combined, nxt)
    return combined


def _project_qualify_columns(
    condition: Q,
    filters: list[NativeFilter],
    annotations: dict[str, AnnotationMeta],
    qualify_refs: dict[str, NativeExpr] | None,
) -> bool:
    if qualify_refs is None:
        return False
    for node in condition.flatten():
        if not isinstance(node, Q):
            continue
        for child in node.children:
            if isinstance(child, tuple):
                field, *lookups = child[0].split("__")
                if "year" in lookups or "iso_year" in lookups:
                    return False
                ann = annotations.get(field)
                if ann and ann.scalar and ann.scalar.is_year_lookup:
                    return False
    for predicate in filters:
        columns = predicate.qualify_columns()
        if columns is None:
            return False
        for column in columns:
            if column in annotations:
                return False
            if column not in qualify_refs:
                qualify_refs[column] = NativeExpr.col(column, None)
    return True


def _build_q_filter(
    schema: ModelNativeSchema,
    q_obj: Q,
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
    outer_ctx: OuterRefContext | None = None,
    negated_mv_roots: set[str] | None = None,
    allow_antijoin: bool = True,
    subquery_dbs: set[str] | None = None,
    for_join_on: bool = False,
    qualify_refs: dict[str, NativeExpr] | None = None,
    merge_having_into_where: bool = False,
    promote_where_to_having_cols: frozenset[tuple[str | None, str]] | None = None,
    force_having_on_mixed: bool = False,
    force_qualify_on_mixed: bool = False,
    subquery_seen: list[bool] | None = None,
    sticky_multi_valued_joins: frozenset[str] = frozenset(),
    allow_split_mv: bool = False,
    current_negated: bool | None = None,
) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None, bool]:
    if type(q_obj) is not Q:
        return None, None, None, "has_annotations_or_expressions", False
    if q_obj.connector not in (Q.AND, Q.OR, Q.XOR):
        return None, None, None, "has_unsupported_lookup", False

    child_negated = under_negation or bool(q_obj.negated)
    base_cur_neg = under_negation if current_negated is None else current_negated
    child_cur_negated = bool(base_cur_neg) ^ bool(q_obj.negated)
    couple_qualify = (
        force_qualify_on_mixed
        or q_obj.connector == Q.XOR
        or child_cur_negated == (q_obj.connector == Q.AND)
    )
    must_couple = (
        force_having_on_mixed
        or q_obj.connector != Q.AND
        or bool(q_obj.negated)
        or under_negation
    )
    where_children: list[NativeFilter] = []
    having_children: list[NativeFilter] = []
    qualify_children: list[NativeFilter] = []
    local_subquery_seen = [False]
    joins_before = set(required_joins)

    for child in q_obj.children:
        if isinstance(child, Q):
            w_sub, h_sub, q_sub, reason, is_empty = _build_q_filter(
                schema,
                child,
                required_joins,
                annotations,
                child_negated,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                force_having_on_mixed=must_couple,
                force_qualify_on_mixed=couple_qualify,
                subquery_seen=local_subquery_seen,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=child_cur_negated,
            )
            if reason is not None:
                return None, None, None, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_children.append(w_sub)
                if h_sub is not None:
                    if merge_having_into_where:
                        where_children.append(h_sub)
                    else:
                        having_children.append(h_sub)
                if q_sub is not None:
                    qualify_children.append(q_sub)
        elif type(child) is Exists:
            sub_plan, _, reason = build_native_subquery_plan(
                child,
                schema,
                annotations,
                required_joins,
                for_exists=True,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None:
                return None, None, None, reason or "has_annotations_or_expressions", False
            where_children.append(NativeFilter.exists(sub_plan))
            local_subquery_seen[0] = True
        elif type(child) is NegatedExpression and type(child.expression) is Exists:
            sub_plan, _, reason = build_native_subquery_plan(
                child.expression,
                schema,
                annotations,
                required_joins,
                for_exists=True,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None:
                return None, None, None, reason or "has_annotations_or_expressions", False
            where_children.append(NativeFilter.negate(NativeFilter.exists(sub_plan)))
            local_subquery_seen[0] = True
        elif type(child) is Subquery:
            sub_plan, column, reason = build_native_subquery_plan(
                child,
                schema,
                annotations,
                required_joins,
                for_exists=False,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None or column is None or column.value_kind != "bool":
                return None, None, None, reason or "has_annotations_or_expressions", False
            where_children.append(
                NativeFilter.expr_cmp(
                    NativeExpr.subquery(sub_plan),
                    "exact",
                    NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                )
            )
            local_subquery_seen[0] = True
        elif type(child) is NegatedExpression and type(child.expression) is Subquery:
            sub_plan, column, reason = build_native_subquery_plan(
                child.expression,
                schema,
                annotations,
                required_joins,
                for_exists=False,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None or column is None or column.value_kind != "bool":
                return None, None, None, reason or "has_annotations_or_expressions", False
            where_children.append(
                NativeFilter.negate(
                    NativeFilter.expr_cmp(
                        NativeExpr.subquery(sub_plan),
                        "exact",
                        NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
                        guard_lhs_null=False,
                        guard_rhs_null=False,
                    )
                )
            )
            local_subquery_seen[0] = True
        elif isinstance(child, tuple) and len(child) == 2:
            key, val = child
            w_atom, h_atom, q_atom, reason = _build_atom_filter(
                schema,
                key,
                val,
                required_joins,
                annotations,
                child_negated,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=child_cur_negated,
                allow_having=promote_where_to_having_cols is not None,
            )
            if reason is not None:
                return None, None, None, reason, False
            if w_atom is not None:
                where_children.append(w_atom)
                if isinstance(val, (QuerySet, Subquery)):
                    local_subquery_seen[0] = True
            if h_atom is not None:
                if merge_having_into_where:
                    where_children.append(h_atom)
                else:
                    having_children.append(h_atom)
            if q_atom is not None:
                qualify_children.append(q_atom)
        else:
            w_sub, h_sub, q_sub, reason, is_empty = _build_positional_filter_expr(
                schema,
                child,
                required_joins,
                annotations,
                child_negated,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                subquery_seen=local_subquery_seen,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=child_cur_negated,
            )
            if reason is not None:
                return None, None, None, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_children.append(w_sub)
                if h_sub is not None:
                    if merge_having_into_where:
                        where_children.append(h_sub)
                    else:
                        having_children.append(h_sub)
                if q_sub is not None:
                    qualify_children.append(q_sub)

    if subquery_seen is not None and local_subquery_seen[0]:
        subquery_seen[0] = True

    if (
        q_obj.connector == Q.XOR
        and required_joins
        and (child_cur_negated or any(isinstance(child, Q) for child in q_obj.children))
    ):
        return None, None, None, "has_joins_or_relations", False

    if not where_children and not having_children and not qualify_children:
        return None, None, None, None, True

    non_empty_buckets = (
        int(bool(where_children)) + int(bool(having_children)) + int(bool(qualify_children))
    )
    if non_empty_buckets > 1:
        if where_children and qualify_children and not having_children:
            if couple_qualify:
                if (
                    local_subquery_seen[0]
                    or set(required_joins) != joins_before
                    or not _project_qualify_columns(q_obj, where_children, annotations, qualify_refs)
                ):
                    return None, None, None, "has_annotations_or_expressions", False
                qualify_children = where_children + qualify_children
                where_children = []
            combined_w = _combine_filters(where_children, q_obj.connector) if where_children else None
            combined_q = _combine_filters(qualify_children, q_obj.connector)
            if q_obj.negated:
                if combined_w is not None:
                    combined_w = NativeFilter.negate(combined_w)
                combined_q = NativeFilter.negate(combined_q)
            return combined_w, None, combined_q, None, False
        if (
            must_couple
            and where_children
            and having_children
            and not qualify_children
            and promote_where_to_having_cols is not None
            and not local_subquery_seen[0]
            and set(required_joins) == joins_before
            and all(
                ref[0] is None or ref in promote_where_to_having_cols
                for w in where_children
                for ref in w.ungrouped_col_refs()
            )
        ):
            combined_h = _combine_filters(where_children + having_children, q_obj.connector)
            if q_obj.negated:
                combined_h = NativeFilter.negate(combined_h)
            return None, combined_h, None, None, False
        if must_couple:
            return None, None, None, "has_annotations_or_expressions", False
        return (
            _combine_filters(where_children, Q.AND) if where_children else None,
            _combine_filters(having_children, Q.AND) if having_children else None,
            _combine_filters(qualify_children, Q.AND) if qualify_children else None,
            None,
            False,
        )

    if where_children:
        combined = _combine_filters(where_children, q_obj.connector)
        if q_obj.negated:
            combined = NativeFilter.negate(combined)
        return combined, None, None, None, False

    if having_children:
        combined_h = _combine_filters(having_children, q_obj.connector)
        if q_obj.negated:
            combined_h = NativeFilter.negate(combined_h)
        return None, combined_h, None, None, False

    combined_q = _combine_filters(qualify_children, q_obj.connector)
    if q_obj.negated:
        combined_q = NativeFilter.negate(combined_q)
    return None, None, combined_q, None, False


def _build_positional_filter_expr(
    schema: ModelNativeSchema,
    expr: Any,
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
    outer_ctx: OuterRefContext | None,
    negated_mv_roots: set[str] | None,
    allow_antijoin: bool,
    *,
    subquery_dbs: set[str] | None = None,
    for_join_on: bool = False,
    qualify_refs: dict[str, NativeExpr] | None = None,
    merge_having_into_where: bool = False,
    promote_where_to_having_cols: frozenset[tuple[str | None, str]] | None = None,
    subquery_seen: list[bool] | None = None,
    sticky_multi_valued_joins: frozenset[str] = frozenset(),
    allow_split_mv: bool = False,
    current_negated: bool = False,
) -> tuple[NativeFilter | None, NativeFilter | None, NativeFilter | None, str | None, bool]:
    et = type(expr)
    if et is Value:
        if type(expr.value) is bool:
            return (
                NativeFilter.expr_cmp(
                    NativeExpr.lit(expr.value),
                    "exact",
                    NativeExpr.lit(True),
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                ),
                None,
                None,
                None,
                False,
            )
        return None, None, None, "has_annotations_or_expressions", False

    if et is ExpressionWrapper:
        out_field = _get_explicit_output_field(expr)
        if out_field is None or _output_field_value_kind(out_field) != "bool":
            return None, None, None, "has_annotations_or_expressions", False
        inner = expr.expression
        if type(inner) is Q:
            return _build_q_filter(
                schema,
                inner,
                required_joins,
                annotations,
                under_negation,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                subquery_seen=subquery_seen,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=current_negated,
            )
        return _build_positional_filter_expr(
            schema,
            inner,
            required_joins,
            annotations,
            under_negation,
            existing_multi_valued_joins,
            outer_ctx,
            negated_mv_roots,
            allow_antijoin,
            subquery_dbs=subquery_dbs,
            for_join_on=for_join_on,
            qualify_refs=qualify_refs,
            merge_having_into_where=merge_having_into_where,
            promote_where_to_having_cols=promote_where_to_having_cols,
            subquery_seen=subquery_seen,
            sticky_multi_valued_joins=sticky_multi_valued_joins,
            allow_split_mv=allow_split_mv,
            current_negated=current_negated,
        )

    if et is NegatedExpression:
        w_sub, h_sub, q_sub, reason, is_empty = _build_positional_filter_expr(
            schema,
            expr.expression,
            required_joins,
            annotations,
            True,
            existing_multi_valued_joins,
            outer_ctx,
            negated_mv_roots,
            allow_antijoin,
            subquery_dbs=subquery_dbs,
            for_join_on=for_join_on,
            qualify_refs=qualify_refs,
            merge_having_into_where=merge_having_into_where,
            promote_where_to_having_cols=promote_where_to_having_cols,
            subquery_seen=subquery_seen,
            sticky_multi_valued_joins=sticky_multi_valued_joins,
            allow_split_mv=allow_split_mv,
            current_negated=(not current_negated),
        )
        if reason is not None or is_empty:
            return None, None, None, reason or "has_annotations_or_expressions", False
        if w_sub is not None and h_sub is None and q_sub is None:
            return NativeFilter.negate(w_sub), None, None, None, False
        if h_sub is not None and w_sub is None and q_sub is None:
            return None, NativeFilter.negate(h_sub), None, None, False
        return None, None, None, "has_annotations_or_expressions", False

    if et in _TUPLE_CMP_LOOKUP_MAP or et is _TupleIn or et is _TupleIsNull:
        wf, reason = build_tuple_lookup_filter(
            sys.modules[__name__],
            schema,
            expr,
            required_joins,
            under_negation,
            filtered_relations=_get_active_filtered_relations(None),
        )
        if reason is not None or wf is None:
            return None, None, None, reason or "has_annotations_or_expressions", False
        return wf, None, None, None, False

    if isinstance(expr, Lookup):
        wf, reason = build_standard_lookup_filter(
            sys.modules[__name__],
            schema,
            expr,
            annotations,
            required_joins,
            under_negation,
            outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_multi_valued=for_join_on,
        )
        if reason is not None or wf is None:
            return None, None, None, reason or "has_annotations_or_expressions", False
        return wf, None, None, None, False

    if et in (RawSQL, Case, F):
        expr_joins: dict[str, JoinEdge] = {}
        expr_meta, reason = build_native_scalar_expr(
            schema,
            expr,
            annotations,
            expr_joins,
            allow_other_col=False,
            allow_multi_valued=for_join_on,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=False,
            filter_annotations=annotations,
        )
        if (
            reason is not None
            or expr_meta is None
            or expr_meta.value_kind != "bool"
            or expr_meta.contains_window
            or expr_meta.contains_agg
        ):
            return None, None, None, reason or "has_annotations_or_expressions", False
        if not for_join_on and any(e.is_multi_valued for e in expr_joins.values()):
            return None, None, None, "has_joins_or_relations", False
        _record_edges(required_joins, list(expr_joins.values()))
        if subquery_seen is not None and et is Case:
            subquery_seen[0] = True
        wf = NativeFilter.expr_cmp(
            expr_meta.native_expr,
            "exact",
            NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
            guard_lhs_null=False,
            guard_rhs_null=False,
        )
        return wf, None, None, None, False

    return None, None, None, "has_annotations_or_expressions", False


def build_native_filter(
    schema: ModelNativeSchema,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    annotations: dict[str, AnnotationMeta] | None = None,
    under_negation: bool = False,
    existing_multi_valued_joins: frozenset[str] = frozenset(),
    outer_ctx: OuterRefContext | None = None,
    allow_antijoin: bool = True,
    subquery_dbs: set[str] | None = None,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
    for_join_on: bool = False,
    qualify_out: list[tuple[NativeFilter, dict[str, NativeExpr]]] | None = None,
    merge_having_into_where: bool = False,
    promote_where_to_having_cols: frozenset[tuple[str | None, str]] | None = None,
    sticky_multi_valued_joins: frozenset[str] = frozenset(),
    allow_split_mv: bool = False,
) -> tuple[
    NativeFilter | None,
    NativeFilter | None,
    dict[str, JoinEdge],
    str | None,
    bool,
]:
    if filtered_relations or (
        filtered_relations is not None and getattr(_FR_TLS, "current", None) is not None
    ):
        prev_fr = getattr(_FR_TLS, "current", None)
        _FR_TLS.current = filtered_relations or None
        try:
            return build_native_filter(
                schema,
                args,
                kwargs,
                annotations=annotations,
                under_negation=under_negation,
                existing_multi_valued_joins=existing_multi_valued_joins,
                outer_ctx=outer_ctx,
                allow_antijoin=allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_out=qualify_out,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
            )
        finally:
            _FR_TLS.current = prev_fr

    ann_map = annotations or {}
    where_parts: list[NativeFilter] = []
    having_parts: list[NativeFilter] = []
    qualify_parts: list[NativeFilter] = []
    qualify_refs: dict[str, NativeExpr] | None = {} if qualify_out is not None else None
    required_joins: dict[str, JoinEdge] = {}
    negated_mv_roots: set[str] = set()
    local_subquery_seen = [False]

    for arg in args:
        if isinstance(arg, Q):
            w_sub, h_sub, q_sub, reason, is_empty = _build_q_filter(
                schema,
                arg,
                required_joins,
                ann_map,
                under_negation,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                force_having_on_mixed=under_negation,
                force_qualify_on_mixed=under_negation,
                subquery_seen=local_subquery_seen,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=under_negation,
            )
            if reason is not None:
                return None, None, {}, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_parts.append(w_sub)
                if h_sub is not None:
                    if merge_having_into_where:
                        where_parts.append(h_sub)
                    else:
                        having_parts.append(h_sub)
                if q_sub is not None:
                    qualify_parts.append(q_sub)
        elif type(arg) is Exists:
            sub_plan, _, reason = build_native_subquery_plan(
                arg,
                schema,
                ann_map,
                required_joins,
                for_exists=True,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None:
                return None, None, {}, reason or "has_annotations_or_expressions", False
            where_parts.append(NativeFilter.exists(sub_plan))
            local_subquery_seen[0] = True
        elif type(arg) is NegatedExpression and type(arg.expression) is Exists:
            sub_plan, _, reason = build_native_subquery_plan(
                arg.expression,
                schema,
                ann_map,
                required_joins,
                for_exists=True,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None:
                return None, None, {}, reason or "has_annotations_or_expressions", False
            where_parts.append(NativeFilter.negate(NativeFilter.exists(sub_plan)))
            local_subquery_seen[0] = True
        elif type(arg) is Subquery:
            sub_plan, column, reason = build_native_subquery_plan(
                arg,
                schema,
                ann_map,
                required_joins,
                for_exists=False,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None or column is None or column.value_kind != "bool":
                return None, None, {}, reason or "has_annotations_or_expressions", False
            where_parts.append(
                NativeFilter.expr_cmp(
                    NativeExpr.subquery(sub_plan),
                    "exact",
                    NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                )
            )
            local_subquery_seen[0] = True
        elif type(arg) is NegatedExpression and type(arg.expression) is Subquery:
            sub_plan, column, reason = build_native_subquery_plan(
                arg.expression,
                schema,
                ann_map,
                required_joins,
                for_exists=False,
                for_in=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or sub_plan is None or column is None or column.value_kind != "bool":
                return None, None, {}, reason or "has_annotations_or_expressions", False
            where_parts.append(
                NativeFilter.negate(
                    NativeFilter.expr_cmp(
                        NativeExpr.subquery(sub_plan),
                        "exact",
                        NativeExpr.pg_type_cast(NativeExpr.lit(True), "boolean"),
                        guard_lhs_null=False,
                        guard_rhs_null=False,
                    )
                )
            )
            local_subquery_seen[0] = True
        else:
            w_sub, h_sub, q_sub, reason, is_empty = _build_positional_filter_expr(
                schema,
                arg,
                required_joins,
                ann_map,
                under_negation,
                existing_multi_valued_joins,
                outer_ctx,
                negated_mv_roots,
                allow_antijoin,
                subquery_dbs=subquery_dbs,
                for_join_on=for_join_on,
                qualify_refs=qualify_refs,
                merge_having_into_where=merge_having_into_where,
                promote_where_to_having_cols=promote_where_to_having_cols,
                subquery_seen=local_subquery_seen,
                sticky_multi_valued_joins=sticky_multi_valued_joins,
                allow_split_mv=allow_split_mv,
                current_negated=under_negation,
            )
            if reason is not None:
                return None, None, {}, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_parts.append(w_sub)
                if h_sub is not None:
                    if merge_having_into_where:
                        where_parts.append(h_sub)
                    else:
                        having_parts.append(h_sub)
                if q_sub is not None:
                    qualify_parts.append(q_sub)

    keyword_items = sorted(kwargs.items()) if len(kwargs) > 1 else kwargs.items()
    for key, val in keyword_items:
        w_atom, h_atom, q_atom, reason = _build_atom_filter(
            schema,
            key,
            val,
            required_joins,
            ann_map,
            under_negation,
            existing_multi_valued_joins,
            outer_ctx,
            negated_mv_roots,
            allow_antijoin,
            subquery_dbs=subquery_dbs,
            for_join_on=for_join_on,
            qualify_refs=qualify_refs,
            sticky_multi_valued_joins=sticky_multi_valued_joins,
            allow_split_mv=allow_split_mv,
            allow_having=promote_where_to_having_cols is not None,
        )
        if reason is not None:
            return None, None, {}, reason, False
        if w_atom is not None:
            where_parts.append(w_atom)
            if isinstance(val, (QuerySet, Subquery)):
                local_subquery_seen[0] = True
        if h_atom is not None:
            if merge_having_into_where:
                where_parts.append(h_atom)
            else:
                having_parts.append(h_atom)
        if q_atom is not None:
            qualify_parts.append(q_atom)

    if negated_mv_roots and any(k in required_joins for k in negated_mv_roots):
        return None, None, {}, "has_joins_or_relations", False

    if not where_parts and not having_parts and not qualify_parts:
        return None, None, {}, None, True

    active_buckets = (
        int(bool(where_parts)) + int(bool(having_parts)) + int(bool(qualify_parts))
    )
    if under_negation and active_buckets > 1:
        if (
            where_parts
            and having_parts
            and not qualify_parts
            and promote_where_to_having_cols is not None
            and not local_subquery_seen[0]
            and not required_joins
            and all(
                ref[0] is None or ref in promote_where_to_having_cols
                for w in where_parts
                for ref in w.ungrouped_col_refs()
            )
        ):
            having_parts = where_parts + having_parts
            where_parts = []
        elif (
            where_parts
            and qualify_parts
            and not having_parts
            and not local_subquery_seen[0]
            and not required_joins
            and _project_qualify_columns(Q(*args, **kwargs), where_parts, ann_map, qualify_refs)
        ):
            qualify_parts = where_parts + qualify_parts
            where_parts = []
        else:
            return None, None, {}, "has_annotations_or_expressions", False

    if qualify_parts and qualify_out is not None and qualify_refs is not None:
        qualify_out.append((_combine_filters(qualify_parts, Q.AND), qualify_refs))

    combined_w = _combine_filters(where_parts, Q.AND) if where_parts else None
    combined_h = _combine_filters(having_parts, Q.AND) if having_parts else None
    return combined_w, combined_h, required_joins, None, False


def _requires_django_aggregate_ordering(
    item: Any,
    expr: ScalarExprMeta,
    grouped_columns: set[tuple[str | None, str]] | None,
) -> bool:
    if getattr(item, "contains_aggregate", False):
        return True
    for ref in expr.ungrouped_col_refs:
        if grouped_columns is None or ref not in grouped_columns:
            return True
    return False


def _append_fk_ordering(
    fk: ForwardFkSpec,
    prefix: str | None,
    descending: bool,
    selected: bool,
    items: list[tuple[str, Any, bool]],
    required_joins: dict[str, JoinEdge],
    *,
    path_is_left: bool = False,
) -> bool:
    parent = resolve_mti_join_key(prefix, fk.parent_join_key)
    if selected:
        items.append(("col", (parent, fk.fk_col), descending))
        return True
    target = get_native_schema(fk.target_model)
    if (
        target is None
        or not can_join_mti_target(target, fk.target_join_col)
        or target.has_unsupported_default_ordering
    ):
        return False
    if not target.default_ordering:
        items.append(("col", (parent, fk.fk_col), descending))
        return True
    key = f"{prefix}__{fk.fk_name}" if prefix else fk.fk_name
    edge = JoinEdge(
        join_key=key,
        parent_join_key=parent,
        left_col=fk.fk_col,
        target_schema=target,
        right_col=fk.target_join_col,
        nullable=fk.nullable,
        is_multi_valued=False,
        cache_name=fk.fk_name,
        reverse_cache_name=fk.reverse_cache_name,
    )
    ordering: list[tuple[str | None, str, bool]] = []
    _chain_target_ordering(
        key, edge, target, descending, required_joins, ordering, path_is_left=path_is_left
    )
    for index, (jk, col, desc) in enumerate(ordering):
        if index in target.order_by_expressions:
            items.append(("fixed_col", (jk, col), desc, target.order_by_expressions[index]))
        else:
            items.append(("col", (jk, col), desc))
    return True


def _selected_order_expression(
    expr: Any,
    annotations: dict[str, AnnotationMeta],
    selected_fields: tuple[str, ...],
    distinct_on: bool,
) -> Any:
    if not annotations or not isinstance(expr, BaseExpression):
        return expr
    names = selected_fields or annotations
    ordered_names = names if distinct_on and django.VERSION >= (6, 1, 1) else reversed(names)
    for name in ordered_names:
        ann = annotations.get(name)
        if ann and ann.selected and ann.order_source is not None and ann.order_source == expr:
            return F(name)
    return expr


def _literal_order_target(
    inner: Any, annotations: dict[str, AnnotationMeta]
) -> tuple[str, Any] | None:
    if type(inner) is Value:
        literal = inner
        selected = next(
            (ann for ann in annotations.values() if ann.selected and ann.literal == literal),
            None,
        )
    elif type(inner) is F and inner.name in annotations:
        ann = annotations[inner.name]
        literal = ann.literal
        selected = ann if ann.selected else None
    else:
        return None
    if literal is None:
        return None
    if selected is not None and selected.scalar is not None:
        return "expr", selected.scalar.native_expr
    if literal.value is None:
        return "literal", None
    return "literal", DeferredDbPrep(literal.output_field, literal.value, "order_by")


def selected_join_columns(
    keys: tuple[str, ...],
    items: tuple[tuple[str, Any], ...],
    packs: tuple[tuple[str, int | tuple[int, ...]], ...] | None = None,
) -> dict[str, tuple[str, str]]:
    if packs is None:
        pairs = zip(keys, items, strict=True)
    else:
        pairs = ((name, items[index]) for name, index in packs if isinstance(index, int))
    return {name: ref for name, (kind, ref) in pairs if kind == "col" and ref[0] is not None}


def build_native_order_by(
    schema: ModelNativeSchema,
    field_names: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta] | None = None,
    selected_agg_aliases: frozenset[str] = frozenset(),
    outer_ctx: OuterRefContext | None = None,
    subquery_dbs: set[str] | None = None,
    allowed_grouped_expr_aliases: frozenset[str] | None = None,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
    grouped_columns: set[tuple[str | None, str]] | None = None,
    selected_fields: tuple[str, ...] = (),
    selected_columns: dict[str, tuple[str, str]] | None = None,
    distinct_on: bool = False,
) -> tuple[
    list[tuple[str, Any, bool]] | None,
    dict[str, JoinEdge],
    str | None,
    bool,
]:
    if filtered_relations or (
        filtered_relations is not None and getattr(_FR_TLS, "current", None) is not None
    ):
        prev_fr = getattr(_FR_TLS, "current", None)
        _FR_TLS.current = filtered_relations or None
        try:
            return build_native_order_by(
                schema,
                field_names,
                annotations=annotations,
                selected_agg_aliases=selected_agg_aliases,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allowed_grouped_expr_aliases=allowed_grouped_expr_aliases,
                grouped_columns=grouped_columns,
                selected_fields=selected_fields,
                selected_columns=selected_columns,
                distinct_on=distinct_on,
            )
        finally:
            _FR_TLS.current = prev_fr

    active_fr = getattr(_FR_TLS, "current", None)
    ann_map = annotations or {}
    allow_agg_in_order = any(a.is_agg for a in ann_map.values())
    items: list[tuple[str, Any, bool]] = []
    required_joins: dict[str, JoinEdge] = {}
    has_non_col = False

    for item in field_names:
        source = item.expression if type(item) is OrderBy else item
        if type(source) is not str and type(source) is not F and has_typed_literal(item):
            return None, {}, "has_annotations_or_expressions", False
        literal = item if type(item) is Value else None
        if ann_map and isinstance(item, str):
            ann = ann_map.get(item.removeprefix("-"))
            if ann is not None and not ann.selected:
                literal = ann.literal
        if literal is not None:
            field = literal._output_field_or_none
            if isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
                if _resolve_cast_target(field) is None:
                    return None, {}, "numeric_literal_ordering", False
                cast = Cast(literal, field)
                item = cast.desc() if isinstance(item, str) and item.startswith("-") else cast
        if ann_map and isinstance(item, BaseExpression) and not isinstance(item, OrderBy):
            item = _selected_order_expression(item, ann_map, selected_fields, distinct_on)
        if type(item) is F and item.name in ann_map and ann_map[item.name].literal is not None:
            item = item.asc()
        if isinstance(item, OrderBy):
            if item.nulls_first is True:
                nulls_first: bool | None = True
            elif item.nulls_last is True:
                nulls_first = False
            elif item.nulls_first is None and item.nulls_last is None:
                nulls_first = None
            else:
                return None, {}, "has_annotations_or_expressions", False
            inner = _selected_order_expression(item.expression, ann_map, selected_fields, distinct_on)
            desc = bool(item.descending)
            if selected_columns and type(inner) is F and inner.name in selected_columns:
                if nulls_first is None:
                    items.append(("col", selected_columns[inner.name], desc))
                else:
                    items.append(("col", selected_columns[inner.name], desc, nulls_first))
                    has_non_col = True
                continue
            if schema.is_composite_pk and type(inner) is F and inner.name == "pk":
                for pks in schema.pk_specs:
                    if nulls_first is None:
                        items.append(("col", (pks.parent_join_key, pks.column), desc))
                    else:
                        items.append(("col", (pks.parent_join_key, pks.column), desc, nulls_first))
                        has_non_col = True
                continue
            if type(inner) is F and inner.name in ann_map and ann_map[inner.name].is_agg:
                agg_ann = ann_map[inner.name]
                if inner.name in selected_agg_aliases:
                    items.append(
                        ("alias", inner.name, desc)
                        if nulls_first is None
                        else ("alias", inner.name, desc, nulls_first)
                    )
                elif agg_ann.agg is not None:
                    items.append(
                        ("agg", agg_ann.agg.native_agg, desc)
                        if nulls_first is None
                        else ("agg", agg_ann.agg.native_agg, desc, nulls_first)
                    )
                elif agg_ann.scalar is not None:
                    items.append(
                        ("expr", agg_ann.scalar.native_expr, desc)
                        if nulls_first is None
                        else ("expr", agg_ann.scalar.native_expr, desc, nulls_first)
                    )
                else:
                    return None, {}, "has_annotations_or_expressions", False
                has_non_col = True
                continue
            expr_meta, reason = build_native_scalar_expr(
                schema,
                inner,
                ann_map,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=True,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_agg_in_order,
                filter_annotations=ann_map,
            )
            if reason is not None or expr_meta is None:
                return None, {}, reason or "has_annotations_or_expressions", False
            if expr_meta.contains_agg and _requires_django_aggregate_ordering(
                item, expr_meta, grouped_columns
            ):
                return None, {}, "has_annotations_or_expressions", False
            if expr_meta.is_literal:
                target = _literal_order_target(inner, ann_map)
                if target is not None:
                    items.append((*target, desc, nulls_first))
                    has_non_col = True
                    continue
            if expr_meta.col_ref is not None:
                if nulls_first is None:
                    items.append(("col", expr_meta.col_ref, desc))
                else:
                    items.append(("col", expr_meta.col_ref, desc, nulls_first))
                    has_non_col = True
            else:
                if (
                    allowed_grouped_expr_aliases is not None
                    and not expr_meta.contains_agg
                    and not expr_meta.is_literal
                    and not (type(inner) is F and inner.name in allowed_grouped_expr_aliases)
                    and not expr_meta.native_expr.can_group_ordering()
                ):
                    return None, {}, "has_annotations_or_expressions", False
                items.append(
                    ("expr", expr_meta.native_expr, desc)
                    if nulls_first is None
                    else ("expr", expr_meta.native_expr, desc, nulls_first)
                )
                has_non_col = True
            continue

        if type(item) is F:
            if selected_columns and item.name in selected_columns:
                items.append(("col", selected_columns[item.name], False))
                continue
            if schema.is_composite_pk and item.name == "pk":
                for pks in schema.pk_specs:
                    items.append(("col", (pks.parent_join_key, pks.column), False))
                continue
            if item.name in ann_map and ann_map[item.name].is_agg:
                agg_ann = ann_map[item.name]
                if item.name in selected_agg_aliases:
                    items.append(("alias", item.name, False))
                elif agg_ann.agg is not None:
                    items.append(("agg", agg_ann.agg.native_agg, False))
                elif agg_ann.scalar is not None:
                    items.append(("expr", agg_ann.scalar.native_expr, False))
                else:
                    return None, {}, "has_annotations_or_expressions", False
                has_non_col = True
                continue
            expr_meta, reason = build_native_scalar_expr(
                schema,
                item,
                ann_map,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=True,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if reason is not None or expr_meta is None:
                return None, {}, reason or "has_annotations_or_expressions", False
            if expr_meta.col_ref is not None:
                items.append(("col", expr_meta.col_ref, False))
            else:
                if (
                    allowed_grouped_expr_aliases is not None
                    and not expr_meta.contains_agg
                    and not expr_meta.is_literal
                    and item.name not in allowed_grouped_expr_aliases
                    and not expr_meta.native_expr.can_group_ordering()
                ):
                    return None, {}, "has_annotations_or_expressions", False
                items.append(("expr", expr_meta.native_expr, False))
                has_non_col = True
            continue

        if isinstance(item, str) and item == "?":
            item = Random()
        if isinstance(item, (BaseExpression, Combinable)):
            expr_meta, reason = build_native_scalar_expr(
                schema,
                item,
                ann_map,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=True,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_agg_in_order,
                filter_annotations=ann_map,
            )
            if reason is not None or expr_meta is None:
                return None, {}, reason or "has_annotations_or_expressions", False
            if expr_meta.contains_agg and _requires_django_aggregate_ordering(
                item, expr_meta, grouped_columns
            ):
                return None, {}, "has_annotations_or_expressions", False
            if expr_meta.col_ref is not None:
                items.append(("col", expr_meta.col_ref, False))
            else:
                if (
                    allowed_grouped_expr_aliases is not None
                    and not expr_meta.contains_agg
                    and not expr_meta.is_literal
                    and not expr_meta.native_expr.can_group_ordering()
                ):
                    return None, {}, "has_annotations_or_expressions", False
                items.append(("expr", expr_meta.native_expr, False))
                has_non_col = True
            continue

        if not isinstance(item, str):
            return None, {}, "has_annotations_or_expressions", False
        descending = item.startswith("-")
        raw = item[1:] if descending else item

        if selected_columns and raw in selected_columns:
            items.append(("col", selected_columns[raw], descending))
            continue
        if raw in ann_map:
            ann = ann_map[raw]
            if ann.scalar is not None and ann.scalar.is_empty_subquery:
                return None, {}, "has_annotations_or_expressions", False
            if ann.is_agg:
                if raw in selected_agg_aliases:
                    items.append(("alias", raw, descending))
                elif ann.agg is not None:
                    items.append(("agg", ann.agg.native_agg, descending))
                elif ann.scalar is not None:
                    items.append(("expr", ann.scalar.native_expr, descending))
                else:
                    return None, {}, "has_annotations_or_expressions", False
                has_non_col = True
                continue
            if ann.scalar is not None:
                if ann.scalar.col_ref is not None:
                    items.append(("col", ann.scalar.col_ref, descending))
                else:
                    if (
                        allowed_grouped_expr_aliases is not None
                        and not ann.scalar.is_literal
                        and raw not in allowed_grouped_expr_aliases
                        and not ann.scalar.native_expr.can_group_ordering()
                    ):
                        return None, {}, "has_annotations_or_expressions", False
                    items.append(("expr", ann.scalar.native_expr, descending))
                    has_non_col = True
                continue

        if "__" in raw:
            parts = raw.split("__")
            if len(parts) == 2:
                fk_shortcut = schema.forward_fks_by_name.get(parts[0])
                if fk_shortcut is not None:
                    t_schema = get_native_schema(fk_shortcut.target_model)
                    if t_schema is not None:
                        t_spec = t_schema.fields_by_lookup_name.get(parts[1])
                        if t_spec is not None and t_spec.column == fk_shortcut.target_join_col:
                            items.append(("col", (fk_shortcut.parent_join_key, fk_shortcut.fk_col), descending))
                            continue
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
            ):
                target_field_name = parts[-1]
                nested_fk = target_schema.forward_fks_by_name.get(target_field_name)
                if nested_fk is not None:
                    _record_edges(required_joins, edges)
                    if not _append_fk_ordering(
                        nested_fk, join_key, descending, raw in selected_fields, items,
                        required_joins, path_is_left=any(edge.nullable for edge in edges),
                    ):
                        return None, {}, "has_joins_or_relations", False
                    continue
                target_spec = target_schema.fields_by_lookup_name.get(target_field_name)
                if target_spec is not None and not (
                    target_spec.is_foreign_key and target_field_name == target_spec.name
                ):
                    edges, join_key, target_spec = _trim_projected_column(
                        schema, edges, join_key, target_spec
                    )
                    _record_edges(required_joins, edges)
                    items.append(
                        (
                            "col",
                            (resolve_mti_join_key(join_key, target_spec.parent_join_key), target_spec.column),
                            descending,
                        )
                    )
                    continue
            j_spec, j_col_ref, j_path, j_reason = _resolve_json_col_and_prefix(
                schema,
                raw,
                ann_map,
                required_joins,
                allow_multi_valued=True,
                active_fr=active_fr,
                require_path=True,
            )
            if j_reason is None and j_spec is not None and j_col_ref is not None and j_path:
                if allowed_grouped_expr_aliases is not None:
                    return None, {}, "has_annotations_or_expressions", False
                j_meta = _make_json_extract_meta(j_spec, j_col_ref, j_path, False)
                items.append(("expr", j_meta.native_expr, descending))
                has_non_col = True
                continue
            if parts[0] in ann_map and len(parts) >= 2 and all(parts[1:]):
                j_ann = ann_map[parts[0]]
                if (
                    not j_ann.is_agg
                    and j_ann.scalar is not None
                    and not j_ann.scalar.contains_window
                    and j_ann.scalar.value_kind == "json"
                    and allowed_grouped_expr_aliases is None
                ):
                    j_meta = build_json_expr_extract_meta(
                        sys.modules[__name__], j_ann.scalar, parts[1:]
                    )
                    items.append(("expr", j_meta.native_expr, descending))
                    has_non_col = True
                    continue
            return None, {}, reason or "has_joins_or_relations", False

        fo_ord_spec = schema.forward_foreign_objects_by_name.get(raw)
        if fo_ord_spec is not None:
            for sp in fo_ord_spec.from_specs:
                items.append(("col", (sp.parent_join_key, sp.column), descending))
            continue

        fk_spec = schema.forward_fks_by_name.get(raw)
        if fk_spec is not None:
            if not _append_fk_ordering(
                fk_spec, None, descending, raw in selected_fields, items, required_joins
            ):
                return None, {}, "has_joins_or_relations", False
            continue

        if schema.is_composite_pk and raw == "pk":
            for pks in schema.pk_specs:
                items.append(("col", (pks.parent_join_key, pks.column), descending))
            continue

        spec = schema.fields_by_lookup_name.get(raw)
        if spec is None:
            return None, {}, "has_joins_or_relations", False
        items.append(("col", (spec.parent_join_key, spec.column), descending))

    if required_joins and not has_non_col:
        has_non_col = any(item[0] == "fixed_col" for item in items)
    return items, required_joins, None, has_non_col


def build_native_distinct_fields(
    schema: ModelNativeSchema,
    field_names: tuple[Any, ...],
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
    annotations: dict[str, AnnotationMeta] | None = None,
) -> tuple[list[tuple[str, Any]] | None, dict[str, JoinEdge], str | None]:
    active_fr = _get_active_filtered_relations(filtered_relations)
    ann_map = annotations or {}
    targets: list[tuple[str, Any]] = []
    required_joins: dict[str, JoinEdge] = {}
    for item in field_names:
        if not isinstance(item, str) or not item:
            return None, {}, "distinct_on_fields"
        if item in ann_map:
            ann = ann_map[item]
            if ann.is_agg or ann.scalar is None or ann.scalar.contains_window:
                return None, {}, "distinct_on_fields"
            if ann.scalar.col_ref is not None:
                targets.append(("col", ann.scalar.col_ref))
                continue
            if ann.selected:
                targets.append(("alias", item))
                continue
            return None, {}, "distinct_on_fields"
        if "__" in item:
            parts = item.split("__")
            if len(parts) == 2:
                fk_shortcut = schema.forward_fks_by_name.get(parts[0])
                if fk_shortcut is not None:
                    t_schema = get_native_schema(fk_shortcut.target_model)
                    if t_schema is not None:
                        t_spec = t_schema.fields_by_lookup_name.get(parts[1])
                        if t_spec is not None and t_spec.column == fk_shortcut.target_join_col:
                            targets.append(("col", (fk_shortcut.parent_join_key, fk_shortcut.fk_col)))
                            continue
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if reason is not None or edges is None or target_schema is None or join_key is None:
                return None, {}, "distinct_on_fields"
            target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
            if target_spec is None:
                return None, {}, "distinct_on_fields"
            edges, join_key, target_spec = _trim_projected_column(
                schema, edges, join_key, target_spec
            )
            _record_edges(required_joins, edges)
            targets.append(
                ("col", (resolve_mti_join_key(join_key, target_spec.parent_join_key), target_spec.column))
            )
            continue
        spec = schema.fields_by_lookup_name.get(item)
        if spec is None:
            return None, {}, "distinct_on_fields"
        targets.append(("col", (spec.parent_join_key, spec.column)))
    return targets, required_joins, None


def build_native_select_fields(
    schema: ModelNativeSchema,
    fields: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta] | None = None,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
) -> tuple[
    tuple[str, ...] | None,
    tuple[tuple[str, Any], ...] | None,
    dict[str, JoinEdge],
    str | None,
]:
    active_fr = _get_active_filtered_relations(filtered_relations)
    ann_map = annotations or {}
    if not fields:
        out_keys = list(schema.attnames)
        out_items: list[tuple[str, Any]] = [("col", ref) for ref in schema.select_refs]
        for alias, ann in ann_map.items():
            if not ann.selected:
                continue
            if ann.is_agg and ann.agg is not None:
                out_keys.append(alias)
                out_items.append(("agg", ann.agg))
            elif ann.scalar is not None:
                out_keys.append(alias)
                out_items.append(("expr", (alias, ann.scalar)))
        return tuple(out_keys), tuple(out_items), {}, None

    out_keys = []
    out_items = []
    required_joins: dict[str, JoinEdge] = {}

    for item in fields:
        if not isinstance(item, str):
            return None, None, {}, "has_annotations_or_expressions"
        if item in ann_map:
            ann = ann_map[item]
            if not ann.selected:
                return None, None, {}, "has_annotations_or_expressions"
            if ann.is_agg and ann.agg is not None:
                out_keys.append(item)
                out_items.append(("agg", ann.agg))
                continue
            if ann.scalar is not None:
                out_keys.append(item)
                out_items.append(("expr", (item, ann.scalar)))
                continue

        if "__" in item:
            parts = item.split("__")
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
            ):
                target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
                if target_spec is not None:
                    edges, join_key, target_spec = _trim_projected_column(
                        schema, edges, join_key, target_spec
                    )
                    _record_edges(required_joins, edges)
                    out_keys.append(item)
                    out_items.append(
                        (
                            "col",
                            (
                                resolve_mti_join_key(join_key, target_spec.parent_join_key),
                                target_spec.column,
                            ),
                        )
                    )
                    continue
            edges_rel, target_schema_rel, join_key_rel, _, reason_rel = resolve_join_path(
                schema,
                parts,
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason_rel is None
                and edges_rel is not None
                and target_schema_rel is not None
                and join_key_rel is not None
                and not target_schema_rel.is_composite_pk
                and not isinstance(edges_rel[-1], MultiColJoinEdge)
            ):
                trimmed_edges, eff_jk, value_spec = _relation_value_column(
                    edges_rel, target_schema_rel, join_key_rel
                )
                eff_col = value_spec.column
                _record_edges(required_joins, trimmed_edges)
                out_keys.append(item)
                out_items.append(("col", (eff_jk, eff_col)))
                continue
            if not FORBIDDEN_ALIAS_PATTERN.search(item) and "%" not in item:
                j_spec, j_col_ref, j_path, j_reason = _resolve_json_col_and_prefix(
                    schema,
                    item,
                    ann_map,
                    required_joins,
                    allow_multi_valued=True,
                    active_fr=active_fr,
                    require_path=True,
                )
                if j_reason is None and j_spec is not None and j_col_ref is not None and j_path:
                    j_meta = _make_json_extract_meta(j_spec, j_col_ref, j_path, False)
                    out_keys.append(item)
                    out_items.append(("expr", (item, j_meta)))
                    continue
                tf_base = schema.fields_by_lookup_name.get(parts[0])
                if tf_base is not None and not tf_base.is_foreign_key:
                    tf_base_kind = _field_value_kind(tf_base)
                    applied_tf = apply_transform_chain_to_expr(
                        NativeExpr.col(tf_base.column, tf_base.parent_join_key),
                        tf_base_kind,
                        tf_base.field,
                        parts[1:],
                    )
                    if applied_tf is not None:
                        tf_meta = _transform_meta(
                            applied_tf, tf_base.nullable, ((tf_base.parent_join_key, tf_base.column),)
                        )
                        out_keys.append(item)
                        out_items.append(("expr", (item, tf_meta)))
                        continue
            return None, None, {}, reason or reason_rel or "has_joins_or_relations"

        spec = schema.fields_by_lookup_name.get(item)
        if spec is not None:
            out_keys.append(item)
            out_items.append(("col", (spec.parent_join_key, spec.column)))
            continue

        # Reverse relation or FilteredRelation PK selection (e.g. Author.objects.values("id", "books"))
        if item not in schema.forward_foreign_objects_by_name:
            edges_rev, target_schema_rev, join_key_rev, _, reason_rev = resolve_join_path(
                schema,
                [item],
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                reason_rev is None
                and edges_rev is not None
                and target_schema_rev is not None
                and join_key_rev is not None
                and not target_schema_rev.is_composite_pk
                and not isinstance(edges_rev[-1], MultiColJoinEdge)
            ):
                trimmed_edges, eff_jk, value_spec = _relation_value_column(
                    edges_rev, target_schema_rev, join_key_rev
                )
                eff_col = value_spec.column
                _record_edges(required_joins, trimmed_edges)
                out_keys.append(item)
                out_items.append(("col", (eff_jk, eff_col)))
                continue

        return None, None, {}, "has_joins_or_relations"

    return tuple(out_keys), tuple(out_items), required_joins, None


def build_native_select_fields_with_packs(
    schema: ModelNativeSchema,
    fields: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta] | None = None,
    filtered_relations: dict[str, FilteredRelationMeta] | None = None,
) -> tuple[
    tuple[str, ...] | None,
    tuple[tuple[str, Any], ...] | None,
    dict[str, JoinEdge],
    tuple[tuple[str, int | tuple[int, ...]], ...] | None,
    str | None,
]:
    if not fields:
        keys, items, req_joins, reason = build_native_select_fields(
            schema, fields, annotations, filtered_relations
        )
        return keys, items, req_joins, None, reason

    needs_pack = False
    for item in fields:
        if not isinstance(item, str):
            return None, None, {}, None, "has_annotations_or_expressions"
        if (schema.is_composite_pk and item == "pk") or (
            item in schema.forward_foreign_objects_by_name
        ):
            needs_pack = True
            break
        if "__" in item and item.endswith("__pk"):
            needs_pack = True
            break

    if not needs_pack:
        keys, items, req_joins, reason = build_native_select_fields(
            schema, fields, annotations, filtered_relations
        )
        return keys, items, req_joins, None, reason

    active_fr = _get_active_filtered_relations(filtered_relations)
    ann_map = annotations or {}
    out_keys: list[str] = []
    sql_items: list[tuple[str, Any]] = []
    col_ref_to_idx: dict[tuple[str | None, str], int] = {}
    pack_entries: list[tuple[str, int | tuple[int, ...]]] = []
    required_joins: dict[str, JoinEdge] = {}
    has_tuple_pack = False

    def _add_col_ref(ref: tuple[str | None, str]) -> int:
        idx = col_ref_to_idx.get(ref)
        if idx is None:
            idx = len(sql_items)
            col_ref_to_idx[ref] = idx
            sql_items.append(("col", ref))
        return idx

    for item in fields:
        if schema.is_composite_pk and item == "pk":
            idxs = tuple(
                _add_col_ref((pks.parent_join_key, pks.column)) for pks in schema.pk_specs
            )
            out_keys.append("pk")
            pack_entries.append(("pk", idxs))
            has_tuple_pack = True
            continue

        fo_spec = schema.forward_foreign_objects_by_name.get(item)
        if fo_spec is not None:
            idxs = tuple(
                _add_col_ref((sp.parent_join_key, sp.column)) for sp in fo_spec.from_specs
            )
            out_keys.append(item)
            if len(idxs) == 1:
                pack_entries.append((item, idxs[0]))
            else:
                pack_entries.append((item, idxs))
                has_tuple_pack = True
            continue

        if "__" in item and item.endswith("__pk"):
            parts = item.split("__")
            edges_p, t_schema_p, jk_p, _, r_p = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=True,
                for_select_related=False,
                filtered_relations=active_fr or {},
            )
            if (
                r_p is None
                and edges_p is not None
                and t_schema_p is not None
                and jk_p is not None
                and t_schema_p.is_composite_pk
            ):
                _record_edges(required_joins, edges_p)
                idxs = tuple(
                    _add_col_ref((resolve_mti_join_key(jk_p, pks.parent_join_key), pks.column))
                    for pks in t_schema_p.pk_specs
                )
                out_keys.append(item)
                pack_entries.append((item, idxs))
                has_tuple_pack = True
                continue

        single_keys, single_items, single_joins, single_reason = build_native_select_fields(
            schema, (item,), ann_map, active_fr or {}
        )
        if single_reason is not None or single_keys is None or single_items is None:
            return None, None, {}, None, single_reason or "has_joins_or_relations"
        _record_edges(required_joins, list(single_joins.values()))
        s_kind, s_payload = single_items[0]
        if s_kind == "col":
            idx = _add_col_ref(s_payload)
        else:
            idx = len(sql_items)
            sql_items.append((s_kind, s_payload))
        out_keys.append(single_keys[0])
        pack_entries.append((single_keys[0], idx))

    if not has_tuple_pack:
        if len(sql_items) != len(out_keys):
            sql_items = [sql_items[cast(int, idx)] for _, idx in pack_entries]
        return tuple(out_keys), tuple(sql_items), required_joins, None, None
    return tuple(out_keys), tuple(sql_items), required_joins, tuple(pack_entries), None


def apply_row_converters(
    rows: list[tuple[Any, ...]],
    converters: list[tuple[int, Any, list[Any]]],
    connection: Any,
) -> list[tuple[Any, ...]]:
    if not converters or not rows:
        return rows
    converted: list[tuple[Any, ...]] = []
    for row in rows:
        mutable = list(row)
        for col_idx, col_expr, conv_fns in converters:
            val = mutable[col_idx]
            for fn in conv_fns:
                val = fn(val, col_expr, connection)
            mutable[col_idx] = val
        converted.append(tuple(mutable))
    return converted


def apply_row_coercions(
    rows: list[tuple[Any, ...]],
    coercions: list[tuple[int, str]],
    is_sqlite: bool,
    conn: Any = None,
) -> list[tuple[Any, ...]]:
    if not coercions or not rows:
        return rows
    if type(rows) is list and len(rows) > 1 and rows_match_coercions(rows, coercions):
        return rows
    converted: list[tuple[Any, ...]] = []
    for row in rows:
        mutable = list(row)
        for col_idx, kind in coercions:
            mutable[col_idx] = coerce_output_value(mutable[col_idx], kind, is_sqlite, conn=conn)
        converted.append(tuple(mutable))
    return converted


def kwargs_has_uncommitted_file(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> bool:
    file_fields = schema.file_fields
    if not file_fields:
        return False
    for spec in file_fields:
        if spec.name in kwargs:
            val = kwargs[spec.name]
        elif spec.attname in kwargs:
            val = kwargs[spec.attname]
        else:
            if spec.field.has_default():
                raw_def = spec.field.default
                if callable(raw_def) or isinstance(raw_def, File):
                    return True
            continue
        if val is None or type(val) is str:
            continue
        if isinstance(val, FieldFile):
            if (not getattr(val, "_committed", False)) or (
                val.name is None and getattr(val, "_file", None) is not None
            ):
                return True
        elif isinstance(val, File):
            return True
    return False


def commit_uncommitted_file_fields(
    instance: models.Model,
    specs: tuple[FieldSpec, ...] | list[FieldSpec],
    *,
    add: bool,
) -> None:
    inst_dict = instance.__dict__
    for spec in specs:
        if not spec.is_file or spec.is_foreign_key:
            continue
        if type(spec.field).pre_save is not models.FileField.pre_save:
            continue
        if spec.attname not in inst_dict:
            continue
        raw = inst_dict[spec.attname]
        if raw is None or type(raw) is str:
            continue
        if isinstance(raw, FieldFile):
            if getattr(raw, "_committed", False) and not (
                raw.name is None and getattr(raw, "_file", None) is not None
            ):
                continue
            spec.field.pre_save(instance, add)
        elif isinstance(raw, File):
            spec.field.pre_save(instance, add)


PrepareWriteValue = Callable[[FieldSpec, Any], tuple[bool, Any]]


def _prep_write_scalar(
    spec: FieldSpec,
    value: Any,
    *,
    for_queryset_update: bool = False,
) -> tuple[bool, Any, Any]:
    """Returns (ok, db_param, py_val) for native create/update writes."""
    if spec.is_json and is_json_null(value):
        target = spec.field
        while isinstance(target, models.ForeignKey):
            target = target.target_field
        if getattr(target, "decoder", None) is not None:
            return False, None, None
        return True, DeferredDbPrep(target, value, "save", for_save=True), None
    if isinstance(value, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False, None, None
    if value is None:
        if spec.is_file and not for_queryset_update:
            return True, "", None
        if spec.is_custom_presave_ok:
            return True, DeferredDbPrep(spec.field, None, "save", for_save=True), None
        return True, None, None
    if spec.is_fast_int:
        if type(value) not in (int, str) and issubclass(type(value), (int, str)):
            conversion = getattr(type(value), "__int__", None)
            if conversion is not None and conversion is not int.__int__:
                if for_queryset_update:
                    return True, DeferredDbPrep(spec.field, value, "save", for_save=True), value
                return False, None, None
        if type(value) is int or (isinstance(value, int) and not isinstance(value, bool)):
            iv = value if type(value) is int else int(value)
            if I64_MIN <= iv <= I64_MAX:
                return True, iv, value
        elif isinstance(value, str):
            try:
                iv = int(value)
            except ValueError:
                return False, None, None
            if I64_MIN <= iv <= I64_MAX:
                py_val = (
                    iv
                    if (not spec.is_foreign_key and isinstance(spec.field, models.AutoField))
                    else value
                )
                return True, iv, py_val
        return False, None, None
    if spec.is_fast_str:
        if type(value) is str:
            return True, value, value
        if issubclass(type(value), str):
            return True, str.__str__(value), value
        if isinstance(value, uuid.UUID) or type(value) is int:
            return True, str(value), value
        return False, None, None
    if spec.is_boolean and spec.fast_type_tag == 3:
        if type(value) is bool:
            return True, value, value
        target = spec.field.target_field if spec.is_foreign_key else spec.field
        try:
            return True, target.get_prep_value(value), value
        except ValidationError:
            return False, None, None
    if spec.is_fast_float:
        if type(value) is float and math.isfinite(value):
            return True, value, value
        if type(value) is int and math.isfinite(float(value)):
            return True, float(value), value
        return False, None, None
    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field
    if spec.is_decimal:
        if type(value) is Decimal and value.is_finite():
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, int) and not isinstance(value, bool):
            return True, DeferredDbPrep(target, Decimal(value), "save", for_save=True), value
        if type(value) is float and math.isfinite(value):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, str):
            try:
                dec_v = Decimal(value)
            except (InvalidOperation, ValueError, TypeError):
                return False, None, None
            if dec_v.is_finite():
                return True, DeferredDbPrep(target, dec_v, "save", for_save=True), value
        return False, None, None
    if spec.is_date:
        if type(value) is datetime.date:
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if type(value) is datetime.datetime:
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, str):
            try:
                parsed_d = parse_date(value)
            except ValueError:
                return False, None, None
            if parsed_d is not None:
                return True, DeferredDbPrep(target, parsed_d, "save", for_save=True), value
        return False, None, None
    if spec.is_datetime:
        if type(value) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(value):
                return False, None, None
            if not settings.USE_TZ and timezone.is_aware(value):
                return False, None, None
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, str):
            try:
                parsed_dt = parse_datetime(value)
            except ValueError:
                return False, None, None
            if parsed_dt is None and not settings.USE_TZ:
                try:
                    parsed_d = parse_date(value)
                except ValueError:
                    return False, None, None
                if parsed_d is not None:
                    parsed_dt = datetime.datetime(parsed_d.year, parsed_d.month, parsed_d.day)
            if parsed_dt is not None:
                if settings.USE_TZ and timezone.is_naive(parsed_dt):
                    return False, None, None
                if not settings.USE_TZ and timezone.is_aware(parsed_dt):
                    return False, None, None
                return True, DeferredDbPrep(target, parsed_dt, "save", for_save=True), value
        return False, None, None
    if spec.is_time:
        if type(value) is datetime.time and value.tzinfo is None:
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, str):
            try:
                parsed_t = parse_time(value)
            except ValueError:
                return False, None, None
            if parsed_t is not None and parsed_t.tzinfo is None:
                return True, DeferredDbPrep(target, parsed_t, "save", for_save=True), value
        return False, None, None
    if spec.is_uuid:
        if isinstance(value, uuid.UUID):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        if isinstance(value, str):
            try:
                parsed_uuid = uuid.UUID(value)
            except (ValueError, AttributeError):
                return False, None, None
            return True, DeferredDbPrep(target, parsed_uuid, "save", for_save=True), value
        return False, None, None
    if spec.is_json:
        if target.encoder is not None or _is_valid_json_value(value):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        return False, None, None
    if spec.is_binary:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        return False, None, None
    if spec.is_ip:
        if isinstance(value, str):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        return False, None, None
    if spec.is_duration:
        if isinstance(value, datetime.timedelta):
            return True, DeferredDbPrep(target, value, "save", for_save=True), value
        return False, None, None
    if spec.is_file:
        if type(value) is str:
            return True, value, value
        if isinstance(value, str):
            return True, str(value), str(value)
        if isinstance(value, FieldFile):
            if value.name is None and getattr(value, "_file", None) is not None:
                return False, None, None
            if getattr(value, "_committed", False) is not True:
                return False, None, None
            return True, value.name or "", value
        return False, None, None
    if spec.is_pg_array:
        if not isinstance(value, (list, tuple)):
            return False, None, None
        base_spec = spec.array_base_spec
        if base_spec is None:
            return False, None, None
        ok_arr, db_elems = prep_pg_array_value(base_spec, value, uuid_as_str=False)
        if not ok_arr or db_elems is None:
            return True, DeferredDbPrep(target, value, "array_save", for_save=True), value
        return True, db_elems, value
    if spec.is_pg_range:
        ok_r, prepped_r = prep_pg_range_value(target, value)
        if not ok_r:
            return False, None, None
        return True, DeferredDbPrep(target, prepped_r, "save", for_save=True), value
    if spec.is_pg_hstore:
        ok_h, prepped_h = prep_pg_hstore_value(value)
        if not ok_h:
            return False, None, None
        return True, DeferredDbPrep(target, prepped_h, "save", for_save=True), value
    if spec.is_pg_search_vector:
        if isinstance(value, str):
            return True, DeferredDbPrep(target, str(value), "save", for_save=True), value
        return False, None, None
    if spec.is_custom_presave_ok:
        if (
            hasattr(value, "resolve_expression")
            or hasattr(value, "as_sql")
            or hasattr(value, "prepare_database_save")
        ):
            return False, None, None
        return True, DeferredDbPrep(spec.field, value, "save", for_save=True), value
    return False, None, None


def prepare_related_fields_for_bulk(
    objs: list[Any],
    schema: ModelNativeSchema,
    operation_name: str,
    *,
    field_specs: list[FieldSpec] | tuple[FieldSpec, ...] | None = None,
    field_objs: list[models.Field] | None = None,
) -> None:
    """Validates and synchronizes cached ForeignKey / OneToOneField / GFK instances
    before bulk_create or bulk_update parameter extraction, matching Django's
    Model._prepare_related_fields_for_save."""
    model_cls = schema.model
    opts = model_cls._meta
    if field_specs is None:
        fk_specs = tuple(s for s in schema.concrete_fields if s.is_foreign_key)
        priv_rels = tuple(
            f for f in opts.private_fields if f.is_relation and hasattr(f, "fk_field")
        )
    else:
        fk_specs = tuple(s for s in field_specs if s.is_foreign_key)
        priv_rels = tuple(
            f
            for f in opts.private_fields
            if f.is_relation
            and hasattr(f, "fk_field")
            and (not field_objs or f in field_objs)
        )
    if not fk_specs and not priv_rels:
        return

    if (
        model_cls._prepare_related_fields_for_save
        is not models.Model._prepare_related_fields_for_save
    ):
        for obj in objs:
            obj._prepare_related_fields_for_save(
                operation_name=operation_name, fields=field_objs
            )
        return

    for obj in objs:
        state = obj.__dict__.get("_state")
        fields_cache = getattr(state, "fields_cache", None) if state is not None else None
        if not fields_cache:
            continue
        obj_dict = obj.__dict__
        for spec in fk_specs:
            if spec.name not in fields_cache:
                continue
            rel_obj = fields_cache[spec.name]
            if rel_obj is None:
                if spec.attname not in obj_dict:
                    obj_dict[spec.attname] = None
                continue
            fk = spec.field
            if not rel_obj._is_pk_set():
                if not fk.remote_field.multiple:
                    fk.remote_field.delete_cached_value(rel_obj)
                raise ValueError(
                    "%s() prohibited to prevent data loss due to unsaved "
                    "related object '%s'." % (operation_name, spec.name)
                )
            cur_val = obj_dict.get(spec.attname)
            if cur_val in fk.empty_values:
                setattr(obj, spec.name, rel_obj)
            if getattr(rel_obj, fk.target_field.attname) != obj_dict.get(spec.attname):
                fields_cache.pop(spec.name, None)
        for priv_f in priv_rels:
            if priv_f.is_cached(obj):
                rel_obj = priv_f.get_cached_value(obj, default=None)
                if rel_obj and not rel_obj._is_pk_set():
                    raise ValueError(
                        f"{operation_name}() prohibited to prevent data loss due to "
                        f"unsaved related object '{priv_f.name}'."
                    )


def prepare_bulk_create_rich_params(
    objs: list[Any],
    specs: tuple[FieldSpec, ...],
    conn: Any,
    *,
    columnar: bool,
    check_empty_fields_cache: bool,
) -> tuple[Any, ...] | None:
    """Extracts and DB-preps bulk_create parameters when a model contains rich fields."""
    row_count = len(objs)
    col_count = len(specs)
    if columnar:
        col_lists: list[list[Any]] = [[] for _ in range(col_count)]
    else:
        flat_params: list[Any] = []

    for obj in objs:
        obj_dict = obj.__dict__
        if check_empty_fields_cache:
            state = obj_dict.get("_state")
            if state is not None and getattr(state, "fields_cache", None):
                return None
        for col_idx, spec in enumerate(specs):
            if spec.attname not in obj_dict:
                return None
            raw_val = obj_dict[spec.attname]
            if isinstance(raw_val, DatabaseDefault):
                return None
            ok, db_param, _ = _prep_write_scalar(spec, raw_val)
            if not ok:
                return None
            if type(db_param) is DeferredDbPrep:
                try:
                    prepped = db_param.prepare_save(conn)
                except ValueError:
                    if spec.is_ip:
                        return None
                    raise
            else:
                prepped = db_param
            if columnar:
                col_lists[col_idx].append(prepped)
            else:
                flat_params.append(prepped)

    if columnar:
        return tuple(col_lists)
    if len(flat_params) != row_count * col_count:
        return None
    return tuple(flat_params)


@dataclass(frozen=True)
class _CreateFastMeta:
    eligible: bool
    pk_index: int
    fast_kwarg_map: dict[str, tuple[int, int]]
    default_py_values: tuple[Any, ...]
    default_db_values: tuple[Any, ...]
    has_distinct_db_defaults: bool


_INELIGIBLE_CREATE_FAST_META = _CreateFastMeta(
    eligible=False,
    pk_index=0,
    fast_kwarg_map={},
    default_py_values=(),
    default_db_values=(),
    has_distinct_db_defaults=False,
)


def _build_create_fast_meta(schema: ModelNativeSchema) -> _CreateFastMeta:
    if (
        not schema.pk_is_auto
        or schema.is_composite_pk
        or schema.generated_fields
        or schema.auto_now_or_add_fields
        or schema.const_db_default_fields
        or schema.now_db_default_fields
        or schema.is_mti
    ):
        return _INELIGIBLE_CREATE_FAST_META

    fields = schema.concrete_fields
    n = len(fields)
    pk_idx = schema.pk_index
    if (
        len(schema.insert_fields_with_pk) != n
        or len(schema.insert_fields_without_pk) != n - 1
        or tuple(s.attname for s in schema.insert_fields_with_pk) != schema.attnames
        or tuple(s.attname for s in schema.insert_fields_without_pk)
        != schema.attnames[:pk_idx] + schema.attnames[pk_idx + 1 :]
    ):
        return _INELIGIBLE_CREATE_FAST_META

    default_py: list[Any] = []
    default_db: list[Any] = []
    att_to_idx_tag: dict[str, tuple[int, int]] = {}
    has_distinct_db = False

    for idx, spec in enumerate(fields):
        tag = spec.fast_type_tag
        if (
            tag not in (1, 2, 3, 4)
            or spec.is_file
            or spec.is_custom_presave_ok
            or spec.auto_now
            or spec.auto_now_add
            or spec.has_const_db_default
            or spec.has_now_db_default
            or (spec.field.default is not models.NOT_PROVIDED and callable(spec.field.default))
        ):
            return _INELIGIBLE_CREATE_FAST_META
        att_to_idx_tag[spec.attname] = (idx, tag)
        if idx == pk_idx:
            default_py.append(None)
            default_db.append(None)
        else:
            raw_def = spec.field.get_default()
            if isinstance(raw_def, DatabaseDefault):
                return _INELIGIBLE_CREATE_FAST_META
            if raw_def is None:
                default_py.append(None)
                default_db.append(None)
            else:
                ok_d, db_v, py_v = _prep_write_scalar(spec, raw_def)
                if not ok_d or type(db_v) is DeferredDbPrep:
                    return _INELIGIBLE_CREATE_FAST_META
                if db_v is not py_v and (db_v != py_v or type(db_v) is not type(py_v)):
                    has_distinct_db = True
                default_py.append(py_v)
                default_db.append(db_v)

    fast_kwarg_map: dict[str, tuple[int, int]] = {}
    for lookup_name, spec in schema.fields_by_lookup_name.items():
        if spec.is_foreign_key and lookup_name == spec.name:
            continue
        entry = att_to_idx_tag.get(spec.attname)
        if entry is not None:
            fast_kwarg_map[lookup_name] = entry

    return _CreateFastMeta(
        eligible=True,
        pk_index=pk_idx,
        fast_kwarg_map=fast_kwarg_map,
        default_py_values=tuple(default_py),
        default_db_values=tuple(default_db),
        has_distinct_db_defaults=has_distinct_db,
    )


def prepare_create_payload(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    *,
    prepare_value: PrepareWriteValue | None = None,
) -> tuple[
    bool,
    tuple[Any, ...] | None,
    tuple[Any, ...] | None,
    dict[str, Any] | None,
    bool,
    tuple[tuple[int, FieldSpec], ...],
    str | None,
]:
    meta: _CreateFastMeta | None = schema.__dict__.get("_create_fast_meta")
    if meta is None:
        meta = _build_create_fast_meta(schema)
        schema.__dict__["_create_fast_meta"] = meta
    if meta.eligible:
        all_vals = list(meta.default_py_values)
        db_vals = list(meta.default_db_values) if meta.has_distinct_db_defaults else all_vals
        kw_map = meta.fast_kwarg_map
        pk_idx = meta.pk_index
        seen_mask = 0
        include_pk = False
        fast_ok = True
        for key, val in kwargs.items():
            entry = kw_map.get(key)
            if entry is None:
                fast_ok = False
                break
            col_idx, tag = entry
            bit = 1 << col_idx
            if seen_mask & bit:
                fast_ok = False
                break
            seen_mask |= bit
            if val is None:
                pass
            elif tag == 1:
                if type(val) is not int or not (I64_MIN <= val <= I64_MAX):
                    fast_ok = False
                    break
            elif tag == 2:
                if type(val) is not str:
                    fast_ok = False
                    break
            elif tag == 3:
                if type(val) is not bool:
                    fast_ok = False
                    break
            else:
                if type(val) is not float or not math.isfinite(val):
                    fast_ok = False
                    break
            all_vals[col_idx] = val
            if db_vals is not all_vals:
                db_vals[col_idx] = val
            if col_idx == pk_idx and val is not None:
                include_pk = True
        if fast_ok:
            all_tuple = tuple(all_vals)
            if include_pk:
                db_tuple = all_tuple if db_vals is all_vals else tuple(db_vals)
            elif pk_idx == 0:
                db_tuple = tuple(db_vals[1:])
            else:
                db_tuple = tuple(db_vals[:pk_idx] + db_vals[pk_idx + 1 :])
            return True, db_tuple, all_tuple, None, include_pk, (), None

    provided_py_by_attname: dict[str, Any] = {}
    provided_db_by_attname: dict[str, Any] = {}
    explicit_db_default_attnames: set[str] = set()
    fo_set_attnames: set[str] = set()
    fields_cache: dict[str, Any] = {}

    for key, val in kwargs.items():
        if schema.is_composite_pk and key == "pk":
            if val is None:
                val = (None,) * len(schema.pk_specs)
            if not isinstance(val, (tuple, list)) or len(val) != len(schema.pk_specs):
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            for pks, pk_v in zip(schema.pk_specs, val):
                if pks.attname in provided_py_by_attname or pks.attname in explicit_db_default_attnames:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                ok_p, db_p, py_v = _prep_write_scalar(pks, pk_v)
                if not ok_p:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                provided_py_by_attname[pks.attname] = py_v
                provided_db_by_attname[pks.attname] = db_p
            continue
        if isinstance(val, DatabaseDefault):
            spec = schema.fields_by_lookup_name.get(key)
            if (
                spec is None
                or spec.is_generated
                or spec.attname in provided_py_by_attname
                or spec.attname in explicit_db_default_attnames
            ):
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            if spec.auto_now or spec.auto_now_add:
                provided_py_by_attname[spec.attname] = val
                provided_db_by_attname[spec.attname] = None
                continue
            if spec.has_now_db_default or (
                spec.has_const_db_default
                and spec.field.has_db_default()
                and getattr(val, "expression", None) == spec.field._db_default_expression
            ):
                explicit_db_default_attnames.add(spec.attname)
                continue
            return False, None, None, None, False, (), "custom_field_presave_or_default"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None and key in schema.forward_foreign_objects_by_name:
            fo_spec = schema.forward_foreign_objects_by_name[key]
            if (
                fo_spec.is_one_to_one
                or not isinstance(val, fo_spec.target_model)
                or not val._is_pk_set()
            ):
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            for from_sp, to_att in zip(fo_spec.from_specs, fo_spec.to_attnames):
                if from_sp.is_generated or from_sp.attname in explicit_db_default_attnames:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                raw_fo_v = getattr(val, to_att)
                if raw_fo_v is None and not from_sp.nullable:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                ok_fo, db_p_fo, py_v_fo = _prep_write_scalar(from_sp, raw_fo_v)
                if not ok_fo:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                if from_sp.attname in provided_py_by_attname:
                    if provided_py_by_attname[from_sp.attname] != py_v_fo:
                        return False, None, None, None, False, (), "unsupported_filter_or_value"
                else:
                    provided_py_by_attname[from_sp.attname] = py_v_fo
                    provided_db_by_attname[from_sp.attname] = db_p_fo
                    fo_set_attnames.add(from_sp.attname)
            fields_cache[fo_spec.name] = val
            continue
        if isinstance(val, (BaseExpression, Combinable, QuerySet)) and not (
            spec is not None and spec.is_json and is_json_null(val)
        ):
            return False, None, None, None, False, (), "has_annotations_or_expressions"
        if spec is None or spec.is_generated:
            return False, None, None, None, False, (), "unsupported_filter_or_value"
        already_from_fo = spec.attname in fo_set_attnames
        if (
            (spec.attname in provided_py_by_attname and not already_from_fo)
            or spec.attname in explicit_db_default_attnames
        ):
            return False, None, None, None, False, (), "unsupported_filter_or_value"

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                if not spec.nullable:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                if already_from_fo:
                    if provided_py_by_attname[spec.attname] is not None:
                        return False, None, None, None, False, (), "unsupported_filter_or_value"
                    fo_set_attnames.discard(spec.attname)
                provided_py_by_attname[spec.attname] = None
                provided_db_by_attname[spec.attname] = None
                fields_cache[spec.name] = None
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model._meta.concrete_model):
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            if not val._is_pk_set():
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            ok, db_p, py_v = _prep_write_scalar(spec, pk_val)
            if not ok:
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            if already_from_fo:
                if provided_py_by_attname[spec.attname] != py_v:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
                fo_set_attnames.discard(spec.attname)
            provided_py_by_attname[spec.attname] = py_v
            provided_db_by_attname[spec.attname] = db_p
            fields_cache[spec.name] = val
            continue

        ok, db_p, py_v = _prep_write_scalar(spec, val)
        if not ok:
            if prepare_value is None or already_from_fo or isinstance(val, (BaseExpression, Combinable, QuerySet)):
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            provided_py_by_attname[spec.attname] = val
            continue
        if already_from_fo:
            if provided_py_by_attname[spec.attname] != py_v:
                return False, None, None, None, False, (), "unsupported_filter_or_value"
            fo_set_attnames.discard(spec.attname)
        provided_py_by_attname[spec.attname] = py_v
        provided_db_by_attname[spec.attname] = db_p

    pk_attname = schema.pk_spec.attname
    if not schema.pk_is_auto:
        for pks in schema.pk_specs:
            if pks.attname not in provided_py_by_attname or provided_py_by_attname[pks.attname] is not None:
                continue
            if type(pks.field).get_pk_value_on_save is not models.Field.get_pk_value_on_save:
                return False, None, None, None, False, (), "custom_field_presave_or_default"
            gen_pk = pks.field.get_pk_value_on_save(None)
            if isinstance(gen_pk, DatabaseDefault):
                if not (pks.has_const_db_default or pks.has_now_db_default):
                    return False, None, None, None, False, (), "custom_field_presave_or_default"
                explicit_db_default_attnames.add(pks.attname)
                continue
            ok_pk, pk_db, pk_py = _prep_write_scalar(pks, gen_pk)
            if not ok_pk:
                return False, None, None, None, False, (), "custom_field_presave_or_default"
            provided_py_by_attname[pks.attname] = pk_py
            provided_db_by_attname[pks.attname] = pk_db

    include_pk = not schema.pk_is_auto or provided_py_by_attname.get(pk_attname) is not None
    insert_fields = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
    db_params: list[Any] = []
    all_values: list[Any] = []
    omitted_entries: list[tuple[int, FieldSpec]] = []
    omitted_non_gen_count = 0
    pending_timestamps: list[tuple[int, int, FieldSpec]] = []

    for col_idx, spec in enumerate(schema.concrete_fields):
        if spec.is_generated:
            omitted_entries.append((col_idx, spec))
            all_values.append(None)
            continue
        if spec.auto_now or spec.auto_now_add:
            pending_timestamps.append((col_idx, len(db_params), spec))
            py_val = db_val = None
        elif spec.attname in explicit_db_default_attnames:
            omitted_entries.append((col_idx, spec))
            omitted_non_gen_count += 1
            all_values.append(None)
            continue
        elif spec.attname in provided_py_by_attname:
            py_val = provided_py_by_attname[spec.attname]
            if prepare_value is not None and spec.attname not in provided_db_by_attname:
                ok, db_val = prepare_value(spec, py_val)
                if not ok:
                    return False, None, None, None, False, (), "unsupported_filter_or_value"
            else:
                db_val = provided_db_by_attname[spec.attname]
        elif spec.attname == pk_attname and not include_pk:
            py_val = None
            db_val = None
        else:
            def_val = spec.field.get_default()
            if spec.field.default is not models.NOT_PROVIDED and callable(spec.field.default):
                kwargs[spec.attname] = def_val
            if isinstance(def_val, DatabaseDefault):
                if not (spec.has_now_db_default or spec.has_const_db_default):
                    return False, None, None, None, False, (), "custom_field_presave_or_default"
                omitted_entries.append((col_idx, spec))
                omitted_non_gen_count += 1
                all_values.append(None)
                continue
            if def_val is not None or spec.is_file or spec.is_custom_presave_ok:
                ok, db_val, py_val = _prep_write_scalar(spec, def_val)
                if not ok:
                    return False, None, None, None, False, (), "custom_field_presave_or_default"
            else:
                py_val = None
                db_val = None
        all_values.append(py_val)
        if include_pk or spec.attname != pk_attname:
            db_params.append(db_val)

    for col_idx, param_idx, spec in pending_timestamps:
        ok, db_val, py_val = _prep_write_scalar(spec, compute_auto_now_value(spec))
        if not ok:
            return False, None, None, None, False, (), "custom_field_presave_or_default"
        all_values[col_idx] = py_val
        db_params[param_idx] = db_val

    if len(db_params) != len(insert_fields) - omitted_non_gen_count:
        return False, None, None, None, False, (), "unsupported_filter_or_value"

    return True, tuple(db_params), tuple(all_values), fields_cache, include_pk, tuple(omitted_entries), None


def _requires_update_join_check(schema: ModelNativeSchema, node: Any) -> bool:
    if not (schema.is_mti or schema.has_foreign_keys or schema.forward_foreign_objects_by_name):
        return False
    if node is None or type(node) is Value:
        return False
    if isinstance(node, F):
        if not schema.is_mti:
            return False
        head = node.name.split("__", 1)[0]
        spec = schema.pk_spec if head == "pk" else schema.fields_by_lookup_name.get(head)
        return spec is None or spec.parent_join_key is not None
    if isinstance(node, Subquery):
        return schema.is_mti
    if isinstance(node, Q):
        for child in node.children:
            if isinstance(child, tuple) and len(child) == 2:
                lhs, child = child
                if isinstance(lhs, str):
                    head, sep, tail = lhs.partition("__")
                    spec = schema.pk_spec if head == "pk" else schema.fields_by_lookup_name.get(head)
                    if schema.is_mti and (spec is None or spec.parent_join_key is not None):
                        return True
                    if sep:
                        if head in schema.forward_foreign_objects_by_name:
                            return True
                        if spec is not None and _field_name_exists_on_related(spec, tail.partition("__")[0]):
                            return True
            if _requires_update_join_check(schema, child):
                return True
        return False
    get_sources = getattr(node, "get_source_expressions", None)
    if callable(get_sources):
        for src in get_sources():
            if _requires_update_join_check(schema, src):
                return True
    return False


def _validate_pg_integer_param(conn: Any, field: models.Field, value: int) -> None:
    from psycopg.adapt import PyFormat, Transformer
    from stochelo.backends.postgresql.integers import reject_integer_truncation

    with conn.wrap_database_errors:
        typed = field.get_db_prep_save(value, connection=conn)
        Transformer().dump_sequence([typed], [PyFormat.AUTO])
        reject_integer_truncation(typed)


def validate_pg_integer_bindings(
    conn: Any,
    spec: FieldSpec,
    values: Iterable[Any],
    *,
    async_tx: Any = None,
    mark_rollback: bool = True,
) -> None:
    """Let psycopg reject values outside the field's signed wire width."""
    maximum = spec.int_max if spec.int_max is not None else I64_MAX
    minimum = -maximum - 1
    for value in values:
        if value is None or minimum <= value <= maximum:
            continue
        try:
            _validate_pg_integer_param(conn, spec.field, value)
        except Exception as exc:
            if not mark_rollback:
                raise
            if conn.in_atomic_block:
                conn.needs_rollback = True
                conn.rollback_exc = exc
            if async_tx is not None:
                async_tx.needs_rollback = True
            raise


def validate_pg_write_bindings(
    conn: Any,
    specs: Iterable[FieldSpec],
    values: Iterable[Any],
    *,
    async_tx: Any = None,
    mark_rollback: bool = True,
) -> None:
    """Apply the driver's integer widths to the fields selected for a write."""
    if conn.vendor != "postgresql" or not conn.settings_dict["OPTIONS"].get("server_side_binding"):
        return
    for spec, value in zip(specs, values):
        if spec.is_fast_int and isinstance(value, int):
            validate_pg_integer_bindings(
                conn, spec, (value,), async_tx=async_tx, mark_rollback=mark_rollback
            )


def prepare_pg_update_binding(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    conn: Any,
    *,
    save_fields: frozenset[str] | None = None,
    async_tx: Any = None,
) -> bool:
    """Check server-bound integers and identify updates that need client-side binding."""
    if conn.vendor != "postgresql":
        return False
    server_binding = conn.settings_dict["OPTIONS"].get("server_side_binding") is True
    for name, value in kwargs.items():
        if value is None:
            continue
        spec = schema.fields_by_lookup_name.get(name)
        if spec is None or not (spec.is_fast_str or spec.is_fast_int or spec.is_decimal):
            continue
        if spec.is_generated:
            continue
        if save_fields is not None and name not in save_fields and spec.name not in save_fields:
            continue
        if server_binding:
            if spec.is_fast_int and type(value) in (int, str, float, Decimal, bytes):
                if spec.is_foreign_key and value == "":
                    continue
                validate_pg_integer_bindings(conn, spec, (int(value),), async_tx=async_tx)
            continue
        if type(value) is Value:
            value = value.value
        if type(value) not in (str, int, float, Decimal, uuid.UUID):
            if isinstance(value, (str, int, Decimal, models.Model)):
                return True
            continue
        if spec.is_fast_str:
            field = spec.field.target_field if spec.is_foreign_key else spec.field
            if field.max_length is not None and len(str(value)) > field.max_length:
                return True
        elif spec.is_fast_int:
            if type(value) is not int:
                return True
            low = spec.int_min if spec.int_min is not None else I64_MIN
            high = spec.int_max if spec.int_max is not None else I64_MAX
            if not low <= value <= high:
                return True
        elif spec.is_decimal:
            field = spec.field.target_field if spec.is_foreign_key else spec.field
            if field.max_digits is None or field.decimal_places is None:
                continue
            if type(value) not in (Decimal, int):
                return True
            number = value if type(value) is Decimal else Decimal(value)
            if not number.is_finite():
                return True
            limit = field.max_digits - field.decimal_places
            if number.adjusted() >= limit:
                return True
            if number.adjusted() == limit - 1 and number.as_tuple().exponent < -field.decimal_places:
                return True
    return False


def validate_update_fields(schema: ModelNativeSchema, values: dict[str, Any]) -> None:
    for name in values:
        if name == "pk" or name not in schema.fields_by_lookup_name:
            sql.UpdateQuery(schema.model).add_update_values({name: None})


def prepare_update_assignments(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    subquery_dbs: set[str] | None = None,
    annotations: dict[str, AnnotationMeta] | None = None,
    *,
    prepare_value: PrepareWriteValue | None = None,
) -> tuple[list[tuple[str, Any]] | None, str | None]:
    assignments: list[tuple[str, Any]] = []
    seen_columns: set[str] = set()

    for key, val in kwargs.items():
        if isinstance(val, QuerySet):
            return None, "has_annotations_or_expressions"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return None, "unsupported_filter_or_value"
        if spec.is_generated:
            continue
        if spec.column in seen_columns:
            return None, "unsupported_filter_or_value"
        seen_columns.add(spec.column)

        if isinstance(val, DatabaseDefault):
            if (
                spec.has_const_db_default
                and not spec.is_pg_array
                and spec.field.has_db_default()
                and getattr(val, "expression", None) == spec.field._db_default_expression
            ):
                ok, prepped, _ = _prep_write_scalar(
                    spec, resolve_const_db_default(spec), for_queryset_update=True
                )
                if ok:
                    assignments.append((spec.column, prepped))
                    continue
            return None, "has_annotations_or_expressions"

        if isinstance(val, (BaseExpression, Combinable)):
            if _requires_update_join_check(schema, val):
                return None, "has_joins_or_relations"
            if spec.is_json and is_json_null(val):
                ok, prepped, _ = _prep_write_scalar(spec, val, for_queryset_update=True)
                if not ok:
                    return None, "has_annotations_or_expressions"
                assignments.append((spec.column, prepped))
                continue
            lhs_kind = _field_value_kind(spec)
            if lhs_kind == "other":
                return None, "has_annotations_or_expressions"
            expr_joins: dict[str, JoinEdge] = {}
            expr_meta, reason = build_native_scalar_expr(
                schema,
                val,
                annotations or {},
                expr_joins,
                allow_multi_valued=False,
                subquery_dbs=subquery_dbs,
                filtered_relations={},
            )
            if reason is not None or expr_meta is None or expr_meta.contains_window:
                return None, reason or "has_annotations_or_expressions"
            if expr_joins:
                return None, "has_joins_or_relations"
            if expr_meta.value_kind != "null":
                if lhs_kind == "int" and expr_meta.value_kind != "int":
                    return None, "has_annotations_or_expressions"
                if lhs_kind == "float" and expr_meta.value_kind not in NUMERIC_KINDS:
                    return None, "has_annotations_or_expressions"
                if (
                    lhs_kind == "date"
                    and expr_meta.value_kind not in ("date", "datetime")
                ):
                    return None, "has_annotations_or_expressions"
                if (
                    lhs_kind in ("str", "bool", "decimal", "datetime", "time", "uuid", "duration", "json")
                    and expr_meta.value_kind != lhs_kind
                    and not (
                        type(spec.field) in (models.CharField, models.TextField)
                        and expr_meta.value_kind in TEXT_ASSIGNMENT_KINDS
                    )
                ):
                    return None, "has_annotations_or_expressions"
            assignments.append((spec.column, expr_meta.native_expr))
            continue

        if spec.is_foreign_key and key == spec.name and prepare_value is None:
            if val is None:
                assignments.append((spec.column, None))
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model._meta.concrete_model):
                return None, "unsupported_filter_or_value"
            if val.pk is None:
                return None, "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return None, "unsupported_filter_or_value"
            ok, prepped, _ = _prep_write_scalar(spec, pk_val)
            if not ok:
                return None, "unsupported_filter_or_value"
            assignments.append((spec.column, prepped))
            continue

        ok, prepped, _ = _prep_write_scalar(spec, val, for_queryset_update=True)
        if not ok and prepare_value is not None:
            ok, prepped = prepare_value(spec, val)
        if not ok:
            return None, "unsupported_filter_or_value"
        assignments.append((spec.column, prepped))

    return assignments, None


def prepare_internal_update_assignments(
    schema: ModelNativeSchema,
    values: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[list[tuple[str, Any]] | None, str | None]:
    assignments: list[tuple[str, Any]] = []
    seen_columns: set[str] = set()

    for field, model, val in values:
        if getattr(field, "generated", False):
            continue
        if model is not None:
            return None, "model_inheritance_or_proxy"
        col = getattr(field, "column", None)
        if col is None or col in seen_columns:
            return None, "unsupported_filter_or_value"
        spec = schema.local_fields_by_column.get(col)
        if spec is None or spec.field is not field:
            return None, "unsupported_filter_or_value"
        seen_columns.add(col)

        if isinstance(val, QuerySet):
            return None, "has_annotations_or_expressions"

        if isinstance(val, DatabaseDefault):
            if (
                spec.has_const_db_default
                and not spec.is_pg_array
                and spec.field.has_db_default()
                and getattr(val, "expression", None) == spec.field._db_default_expression
            ):
                ok, prepped, _ = _prep_write_scalar(
                    spec, resolve_const_db_default(spec), for_queryset_update=True
                )
                if ok:
                    assignments.append((spec.column, prepped))
                    continue
            return None, "has_annotations_or_expressions"

        if isinstance(val, (BaseExpression, Combinable)):
            if _requires_update_join_check(schema, val):
                return None, "has_joins_or_relations"
            if spec.is_json and is_json_null(val):
                ok, prepped, _ = _prep_write_scalar(spec, val, for_queryset_update=True)
                if not ok:
                    return None, "has_annotations_or_expressions"
                assignments.append((spec.column, prepped))
                continue
            lhs_kind = _field_value_kind(spec)
            if lhs_kind == "other":
                return None, "has_annotations_or_expressions"
            expr_joins: dict[str, JoinEdge] = {}
            expr_meta, reason = build_native_scalar_expr(
                schema,
                val,
                {},
                expr_joins,
                allow_multi_valued=False,
                subquery_dbs=subquery_dbs,
                filtered_relations={},
            )
            if reason is not None or expr_meta is None or expr_meta.contains_window:
                return None, reason or "has_annotations_or_expressions"
            if expr_joins:
                return None, "has_joins_or_relations"
            if expr_meta.value_kind != "null":
                if lhs_kind == "int" and expr_meta.value_kind != "int":
                    return None, "has_annotations_or_expressions"
                if lhs_kind == "float" and expr_meta.value_kind not in NUMERIC_KINDS:
                    return None, "has_annotations_or_expressions"
                if (
                    lhs_kind == "date"
                    and expr_meta.value_kind not in ("date", "datetime")
                ):
                    return None, "has_annotations_or_expressions"
                if (
                    lhs_kind in ("str", "bool", "decimal", "datetime", "time", "uuid", "duration", "json")
                    and expr_meta.value_kind != lhs_kind
                ):
                    return None, "has_annotations_or_expressions"
            assignments.append((spec.column, expr_meta.native_expr))
            continue

        if isinstance(val, models.Model):
            return None, "unsupported_filter_or_value"

        ok, prepped, _ = _prep_write_scalar(spec, val, for_queryset_update=True)
        if not ok:
            return None, "unsupported_filter_or_value"
        assignments.append((spec.column, prepped))

    if not assignments:
        return None, "unsupported_filter_or_value"
    return assignments, None
