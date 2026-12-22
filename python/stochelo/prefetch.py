import copy
from typing import Any

from django.db import connections, models, router
from django.db.models import Model, sql
from django.db.models.base import ModelState
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.db.models.query import ModelIterable, Prefetch, QuerySet, prefetch_related_objects

_ORIG_QUERY_ADD_Q = sql.Query.add_q

from stochelo._native import (
    NativeFilter,
    NativeQueryPlan,
    hydrate_and_group_by_key,
    hydrate_models,
)
from stochelo.bridge import (
    _prep_scalar_value,
    apply_row_converters,
    attach_default_ordering_joins,
    resolve_db_params,
)
from stochelo.schema import (
    FieldSpec,
    ForwardFkSpec,
    M2MRelSpec,
    ModelNativeSchema,
    ReverseRelSpec,
    can_hydrate_model_natively,
    get_m2m_rels_by_accessor,
    get_native_schema,
    get_reverse_rels_by_accessor,
    hydrate_models_from_db,
    resolve_column_converters,
    resolve_field_converter,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})


def _is_fast_pk_spec(spec: FieldSpec) -> bool:
    return spec.is_fast_int or spec.is_fast_str


def _is_supported_pk_spec(spec: FieldSpec) -> bool:
    return (
        spec.is_fast_int
        or spec.is_fast_str
        or spec.is_uuid
        or spec.is_decimal
        or spec.is_date
        or spec.is_datetime
        or spec.is_time
    )


def _prep_prefetch_key(spec: FieldSpec, val: Any, lookup_name: str) -> tuple[bool, Any]:
    if spec.is_fast_int and type(val) is int:
        if spec.int_min is not None and val < spec.int_min:
            return False, None
        if spec.int_max is not None and val > spec.int_max:
            return False, None
        return True, val
    if spec.is_fast_str and type(val) is str:
        return True, val
    return _prep_scalar_value(spec, val, lookup_name)


def _is_plain_manager(mgr: Any) -> bool:
    if mgr is None:
        return False
    mgr_cls = type(mgr)
    if mgr_cls is models.Manager:
        return True
    return mgr_cls.__name__ == "StocheloManager" and mgr_cls.__module__ == "stochelo.queryset"


def _is_standard_qs_subclass(qs_cls: type[QuerySet]) -> bool:
    if qs_cls is QuerySet:
        return True
    if qs_cls.__name__ == "StocheloQuerySet" and qs_cls.__module__ == "stochelo.queryset":
        return True
    return (
        qs_cls.__init__ is QuerySet.__init__
        and qs_cls._clone is QuerySet._clone
        and qs_cls._fetch_all is QuerySet._fetch_all
        and qs_cls.iterator is QuerySet.iterator
        and qs_cls._filter_or_exclude is QuerySet._filter_or_exclude
        and qs_cls._filter_or_exclude_inplace is QuerySet._filter_or_exclude_inplace
    )


def _is_compatible_custom_qs(
    qs: QuerySet,
    target_schema: ModelNativeSchema,
    db_alias: str,
    *,
    allow_joins: bool = False,
    allow_select_related: bool = False,
    allow_deferred: bool = False,
    required_attname: str | None = None,
    hints_instance: Model | None = None,
) -> bool:
    target_model = target_schema.model
    if not isinstance(qs, QuerySet) or qs.model is not target_model:
        return False
    if qs._iterable_class is not ModelIterable:
        return False
    if not _is_standard_qs_subclass(type(qs)):
        return False
    if qs._result_cache is not None:
        return False
    if qs._fields is not None:
        return False
    if qs._db is not None:
        if qs._db != db_alias:
            return False
    elif hints_instance is not None:
        if router.db_for_read(target_model, instance=hints_instance) != db_alias:
            return False
    sub_dbs = getattr(qs, "_native_subquery_dbs", ())
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return False
    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_query", None) is None
        and getattr(qs, "_native_plan", None) is not None
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)
    plan = getattr(qs, "_native_plan", None)
    if plan is None:
        return False
    if plan.is_sliced() or plan.has_group_by() or plan.is_distinct():
        return False
    if plan.has_joins():
        if not allow_joins or getattr(qs, "_native_multi_valued_joins", ()):
            return False
    if getattr(qs, "_native_annotations", None):
        return False
    select_related_keys = getattr(qs, "_native_select_related", ())
    if select_related_keys and not allow_select_related:
        return False
    if getattr(qs, "_native_has_expr_order", False):
        return False
    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    if deferred != (frozenset(), True):
        if not allow_deferred:
            return False
        from stochelo.patch import _resolve_deferred_projection

        ok_def, base_specs, _ = _resolve_deferred_projection(
            target_schema,
            deferred,
            select_related_keys,
            getattr(qs, "_native_joins", {}),
        )
        if not ok_def or base_specs is None:
            return False
        if required_attname is not None and not any(
            s.attname == required_attname for s in base_specs
        ):
            return False
    if getattr(qs, "_native_for_update", None) is not None:
        return False
    return True


