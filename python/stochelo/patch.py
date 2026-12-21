from contextlib import contextmanager
import copy
from itertools import chain
from typing import Any, Iterator
from weakref import WeakSet

from django.db import connections, transaction
from django.db.models import Q, sql
from django.db.models.base import ModelState
from django.db.models.expressions import BaseExpression, Combinable, Exists, Subquery
from django.db.models.query import (
    FlatValuesListIterable,
    MAX_GET_RESULTS,
    ModelIterable,
    PROHIBITED_FILTER_KWARGS,
    Prefetch,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)

from stochelo._native import (
    NativeQueryPlan,
    compile_insert,
    compile_pg_unnest_insert,
    extract_bulk_insert_columnar,
    extract_bulk_insert_params,
    finalize_bulk_insert_objs,
    hydrate_models,
    hydrate_models_with_relations,
    hydrate_single_model,
    hydrate_values,
    hydrate_values_list,
)
from stochelo.bridge import (
    SUPPORTED_AGG_TYPES,
    AggMeta,
    AnnotationMeta,
    apply_row_coercions,
    apply_row_converters,
    build_native_agg,
    build_native_filter,
    build_native_order_by,
    build_native_scalar_expr,
    build_native_select_fields,
    coerce_output_value,
    prepare_create_payload,
    prepare_update_assignments,
    resolve_join_path,
)
from stochelo.combinators import (
    COMBINATOR_ATTRS,
    apply_combinator_getitem,
    apply_combinator_none,
    apply_combinator_order_by,
    apply_combinator_reverse,
    apply_combinator_values,
    apply_combinator_values_list,
    check_not_supported_on_combinator,
    clear_combinator_attrs,
    clone_combinator_queryset,
    combine_querysets,
    execute_combinator_count,
    execute_combinator_exists,
    execute_combinator_fetch,
    execute_combinator_first,
    execute_combinator_get,
    execute_combinator_last,
    materialize_combinator_query,
)
from stochelo.prefetch import run_native_prefetch_related
from stochelo.schema import (
    JoinEdge,
    ModelNativeSchema,
    can_hydrate_model_natively,
    can_native_bulk_create,
    can_native_create,
    can_native_delete,
    get_native_schema,
    resolve_colref_converters,
)
from stochelo.telemetry import (
    record_fallback_execution,
    record_native_execution,
)

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})

_ORIG_METHODS: dict[str, Any] = {}
_ORIG_SUBQUERY_METHODS: dict[str, Any] = {}
_LAZY_SUBQUERIES: WeakSet[Subquery] = WeakSet()
_INSTALLED = False


def _is_safe_native_alias(alias: Any) -> bool:
    return isinstance(alias, str) and bool(alias) and alias.isascii() and alias.isidentifier()


def _to_rust_select_items(
    items: tuple[tuple[str, Any], ...],
) -> list[tuple[str, Any]]:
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


def _init_native_qs_shell(
    qs_cls: type[QuerySet],
    schema: ModelNativeSchema,
    plan: NativeQueryPlan,
    ops: tuple[Any, ...],
    db_alias: str | None,
    *,
    hints: dict[str, Any] | None = None,
    order_explicit: bool = False,
) -> QuerySet:
    qs = qs_cls.__new__(qs_cls)
    qs.model = schema.model
    qs._db = db_alias
    qs._hints = hints or {}
    qs._query = None
    qs._result_cache = None
    qs._sticky_filter = False
    qs._for_write = False
    qs._prefetch_related_lookups = ()
    qs._prefetch_done = False
    qs._known_related_objects = {}
    qs._iterable_class = ModelIterable
    qs._fields = None
    qs._defer_next_filter = False
    qs._deferred_filter = None
    qs._native_plan = plan
    qs._native_ops = ops
    qs._native_schema = schema
    qs._native_select_keys = schema.attnames
    qs._native_select_refs = tuple((None, col) for col in schema.columns)
    qs._native_select_items = tuple(("col", (None, col)) for col in schema.columns)
    qs._native_joins = {}
    qs._native_multi_valued_joins = frozenset()
    qs._native_select_related = ()
    qs._native_annotations = {}
    qs._native_has_agg_annotations = False
    qs._native_has_expr_order = False
    qs._native_has_outer_ref = False
    qs._native_order_explicit = order_explicit
    qs._native_fallback_reason = None
    clear_combinator_attrs(qs)
    return qs


def _materialize_django_query(qs: QuerySet, reason: str) -> sql.Query:
    if qs._query is not None:
        qs._native_plan = None
        if getattr(qs, "_native_fallback_reason", None) is None:
            qs._native_fallback_reason = reason
        return qs._query

    if getattr(qs, "_native_combinator_plan", None) is not None:
        return materialize_combinator_query(qs, reason)

    django_query = sql.Query(qs.model)
    qs._query = django_query
    ops = getattr(qs, "_native_ops", ())
    qs._native_plan = None
    qs._native_ops = ()
    qs._native_fallback_reason = reason
    saw_values = False

    for op_kind, payload in ops:
        if op_kind == "filter":
            negate, args, kwargs = payload
            if negate:
                django_query.add_q(~Q(*args, **kwargs))
            else:
                django_query.add_q(Q(*args, **kwargs))
        elif op_kind == "order_by":
            django_query.clear_ordering(force=True, clear_default=True)
            if payload:
                django_query.add_ordering(*payload)
        elif op_kind == "reverse":
            django_query.standard_ordering = not django_query.standard_ordering
        elif op_kind == "distinct":
            django_query.add_distinct_fields(*payload)
        elif op_kind == "slice":
            start, stop = payload
            django_query.set_limits(start, stop)
        elif op_kind == "empty":
            django_query.set_empty()
        elif op_kind == "values":
            saw_values = True
            fields = payload
            django_query.set_values(fields)
        elif op_kind == "select_related":
            fields = payload
            if fields == (None,):
                django_query.select_related = False
            elif fields:
                django_query.add_select_related(fields)
            else:
                django_query.select_related = True
        elif op_kind == "annotate":
            ann_args, ann_kwargs = payload
            annotations: dict[str, Any] = {}
            for arg in ann_args:
                annotations[arg.default_alias] = arg
            annotations.update(ann_kwargs)
            has_agg = False
            for alias, annotation in annotations.items():
                django_query.add_annotation(annotation, alias, select=True)
                if getattr(annotation, "contains_aggregate", False):
                    has_agg = True
            if has_agg:
                if saw_values:
                    django_query.set_group_by()
                else:
                    django_query.group_by = True

    if qs._result_cache is not None:
        django_query.get_initial_alias()

    return django_query


def _attach_joins_to_plan(
    plan: NativeQueryPlan,
    existing_joins: dict[str, JoinEdge],
    new_joins: dict[str, JoinEdge],
    existing_mv: frozenset[str] = frozenset(),
) -> tuple[NativeQueryPlan, dict[str, JoinEdge], frozenset[str]]:
    if not new_joins:
        return plan, existing_joins, existing_mv
    merged = dict(existing_joins)
    mv_set = set(existing_mv)
    next_plan = plan
    for join_key, edge in new_joins.items():
        if edge.is_multi_valued:
            mv_set.add(join_key)
        if join_key not in merged:
            merged[join_key] = edge
            next_plan = next_plan.with_join(
                edge.join_key,
                edge.left_col,
                edge.target_schema.table,
                edge.right_col,
                edge.nullable,
                [(s.column, s.nullable) for s in edge.target_schema.concrete_fields],
                edge.parent_join_key,
            )
    return next_plan, merged, frozenset(mv_set)


def _clone_native_queryset(qs: QuerySet, next_plan: NativeQueryPlan, next_ops: tuple[Any, ...]) -> QuerySet:
    clone = qs.__class__.__new__(qs.__class__)
    clone.model = qs.model
    clone._db = qs._db
    clone._hints = qs._hints
    clone._query = None
    clone._result_cache = None
    clone._sticky_filter = qs._sticky_filter
    clone._for_write = qs._for_write
    clone._prefetch_related_lookups = qs._prefetch_related_lookups[:]
    clone._prefetch_done = False
    clone._known_related_objects = qs._known_related_objects
    clone._iterable_class = qs._iterable_class
    clone._fields = qs._fields
    clone._defer_next_filter = False
    clone._deferred_filter = None
    clone._native_plan = next_plan
    clone._native_ops = next_ops
    clone._native_schema = qs._native_schema
    clone._native_select_keys = qs._native_select_keys
    clone._native_select_refs = qs._native_select_refs
    clone._native_select_items = qs._native_select_items
    clone._native_joins = dict(qs._native_joins)
    clone._native_multi_valued_joins = qs._native_multi_valued_joins
    clone._native_select_related = qs._native_select_related
    clone._native_annotations = dict(qs._native_annotations)
    clone._native_has_agg_annotations = qs._native_has_agg_annotations
    clone._native_has_expr_order = qs._native_has_expr_order
    clone._native_has_outer_ref = getattr(qs, "_native_has_outer_ref", False)
    clone._native_order_explicit = qs._native_order_explicit
    clone._native_fallback_reason = None
    clear_combinator_attrs(clone)
    return clone


