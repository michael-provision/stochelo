from contextlib import contextmanager
from typing import Any, Iterator

from django.db import connections, transaction
from django.db.models import Q, sql
from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    MAX_GET_RESULTS,
    ModelIterable,
    PROHIBITED_FILTER_KWARGS,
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
    apply_row_converters,
    build_native_filter,
    build_native_order_by,
    build_native_select_fields,
    prepare_create_payload,
    prepare_update_assignments,
)
from stochelo.schema import (
    ForwardFkSpec,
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
_INSTALLED = False


def _materialize_django_query(qs: QuerySet, reason: str) -> sql.Query:
    if qs._query is not None:
        qs._native_plan = None
        if getattr(qs, "_native_fallback_reason", None) is None:
            qs._native_fallback_reason = reason
        return qs._query

    django_query = sql.Query(qs.model)
    qs._query = django_query
    ops = getattr(qs, "_native_ops", ())
    qs._native_plan = None
    qs._native_ops = ()
    qs._native_fallback_reason = reason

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

    if qs._result_cache is not None:
        django_query.get_initial_alias()

    return django_query


def _attach_joins_to_plan(
    plan: NativeQueryPlan,
    existing_joins: dict[str, tuple[ForwardFkSpec, ModelNativeSchema]],
    new_joins: dict[str, tuple[ForwardFkSpec, ModelNativeSchema]],
) -> tuple[NativeQueryPlan, dict[str, tuple[ForwardFkSpec, ModelNativeSchema]]]:
    if not new_joins:
        return plan, existing_joins
    merged = dict(existing_joins)
    next_plan = plan
    for fk_name, (fk_spec, target_schema) in new_joins.items():
        if fk_name not in merged:
            merged[fk_name] = (fk_spec, target_schema)
            next_plan = next_plan.with_join(
                fk_spec.fk_name,
                fk_spec.fk_col,
                target_schema.table,
                fk_spec.target_join_col,
                fk_spec.nullable,
                [(s.column, s.nullable) for s in target_schema.concrete_fields],
            )
    return next_plan, merged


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
    clone._native_joins = dict(qs._native_joins)
    clone._native_select_related = qs._native_select_related
    clone._native_order_explicit = qs._native_order_explicit
    clone._native_fallback_reason = None
    return clone


def _can_execute_plan(qs: QuerySet) -> tuple[bool, str | None, Any]:
    plan = getattr(qs, "_native_plan", None)
    if plan is None:
        return False, getattr(qs, "_native_fallback_reason", None) or "direct_query_access", None

    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if schema is None:
        return False, "model_inheritance_or_proxy", None

    if schema.has_unsupported_default_ordering and not getattr(qs, "_native_order_explicit", False):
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
            self._native_joins = {}
            self._native_select_related = ()
            self._native_order_explicit = False
            self._native_fallback_reason = None
            return

    _ORIG_METHODS["__init__"](self, model=model, query=query, using=using, hints=hints)
    self._native_plan = None
    self._native_ops = ()
    self._native_schema = None
    self._native_select_keys = None
    self._native_select_refs = None
    self._native_joins = {}
    self._native_select_related = ()
    self._native_order_explicit = False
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
    self._native_fallback_reason = "direct_query_access"
    _ORIG_METHODS["query"].fset(self, value)


def _patched_clone(self: QuerySet) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is not None and not self._deferred_filter:
        return _clone_native_queryset(self, plan.clone_plan(), self._native_ops)
    clone = _ORIG_METHODS["_clone"](self)
    clone._native_plan = None
    clone._native_ops = ()
    clone._native_schema = None
    clone._native_select_keys = None
    clone._native_select_refs = None
    clone._native_joins = {}
    clone._native_select_related = ()
    clone._native_order_explicit = False
    clone._native_fallback_reason = getattr(self, "_native_fallback_reason", "direct_query_access")
    return clone


def _patched_ordered_get(self: QuerySet) -> bool:
    plan = getattr(self, "_native_plan", None)
    schema = getattr(self, "_native_schema", None)
    if plan is not None and schema is not None:
        if getattr(self, "_native_order_explicit", False):
            return plan.is_ordered()
        if not schema.has_unsupported_default_ordering:
            return plan.is_ordered()
    return _ORIG_METHODS["ordered"].fget(self)


def _patched_filter(self: QuerySet, *args, **kwargs) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is not None and not self._defer_next_filter and not self._deferred_filter:
        return _apply_native_filter(self, False, args, kwargs)
    return _ORIG_METHODS["filter"](self, *args, **kwargs)


def _patched_exclude(self: QuerySet, *args, **kwargs) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is not None and not self._defer_next_filter and not self._deferred_filter:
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
    native_filter, required_joins, reason, is_empty = build_native_filter(schema, args, kwargs)
    if reason is not None:
        clone = qs._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["exclude" if negate else "filter"](clone, *args, **kwargs)

    if is_empty or native_filter is None:
        return _clone_native_queryset(qs, plan.clone_plan(), qs._native_ops)

    plan_with_joins, merged_joins = _attach_joins_to_plan(plan, qs._native_joins, required_joins)
    next_plan = plan_with_joins.with_filter(native_filter, negate)
    next_ops = qs._native_ops + (("filter", (negate, args, kwargs)),)
    clone = _clone_native_queryset(qs, next_plan, next_ops)
    clone._native_joins = merged_joins
    return clone


def _patched_order_by(self: QuerySet, *field_names) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["order_by"](self, *field_names)

    if plan.is_sliced():
        raise TypeError("Cannot reorder a query once a slice has been taken.")

    terms, required_joins, reason = build_native_order_by(self._native_schema, field_names)
    if reason is not None or terms is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_annotations_or_expressions")
        return _ORIG_METHODS["order_by"](clone, *field_names)

    plan_with_joins, merged_joins = _attach_joins_to_plan(plan, self._native_joins, required_joins)
    next_plan = plan_with_joins.with_order_by(terms)
    next_ops = self._native_ops + (("order_by", field_names),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._native_joins = merged_joins
    clone._native_order_explicit = True
    return clone


def _patched_select_related(self: QuerySet, *fields) -> QuerySet:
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
        new_joins: dict[str, tuple[ForwardFkSpec, ModelNativeSchema]] = {}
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
            new_joins[fk.fk_name] = (fk, target_schema)
            selected_names.append(fk.fk_name)
        plan_with_joins, merged_joins = _attach_joins_to_plan(plan, self._native_joins, new_joins)
        next_ops = self._native_ops + (("select_related", ()),)
        clone = _clone_native_queryset(self, plan_with_joins, next_ops)
        clone._native_joins = merged_joins
        merged_sr = list(self._native_select_related)
        for name in selected_names:
            if name not in merged_sr:
                merged_sr.append(name)
        clone._native_select_related = tuple(merged_sr)
        return clone

    new_joins = {}
    added_names: list[str] = []
    for f in fields:
        if not isinstance(f, str) or "__" in f:
            clone = self._chain()
            _materialize_django_query(clone, "has_joins_or_relations")
            return _ORIG_METHODS["select_related"](clone, *fields)
        fk_spec = schema.forward_fks_by_name.get(f)
        if fk_spec is None:
            clone = self._chain()
            _materialize_django_query(clone, "has_joins_or_relations")
            return _ORIG_METHODS["select_related"](clone, *fields)
        target_schema = get_native_schema(fk_spec.target_model)
        if target_schema is None:
            clone = self._chain()
            _materialize_django_query(clone, "model_inheritance_or_proxy")
            return _ORIG_METHODS["select_related"](clone, *fields)
        new_joins[fk_spec.fk_name] = (fk_spec, target_schema)
        added_names.append(fk_spec.fk_name)

    plan_with_joins, merged_joins = _attach_joins_to_plan(plan, self._native_joins, new_joins)
    next_ops = self._native_ops + (("select_related", fields),)
    clone = _clone_native_queryset(self, plan_with_joins, next_ops)
    clone._native_joins = merged_joins
    merged_sr = list(self._native_select_related)
    for name in added_names:
        if name not in merged_sr:
            merged_sr.append(name)
    clone._native_select_related = tuple(merged_sr)
    return clone


def _patched_reverse(self: QuerySet) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    schema = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        return _ORIG_METHODS["reverse"](self)

    if plan.is_sliced():
        raise TypeError("Cannot reverse a query once a slice has been taken.")

    if schema.has_unsupported_default_ordering and not self._native_order_explicit:
        clone = self._chain()
        _materialize_django_query(clone, "has_annotations_or_expressions")
        return _ORIG_METHODS["reverse"](clone)

    next_plan = plan.with_reversed()
    next_ops = self._native_ops + (("reverse", None),)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_distinct(self: QuerySet, *field_names) -> QuerySet:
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
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["none"](self)
    next_plan = plan.with_empty()
    next_ops = self._native_ops + (("empty", None),)
    return _clone_native_queryset(self, next_plan, next_ops)


def _patched_values(self: QuerySet, *fields, **expressions) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is None or expressions:
        if plan is not None and expressions:
            clone = self._chain()
            _materialize_django_query(clone, "has_annotations_or_expressions")
            return _ORIG_METHODS["values"](clone, *fields, **expressions)
        return _ORIG_METHODS["values"](self, *fields, **expressions)

    keys, col_refs, required_joins, reason = build_native_select_fields(self._native_schema, fields)
    if reason is not None or keys is None or col_refs is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    plan_with_joins, merged_joins = _attach_joins_to_plan(plan, self._native_joins, required_joins)
    next_plan = plan_with_joins.with_select_columns(list(col_refs))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = ValuesIterable
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_joins = merged_joins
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

    plan = getattr(self, "_native_plan", None)
    if plan is None or named:
        if plan is not None and named:
            clone = self._chain()
            _materialize_django_query(clone, "has_unsupported_lookup")
            return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)
        return _ORIG_METHODS["values_list"](self, *fields, flat=flat, named=named)

    if flat and not fields:
        schema = self._native_schema
        keys = (schema.concrete_fields[0].attname,)
        col_refs = ((None, schema.concrete_fields[0].column),)
        required_joins = {}
        reason = None
    else:
        keys, col_refs, required_joins, reason = build_native_select_fields(
            self._native_schema, fields
        )

    if reason is not None or keys is None or col_refs is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    plan_with_joins, merged_joins = _attach_joins_to_plan(plan, self._native_joins, required_joins)
    next_plan = plan_with_joins.with_select_columns(list(col_refs))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    clone._native_select_keys = keys
    clone._native_select_refs = col_refs
    clone._native_joins = merged_joins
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


def _patched_fetch_all(self: QuerySet) -> None:
    if self._result_cache is not None:
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()
        return

    ok, reason, conn = _can_execute_plan(self)
    select_related_fks: tuple[str, ...] = getattr(self, "_native_select_related", ())
    joins_by_fk: dict[str, tuple[ForwardFkSpec, ModelNativeSchema]] = getattr(
        self, "_native_joins", {}
    )
    if ok:
        plan_check: NativeQueryPlan = self._native_plan
        iterable_cls = self._iterable_class
        schema: ModelNativeSchema = self._native_schema
        if iterable_cls is ModelIterable:
            if not can_hydrate_model_natively(schema):
                ok = False
                reason = "has_custom_init_or_signals"
            elif select_related_fks:
                for fk_name in select_related_fks:
                    _, target_schema = joins_by_fk[fk_name]
                    if not can_hydrate_model_natively(target_schema):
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

    if iterable_cls is ModelIterable and select_related_fks:
        exec_refs_list: list[tuple[str | None, str]] = [(None, col) for col in schema.columns]
        rel_offsets: list[tuple[str, ForwardFkSpec, ModelNativeSchema, int]] = []
        for fk_name in select_related_fks:
            fk_spec, target_schema = joins_by_fk[fk_name]
            col_start = len(exec_refs_list)
            rel_offsets.append((fk_name, fk_spec, target_schema, col_start))
            for t_col in target_schema.columns:
                exec_refs_list.append((fk_name, t_col))
        exec_refs = tuple(exec_refs_list)
        exec_plan = plan.with_select_columns(exec_refs_list)
    else:
        exec_refs = self._native_select_refs
        exec_plan = plan
        rel_offsets = []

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

    bool_mask, converters = resolve_colref_converters(schema, exec_refs, joins_by_fk, conn)
    if converters:
        rows = apply_row_converters(rows, converters, conn)

    if iterable_cls is ModelIterable:
        if rel_offsets:
            base_len = len(schema.columns)
            base_bool = list(bool_mask[:base_len])
            rel_payload = []
            for fk_name, fk_spec, target_schema, col_start in rel_offsets:
                t_len = len(target_schema.columns)
                t_bool = list(bool_mask[col_start : col_start + t_len])
                rel_payload.append(
                    (
                        fk_name,
                        target_schema.model,
                        target_schema.attnames,
                        t_bool,
                        col_start,
                        col_start + target_schema.pk_index,
                        fk_spec.reverse_cache_name,
                    )
                )
            self._result_cache = hydrate_models_with_relations(
                self.model,
                ModelState,
                self.db,
                schema.attnames,
                base_bool,
                rel_payload,
                rows,
            )
        else:
            self._result_cache = hydrate_models(
                self.model,
                ModelState,
                self.db,
                schema.attnames,
                list(bool_mask),
                rows,
            )
    elif iterable_cls is ValuesIterable:
        self._result_cache = hydrate_values(
            self._native_select_keys,
            list(bool_mask),
            rows,
        )
    elif iterable_cls is FlatValuesListIterable:
        self._result_cache = hydrate_values_list(list(bool_mask), True, rows)
    else:
        self._result_cache = hydrate_values_list(list(bool_mask), False, rows)

    record_native_execution(empty_short_circuit=False)
    if self._prefetch_related_lookups and not self._prefetch_done:
        self._prefetch_related_objects()


def _patched_count(self: QuerySet) -> int:
    if self._result_cache is not None:
        return len(self._result_cache)

    ok, reason, conn = _can_execute_plan(self)
    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["count"](self)

    plan: NativeQueryPlan = self._native_plan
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

    ok, reason, conn = _can_execute_plan(self)
    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return _ORIG_METHODS["exists"](self)

    plan: NativeQueryPlan = self._native_plan
    if plan.is_distinct() and plan.is_sliced():
        record_fallback_execution("distinct_on_fields")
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
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["first"](self)
    queryset = self if self.ordered else self.order_by("pk")
    for obj in queryset[:1]:
        return obj
    return None


def _patched_last(self: QuerySet) -> Any:
    plan = getattr(self, "_native_plan", None)
    if plan is None:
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

    if ignore_conflicts or update_conflicts or update_fields is not None or unique_fields is not None:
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
        return _ORIG_METHODS["bulk_create"](self, objs, batch_size=batch_size)

    ok_bulk, reason = can_native_bulk_create(schema)
    if not ok_bulk:
        record_fallback_execution(reason or "custom_field_presave_or_default")
        return _ORIG_METHODS["bulk_create"](self, objs, batch_size=batch_size)

    if not objs:
        return objs

    objs_list = list(objs)
    if not objs_list:
        return objs_list

    self._for_write = True
    db_alias = self.db
    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS or not conn.features.can_return_rows_from_bulk_insert:
        record_fallback_execution("unsupported_vendor")
        return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)

    model_cls = self.model
    pk_attname = schema.pk_spec.attname
    objs_with_pk: list[Any] = []
    objs_without_pk: list[Any] = []

    for obj in objs_list:
        if type(obj) is not model_cls:
            record_fallback_execution("unsupported_filter_or_value")
            return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)
        if schema.pk_is_auto and obj.__dict__.get(pk_attname) is None:
            objs_without_pk.append(obj)
        else:
            objs_with_pk.append(obj)

    if objs_without_pk and not schema.insert_columns_without_pk:
        record_fallback_execution("unsupported_write_option")
        return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)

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
            return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)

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
            return _ORIG_METHODS["bulk_create"](self, objs_list, batch_size=batch_size)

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
                        sql_str = compile_insert(schema.table, cols, chunk_len, None)
                        chunk_params = params_with_pk[start * col_count : end * col_count]
                        cursor.execute(sql_str, chunk_params)
            finalize_bulk_insert_objs(objs_with_pk, pk_attname, db_alias, None)

        if objs_without_pk and params_without_pk is not None:
            cols = list(schema.insert_columns_without_pk)
            col_count = len(cols)
            columnar_without = use_pg_unnest and len(objs_without_pk) > 1
            unnest_sql = (
                compile_pg_unnest_insert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk),
                    schema.pk_column,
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
                        sql_str = compile_insert(schema.table, cols, chunk_len, schema.pk_column)
                        chunk_params = params_without_pk[start * col_count : end * col_count]
                        cursor.execute(sql_str, chunk_params)
                    returned_rows.extend(cursor.fetchall())
            finalize_bulk_insert_objs(objs_without_pk, pk_attname, db_alias, returned_rows)

    record_native_execution(empty_short_circuit=False)
    return objs_list


