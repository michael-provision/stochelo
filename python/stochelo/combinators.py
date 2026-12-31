import django
import json
from itertools import count
from operator import itemgetter
from typing import Any, Callable

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import DatabaseError, NotSupportedError, connections
from django.db.models import F, sql
from django.db.models.base import ModelState
from django.db.models.expressions import Col, ColPairs, OrderBy, Ref
from django.db.models.query import (
    EmptyQuerySet,
    FlatValuesListIterable,
    MAX_GET_RESULTS,
    ModelIterable,
    NamedValuesListIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.utils import create_namedtuple_class

from stochelo._native import (
    NativeCombinatorPlan,
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    hydrate_models,
    hydrate_named_values_list,
    hydrate_values,
    hydrate_values_list,
)
from stochelo.oplog import _OPS_EMPTY, _iter_ops
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query, new_native_queryset
from stochelo.related_defer import resolve_deferred_projection
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    HAS_FETCH_MODES,
    FieldSpec,
    JoinEdge,
    ModelNativeSchema,
    apply_fetch_mode_to_models,
    can_hydrate_model_natively,
    default_ordering_may_join,
    get_native_schema,
    hydrate_models_from_db,
    is_supported_native_vendor,
    native_connection_fallback,
    resolve_colref_converters,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})

COMBINATOR_ATTRS = frozenset(
    {
        "_native_combinator_plan",
        "_native_combinator_op",
        "_native_combinator_all",
        "_native_combinator_branches",
        "_native_combinator_ops",
        "_native_combinator_visible_cols",
    }
)


def build_antijoin_exists_filter(
    outer_schema: ModelNativeSchema,
    edges: list[JoinEdge],
    lookup_name: str,
    value: Any,
    leaf_filter_builder: Callable[[str | None], tuple[NativeFilter | None, str | None]],
    negated_mv_roots: set[str] | None,
    target_join_key: str | None = None,
) -> tuple[NativeFilter | None, str | None]:
    """Compile a negated multi-valued relation predicate into a correlated `EXISTS(...)`
    subquery (matching Django's `split_exclude` for both positive and NULL/IS NULL lookups)."""
    if outer_schema.is_mti or not edges or not any(e.is_multi_valued for e in edges):
        return None, "has_joins_or_relations"

    eff_target_jk = target_join_key
    if eff_target_jk is None:
        for edge in reversed(edges):
            if not edge.is_mti_parent:
                eff_target_jk = edge.join_key
                break
        if eff_target_jk is None:
            eff_target_jk = edges[-1].join_key

    matches_null = (lookup_name == "isnull" and value is True) or (
        lookup_name == "exact" and value is None
    )
    has_extra_on = any(getattr(e, "extra_on", None) is not None for e in edges)
    has_mti_parent = any(e.is_mti_parent for e in edges)
    use_outer_subq = matches_null or has_extra_on or has_mti_parent or not edges[0].is_multi_valued

    if not use_outer_subq:
        first_edge = edges[0]
        sub_plan = NativeQueryPlan(first_edge.target_schema.native_schema)
        corr = NativeFilter.expr_cmp(
            NativeExpr.col(first_edge.right_col, None),
            "exact",
            NativeExpr.outer_col(first_edge.left_col, None),
        )
        if len(edges) == 1:
            leaf_filter, reason = leaf_filter_builder(None)
            if reason is not None or leaf_filter is None:
                return None, reason or "has_unsupported_lookup"
        else:
            for idx, edge in enumerate(edges[1:]):
                p_key = None if idx == 0 else edge.parent_join_key
                sub_plan = sub_plan.with_join(
                    edge.join_key,
                    edge.left_col,
                    edge.target_schema.table,
                    edge.right_col,
                    edge.nullable,
                    [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields],
                    p_key,
                    getattr(edge, "extra_on", None),
                )
            leaf_filter, reason = leaf_filter_builder(eff_target_jk)
            if reason is not None or leaf_filter is None:
                return None, reason or "has_unsupported_lookup"
        sub_plan = sub_plan.with_filter(NativeFilter.combine_and(corr, leaf_filter), False)
    else:
        sub_plan = NativeQueryPlan(outer_schema.native_schema)
        for edge in edges:
            sub_plan = sub_plan.with_join(
                edge.join_key,
                edge.left_col,
                edge.target_schema.table,
                edge.right_col,
                edge.nullable,
                [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields],
                edge.parent_join_key,
                getattr(edge, "extra_on", None),
            )
        corr = None
        for spec in outer_schema.pk_specs:
            match = NativeFilter.expr_cmp(
                NativeExpr.col(spec.column, None),
                "exact",
                NativeExpr.outer_col(spec.column, None),
            )
            corr = match if corr is None else NativeFilter.combine_and(corr, match)
        leaf_filter, reason = leaf_filter_builder(eff_target_jk)
        if reason is not None or leaf_filter is None:
            return None, reason or "has_unsupported_lookup"
        sub_plan = sub_plan.with_filter(NativeFilter.combine_and(corr, leaf_filter), False)

    if negated_mv_roots is not None:
        negated_mv_roots.add(edges[0].join_key)
    return NativeFilter.exists(sub_plan), None


def _is_force_empty_qs(qs: QuerySet) -> bool:
    comb = getattr(qs, "_native_combinator_plan", None)
    if comb is not None:
        return comb.is_force_empty()
    plan = getattr(qs, "_native_plan", None)
    if plan is not None:
        return plan.is_force_empty()
    if getattr(qs, "_query", None) is not None:
        return qs._query.is_empty()
    return isinstance(qs, EmptyQuerySet)


def _selected_model_ann_items(qs: QuerySet) -> tuple[tuple[str, ...], tuple[tuple[str, Any], ...]]:
    anns = getattr(qs, "_native_annotations", None)
    if not anns:
        return (), ()
    aliases: list[str] = []
    items: list[tuple[str, Any]] = []
    for alias, ann in anns.items():
        if not ann.selected:
            continue
        aliases.append(alias)
        if ann.is_agg and ann.agg is not None:
            items.append(("agg", ann.agg))
        elif ann.scalar is not None:
            items.append(("expr", (alias, ann.scalar)))
    return tuple(aliases), tuple(items)


def _combined_related_columns(
    qs: QuerySet, joins: dict[str, JoinEdge]
) -> tuple[
    list[tuple[str | None, str]],
    list[tuple[str, JoinEdge, int, int | None, tuple[FieldSpec, ...]]],
]:
    columns = list(qs._native_schema.select_refs)
    offsets = []
    positions = {}
    for key in qs._native_select_related:
        edge = joins[key]
        specs = edge.target_schema.concrete_fields
        parent = positions.get(edge.parent_join_key)
        positions[key] = len(offsets)
        offsets.append((key, edge, len(columns), parent, specs))
        columns.extend((key, spec.column) for spec in specs)
    return columns, offsets


def _get_branch_plan(qs: QuerySet) -> NativeQueryPlan | NativeCombinatorPlan | None:
    comb = getattr(qs, "_native_combinator_plan", None)
    if comb is not None:
        return comb
    plan = getattr(qs, "_native_plan", None)
    schema = getattr(qs, "_native_schema", None)
    if plan is None or schema is None:
        return plan
    next_plan = plan
    existing_joins = getattr(qs, "_native_joins", {})
    if qs._native_select_related:
        from stochelo.bridge import attach_select_related_joins

        next_plan, existing_joins = attach_select_related_joins(qs, next_plan, existing_joins)
        columns, _ = _combined_related_columns(qs, existing_joins)
        next_plan = next_plan.with_select_columns(columns)
    order_explicit = bool(getattr(qs, "_native_order_explicit", False))
    order_joins = getattr(qs, "_native_order_joins", None)
    if order_explicit and order_joins:
        for jk, edge in order_joins.items():
            if jk not in existing_joins:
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
    elif schema.default_ordering_edges and not order_explicit and (
        not plan.has_group_by() or plan.is_distinct()
    ):
        for edge in schema.default_ordering_edges:
            if edge.join_key not in existing_joins:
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
    if qs._iterable_class is ModelIterable:
        _, ann_items = _selected_model_ann_items(qs)
        if ann_items:
            from stochelo.bridge import _select_items_to_rust

            model_items = tuple(("col", ref) for ref in qs._native_select_refs) + ann_items
            next_plan = next_plan.with_select_items(_select_items_to_rust(model_items))
    return next_plan


def _supports_combinator_projection(qs: QuerySet) -> bool:
    plan = getattr(qs, "_native_plan", None)
    if plan is None:
        return (
            getattr(qs, "_native_combinator_plan", None) is not None
            and qs._native_combinator_visible_cols is None
            and not qs._native_combinator_default_order_error
            and not qs._native_tuple_packs
        )
    packs = qs._native_tuple_packs
    if not packs:
        return True
    width = sum(len(spec) if isinstance(spec, tuple) else 1 for _, spec in packs)
    return width == len(qs._native_select_items) and not plan.is_distinct()