def _can_execute_plan(qs: QuerySet) -> tuple[bool, str | None, Any]:
    plan = getattr(qs, "_native_plan", None)
    if plan is None:
        return False, getattr(qs, "_native_fallback_reason", None) or "direct_query_access", None

    if getattr(qs, "_native_has_outer_ref", False):
        return False, "has_outer_ref", None

    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if schema is None:
        return False, "model_inheritance_or_proxy", None

    if (
        schema.has_unsupported_default_ordering
        and not getattr(qs, "_native_order_explicit", False)
        and not plan.has_group_by()
    ):
        return False, "has_annotations_or_expressions", None

    conn = connections[qs.db]
    if conn.vendor not in SUPPORTED_VENDORS:
        return False, "unsupported_vendor", None

    return True, None, conn


def _patched_init(self: QuerySet, model=None, query=None, using=None, hints=None) -> None:
    if query is None and model is not None:
        schema = get_native_schema(model)
        if schema is not None:
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._query = None
            self._result_cache = None
            self._sticky_filter = False
            self._for_write = False
            self._prefetch_related_lookups = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._defer_next_filter = False
            self._deferred_filter = None
            self._native_plan = NativeQueryPlan(schema.native_schema)
            self._native_ops = ()
            self._native_schema = schema
            self._native_select_keys = schema.attnames
            self._native_select_refs = tuple((None, col) for col in schema.columns)
            self._native_select_items = tuple(("col", (None, col)) for col in schema.columns)
            self._native_joins = {}
            self._native_multi_valued_joins = frozenset()
            self._native_select_related = ()
            self._native_annotations = {}
            self._native_has_agg_annotations = False
            self._native_has_expr_order = False
            self._native_has_outer_ref = False
            self._native_order_explicit = False
            self._native_fallback_reason = None
            clear_combinator_attrs(self)
            return

    _ORIG_METHODS["__init__"](self, model=model, query=query, using=using, hints=hints)
    self._native_plan = None
    self._native_ops = ()
    self._native_schema = None
    self._native_select_keys = None
    self._native_select_refs = None
    self._native_select_items = ()
    self._native_joins = {}
    self._native_multi_valued_joins = frozenset()
    self._native_select_related = ()
    self._native_annotations = {}
    self._native_has_agg_annotations = False
    self._native_has_expr_order = False
    self._native_has_outer_ref = False
    self._native_order_explicit = False
    clear_combinator_attrs(self)
    self._native_fallback_reason = (
        "model_inheritance_or_proxy" if query is None and model is not None else "direct_query_access"
    )


def _patched_query_get(self: QuerySet) -> sql.Query:
    if self._query is None:
        _materialize_django_query(self, "direct_query_access")
    return _ORIG_METHODS["query"].fget(self)


def _patched_query_set(self: QuerySet, value: sql.Query) -> None:
    self._native_plan = None
    self._native_ops = ()
    clear_combinator_attrs(self)
    self._native_fallback_reason = "direct_query_access"
    _ORIG_METHODS["query"].fset(self, value)


def _patched_clone(self: QuerySet) -> QuerySet:
    comb_plan = getattr(self, "_native_combinator_plan", None)
    if comb_plan is not None:
        return clone_combinator_queryset(self, comb_plan.clone_plan(), self._native_combinator_ops)
    plan = getattr(self, "_native_plan", None)
    if plan is not None and not self._deferred_filter:
        return _clone_native_queryset(self, plan.clone_plan(), self._native_ops)
    clone = _ORIG_METHODS["_clone"](self)
    clone._native_plan = None
    clone._native_ops = ()
    clone._native_schema = None
    clone._native_select_keys = None
    clone._native_select_refs = None
    clone._native_select_items = ()
    clone._native_joins = {}
    clone._native_multi_valued_joins = frozenset()
    clone._native_select_related = ()
    clone._native_annotations = {}
    clone._native_has_agg_annotations = False
    clone._native_has_expr_order = False
    clone._native_has_outer_ref = False
    clone._native_order_explicit = False
    clear_combinator_attrs(clone)
    clone._native_fallback_reason = getattr(self, "_native_fallback_reason", "direct_query_access")
    return clone


def _patched_ordered_get(self: QuerySet) -> bool:
    comb_plan = getattr(self, "_native_combinator_plan", None)
    if comb_plan is not None:
        return comb_plan.is_ordered()
    plan = getattr(self, "_native_plan", None)
    schema = getattr(self, "_native_schema", None)
    if plan is not None and schema is not None:
        if getattr(self, "_native_order_explicit", False) or plan.has_group_by():
            return plan.is_ordered()
        if not schema.has_unsupported_default_ordering:
            return plan.is_ordered()
    return _ORIG_METHODS["ordered"].fget(self)


def _patched_filter(self: QuerySet, *args, **kwargs) -> QuerySet:
    check_not_supported_on_combinator(self, "filter")
    plan = getattr(self, "_native_plan", None)
    if (
        plan is not None
        and not self._defer_next_filter
        and not self._deferred_filter
        and not self._sticky_filter
    ):
        return _apply_native_filter(self, False, args, kwargs)
    return _ORIG_METHODS["filter"](self, *args, **kwargs)


def _patched_exclude(self: QuerySet, *args, **kwargs) -> QuerySet:
    check_not_supported_on_combinator(self, "exclude")
    plan = getattr(self, "_native_plan", None)
    if (
        plan is not None
        and not self._defer_next_filter
        and not self._deferred_filter
        and not self._sticky_filter
    ):
        return _apply_native_filter(self, True, args, kwargs)
    return _ORIG_METHODS["exclude"](self, *args, **kwargs)


def _apply_native_filter(
    qs: QuerySet,
    negate: bool,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> QuerySet:
    plan: NativeQueryPlan = qs._native_plan
    if (args or kwargs) and plan.is_sliced():
        raise TypeError("Cannot filter a query once a slice has been taken.")

    if invalid_kwargs := PROHIBITED_FILTER_KWARGS.intersection(kwargs):
        invalid_kwargs_str = ", ".join(f"'{k}'" for k in sorted(invalid_kwargs))
        raise TypeError(f"The following kwargs are invalid: {invalid_kwargs_str}")

    schema: ModelNativeSchema = qs._native_schema
    annotations: dict[str, AnnotationMeta] = getattr(qs, "_native_annotations", {})
    existing_mv: frozenset[str] = getattr(qs, "_native_multi_valued_joins", frozenset())
    where_filter, having_filter, required_joins, reason, is_empty = build_native_filter(
        schema,
        args,
        kwargs,
        annotations=annotations,
        under_negation=negate,
        existing_multi_valued_joins=existing_mv,
    )
    if reason is not None:
        if reason == "has_outer_ref":
            next_ops = qs._native_ops + (("filter", (negate, args, kwargs)),)
            clone = _clone_native_queryset(qs, plan.clone_plan(), next_ops)
            clone._native_has_outer_ref = True
            return clone
        clone = qs._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["exclude" if negate else "filter"](clone, *args, **kwargs)

    if is_empty or (where_filter is None and having_filter is None):
        return _clone_native_queryset(qs, plan.clone_plan(), qs._native_ops)

    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, qs._native_joins, required_joins, existing_mv
    )
    next_plan = plan_with_joins
    if where_filter is not None:
        next_plan = next_plan.with_filter(where_filter, negate)
    if having_filter is not None:
        next_plan = next_plan.with_having(having_filter, negate)
    next_ops = qs._native_ops + (("filter", (negate, args, kwargs)),)
    clone = _clone_native_queryset(qs, next_plan, next_ops)
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    return clone