def _qs_needs_rich_exec(qs: QuerySet | None, base_plan: NativeQueryPlan) -> bool:
    if qs is None:
        return False
    return bool(
        getattr(qs, "_native_select_related", ())
        or getattr(qs, "_native_deferred", (frozenset(), True)) != (frozenset(), True)
        or base_plan.has_joins()
    )


def _execute_rich_prefetch_qs(
    source_qs: QuerySet,
    exec_plan: NativeQueryPlan,
    exec_ops: tuple[Any, ...],
    db_alias: str,
    *,
    clear_ordering: bool = False,
) -> tuple[bool, list[Model]]:
    from stochelo.patch import _can_execute_plan, _clone_native_queryset

    exec_qs = _clone_native_queryset(source_qs, exec_plan, exec_ops)
    exec_qs._db = db_alias
    exec_qs._prefetch_related_lookups = ()
    exec_qs._prefetch_done = True
    if clear_ordering:
        exec_qs._native_order_explicit = True
    ok_exec, _, _ = _can_execute_plan(exec_qs)
    if not ok_exec:
        return False, []
    return True, list(exec_qs)


def _copy_prefetch_lookups(qs: QuerySet) -> tuple[Any, ...]:
    raw = getattr(qs, "_prefetch_related_lookups", ())
    if not raw:
        return ()
    return tuple(copy.copy(lkp) for lkp in raw)


def _make_cached_rev_fk_qs(
    base_qs_cls: type[QuerySet],
    source_qs: QuerySet | None,
    base_plan: NativeQueryPlan,
    base_ops: tuple[Any, ...],
    target_schema: ModelNativeSchema,
    rev: ReverseRelSpec,
    parent_obj: Model,
    parent_pk: Any,
    prepped_parent_pk: Any,
    vals: list[Model],
    db_alias: str,
    order_explicit: bool,
    preserve_qs_state: bool,
) -> QuerySet:
    from stochelo.patch import _clone_native_queryset, _init_native_qs_shell

    if parent_pk is None:
        plan = base_plan.with_empty()
        ops = base_ops + (("empty", None),)
    else:
        plan = base_plan.with_filter(
            NativeFilter.atom(rev.target_fk_col, "exact", prepped_parent_pk, None), False
        )
        ops = base_ops + (("filter", (False, (), {rev.target_fk_attname: parent_pk})),)
    if preserve_qs_state and source_qs is not None:
        qs = _clone_native_queryset(source_qs, plan, ops)
        qs._db = db_alias
        qs._hints = {"instance": parent_obj}
        qs._prefetch_related_lookups = ()
    else:
        qs = _init_native_qs_shell(
            base_qs_cls,
            target_schema,
            plan,
            ops,
            db_alias,
            hints={"instance": parent_obj},
            order_explicit=order_explicit,
        )
    qs._result_cache = vals
    qs._prefetch_done = True
    return qs