def _is_native_combinator_eligible_branch(qs: QuerySet) -> bool:
    if not isinstance(qs, QuerySet):
        return False
    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)
    if has_non_shadow_query(qs):
        return False
    if getattr(qs, "_native_has_outer_ref", False):
        return False
    if getattr(qs, "_deferred_filter", None) is not None or getattr(qs, "_defer_next_filter", False):
        return False

    comb = getattr(qs, "_native_combinator_plan", None)
    if comb is not None:
        return not _can_extend_combined_ordering(qs)

    plan = getattr(qs, "_native_plan", None)
    schema = getattr(qs, "_native_schema", None)
    if schema is None or schema.is_mti or not _supports_combinator_projection(qs):
        return False
    if qs._native_select_related:
        if (
            qs._native_deferred[0]
            or qs._native_annotations
            or qs._native_filtered_relations
            or plan.has_group_by()
            or any(
                edge.target_schema.is_mti or edge.target_schema.is_composite_pk
                for edge in qs._native_related_joins.values()
            )
        ):
            return False
    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    if deferred and deferred[0] and qs._iterable_class is ModelIterable:
        if (
            schema.is_composite_pk
            or qs._known_related_objects
            or qs._prefetch_related_lookups
            or qs._native_filtered_relations
            or plan.has_group_by()
            or plan.is_distinct()
        ):
            return False
    if getattr(qs, "_native_for_update", None) is not None:
        return False
    if getattr(qs, "_native_distinct_fields", ()):
        return False
    anns = getattr(qs, "_native_annotations", None)
    if qs._iterable_class is ModelIterable and anns and any(a.selected for a in anns.values()):
        joins = getattr(qs, "_native_joins", {})
        for a in anns.values():
            if not a.selected:
                continue
            if a.is_agg and a.agg is not None:
                if a.agg.bit_agg_name is not None:
                    return False
                item = ("agg", a.agg)
            elif a.scalar is not None and not a.scalar.contains_window:
                item = ("expr", (a.alias, a.scalar))
            else:
                return False
            ok_item, _ = _combinator_item_kind(item, schema, joins)
            if not ok_item:
                return False
    if (
        schema.has_unsupported_default_ordering
        and not getattr(qs, "_native_order_explicit", False)
    ):
        return False
    return True


def _standard_combinator_col_kind(sp: Any) -> str | None:
    if sp.fast_type_tag != 0:
        return "fast"
    if not sp.is_rich:
        return None
    from django.db import models as django_models

    field = sp.field
    if hasattr(field, "from_db_value") and type(field) not in (
        django_models.UUIDField,
        django_models.DecimalField,
        django_models.DateField,
        django_models.DateTimeField,
        django_models.TimeField,
        django_models.JSONField,
        django_models.BinaryField,
        django_models.GenericIPAddressField,
        django_models.DurationField,
        django_models.ForeignKey,
        django_models.OneToOneField,
    ):
        return None
    if sp.is_uuid:
        return "uuid"
    if sp.is_decimal:
        return "decimal"
    if sp.is_datetime:
        return "datetime"
    if sp.is_date:
        return "date"
    if sp.is_time:
        return "time"
    if sp.is_json:
        return "json"
    if sp.is_binary:
        return "binary"
    if sp.is_ip:
        return "ip"
    if sp.is_duration:
        return "duration"
    return None


def _combinator_item_kind(
    item: tuple[str, Any],
    schema: ModelNativeSchema,
    joins: dict[str, JoinEdge],
) -> tuple[bool, str | None]:
    kind, payload = item
    if kind == "col":
        jk, col = payload
        if jk is not None and jk not in joins:
            return False, None
        target_schema = schema if jk is None else joins[jk].target_schema
        sp = target_schema.fields_by_column.get(col)
        if sp is None:
            return False, None
        ck = _standard_combinator_col_kind(sp)
        return (ck is not None), ck
    if kind == "expr":
        _, scalar_meta = payload
        vk = scalar_meta.value_kind
        if vk in ("int", "float", "str", "bool"):
            return True, "fast"
        if vk in ("uuid", "decimal", "datetime", "date", "time", "null"):
            return True, vk
        return False, None
    if kind == "agg":
        vk = payload.value_kind
        if vk in ("int", "float", "str", "bool"):
            return True, "fast"
        if vk in ("uuid", "decimal", "datetime", "date", "time"):
            return True, vk
        return False, None
    return False, None


def _branches_are_compatible(primary: QuerySet, others: tuple[QuerySet, ...]) -> bool:
    p_iter = primary._iterable_class
    if p_iter not in (
        ModelIterable,
        ValuesIterable,
        ValuesListIterable,
        FlatValuesListIterable,
        NamedValuesListIterable,
    ):
        return False
    p_items = getattr(primary, "_native_select_items", ())
    p_concrete = primary.model._meta.concrete_model
    p_db = primary._db

    for other in others:
        if other._db != p_db:
            return False
        if p_iter is ModelIterable:
            if other._iterable_class is not ModelIterable or other._fields is not None:
                return False
            if other.model._meta.concrete_model is not p_concrete:
                return False
            if primary._native_select_related != other._native_select_related:
                return False
            if (
                (primary._native_deferred[0] or other._native_deferred[0])
                and primary._native_deferred != other._native_deferred
            ):
                return False
            _, p_ann_items = _selected_model_ann_items(primary)
            _, o_ann_items = _selected_model_ann_items(other)
            if len(p_ann_items) != len(o_ann_items):
                return False
            if p_ann_items:
                p_schema = primary._native_schema
                o_schema = other._native_schema
                if p_schema is None or o_schema is None:
                    return False
                p_joins = getattr(primary, "_native_joins", {})
                o_joins = getattr(other, "_native_joins", {})
                for p_it, o_it in zip(p_ann_items, o_ann_items):
                    p_ok, p_kind = _combinator_item_kind(p_it, p_schema, p_joins)
                    o_ok, o_kind = _combinator_item_kind(o_it, o_schema, o_joins)
                    if not p_ok or not o_ok:
                        return False
                    if p_kind != o_kind and p_kind != "null" and o_kind != "null":
                        return False
        else:
            if other._fields is None:
                return False
            o_items = getattr(other, "_native_select_items", ())
            if len(o_items) != len(p_items):
                return False
            if other.model._meta.concrete_model is not p_concrete:
                p_schema = primary._native_schema
                o_schema = other._native_schema
                if p_schema is None or o_schema is None:
                    return False
                p_joins = getattr(primary, "_native_joins", {})
                o_joins = getattr(other, "_native_joins", {})
                for p_it, o_it in zip(p_items, o_items):
                    p_ok, p_kind = _combinator_item_kind(p_it, p_schema, p_joins)
                    o_ok, o_kind = _combinator_item_kind(o_it, o_schema, o_joins)
                    if not p_ok or not o_ok:
                        return False
                    if p_kind != o_kind and p_kind != "null" and o_kind != "null":
                        return False
    return True


_DJANGO_61 = django.VERSION >= (6, 1)


def _combinator_default_order_terms(
    qs: QuerySet,
) -> tuple[list[tuple[int, bool]] | None, bool]:
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if schema is None:
        return None, False
    if schema.has_unsupported_default_ordering or any(
        value is not None for value in schema.order_by_expressions.values()
    ):
        return None, True
    if not schema.default_ordering:
        return [], False
    terms: list[tuple[int, bool]] = []
    if schema.default_ordering_edges:
        parsed = _parse_combinator_order_items(qs.model._meta.ordering)
        if parsed is None:
            return None, True
        for raw, desc in parsed:
            index = _resolve_combinator_order_index(qs, raw)
            if index is None:
                return None, True
            terms.append((index, desc))
        return terms, False
    if qs._fields is None:
        for jk, col, desc in schema.default_ordering:
            if jk is not None:
                return None, True
            try:
                terms.append((qs._native_select_refs.index((jk, col)), desc))
            except ValueError:
                return None, True
        return terms, False
    for jk, col, desc in schema.default_ordering:
        if jk is not None:
            return None, True
        spec = schema.fields_by_column.get(col)
        idx = _resolve_combinator_order_index(qs, spec.name if spec is not None else col)
        if idx is None:
            return None, True
        terms.append((idx, desc))
    return terms, False


def _init_combinator_queryset(
    primary: QuerySet,
    comb_op: str,
    comb_all: bool,
    comb_plan: NativeCombinatorPlan,
    branches: tuple[QuerySet, ...],
    ops: tuple[Any, ...] = (),
    visible_cols: int | None = None,
) -> QuerySet:
    qs = new_native_queryset(primary.__class__)
    qs.model = primary.model
    qs._db = primary._db
    qs._hints = primary._hints
    qs._query = None
    qs._result_cache = None
    qs._sticky_filter = False
    qs._for_write = primary._for_write
    qs._prefetch_related_lookups = primary._prefetch_related_lookups
    qs._prefetch_done = False
    qs._known_related_objects = primary._known_related_objects
    qs._iterable_class = primary._iterable_class
    if HAS_FETCH_MODES:
        qs._fetch_mode = getattr(primary, "_fetch_mode", DEFAULT_FETCH_MODE)
        qs._cloning_enabled = True
    qs._fields = primary._fields
    qs._defer_next_filter = False
    qs._deferred_filter = None
    qs._native_schema = primary._native_schema
    qs._native_select_keys = primary._native_select_keys
    qs._native_select_refs = primary._native_select_refs
    qs._native_tuple_packs = primary._native_tuple_packs
    qs._native_select_items = primary._native_select_items
    if primary._iterable_class is ModelIterable and primary._native_schema is not None:
        _, p_ann_items = _selected_model_ann_items(primary)
        if p_ann_items:
            qs._native_select_items = (
                tuple(("col", ref) for ref in primary._native_select_refs) + p_ann_items
            )
            qs._native_annotations = primary._native_annotations.copy()
    if primary._native_filtered_relations:
        qs._native_filtered_relations = primary._native_filtered_relations.copy()
    if primary._native_select_related:
        qs._native_select_related = primary._native_select_related
        qs._native_related_joins = primary._native_related_joins
        qs._native_joins = primary._native_related_joins | primary._native_joins
    elif primary._native_joins:
        qs._native_joins = primary._native_joins.copy()
    if ops:
        qs._native_order_explicit = any(op == "order_by" for op, _ in ops)
    if primary._fields is None:
        qs._native_deferred = primary._native_deferred
    subquery_dbs = primary._native_subquery_dbs
    for branch in branches:
        if branch._native_subquery_dbs:
            subquery_dbs = subquery_dbs | branch._native_subquery_dbs
    qs._native_subquery_dbs = subquery_dbs
    qs._native_combinator_plan = comb_plan
    qs._native_combinator_op = comb_op
    qs._native_combinator_all = comb_all
    qs._native_combinator_branches = branches
    qs._native_combinator_ops = ops
    qs._native_combinator_visible_cols = visible_cols
    qs._native_combinator_default_order_error = False
    return qs