def _patched_filter_or_exclude_inplace(
    self: QuerySet, negate: bool, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    if self._query is None:
        _materialize_django_query(self, "direct_query_access")
    _ORIG_METHODS["_filter_or_exclude_inplace"](self, negate, args, kwargs)


def _patched_annotate(self: QuerySet, *args, **kwargs) -> QuerySet:
    check_not_supported_on_combinator(self, "annotate")
    plan: NativeQueryPlan | None = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        return _ORIG_METHODS["annotate"](self, *args, **kwargs)

    if not args and not kwargs:
        return _clone_native_queryset(self, plan.clone_plan(), self._native_ops)

    if plan.is_sliced():
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["annotate"](clone, *args, **kwargs)

    for val in (*args, *kwargs.values()):
        if not isinstance(val, (BaseExpression, Combinable)):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["annotate"](clone, *args, **kwargs)

    incoming: dict[str, Any] = {}
    for arg in args:
        try:
            alias = arg.default_alias
        except (AttributeError, TypeError):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
        if alias in kwargs or alias in incoming:
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
        incoming[alias] = arg
    incoming.update(kwargs)

    if self._fields is None:
        conflict_names = set(
            chain.from_iterable(
                ((f.name, f.attname) if hasattr(f, "attname") else (f.name,))
                for f in self.model._meta.get_fields()
            )
        )
    else:
        conflict_names = set(self._fields)

    for alias in incoming:
        if alias in conflict_names or not _is_safe_native_alias(alias):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["annotate"](clone, *args, **kwargs)

    merged_annotations: dict[str, AnnotationMeta] = dict(self._native_annotations)
    required_joins: dict[str, JoinEdge] = {}
    added_has_agg = False

    for alias, expr in incoming.items():
        is_agg = type(expr) in SUPPORTED_AGG_TYPES
        if is_agg:
            agg_meta, reason = build_native_agg(
                schema, alias, expr, merged_annotations, required_joins, allow_multi_valued=True
            )
            if reason is not None or agg_meta is None:
                if reason == "has_outer_ref":
                    next_ops = self._native_ops + (("annotate", (args, kwargs)),)
                    clone = _clone_native_queryset(self, plan.clone_plan(), next_ops)
                    clone._native_has_outer_ref = True
                    return clone
                clone = self._chain()
                _materialize_django_query(clone, reason or "has_annotations_or_expressions")
                return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
            merged_annotations[alias] = AnnotationMeta(alias=alias, is_agg=True, agg=agg_meta)
            added_has_agg = True
        else:
            scalar_meta, reason = build_native_scalar_expr(
                schema, expr, merged_annotations, required_joins, allow_multi_valued=False
            )
            if reason is not None or scalar_meta is None or scalar_meta.value_kind == "null":
                if reason == "has_outer_ref":
                    next_ops = self._native_ops + (("annotate", (args, kwargs)),)
                    clone = _clone_native_queryset(self, plan.clone_plan(), next_ops)
                    clone._native_has_outer_ref = True
                    return clone
                clone = self._chain()
                _materialize_django_query(clone, reason or "has_annotations_or_expressions")
                return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
            merged_annotations[alias] = AnnotationMeta(
                alias=alias, is_agg=False, scalar=scalar_meta
            )

    next_has_agg = self._native_has_agg_annotations or added_has_agg
    existing_mv: frozenset[str] = getattr(self, "_native_multi_valued_joins", frozenset())
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, required_joins, existing_mv
    )
    next_plan = plan_with_joins

    new_select_keys = self._native_select_keys
    new_select_items = self._native_select_items

    if self._fields is not None:
        keys_list = list(self._native_select_keys)
        items_list = list(self._native_select_items)
        for alias in incoming:
            ann = merged_annotations[alias]
            new_item = (
                ("agg", ann.agg) if (ann.is_agg and ann.agg is not None) else ("expr", (alias, ann.scalar))
            )
            if alias in keys_list:
                idx = keys_list.index(alias)
                items_list[idx] = new_item
            else:
                keys_list.append(alias)
                items_list.append(new_item)

        if next_has_agg:
            group_cols: list[tuple[str | None, str]] = []
            for kind, payload in items_list:
                if kind == "col":
                    group_cols.append(payload)
                elif kind == "expr":
                    clone = self._chain()
                    _materialize_django_query(clone, "has_annotations_or_expressions")
                    return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
            if not group_cols:
                clone = self._chain()
                _materialize_django_query(clone, "has_annotations_or_expressions")
                return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
            next_plan = next_plan.with_group_by(group_cols)

        new_select_keys = tuple(keys_list)
        new_select_items = tuple(items_list)
        next_plan = next_plan.with_select_items(_to_rust_select_items(new_select_items))
    elif next_has_agg:
        # Model-level aggregate annotation (e.g. Author.objects.annotate(n=Count("books")))
        if any(not ann.is_agg for ann in merged_annotations.values()):
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["annotate"](clone, *args, **kwargs)
        base_group_cols = [(None, col) for col in schema.columns]
        model_items: list[tuple[str, Any]] = [("col", (None, col)) for col in schema.columns]
        for alias, ann in merged_annotations.items():
            model_items.append(("agg", ann.agg))
        next_plan = next_plan.with_group_by(base_group_cols).with_select_items(
            _to_rust_select_items(tuple(model_items))
        )

    next_ops = self._native_ops + (("annotate", (args, kwargs)),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    clone._native_annotations = merged_annotations
    clone._native_has_agg_annotations = next_has_agg
    clone._native_select_keys = new_select_keys
    clone._native_select_items = new_select_items
    return clone


def _patched_aggregate(self: QuerySet, *args, **kwargs) -> dict[str, Any]:
    ok, reason, conn = _can_execute_plan(self)
    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["aggregate"](self, *args, **kwargs)

    plan: NativeQueryPlan = self._native_plan
    schema: ModelNativeSchema = self._native_schema

    if (
        plan.is_sliced()
        or plan.is_distinct()
        or plan.has_group_by()
        or getattr(self, "_native_has_agg_annotations", False)
    ):
        record_fallback_execution("has_annotations_or_expressions")
        return _ORIG_METHODS["aggregate"](self, *args, **kwargs)

    if not args and not kwargs:
        record_native_execution(empty_short_circuit=True)
        return {}

    for val in (*args, *kwargs.values()):
        if not isinstance(val, (BaseExpression, Combinable)):
            record_fallback_execution("has_annotations_or_expressions")
            return _ORIG_METHODS["aggregate"](self, *args, **kwargs)

    agg_kwargs: dict[str, Any] = dict(kwargs)
    for arg in args:
        try:
            alias = arg.default_alias
        except (AttributeError, TypeError):
            record_fallback_execution("has_annotations_or_expressions")
            return _ORIG_METHODS["aggregate"](self, *args, **kwargs)
        agg_kwargs[alias] = arg

    annotations: dict[str, AnnotationMeta] = getattr(self, "_native_annotations", {})
    required_joins: dict[str, JoinEdge] = {}
    agg_metas: list[AggMeta] = []
    for alias, expr in agg_kwargs.items():
        if not _is_safe_native_alias(alias):
            record_fallback_execution("has_annotations_or_expressions")
            return _ORIG_METHODS["aggregate"](self, *args, **kwargs)
        agg_meta, agg_reason = build_native_agg(
            schema, alias, expr, annotations, required_joins, allow_multi_valued=True
        )
        if agg_reason is not None or agg_meta is None:
            record_fallback_execution(agg_reason or "has_annotations_or_expressions")
            return _ORIG_METHODS["aggregate"](self, *args, **kwargs)
        agg_metas.append(agg_meta)

    exec_plan, _, _ = _attach_joins_to_plan(plan, self._native_joins, required_joins)
    is_empty, sql_str, params = exec_plan.compile_aggregate(
        conn.vendor, [m.native_agg for m in agg_metas]
    )
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return {m.alias: m.empty_default for m in agg_metas}

    with conn.cursor() as cursor:
        cursor.execute(sql_str, params)
        row = cursor.fetchone()

    is_sqlite = conn.vendor == "sqlite"
    result: dict[str, Any] = {}
    if row is None:
        for m in agg_metas:
            result[m.alias] = m.empty_default
    else:
        for idx, m in enumerate(agg_metas):
            result[m.alias] = coerce_output_value(row[idx], m.coerce_kind, is_sqlite)

    record_native_execution(empty_short_circuit=False)
    return result


def _patched_order_by(self: QuerySet, *field_names) -> QuerySet:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_order_by(
            self, field_names, _ORIG_METHODS["order_by"], _materialize_django_query
        )
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["order_by"](self, *field_names)

    if plan.is_sliced():
        raise TypeError("Cannot reorder a query once a slice has been taken.")

    annotations: dict[str, AnnotationMeta] = getattr(self, "_native_annotations", {})
    if self._fields is None:
        selected_agg_aliases = frozenset(
            alias for alias, ann in annotations.items() if ann.is_agg
        )
    else:
        selected_agg_aliases = frozenset(
            payload.alias
            for kind, payload in getattr(self, "_native_select_items", ())
            if kind == "agg"
        )
    order_items, required_joins, reason, has_non_col = build_native_order_by(
        self._native_schema, field_names, annotations, selected_agg_aliases
    )
    if reason is not None or order_items is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_annotations_or_expressions")
        return _ORIG_METHODS["order_by"](clone, *field_names)

    existing_mv: frozenset[str] = getattr(self, "_native_multi_valued_joins", frozenset())
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, required_joins, existing_mv
    )
    if has_non_col:
        next_plan = plan_with_joins.with_order_by_items(order_items)
    else:
        col_terms = [(ref[0], ref[1], desc) for _, ref, desc in order_items]
        next_plan = plan_with_joins.with_order_by(col_terms)
    next_ops = self._native_ops + (("order_by", field_names),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    clone._native_order_explicit = True
    clone._native_has_expr_order = has_non_col
    return clone


def _patched_select_related(self: QuerySet, *fields) -> QuerySet:
    check_not_supported_on_combinator(self, "select_related")
    if self._fields is not None:
        raise TypeError("Cannot call select_related() after .values() or .values_list()")

    plan = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        return _ORIG_METHODS["select_related"](self, *fields)

    if fields == (None,):
        next_ops = self._native_ops + (("select_related", (None,)),)
        clone = _clone_native_queryset(self, plan.clone_plan(), next_ops)
        clone._native_select_related = ()
        return clone

    if not fields:
        non_null_fks = [fk for fk in schema.forward_fks_by_name.values() if not fk.nullable]
        new_joins: dict[str, JoinEdge] = {}
        selected_names: list[str] = []
        for fk in non_null_fks:
            target_schema = get_native_schema(fk.target_model)
            if target_schema is None:
                clone = self._chain()
                _materialize_django_query(clone, "model_inheritance_or_proxy")
                return _ORIG_METHODS["select_related"](clone, *fields)
            if any(not sub_fk.nullable for sub_fk in target_schema.forward_fks_by_name.values()):
                clone = self._chain()
                _materialize_django_query(clone, "has_joins_or_relations")
                return _ORIG_METHODS["select_related"](clone, *fields)
            new_joins[fk.fk_name] = JoinEdge(
                join_key=fk.fk_name,
                parent_join_key=None,
                left_col=fk.fk_col,
                target_schema=target_schema,
                right_col=fk.target_join_col,
                nullable=fk.nullable,
                is_multi_valued=False,
                cache_name=fk.fk_name,
                reverse_cache_name=fk.reverse_cache_name,
            )
            selected_names.append(fk.fk_name)
        existing_mv: frozenset[str] = getattr(self, "_native_multi_valued_joins", frozenset())
        plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
            plan, self._native_joins, new_joins, existing_mv
        )
        next_ops = self._native_ops + (("select_related", ()),)
        clone = _clone_native_queryset(self, plan_with_joins, next_ops)
        clone._native_joins = merged_joins
        clone._native_multi_valued_joins = merged_mv
        merged_sr = list(self._native_select_related)
        for name in selected_names:
            if name not in merged_sr:
                merged_sr.append(name)
        clone._native_select_related = tuple(merged_sr)
        return clone

    new_joins = {}
    added_names: list[str] = []
    for f in fields:
        if not isinstance(f, str) or not f:
            clone = self._chain()
            _materialize_django_query(clone, "has_joins_or_relations")
            return _ORIG_METHODS["select_related"](clone, *fields)
        parts = f.split("__")
        edges, _, _, _, reason = resolve_join_path(
            schema, parts, allow_multi_valued=False, for_select_related=True
        )
        if reason is not None or not edges:
            clone = self._chain()
            _materialize_django_query(clone, reason or "has_joins_or_relations")
            return _ORIG_METHODS["select_related"](clone, *fields)
        for edge in edges:
            if edge.join_key not in new_joins:
                new_joins[edge.join_key] = edge
            if edge.join_key not in added_names:
                added_names.append(edge.join_key)

    existing_mv = getattr(self, "_native_multi_valued_joins", frozenset())
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, new_joins, existing_mv
    )
    next_ops = self._native_ops + (("select_related", fields),)
    clone = _clone_native_queryset(self, plan_with_joins, next_ops)
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    merged_sr = list(self._native_select_related)
    for name in added_names:
        if name not in merged_sr:
            merged_sr.append(name)
    clone._native_select_related = tuple(merged_sr)
    return clone