def _make_cached_m2m_qs(
    base_qs_cls: type[QuerySet],
    source_qs: QuerySet | None,
    base_plan: NativeQueryPlan,
    base_ops: tuple[Any, ...],
    target_schema: ModelNativeSchema,
    m2m: M2MRelSpec,
    parent_obj: Model,
    parent_pk: Any,
    prepped_parent_pk: Any,
    vals: list[Model],
    db_alias: str,
    order_explicit: bool,
    preserve_qs_state: bool,
) -> QuerySet:
    from stochelo.patch import _clone_native_queryset, _init_native_qs_shell

    if parent_pk is None:
        plan = base_plan.with_empty()
        ops = base_ops + (("empty", None),)
    else:
        plan = base_plan.with_filter(
            NativeFilter.atom(m2m.through_from_col, "exact", prepped_parent_pk, "__m2m__"),
            False,
        )
        ops = base_ops + (
            ("filter", (False, (), {f"{m2m.reverse_query_name}__{m2m.source_attname}": parent_pk})),
        )
    if preserve_qs_state and source_qs is not None:
        qs = _clone_native_queryset(source_qs, plan, ops)
        qs._db = db_alias
        qs._hints = {"instance": parent_obj}
        qs._prefetch_related_lookups = ()
    else:
        qs = _init_native_qs_shell(
            base_qs_cls,
            target_schema,
            plan,
            ops,
            db_alias,
            hints={"instance": parent_obj},
            order_explicit=order_explicit,
        )
    qs._result_cache = vals
    qs._prefetch_done = True
    return qs


def _ensure_prefetched_cache(obj: Model) -> dict[str, Any]:
    cache = getattr(obj, "_prefetched_objects_cache", None)
    if cache is None:
        cache = {}
        obj._prefetched_objects_cache = cache
    return cache


def _prefetch_forward_fk(
    instances: list[Model],
    cur_model: type[Model],
    fk: ForwardFkSpec,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    desc = getattr(cur_model, fk.fk_name, None)
    if (
        not isinstance(desc, ForwardManyToOneDescriptor)
        or type(desc).get_queryset is not ForwardManyToOneDescriptor.get_queryset
        or type(desc).get_prefetch_querysets is not ForwardManyToOneDescriptor.get_prefetch_querysets
    ):
        return False, [], ()

    source_qs: QuerySet | None = None
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=fk.target_attname,
            hints_instance=instances[0],
        ):
            return False, [], ()
        source_qs = custom_qs
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = _copy_prefetch_lookups(custom_qs)
    else:
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return False, [], ()
            base_plan = NativeQueryPlan(target_schema.native_schema)
            base_ops = ()
            extra_lookups = ()
        else:
            default_qs = mgr.db_manager(hints={"instance": instances[0]}).all()
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                required_attname=fk.target_attname,
                hints_instance=instances[0],
            ):
                return False, [], ()
            source_qs = default_qs
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)

    target_spec = target_schema.fields_by_column.get(fk.target_join_col)
    if target_spec is None or not _is_supported_pk_spec(target_spec):
        return False, [], ()

    # Skip DB query for instances that already have this forward FK cached (e.g. from select_related)
    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is None and custom_qs is None:
        for obj in instances:
            fc = obj._state.fields_cache
            if fk.fk_name in fc:
                cached_val = fc[fk.fk_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        uncached = instances

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        fk_val = obj.__dict__.get(fk.fk_attname)
        if fk_val is not None and fk_val not in seen_keys:
            ok_k, prepped_k = _prep_prefetch_key(target_spec, fk_val, "in")
            if not ok_k:
                return False, [], ()
            seen_keys.add(fk_val)
            unique_keys.append(fk_val)
            prepped_keys.append(prepped_k)

    by_key: dict[Any, Model] = {}
    hydrated_objs: list[Model] = []
    if unique_keys:
        in_filter = NativeFilter.atom(fk.target_join_col, "in", prepped_keys, None)
        exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
        if _qs_needs_rich_exec(source_qs, base_plan):
            assert source_qs is not None
            exec_ops = base_ops + (
                ("filter", (False, (), {f"{fk.target_attname}__in": unique_keys})),
                ("order_by", ()),
            )
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs, exec_plan, exec_ops, db_alias, clear_ordering=True
            )
            if not ok_rich:
                return False, [], ()
            for rel_obj in hydrated_objs:
                by_key[rel_obj.__dict__.get(fk.target_attname)] = rel_obj
        else:
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows = cursor.fetchall()
                bool_mask, converters = resolve_column_converters(
                    target_schema, target_schema.columns, conn
                )
                if converters:
                    rows = apply_row_converters(rows, converters, conn)
                if can_hydrate_model_natively(target_schema):
                    hydrated_objs = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        rows,
                    )
                else:
                    hydrated_objs = hydrate_models_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        rows,
                    )
                for rel_obj in hydrated_objs:
                    by_key[rel_obj.__dict__.get(fk.target_attname)] = rel_obj
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)

    for obj in uncached:
        fk_val = obj.__dict__.get(fk.fk_attname)
        target_obj = by_key.get(fk_val) if fk_val is not None else None
        if to_attr is not None:
            setattr(obj, to_attr, target_obj)
        else:
            obj._state.fields_cache[fk.fk_name] = target_obj
            if target_obj is not None and fk.reverse_cache_name is not None:
                target_obj._state.fields_cache[fk.reverse_cache_name] = obj

    return True, already_objs + hydrated_objs, extra_lookups