def clone_combinator_queryset(
    qs: QuerySet,
    next_plan: NativeCombinatorPlan,
    next_ops: tuple[Any, ...],
    visible_cols: int | None = None,
    *,
    clear_default_order_error: bool = False,
) -> QuerySet:
    eff_visible = (
        getattr(qs, "_native_combinator_visible_cols", None)
        if visible_cols is None
        else visible_cols
    )
    out = _init_combinator_queryset(
        qs,
        qs._native_combinator_op,
        qs._native_combinator_all,
        next_plan,
        qs._native_combinator_branches,
        next_ops,
        visible_cols=eff_visible,
    )
    if not clear_default_order_error and qs._native_combinator_default_order_error:
        out._native_combinator_default_order_error = True
    return out


def clear_combinator_attrs(qs: QuerySet) -> None:
    qs._native_combinator_plan = None
    qs._native_combinator_op = None
    qs._native_combinator_all = False
    qs._native_combinator_branches = ()
    qs._native_combinator_ops = ()
    qs._native_combinator_visible_cols = None
    qs._native_combinator_default_order_error = False


def check_not_supported_on_combinator(qs: QuerySet, operation_name: str) -> None:
    comb_op = getattr(qs, "_native_combinator_op", None)
    if comb_op is not None:
        raise NotSupportedError(
            "Calling QuerySet.%s() after %s() is not supported."
            % (operation_name, comb_op)
        )


def build_combinator_django_query(qs: QuerySet) -> Any:
    branches: tuple[QuerySet, ...] = qs._native_combinator_branches
    comb_op: str = qs._native_combinator_op
    comb_all: bool = qs._native_combinator_all
    ops: tuple[Any, ...] = qs._native_combinator_ops

    primary_query = branches[0]._chain().query.clone()
    primary_query.clear_ordering(force=True)
    if _DJANGO_61:
        primary_query.default_ordering = True
    primary_query.clear_limits()
    if _DJANGO_61:
        other_queries = []
        for b in branches[1:]:
            bq = b._chain().query.clone()
            bq.clear_ordering(force=False, clear_default=False)
            other_queries.append(bq)
        primary_query.combined_queries = (branches[0]._chain().query.clone(), *other_queries)
    else:
        primary_query.combined_queries = tuple(b._chain().query.clone() for b in branches)
    primary_query.combinator = comb_op
    primary_query.combinator_all = comb_all

    for op_kind, payload in ops:
        if op_kind == "order_by":
            primary_query.clear_ordering(force=True, clear_default=False)
            primary_query.add_ordering(*payload)
        elif op_kind == "reverse":
            primary_query.standard_ordering = not primary_query.standard_ordering
        elif op_kind == "slice":
            start, stop = payload
            primary_query.set_limits(start, stop)
        elif op_kind == "empty":
            primary_query.set_empty()
        elif op_kind == "values":
            primary_query.set_values(payload)

    if qs._result_cache is not None:
        primary_query.get_initial_alias()
    if type(primary_query) is sql.Query and (
        _can_extend_combined_ordering(qs)
        or needs_combined_ordering(primary_query)
        or (primary_query.selected and primary_query.get_meta().is_composite_pk)
    ):
        return _combined_projection(primary_query)
    return primary_query


def materialize_combinator_query(qs: QuerySet, reason: str) -> Any:
    primary_query = build_combinator_django_query(qs)
    clear_combinator_attrs(qs)
    qs._native_plan = None
    qs._native_ops = _OPS_EMPTY
    qs._native_fallback_reason = reason
    if reason != "direct_query_access":
        primary_query._stochelo_fallback_reason = reason
    qs._query = primary_query
    return primary_query


def _raise_combinator_compile_error(err_code: str) -> None:
    if err_code == "limit_in_compound_subquery":
        raise DatabaseError(
            "LIMIT/OFFSET not allowed in subqueries of compound statements."
        )
    if err_code == "order_by_in_compound_subquery":
        raise DatabaseError(
            "ORDER BY not allowed in subqueries of compound statements."
        )
    raise DatabaseError(err_code)


def _cleared_branch(qs: QuerySet) -> QuerySet | None:
    if qs._native_combinator_plan is not None:
        if qs._native_combinator_plan.is_sliced():
            return qs
        return _clear_combined_ordering(qs, reset_outer=True)
    plan = qs._native_plan
    if (
        not qs._native_order_explicit
        or plan.is_sliced()
        or not plan.is_ordered()
    ):
        return qs
    schema = qs._native_schema
    use_default = bool(schema.default_ordering or schema.has_unsupported_default_ordering)
    if use_default and any(
        op == "order_by" and not fields for op, fields in _iter_ops(qs._native_ops)
    ):
        use_default = False
    if use_default and schema.has_unsupported_default_ordering:
        return None
    cleared = qs._clone()
    cleared._native_plan = plan.with_default_ordering() if use_default else plan.with_order_by([])
    cleared._native_order_explicit = not use_default
    cleared._native_has_expr_order = False
    cleared._native_order_joins = {}
    cleared._native_order_raw_sqls = ()
    return cleared


def _clear_combined_ordering(qs: QuerySet, *, reset_outer: bool) -> QuerySet | None:
    branches = qs._native_combinator_branches
    primary = _cleared_branch(branches[0])
    ops = qs._native_combinator_ops
    if primary is branches[0] and not (reset_outer and any(op == "order_by" for op, _ in ops)):
        return qs
    if primary is None or primary._fields != qs._fields or qs._native_combinator_visible_cols is not None:
        return None
    branches = (primary, *branches[1:])
    plan = NativeCombinatorPlan.make(
        qs._native_combinator_op,
        qs._native_combinator_all,
        [_get_branch_plan(b) for b in branches],
        inherit_from=qs._native_combinator_plan,
    )
    error = False
    if reset_outer and not any(op == "order_by" and not fields for op, fields in ops):
        terms, error = _combinator_default_order_terms(qs)
        if terms:
            plan = plan.with_order_by(terms)
    cleared = clone_combinator_queryset(qs, plan, ops)
    cleared._native_combinator_branches = branches
    cleared._native_combinator_default_order_error = error
    return cleared


def _project_deferred_branches(branches: tuple[QuerySet, ...]) -> bool:
    primary = branches[0]
    try:
        ok, specs, _ = resolve_deferred_projection(
            primary._native_schema, primary._native_deferred, (), {}
        )
    except (FieldDoesNotExist, FieldError):
        return False
    if not ok or specs is None:
        return False
    refs = tuple((spec.parent_join_key, spec.column) for spec in specs)
    items = tuple(("col", ref) for ref in refs)
    for branch in branches:
        if branch._native_combinator_plan is None:
            branch._native_plan = branch._native_plan.with_select_columns(list(refs))
            branch._native_select_refs = refs
            branch._native_select_items = items
    return True


def _combined_model_attnames(qs: QuerySet) -> tuple[str, ...]:
    schema = qs._native_schema
    if qs._native_deferred[0]:
        return tuple(schema.fields_by_column[col].attname for _, col in qs._native_select_refs)
    return schema.attnames


def combine_querysets(
    primary: QuerySet,
    combinator: str,
    other_qs: tuple[Any, ...],
    all: bool,
    orig_fn: Any,
    materialize_fn: Callable[[QuerySet, str], Any],
    recover_fn: Callable[[Any], Any],
) -> QuerySet:
    if combinator == "union":
        if _is_force_empty_qs(primary):
            non_empty = [q for q in other_qs if isinstance(q, QuerySet) and not _is_force_empty_qs(q)]
            if len(non_empty) == len([q for q in other_qs if not _is_force_empty_qs(q)]):
                if not non_empty:
                    return primary
                if len(non_empty) == 1:
                    return non_empty[0]
                return combine_querysets(
                    non_empty[0], "union", tuple(non_empty[1:]), all, orig_fn, materialize_fn, recover_fn
                )
        elif not other_qs:
            return primary
    elif combinator == "intersection":
        if _is_force_empty_qs(primary):
            return primary
        for other in other_qs:
            if isinstance(other, QuerySet) and _is_force_empty_qs(other):
                return other
    elif combinator == "difference":
        if _is_force_empty_qs(primary):
            return primary

    primary = recover_fn(primary)
    other_qs = tuple(recover_fn(q) for q in other_qs)
    branches = None
    shared_projection = (
        primary._native_combinator_plan is not None
        and primary._fields is not None
        and any(other is primary for other in other_qs)
        and not _can_use_combined_in_ordering(primary, clear=False)
    )
    if not shared_projection and all_native_combinator(primary, other_qs):
        others = tuple(_cleared_branch(b) for b in other_qs) if _DJANGO_61 else other_qs
        if not any(b is None for b in others):
            branches = tuple(q._chain() for q in (primary, *others))
            if (
                primary._fields is None
                and primary._native_deferred[0]
                and not _project_deferred_branches(branches)
            ):
                branches = None
    if branches is None:
        mat_primary = primary._chain()
        if getattr(mat_primary, "_native_plan", None) is not None or getattr(
            mat_primary, "_native_combinator_plan", None
        ) is not None:
            materialize_fn(mat_primary, "has_joins_or_relations")
        if shared_projection:
            other_qs = tuple(mat_primary if q is primary else q for q in other_qs)
        if combinator == "union":
            combined = orig_fn(mat_primary, *other_qs, all=all)
        else:
            combined = orig_fn(mat_primary, *other_qs)
        return align_combined_projection(combined)

    primary = branches[0]
    branch_plans = [_get_branch_plan(b) for b in branches]
    comb_plan = NativeCombinatorPlan.make(combinator, all if combinator == "union" else False, branch_plans)
    default_order_err = False
    if _DJANGO_61:
        def_terms, def_err = _combinator_default_order_terms(primary)
        if def_err:
            default_order_err = True
        elif def_terms:
            comb_plan = comb_plan.with_order_by(def_terms)
    out_qs = _init_combinator_queryset(
        primary,
        combinator,
        all if combinator == "union" else False,
        comb_plan,
        branches,
        (),
    )
    out_qs._native_combinator_default_order_error = default_order_err
    return out_qs