def _patched_reverse(self: QuerySet) -> QuerySet:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_reverse(self)
    plan = getattr(self, "_native_plan", None)
    schema = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        return _ORIG_METHODS["reverse"](self)

    if plan.is_sliced():
        raise TypeError("Cannot reverse a query once a slice has been taken.")

    if plan.has_group_by() and not self._native_order_explicit:
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["reverse"](clone)

    if schema.has_unsupported_default_ordering and not self._native_order_explicit:
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["reverse"](clone)

    next_plan = plan.with_reversed()
    next_ops = self._native_ops + (("reverse", None),)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_distinct(self: QuerySet, *field_names) -> QuerySet:
    check_not_supported_on_combinator(self, "distinct")
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["distinct"](self, *field_names)

    if plan.is_sliced():
        raise TypeError("Cannot create distinct fields once a slice has been taken.")

    if field_names:
        clone = self._chain()
        _materialize_django_query(clone, "distinct_on_fields")
        return _ORIG_METHODS["distinct"](clone, *field_names)

    next_plan = plan.with_distinct()
    next_ops = self._native_ops + (("distinct", ()),)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_none(self: QuerySet) -> QuerySet:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_none(self)
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["none"](self)
    next_plan = plan.with_empty()
    next_ops = self._native_ops + (("empty", None),)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_values(self: QuerySet, *fields, **expressions) -> QuerySet:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_values(
            self, fields, expressions, _ORIG_METHODS["values"], _materialize_django_query
        )
    plan = getattr(self, "_native_plan", None)
    if plan is None or expressions or getattr(self, "_native_has_agg_annotations", False):
        if plan is not None:
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values"](clone, *fields, **expressions)
        return _ORIG_METHODS["values"](self, *fields, **expressions)

    annotations: dict[str, AnnotationMeta] = getattr(self, "_native_annotations", {})
    keys, select_items, required_joins, reason = build_native_select_fields(
        self._native_schema, fields, annotations
    )
    if reason is not None or keys is None or select_items is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    existing_mv: frozenset[str] = getattr(self, "_native_multi_valued_joins", frozenset())
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, required_joins, existing_mv
    )
    all_cols = all(kind == "col" for kind, _ in select_items)
    if all_cols:
        col_refs = tuple(payload for _, payload in select_items)
        next_plan = plan_with_joins.with_select_columns(list(col_refs))
    else:
        col_refs = tuple(payload for kind, payload in select_items if kind == "col")
        next_plan = plan_with_joins.with_select_items(_to_rust_select_items(select_items))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = ValuesIterable
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_select_items = select_items
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    clone._native_select_related = ()
    return clone


def _patched_values_list(
    self: QuerySet,
    *fields,
    flat: bool = False,
    named: bool = False,
) -> QuerySet:
    if flat and named:
        raise TypeError("'flat' and 'named' can't be used together.")
    if flat and len(fields) > 1:
        raise TypeError("'flat' is not valid when values_list is called with more than one field.")

    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_values_list(
            self, fields, flat, named, _ORIG_METHODS["values_list"], _materialize_django_query
        )

    plan = getattr(self, "_native_plan", None)
    if plan is None or named or getattr(self, "_native_has_agg_annotations", False):
        if plan is not None:
            clone = self._chain()
            _materialize_django_query(
                clone, "has_unsupported_lookup" if named else "has_annotations_or_expressions"
            )
            return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)
        return _ORIG_METHODS["values_list"](self, *fields, flat=flat, named=named)

    annotations: dict[str, AnnotationMeta] = getattr(self, "_native_annotations", {})
    if flat and not fields:
        schema = self._native_schema
        keys = (schema.concrete_fields[0].attname,)
        select_items: tuple[tuple[str, Any], ...] = (
            ("col", (None, schema.concrete_fields[0].column)),
        )
        required_joins: dict[str, JoinEdge] = {}
        reason = None
    else:
        keys, select_items, required_joins, reason = build_native_select_fields(
            self._native_schema, fields, annotations
        )

    if reason is not None or keys is None or select_items is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    existing_mv: frozenset[str] = getattr(self, "_native_multi_valued_joins", frozenset())
    plan_with_joins, merged_joins, merged_mv = _attach_joins_to_plan(
        plan, self._native_joins, required_joins, existing_mv
    )
    all_cols = all(kind == "col" for kind, _ in select_items)
    if all_cols:
        col_refs = tuple(payload for _, payload in select_items)
        next_plan = plan_with_joins.with_select_columns(list(col_refs))
    else:
        col_refs = tuple(payload for kind, payload in select_items if kind == "col")
        next_plan = plan_with_joins.with_select_items(_to_rust_select_items(select_items))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_select_items = select_items
    clone._native_joins = merged_joins
    clone._native_multi_valued_joins = merged_mv
    clone._native_select_related = ()
    return clone


