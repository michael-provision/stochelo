from __future__ import annotations

from dataclasses import dataclass
import datetime
from decimal import Decimal
import ipaddress
import math
from typing import Any
import uuid

import django
from django.db import models
from django.db.models import Q, lookups as django_lookups, sql
from django.db.models.expressions import BaseExpression, Col, ColPairs, Ref
from django.db.models.fields import related_lookups
from django.db.models.query import ModelIterable, QuerySet
from django.db.models.sql.constants import LOUTER
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.where import AND, OR, NothingNode, WhereNode

from stochelo._native import NativeQueryPlan
from stochelo.coverage_ext import make_initial_plan
from stochelo.oplog import _OPS_EMPTY, _push_op
from stochelo.query_proxy import has_non_shadow_query, track_queryset
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    HAS_FETCH_MODES,
    JoinEdge,
    ModelNativeSchema,
    build_mti_target_parent_edges,
    can_join_mti_target,
    default_ordering_may_join,
    get_native_schema,
    resolve_mti_join_key,
)

_OBJ_NEW = object.__new__
_DEFAULT_SUBQ_ALIASES = frozenset({"T"})
_RECOVERABLE_LOOKUP_TYPES: dict[type[Any], str] = {
    django_lookups.IsNull: "isnull",
    related_lookups.RelatedIsNull: "isnull",
    django_lookups.Exact: "exact",
    django_lookups.IntegerFieldExact: "exact",
    related_lookups.RelatedExact: "exact",
    django_lookups.In: "in",
    related_lookups.RelatedIn: "in",
    django_lookups.GreaterThan: "gt",
    django_lookups.IntegerGreaterThan: "gt",
    related_lookups.RelatedGreaterThan: "gt",
    django_lookups.GreaterThanOrEqual: "gte",
    django_lookups.IntegerGreaterThanOrEqual: "gte",
    related_lookups.RelatedGreaterThanOrEqual: "gte",
    django_lookups.LessThan: "lt",
    django_lookups.IntegerLessThan: "lt",
    related_lookups.RelatedLessThan: "lt",
    django_lookups.LessThanOrEqual: "lte",
    django_lookups.IntegerLessThanOrEqual: "lte",
    related_lookups.RelatedLessThanOrEqual: "lte",
}
_RECOVERABLE_SCALAR_TYPES = (
    int,
    str,
    bytes,
    Decimal,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    uuid.UUID,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
)
_CLEAN_QUERY_ALLOWED_DICT_KEYS = frozenset(
    {
        "model",
        "alias_refcount",
        "alias_map",
        "alias_cols",
        "external_aliases",
        "table_map",
        "used_aliases",
        "where",
        "annotations",
        "extra",
        "_filtered_relations",
        "_annotation_select_cache",
        "_extra_select_cache",
        "base_table",
        "subq_aliases",
        "deferred_loading",
        "select_related",
        "low_mark",
        "high_mark",
        "order_by",
        "default_ordering",
        "standard_ordering",
        "default_cols",
        "distinct",
        "distinct_fields",
        "group_by",
        "select_for_update",
        "select_for_update_nowait",
        "select_for_update_skip_locked",
        "select_for_update_of",
        "select_for_no_key_update",
        "values_select",
        "select",
        "selected",
        "annotation_select_mask",
        "extra_select_mask",
        "extra_tables",
        "extra_order_by",
        "combinator",
        "combinator_all",
        "combined_queries",
        "explain_info",
        "filter_is_sticky",
        "subquery",
        "contains_subquery",
        "alias_prefix",
        "compiler",
        "max_depth",
    }
)
_RECOVERABLE_QUERY_ALLOWED_DICT_KEYS = _CLEAN_QUERY_ALLOWED_DICT_KEYS | frozenset(
    {"_lookup_joins"}
)