def all_native_combinator(primary: QuerySet, other_qs: tuple[Any, ...]) -> bool:
    if not _is_native_combinator_eligible_branch(primary):
        return False
    for other in other_qs:
        if not _is_native_combinator_eligible_branch(other):
            return False
    return _branches_are_compatible(primary, other_qs)


def _combined_order_field(schema: ModelNativeSchema, name: str) -> FieldSpec | None:
    spec = schema.fields_by_lookup_name.get(name)
    if spec is not None or "__" not in name:
        return spec
    relation, _, field = name.partition("__")
    fk = schema.forward_fks_by_name.get(relation)
    if fk is None:
        return None
    target = get_native_schema(fk.target_model)
    if target is None:
        return None
    remote = target.fields_by_lookup_name.get(field)
    if remote is None or remote.column != fk.target_join_col:
        return None
    return schema.fields_by_lookup_name.get(relation)


def _resolve_combinator_order_index(
    qs: QuerySet,
    raw_name: str,
) -> int | None:
    schema: ModelNativeSchema = qs._native_schema
    if raw_name == "pk" and schema.is_composite_pk:
        return None
    if qs._fields is None:
        ann_aliases, _ = _selected_model_ann_items(qs)
        if raw_name in ann_aliases:
            return len(qs._native_select_refs) + ann_aliases.index(raw_name)
        spec = _combined_order_field(schema, raw_name)
        if spec is None:
            return None
        try:
            return qs._native_select_refs.index((spec.parent_join_key, spec.column))
        except ValueError:
            return None

    keys: tuple[str, ...] = qs._native_select_keys or ()
    if raw_name in keys:
        index = keys.index(raw_name)
        if qs._native_tuple_packs:
            position = qs._native_tuple_packs[index][1]
            return None if isinstance(position, tuple) else position
        return index
    if (
        not schema.is_composite_pk
        and raw_name in (schema.pk_spec.name, schema.pk_spec.attname)
        and "pk" in keys
    ):
        return keys.index("pk")
    if raw_name == "pk":
        for cand in (schema.pk_spec.name, schema.pk_spec.attname):
            if cand in keys:
                return keys.index(cand)
    spec = _combined_order_field(schema, raw_name)
    if spec is not None:
        for cand in (spec.name, spec.attname):
            if cand in keys:
                return keys.index(cand)
        if not qs._native_tuple_packs:
            column = ("col", (spec.parent_join_key, spec.column))
            for index, item in enumerate(qs._native_select_items[:len(keys)]):
                if item == column:
                    return index
    return None


def _parse_combinator_order_items(
    field_names: tuple[Any, ...],
) -> list[tuple[str, bool]] | None:
    parsed: list[tuple[str, bool]] = []
    for item in field_names:
        if isinstance(item, OrderBy):
            if item.nulls_first is not None or item.nulls_last is not None:
                return None
            if type(item.expression) is not F or not isinstance(item.expression.name, str):
                return None
            parsed.append((item.expression.name, bool(item.descending)))
        elif type(item) is F:
            if not isinstance(item.name, str):
                return None
            parsed.append((item.name, False))
        elif isinstance(item, str) and item != "?":
            desc = item.startswith("-")
            raw = item[1:] if desc else item
            parsed.append((raw, desc))
        else:
            return None
    return parsed


def _can_use_combined_in_ordering(qs: QuerySet, *, clear: bool = True) -> bool:
    plan = qs._native_combinator_plan
    if qs._native_combinator_visible_cols is not None:
        return False
    clear = clear and not plan.is_sliced()
    if not clear:
        if qs._native_combinator_default_order_error:
            return False
        if plan.is_ordered():
            for op, fields in reversed(qs._native_combinator_ops):
                if op == "order_by":
                    break
            else:
                fields = qs.model._meta.ordering
            terms = _parse_combinator_order_items(fields)
            if terms is None or any(name not in qs._native_select_keys for name, _ in terms):
                return False
    for branch in qs._native_combinator_branches:
        if branch._native_combinator_plan is not None and not _can_use_combined_in_ordering(
            branch, clear=clear and _DJANGO_61
        ):
            return False
    return True


def _can_project_extra_order_cols(qs: QuerySet) -> bool:
    if qs._fields is None or not qs._fields:
        return False
    schema: ModelNativeSchema | None = qs._native_schema
    if schema is None or schema.is_mti:
        return False
    branches = qs._native_combinator_branches
    if not branches:
        return False
    p_concrete = qs.model._meta.concrete_model
    for br in branches:
        if (
            getattr(br, "_native_combinator_plan", None) is not None
            or br._fields is not None
            or br.model._meta.concrete_model is not p_concrete
        ):
            return False
    return True


def _resolve_extra_order_column(schema: ModelNativeSchema, raw_name: str) -> str | None:
    if raw_name == "pk":
        return None if schema.is_composite_pk else schema.pk_spec.column
    spec = _combined_order_field(schema, raw_name)
    if spec is None or spec.parent_join_key is not None:
        return None
    return spec.column


def _build_combinator_with_extra_order_cols(
    qs: QuerySet,
    parsed_terms: list[tuple[str, bool]],
    next_ops: tuple[Any, ...],
) -> QuerySet | None:
    if not _can_project_extra_order_cols(qs):
        return None
    schema: ModelNativeSchema = qs._native_schema
    n_base = qs._native_combinator_visible_cols or len(qs._native_select_items)
    extra_columns: list[str] = []
    terms: list[tuple[int, bool]] = []

    for raw, desc in parsed_terms:
        idx = _resolve_combinator_order_index(qs, raw)
        if idx is not None:
            terms.append((idx, desc))
            continue
        column = _resolve_extra_order_column(schema, raw)
        if column is None:
            return None
        terms.append((n_base + len(extra_columns), desc))
        extra_columns.append(column)

    branches: tuple[QuerySet, ...] = qs._native_combinator_branches
    next_plan = qs._native_combinator_plan.with_order_columns(terms, n_base, extra_columns)
    if next_plan is None:
        return None
    vis_cols = n_base if extra_columns else None
    result = _init_combinator_queryset(
        qs,
        qs._native_combinator_op,
        qs._native_combinator_all,
        next_plan,
        branches,
        next_ops,
        visible_cols=vis_cols,
    )
    if qs._iterable_class in (ValuesListIterable, NamedValuesListIterable):
        result._native_select_items = qs._native_select_items[:n_base] + tuple(
            ("col", (None, col)) for col in extra_columns
        )
    return result


def apply_combinator_order_by(
    qs: QuerySet,
    field_names: tuple[Any, ...],
    orig_order_by: Any,
    materialize_fn: Callable[[QuerySet, str], Any],
) -> QuerySet:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    if comb_plan.is_sliced():
        raise TypeError("Cannot reorder a query once a slice has been taken.")

    parsed = _parse_combinator_order_items(field_names)
    cleared = _clear_combined_ordering(qs, reset_outer=False) if _DJANGO_61 else qs
    if parsed is None or cleared is None:
        clone = qs._chain()
        materialize_fn(clone, "has_annotations_or_expressions")
        return orig_order_by(clone, *field_names)

    qs = cleared
    comb_plan = qs._native_combinator_plan
    next_ops = qs._native_combinator_ops + (("order_by", field_names),)
    had_extra = getattr(qs, "_native_combinator_visible_cols", None) is not None

    if not parsed:
        if had_extra:
            rebuilt = _build_combinator_with_extra_order_cols(qs, [], next_ops)
            if rebuilt is not None:
                return rebuilt
        next_plan = comb_plan.with_order_by([])
        return clone_combinator_queryset(
            qs, next_plan, next_ops, clear_default_order_error=True
        )

    terms: list[tuple[int, bool]] = []
    needs_extra = had_extra
    for raw, desc in parsed:
        idx = _resolve_combinator_order_index(qs, raw)
        if idx is None:
            needs_extra = True
            break
        terms.append((idx, desc))

    if needs_extra:
        rebuilt = _build_combinator_with_extra_order_cols(qs, parsed, next_ops)
        if rebuilt is None:
            schema = qs._native_schema
            if not schema.is_composite_pk and not schema.has_unsupported_default_ordering:
                if any(raw not in schema.fields_by_lookup_name for raw, _ in parsed):
                    build_combinator_django_query(qs).add_ordering(*field_names)
                result = clone_combinator_queryset(qs, comb_plan.with_order_by([]), next_ops)
                result._native_combinator_default_order_error = True
                return result
            clone = qs._chain()
            materialize_fn(clone, "has_annotations_or_expressions")
            return orig_order_by(clone, *field_names)
        return rebuilt

    next_plan = comb_plan.with_order_by(terms)
    return clone_combinator_queryset(
        qs, next_plan, next_ops, clear_default_order_error=True
    )


