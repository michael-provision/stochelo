from __future__ import annotations

from typing import Any

from django.db import models
from django.db.models import sql
from django.db.models.query import ModelIterable, QuerySet
from django.db.models.sql.datastructures import BaseTable
from django.db.models.sql.where import AND, WhereNode

from stochelo._native import NativeQueryPlan
from stochelo.coverage_ext import make_initial_plan
from stochelo.schema import JoinEdge, ModelNativeSchema, get_native_schema

_OBJ_NEW = object.__new__
_DEFAULT_SUBQ_ALIASES = frozenset({"T"})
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
        if q.alias_refcount != {table: 1} or q.table_map != {table: [table]}:
            return False

    if q.is_empty():
        return False

    return True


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
    target._query = None
    target._native_ops = ()
    target._native_schema = schema
    target._native_select_keys = schema.attnames
    target._native_select_refs = schema.select_refs
    target._native_select_items = schema.default_select_items
    target.__dict__.pop("_native_fallback_reason", None)


def try_build_recovered_clone(qs: QuerySet, *, joins_mask: int) -> QuerySet | None:
    """Fast-path native clone builder for exact `QuerySet` instances carrying a
    clean unmodified `sql.Query`. Never mutates `qs`.
    """
    schema = can_recover_clean_queryset(qs)
    if schema is None:
        return None
    clone = _OBJ_NEW(qs.__class__)
    clone.model = qs.model
    clone._db = qs._db
    clone._hints = qs._hints.copy() if qs._hints else {}
    clone._result_cache = None
    clone._sticky_filter = False
    clone._for_write = qs._for_write
    clone._prefetch_related_lookups = ()
    clone._prefetch_done = False
    clone._known_related_objects = qs._known_related_objects
    clone._iterable_class = ModelIterable
    clone._fields = None
    clone._defer_next_filter = False
    clone._deferred_filter = None
    _attach_recovered_plan(clone, schema, joins_mask)
    return clone


def try_recover_native_plan_on_clone(
    qs: QuerySet,
    clone: QuerySet,
    *,
    joins_mask: int,
) -> bool:
    """Attach a fresh `NativeQueryPlan` to `clone` when `qs` carries a clean
    unmodified `sql.Query`. Never mutates `qs`.
    """
    schema = can_recover_clean_queryset(qs)
    if schema is None:
        return False
    _attach_recovered_plan(clone, schema, joins_mask)
    return True


def collect_unrestricted_select_related(
    schema: ModelNativeSchema,
    *,
    max_depth: int | None = None,
) -> tuple[dict[str, JoinEdge] | None, list[str], str | None]:
    """Recursively collect non-nullable forward FK/O2O joins for no-arg
    `select_related()`, matching Django 6.0.11 `SQLCompiler.get_related_selections`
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
            if target_schema is None or target_schema.is_mti:
                return "model_inheritance_or_proxy"
            join_key = f"{prefix}__{fk.fk_name}" if prefix is not None else fk.fk_name
            edge_parent_jk = fk.parent_join_key if prefix is None else prefix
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
            selected_names.append(join_key)
            err = _walk(target_schema, join_key, cur_depth + 1)
            if err is not None:
                return err
        return None

    err = _walk(schema, None, 1)
    if err is not None:
        return None, [], err
    return new_joins, selected_names, None
