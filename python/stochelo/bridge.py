from dataclasses import dataclass
import math
from typing import Any

from django.db import models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value
from django.db.models.aggregates import AggregateFilter
from django.db.models.expressions import BaseExpression, Combinable, CombinedExpression, OrderBy, Star
from django.db.models.functions import Coalesce
from django.db.models.query import QuerySet

from stochelo._native import NativeAgg, NativeExpr, NativeFilter
from stochelo.schema import (
    STANDARD_LOOKUP_CLASSES,
    FieldSpec,
    JoinEdge,
    ModelNativeSchema,
    get_native_schema,
    get_reverse_rels_by_accessor,
    get_reverse_rels_by_query_name,
)

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1

TEXT_LOOKUPS = frozenset(
    {
        "iexact",
        "contains",
        "icontains",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
    }
)

EXPR_CMP_LOOKUPS = frozenset({"exact", "gt", "gte", "lt", "lte"})
NUMERIC_KINDS = frozenset({"int", "float"})
ARITH_OPS = frozenset({"+", "-", "*", "/"})
SUPPORTED_AGG_TYPES = (Count, Sum, Min, Max, Avg)


@dataclass(frozen=True)
class DeferredDbPrep:
    field: models.Field
    value: Any
    lookup_name: str


@dataclass(frozen=True)
class ScalarExprMeta:
    native_expr: NativeExpr
    value_kind: str
    is_col: bool
    nullable: bool
    col_ref: tuple[str | None, str] | None = None


@dataclass(frozen=True)
class AggMeta:
    alias: str
    native_agg: NativeAgg
    coerce_kind: str
    empty_default: Any
    nullable: bool
    value_kind: str


@dataclass(frozen=True)
class AnnotationMeta:
    alias: str
    is_agg: bool
    scalar: ScalarExprMeta | None = None
    agg: AggMeta | None = None


def _field_value_kind(spec: FieldSpec) -> str:
    if spec.is_fast_int:
        return "int"
    if spec.is_fast_float:
        return "float"
    if spec.is_fast_str:
        return "str"
    if spec.is_boolean:
        return "bool"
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
    if left_kind in NUMERIC_KINDS and right_kind in NUMERIC_KINDS:
        return True
    return left_kind == right_kind


def _prep_kind_value(kind: str, value: Any) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if kind == "int":
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, value
        if type(value) is float and math.isfinite(value):
            return True, value
        return False, None
    if kind == "float":
        if type(value) in (float, int) and math.isfinite(float(value)):
            return True, float(value)
        return False, None
    if kind == "str":
        if type(value) is str:
            return True, value
        return False, None
    if kind == "bool":
        if type(value) is bool:
            return True, value
        return False, None
    return False, None


def coerce_output_value(val: Any, coerce_kind: str, is_sqlite: bool) -> Any:
    if val is None:
        return 0 if coerce_kind == "count" else None
    if coerce_kind == "count":
        return int(val)
    if coerce_kind == "avg_float":
        return float(val)
    if coerce_kind == "sum_int":
        return int(val)
    if coerce_kind == "sum_float":
        return float(val)
    if coerce_kind == "float":
        return float(val)
    if coerce_kind == "bool_sqlite":
        return bool(val) if is_sqlite else val
    return val


def _lookup_class_is_standard(field: models.Field, lookup_name: str) -> bool:
    expected = STANDARD_LOOKUP_CLASSES.get(lookup_name)
    if expected is None:
        return False
    actual = field.get_lookup(lookup_name)
    if actual is None:
        return False
    if actual is expected:
        return True
    if issubclass(actual, expected) and actual.__module__ in (
        "django.db.models.lookups",
        "django.db.models.fields.related_lookups",
    ):
        return True
    return False