def is_clean_unmodified_django_query(q: Any, model: type[models.Model]) -> bool:
    """Return True iff `q` is an exact, untouched `sql.Query(model)` instance.

    Permits only the completely empty alias state from `sql.Query.__init__` or
    the single base-table alias populated by `get_initial_alias()`. Any filter,
    annotation, ordering change, slice, distinct, extra clause, deferred field,
    combinator, lock, custom attribute, or join returns False.
    """
    if type(q) is not sql.Query or q.model is not model:
        return False

    q_dict = q.__dict__
    if not _CLEAN_QUERY_ALLOWED_DICT_KEYS.issuperset(q_dict):
        return False

    where = q.where
    if (
        type(where) is not WhereNode
        or where.children
        or where.negated
        or where.connector != AND
    ):
        return False

    if q.annotations or q._filtered_relations:
        return False

    if (
        q.extra
        or q.extra_tables
        or q.extra_order_by
        or q.extra_select_mask is not None
        or q._extra_select_cache is not None
    ):
        return False

    if q.annotation_select_mask is not None or q._annotation_select_cache is not None:
        return False

    if q.select_related is not False or q.max_depth != sql.Query.max_depth:
        return False

    deferred = q.deferred_loading
    if (
        type(deferred) is not tuple
        or len(deferred) != 2
        or deferred[0]
        or deferred[1] is not True
    ):
        return False

    if q.low_mark != 0 or q.high_mark is not None:
        return False

    if q.distinct or q.distinct_fields:
        return False

    if q.combinator is not None or q.combinator_all or q.combined_queries:
        return False

    if (
        q.order_by
        or q.default_ordering is not True
        or q.standard_ordering is not True
        or q.default_cols is not True
    ):
        return False

    if q.group_by is not None:
        return False

    if (
        q.select_for_update
        or q.select_for_update_nowait
        or q.select_for_update_skip_locked
        or q.select_for_update_of
        or q.select_for_no_key_update
    ):
        return False

    if q.values_select or q.select or q.selected is not None:
        return False

    if (
        q.subq_aliases != _DEFAULT_SUBQ_ALIASES
        or q.alias_prefix != "T"
        or q.alias_cols is not True
        or q.compiler != "SQLCompiler"
    ):
        return False

    if (
        q.explain_info is not None
        or q.filter_is_sticky
        or q.subquery
        or q.contains_subquery
    ):
        return False

    if q.external_aliases or q.used_aliases:
        return False

    table = model._meta.db_table
    if "base_table" in q_dict and q_dict["base_table"] != table:
        return False

    alias_map = q.alias_map
    if not alias_map:
        if q.alias_refcount or q.table_map:
            return False
    else:
        if len(alias_map) != 1 or table not in alias_map:
            return False
        base_entry = alias_map[table]
        if (
            type(base_entry) is not BaseTable
            or base_entry.table_name != table
            or base_entry.table_alias != table
        ):
            return False
        if q.alias_refcount not in ({table: 0}, {table: 1}) or q.table_map != {table: [table]}:
            return False

    if q.is_empty():
        return False

    return True


@dataclass(frozen=True)
class RecoveredQuerySpec:
    schema: ModelNativeSchema
    filter_q: Q | None = None
    select_related_paths: tuple[str, ...] = ()
    order_by_terms: tuple[str, ...] = ()


def _is_recoverable_scalar_rhs(val: Any) -> bool:
    if val is None or hasattr(val, "resolve_expression") or hasattr(val, "as_sql"):
        return False
    if isinstance(val, float):
        return math.isfinite(val)
    if isinstance(val, Decimal):
        return val.is_finite()
    return isinstance(val, _RECOVERABLE_SCALAR_TYPES)


def _translate_where_node(
    node: Any,
    schema: ModelNativeSchema,
    base_table: str,
) -> Q | None:
    if type(node) is not WhereNode or node.connector not in (AND, OR):
        return None
    if not node.children:
        return None
    q_children: list[Any] = []
    for child in node.children:
        if type(child) is WhereNode:
            sub_q = _translate_where_node(child, schema, base_table)
            if sub_q is None:
                return None
            q_children.append(sub_q)
            continue
        lookup_name = _RECOVERABLE_LOOKUP_TYPES.get(type(child))
        if lookup_name is None:
            return None
        if getattr(child, "bilateral_transforms", None):
            return None
        lhs = getattr(child, "lhs", None)
        if type(lhs) is not Col or lhs.alias != base_table:
            return None
        target_field = lhs.target
        col_name = getattr(target_field, "column", None)
        if not isinstance(col_name, str):
            return None
        spec = schema.fields_by_column.get(col_name)
        if spec is None or spec.parent_join_key is not None or target_field is not spec.field:
            return None
        if lhs.output_field is not spec.field and not (
            spec.is_foreign_key and lhs.output_field is spec.field.target_field
        ):
            return None
        rhs = getattr(child, "rhs", None)
        if hasattr(rhs, "resolve_expression") or hasattr(rhs, "as_sql"):
            return None
        if lookup_name == "isnull":
            if type(rhs) is not bool:
                return None
            rhs_val: Any = rhs
        elif lookup_name == "in":
            if type(rhs) not in (list, tuple, set, frozenset):
                return None
            items: list[Any] = []
            for item in rhs:
                if item is None:
                    items.append(None)
                elif _is_recoverable_scalar_rhs(item):
                    items.append(item)
                else:
                    return None
            rhs_val = items
        else:
            if not _is_recoverable_scalar_rhs(rhs):
                return None
            rhs_val = rhs
        q_children.append((f"{spec.attname}__{lookup_name}", rhs_val))
    return Q(*q_children, _connector=node.connector, _negated=bool(node.negated))