def _patched_getitem(self: QuerySet, k: int | slice) -> Any:
    if not isinstance(k, (int, slice)):
        raise TypeError(f"QuerySet indices must be integers or slices, not {type(k).__name__}.")
    if (isinstance(k, int) and k < 0) or (
        isinstance(k, slice)
        and ((k.start is not None and k.start < 0) or (k.stop is not None and k.stop < 0))
    ):
        raise ValueError("Negative indexing is not supported.")

    if self._result_cache is not None:
        return self._result_cache[k]

    if getattr(self, "_native_combinator_plan", None) is not None:
        return apply_combinator_getitem(self, k)

    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["__getitem__"](self, k)

    if isinstance(k, slice):
        start = int(k.start) if k.start is not None else None
        stop = int(k.stop) if k.stop is not None else None
        next_plan = plan.with_slice(start, stop)
        next_ops = self._native_ops + (("slice", (start, stop)),)
        qs = _clone_native_queryset(self, next_plan, next_ops)
        return list(qs)[:: k.step] if k.step else qs

    next_plan = plan.with_slice(k, k + 1)
    next_ops = self._native_ops + (("slice", (k, k + 1)),)
    qs = _clone_native_queryset(self, next_plan, next_ops)
    qs._fetch_all()
    return qs._result_cache[0]


def _resolve_items_converters(
    schema: ModelNativeSchema,
    items: tuple[tuple[str, Any], ...],
    joins_by_key: dict[str, JoinEdge],
    conn: Any,
) -> tuple[list[bool], list[tuple[int, Any, list[Any]]], list[tuple[int, str]]]:
    is_sqlite = conn.vendor == "sqlite"
    bool_mask: list[bool] = []
    converters: list[tuple[int, Any, list[Any]]] = []
    coercions: list[tuple[int, str]] = []

    for idx, (kind, payload) in enumerate(items):
        if kind == "col":
            join_key, col = payload
            target_schema = schema if join_key is None else joins_by_key[join_key].target_schema
            spec = target_schema.fields_by_column[col]
            if is_sqlite and spec.is_boolean and type(spec.field).__module__.startswith("django.db.models.fields"):
                bool_mask.append(True)
                continue
            bool_mask.append(False)
            col_expr = spec.field.get_col(target_schema.table)
            combined = spec.field.get_db_converters(conn) + conn.ops.get_db_converters(col_expr)
            if combined:
                converters.append((idx, col_expr, combined))
        elif kind == "expr":
            _, scalar_meta = payload
            if scalar_meta.coerce_kind == "bool" or (is_sqlite and scalar_meta.value_kind == "bool"):
                bool_mask.append(True)
            else:
                bool_mask.append(False)
                if scalar_meta.coerce_kind in ("int", "float", "str"):
                    coercions.append((idx, scalar_meta.coerce_kind))
                elif not is_sqlite and scalar_meta.value_kind == "float":
                    coercions.append((idx, "float"))
        elif kind == "agg":
            agg_meta: AggMeta = payload
            if is_sqlite and agg_meta.coerce_kind == "bool_sqlite":
                bool_mask.append(True)
            else:
                bool_mask.append(False)
                if agg_meta.coerce_kind == "avg_float":
                    coercions.append((idx, "avg_float"))
                elif not is_sqlite and agg_meta.coerce_kind in ("count", "sum_int", "sum_float"):
                    coercions.append((idx, agg_meta.coerce_kind))
        else:
            bool_mask.append(False)

    return bool_mask, converters, coercions


def _patched_prefetch_related(self: QuerySet, *lookups) -> QuerySet:
    check_not_supported_on_combinator(self, "prefetch_related")
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["prefetch_related"](self, *lookups)

    clone = _clone_native_queryset(self, plan.clone_plan(), self._native_ops)
    if lookups == (None,):
        clone._prefetch_related_lookups = ()
    else:
        for lookup in lookups:
            if isinstance(lookup, Prefetch):
                lkp_str = lookup.prefetch_to
            else:
                lkp_str = lookup
            if not isinstance(lkp_str, str):
                # Delegate non-string lookups so Django raises its exact TypeError/AttributeError
                mat = self._chain()
                _materialize_django_query(mat, "has_joins_or_relations")
                return _ORIG_METHODS["prefetch_related"](mat, *lookups)
        clone._prefetch_related_lookups = clone._prefetch_related_lookups + lookups
    return clone


def _patched_prefetch_related_objects(self: QuerySet) -> None:
    if self._fields is not None or self._iterable_class is not ModelIterable:
        _ORIG_METHODS["_prefetch_related_objects"](self)
        return
    if not self._result_cache or not self._prefetch_related_lookups:
        self._prefetch_done = True
        return
    run_native_prefetch_related(self._result_cache, tuple(self._prefetch_related_lookups), self.db)
    self._prefetch_done = True