def _prep_scalar_value(
    spec: FieldSpec,
    value: Any,
    lookup_name: str,
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None

    if spec.is_foreign_key:
        fk = spec.field
        if isinstance(value, models.Model):
            if not isinstance(value, fk.related_model):
                return False, None
            if value.pk is None:
                return False, None
            pk_val = getattr(value, fk.target_field.attname)
            if pk_val is None:
                return False, None
            value = pk_val

    if spec.is_fast_int:
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, value
        return False, None

    if spec.is_fast_str:
        if type(value) is str:
            return True, value
        return False, None

    if spec.is_boolean:
        if type(value) is bool:
            return True, value
        return False, None

    if spec.is_fast_float:
        if type(value) in (float, int) and math.isfinite(float(value)):
            return True, float(value)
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


def resolve_join_path(
    base_schema: ModelNativeSchema,
    segments: list[str] | tuple[str, ...],
    *,
    allow_multi_valued: bool,
    for_select_related: bool,
) -> tuple[list[JoinEdge] | None, ModelNativeSchema | None, str | None, bool, str | None]:
    """Walk an arbitrary-length relation path (`a__b__c`) across forward FKs/O2Os,
    reverse O2Os, and (when `allow_multi_valued=True`) reverse FKs."""
    cur_schema = base_schema
    cur_key: str | None = None
    edges: list[JoinEdge] = []
    has_multi_valued = False

    for seg in segments:
        fk = cur_schema.forward_fks_by_name.get(seg)
        if fk is not None:
            target_schema = get_native_schema(fk.target_model)
            if target_schema is None:
                return None, None, None, False, "model_inheritance_or_proxy"
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            edges.append(
                JoinEdge(
                    join_key=next_key,
                    parent_join_key=cur_key,
                    left_col=fk.fk_col,
                    target_schema=target_schema,
                    right_col=fk.target_join_col,
                    nullable=fk.nullable,
                    is_multi_valued=False,
                    cache_name=fk.fk_name,
                    reverse_cache_name=fk.reverse_cache_name,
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
            if target_schema is None:
                return None, None, None, False, "model_inheritance_or_proxy"
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            edges.append(
                JoinEdge(
                    join_key=next_key,
                    parent_join_key=cur_key,
                    left_col=rev.source_col,
                    target_schema=target_schema,
                    right_col=rev.target_fk_col,
                    nullable=True,
                    is_multi_valued=(not rev.is_one_to_one),
                    cache_name=rev.cache_name,
                    reverse_cache_name=(rev.target_fk_name if rev.is_one_to_one else None),
                )
            )
            cur_schema = target_schema
            cur_key = next_key
            continue

        return None, None, None, False, "has_joins_or_relations"

    return edges, cur_schema, cur_key, has_multi_valued, None


def _record_edges(
    required_joins: dict[str, JoinEdge],
    edges: list[JoinEdge],
) -> None:
    for edge in edges:
        if edge.join_key not in required_joins:
            required_joins[edge.join_key] = edge


def build_native_scalar_expr(
    schema: ModelNativeSchema,
    expr: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    allow_other_col: bool = False,
    allow_multi_valued: bool = False,
) -> tuple[ScalarExprMeta | None, str | None]:
    expr_type = type(expr)

    if expr_type is F:
        name = expr.name
        if not isinstance(name, str) or not name:
            return None, "has_annotations_or_expressions"
        if name in annotations:
            ann = annotations[name]
            if ann.is_agg or ann.scalar is None:
                return None, "has_annotations_or_expressions"
            if ann.scalar.value_kind == "other" and not allow_other_col:
                return None, "has_annotations_or_expressions"
            return ann.scalar, None

        if "__" in name:
            parts = name.split("__")
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=allow_multi_valued,
                for_select_related=False,
            )
            if reason is None and edges is not None and target_schema is not None and join_key is not None:
                target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
                if target_spec is not None:
                    kind = _field_value_kind(target_spec)
                    if kind == "other" and not allow_other_col:
                        return None, "has_annotations_or_expressions"
                    _record_edges(required_joins, edges)
                    eff_nullable = any(e.nullable for e in edges) or target_spec.nullable
                    return (
                        ScalarExprMeta(
                            native_expr=NativeExpr.col(target_spec.column, join_key),
                            value_kind=kind,
                            is_col=True,
                            nullable=eff_nullable,
                            col_ref=(join_key, target_spec.column),
                        ),
                        None,
                    )
            # Check if the full path terminates at a reverse relation (e.g. Count("author__books"))
            edges_full, target_schema_full, join_key_full, _, reason_full = resolve_join_path(
                schema,
                parts,
                allow_multi_valued=allow_multi_valued,
                for_select_related=False,
            )
            if (
                reason_full is None
                and edges_full is not None
                and target_schema_full is not None
                and join_key_full is not None
                and allow_other_col
            ):
                pk_spec = target_schema_full.pk_spec
                kind = _field_value_kind(pk_spec)
                _record_edges(required_joins, edges_full)
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.col(pk_spec.column, join_key_full),
                        value_kind=kind,
                        is_col=True,
                        nullable=True,
                        col_ref=(join_key_full, pk_spec.column),
                    ),
                    None,
                )
            return None, reason or "has_joins_or_relations"

        spec = schema.fields_by_lookup_name.get(name)
        if spec is not None:
            kind = _field_value_kind(spec)
            if kind == "other" and not allow_other_col:
                return None, "has_annotations_or_expressions"
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.col(spec.column, None),
                    value_kind=kind,
                    is_col=True,
                    nullable=spec.nullable,
                    col_ref=(None, spec.column),
                ),
                None,
            )

        # Single-segment reverse relation in Count("books") / Count("profile")
        if allow_other_col:
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema,
                [name],
                allow_multi_valued=allow_multi_valued,
                for_select_related=False,
            )
            if reason is None and edges is not None and target_schema is not None and join_key is not None:
                pk_spec = target_schema.pk_spec
                kind = _field_value_kind(pk_spec)
                _record_edges(required_joins, edges)
                return (
                    ScalarExprMeta(
                        native_expr=NativeExpr.col(pk_spec.column, join_key),
                        value_kind=kind,
                        is_col=True,
                        nullable=True,
                        col_ref=(join_key, pk_spec.column),
                    ),
                    None,
                )
        return None, "has_joins_or_relations"

    if expr_type is Value:
        if _has_explicit_output_field(expr):
            return None, "has_annotations_or_expressions"
        val = expr.value
        if val is None:
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(None),
                    value_kind="null",
                    is_col=False,
                    nullable=True,
                ),
                None,
            )
        if type(val) is bool:
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(val),
                    value_kind="bool",
                    is_col=False,
                    nullable=False,
                ),
                None,
            )
        if type(val) is int and I64_MIN <= val <= I64_MAX:
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(val),
                    value_kind="int",
                    is_col=False,
                    nullable=False,
                ),
                None,
            )
        if type(val) is float and math.isfinite(val):
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(val),
                    value_kind="float",
                    is_col=False,
                    nullable=False,
                ),
                None,
            )
        if type(val) is str:
            return (
                ScalarExprMeta(
                    native_expr=NativeExpr.lit(val),
                    value_kind="str",
                    is_col=False,
                    nullable=False,
                ),
                None,
            )
        return None, "has_annotations_or_expressions"

    if expr_type is CombinedExpression:
        if _has_explicit_output_field(expr):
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
        )
        if reason is not None or right_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if left_meta.value_kind not in NUMERIC_KINDS or right_meta.value_kind not in NUMERIC_KINDS:
            return None, "has_annotations_or_expressions"
        res_kind = (
            "float"
            if (left_meta.value_kind == "float" or right_meta.value_kind == "float")
            else "int"
        )
        res_nullable = (op == "/") or left_meta.nullable or right_meta.nullable
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.bin_op(op, left_meta.native_expr, right_meta.native_expr),
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
            ),
            None,
        )

    if expr_type is Coalesce:
        if _has_explicit_output_field(expr) or getattr(expr, "extra", None):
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
            )
            if reason is not None or sub_meta is None:
                return None, reason or "has_annotations_or_expressions"
            parsed.append(sub_meta)
        non_null_kinds = {p.value_kind for p in parsed if p.value_kind != "null"}
        if len(non_null_kinds) != 1:
            return None, "has_annotations_or_expressions"
        res_kind = next(iter(non_null_kinds))
        if res_kind == "other":
            return None, "has_annotations_or_expressions"
        res_nullable = all(p.nullable for p in parsed)
        return (
            ScalarExprMeta(
                native_expr=NativeExpr.coalesce([p.native_expr for p in parsed]),
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def build_native_agg(
    schema: ModelNativeSchema,
    alias: str,
    agg_obj: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    allow_multi_valued: bool = True,
) -> tuple[AggMeta | None, str | None]:
    agg_type = type(agg_obj)
    if agg_type not in SUPPORTED_AGG_TYPES:
        return None, "has_annotations_or_expressions"
    if (
        getattr(agg_obj, "order_by", None) is not None
        or getattr(agg_obj, "extra", None)
        or _has_explicit_output_field(agg_obj)
    ):
        return None, "has_annotations_or_expressions"

    src_exprs = getattr(agg_obj, "source_expressions", None)
    if not src_exprs or len(src_exprs) != 1:
        return None, "has_annotations_or_expressions"

    is_distinct = bool(getattr(agg_obj, "distinct", False))
    if agg_type is not Count and is_distinct:
        return None, "has_annotations_or_expressions"

    raw_default = getattr(agg_obj, "default", None)
    def_val: Any = None
    has_default = False
    if raw_default is not None:
        if agg_type is Count:
            return None, "has_annotations_or_expressions"
        if type(raw_default) is Value:
            if _has_explicit_output_field(raw_default):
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
        wf, hf, flt_joins, flt_reason, flt_empty = build_native_filter(
            schema,
            (q_cond,),
            {},
            annotations=annotations,
            under_negation=False,
            existing_multi_valued_joins=frozenset(),
        )
        if flt_reason is not None or hf is not None:
            return None, flt_reason or "has_annotations_or_expressions"
        if not flt_empty and wf is not None:
            native_agg_filter = wf
            for k, edge in flt_joins.items():
                if k not in required_joins:
                    required_joins[k] = edge

    src0 = src_exprs[0]

    if agg_type is Count:
        if isinstance(src0, Star):
            if is_distinct:
                return None, "has_annotations_or_expressions"
            native_agg = NativeAgg.make(alias, "count_star", None, False, None, native_agg_filter)
        else:
            src_meta, reason = build_native_scalar_expr(
                schema,
                src0,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
            )
            if reason is not None or src_meta is None:
                return None, reason or "has_annotations_or_expressions"
            native_agg = NativeAgg.make(
                alias, "count", src_meta.native_expr, is_distinct, None, native_agg_filter
            )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="count",
                empty_default=0,
                nullable=False,
                value_kind="int",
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
    )
    if reason is not None or src_meta is None:
        return None, reason or "has_annotations_or_expressions"

    if agg_type is Sum:
        if src_meta.value_kind not in NUMERIC_KINDS:
            return None, "has_annotations_or_expressions"
        if has_default:
            if type(def_val) is int and I64_MIN <= def_val <= I64_MAX:
                pass
            elif type(def_val) is float and math.isfinite(def_val):
                pass
            else:
                return None, "has_annotations_or_expressions"
        coerce_kind = (
            "sum_float"
            if (src_meta.value_kind == "float" or type(def_val) is float)
            else "sum_int"
        )
        val_kind = "float" if coerce_kind == "sum_float" else "int"
        native_agg = NativeAgg.make(
            alias,
            "sum",
            src_meta.native_expr,
            False,
            def_val if has_default else None,
            native_agg_filter,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=coerce_kind,
                empty_default=def_val if has_default else None,
                nullable=(not has_default) or (def_val is None),
                value_kind=val_kind,
            ),
            None,
        )

    if agg_type is Avg:
        if src_meta.value_kind not in NUMERIC_KINDS:
            return None, "has_annotations_or_expressions"
        if has_default:
            if type(def_val) is int and I64_MIN <= def_val <= I64_MAX:
                pass
            elif type(def_val) is float and math.isfinite(def_val):
                pass
            else:
                return None, "has_annotations_or_expressions"
        native_agg = NativeAgg.make(
            alias,
            "avg",
            src_meta.native_expr,
            False,
            def_val if has_default else None,
            native_agg_filter,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind="avg_float",
                empty_default=def_val if has_default else None,
                nullable=(not has_default) or (def_val is None),
                value_kind="float",
            ),
            None,
        )

    if agg_type in (Min, Max):
        if src_meta.value_kind not in ("int", "float", "str", "bool"):
            return None, "has_annotations_or_expressions"
        if has_default:
            ok_def, prepped_def = _prep_kind_value(src_meta.value_kind, def_val)
            if not ok_def:
                return None, "has_annotations_or_expressions"
            if src_meta.value_kind == "int" and type(def_val) is not int:
                return None, "has_annotations_or_expressions"
            def_val = prepped_def
        func_name = "min" if agg_type is Min else "max"
        coerce_kind = "bool_sqlite" if src_meta.value_kind == "bool" else "none"
        native_agg = NativeAgg.make(
            alias,
            func_name,
            src_meta.native_expr,
            False,
            def_val if has_default else None,
            native_agg_filter,
        )
        return (
            AggMeta(
                alias=alias,
                native_agg=native_agg,
                coerce_kind=coerce_kind,
                empty_default=def_val if has_default else None,
                nullable=(not has_default) or (def_val is None),
                value_kind=src_meta.value_kind,
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def _build_lookup_atom(
    spec: FieldSpec,
    lookup_name: str,
    value: Any,
    join_key: str | None,
) -> tuple[NativeFilter | None, str | None]:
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
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "exact", prepped, join_key), None

    if lookup_name in ("gt", "gte", "lt", "lte"):
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = _prep_scalar_value(spec, value, lookup_name)
        if not ok:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, lookup_name, prepped, join_key), None

    if lookup_name in TEXT_LOOKUPS:
        if type(value) is not str:
            return None, "has_unsupported_lookup"
        if not spec.is_fast_str:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, lookup_name, value, join_key), None

    if lookup_name == "in":
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        prepped_items: list[Any] = []
        for item in value:
            if item is None:
                prepped_items.append(None)
                continue
            ok, prepped = _prep_scalar_value(spec, item, "in")
            if not ok:
                return None, "has_unsupported_lookup"
            prepped_items.append(prepped)
        return NativeFilter.atom(spec.column, "in", prepped_items, join_key), None

    if lookup_name == "range":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if lo_raw is None or hi_raw is None:
            return None, "has_unsupported_lookup"
        ok_lo, lo = _prep_scalar_value(spec, lo_raw, "range")
        ok_hi, hi = _prep_scalar_value(spec, hi_raw, "range")
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "range", (lo, hi), join_key), None

    return None, "has_unsupported_lookup"