def _extract_select_related_paths(
    sr_dict: dict[Any, Any],
    root_schema: ModelNativeSchema,
) -> tuple[str, ...] | None:
    paths: list[str] = []

    def _walk(node: Any, cur_schema: ModelNativeSchema, prefix: str | None, depth: int) -> bool:
        if type(node) is not dict or depth > 32:
            return False
        for key, sub in node.items():
            if type(key) is not str or not key or "__" in key:
                return False
            fk = cur_schema.forward_fks_by_name.get(key)
            if fk is None or fk.is_parent_link:
                return False
            target_schema = get_native_schema(fk.target_model)
            if target_schema is None or not can_join_mti_target(target_schema, fk.target_join_col):
                return False
            if type(sub) is not dict:
                return False
            path = f"{prefix}__{key}" if prefix is not None else key
            if sub:
                if not _walk(sub, target_schema, path, depth + 1):
                    return False
            else:
                paths.append(path)
        return True

    if not _walk(sr_dict, root_schema, None, 1):
        return None
    return tuple(paths)


def _extract_order_by_terms(
    order_by: Any,
    default_ordering: bool,
    schema: ModelNativeSchema,
) -> tuple[str, ...] | None:
    if not order_by:
        if default_ordering is not True:
            return None
        return ()
    if type(order_by) not in (tuple, list):
        return None
    terms: list[str] = []
    for term in order_by:
        if type(term) is not str or not term or term == "?" or "__" in term:
            return None
        raw = term[1:] if term[0] in ("-", "+") else term
        if not raw:
            return None
        spec = schema.fields_by_lookup_name.get(raw)
        if spec is None or spec.parent_join_key is not None:
            return None
        if spec.is_foreign_key and raw == spec.name:
            return None
        terms.append(term)
    return tuple(terms)