def _reapply_combinator_ordering(
    projected_qs: QuerySet,
    orig_ops: tuple[Any, ...],
) -> QuerySet | None:
    last_order: tuple[Any, ...] | None = None
    for op_kind, payload in reversed(orig_ops):
        if op_kind == "order_by":
            last_order = payload
            break
    if last_order is None:
        if not _DJANGO_61 or not projected_qs.model._meta.ordering:
            return projected_qs
        last_order = tuple(projected_qs.model._meta.ordering)
    parsed = _parse_combinator_order_items(last_order)
    if parsed is None:
        return None
    terms: list[tuple[int, bool]] = []
    needs_extra = False
    for raw, desc in parsed:
        idx = _resolve_combinator_order_index(projected_qs, raw)
        if idx is None:
            needs_extra = True
            break
        terms.append((idx, desc))
    if needs_extra:
        if _projects_nested_combination(projected_qs):
            projected_qs._native_combinator_default_order_error = True
            return projected_qs
        primary = projected_qs._native_combinator_branches[0]
        if projected_qs._native_order_explicit and any(
            raw in primary._native_annotations for raw, _ in parsed
        ):
            projected_qs._native_combinator_default_order_error = True
            return projected_qs
        return _build_combinator_with_extra_order_cols(
            projected_qs,
            parsed,
            projected_qs._native_combinator_ops,
        )
    next_plan = projected_qs._native_combinator_plan.with_order_by(terms)
    return clone_combinator_queryset(projected_qs, next_plan, projected_qs._native_combinator_ops)


def _projects_nested_combination(qs: QuerySet) -> bool:
    return qs._fields is not None and any(
        branch._native_combinator_plan is not None and branch._fields is None
        for branch in qs._native_combinator_branches
    )


def _can_extend_combined_ordering(qs: QuerySet) -> bool:
    if not qs._native_combinator_default_order_error:
        return False
    if _projects_nested_combination(qs):
        return True
    primary = qs._native_combinator_branches[0]
    if primary._fields is None and primary._native_deferred[0]:
        return True
    if qs._native_order_explicit:
        for operation, fields in reversed(qs._native_combinator_ops):
            if operation == "order_by":
                terms = _parse_combinator_order_items(fields) or ()
                return any(raw not in qs._native_schema.fields_by_lookup_name for raw, _ in terms)
    return bool(qs._native_schema.default_ordering_edges or qs._native_schema.order_by_expressions)


def _can_reuse_combinator_projection(qs: QuerySet, fields: tuple[Any, ...]) -> bool:
    return (
        bool(fields)
        and fields == qs._fields
        and qs._native_combinator_visible_cols is None
        and all(isinstance(field, str) for field in fields)
    )


def _can_change_combinator_projection(qs: QuerySet, fields: tuple[Any, ...]) -> bool:
    if qs._fields is None:
        return True
    annotations = qs._native_combinator_branches[0]._native_annotations
    return bool(fields) and not any(
        isinstance(field, str) and field in annotations and field not in qs._fields
        for field in fields
    )


def _repeat_combinator_projection(
    qs: QuerySet, fields: tuple[str, ...], iterable_class: type
) -> QuerySet:
    ops = qs._native_combinator_ops + (("values", fields),)
    projected = clone_combinator_queryset(qs, qs._native_combinator_plan, ops)
    projected._iterable_class = iterable_class
    return projected


def _column_key(col):
    return (col.alias, col.target) if isinstance(col, Col) else None


def _combined_columns(query):
    columns = {}
    by_field = {}
    components = (f"_part{i}" for i in count() if f"_part{i}" not in query.selected)
    for name, index in query.selected.items():
        field = query.select[index] if isinstance(index, int) else query.annotation_select.get(name)
        if isinstance(field, ColPairs):
            labels = tuple(next(components) for _ in field)
            columns[name] = labels
            by_field.update(zip(map(_column_key, field), labels))
        else:
            columns[name] = (name,)
            if isinstance(field, Col):
                by_field[_column_key(field)] = name
    return columns, by_field


class _CombinedProjectionCompiler(SQLCompiler):
    """Keep sort columns inside the set operation and return only the requested fields."""

    def _order_by_pairs(self):
        first = self.query.combined_queries[0]
        original = first if first.selected else self.query
        composite = self.query.get_meta().is_composite_pk and bool(original.selected)
        if composite:
            columns, by_field = _combined_columns(original)
        for order, is_ref in super()._order_by_pairs():
            source = order.expression
            if composite and isinstance(source, Ref) and source.refs in columns:
                order = order.copy()
                order.expression = Ref(source.refs, source.source)
                is_ref = True
            elif not is_ref and isinstance(source, F):
                selected = first.selected and source.name in first.selected
                if not composite and not selected:
                    yield order, is_ref
                    continue
                field = source.resolve_expression(self.query)
                if composite and isinstance(field, ColPairs):
                    for col in field:
                        component = order.copy()
                        label = by_field.get(_column_key(col))
                        component.expression = Ref(label, col) if label is not None else F(col.target.attname)
                        yield component, label is not None
                    continue
                label = source.name if selected else by_field.get(_column_key(field))
                if label is not None:
                    order = order.copy()
                    order.expression = Ref(label, field)
                    is_ref = True
            yield order, is_ref

    def get_combinator_sql(self, combinator, all):
        parts, params = super().get_combinator_sql(combinator, all)
        first = self.query.combined_queries[0]
        quote = self.connection.ops.quote_name
        if not first.selected and not any(
            isinstance(field, ColPairs) for field in (*self.query.select, *self.query.annotation_select.values())
        ):
            if self.query.selected and len(self.query.selected) <= self.col_count:
                return parts, params
            output = ", ".join(quote(alias) for _, _, alias in self.select)
            return ["SELECT", output, "FROM (", *parts, ") stochelo_rows"], params

        columns, by_field = _combined_columns(first if first.selected else self.query)
        inputs = [quote(label) for group in columns.values() for label in group]
        output = []
        for name in list(self.query.selected)[:self.col_count]:
            if name in columns:
                output.extend(map(quote, columns[name]))
                continue
            index = self.query.selected[name]
            field = self.query.select[index] if isinstance(index, int) else None
            if (label := by_field.get(_column_key(field))) is None:
                raise FieldError(f"Cannot select '{name}' outside the combined projection.")
            output.append(f"{quote(label)} AS {quote(name)}")
        return [
            "WITH stochelo_rows (", ", ".join(inputs), ") AS (", *parts, ")",
            "SELECT", ", ".join(output), "FROM stochelo_rows",
        ], params


def _combined_projection(query):
    projected = query.chain(CombinedProjectionQuery)
    projected.combined_queries = tuple(
        _combined_projection(part) if type(part) is sql.Query and part.combinator else part
        for part in projected.combined_queries
    )
    return projected


class CombinedProjectionQuery(sql.Query):
    def add_annotation(self, annotation, alias, select=True):
        super().add_annotation(annotation, alias, select)
        if select and self.combinator and self.selected is None:
            for part in self.combined_queries:
                if part.has_select_fields:
                    raise DatabaseError("ORDER BY term does not match any column in the result set.")
                part.add_annotation(annotation, alias)

    def add_select_col(self, col, name):
        if self.selected is not None or not self.combinator:
            super().add_select_col(col, name)

    def clone(self):
        query = super().clone()
        if self.selected is not None:
            query.selected = self.selected.copy()
        return query

    def get_compiler(self, using=None, connection=None, elide_empty=True):
        connection = connections[using] if using else connection
        if (
            self.combinator and (self.selected or self.values_select)
            and connection is not None and is_supported_native_vendor(connection)
        ):
            if self.combinator in ("union", "difference") and not self.combinator_all:
                elide_empty = False
            first = self.combined_queries[0].selected
            if not first or (
                self.selected and (self.get_meta().is_composite_pk or tuple(first) != tuple(self.selected))
            ):
                return _CombinedProjectionCompiler(self.clone(), connection, using, elide_empty)
        return super().get_compiler(using, connection, elide_empty)


def needs_combined_ordering(query: sql.Query) -> bool:
    return bool(
        query.combinator
        and (query.selected or isinstance(query, CombinedProjectionQuery))
        and not query.combined_queries[0].selected
    )


def align_combined_projection(qs: QuerySet) -> QuerySet:
    """Project after the set operation so hidden columns still determine membership."""
    query = qs._query
    if type(query) is sql.Query and query.combinator and query.selected:
        first = query.combined_queries[0].selected
        if not first or query.get_meta().is_composite_pk or tuple(first) != tuple(query.selected):
            qs._query = _combined_projection(query)
    return qs


def apply_combinator_values(
    qs: QuerySet,
    fields: tuple[Any, ...],
    expressions: dict[str, Any],
    orig_values: Any,
    materialize_fn: Callable[[QuerySet, str], Any],
) -> QuerySet:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    if not expressions and _can_reuse_combinator_projection(qs, fields):
        return _repeat_combinator_projection(qs, fields, ValuesIterable)
    if (
        expressions
        or not _can_change_combinator_projection(qs, fields)
        or (qs._native_combinator_default_order_error and not _can_extend_combined_ordering(qs))
    ):
        clone = qs._chain()
        materialize_fn(clone, "combined_projection")
        return orig_values(clone, *fields, **expressions)

    branches: tuple[QuerySet, ...] = qs._native_combinator_branches
    projected: list[QuerySet] = []
    for br in branches:
        if br._fields is not None:
            clone = qs._chain()
            materialize_fn(clone, "combined_projection")
            return orig_values(clone, *fields, **expressions)
        p_br = br.values(*fields)
        if not _supports_combinator_projection(p_br):
            clone = qs._chain()
            materialize_fn(clone, "has_annotations_or_expressions")
            return orig_values(clone, *fields, **expressions)
        projected.append(p_br)

    next_plan = NativeCombinatorPlan.make(
        qs._native_combinator_op,
        qs._native_combinator_all,
        [_get_branch_plan(b) for b in projected],
        inherit_from=comb_plan,
    )
    res = _init_combinator_queryset(
        projected[0],
        qs._native_combinator_op,
        qs._native_combinator_all,
        next_plan,
        branches,
        qs._native_combinator_ops + (("values", fields),),
    )
    if qs._native_combinator_default_order_error:
        res._native_combinator_default_order_error = True
    elif comb_plan.is_ordered():
        reordered = _reapply_combinator_ordering(res, qs._native_combinator_ops)
        if reordered is None:
            clone = qs._chain()
            materialize_fn(clone, "has_annotations_or_expressions")
            return orig_values(clone, *fields, **expressions)
        res = reordered
    return res