def _prefetch_reverse_o2o(
    instances: list[Model],
    cur_model: type[Model],
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    desc = getattr(cur_model, rev.accessor_name, None)
    if (
        not isinstance(desc, ReverseOneToOneDescriptor)
        or type(desc).get_queryset is not ReverseOneToOneDescriptor.get_queryset
        or type(desc).get_prefetch_querysets is not ReverseOneToOneDescriptor.get_prefetch_querysets
    ):
        return False, [], ()

    source_qs: QuerySet | None = None
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=rev.target_fk_attname,
            hints_instance=instances[0],
        ):
            return False, [], ()
        source_qs = custom_qs
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = _copy_prefetch_lookups(custom_qs)
    else:
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return False, [], ()
            base_plan = NativeQueryPlan(target_schema.native_schema)
            base_ops = ()
            extra_lookups = ()
        else:
            default_qs = mgr.db_manager(hints={"instance": instances[0]}).all()
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                required_attname=rev.target_fk_attname,
                hints_instance=instances[0],
            ):
                return False, [], ()
            source_qs = default_qs
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)

    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    target_fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
    if (
        src_spec is None
        or not _is_supported_pk_spec(src_spec)
        or target_fk_spec is None
        or not _is_supported_pk_spec(target_fk_spec)
    ):
        return False, [], ()

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is None and custom_qs is None:
        for obj in instances:
            fc = obj._state.fields_cache
            if rev.cache_name in fc:
                cached_val = fc[rev.cache_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        uncached = instances

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        pk_val = obj.__dict__.get(rev.source_attname)
        if pk_val is not None and pk_val not in seen_keys:
            ok_k, prepped_k = _prep_prefetch_key(target_fk_spec, pk_val, "in")
            if not ok_k:
                return False, [], ()
            seen_keys.add(pk_val)
            unique_keys.append(pk_val)
            prepped_keys.append(prepped_k)

    by_key: dict[Any, Model] = {}
    hydrated_objs: list[Model] = []
    if unique_keys:
        in_filter = NativeFilter.atom(rev.target_fk_col, "in", prepped_keys, None)
        exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
        if _qs_needs_rich_exec(source_qs, base_plan):
            assert source_qs is not None
            exec_ops = base_ops + (
                ("filter", (False, (), {f"{rev.target_fk_attname}__in": unique_keys})),
                ("order_by", ()),
            )
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs, exec_plan, exec_ops, db_alias, clear_ordering=True
            )
            if not ok_rich:
                return False, [], ()
            for child in hydrated_objs:
                by_key[child.__dict__.get(rev.target_fk_attname)] = child
        else:
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows = cursor.fetchall()
                bool_mask, converters = resolve_column_converters(
                    target_schema, target_schema.columns, conn
                )
                if converters:
                    rows = apply_row_converters(rows, converters, conn)
                if can_hydrate_model_natively(target_schema):
                    hydrated_objs = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        rows,
                    )
                else:
                    hydrated_objs = hydrate_models_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        rows,
                    )
                for child in hydrated_objs:
                    by_key[child.__dict__.get(rev.target_fk_attname)] = child
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)

    for obj in uncached:
        pk_val = obj.__dict__.get(rev.source_attname)
        child_obj = by_key.get(pk_val) if pk_val is not None else None
        if to_attr is not None:
            setattr(obj, to_attr, child_obj)
        else:
            obj._state.fields_cache[rev.cache_name] = child_obj
            if child_obj is not None:
                child_obj._state.fields_cache[rev.target_fk_name] = obj

    return True, already_objs + hydrated_objs, extra_lookups