def extract_recoverable_django_query(
    q: Any,
    model: type[models.Model],
    *,
    for_delete: bool = False,
) -> RecoveredQuerySpec | None:
    """Inspect `q` without mutating it and return a `RecoveredQuerySpec` when
    `q` is either an untouched `sql.Query(model)` or carries only sound base-table
    filters, forward FK/O2O `select_related` paths, and simple base-table `order_by`
    clauses. Returns `None` for any disallowed feature or mutation.
    """
    if type(q) is not sql.Query or q.model is not model:
        return None

    q_dict = q.__dict__
    if not _RECOVERABLE_QUERY_ALLOWED_DICT_KEYS.issuperset(q_dict):
        return None

    if q.annotations or q._filtered_relations:
        return None

    if (
        q.extra
        or q.extra_tables
        or q.extra_order_by
        or q.extra_select_mask is not None
        or q._extra_select_cache is not None
    ):
        return None

    if q.annotation_select_mask is not None or q._annotation_select_cache is not None:
        return None

    if q.max_depth != sql.Query.max_depth:
        return None

    deferred = q.deferred_loading
    if (
        type(deferred) is not tuple
        or len(deferred) != 2
        or deferred[0]
        or deferred[1] is not True
    ):
        return None

    if q.low_mark != 0 or q.high_mark is not None:
        return None

    if q.distinct or q.distinct_fields:
        return None

    if q.combinator is not None or q.combinator_all or q.combined_queries:
        return None

    if q.standard_ordering is not True or q.default_cols is not True:
        return None

    if q.group_by is not None:
        return None

    if (
        q.select_for_update
        or q.select_for_update_nowait
        or q.select_for_update_skip_locked
        or q.select_for_update_of
        or q.select_for_no_key_update
    ):
        return None

    if q.values_select or q.select or q.selected is not None:
        return None

    if (
        q.subq_aliases != _DEFAULT_SUBQ_ALIASES
        or q.alias_prefix != "T"
        or q.alias_cols is not True
        or q.compiler != "SQLCompiler"
    ):
        return None

    if (
        q.explain_info is not None
        or q.filter_is_sticky
        or q.subquery
        or q.contains_subquery
    ):
        return None

    if q.external_aliases or q.is_empty():
        return None

    table = model._meta.db_table
    if "base_table" in q_dict and q_dict["base_table"] != table:
        return None

    where = q.where
    if type(where) is not WhereNode or where.connector not in (AND, OR):
        return None

    is_bare_where = not where.children and not where.negated and where.connector == AND
    is_bare_sr = q.select_related is False
    is_bare_order = not q.order_by and q.default_ordering is True

    if is_bare_where and is_bare_sr and is_bare_order:
        if q.used_aliases:
            return None
        alias_map = q.alias_map
        if not alias_map:
            if q.alias_refcount or q.table_map:
                return None
        else:
            if len(alias_map) != 1 or table not in alias_map:
                return None
            base_entry = alias_map[table]
            if (
                type(base_entry) is not BaseTable
                or base_entry.table_name != table
                or base_entry.table_alias != table
            ):
                return None
            if q.alias_refcount not in ({table: 0}, {table: 1}) or q.table_map != {table: [table]}:
                return None
        schema = get_native_schema(model)
        if schema is None:
            return None
        return RecoveredQuerySpec(schema=schema)

    schema = get_native_schema(model)
    if schema is None or schema.is_mti:
        return None

    if q.select_related is False:
        sr_paths: tuple[str, ...] = ()
    elif type(q.select_related) is dict:
        extracted_sr = _extract_select_related_paths(q.select_related, schema)
        if extracted_sr is None:
            return None
        sr_paths = extracted_sr
    else:
        return None

    order_by_terms = _extract_order_by_terms(q.order_by, for_delete or q.default_ordering, schema)
    if order_by_terms is None:
        return None

    if q.used_aliases and any(a != table for a in q.used_aliases):
        return None

    alias_map = q.alias_map
    if not alias_map:
        if q.alias_refcount or q.table_map:
            return None
    else:
        if table not in alias_map:
            return None
        base_entry = alias_map[table]
        if (
            type(base_entry) is not BaseTable
            or base_entry.table_name != table
            or base_entry.table_alias != table
        ):
            return None
        if table not in q.table_map or not q.table_map[table] or q.table_map[table][0] != table:
            return None
        for alias, entry in alias_map.items():
            if alias == table:
                continue
            if type(entry) is not Join or getattr(entry, "filtered_relation", None) is not None:
                return None
            if q.alias_refcount.get(alias, 0) != 0:
                return None
        for alias, count in q.alias_refcount.items():
            if alias != table and count != 0:
                return None

    if not where.children:
        if where.negated:
            return None
        filter_q: Q | None = None
    else:
        filter_q = _translate_where_node(where, schema, table)
        if filter_q is None:
            return None

    return RecoveredQuerySpec(
        schema=schema,
        filter_q=filter_q,
        select_related_paths=sr_paths,
        order_by_terms=order_by_terms,
    )


def has_native_join_filter(qs: QuerySet) -> bool:
    plan = qs._native_plan
    return (
        plan is not None
        and plan.has_filters()
        and (plan.has_joins() or bool(plan.subquery_depth()))
        and not has_non_shadow_query(qs)
    )


def ordering_group_columns(query: sql.Query, using: str) -> tuple[BaseExpression, ...]:
    """Keep ordering joins, adding group keys only for explicit or distinct ordering."""
    explicit = query.order_by or query.extra_order_by
    if not explicit and not default_ordering_may_join(query):
        return ()
    ordering = query.get_compiler(using=using).get_order_by()
    if not explicit and not query.distinct:
        return ()
    return tuple(col for expr, _ in ordering for col in expr.get_group_by_cols())


def groups_by_model_key(query: sql.Query) -> bool:
    if query.group_by is True:
        return True
    missing = set(query.get_meta().pk_fields)
    for expr in query.group_by or ():
        field = expr.source if isinstance(expr, Ref) else expr
        columns = field if isinstance(field, ColPairs) else (field,)
        for col in columns:
            if isinstance(col, Col) and col.alias == query.base_table:
                missing.discard(col.target)
    return not missing