def apply_combinator_values_list(
    qs: QuerySet,
    fields: tuple[Any, ...],
    flat: bool,
    named: bool,
    orig_values_list: Any,
    materialize_fn: Callable[[QuerySet, str], Any],
) -> QuerySet:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    if _can_reuse_combinator_projection(qs, fields):
        iterable = ValuesListIterable
        if named:
            iterable = NamedValuesListIterable
        elif flat:
            iterable = FlatValuesListIterable
        return _repeat_combinator_projection(qs, fields, iterable)
    if (
        not _can_change_combinator_projection(qs, fields)
        or (qs._native_combinator_default_order_error and not _can_extend_combined_ordering(qs))
        or any(not isinstance(field, str) for field in fields)
        or len(set(fields)) != len(fields)
    ):
        clone = qs._chain()
        materialize_fn(clone, "combined_projection")
        return orig_values_list(clone, *fields, flat=flat, named=named)

    branches: tuple[QuerySet, ...] = qs._native_combinator_branches
    projected: list[QuerySet] = []
    for br in branches:
        if br._fields is not None:
            clone = qs._chain()
            materialize_fn(clone, "combined_projection")
            return orig_values_list(clone, *fields, flat=flat, named=named)
        p_br = br.values_list(*fields, flat=flat, named=named)
        if not _supports_combinator_projection(p_br):
            clone = qs._chain()
            materialize_fn(clone, "has_unsupported_lookup" if named else "has_annotations_or_expressions")
            return orig_values_list(clone, *fields, flat=flat, named=named)
        projected.append(p_br)

    next_plan = NativeCombinatorPlan.make(
        qs._native_combinator_op,
        qs._native_combinator_all,
        [_get_branch_plan(b) for b in projected],
        inherit_from=comb_plan,
    )
    res = _init_combinator_queryset(
        projected[0],
        qs._native_combinator_op,
        qs._native_combinator_all,
        next_plan,
        branches,
        qs._native_combinator_ops + (("values", fields),),
    )
    if qs._native_combinator_default_order_error:
        res._native_combinator_default_order_error = True
    elif comb_plan.is_ordered():
        reordered = _reapply_combinator_ordering(res, qs._native_combinator_ops)
        if reordered is None:
            clone = qs._chain()
            materialize_fn(clone, "has_annotations_or_expressions")
            return orig_values_list(clone, *fields, flat=flat, named=named)
        res = reordered
    return res


def apply_combinator_reverse(qs: QuerySet) -> QuerySet:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    if comb_plan.is_sliced():
        raise TypeError("Cannot reverse a query once a slice has been taken.")
    next_plan = comb_plan.with_reversed()
    next_ops = qs._native_combinator_ops + (("reverse", None),)
    return clone_combinator_queryset(qs, next_plan, next_ops)


def apply_combinator_none(qs: QuerySet) -> QuerySet:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    next_plan = comb_plan.with_empty()
    next_ops = qs._native_combinator_ops + (("empty", None),)
    return clone_combinator_queryset(qs, next_plan, next_ops)


def apply_combinator_getitem(qs: QuerySet, k: int | slice) -> Any:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    if isinstance(k, slice):
        start = int(k.start) if k.start is not None else None
        stop = int(k.stop) if k.stop is not None else None
        next_plan = comb_plan.with_slice(start, stop)
        next_ops = qs._native_combinator_ops + (("slice", (start, stop)),)
        cloned = clone_combinator_queryset(qs, next_plan, next_ops)
        return list(cloned)[:: k.step] if k.step else cloned

    next_plan = comb_plan.with_slice(k, k + 1)
    next_ops = qs._native_combinator_ops + (("slice", (k, k + 1)),)
    cloned = clone_combinator_queryset(qs, next_plan, next_ops)
    cloned._fetch_all()
    return cloned._result_cache[0]