def _prefetch_reverse_fk(
    instances: list[Model],
    cur_model: type[Model],
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    desc = getattr(cur_model, rev.accessor_name, None)
    if type(desc) is not ReverseManyToOneDescriptor:
        return False, [], ()

    source_qs: QuerySet | None = None
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=rev.target_fk_attname,
            hints_instance=instances[0],
        ):
            return False, [], ()
        source_qs = custom_qs
        base_qs_cls = custom_qs.__class__
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = _copy_prefetch_lookups(custom_qs)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        mgr = target_schema.model._default_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return False, [], ()
            base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
            base_plan = NativeQueryPlan(target_schema.native_schema)
            base_ops = ()
            extra_lookups = ()
            order_explicit = False
        else:
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                required_attname=rev.target_fk_attname,
                hints_instance=instances[0],
            ):
                return False, [], ()
            source_qs = default_qs
            base_qs_cls = default_qs.__class__
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)
            order_explicit = getattr(default_qs, "_native_order_explicit", False)

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    target_fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
    if (
        src_spec is None
        or not _is_supported_pk_spec(src_spec)
        or target_fk_spec is None
        or not _is_supported_pk_spec(target_fk_spec)
    ):
        return False, [], ()

    # Skip if already cached and no custom queryset/to_attr
    if to_attr is None and custom_qs is None:
        all_cached = True
        cached_children: list[Model] = []
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and rev.cache_name in pc:
                cached_qs = pc[rev.cache_name]
                if cached_qs._result_cache is not None:
                    cached_children.extend(cached_qs._result_cache)
                    continue
            all_cached = False
            break
        if all_cached:
            return True, cached_children, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    parent_by_key: dict[Any, Model] = {}
    non_null_count = 0
    for obj in instances:
        pk_val = obj.__dict__.get(rev.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                ok_in, prepped_in = _prep_prefetch_key(target_fk_spec, pk_val, "in")
                if not ok_in:
                    return False, [], ()
                ok_ex, prepped_ex = _prep_prefetch_key(target_fk_spec, pk_val, "exact")
                if not ok_ex:
                    return False, [], ()
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
                prepped_keys.append(prepped_in)
                prepped_exact_by_key[pk_val] = prepped_ex
                parent_by_key[pk_val] = obj

    unique_parents = len(parent_by_key) == non_null_count
    fk_col_idx = target_schema.columns.index(rev.target_fk_col)
    skip_back_link = any(
        (lkp.prefetch_through if isinstance(lkp, Prefetch) else lkp).split("__", 1)[0]
        == rev.target_fk_name
        for lkp in extra_lookups
        if isinstance(lkp, (str, Prefetch))
    )
    use_back_link = unique_parents and not skip_back_link
    needs_rich_exec = _qs_needs_rich_exec(source_qs, base_plan)

    all_children: list[Model] = []
    grouped: dict[Any, list[Model]] = {}
    if unique_keys:
        in_filter = NativeFilter.atom(rev.target_fk_col, "in", prepped_keys, None)
        exec_plan = base_plan.with_filter(in_filter, False)
        if needs_rich_exec:
            assert source_qs is not None
            exec_ops = base_ops + (
                ("filter", (False, (), {f"{rev.target_fk_attname}__in": unique_keys})),
            )
            ok_rich, all_children = _execute_rich_prefetch_qs(
                source_qs, exec_plan, exec_ops, db_alias
            )
            if not ok_rich:
                return False, [], ()
            for child in all_children:
                key = child.__dict__.get(rev.target_fk_attname)
                grouped.setdefault(key, []).append(child)
                if use_back_link and rev.target_fk_name not in child._state.fields_cache:
                    parent_obj = parent_by_key.get(key)
                    if parent_obj is not None:
                        child._state.fields_cache[rev.target_fk_name] = parent_obj
        else:
            exec_plan, _ = attach_default_ordering_joins(
                exec_plan,
                target_schema,
                getattr(source_qs, "_native_joins", {}) if source_qs is not None else {},
                bool(order_explicit),
            )
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows = cursor.fetchall()
                bool_mask, converters = resolve_column_converters(
                    target_schema, target_schema.columns, conn
                )
                if converters:
                    rows = apply_row_converters(rows, converters, conn)
                if can_hydrate_model_natively(target_schema):
                    all_children, grouped = hydrate_and_group_by_key(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        fk_col_idx,
                        rev.target_fk_name if use_back_link else None,
                        parent_by_key if use_back_link else None,
                        rows,
                    )
                else:
                    all_children = hydrate_models_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        list(bool_mask),
                        rows,
                    )
                    grouped = {}
                    for row, child in zip(rows, all_children):
                        key = row[fk_col_idx]
                        grouped.setdefault(key, []).append(child)
                        if use_back_link:
                            parent_obj = parent_by_key.get(key)
                            if parent_obj is not None:
                                child._state.fields_cache[rev.target_fk_name] = parent_obj
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)

    for obj in instances:
        pk_val = obj.__dict__.get(rev.source_attname)
        raw_vals = grouped.get(pk_val, []) if pk_val is not None else []
        vals = raw_vals if unique_parents else list(raw_vals)
        if to_attr is not None:
            setattr(obj, to_attr, vals)
        else:
            pc = _ensure_prefetched_cache(obj)
            pc[rev.cache_name] = _make_cached_rev_fk_qs(
                base_qs_cls,
                source_qs,
                base_plan,
                base_ops,
                target_schema,
                rev,
                obj,
                pk_val,
                prepped_exact_by_key.get(pk_val) if pk_val is not None else None,
                vals,
                db_alias,
                order_explicit,
                needs_rich_exec,
            )

    return True, all_children, extra_lookups