def with_write_subquery(query: sql.Query, using: str) -> sql.Query:
    """Apply HAVING and window predicates while selecting the keys for a write."""
    if query.is_sliced or query.combinator:
        return query
    windowed = query.where.contains_over_clause
    having = query.where.contains_aggregate
    if not windowed and not having:
        return query
    pk = query.get_meta().pk
    if (not windowed or query.group_by is not None) and not groups_by_model_key(query):
        return query
    matching = query.clone()
    matching.select_for_update = False
    groups = []
    if query.group_by is not None:
        for expr in query.annotation_select.values():
            groups.extend(expr.get_group_by_cols())
        groups.extend(ordering_group_columns(matching, using))
    elif query.order_by or query.extra_order_by or default_ordering_may_join(query):
        matching.get_compiler(using=using).get_order_by()
    matching.set_extra_mask(())
    matching.annotations.pop(pk.name, None)
    matching.set_values([pk.name])
    if groups:
        matching.group_by += tuple(groups)
    matching.clear_ordering(force=True)
    outer = query.clone()
    outer.clear_where()
    column = pk.get_col(outer.get_initial_alias())
    outer.add_q(Q(column.get_lookup("in")(column, matching)))
    return outer


def with_native_join_guards(query: sql.Query) -> sql.Query:
    """Retain native null handling when a join becomes outer after Django builds a negated lookup."""

    def guard(node, negated=False):
        if isinstance(node, sql.Query):
            return with_native_join_guards(node)
        if isinstance(node, WhereNode):
            negated ^= node.negated
        elif isinstance(node, BaseExpression):
            negated = False
        else:
            return node

        children = list(node.get_source_expressions())
        changed = False
        for i, child in enumerate(children):
            replacement = guard(child, negated)
            if (
                negated
                and isinstance(child, django_lookups.Lookup)
                and child.lookup_name != "isnull"
                and type(child.lhs) is Col
                and not child.lhs.target.null
                and child.rhs is not None
                and getattr(query.alias_map.get(child.lhs.alias), "join_type", None) == LOUTER
            ):
                includes_null = (
                    django.VERSION >= (6, 1)
                    and child.lookup_name == "in"
                    and isinstance(child.rhs, (list, tuple))
                    and any(item is None for item in child.rhs)
                )
                condition = django_lookups.IsNull(child.lhs, includes_null)
                connector = OR if includes_null else AND
                if node.connector != connector or condition not in children:
                    replacement = WhereNode([replacement, condition], connector=connector)
            if replacement is not child:
                children[i] = replacement
                changed = True
        if not changed:
            return node
        result = node.clone() if isinstance(node, WhereNode) else node.copy()
        result.set_source_expressions(children)
        return result

    where = guard(query.where)
    combined = tuple(with_native_join_guards(q) for q in query.combined_queries)
    annotations = {alias: guard(expr) for alias, expr in query.annotations.items()}
    if (
        where is query.where
        and all(new is old for new, old in zip(combined, query.combined_queries))
        and all(expr is query.annotations[alias] for alias, expr in annotations.items())
    ):
        return query
    adjusted = query.clone()
    adjusted.where = where
    adjusted.combined_queries = combined
    adjusted.annotations = annotations
    return adjusted


def can_recover_clean_queryset(qs: QuerySet) -> ModelNativeSchema | None:
    """Return the native schema iff `qs` holds a clean unmodified `sql.Query`
    with default `QuerySet` presentation state eligible for native recovery.
    """
    if (
        qs._native_plan is not None
        or qs._native_combinator_plan is not None
        or qs._query is None
        or qs.model is None
        or qs._fields is not None
        or qs._iterable_class is not ModelIterable
        or qs._prefetch_related_lookups
        or qs._sticky_filter
        or qs._defer_next_filter
        or qs._deferred_filter is not None
        or qs._result_cache is not None
    ):
        return None
    if not is_clean_unmodified_django_query(qs._query, qs.model):
        return None
    return get_native_schema(qs.model)


def can_recover_queryset(
    qs: QuerySet,
    *,
    allow_cached: bool = False,
    for_delete: bool = False,
) -> RecoveredQuerySpec | None:
    """Return a `RecoveredQuerySpec` iff `qs` holds a recoverable `sql.Query`
    (empty, filtered, `select_related`, and/or simple `order_by`) with default
    `QuerySet` presentation state. Never mutates `qs`.
    """
    query = _get_recovery_candidate(qs, allow_cached)
    if query is None:
        return None
    return extract_recoverable_django_query(query, qs.model, for_delete=for_delete)