def _build_reverse_rel_atom(
    target_schema: ModelNativeSchema,
    join_key: str,
    lookup_name: str,
    value: Any,
) -> tuple[NativeFilter | None, str | None]:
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
    if lookup_name == "in":
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        items: list[Any] = []
        for item in value:
            if item is None:
                items.append(None)
                continue
            ok, prepped = _prep_target_pk_value(target_schema, item)
            if not ok:
                return None, "has_unsupported_lookup"
            items.append(prepped)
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


def _build_col_vs_expr_filter(
    schema: ModelNativeSchema,
    spec: FieldSpec,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
) -> tuple[NativeFilter | None, str | None]:
    if lookup_name not in EXPR_CMP_LOOKUPS:
        return None, "has_annotations_or_expressions"
    if not _lookup_class_is_standard(spec.field, lookup_name):
        return None, "has_unsupported_lookup"
    lhs_kind = _field_value_kind(spec)
    if lhs_kind == "other":
        return None, "has_annotations_or_expressions"
    rhs_meta, reason = build_native_scalar_expr(
        schema, value, annotations, required_joins, allow_multi_valued=False
    )
    if reason is not None or rhs_meta is None:
        return None, reason or "has_annotations_or_expressions"
    if rhs_meta.value_kind == "null":
        return None, "has_annotations_or_expressions"
    if not _kinds_comparable(lhs_kind, rhs_meta.value_kind):
        return None, "has_annotations_or_expressions"
    if under_negation and (not rhs_meta.is_col) and rhs_meta.nullable:
        return None, "has_annotations_or_expressions"
    lhs_expr = NativeExpr.col(spec.column, join_key)
    return NativeFilter.expr_cmp(lhs_expr, lookup_name, rhs_meta.native_expr), None