def execute_combinator_get(qs: QuerySet, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    comb_op: str = qs._native_combinator_op
    if args or kwargs:
        raise NotSupportedError(
            "Calling QuerySet.get(...) with filters after %s() is not supported." % comb_op
        )
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    clone = qs._chain()
    if not comb_plan.is_sliced():
        clone = clone.order_by()
    clone = clone[:MAX_GET_RESULTS]

    num = len(clone)
    if num == 1:
        return clone._result_cache[0]
    if not num:
        raise qs.model.DoesNotExist(
            f"{qs.model._meta.object_name} matching query does not exist."
        )
    returned_desc = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise qs.model.MultipleObjectsReturned(
        f"get() returned more than one {qs.model._meta.object_name} -- "
        f"it returned {returned_desc}!"
    )


def _combinator_has_group_by(qs: QuerySet) -> bool:
    primary = qs._native_combinator_branches[0]
    while primary._native_combinator_plan is not None:
        primary = primary._native_combinator_branches[0]
    return primary._native_plan.has_group_by()


def _native_first_last_preserves_ordering(qs: QuerySet, method: str) -> bool:
    if qs.ordered or (_DJANGO_61 and getattr(qs, "_native_order_explicit", False)):
        return True
    if getattr(qs, "_native_combinator_plan", None) is not None and _combinator_has_group_by(qs):
        qs._chain()._check_ordering_first_last_queryset_aggregation(method=method)
    return False


def _order_by_model_key(qs: QuerySet, *, descending: bool = False) -> QuerySet:
    """Keep the implicit first/last order independent of an alias named pk."""
    query = qs._query
    annotations = query.annotations if query is not None else qs._native_annotations
    extra = query.extra if query is not None else ()
    if "pk" not in annotations and "pk" not in extra:
        return qs.order_by("-pk" if descending else "pk")
    fields = qs.model._meta.pk_fields
    if any(f.attname in annotations or f.attname in extra for f in fields):
        alias = qs.query.clone().get_initial_alias()
        return qs.order_by(*(OrderBy(f.get_col(alias), descending=descending) for f in fields))
    prefix = "-" if descending else ""
    return qs.order_by(*(prefix + f.attname for f in fields))


def execute_combinator_first(qs: QuerySet) -> Any:
    queryset = (
        qs if _native_first_last_preserves_ordering(qs, "first")
        else _order_by_model_key(qs)
    )
    for obj in queryset[:1]:
        return obj
    return None


def execute_combinator_last(qs: QuerySet) -> Any:
    queryset = (
        qs.reverse() if _native_first_last_preserves_ordering(qs, "last")
        else _order_by_model_key(qs, descending=True)
    )
    for obj in queryset[:1]:
        return obj
    return None


def _has_combinator_order_error(
    qs: QuerySet, vendor: str, *, clear_ordering: bool = False, exists: bool = False
) -> bool:
    if not clear_ordering and qs._native_combinator_default_order_error:
        return True
    for index, branch in enumerate(qs._native_combinator_branches):
        if branch._native_combinator_plan is None:
            continue
        if index and qs._native_combinator_op != "union" and qs._native_combinator_plan.is_empty():
            if vendor == "sqlite" and branch._native_combinator_default_order_error:
                return True
            continue
        branch_exists = exists and qs._native_combinator_op == "union"
        clear_branch = clear_ordering and _DJANGO_61 and not branch._native_combinator_plan.is_sliced()
        if _has_combinator_order_error(
            branch, vendor, clear_ordering=branch_exists or clear_branch, exists=branch_exists
        ):
            if vendor == "sqlite" and branch._native_combinator_default_order_error:
                _raise_combinator_compile_error(
                    "limit_in_compound_subquery" if branch._native_combinator_plan.is_sliced()
                    else "order_by_in_compound_subquery"
                )
            return True
    return False


def _needs_django_combined_functions(flags: int, conn: Any) -> bool:
    if not flags:
        return False
    from stochelo.bridge import validate_function_features

    try:
        return validate_function_features(flags, conn)
    except NotSupportedError:
        return True


def _combinator_fallback(plan: NativeCombinatorPlan, conn: Any) -> str | None:
    reason = native_connection_fallback(conn)
    if reason is not None:
        return reason
    if _needs_django_combined_functions(plan.function_flags(), conn):
        return "unsupported_vendor"
    return None


def _needs_django_combined_projection(qs: QuerySet) -> bool:
    if qs._fields != ():
        return False
    primary = qs._native_combinator_branches[0]
    return bool(primary._native_deferred[0] or primary._native_select_related)


def _pack_projection_rows(qs: QuerySet, rows: list[Any]) -> list[Any]:
    if qs._iterable_class is FlatValuesListIterable:
        indices = qs._native_tuple_packs[0][1]
        if indices == tuple(range(len(qs._native_select_items))):
            return rows
        get = itemgetter(*indices) if isinstance(indices, tuple) else itemgetter(indices)
        return [get(row) for row in rows]
    getters = tuple(
        itemgetter(*indices) if isinstance(indices, tuple) else itemgetter(indices)
        for _, indices in qs._native_tuple_packs
    )
    if qs._iterable_class is ValuesIterable:
        fields = tuple(zip(qs._native_select_keys, getters))
        return [{name: get(row) for name, get in fields} for row in rows]
    if qs._iterable_class is NamedValuesListIterable:
        row_type = create_namedtuple_class(*qs._native_select_keys)
        return [tuple.__new__(row_type, (get(row) for get in getters)) for row in rows]
    return [tuple(get(row) for get in getters) for row in rows]


def _finish_combinator_fetch(qs: QuerySet, *, empty_short_circuit: bool = False) -> None:
    if qs._prefetch_related_lookups and not qs._prefetch_done:
        qs._prefetch_related_objects()
    record_native_execution(empty_short_circuit=empty_short_circuit)


def execute_combinator_fetch(
    qs: QuerySet,
    orig_fetch_all: Any,
    resolve_items_converters_fn: Any,
    apply_row_converters_fn: Any,
    apply_row_coercions_fn: Any,
) -> None:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    db_alias = qs.db
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        record_fallback_execution("cross_db_subquery")
        orig_fetch_all(qs)
        return
    conn = connections[db_alias]
    iterable_cls = qs._iterable_class

    reason = "model_inheritance_or_proxy" if schema is None else _combinator_fallback(comb_plan, conn)
    if reason is not None:
        record_fallback_execution(reason)
        orig_fetch_all(qs)
        return

    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        ValuesListIterable,
        FlatValuesListIterable,
        NamedValuesListIterable,
    ):
        record_fallback_execution("has_custom_init_or_signals")
        orig_fetch_all(qs)
        return

    if _needs_django_combined_projection(qs):
        record_fallback_execution("has_joins_or_relations")
        orig_fetch_all(qs)
        return

    if _has_combinator_order_error(qs, conn.vendor):
        if (
            qs._fields is not None
            and not schema.has_unsupported_default_ordering
            and not _can_extend_combined_ordering(qs)
        ):
            raise DatabaseError(
                "ORDER BY term does not match any column in the result set."
            )
        record_fallback_execution("unsupported_default_ordering")
        orig_fetch_all(qs)
        return

    err_code, is_empty, sql_str, params = comb_plan.compile_select(conn.vendor)
    if err_code is not None:
        _raise_combinator_compile_error(err_code)

    if is_empty:
        qs._result_cache = []
        _finish_combinator_fetch(qs, empty_short_circuit=True)
        return

    from stochelo.bridge import resolve_db_params
    from stochelo.upserts import _apply_known_related_objects
    from stochelo.wire import try_execute_wire_select

    visible_cols: int | None = getattr(qs, "_native_combinator_visible_cols", None)
    joins_by_key = getattr(qs, "_native_joins", {})
    ann_aliases: tuple[str, ...] = ()
    rel_offsets = []
    if qs._native_select_related:
        columns, rel_offsets = _combined_related_columns(qs, joins_by_key)
        wire_items = tuple(("col", ref) for ref in columns)
    elif iterable_cls is ModelIterable:
        ann_aliases, _ = _selected_model_ann_items(qs)
        wire_items = qs._native_select_items if ann_aliases or qs._native_deferred[0] else ()
    else:
        wire_items = qs._native_select_items
    fetch_mode = getattr(qs, "_fetch_mode", None) if HAS_FETCH_MODES else None
    expanded_tuple = (
        iterable_cls in (ValuesListIterable, NamedValuesListIterable)
        and comb_plan.has_distinct_order_columns()
    )
    if not expanded_tuple and (
        visible_cols is None or iterable_cls in (ValuesIterable, FlatValuesListIterable)
    ):
        wire_ok, wire_rows = try_execute_wire_select(
            qs,
            conn,
            schema,
            ValuesListIterable if qs._native_tuple_packs else iterable_cls,
            sql_str,
            params,
            wire_items,
            joins_by_key,
            ann_aliases,
            rel_offsets,
            is_deferred_active=bool(qs._native_deferred[0]),
            fetch_mode=fetch_mode,
        )
        if wire_ok and wire_rows is not None:
            if iterable_cls is ModelIterable and wire_rows:
                if fetch_mode is not None and not rel_offsets:
                    apply_fetch_mode_to_models(wire_rows, fetch_mode)
                if qs._known_related_objects:
                    _apply_known_related_objects(qs, wire_rows)
            if qs._native_tuple_packs:
                wire_rows = _pack_projection_rows(qs, wire_rows)
            qs._result_cache = wire_rows
            _finish_combinator_fetch(qs)
            return

    if rel_offsets:
        record_fallback_execution("has_joins_or_relations")
        orig_fetch_all(qs)
        return

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        rows = cursor.fetchall()

    if visible_cols is not None or expanded_tuple:
        width = visible_cols or len(qs._native_select_items)
        rows = [row[:width] for row in rows]

    is_sqlite = conn.vendor == "sqlite"
    if iterable_cls is ModelIterable and not ann_aliases:
        bool_mask_t, converters = resolve_colref_converters(
            schema, qs._native_select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        coercions: list[tuple[int, str]] = []
    else:
        items = qs._native_select_items
        bool_mask, converters, coercions = resolve_items_converters_fn(
            schema, items[:visible_cols], joins_by_key, conn
        )

    if converters:
        rows = apply_row_converters_fn(rows, converters, conn)
    if coercions:
        rows = apply_row_coercions_fn(rows, coercions, is_sqlite)

    if iterable_cls is ModelIterable:
        base_attnames = _combined_model_attnames(qs)
        model_attnames = base_attnames + ann_aliases
        if can_hydrate_model_natively(schema):
            qs._result_cache = hydrate_models(
                qs.model,
                ModelState,
                qs.db,
                model_attnames,
                bool_mask,
                rows,
            )
            if fetch_mode is not None and qs._result_cache:
                apply_fetch_mode_to_models(qs._result_cache, fetch_mode)
        else:
            qs._result_cache = hydrate_models_from_db(
                qs.model,
                qs.db,
                base_attnames,
                bool_mask,
                rows,
                ann_aliases=ann_aliases,
                fetch_mode=fetch_mode,
            )
        if qs._known_related_objects:
            _apply_known_related_objects(qs, qs._result_cache)
    elif qs._native_tuple_packs:
        qs._result_cache = _pack_projection_rows(qs, hydrate_values_list(bool_mask, False, rows))
    elif iterable_cls is ValuesIterable:
        qs._result_cache = hydrate_values(qs._native_select_keys, bool_mask, rows)
    elif iterable_cls is FlatValuesListIterable:
        qs._result_cache = hydrate_values_list(bool_mask, True, rows)
    elif iterable_cls is NamedValuesListIterable:
        tuple_cls = create_namedtuple_class(*qs._native_select_keys)
        qs._result_cache = hydrate_named_values_list(tuple_cls, bool_mask, rows)
    else:
        qs._result_cache = hydrate_values_list(bool_mask, False, rows)

    _finish_combinator_fetch(qs)


def _clear_count_branch_ordering(qs: QuerySet, plan: NativeCombinatorPlan) -> bool:
    if not _DJANGO_61 or plan.is_sliced():
        return False
    if not qs._native_combinator_ops or not qs._native_select_items:
        return True
    first = qs._native_combinator_branches[0]
    while first._native_combinator_op is not None:
        first = first._native_combinator_branches[0]
    if first._native_plan.has_group_by():
        if qs._fields is None:
            return True
        for op, payload in reversed(qs._native_combinator_ops):
            if op != "order_by":
                continue
            for term in payload:
                if isinstance(term, OrderBy):
                    return False
                name = term.name if type(term) is F else term.removeprefix("-")
                idx = _resolve_combinator_order_index(qs, name)
                if idx is None or idx >= len(qs._native_select_items):
                    return build_combinator_django_query(qs).orderby_issubset_groupby
                item = qs._native_select_items[idx]
                if item[0] == "expr":
                    return build_combinator_django_query(qs).orderby_issubset_groupby
                if item not in first._native_group_by:
                    return False
            break
    return True


def _needs_django_combined_count(qs: QuerySet, plan: NativeCombinatorPlan) -> bool:
    if not _can_extend_combined_ordering(qs):
        return False
    if qs._fields is not None or plan.is_sliced() or not qs._native_order_explicit:
        return True
    for op, fields in reversed(qs._native_combinator_ops):
        if op == "order_by":
            for name, _ in _parse_combinator_order_items(fields) or ():
                try:
                    field = qs.model._meta.get_field(name.split("__", 1)[0])
                except FieldDoesNotExist:
                    continue
                if field.is_relation:
                    return True
            break
    return False


def _compile_combinator_count(qs: QuerySet, plan: NativeCombinatorPlan, vendor: str):
    clear_branches = _clear_count_branch_ordering(qs, plan)
    if (
        qs._fields is not None
        and not qs._native_schema.has_unsupported_default_ordering
        and not _can_extend_combined_ordering(qs)
        and _has_combinator_order_error(
            qs, vendor, clear_ordering=clear_branches or (not _DJANGO_61 and not plan.is_sliced())
        )
    ):
        raise DatabaseError("ORDER BY term does not match any column in the result set.")
    return plan.compile_count(vendor, clear_branches)


def execute_combinator_count(qs: QuerySet, orig_count: Any) -> int:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    db_alias = qs.db
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        record_fallback_execution("cross_db_subquery")
        return orig_count(qs)
    conn = connections[db_alias]
    if (reason := _combinator_fallback(comb_plan, conn)) is not None:
        record_fallback_execution(reason)
        return orig_count(qs)

    if _needs_django_combined_count(qs, comb_plan):
        from django.db.models import Count
        from stochelo.patch import _aggregate_projected_rows

        record_fallback_execution("unsupported_default_ordering")
        return _aggregate_projected_rows(qs, (), {"__count": Count("*")})["__count"]
    err_code, is_empty, sql_str, params = _compile_combinator_count(qs, comb_plan, conn.vendor)
    if err_code is not None:
        _raise_combinator_compile_error(err_code)

    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return 0

    from stochelo.bridge import resolve_db_params
    from stochelo.wire import try_execute_wire_count

    wire_ok, wire_count = try_execute_wire_count(conn, sql_str, params)
    if wire_ok:
        record_native_execution(empty_short_circuit=False)
        return wire_count

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    record_native_execution(empty_short_circuit=False)
    return int(row[0]) if row else 0


class _DistinctExistsQuery(CombinedProjectionQuery):
    """Read the complete distinct result before checking whether the page has a row."""

    def as_sql(self, compiler, connection):
        if self.subquery and self.where.contains_over_clause:
            ranked = self.clone()
            ranked.subquery = False
            sql_text, params = ranked.get_compiler(connection=connection).as_sql()
            return f"(SELECT 1 FROM ({sql_text}) ranked_rows)", params
        sql_text, params = super().as_sql(compiler, connection)
        if connection.vendor == "sqlite" and self.subquery:
            sql_text = f"(SELECT 1 FROM {sql_text} distinct_rows)"
        return sql_text, params


def _needs_exists_groups(query: sql.Query) -> bool:
    return query.group_by is not None and bool(
        query.low_mark or query.group_by == () or query.where.contains_aggregate
    )


def has_set_returning_rows(query: sql.Query) -> bool:
    """Selected or ordered set-returning functions can change the number of rows."""
    if query.annotations and any(
        getattr(expr, "set_returning", False) for expr in query.annotation_select.values()
    ):
        return True
    ordering = query.extra_order_by or query.order_by
    if not ordering and query.default_ordering and query.model:
        ordering = query.get_meta().ordering
    for term in ordering or ():
        expr = term.expression if isinstance(term, OrderBy) else term
        if isinstance(expr, F):
            expr = expr.name
        if isinstance(expr, str):
            expr = query.annotations.get(expr.removeprefix("-"))
        if getattr(expr, "set_returning", False):
            return True
    return False


def has_set_returning_default(qs: QuerySet) -> bool:
    return (
        qs._native_schema is not None and qs._native_schema.has_unsupported_default_ordering
        and not qs._native_order_explicit and has_set_returning_rows(qs.query)
    )


def needs_exists_projection(query: sql.Query) -> bool:
    return bool(
        query.combinator or query.distinct_fields or (query.distinct and query.is_sliced)
        or (
            (query.low_mark or query.where.contains_over_clause)
            and (query.order_by or query.extra_order_by or default_ordering_may_join(query))
        )
        or _needs_exists_groups(query)
        or has_set_returning_rows(query)
    )


def _can_drop_union_columns(query: sql.Query, *, keep_count: bool = False) -> bool:
    """Keep columns when removing duplicates could change which rows reach the page."""
    keep_count = keep_count or bool(query.low_mark)
    if query.combinator != "union" or (keep_count and not query.combinator_all):
        return False
    if query.distinct and query.is_sliced:
        return False
    for part in query.combined_queries:
        if part.is_sliced:
            return False
        if part.combinator:
            if not _can_drop_union_columns(part, keep_count=keep_count):
                return False
            continue
        if (
            part.group_by is not None or part.where.contains_over_clause
            or has_set_returning_rows(part)
        ):
            return False
        if keep_count and (
            part.distinct or part.order_by or part.extra_order_by
            or (part.default_ordering and part.get_meta().ordering)
        ):
            return False
    return True


def get_exists_query(query: sql.Query) -> sql.Query:
    """Keep the input columns that determine set membership and pagination."""
    if not needs_exists_projection(query) or _can_drop_union_columns(query):
        return query.exists()
    if (
        query.subquery and (query.distinct or query.combinator_all)
        and (query.low_mark or query.where.contains_over_clause)
        and type(query) in (sql.Query, CombinedProjectionQuery)
    ):
        limited = query.chain(_DistinctExistsQuery)
    elif query.combinator and query.selected and type(query) is sql.Query:
        limited = query.chain(CombinedProjectionQuery)
    else:
        limited = query.clone()
    if (
        (not limited.low_mark or limited.distinct_fields)
        and not needs_combined_ordering(limited)
        and not _needs_exists_groups(limited)
        and not has_set_returning_rows(limited)
        and not limited.where.contains_over_clause
    ):
        limited.clear_ordering(force=True)
    if (
        limited.annotations and not limited.combinator and not limited.distinct
        and limited.group_by is None and not limited.where.contains_over_clause
    ):
        generated = [
            name for name, expr in limited.annotation_select.items()
            if getattr(expr, "set_returning", False)
        ]
        if generated:
            limited.set_annotation_mask(generated)
    limited.set_limits(high=1)
    return limited


def _union_exists_projection(
    qs: QuerySet, plan: NativeCombinatorPlan, inherited: bool = False
) -> bool | None:
    if qs._native_combinator_op != "union":
        return False
    has_fields = bool(qs._fields)
    keep = inherited or (qs._fields is not None and plan.keeps_distinct_fields())
    if keep and any(kind != "col" for kind, _ in qs._native_select_items):
        return None
    for branch in qs._native_combinator_branches:
        if keep and branch._fields != qs._fields:
            return None
        if branch._fields is not None and bool(branch._fields) != has_fields:
            return None
        nested = branch._native_combinator_plan
        if (
            nested is None
            and branch._native_plan.is_distinct()
            and branch._native_plan.is_sliced()
            and (
                (branch._fields and "a" in branch._native_select_keys)
                or ("a" in branch._native_annotations and branch._native_annotations["a"].selected)
            )
        ):
            return None
        if nested is not None and _union_exists_projection(branch, nested, keep) is None:
            return None
    return has_fields


def _combinator_exists_plan(
    qs: QuerySet, plan: NativeCombinatorPlan
) -> NativeCombinatorPlan | None:
    if _projects_nested_combination(qs) or _can_extend_combined_ordering(qs):
        return None
    return plan


def _compile_combinator_exists(
    qs: QuerySet, plan: NativeCombinatorPlan, vendor: str, keep_projection: bool
):
    if (
        qs._fields is not None
        and not qs._native_schema.has_unsupported_default_ordering
        and _has_combinator_order_error(qs, vendor, clear_ordering=True, exists=True)
    ):
        raise DatabaseError("ORDER BY term does not match any column in the result set.")
    return plan.compile_exists(vendor, keep_projection, _DJANGO_61)


def execute_combinator_exists(qs: QuerySet, orig_exists: Any) -> bool:
    comb_plan = _combinator_exists_plan(qs, qs._native_combinator_plan)
    if comb_plan is None:
        materialize_combinator_query(qs, "has_annotations_or_expressions")
        record_fallback_execution("has_annotations_or_expressions")
        return get_exists_query(qs.query).get_compiler(qs.db).has_results()
    db_alias = qs.db
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        record_fallback_execution("cross_db_subquery")
        return orig_exists(qs)
    conn = connections[db_alias]
    if (reason := _combinator_fallback(comb_plan, conn)) is not None:
        record_fallback_execution(reason)
        if not is_supported_native_vendor(conn):
            return orig_exists(qs)
        query = get_exists_query(build_combinator_django_query(qs))
        return query.get_compiler(db_alias).has_results()

    keep_projection = _union_exists_projection(qs, comb_plan)
    if keep_projection is None:
        materialize_combinator_query(qs, "has_annotations_or_expressions")
        record_fallback_execution("has_annotations_or_expressions")
        return get_exists_query(qs.query).get_compiler(qs.db).has_results()
    err_code, is_empty, sql_str, params = _compile_combinator_exists(
        qs, comb_plan, conn.vendor, keep_projection
    )
    if err_code is not None:
        _raise_combinator_compile_error(err_code)

    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return False

    from stochelo.bridge import resolve_db_params
    from stochelo.wire import try_execute_wire_exists

    wire_ok, wire_exists = try_execute_wire_exists(conn, sql_str, params)
    if wire_ok:
        record_native_execution(empty_short_circuit=False)
        return wire_exists

    with conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, conn))
        row = cursor.fetchone()

    record_native_execution(empty_short_circuit=False)
    return row is not None