def _get_recovery_candidate(qs: QuerySet, allow_cached: bool) -> sql.Query | None:
    if (
        qs._native_plan is not None
        or qs._native_combinator_plan is not None
        or qs._query is None
        or qs.model is None
        or qs._fields is not None
        or qs._iterable_class is not ModelIterable
        or qs._prefetch_related_lookups
        or qs._sticky_filter
        or qs._defer_next_filter
        or qs._deferred_filter is not None
        or (not allow_cached and qs._result_cache is not None)
    ):
        return None
    return qs._query


def _attach_recovered_plan(
    target: QuerySet,
    schema: ModelNativeSchema,
    joins_mask: int,
) -> None:
    if schema.is_mti:
        init_plan, init_joins = make_initial_plan(schema)
        target._native_plan = init_plan
        if init_joins:
            target._native_joins = init_joins
            target._native_state_mask = joins_mask
    else:
        base_plan = schema.__dict__.get("_base_native_plan")
        if base_plan is None:
            base_plan = NativeQueryPlan(schema.native_schema)
            schema.__dict__["_base_native_plan"] = base_plan
        target._native_plan = base_plan
    track_queryset(target)
    target._query = None
    target._native_ops = _OPS_EMPTY
    target._native_schema = schema
    target._native_select_keys = schema.attnames
    target._native_select_refs = schema.select_refs
    target._native_select_items = schema.default_select_items
    target.__dict__.pop("_native_fallback_reason", None)


