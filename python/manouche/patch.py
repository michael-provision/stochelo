from contextlib import contextmanager
from typing import Any, Iterator

from django.db import connections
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

from manouche._native import (
    NativeQueryPlan,
    hydrate_models,
    hydrate_values,
    hydrate_values_list,
)
from manouche.bridge import (
    apply_row_converters,
    build_native_filter,
    build_native_order_by,
    build_native_select_fields,
)
from manouche.schema import (
    ModelNativeSchema,
    can_hydrate_model_natively,
    get_native_schema,
    resolve_column_converters,
)
from manouche.telemetry import (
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

    if qs._result_cache is not None:
        django_query.get_initial_alias()

    return django_query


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
    clone._native_select_cols = qs._native_select_cols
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
            self._native_select_cols = schema.columns
            self._native_order_explicit = False
            self._native_fallback_reason = None
            return

    _ORIG_METHODS["__init__"](self, model=model, query=query, using=using, hints=hints)
    self._native_plan = None
    self._native_ops = ()
    self._native_schema = None
    self._native_select_keys = None
    self._native_select_cols = None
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
    clone._native_select_cols = None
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
    native_filter, reason, is_empty = build_native_filter(schema, args, kwargs)
    if reason is not None:
        clone = qs._chain()
        _materialize_django_query(clone, reason)
        return _ORIG_METHODS["exclude" if negate else "filter"](clone, *args, **kwargs)

    if is_empty or native_filter is None:
        return _clone_native_queryset(qs, plan.clone_plan(), qs._native_ops)

    next_plan = plan.with_filter(native_filter, negate)
    next_ops = qs._native_ops + (("filter", (negate, args, kwargs)),)
    return _clone_native_queryset(qs, next_plan, next_ops)


def _patched_order_by(self: QuerySet, *field_names) -> QuerySet:
    plan = getattr(self, "_native_plan", None)
    if plan is None:
        return _ORIG_METHODS["order_by"](self, *field_names)

    if plan.is_sliced():
        raise TypeError("Cannot reorder a query once a slice has been taken.")

    terms, reason = build_native_order_by(self._native_schema, field_names)
    if reason is not None or terms is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_annotations_or_expressions")
        return _ORIG_METHODS["order_by"](clone, *field_names)

    next_plan = plan.with_order_by(terms)
    next_ops = self._native_ops + (("order_by", field_names),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._native_order_explicit = True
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

    keys, cols, reason = build_native_select_fields(self._native_schema, fields)
    if reason is not None or keys is None or cols is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values"](clone, *fields, **expressions)

    next_plan = plan.with_select_columns(list(cols))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = ValuesIterable
    clone._native_select_keys = keys
    clone._native_select_cols = cols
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
        cols = (schema.concrete_fields[0].column,)
        reason = None
    else:
        keys, cols, reason = build_native_select_fields(self._native_schema, fields)

    if reason is not None or keys is None or cols is None:
        clone = self._chain()
        _materialize_django_query(clone, reason or "has_joins_or_relations")
        return _ORIG_METHODS["values_list"](clone, *fields, flat=flat, named=named)

    next_plan = plan.with_select_columns(list(cols))
    next_ops = self._native_ops + (("values", fields),)
    clone = _clone_native_queryset(self, next_plan, next_ops)
    clone._fields = keys
    clone._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    clone._native_select_keys = keys
    clone._native_select_cols = cols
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
    if ok:
        plan_check: NativeQueryPlan = self._native_plan
        iterable_cls = self._iterable_class
        schema: ModelNativeSchema = self._native_schema
        if iterable_cls is ModelIterable and not can_hydrate_model_natively(schema):
            ok = False
            reason = "has_custom_init_or_signals"
        elif iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"
        elif plan_check.is_distinct() and iterable_cls is not ModelIterable:
            selected_set = set(self._native_select_cols)
            if any(col not in selected_set for col in plan_check.effective_order_columns()):
                ok = False
                reason = "distinct_on_fields"

    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        _ORIG_METHODS["_fetch_all"](self)
        return

    plan: NativeQueryPlan = self._native_plan
    schema = self._native_schema
    is_empty, sql_str, params = plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        self._result_cache = []
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()
        return

    with conn.cursor() as cursor:
        cursor.execute(sql_str, params)
        rows = cursor.fetchall()

    select_cols = self._native_select_cols
    bool_mask, converters = resolve_column_converters(schema, select_cols, conn)
    if converters:
        rows = apply_row_converters(rows, converters, conn)

    iterable_cls = self._iterable_class
    if iterable_cls is ModelIterable:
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


def _patched_getstate(self: QuerySet) -> dict[str, Any]:
    if getattr(self, "_query", None) is None:
        _materialize_django_query(self, "direct_query_access")
    state = _ORIG_METHODS["__getstate__"](self)
    for key in (
        "_native_plan",
        "_native_ops",
        "_native_schema",
        "_native_select_keys",
        "_native_select_cols",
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