def _prefetch_m2m(
    instances: list[Model],
    cur_model: type[Model],
    m2m: M2MRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    if to_attr is None and m2m.reverse_query_name is None:
        return False, [], ()

    desc = getattr(cur_model, m2m.accessor_name, None)
    if type(desc) is not ManyToManyDescriptor:
        return False, [], ()

    source_qs: QuerySet | None = None
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_deferred=True,
            hints_instance=instances[0],
        ):
            return False, [], ()
        source_qs = custom_qs
        base_qs_cls = custom_qs.__class__
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = _copy_prefetch_lookups(custom_qs)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        mgr = target_schema.model._default_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return False, [], ()
            base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
            base_plan = NativeQueryPlan(target_schema.native_schema)
            base_ops = ()
            extra_lookups = ()
            order_explicit = False
        else:
            if (
                not instances[0]._is_pk_set()
                or instances[0].__dict__.get(m2m.source_attname) is None
            ):
                return False, [], ()
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_deferred=True,
                hints_instance=instances[0],
            ):
                return False, [], ()
            source_qs = default_qs
            base_qs_cls = default_qs.__class__
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)
            order_explicit = getattr(default_qs, "_native_order_explicit", False)

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    src_spec = cur_schema.fields_by_column.get(m2m.source_col)
    if src_spec is None or not _is_supported_pk_spec(src_spec):
        return False, [], ()

    if to_attr is None and custom_qs is None:
        all_cached = True
        cached_targets: list[Model] = []
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and m2m.cache_name in pc:
                cached_qs = pc[m2m.cache_name]
                if cached_qs._result_cache is not None:
                    cached_targets.extend(cached_qs._result_cache)
                    continue
            all_cached = False
            break
        if all_cached:
            return True, cached_targets, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    non_null_count = 0
    for obj in instances:
        pk_val = obj.__dict__.get(m2m.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                ok_in, prepped_in = _prep_prefetch_key(src_spec, pk_val, "in")
                if not ok_in:
                    return False, [], ()
                ok_ex, prepped_ex = _prep_prefetch_key(src_spec, pk_val, "exact")
                if not ok_ex:
                    return False, [], ()
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
                prepped_keys.append(prepped_in)
                prepped_exact_by_key[pk_val] = prepped_ex
    unique_parents = len(unique_keys) == non_null_count

    joined_plan = base_plan.with_join(
        "__m2m__",
        m2m.target_pk_col,
        m2m.through_table,
        m2m.through_to_col,
        False,
        [(m2m.through_from_col, False), (m2m.through_to_col, False)],
        None,
    )

    m2m_deferred = (
        getattr(source_qs, "_native_deferred", (frozenset(), True))
        if source_qs is not None
        else (frozenset(), True)
    )
    has_m2m_deferred = m2m_deferred != (frozenset(), True)
    if has_m2m_deferred:
        from stochelo.patch import _resolve_deferred_projection

        ok_def, target_specs, _ = _resolve_deferred_projection(
            target_schema, m2m_deferred, (), {}
        )
        if not ok_def or target_specs is None:
            return False, [], ()
        target_cols = tuple(s.column for s in target_specs)
        target_attnames = tuple(s.attname for s in target_specs)
    else:
        target_cols = target_schema.columns
        target_attnames = target_schema.attnames

    all_targets: list[Model] = []
    grouped: dict[Any, list[Model]] = {}
    if unique_keys:
        select_cols = [(None, col) for col in target_cols] + [
            ("__m2m__", m2m.through_from_col)
        ]
        in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, "__m2m__")
        exec_plan = joined_plan.with_select_columns(select_cols).with_filter(in_filter, False)
        exec_plan, _ = attach_default_ordering_joins(
            exec_plan,
            target_schema,
            getattr(source_qs, "_native_joins", {}) if source_qs is not None else {},
            bool(order_explicit),
        )
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
        if not is_empty:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            key_col_idx = len(target_cols)
            bool_mask, base_converters = resolve_column_converters(
                target_schema, target_cols, conn
            )
            converters = base_converters
            if not _is_fast_pk_spec(src_spec):
                _, src_conv_entry = resolve_field_converter(cur_schema, m2m.source_col, conn)
                if src_conv_entry is not None:
                    converters = list(base_converters) + [
                        (key_col_idx, src_conv_entry[0], src_conv_entry[1])
                    ]
            if converters:
                rows = apply_row_converters(rows, converters, conn)
            if can_hydrate_model_natively(target_schema):
                all_targets, grouped = hydrate_and_group_by_key(
                    target_schema.model,
                    ModelState,
                    db_alias,
                    target_attnames,
                    list(bool_mask),
                    key_col_idx,
                    None,
                    None,
                    rows,
                )
            else:
                all_targets = hydrate_models_from_db(
                    target_schema.model,
                    db_alias,
                    target_attnames,
                    list(bool_mask),
                    rows,
                )
                grouped = {}
                for row, child in zip(rows, all_targets):
                    grouped.setdefault(row[key_col_idx], []).append(child)
            record_native_execution(empty_short_circuit=False)
        else:
            record_native_execution(empty_short_circuit=True)

    for obj in instances:
        pk_val = obj.__dict__.get(m2m.source_attname)
        raw_vals = grouped.get(pk_val, []) if pk_val is not None else []
        vals = raw_vals if unique_parents else list(raw_vals)
        if to_attr is not None:
            setattr(obj, to_attr, vals)
        else:
            pc = _ensure_prefetched_cache(obj)
            pc[m2m.cache_name] = _make_cached_m2m_qs(
                base_qs_cls,
                source_qs,
                joined_plan,
                base_ops,
                target_schema,
                m2m,
                obj,
                pk_val,
                prepped_exact_by_key.get(pk_val) if pk_val is not None else None,
                vals,
                db_alias,
                order_explicit,
                has_m2m_deferred,
            )

    return True, all_targets, extra_lookups