def _build_annotation_filter(
    schema: ModelNativeSchema,
    ann: AnnotationMeta,
    lookup_name: str,
    value: Any,
    annotations: dict[str, AnnotationMeta],
    required_joins: dict[str, JoinEdge],
    under_negation: bool,
) -> tuple[NativeFilter | None, NativeFilter | None, str | None]:
    if ann.is_agg and ann.agg is not None:
        if isinstance(value, (BaseExpression, Combinable, QuerySet)):
            return None, None, "has_annotations_or_expressions"
        if lookup_name == "isnull":
            if type(value) is not bool:
                return None, None, "has_unsupported_lookup"
            op = "isnull_true" if value else "isnull_false"
            return None, NativeFilter.agg_cmp(ann.agg.native_agg, op, None), None
        if lookup_name == "exact" and value is None:
            return None, NativeFilter.agg_cmp(ann.agg.native_agg, "isnull_true", None), None
        if lookup_name not in EXPR_CMP_LOOKUPS or value is None:
            return None, None, "has_annotations_or_expressions"
        if under_negation and ann.agg.nullable:
            return None, None, "has_annotations_or_expressions"
        ok, prepped = _prep_kind_value(ann.agg.value_kind, value)
        if not ok:
            return None, None, "has_annotations_or_expressions"
        return None, NativeFilter.agg_cmp(ann.agg.native_agg, lookup_name, prepped), None

    if ann.scalar is not None:
        if lookup_name == "isnull":
            if type(value) is not bool:
                return None, None, "has_unsupported_lookup"
            op = "isnull_true" if value else "isnull_false"
            return NativeFilter.expr_cmp(ann.scalar.native_expr, op, None), None, None
        if lookup_name == "exact" and value is None:
            return NativeFilter.expr_cmp(ann.scalar.native_expr, "isnull_true", None), None, None
        if lookup_name not in EXPR_CMP_LOOKUPS:
            return None, None, "has_annotations_or_expressions"
        if isinstance(value, (BaseExpression, Combinable)):
            if isinstance(value, QuerySet):
                return None, None, "has_annotations_or_expressions"
            rhs_meta, reason = build_native_scalar_expr(
                schema, value, annotations, required_joins, allow_multi_valued=False
            )
            if reason is not None or rhs_meta is None or rhs_meta.value_kind == "null":
                return None, None, reason or "has_annotations_or_expressions"
            if not _kinds_comparable(ann.scalar.value_kind, rhs_meta.value_kind):
                return None, None, "has_annotations_or_expressions"
            if under_negation and (
                ((not ann.scalar.is_col) and ann.scalar.nullable)
                or ((not rhs_meta.is_col) and rhs_meta.nullable)
            ):
                return None, None, "has_annotations_or_expressions"
            return (
                NativeFilter.expr_cmp(ann.scalar.native_expr, lookup_name, rhs_meta.native_expr),
                None,
                None,
            )
        if value is None:
            return None, None, "has_annotations_or_expressions"
        if under_negation and (not ann.scalar.is_col) and ann.scalar.nullable:
            return None, None, "has_annotations_or_expressions"
        ok, prepped = _prep_kind_value(ann.scalar.value_kind, value)
        if not ok:
            return None, None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_cmp(ann.scalar.native_expr, lookup_name, NativeExpr.lit(prepped)),
            None,
            None,
        )

    return None, None, "has_annotations_or_expressions"


def _check_multi_valued_allowed(
    edges: list[JoinEdge],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
) -> bool:
    for edge in edges:
        if edge.is_multi_valued:
            if under_negation or edge.join_key in existing_multi_valued_joins:
                return False
    return True