def _patched_fetch_all(self: QuerySet) -> None:
    if self._result_cache is not None:
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()
        return

    if getattr(self, "_native_combinator_plan", None) is not None:
        execute_combinator_fetch(
            self,
            _ORIG_METHODS["_fetch_all"],
            _resolve_items_converters,
            apply_row_converters,
            apply_row_coercions,
        )
        return

    ok, reason, conn = _can_execute_plan(self)
    select_related_keys: tuple[str, ...] = getattr(self, "_native_select_related", ())
    joins_by_key: dict[str, JoinEdge] = getattr(self, "_native_joins", {})
    annotations: dict[str, AnnotationMeta] = getattr(self, "_native_annotations", {})
    has_expr_order: bool = getattr(self, "_native_has_expr_order", False)

    if ok:
        plan_check: NativeQueryPlan = self._native_plan
        iterable_cls = self._iterable_class
        schema: ModelNativeSchema = self._native_schema
        if plan_check.is_distinct() and (annotations or has_expr_order):
            ok = False
            reason = "distinct_on_fields"
        elif iterable_cls is ModelIterable:
            if not can_hydrate_model_natively(schema):
                ok = False
                reason = "has_custom_init_or_signals"
            elif select_related_keys:
                for join_key in select_related_keys:
                    edge = joins_by_key[join_key]
                    if not can_hydrate_model_natively(edge.target_schema):
                        ok = False
                        reason = "has_custom_init_or_signals"
                        break
        elif iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"
        elif plan_check.is_distinct():
            selected_set = set(self._native_select_refs)
            if any(ref not in selected_set for ref in plan_check.effective_order_refs()):
                ok = False
                reason = "distinct_on_fields"

    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        _ORIG_METHODS["_fetch_all"](self)
        return

    plan: NativeQueryPlan = self._native_plan
    schema = self._native_schema
    iterable_cls = self._iterable_class
    is_sqlite = conn.vendor == "sqlite"

    rel_offsets: list[tuple[str, JoinEdge, int, int | None]] = []
    ann_aliases: tuple[str, ...] = ()

    if iterable_cls is ModelIterable:
        if annotations or select_related_keys:
            model_items: list[tuple[str, Any]] = [
                ("col", (None, col)) for col in schema.columns
            ]
            ann_names_list: list[str] = []
            for alias, ann in annotations.items():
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
                rel_offsets.append((join_key, edge, col_start, parent_rel_idx))
                for t_col in edge.target_schema.columns:
                    model_items.append(("col", (join_key, t_col)))
                    if plan.has_group_by():
                        extra_group_cols.append((join_key, t_col))
            exec_items = tuple(model_items)
            exec_plan = plan.with_select_items(_to_rust_select_items(exec_items))
            if extra_group_cols:
                full_group = [(None, col) for col in schema.columns] + extra_group_cols
                exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_items = ()
            exec_plan = plan
    else:
        exec_items = self._native_select_items
        exec_plan = plan

    is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        self._result_cache = []
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()
        return

    with conn.cursor() as cursor:
        cursor.execute(sql_str, params)
        rows = cursor.fetchall()

    if iterable_cls is ModelIterable and not annotations and not select_related_keys:
        bool_mask_t, converters = resolve_colref_converters(
            schema, self._native_select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        coercions: list[tuple[int, str]] = []
    else:
        bool_mask, converters, coercions = _resolve_items_converters(
            schema, exec_items, joins_by_key, conn
        )

    if converters:
        rows = apply_row_converters(rows, converters, conn)
    if coercions:
        rows = apply_row_coercions(rows, coercions, is_sqlite)

    if iterable_cls is ModelIterable:
        base_attnames = schema.attnames + ann_aliases if ann_aliases else schema.attnames
        if rel_offsets:
            base_len = len(base_attnames)
            base_bool = bool_mask[:base_len]
            rel_payload = []
            for join_key, edge, col_start, parent_rel_idx in rel_offsets:
                target_schema = edge.target_schema
                t_len = len(target_schema.columns)
                t_bool = bool_mask[col_start : col_start + t_len]
                rel_payload.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        target_schema.attnames,
                        t_bool,
                        col_start,
                        col_start + target_schema.pk_index,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
            self._result_cache = hydrate_models_with_relations(
                self.model,
                ModelState,
                self.db,
                base_attnames,
                base_bool,
                rel_payload,
                rows,
            )
        else:
            self._result_cache = hydrate_models(
                self.model,
                ModelState,
                self.db,
                base_attnames,
                bool_mask,
                rows,
            )
    elif iterable_cls is ValuesIterable:
        self._result_cache = hydrate_values(
            self._native_select_keys,
            bool_mask,
            rows,
        )
    elif iterable_cls is FlatValuesListIterable:
        self._result_cache = hydrate_values_list(bool_mask, True, rows)
    else:
        self._result_cache = hydrate_values_list(bool_mask, False, rows)

    record_native_execution(empty_short_circuit=False)
    if self._prefetch_related_lookups and not self._prefetch_done:
        self._prefetch_related_objects()


def _patched_count(self: QuerySet) -> int:
    if self._result_cache is not None:
        return len(self._result_cache)

    if getattr(self, "_native_combinator_plan", None) is not None:
        return execute_combinator_count(self, _ORIG_METHODS["count"])

    ok, reason, conn = _can_execute_plan(self)
    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["count"](self)

    plan: NativeQueryPlan = self._native_plan
    if plan.is_distinct() and (
        getattr(self, "_native_annotations", None) or getattr(self, "_native_has_expr_order", False)
    ):
        record_fallback_execution("distinct_on_fields")
        return _ORIG_METHODS["count"](self)

    is_empty, sql_str, params = plan.compile_count(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return 0

    with conn.cursor() as cursor:
        cursor.execute(sql_str, params)
        row = cursor.fetchone()

    record_native_execution(empty_short_circuit=False)
    return int(row[0]) if row else 0


def _patched_exists(self: QuerySet) -> bool:
    if self._result_cache is not None:
        return bool(self._result_cache)

    if getattr(self, "_native_combinator_plan", None) is not None:
        return execute_combinator_exists(self, _ORIG_METHODS["exists"])

    ok, reason, conn = _can_execute_plan(self)
    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["exists"](self)

    plan: NativeQueryPlan = self._native_plan
    if plan.is_distinct() and plan.is_sliced():
        record_fallback_execution("distinct_on_fields")
        return _ORIG_METHODS["exists"](self)
    if plan.is_sliced() and getattr(self, "_native_has_expr_order", False):
        record_fallback_execution("has_annotations_or_expressions")
        return _ORIG_METHODS["exists"](self)
    is_empty, sql_str, params = plan.compile_exists(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return False

    with conn.cursor() as cursor:
        cursor.execute(sql_str, params)
        row = cursor.fetchone()

    record_native_execution(empty_short_circuit=False)
    return row is not None


def _patched_get(self: QuerySet, *args, **kwargs) -> Any:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return execute_combinator_get(self, args, kwargs)
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["get"](self, *args, **kwargs)

    clone = self.filter(*args, **kwargs)
    if getattr(clone, "_native_plan", None) is None:
        return _ORIG_METHODS["get"](self, *args, **kwargs)

    if not clone._native_plan.is_sliced():
        clone = clone.order_by()
        clone = clone[:MAX_GET_RESULTS]
        limit: int | None = MAX_GET_RESULTS
    else:
        limit = None

    num = len(clone)
    if num == 1:
        return clone._result_cache[0]
    if not num:
        raise self.model.DoesNotExist(
            f"{self.model._meta.object_name} matching query does not exist."
        )
    returned_desc = num if not limit or num < limit else f"more than {limit - 1}"
    raise self.model.MultipleObjectsReturned(
        f"get() returned more than one {self.model._meta.object_name} -- "
        f"it returned {returned_desc}!"
    )


def _patched_first(self: QuerySet) -> Any:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return execute_combinator_first(self)
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["first"](self)
    if plan.has_group_by() and not self.ordered:
        return _ORIG_METHODS["first"](self)
    queryset = self if self.ordered else self.order_by("pk")
    for obj in queryset[:1]:
        return obj
    return None


def _patched_last(self: QuerySet) -> Any:
    if getattr(self, "_native_combinator_plan", None) is not None:
        return execute_combinator_last(self)
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["last"](self)
    if plan.has_group_by() and not self.ordered:
        return _ORIG_METHODS["last"](self)
    queryset = self.reverse() if self.ordered else self.order_by("-pk")
    for obj in queryset[:1]:
        return obj
    return None


def _patched_create(self: QuerySet, **kwargs) -> Any:
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None:
        record_fallback_execution("model_inheritance_or_proxy")
        return _ORIG_METHODS["create"](self, **kwargs)

    ok_create, reason = can_native_create(schema)
    if not ok_create:
        record_fallback_execution(reason or "custom_save_or_init")
        return _ORIG_METHODS["create"](self, **kwargs)

    self._for_write = True
    db_alias = self.db
    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        record_fallback_execution("unsupported_vendor")
        return _ORIG_METHODS["create"](self, **kwargs)

    ok_payload, db_params, all_values, fields_cache, include_pk, payload_reason = (
        prepare_create_payload(schema, kwargs)
    )
    if not ok_payload or db_params is None or all_values is None:
        record_fallback_execution(payload_reason or "unsupported_filter_or_value")
        return _ORIG_METHODS["create"](self, **kwargs)

    sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
    returning_pk = (not include_pk) and schema.pk_is_auto

    with transaction.mark_for_rollback_on_error(using=db_alias):
        with conn.cursor() as cursor:
            cursor.execute(sql_str, db_params)
            if returning_pk:
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("INSERT RETURNING did not return generated primary key")
                values_list = list(all_values)
                values_list[schema.pk_index] = row[0]
                final_values = tuple(values_list)
            else:
                final_values = all_values

    instance = hydrate_single_model(
        self.model,
        ModelState,
        db_alias,
        schema.attnames,
        final_values,
        fields_cache if fields_cache else None,
    )
    if fields_cache:
        for fk_name, rel_obj in fields_cache.items():
            if rel_obj is not None:
                fk_spec = schema.forward_fks_by_name.get(fk_name)
                if fk_spec is not None and fk_spec.reverse_cache_name is not None:
                    rel_obj._state.fields_cache[fk_spec.reverse_cache_name] = instance
    record_native_execution(empty_short_circuit=False)
    return instance


def _patched_bulk_create(
    self: QuerySet,
    objs,
    batch_size=None,
    ignore_conflicts: bool = False,
    update_conflicts: bool = False,
    update_fields=None,
    unique_fields=None,
):
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")

    if update_conflicts or update_fields is not None or unique_fields is not None:
        record_fallback_execution("unsupported_write_option")
        return _ORIG_METHODS["bulk_create"](
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(self.model)
    if schema is None:
        record_fallback_execution("model_inheritance_or_proxy")
        return _ORIG_METHODS["bulk_create"](
            self, objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    ok_bulk, reason = can_native_bulk_create(schema)
    if not ok_bulk:
        record_fallback_execution(reason or "custom_field_presave_or_default")
        return _ORIG_METHODS["bulk_create"](
            self, objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    if not objs:
        return objs

    objs_list = list(objs)
    if not objs_list:
        return objs_list

    self._for_write = True
    db_alias = self.db
    conn = connections[db_alias]
    if (
        conn.vendor not in SUPPORTED_VENDORS
        or not conn.features.can_return_rows_from_bulk_insert
        or (ignore_conflicts and not conn.features.supports_ignore_conflicts)
    ):
        record_fallback_execution("unsupported_vendor")
        return _ORIG_METHODS["bulk_create"](
            self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    model_cls = self.model
    pk_attname = schema.pk_spec.attname
    objs_with_pk: list[Any] = []
    objs_without_pk: list[Any] = []

    for obj in objs_list:
        if type(obj) is not model_cls:
            record_fallback_execution("unsupported_filter_or_value")
            return _ORIG_METHODS["bulk_create"](
                self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
            )
        if schema.pk_is_auto and obj.__dict__.get(pk_attname) is None:
            objs_without_pk.append(obj)
        else:
            objs_with_pk.append(obj)

    if objs_without_pk and not schema.insert_columns_without_pk:
        record_fallback_execution("unsupported_write_option")
        return _ORIG_METHODS["bulk_create"](
            self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )

    use_pg_unnest = conn.vendor == "postgresql"

    def _pg_cast_types(specs) -> list[str]:
        types: list[str] = []
        for s in specs:
            target = s.field.target_field if s.is_foreign_key else s.field
            types.append(target.cast_db_type(conn))
        return types

    params_with_pk = None
    if objs_with_pk:
        extractor = (
            extract_bulk_insert_columnar
            if (use_pg_unnest and len(objs_with_pk) > 1)
            else extract_bulk_insert_params
        )
        params_with_pk = extractor(
            objs_with_pk,
            schema.insert_attnames_with_pk,
            list(schema.insert_type_tags_with_pk),
            schema.has_foreign_keys,
        )
        if params_with_pk is None:
            record_fallback_execution("unsupported_filter_or_value")
            return _ORIG_METHODS["bulk_create"](
                self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
            )

    params_without_pk = None
    if objs_without_pk:
        extractor = (
            extract_bulk_insert_columnar
            if (use_pg_unnest and len(objs_without_pk) > 1)
            else extract_bulk_insert_params
        )
        params_without_pk = extractor(
            objs_without_pk,
            schema.insert_attnames_without_pk,
            list(schema.insert_type_tags_without_pk),
            schema.has_foreign_keys,
        )
        if params_without_pk is None:
            record_fallback_execution("unsupported_filter_or_value")
            return _ORIG_METHODS["bulk_create"](
                self, objs_list, batch_size=batch_size, ignore_conflicts=ignore_conflicts
            )

    step_with_pk = 1
    if objs_with_pk:
        max_batch_with = conn.ops.bulk_batch_size(
            [s.field for s in schema.insert_fields_with_pk], objs_with_pk
        )
        step_with_pk = max(min(batch_size, max_batch_with) if batch_size else max_batch_with, 1)

    step_without_pk = 1
    if objs_without_pk:
        max_batch_without = conn.ops.bulk_batch_size(
            [s.field for s in schema.insert_fields_without_pk], objs_without_pk
        )
        step_without_pk = max(
            min(batch_size, max_batch_without) if batch_size else max_batch_without, 1
        )

    batches_with = (len(objs_with_pk) + step_with_pk - 1) // step_with_pk if objs_with_pk else 0
    batches_without = (
        (len(objs_without_pk) + step_without_pk - 1) // step_without_pk if objs_without_pk else 0
    )
    total_batches = batches_with + batches_without

    outer_ctx = (
        transaction.atomic(using=db_alias, savepoint=False)
        if total_batches > 1
        else transaction.mark_for_rollback_on_error(using=db_alias)
    )

    with outer_ctx:
        if objs_with_pk and params_with_pk is not None:
            cols = list(schema.insert_columns_with_pk)
            col_count = len(cols)
            columnar_with = use_pg_unnest and len(objs_with_pk) > 1
            unnest_sql = (
                compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_with_pk),
                    None,
                    ignore_conflicts,
                )
                if columnar_with
                else None
            )
            with conn.cursor() as cursor:
                for start in range(0, len(objs_with_pk), step_with_pk):
                    end = min(start + step_with_pk, len(objs_with_pk))
                    chunk_len = end - start
                    if columnar_with and unnest_sql is not None:
                        chunk_params = (
                            params_with_pk
                            if (start == 0 and end == len(objs_with_pk))
                            else tuple(col_arr[start:end] for col_arr in params_with_pk)
                        )
                        cursor.execute(unnest_sql, chunk_params)
                    else:
                        sql_str = compile_insert(
                            schema.table, cols, chunk_len, None, ignore_conflicts
                        )
                        chunk_params = params_with_pk[start * col_count : end * col_count]
                        cursor.execute(sql_str, chunk_params)
            finalize_bulk_insert_objs(objs_with_pk, pk_attname, db_alias, None)

        if objs_without_pk and params_without_pk is not None:
            cols = list(schema.insert_columns_without_pk)
            col_count = len(cols)
            columnar_without = use_pg_unnest and len(objs_without_pk) > 1
            ret_col = None if ignore_conflicts else schema.pk_column
            unnest_sql = (
                compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk),
                    ret_col,
                    ignore_conflicts,
                )
                if columnar_without
                else None
            )
            returned_rows: list[Any] = []
            with conn.cursor() as cursor:
                for start in range(0, len(objs_without_pk), step_without_pk):
                    end = min(start + step_without_pk, len(objs_without_pk))
                    chunk_len = end - start
                    if columnar_without and unnest_sql is not None:
                        chunk_params = (
                            params_without_pk
                            if (start == 0 and end == len(objs_without_pk))
                            else tuple(col_arr[start:end] for col_arr in params_without_pk)
                        )
                        cursor.execute(unnest_sql, chunk_params)
                    else:
                        sql_str = compile_insert(
                            schema.table, cols, chunk_len, ret_col, ignore_conflicts
                        )
                        chunk_params = params_without_pk[start * col_count : end * col_count]
                        cursor.execute(sql_str, chunk_params)
                    if not ignore_conflicts:
                        returned_rows.extend(cursor.fetchall())
            if not ignore_conflicts:
                finalize_bulk_insert_objs(objs_without_pk, pk_attname, db_alias, returned_rows)

    record_native_execution(empty_short_circuit=False)
    return objs_list


def _patched_update(self: QuerySet, **kwargs) -> int:
    check_not_supported_on_combinator(self, "update")
    plan: NativeQueryPlan | None = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        record_fallback_execution(getattr(self, "_native_fallback_reason", None) or "direct_query_access")
        return _ORIG_METHODS["update"](self, **kwargs)

    if plan.is_sliced():
        raise TypeError("Cannot update a query once a slice has been taken.")

    if (
        plan.has_joins()
        or plan.has_group_by()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_has_outer_ref", False)
    ):
        record_fallback_execution(
            "has_joins_or_relations" if plan.has_joins() else "has_annotations_or_expressions"
        )
        return _ORIG_METHODS["update"](self, **kwargs)

    if not kwargs:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0

    assignments, reason = prepare_update_assignments(schema, kwargs)
    if reason is not None or assignments is None:
        record_fallback_execution(reason or "unsupported_filter_or_value")
        return _ORIG_METHODS["update"](self, **kwargs)

    self._for_write = True
    db_alias = self.db
    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        record_fallback_execution("unsupported_vendor")
        return _ORIG_METHODS["update"](self, **kwargs)

    is_empty, sql_str, params = plan.compile_update(conn.vendor, assignments)
    if is_empty:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0

    with transaction.mark_for_rollback_on_error(using=db_alias):
        with conn.cursor() as cursor:
            cursor.execute(sql_str, params)
            rows_affected = cursor.rowcount

    self._result_cache = None
    record_native_execution(empty_short_circuit=False)
    return int(rows_affected)


def _patched_delete(self: QuerySet) -> tuple[int, dict[str, int]]:
    check_not_supported_on_combinator(self, "delete")
    plan: NativeQueryPlan | None = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        record_fallback_execution(getattr(self, "_native_fallback_reason", None) or "direct_query_access")
        return _ORIG_METHODS["delete"](self)

    if plan.is_sliced():
        raise TypeError("Cannot use 'limit' or 'offset' with delete().")
    if self._fields is not None:
        raise TypeError("Cannot call delete() after .values() or .values_list()")

    if (
        plan.has_joins()
        or plan.has_group_by()
        or getattr(self, "_native_annotations", None)
        or getattr(self, "_native_has_outer_ref", False)
    ):
        record_fallback_execution(
            "has_joins_or_relations" if plan.has_joins() else "has_annotations_or_expressions"
        )
        return _ORIG_METHODS["delete"](self)

    ok_del, reason = can_native_delete(schema)
    if not ok_del:
        record_fallback_execution(reason or "has_cascade_or_private_relations")
        return _ORIG_METHODS["delete"](self)

    del_qs = self._chain()
    del_qs._for_write = True
    db_alias = del_qs.db
    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        record_fallback_execution("unsupported_vendor")
        return _ORIG_METHODS["delete"](self)

    is_empty, sql_str, params = plan.compile_delete(conn.vendor)
    if is_empty:
        self._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return 0, {}

    with transaction.atomic(using=db_alias, savepoint=False):
        with conn.cursor() as cursor:
            cursor.execute(sql_str, params)
            deleted = cursor.rowcount

    self._result_cache = None
    record_native_execution(empty_short_circuit=False)
    deleted_int = int(deleted) if deleted and deleted > 0 else 0
    return deleted_int, ({self.model._meta.label: deleted_int} if deleted_int else {})


def _patched_union(self: QuerySet, *other_qs, all: bool = False) -> QuerySet:
    return combine_querysets(
        self, "union", other_qs, all, _ORIG_METHODS["union"], _materialize_django_query
    )


def _patched_intersection(self: QuerySet, *other_qs) -> QuerySet:
    return combine_querysets(
        self, "intersection", other_qs, False, _ORIG_METHODS["intersection"], _materialize_django_query
    )


def _patched_difference(self: QuerySet, *other_qs) -> QuerySet:
    return combine_querysets(
        self, "difference", other_qs, False, _ORIG_METHODS["difference"], _materialize_django_query
    )


_NATIVE_ATTRS = frozenset(
    {
        "_native_plan",
        "_native_ops",
        "_native_schema",
        "_native_select_keys",
        "_native_select_refs",
        "_native_select_items",
        "_native_joins",
        "_native_multi_valued_joins",
        "_native_select_related",
        "_native_annotations",
        "_native_has_agg_annotations",
        "_native_has_expr_order",
        "_native_has_outer_ref",
        "_native_order_explicit",
        "_native_fallback_reason",
    }
    | COMBINATOR_ATTRS
)


def _patched_getstate(self: QuerySet) -> dict[str, Any]:
    if getattr(self, "_query", None) is None:
        _materialize_django_query(self, "direct_query_access")
    state = _ORIG_METHODS["__getstate__"](self)
    for key in _NATIVE_ATTRS:
        state.pop(key, None)
    return state


def _patched_deepcopy(self: QuerySet, memo: dict[int, Any]) -> QuerySet:
    if getattr(self, "_query", None) is None and (
        getattr(self, "_native_plan", None) is not None
        or getattr(self, "_native_combinator_plan", None) is not None
    ):
        _materialize_django_query(self, "direct_query_access")
    obj = self.__class__.__new__(self.__class__)
    memo[id(self)] = obj
    for k, v in self.__dict__.items():
        if k in _NATIVE_ATTRS:
            continue
        if k == "_result_cache":
            obj.__dict__[k] = None
        else:
            obj.__dict__[k] = copy.deepcopy(v, memo)
    obj._native_plan = None
    obj._native_ops = ()
    obj._native_schema = None
    obj._native_select_keys = None
    obj._native_select_refs = None
    obj._native_select_items = ()
    obj._native_joins = {}
    obj._native_multi_valued_joins = frozenset()
    obj._native_select_related = ()
    obj._native_annotations = {}
    obj._native_has_agg_annotations = False
    obj._native_has_expr_order = False
    obj._native_has_outer_ref = False
    obj._native_order_explicit = False
    clear_combinator_attrs(obj)
    obj._native_fallback_reason = "direct_query_access"
    return obj


def _patched_subquery_init(self: Subquery, queryset, output_field=None, **extra) -> None:
    if (
        isinstance(queryset, QuerySet)
        and getattr(queryset, "_native_plan", None) is not None
        and getattr(queryset, "_query", None) is None
    ):
        self.__dict__["_native_subquery_qs"] = queryset._chain()
        self.__dict__["_native_subquery_is_exists"] = False
        self.template = extra.pop("template", self.template)
        self.extra = extra
        BaseExpression.__init__(self, output_field)
        _LAZY_SUBQUERIES.add(self)
        return
    self.__dict__["_native_subquery_qs"] = None
    self.__dict__["_native_subquery_is_exists"] = False
    _ORIG_SUBQUERY_METHODS["Subquery.__init__"](self, queryset, output_field=output_field, **extra)


def _patched_exists_init(self: Exists, queryset, **kwargs) -> None:
    if (
        isinstance(queryset, QuerySet)
        and getattr(queryset, "_native_plan", None) is not None
        and getattr(queryset, "_query", None) is None
    ):
        _patched_subquery_init(self, queryset, **kwargs)
        self.__dict__["_native_subquery_is_exists"] = True
        return
    _ORIG_SUBQUERY_METHODS["Exists.__init__"](self, queryset, **kwargs)


def _patched_subquery_query_get(self: Subquery) -> sql.Query:
    if "query" in self.__dict__:
        return self.__dict__["query"]
    qs = self.__dict__.get("_native_subquery_qs")
    if qs is None:
        raise AttributeError("'Subquery' object has no attribute 'query'")
    q = qs.query.clone()
    q.subquery = True
    if self.__dict__.get("_native_subquery_is_exists", False):
        q = q.exists()
    self.__dict__["query"] = q
    self.__dict__["_native_subquery_qs"] = None
    return q


def _patched_subquery_query_set(self: Subquery, value: sql.Query) -> None:
    self.__dict__["query"] = value
    self.__dict__["_native_subquery_qs"] = None


def _patched_subquery_copy(self: Subquery) -> Subquery:
    qs = self.__dict__.get("_native_subquery_qs")
    if "query" not in self.__dict__ and qs is not None:
        clone = self.__class__.__new__(self.__class__)
        clone.__dict__.update(self.__dict__)
        clone.__dict__["_native_subquery_qs"] = qs._chain()
        _LAZY_SUBQUERIES.add(clone)
        return clone
    return _ORIG_SUBQUERY_METHODS["Subquery.copy"](self)


def _patched_subquery_getstate(self: Subquery) -> dict[str, Any]:
    if "query" not in self.__dict__ and self.__dict__.get("_native_subquery_qs") is not None:
        _ = self.query
    state = _ORIG_SUBQUERY_METHODS["Subquery.__getstate__"](self)
    state.pop("_native_subquery_qs", None)
    state.pop("_native_subquery_is_exists", None)
    return state


def _copy_method_metadata(original: Any, replacement: Any) -> Any:
    if isinstance(original, property) or isinstance(replacement, property):
        return replacement
    replacement.__doc__ = getattr(original, "__doc__", None)
    replacement.__name__ = getattr(original, "__name__", replacement.__name__)
    replacement.__qualname__ = getattr(original, "__qualname__", replacement.__qualname__)
    for attr in ("queryset_only", "alters_data"):
        if hasattr(original, attr):
            setattr(replacement, attr, getattr(original, attr))
    return replacement


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return

    targets = {
        "__init__": _patched_init,
        "__getstate__": _patched_getstate,
        "__deepcopy__": _patched_deepcopy,
        "query": property(_patched_query_get, _patched_query_set),
        "_clone": _patched_clone,
        "ordered": property(_patched_ordered_get),
        "filter": _patched_filter,
        "exclude": _patched_exclude,
        "_filter_or_exclude_inplace": _patched_filter_or_exclude_inplace,
        "annotate": _patched_annotate,
        "aggregate": _patched_aggregate,
        "order_by": _patched_order_by,
        "select_related": _patched_select_related,
        "prefetch_related": _patched_prefetch_related,
        "reverse": _patched_reverse,
        "distinct": _patched_distinct,
        "none": _patched_none,
        "values": _patched_values,
        "values_list": _patched_values_list,
        "__getitem__": _patched_getitem,
        "_fetch_all": _patched_fetch_all,
        "_prefetch_related_objects": _patched_prefetch_related_objects,
        "count": _patched_count,
        "exists": _patched_exists,
        "get": _patched_get,
        "first": _patched_first,
        "last": _patched_last,
        "create": _patched_create,
        "bulk_create": _patched_bulk_create,
        "update": _patched_update,
        "delete": _patched_delete,
        "union": _patched_union,
        "intersection": _patched_intersection,
        "difference": _patched_difference,
    }

    for name, replacement in targets.items():
        orig = QuerySet.__dict__[name]
        _ORIG_METHODS[name] = orig
        setattr(QuerySet, name, _copy_method_metadata(orig, replacement))

    _ORIG_SUBQUERY_METHODS["Subquery.__init__"] = Subquery.__dict__["__init__"]
    _ORIG_SUBQUERY_METHODS["Subquery.copy"] = Subquery.__dict__["copy"]
    _ORIG_SUBQUERY_METHODS["Subquery.__getstate__"] = BaseExpression.__dict__["__getstate__"]
    _ORIG_SUBQUERY_METHODS["Subquery.query"] = Subquery.__dict__.get("query")
    _ORIG_SUBQUERY_METHODS["Exists.__init__"] = Exists.__dict__["__init__"]
    Subquery.__init__ = _patched_subquery_init
    Subquery.copy = _patched_subquery_copy
    Subquery.__getstate__ = _patched_subquery_getstate
    Subquery.query = property(_patched_subquery_query_get, _patched_subquery_query_set)
    Exists.__init__ = _patched_exists_init

    _INSTALLED = True


def uninstall() -> None:
    global _INSTALLED
    if not _INSTALLED:
        return

    for sq in list(_LAZY_SUBQUERIES):
        if "query" not in sq.__dict__ and sq.__dict__.get("_native_subquery_qs") is not None:
            _ = sq.query
        sq.__dict__.pop("_native_subquery_qs", None)
        sq.__dict__.pop("_native_subquery_is_exists", None)
    _LAZY_SUBQUERIES.clear()

    Subquery.__init__ = _ORIG_SUBQUERY_METHODS["Subquery.__init__"]
    Subquery.copy = _ORIG_SUBQUERY_METHODS["Subquery.copy"]
    del Subquery.__getstate__
    if _ORIG_SUBQUERY_METHODS["Subquery.query"] is None:
        del Subquery.query
    else:
        Subquery.query = _ORIG_SUBQUERY_METHODS["Subquery.query"]
    Exists.__init__ = _ORIG_SUBQUERY_METHODS["Exists.__init__"]
    _ORIG_SUBQUERY_METHODS.clear()

    for name, original in _ORIG_METHODS.items():
        setattr(QuerySet, name, original)

    _ORIG_METHODS.clear()
    _INSTALLED = False


def is_installed() -> bool:
    return _INSTALLED


@contextmanager
def patch_django() -> Iterator[None]:
    was_installed = is_installed()
    if not was_installed:
        install()
    try:
        yield
    finally:
        if not was_installed:
            uninstall()