def _apply_recovered_spec(
    shell: QuerySet,
    spec: RecoveredQuerySpec,
    *,
    joins_mask: int,
) -> QuerySet | None:
    _attach_recovered_plan(shell, spec.schema, joins_mask)
    cur = shell

    if spec.filter_q is not None:
        from stochelo.bridge import build_native_filter

        subquery_dbs: set[str] = set()
        where_filter, having_filter, required_joins, reason, is_empty = build_native_filter(
            spec.schema,
            (spec.filter_q,),
            {},
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or having_filter is not None or required_joins or subquery_dbs:
            return None
        if where_filter is not None:
            cur._native_plan = cur._native_plan.with_filter(where_filter, False)
            cur._native_ops = _push_op(cur._native_ops, "filter", (False, (spec.filter_q,), {}))
        elif not is_empty:
            return None

    if spec.select_related_paths:
        from stochelo.patch import _apply_select_related

        cur = _apply_select_related(cur, spec.select_related_paths)
        if cur._native_plan is None or cur._query is not None:
            return None

    if spec.order_by_terms:
        from stochelo.patch import _apply_order_by

        cur = _apply_order_by(cur, spec.order_by_terms)
        if cur._native_plan is None or cur._query is not None:
            return None

    return cur


def _make_blank_shell(qs: QuerySet) -> QuerySet:
    shell = _OBJ_NEW(qs.__class__)
    shell.model = qs.model
    shell._db = qs._db
    shell._hints = qs._hints.copy() if qs._hints else {}
    shell._result_cache = None
    shell._sticky_filter = False
    shell._for_write = qs._for_write
    shell._prefetch_related_lookups = ()
    shell._prefetch_done = False
    shell._known_related_objects = qs._known_related_objects
    shell._iterable_class = ModelIterable
    if HAS_FETCH_MODES:
        shell._fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        shell._cloning_enabled = True
    shell._fields = None
    shell._defer_next_filter = False
    shell._deferred_filter = None
    return shell


def try_build_recovered_clone(
    qs: QuerySet,
    *,
    joins_mask: int,
    allow_cached: bool = False,
    for_delete: bool = False,
    allow_empty: bool = False,
) -> QuerySet | None:
    """Fast-path native clone builder for `QuerySet` instances carrying a
    recoverable `sql.Query`. Never mutates `qs`.
    """
    query = _get_recovery_candidate(qs, allow_cached)
    if query is None:
        return None
    empty = (
        allow_empty
        and type(query) is sql.Query
        and type(query.where) is WhereNode
        and any(type(child) is NothingNode for child in query.where.children)
    )
    if empty:
        if query.where.connector != AND or query.where.negated:
            return None
        query = query.clone()
        query.where.children = [
            child for child in query.where.children if type(child) is not NothingNode
        ]
    spec = extract_recoverable_django_query(query, qs.model, for_delete=for_delete)
    if spec is None:
        return None
    shell = _make_blank_shell(qs)
    if spec.filter_q is None and not spec.select_related_paths and not spec.order_by_terms:
        _attach_recovered_plan(shell, spec.schema, joins_mask)
    else:
        shell = _apply_recovered_spec(shell, spec, joins_mask=joins_mask)
        if shell is None:
            return None
    if empty:
        shell._native_plan = shell._native_plan.with_empty()
        shell._native_ops = _push_op(shell._native_ops, "empty", None)
    return shell


def try_recover_native_plan_on_clone(
    qs: QuerySet,
    clone: QuerySet,
    *,
    joins_mask: int,
    allow_cached: bool = False,
) -> bool:
    """Attach a recovered `NativeQueryPlan` to `clone` when `qs` carries a
    recoverable `sql.Query`. Never mutates `qs` and leaves `clone` untouched on failure.
    """
    spec = can_recover_queryset(qs, allow_cached=allow_cached)
    if spec is None:
        return False
    if spec.filter_q is None and not spec.select_related_paths and not spec.order_by_terms:
        _attach_recovered_plan(clone, spec.schema, joins_mask)
        return True
    shell = _make_blank_shell(qs)
    recovered = _apply_recovered_spec(shell, spec, joins_mask=joins_mask)
    if recovered is None:
        return False
    for key, val in recovered.__dict__.items():
        if key == "_query" or key.startswith("_native_"):
            clone.__dict__[key] = val
    clone.__dict__.pop("_native_fallback_reason", None)
    return True


def collect_unrestricted_select_related(
    schema: ModelNativeSchema,
    *,
    max_depth: int | None = None,
) -> tuple[dict[str, JoinEdge] | None, list[str], str | None]:
    """Recursively collect non-nullable forward FK/O2O joins for no-arg
    `select_related()`, matching Django `SQLCompiler.get_related_selections`
    with `restricted=False` and `max_depth=sql.Query.max_depth` (default 5).

    Emits joins in DFS pre-order so every parent join key precedes all of its
    descendants and every join key is unique. Bails out cleanly if any reached
    target model has no native schema, uses MTI, or defines a non-ForeignKey
    non-nullable ForeignObject relation.
    """
    eff_max_depth = sql.Query.max_depth if max_depth is None else max_depth
    new_joins: dict[str, JoinEdge] = {}
    selected_names: list[str] = []

    def _walk(
        cur_schema: ModelNativeSchema,
        prefix: str | None,
        cur_depth: int,
    ) -> str | None:
        if cur_depth > eff_max_depth:
            return None
        for f in cur_schema.model._meta.fields:
            if (
                f.remote_field
                and not isinstance(f, models.ForeignKey)
                and not getattr(f.remote_field, "parent_link", False)
                and not f.null
            ):
                return "has_joins_or_relations"
        for fk in cur_schema.forward_fks_by_name.values():
            if fk.nullable or fk.is_parent_link:
                continue
            target_schema = get_native_schema(fk.target_model)
            if target_schema is None or not can_join_mti_target(target_schema, fk.target_join_col):
                return "model_inheritance_or_proxy"
            join_key = f"{prefix}__{fk.fk_name}" if prefix is not None else fk.fk_name
            edge_parent_jk = resolve_mti_join_key(prefix, fk.parent_join_key)
            new_joins[join_key] = JoinEdge(
                join_key=join_key,
                parent_join_key=edge_parent_jk,
                left_col=fk.fk_col,
                target_schema=target_schema,
                right_col=fk.target_join_col,
                nullable=False,
                is_multi_valued=False,
                cache_name=fk.fk_name,
                reverse_cache_name=fk.reverse_cache_name,
            )
            if target_schema.is_mti:
                for p_edge in build_mti_target_parent_edges(
                    target_schema, join_key, path_is_left=False
                ):
                    new_joins[p_edge.join_key] = p_edge
            selected_names.append(join_key)
            err = _walk(target_schema, join_key, cur_depth + 1)
            if err is not None:
                return err
        return None

    err = _walk(schema, None, 1)
    if err is not None:
        return None, [], err
    return new_joins, selected_names, None