def _has_conflicting_or_duplicate_lookups(lookups: tuple[Any, ...]) -> bool:
    seen_prefixes: set[str] = set()
    seen_custom: set[str] = set()
    seen_to_attrs: set[tuple[str, str]] = set()
    for lkp in lookups:
        if isinstance(lkp, Prefetch):
            path = lkp.prefetch_through
            qs = lkp.queryset
            to_attr = lkp.to_attr
            prefetch_to = lkp.prefetch_to
        elif isinstance(lkp, str):
            path = lkp
            qs = None
            to_attr = None
            prefetch_to = lkp
        else:
            return True
        if not path:
            return True

        parts = path.split("__")
        prefixes = ["__".join(parts[: i + 1]) for i in range(len(parts))]

        if qs is not None:
            if path in seen_prefixes or path in seen_custom:
                return True
            seen_custom.add(path)
        else:
            if any(p in seen_custom for p in prefixes):
                return True

        if to_attr is not None:
            parent_prefix = path.rsplit("__", 1)[0] if "__" in path else ""
            key = (parent_prefix, to_attr)
            if key in seen_to_attrs:
                return True
            seen_to_attrs.add(key)

        if prefetch_to != path and prefetch_to in seen_prefixes:
            return True

        seen_prefixes.update(prefixes)
        seen_prefixes.add(prefetch_to)
    return False