def _patched_update(self: QuerySet, **kwargs) -> int:
    plan: NativeQueryPlan | None = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        record_fallback_execution(getattr(self, "_native_fallback_reason", None) or "direct_query_access")
        return _ORIG_METHODS["update"](self, **kwargs)

    if plan.is_sliced():
        raise TypeError("Cannot update a query once a slice has been taken.")

    if plan.has_joins():
        record_fallback_execution("has_joins_or_relations")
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
    plan: NativeQueryPlan | None = getattr(self, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(self, "_native_schema", None)
    if plan is None or schema is None:
        record_fallback_execution(getattr(self, "_native_fallback_reason", None) or "direct_query_access")
        return _ORIG_METHODS["delete"](self)

    if plan.is_sliced():
        raise TypeError("Cannot use 'limit' or 'offset' with delete().")
    if self._fields is not None:
        raise TypeError("Cannot call delete() after .values() or .values_list()")

    if plan.has_joins():
        record_fallback_execution("has_joins_or_relations")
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


def _patched_getstate(self: QuerySet) -> dict[str, Any]:
    if getattr(self, "_query", None) is None:
        _materialize_django_query(self, "direct_query_access")
    state = _ORIG_METHODS["__getstate__"](self)
    for key in (
        "_native_plan",
        "_native_ops",
        "_native_schema",
        "_native_select_keys",
        "_native_select_refs",
        "_native_joins",
        "_native_select_related",
        "_native_order_explicit",
        "_native_fallback_reason",
    ):
        state.pop(key, None)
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
        "query": property(_patched_query_get, _patched_query_set),
        "_clone": _patched_clone,
        "ordered": property(_patched_ordered_get),
        "filter": _patched_filter,
        "exclude": _patched_exclude,
        "order_by": _patched_order_by,
        "select_related": _patched_select_related,
        "reverse": _patched_reverse,
        "distinct": _patched_distinct,
        "none": _patched_none,
        "values": _patched_values,
        "values_list": _patched_values_list,
        "__getitem__": _patched_getitem,
        "_fetch_all": _patched_fetch_all,
        "count": _patched_count,
        "exists": _patched_exists,
        "get": _patched_get,
        "first": _patched_first,
        "last": _patched_last,
        "create": _patched_create,
        "bulk_create": _patched_bulk_create,
        "update": _patched_update,
        "delete": _patched_delete,
    }

    for name, replacement in targets.items():
        orig = QuerySet.__dict__[name]
        _ORIG_METHODS[name] = orig
        setattr(QuerySet, name, _copy_method_metadata(orig, replacement))

    _INSTALLED = True


def uninstall() -> None:
    global _INSTALLED
    if not _INSTALLED:
        return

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