def _build_atom_filter(
    schema: ModelNativeSchema,
    key: str,
    value: Any,
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
) -> tuple[NativeFilter | None, NativeFilter | None, str | None]:
    if not isinstance(key, str) or not key:
        return None, None, "has_unsupported_lookup"

    if isinstance(value, QuerySet):
        return None, None, "has_annotations_or_expressions"

    parts = key.split("__")

    if annotations and len(parts) in (1, 2) and parts[0] in annotations:
        ann = annotations[parts[0]]
        lookup_name = "exact" if len(parts) == 1 else parts[1]
        return _build_annotation_filter(
            schema, ann, lookup_name, value, annotations, required_joins, under_negation
        )

    is_expr_rhs = isinstance(value, (BaseExpression, Combinable))
    allow_mv = not under_negation

    if len(parts) == 1:
        spec = schema.fields_by_lookup_name.get(parts[0])
        if spec is not None:
            if is_expr_rhs:
                wf, reason = _build_col_vs_expr_filter(
                    schema, spec, "exact", value, None, annotations, required_joins, under_negation
                )
                return wf, None, reason
            wf, reason = _build_lookup_atom(spec, "exact", value, None)
            return wf, None, reason
        # Check reverse O2O or reverse FK exact match (e.g. filter(profile=p) / filter(books=b))
        if not is_expr_rhs:
            edges, target_schema, join_key, has_mv, reason = resolve_join_path(
                schema, parts, allow_multi_valued=allow_mv, for_select_related=False
            )
            if (
                reason is None
                and edges is not None
                and target_schema is not None
                and join_key is not None
                and _check_multi_valued_allowed(edges, under_negation, existing_multi_valued_joins)
            ):
                wf, atom_reason = _build_reverse_rel_atom(target_schema, join_key, "exact", value)
                if atom_reason is not None:
                    return None, None, atom_reason
                _record_edges(required_joins, edges)
                return wf, None, None
        return None, None, "has_joins_or_relations"

    # Fast check for base field + lookup (e.g. score__gt=10 or fk__isnull=True when part1 is not a field on fk)
    if len(parts) == 2:
        part0, part1 = parts
        fk_spec = schema.forward_fks_by_name.get(part0)
        if fk_spec is not None:
            target_schema = get_native_schema(fk_spec.target_model)
            if target_schema is not None and part1 in target_schema.fields_by_lookup_name:
                target_spec = target_schema.fields_by_lookup_name[part1]
                edge = JoinEdge(
                    join_key=fk_spec.fk_name,
                    parent_join_key=None,
                    left_col=fk_spec.fk_col,
                    target_schema=target_schema,
                    right_col=fk_spec.target_join_col,
                    nullable=fk_spec.nullable,
                    is_multi_valued=False,
                    cache_name=fk_spec.fk_name,
                    reverse_cache_name=fk_spec.reverse_cache_name,
                )
                if is_expr_rhs:
                    wf, reason = _build_col_vs_expr_filter(
                        schema,
                        target_spec,
                        "exact",
                        value,
                        fk_spec.fk_name,
                        annotations,
                        required_joins,
                        under_negation,
                    )
                else:
                    wf, reason = _build_lookup_atom(target_spec, "exact", value, fk_spec.fk_name)
                if reason is not None:
                    return None, None, reason
                _record_edges(required_joins, [edge])
                return wf, None, None
            base_fk_field_spec = schema.fields_by_lookup_name[part0]
            if _field_name_exists_on_related(base_fk_field_spec, part1):
                return None, None, "has_joins_or_relations"
            if is_expr_rhs:
                wf, reason = _build_col_vs_expr_filter(
                    schema,
                    base_fk_field_spec,
                    part1,
                    value,
                    None,
                    annotations,
                    required_joins,
                    under_negation,
                )
            else:
                wf, reason = _build_lookup_atom(base_fk_field_spec, part1, value, None)
            return wf, None, reason

        spec = schema.fields_by_lookup_name.get(part0)
        if spec is not None:
            if is_expr_rhs:
                wf, reason = _build_col_vs_expr_filter(
                    schema, spec, part1, value, None, annotations, required_joins, under_negation
                )
            else:
                wf, reason = _build_lookup_atom(spec, part1, value, None)
            return wf, None, reason

    # General multi-hop path resolution (supports 1..N hops across forward FKs, reverse O2Os, reverse FKs):
    # Priority 1: parts[:-1] is a join path and parts[-1] is a concrete field on the final model (exact).
    edges1, target_schema1, join_key1, _, reason1 = resolve_join_path(
        schema, parts[:-1], allow_multi_valued=allow_mv, for_select_related=False
    )
    if (
        reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] in target_schema1.fields_by_lookup_name
        and _check_multi_valued_allowed(edges1, under_negation, existing_multi_valued_joins)
    ):
        target_spec = target_schema1.fields_by_lookup_name[parts[-1]]
        if is_expr_rhs:
            wf, reason = _build_col_vs_expr_filter(
                schema,
                target_spec,
                "exact",
                value,
                join_key1,
                annotations,
                required_joins,
                under_negation,
            )
        else:
            wf, reason = _build_lookup_atom(target_spec, "exact", value, join_key1)
        if reason is not None:
            return None, None, reason
        _record_edges(required_joins, edges1)
        return wf, None, None

    # Priority 2: parts[:-1] is a join path ending in a reverse relation + lookup (e.g. profile__isnull=True, books__in=[...])
    if (
        not is_expr_rhs
        and reason1 is None
        and edges1 is not None
        and target_schema1 is not None
        and join_key1 is not None
        and parts[-1] in ("isnull", "exact", "in")
        and parts[-1] not in target_schema1.fields_by_lookup_name
        and _check_multi_valued_allowed(edges1, under_negation, existing_multi_valued_joins)
    ):
        # Ensure parts[-1] is not a reverse relation on target_schema1 either
        if parts[-1] not in get_reverse_rels_by_query_name(target_schema1):
            wf, atom_reason = _build_reverse_rel_atom(target_schema1, join_key1, parts[-1], value)
            if atom_reason is not None:
                return None, None, atom_reason
            _record_edges(required_joins, edges1)
            return wf, None, None

    # Priority 3: parts[:-2] is a join path, parts[-2] is a concrete field, parts[-1] is a lookup
    if len(parts) >= 3:
        edges2, target_schema2, join_key2, _, reason2 = resolve_join_path(
            schema, parts[:-2], allow_multi_valued=allow_mv, for_select_related=False
        )
        if (
            reason2 is None
            and edges2 is not None
            and target_schema2 is not None
            and join_key2 is not None
            and _check_multi_valued_allowed(edges2, under_negation, existing_multi_valued_joins)
        ):
            target_field_name = parts[-2]
            lookup_name = parts[-1]
            target_spec = target_schema2.fields_by_lookup_name.get(target_field_name)
            if target_spec is not None:
                if target_spec.is_foreign_key and target_field_name == target_spec.name:
                    if _field_name_exists_on_related(target_spec, lookup_name):
                        return None, None, "has_joins_or_relations"
                if is_expr_rhs:
                    wf, reason = _build_col_vs_expr_filter(
                        schema,
                        target_spec,
                        lookup_name,
                        value,
                        join_key2,
                        annotations,
                        required_joins,
                        under_negation,
                    )
                else:
                    wf, reason = _build_lookup_atom(target_spec, lookup_name, value, join_key2)
                if reason is not None:
                    return None, None, reason
                _record_edges(required_joins, edges2)
                return wf, None, None

    # Priority 4: entire `parts` is a multi-hop reverse relation exact filter (e.g. author__profile=p)
    if not is_expr_rhs:
        edges3, target_schema3, join_key3, _, reason3 = resolve_join_path(
            schema, parts, allow_multi_valued=allow_mv, for_select_related=False
        )
        if (
            reason3 is None
            and edges3 is not None
            and target_schema3 is not None
            and join_key3 is not None
            and _check_multi_valued_allowed(edges3, under_negation, existing_multi_valued_joins)
        ):
            wf, atom_reason = _build_reverse_rel_atom(target_schema3, join_key3, "exact", value)
            if atom_reason is not None:
                return None, None, atom_reason
            _record_edges(required_joins, edges3)
            return wf, None, None

    return None, None, "has_joins_or_relations"