def format_explain_rows(rows: Any, explain_format: str | None) -> str:
    is_json = bool(explain_format and explain_format.lower() == "json")
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
        elif is_json:
            lines.append(" ".join(c if isinstance(c, str) else json.dumps(c) for c in row))
        else:
            lines.append(" ".join(str(c) for c in row))
    return "\n".join(lines)


def execute_combinator_explain(
    qs: QuerySet,
    orig_explain: Any,
    explain_format: str | None,
    options: dict[str, Any],
) -> str:
    comb_plan: NativeCombinatorPlan = qs._native_combinator_plan
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    db_alias = qs.db
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        record_fallback_execution("cross_db_subquery")
        return orig_explain(qs, format=explain_format, **options)
    conn = connections[db_alias]
    iterable_cls = qs._iterable_class
    reason = "model_inheritance_or_proxy" if schema is None else _combinator_fallback(comb_plan, conn)
    if reason is not None:
        record_fallback_execution(reason)
        return orig_explain(qs, format=explain_format, **options)
    if iterable_cls not in (
        ModelIterable,
        ValuesIterable,
        ValuesListIterable,
        FlatValuesListIterable,
        NamedValuesListIterable,
    ):
        record_fallback_execution("has_custom_init_or_signals")
        return orig_explain(qs, format=explain_format, **options)

    if _has_combinator_order_error(qs, conn.vendor):
        record_fallback_execution("unsupported_default_ordering")
        return orig_explain(qs, format=explain_format, **options)

    err_code, is_empty, sql_str, params = comb_plan.compile_select(conn.vendor)
    if err_code is not None:
        _raise_combinator_compile_error(err_code)

    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return ""

    prefix = conn.ops.explain_query_prefix(explain_format, **options)
    explain_sql = f"{prefix} {sql_str}"

    from stochelo.bridge import resolve_db_params

    with conn.cursor() as cursor:
        cursor.execute(explain_sql, resolve_db_params(params, conn))
        rows = cursor.fetchall()

    record_native_execution(empty_short_circuit=False)
    return format_explain_rows(rows, explain_format)