def run_native_prefetch_related(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    *,
    _followed_auto: frozenset[tuple[type[Model], str]] | None = None,
) -> None:
    if not instances or not lookups:
        return

    if sql.Query.add_q is not _ORIG_QUERY_ADD_Q:
        record_fallback_execution("direct_query_access")
        prefetch_related_objects(instances, *lookups)
        return

    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        record_fallback_execution("unsupported_vendor")
        prefetch_related_objects(instances, *lookups)
        return

    if _has_conflicting_or_duplicate_lookups(lookups):
        record_fallback_execution("has_joins_or_relations")
        prefetch_related_objects(instances, *lookups)
        return

    fallback_lookups: list[Any] = []

    for lookup in lookups:
        if isinstance(lookup, Prefetch):
            through = lookup.prefetch_through
            custom_qs = lookup.queryset
            leaf_to_attr = lookup.to_attr
        elif isinstance(lookup, str):
            through = lookup
            custom_qs = None
            leaf_to_attr = None
        else:
            fallback_lookups.append(lookup)
            continue

        parts = through.split("__")
        level_instances: list[Model] = instances
        handled = True
        deferred_extra: list[tuple[list[Model], tuple[Any, ...], tuple[type[Model], str]]] = []

        for idx, attr_name in enumerate(parts):
            if not level_instances:
                break
            cur_model = type(level_instances[0])
            if not issubclass(cur_model, Model) or any(type(o) is not cur_model for o in level_instances):
                handled = False
                break
            cur_schema = get_native_schema(cur_model)
            if cur_schema is None or cur_schema.is_mti:
                handled = False
                break

            is_leaf = idx == len(parts) - 1
            cur_to_attr = leaf_to_attr if is_leaf else None
            cur_custom_qs = custom_qs if is_leaf else None

            if cur_to_attr is not None:
                try:
                    cur_model._meta.get_field(cur_to_attr)
                    # Conflict with model field -> fallback so Django raises exact ValueError
                    handled = False
                    break
                except Exception:
                    pass

            edge_key = (cur_model, attr_name)

            fk = cur_schema.forward_fks_by_name.get(attr_name)
            if fk is not None:
                target_schema = get_native_schema(fk.target_model)
                if target_schema is None or target_schema.is_mti:
                    handled = False
                    break
                ok, next_objs, extra_lkps = _prefetch_forward_fk(
                    level_instances,
                    cur_model,
                    fk,
                    target_schema,
                    db_alias,
                    conn,
                    cur_custom_qs,
                    cur_to_attr,
                )
                if not ok:
                    handled = False
                    break
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key))
                level_instances = next_objs
                continue

            rev = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
            if rev is not None:
                target_schema = get_native_schema(rev.target_model)
                if target_schema is None or target_schema.is_mti:
                    handled = False
                    break
                if rev.is_one_to_one:
                    ok, next_objs, extra_lkps = _prefetch_reverse_o2o(
                        level_instances,
                        cur_model,
                        rev,
                        cur_schema,
                        target_schema,
                        db_alias,
                        conn,
                        cur_custom_qs,
                        cur_to_attr,
                    )
                else:
                    ok, next_objs, extra_lkps = _prefetch_reverse_fk(
                        level_instances,
                        cur_model,
                        rev,
                        cur_schema,
                        target_schema,
                        db_alias,
                        conn,
                        cur_custom_qs,
                        cur_to_attr,
                    )
                if not ok:
                    handled = False
                    break
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key))
                level_instances = next_objs
                continue

            m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
            if m2m is not None and m2m.is_auto_created:
                target_schema = get_native_schema(m2m.target_model)
                if target_schema is None or target_schema.is_mti:
                    handled = False
                    break
                ok, next_objs, extra_lkps = _prefetch_m2m(
                    level_instances,
                    cur_model,
                    m2m,
                    cur_schema,
                    target_schema,
                    db_alias,
                    conn,
                    cur_custom_qs,
                    cur_to_attr,
                )
                if not ok:
                    handled = False
                    break
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key))
                level_instances = next_objs
                continue

            handled = False
            break

        if handled:
            for e_objs, e_lkps, e_key in deferred_extra:
                next_followed = (frozenset() if _followed_auto is None else _followed_auto) | {
                    e_key
                }
                run_native_prefetch_related(
                    e_objs, e_lkps, db_alias, _followed_auto=next_followed
                )
        else:
            fallback_lookups.append(lookup)

    if fallback_lookups:
        record_fallback_execution("has_joins_or_relations")
        prefetch_related_objects(instances, *fallback_lookups)