def _combine_filters(filters: list[NativeFilter], connector: str) -> NativeFilter:
    combined = filters[0]
    for nxt in filters[1:]:
        if connector == Q.AND:
            combined = NativeFilter.combine_and(combined, nxt)
        else:
            combined = NativeFilter.combine_or(combined, nxt)
    return combined


def _build_q_filter(
    schema: ModelNativeSchema,
    q_obj: Q,
    required_joins: dict[str, JoinEdge],
    annotations: dict[str, AnnotationMeta],
    under_negation: bool,
    existing_multi_valued_joins: frozenset[str],
) -> tuple[NativeFilter | None, NativeFilter | None, str | None, bool]:
    if type(q_obj) is not Q:
        return None, None, "has_annotations_or_expressions", False
    if q_obj.connector not in (Q.AND, Q.OR):
        return None, None, "has_unsupported_lookup", False

    child_negated = under_negation or bool(q_obj.negated)
    where_children: list[NativeFilter] = []
    having_children: list[NativeFilter] = []

    for child in q_obj.children:
        if isinstance(child, Q):
            w_sub, h_sub, reason, is_empty = _build_q_filter(
                schema,
                child,
                required_joins,
                annotations,
                child_negated,
                existing_multi_valued_joins,
            )
            if reason is not None:
                return None, None, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_children.append(w_sub)
                if h_sub is not None:
                    having_children.append(h_sub)
        elif isinstance(child, tuple) and len(child) == 2:
            key, val = child
            w_atom, h_atom, reason = _build_atom_filter(
                schema,
                key,
                val,
                required_joins,
                annotations,
                child_negated,
                existing_multi_valued_joins,
            )
            if reason is not None:
                return None, None, reason, False
            if w_atom is not None:
                where_children.append(w_atom)
            if h_atom is not None:
                having_children.append(h_atom)
        else:
            return None, None, "has_annotations_or_expressions", False

    if not where_children and not having_children:
        return None, None, None, True

    if where_children and having_children:
        if q_obj.connector != Q.AND or q_obj.negated or under_negation:
            return None, None, "has_annotations_or_expressions", False
        return (
            _combine_filters(where_children, Q.AND),
            _combine_filters(having_children, Q.AND),
            None,
            False,
        )

    if where_children:
        combined = _combine_filters(where_children, q_obj.connector)
        if q_obj.negated:
            combined = NativeFilter.negate(combined)
        return combined, None, None, False

    combined_h = _combine_filters(having_children, q_obj.connector)
    if q_obj.negated:
        combined_h = NativeFilter.negate(combined_h)
    return None, combined_h, None, False


def build_native_filter(
    schema: ModelNativeSchema,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    annotations: dict[str, AnnotationMeta] | None = None,
    under_negation: bool = False,
    existing_multi_valued_joins: frozenset[str] = frozenset(),
) -> tuple[
    NativeFilter | None,
    NativeFilter | None,
    dict[str, JoinEdge],
    str | None,
    bool,
]:
    ann_map = annotations or {}
    where_parts: list[NativeFilter] = []
    having_parts: list[NativeFilter] = []
    required_joins: dict[str, JoinEdge] = {}

    for arg in args:
        if isinstance(arg, Q):
            w_sub, h_sub, reason, is_empty = _build_q_filter(
                schema,
                arg,
                required_joins,
                ann_map,
                under_negation,
                existing_multi_valued_joins,
            )
            if reason is not None:
                return None, None, {}, reason, False
            if not is_empty:
                if w_sub is not None:
                    where_parts.append(w_sub)
                if h_sub is not None:
                    having_parts.append(h_sub)
        else:
            return None, None, {}, "has_annotations_or_expressions", False

    for key, val in kwargs.items():
        w_atom, h_atom, reason = _build_atom_filter(
            schema,
            key,
            val,
            required_joins,
            ann_map,
            under_negation,
            existing_multi_valued_joins,
        )
        if reason is not None:
            return None, None, {}, reason, False
        if w_atom is not None:
            where_parts.append(w_atom)
        if h_atom is not None:
            having_parts.append(h_atom)

    if not where_parts and not having_parts:
        return None, None, {}, None, True

    if under_negation and where_parts and having_parts:
        return None, None, {}, "has_annotations_or_expressions", False

    combined_w = _combine_filters(where_parts, Q.AND) if where_parts else None
    combined_h = _combine_filters(having_parts, Q.AND) if having_parts else None
    return combined_w, combined_h, required_joins, None, False


def build_native_order_by(
    schema: ModelNativeSchema,
    field_names: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta] | None = None,
    selected_agg_aliases: frozenset[str] = frozenset(),
) -> tuple[
    list[tuple[str, Any, bool]] | None,
    dict[str, JoinEdge],
    str | None,
    bool,
]:
    ann_map = annotations or {}
    items: list[tuple[str, Any, bool]] = []
    required_joins: dict[str, JoinEdge] = {}
    has_non_col = False

    for item in field_names:
        if isinstance(item, OrderBy):
            if item.nulls_first is not None or item.nulls_last is not None:
                return None, {}, "has_annotations_or_expressions", False
            inner = item.expression
            desc = bool(item.descending)
            if type(inner) is F and inner.name in selected_agg_aliases:
                items.append(("alias", inner.name, desc))
                has_non_col = True
                continue
            expr_meta, reason = build_native_scalar_expr(
                schema, inner, ann_map, required_joins, allow_other_col=True, allow_multi_valued=False
            )
            if reason is not None or expr_meta is None:
                return None, {}, reason or "has_annotations_or_expressions", False
            if expr_meta.col_ref is not None:
                items.append(("col", expr_meta.col_ref, desc))
            else:
                items.append(("expr", expr_meta.native_expr, desc))
                has_non_col = True
            continue

        if type(item) is F:
            if item.name in selected_agg_aliases:
                items.append(("alias", item.name, False))
                has_non_col = True
                continue
            expr_meta, reason = build_native_scalar_expr(
                schema, item, ann_map, required_joins, allow_other_col=True, allow_multi_valued=False
            )
            if reason is not None or expr_meta is None:
                return None, {}, reason or "has_annotations_or_expressions", False
            if expr_meta.col_ref is not None:
                items.append(("col", expr_meta.col_ref, False))
            else:
                items.append(("expr", expr_meta.native_expr, False))
                has_non_col = True
            continue

        if not isinstance(item, str) or item == "?":
            return None, {}, "has_annotations_or_expressions", False
        descending = item.startswith("-")
        raw = item[1:] if descending else item
        if raw.startswith("+"):
            raw = raw[1:]

        if raw in ann_map:
            ann = ann_map[raw]
            if ann.is_agg:
                if raw not in selected_agg_aliases:
                    return None, {}, "has_annotations_or_expressions", False
                items.append(("alias", raw, descending))
                has_non_col = True
                continue
            if ann.scalar is not None:
                if ann.scalar.col_ref is not None:
                    items.append(("col", ann.scalar.col_ref, descending))
                else:
                    items.append(("expr", ann.scalar.native_expr, descending))
                    has_non_col = True
                continue

        if "__" in raw:
            parts = raw.split("__")
            edges, target_schema, join_key, _, reason = resolve_join_path(
                schema, parts[:-1], allow_multi_valued=False, for_select_related=False
            )
            if reason is not None or edges is None or target_schema is None or join_key is None:
                return None, {}, reason or "has_joins_or_relations", False
            target_field_name = parts[-1]
            target_spec = target_schema.fields_by_lookup_name.get(target_field_name)
            if target_spec is None or (
                target_spec.is_foreign_key and target_field_name == target_spec.name
            ):
                # Multi-hop ending in FK with Meta.ordering falls back cleanly
                return None, {}, "has_joins_or_relations", False
            _record_edges(required_joins, edges)
            items.append(("col", (join_key, target_spec.column), descending))
            continue

        fk_spec = schema.forward_fks_by_name.get(raw)
        if fk_spec is not None:
            target_schema = get_native_schema(fk_spec.target_model)
            if target_schema is None or target_schema.has_unsupported_default_ordering:
                return None, {}, "has_joins_or_relations", False
            if not target_schema.default_ordering:
                items.append(("col", (None, fk_spec.fk_col), descending))
            else:
                edge = JoinEdge(
                    join_key=fk_spec.fk_name,
                    parent_join_key=None,
                    left_col=fk_spec.fk_col,
                    target_schema=target_schema,
                    right_col=fk_spec.target_join_col,
                    nullable=fk_spec.nullable,
                    is_multi_valued=False,
                    cache_name=fk_spec.fk_name,
                    reverse_cache_name=fk_spec.reverse_cache_name,
                )
                _record_edges(required_joins, [edge])
                for _, t_col, t_desc in target_schema.default_ordering:
                    items.append(("col", (fk_spec.fk_name, t_col), t_desc ^ descending))
            continue

        spec = schema.fields_by_lookup_name.get(raw)
        if spec is None:
            return None, {}, "has_joins_or_relations", False
        items.append(("col", (None, spec.column), descending))

    return items, required_joins, None, has_non_col


def build_native_select_fields(
    schema: ModelNativeSchema,
    fields: tuple[Any, ...],
    annotations: dict[str, AnnotationMeta] | None = None,
) -> tuple[
    tuple[str, ...] | None,
    tuple[tuple[str, Any], ...] | None,
    dict[str, JoinEdge],
    str | None,
]:
    ann_map = annotations or {}
    if not fields:
        out_keys = list(schema.attnames)
        out_items: list[tuple[str, Any]] = [("col", (None, col)) for col in schema.columns]
        for alias, ann in ann_map.items():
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
                schema, parts[:-1], allow_multi_valued=True, for_select_related=False
            )
            if reason is None and edges is not None and target_schema is not None and join_key is not None:
                target_spec = target_schema.fields_by_lookup_name.get(parts[-1])
                if target_spec is not None:
                    _record_edges(required_joins, edges)
                    out_keys.append(item)
                    out_items.append(("col", (join_key, target_spec.column)))
                    continue
            return None, None, {}, reason or "has_joins_or_relations"

        spec = schema.fields_by_lookup_name.get(item)
        if spec is not None:
            out_keys.append(item)
            out_items.append(("col", (None, spec.column)))
            continue

        # Reverse relation PK selection (e.g. Author.objects.values("id", "books"))
        edges_rev, target_schema_rev, join_key_rev, _, reason_rev = resolve_join_path(
            schema, [item], allow_multi_valued=True, for_select_related=False
        )
        if (
            reason_rev is None
            and edges_rev is not None
            and target_schema_rev is not None
            and join_key_rev is not None
        ):
            _record_edges(required_joins, edges_rev)
            out_keys.append(item)
            out_items.append(("col", (join_key_rev, target_schema_rev.pk_column)))
            continue

        return None, None, {}, "has_joins_or_relations"

    return tuple(out_keys), tuple(out_items), required_joins, None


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
) -> list[tuple[Any, ...]]:
    if not coercions or not rows:
        return rows
    converted: list[tuple[Any, ...]] = []
    for row in rows:
        mutable = list(row)
        for col_idx, kind in coercions:
            mutable[col_idx] = coerce_output_value(mutable[col_idx], kind, is_sqlite)
        converted.append(tuple(mutable))
    return converted


def _prep_write_scalar(spec: FieldSpec, value: Any) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if value is None:
        return True, None
    if spec.is_fast_int:
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, value
        return False, None
    if spec.is_fast_str:
        if type(value) is str:
            return True, value
        return False, None
    if spec.is_boolean:
        if type(value) is bool:
            return True, value
        return False, None
    if spec.is_fast_float:
        if type(value) is float and math.isfinite(value):
            return True, value
        return False, None
    return False, None


def prepare_create_payload(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[bool, tuple[Any, ...] | None, tuple[Any, ...] | None, dict[str, Any] | None, bool, str | None]:
    provided_by_attname: dict[str, Any] = {}
    fields_cache: dict[str, Any] = {}

    for key, val in kwargs.items():
        if isinstance(val, (BaseExpression, Combinable, QuerySet)):
            return False, None, None, None, False, "has_annotations_or_expressions"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return False, None, None, None, False, "unsupported_filter_or_value"
        if spec.attname in provided_by_attname:
            return False, None, None, None, False, "unsupported_filter_or_value"

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                if not spec.nullable:
                    return False, None, None, None, False, "unsupported_filter_or_value"
                provided_by_attname[spec.attname] = None
                fields_cache[spec.name] = None
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model):
                return False, None, None, None, False, "unsupported_filter_or_value"
            if val.pk is None:
                return False, None, None, None, False, "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return False, None, None, None, False, "unsupported_filter_or_value"
            ok, prepped = _prep_write_scalar(spec, pk_val)
            if not ok:
                return False, None, None, None, False, "unsupported_filter_or_value"
            provided_by_attname[spec.attname] = prepped
            fields_cache[spec.name] = val
            continue

        ok, prepped = _prep_write_scalar(spec, val)
        if not ok:
            return False, None, None, None, False, "unsupported_filter_or_value"
        provided_by_attname[spec.attname] = prepped

    pk_attname = schema.pk_spec.attname
    explicit_pk = provided_by_attname.get(pk_attname)
    include_pk = (not schema.pk_is_auto) or (explicit_pk is not None)

    insert_fields = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
    db_params: list[Any] = []
    all_values: list[Any] = []

    for spec in schema.concrete_fields:
        if spec.attname in provided_by_attname:
            val = provided_by_attname[spec.attname]
        elif spec.attname == pk_attname and not include_pk:
            val = None
        else:
            val = spec.field.get_default()
            if val is not None:
                ok, val = _prep_write_scalar(spec, val)
                if not ok:
                    return False, None, None, None, False, "custom_field_presave_or_default"
        all_values.append(val)
        if include_pk or spec.attname != pk_attname:
            db_params.append(val)

    if len(db_params) != len(insert_fields):
        return False, None, None, None, False, "unsupported_filter_or_value"

    return True, tuple(db_params), tuple(all_values), fields_cache, include_pk, None


def prepare_update_assignments(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[list[tuple[str, Any]] | None, str | None]:
    assignments: list[tuple[str, Any]] = []
    seen_columns: set[str] = set()

    for key, val in kwargs.items():
        if isinstance(val, QuerySet):
            return None, "has_annotations_or_expressions"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return None, "unsupported_filter_or_value"
        if spec.column in seen_columns:
            return None, "unsupported_filter_or_value"
        seen_columns.add(spec.column)

        if isinstance(val, (BaseExpression, Combinable)):
            lhs_kind = _field_value_kind(spec)
            if lhs_kind == "other":
                return None, "has_annotations_or_expressions"
            expr_joins: dict[str, JoinEdge] = {}
            expr_meta, reason = build_native_scalar_expr(
                schema, val, {}, expr_joins, allow_multi_valued=False
            )
            if reason is not None or expr_meta is None:
                return None, reason or "has_annotations_or_expressions"
            if expr_joins:
                return None, "has_joins_or_relations"
            if expr_meta.value_kind != "null":
                if lhs_kind == "int" and expr_meta.value_kind != "int":
                    return None, "has_annotations_or_expressions"
                if lhs_kind == "float" and expr_meta.value_kind not in NUMERIC_KINDS:
                    return None, "has_annotations_or_expressions"
                if lhs_kind in ("str", "bool") and expr_meta.value_kind != lhs_kind:
                    return None, "has_annotations_or_expressions"
            assignments.append((spec.column, expr_meta.native_expr))
            continue

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                assignments.append((spec.column, None))
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model):
                return None, "unsupported_filter_or_value"
            if val.pk is None:
                return None, "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return None, "unsupported_filter_or_value"
            ok, prepped = _prep_write_scalar(spec, pk_val)
            if not ok:
                return None, "unsupported_filter_or_value"
            assignments.append((spec.column, prepped))
            continue

        ok, prepped = _prep_write_scalar(spec, val)
        if not ok:
            return None, "unsupported_filter_or_value"
        assignments.append((spec.column, prepped))

    return assignments, None
