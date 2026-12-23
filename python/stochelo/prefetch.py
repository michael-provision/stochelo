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
from django.db.models.query import (
    ModelIterable,
    Prefetch,
    QuerySet,
    prefetch_related_objects as _ORIG_PREFETCH_RELATED_OBJECTS,
)
from django.utils.functional import cached_property

_ORIG_QUERY_ADD_Q = sql.Query.add_q

from stochelo import shadow as _shadow
from stochelo.oplog import _OPS_EMPTY, _push_op
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query
from stochelo._native import (
    NativeFilter,
    NativeQueryPlan,
    hydrate_and_group_by_key,
    hydrate_models,
    hydrate_models_with_relations,
)
from stochelo.bridge import (
    _prep_scalar_value,
    apply_row_coercions,
    apply_row_converters,
    attach_default_ordering_joins,
    resolve_db_params,
)
from stochelo.coverage_ext import make_initial_plan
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
    logical_parent_join_key,
    resolve_colref_converters,
    resolve_column_converters,
    resolve_field_converter,
    resolve_mti_join_key,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution
from stochelo.wire import (
    _field_hybrid_wire_coercion,
    _get_model_wire_meta_hybrid,
    _hydrate_wire_rows_from_db,
    _wire_tz_cache_key,
    can_pipeline_pg_batch,
    try_execute_wire_pipelined_batch,
    try_execute_wire_plan_models,
)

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


def _get_instance_attr_val(obj: Model, attname: str) -> Any:
    inst_dict = obj.__dict__
    if attname in inst_dict:
        return inst_dict[attname]
    return getattr(obj, attname)


def _is_to_attr_fetched(model_cls: type[Model], to_attr: str, obj: Model) -> bool:
    if isinstance(getattr(model_cls, to_attr, None), cached_property):
        return to_attr in obj.__dict__
    return hasattr(obj, to_attr)


def _augment_deferred_for_required_attname(
    target_schema: ModelNativeSchema,
    deferred: tuple[frozenset[str], bool],
    required_attname: str | None,
) -> tuple[frozenset[str], bool]:
    fields_set, is_defer = deferred
    if not fields_set or required_attname is None:
        return deferred
    req_spec = target_schema.fields_by_lookup_name.get(required_attname)
    if req_spec is None:
        return deferred
    if is_defer:
        drop_names = {req_spec.attname, req_spec.name}
        if req_spec.attname == target_schema.pk_spec.attname:
            drop_names.add("pk")
        return (fields_set - drop_names, True)
    return (fields_set | {req_spec.attname}, False)


def _maybe_recover_prefetch_qs(qs: QuerySet) -> QuerySet:
    if getattr(qs, "_native_plan", None) is None and getattr(qs, "_query", None) is not None:
        from stochelo.query_recovery import can_recover_queryset

        if can_recover_queryset(qs, allow_cached=True) is not None:
            recovered = qs._clone()
            if getattr(recovered, "_native_plan", None) is not None:
                return recovered
    return qs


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
    for_m2m: bool = False,
) -> bool:
    target_model = target_schema.model
    if not isinstance(qs, QuerySet) or qs.model is not target_model:
        return False
    if qs._iterable_class is not ModelIterable:
        return False
    if not _is_standard_qs_subclass(type(qs)):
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
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)
    if has_non_shadow_query(qs):
        return False
    plan = getattr(qs, "_native_plan", None)
    if plan is None:
        return False
    if getattr(qs, "_native_has_outer_ref", False):
        return False
    if plan.is_sliced() or plan.has_distinct_on() or plan.has_qualify():
        return False
    if plan.has_joins() and not allow_joins:
        return False
    annotations = getattr(qs, "_native_annotations", None) or {}
    selected_annotations = {k: v for k, v in annotations.items() if v.selected} if annotations else {}
    has_expr_order = bool(getattr(qs, "_native_has_expr_order", False))
    if plan.is_distinct() and (selected_annotations or has_expr_order):
        return False
    if getattr(qs, "_native_state_mask", 0) & 64:
        has_win, has_excl, has_bounded = plan.window_feature_flags()
        if annotations:
            for ann in annotations.values():
                sc = ann.scalar
                if sc is not None and sc.contains_window:
                    has_win = True
                    if sc.has_frame_exclusion:
                        has_excl = True
                    if sc.has_bounded_value_range:
                        has_bounded = True
        if has_win:
            if for_m2m:
                return False
            conn = connections[db_alias]
            if not conn.features.supports_over_clause:
                return False
            if has_excl and not conn.features.supports_frame_exclusion:
                return False
            if has_bounded and conn.features.only_supports_unbounded_with_preceding_and_following:
                return False
    if for_m2m and plan.has_group_by():
        gb_items = getattr(qs, "_native_group_by", ())
        if not gb_items or any(k != "col" for k, _ in gb_items):
            return False
    select_related_keys = getattr(qs, "_native_select_related", ())
    if select_related_keys and not allow_select_related:
        return False
    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    is_deferred_active = bool(deferred[0])
    joins_by_key = getattr(qs, "_native_joins", {})
    from stochelo.patch import _resolve_deferred_projection

    if is_deferred_active:
        if not allow_deferred:
            return False
        ok_def, base_specs, rel_specs_by_key = _resolve_deferred_projection(
            target_schema,
            deferred,
            select_related_keys,
            joins_by_key,
        )
        if not ok_def or base_specs is None or rel_specs_by_key is None:
            return False
        if required_attname is not None and not any(
            s.attname == required_attname for s in base_specs
        ):
            aug_deferred = _augment_deferred_for_required_attname(
                target_schema, deferred, required_attname
            )
            ok_aug, aug_base_specs, aug_rel_specs = _resolve_deferred_projection(
                target_schema,
                aug_deferred,
                select_related_keys,
                joins_by_key,
            )
            if (
                not ok_aug
                or aug_base_specs is None
                or aug_rel_specs is None
                or not any(s.attname == required_attname for s in aug_base_specs)
            ):
                return False
            base_specs = aug_base_specs
            rel_specs_by_key = aug_rel_specs
    else:
        base_specs = target_schema.concrete_fields
        rel_specs_by_key = (
            {jk: joins_by_key[jk].target_schema.concrete_fields for jk in select_related_keys}
            if select_related_keys
            else {}
        )
    if plan.is_distinct():
        selected_set = {(s.parent_join_key, s.column) for s in base_specs}
        for jk in select_related_keys:
            for t_spec in rel_specs_by_key[jk]:
                selected_set.add((resolve_mti_join_key(jk, t_spec.parent_join_key), t_spec.column))
        if any(ref not in selected_set for ref in plan.effective_order_refs()):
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
        or getattr(qs, "_native_annotations", None)
        or getattr(qs, "_native_has_expr_order", False)
        or base_plan.has_joins()
        or base_plan.has_group_by()
        or base_plan.is_distinct()
    )


def _execute_rich_prefetch_qs(
    source_qs: QuerySet,
    exec_plan: NativeQueryPlan,
    exec_ops: Any,
    db_alias: str,
    *,
    clear_ordering: bool = False,
    required_attname: str | None = None,
) -> tuple[bool, list[Model]]:
    from stochelo.patch import _can_execute_plan, _clone_native_queryset

    exec_qs = _clone_native_queryset(source_qs, exec_plan, exec_ops)
    exec_qs._db = db_alias
    exec_qs._prefetch_related_lookups = ()
    exec_qs._prefetch_done = True
    if clear_ordering:
        exec_qs._native_order_explicit = True
        exec_qs._native_has_expr_order = False
    if required_attname is not None and exec_qs._native_deferred[0]:
        exec_qs._native_deferred = _augment_deferred_for_required_attname(
            exec_qs._native_schema, exec_qs._native_deferred, required_attname
        )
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
    base_ops: Any,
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
        ops = _push_op(base_ops, "empty", None)
    else:
        fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
        fk_parent_jk = fk_spec.parent_join_key if fk_spec is not None else None
        plan = base_plan.with_filter(
            NativeFilter.atom(rev.target_fk_col, "exact", prepped_parent_pk, fk_parent_jk), False
        )
        ops = _push_op(base_ops, "filter", (False, (), {rev.target_fk_attname: parent_pk}))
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
    base_ops: Any,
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
        ops = _push_op(base_ops, "empty", None)
    else:
        plan = base_plan.with_filter(
            NativeFilter.atom(m2m.through_from_col, "exact", prepped_parent_pk, "__m2m__"),
            False,
        )
        ops = _push_op(
            base_ops,
            "filter",
            (False, (), {f"{m2m.reverse_query_name}__{m2m.source_attname}": parent_pk}),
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
    base_joins: dict[str, Any] = {}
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
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
        else:
            default_qs = _maybe_recover_prefetch_qs(
                mgr.db_manager(hints={"instance": instances[0]}).all()
            )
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

    # Skip DB query for instances that already have this forward FK or to_attr cached
    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            fc = obj._state.fields_cache
            if fk.fk_name in fc:
                cached_val = fc[fk.fk_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        fk_val = _get_instance_attr_val(obj, fk.fk_attname)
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
        in_filter = NativeFilter.atom(
            fk.target_join_col, "in", prepped_keys, target_spec.parent_join_key
        )
        exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
        if _qs_needs_rich_exec(source_qs, base_plan):
            assert source_qs is not None
            exec_ops = _push_op(
                _push_op(base_ops, "filter", (False, (), {f"{fk.target_attname}__in": unique_keys})),
                "order_by",
                (),
            )
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                db_alias,
                clear_ordering=True,
                required_attname=fk.target_attname,
            )
            if not ok_rich:
                return False, [], ()
            for rel_obj in hydrated_objs:
                by_key.setdefault(rel_obj.__dict__.get(fk.target_attname), rel_obj)
        else:
            wire_ok, wire_objs = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan
            )
            if wire_ok and wire_objs is not None:
                hydrated_objs = wire_objs
                for rel_obj in hydrated_objs:
                    by_key.setdefault(rel_obj.__dict__.get(fk.target_attname), rel_obj)
                record_native_execution(
                    empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_str, resolve_db_params(params, conn))
                        rows = cursor.fetchall()
                    bool_mask, converters = (
                        resolve_colref_converters(
                            target_schema, target_schema.select_refs, base_joins, conn
                        )
                        if target_schema.is_mti
                        else resolve_column_converters(target_schema, target_schema.columns, conn)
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
                        by_key.setdefault(rel_obj.__dict__.get(fk.target_attname), rel_obj)
                    record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    for obj in uncached:
        fk_val = _get_instance_attr_val(obj, fk.fk_attname)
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
    base_joins: dict[str, Any] = {}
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
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
        else:
            default_qs = _maybe_recover_prefetch_qs(
                mgr.db_manager(hints={"instance": instances[0]}).all()
            )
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
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            fc = obj._state.fields_cache
            if rev.cache_name in fc:
                cached_val = fc[rev.cache_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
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
        in_filter = NativeFilter.atom(
            rev.target_fk_col, "in", prepped_keys, target_fk_spec.parent_join_key
        )
        exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
        if _qs_needs_rich_exec(source_qs, base_plan):
            assert source_qs is not None
            exec_ops = _push_op(
                _push_op(base_ops, "filter", (False, (), {f"{rev.target_fk_attname}__in": unique_keys})),
                "order_by",
                (),
            )
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                db_alias,
                clear_ordering=True,
                required_attname=rev.target_fk_attname,
            )
            if not ok_rich:
                return False, [], ()
            for child in hydrated_objs:
                by_key.setdefault(child.__dict__.get(rev.target_fk_attname), child)
        else:
            wire_ok, wire_objs = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan
            )
            if wire_ok and wire_objs is not None:
                hydrated_objs = wire_objs
                for child in hydrated_objs:
                    by_key.setdefault(child.__dict__.get(rev.target_fk_attname), child)
                record_native_execution(
                    empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_str, resolve_db_params(params, conn))
                        rows = cursor.fetchall()
                    bool_mask, converters = (
                        resolve_colref_converters(
                            target_schema, target_schema.select_refs, base_joins, conn
                        )
                        if target_schema.is_mti
                        else resolve_column_converters(target_schema, target_schema.columns, conn)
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
                        by_key.setdefault(child.__dict__.get(rev.target_fk_attname), child)
                    record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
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
    base_joins: dict[str, Any] = {}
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
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
            order_explicit = False
        else:
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            default_qs = _maybe_recover_prefetch_qs(default_qs)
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

    # Skip already-cached instances (for both default cache and to_attr, matching Django)
    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if isinstance(cached_val, list):
                    already_objs.extend(cached_val)
                elif cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and rev.cache_name in pc:
                cached_qs = pc[rev.cache_name]
                if cached_qs._result_cache is not None:
                    already_objs.extend(cached_qs._result_cache)
                else:
                    already_objs.extend(list(cached_qs))
            else:
                uncached.append(obj)

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    parent_by_key: dict[Any, Model] = {}
    non_null_count = 0
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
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
        in_filter = NativeFilter.atom(
            rev.target_fk_col, "in", prepped_keys, target_fk_spec.parent_join_key
        )
        exec_plan = base_plan.with_filter(in_filter, False)
        if needs_rich_exec:
            assert source_qs is not None
            exec_ops = _push_op(
                base_ops,
                "filter",
                (False, (), {f"{rev.target_fk_attname}__in": unique_keys}),
            )
            ok_rich, all_children = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                db_alias,
                required_attname=rev.target_fk_attname,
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
                getattr(source_qs, "_native_joins", {}) if source_qs is not None else base_joins,
                bool(order_explicit),
                getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
            )
            wire_ok, wire_children = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan
            )
            if wire_ok and wire_children is not None:
                all_children = wire_children
                fk_att = rev.target_fk_attname
                for child in all_children:
                    key = child.__dict__.get(fk_att)
                    grouped.setdefault(key, []).append(child)
                    if use_back_link:
                        parent_obj = parent_by_key.get(key)
                        if parent_obj is not None:
                            child._state.fields_cache[rev.target_fk_name] = parent_obj
                record_native_execution(
                    empty_short_circuit=(not all_children and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_str, resolve_db_params(params, conn))
                        rows = cursor.fetchall()
                    bool_mask, converters = (
                        resolve_colref_converters(
                            target_schema, target_schema.select_refs, base_joins, conn
                        )
                        if target_schema.is_mti
                        else resolve_column_converters(target_schema, target_schema.columns, conn)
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

    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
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

    return True, already_objs + all_children, extra_lookups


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
    base_joins: dict[str, Any] = {}
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            hints_instance=instances[0],
            for_m2m=True,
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
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
            order_explicit = False
        else:
            if (
                not instances[0]._is_pk_set()
                or _get_instance_attr_val(instances[0], m2m.source_attname) is None
            ):
                return False, [], ()
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            default_qs = _maybe_recover_prefetch_qs(default_qs)
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                hints_instance=instances[0],
                for_m2m=True,
            ):
                return False, [], ()
            source_qs = default_qs
            base_qs_cls = default_qs.__class__
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)
            order_explicit = getattr(default_qs, "_native_order_explicit", False)

    if target_schema.has_unsupported_default_ordering and not order_explicit and not base_plan.has_group_by():
        return False, [], ()
    src_spec = cur_schema.fields_by_column.get(m2m.source_col)
    if src_spec is None or not _is_supported_pk_spec(src_spec):
        return False, [], ()
    target_pk_spec = target_schema.fields_by_column.get(m2m.target_pk_col)
    if target_pk_spec is None:
        return False, [], ()

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if isinstance(cached_val, list):
                    already_objs.extend(cached_val)
                elif cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and m2m.cache_name in pc:
                cached_qs = pc[m2m.cache_name]
                if cached_qs._result_cache is not None:
                    already_objs.extend(cached_qs._result_cache)
                else:
                    already_objs.extend(list(cached_qs))
            else:
                uncached.append(obj)

    if not uncached:
        return True, already_objs, extra_lookups

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    non_null_count = 0
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, m2m.source_attname)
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
        target_pk_spec.parent_join_key,
    )

    m2m_deferred = (
        getattr(source_qs, "_native_deferred", (frozenset(), True))
        if source_qs is not None
        else (frozenset(), True)
    )
    has_m2m_deferred = bool(m2m_deferred[0])
    select_related_keys = (
        getattr(source_qs, "_native_select_related", ()) if source_qs is not None else ()
    )
    joins_by_key = (
        dict(getattr(source_qs, "_native_joins", {}))
        if source_qs is not None
        else dict(base_joins)
    )
    if source_qs is not None:
        if any(
            edge.target_schema.table == m2m.through_table
            for edge in joins_by_key.values()
        ):
            return False, [], ()
        if base_plan.has_group_by() and not m2m.through_model._meta.auto_created:
            return False, [], ()
    annotations = (
        getattr(source_qs, "_native_annotations", None) if source_qs is not None else None
    ) or {}
    selected_annotations = {k: v for k, v in annotations.items() if v.selected} if annotations else {}
    needs_m2m_rich = bool(
        select_related_keys
        or selected_annotations
        or base_plan.has_group_by()
        or base_plan.has_joins()
        or base_plan.is_distinct()
        or (source_qs is not None and getattr(source_qs, "_native_has_expr_order", False))
    )

    from stochelo.patch import (
        _resolve_deferred_projection,
        _resolve_items_converters,
        _to_rust_select_items,
    )

    ok_def, target_specs, rel_specs_by_key = _resolve_deferred_projection(
        target_schema, m2m_deferred, select_related_keys, joins_by_key
    )
    if not ok_def or target_specs is None or rel_specs_by_key is None:
        return False, [], ()

    all_targets: list[Model] = []
    grouped: dict[Any, list[Model]] = {}
    if unique_keys:
        in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, "__m2m__")
        if needs_m2m_rich:
            model_items: list[tuple[str, Any]] = [
                ("col", (spec.parent_join_key, spec.column)) for spec in target_specs
            ]
            ann_names_list: list[str] = []
            for alias, ann in selected_annotations.items():
                ann_names_list.append(alias)
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            ann_aliases = tuple(ann_names_list)

            rel_offsets: list[tuple[str, Any, int, int | None, tuple[Any, ...]]] = []
            key_to_rel_idx: dict[str, int] = {}
            extra_group_cols: list[tuple[str | None, str]] = []
            for idx, join_key in enumerate(select_related_keys):
                edge = joins_by_key[join_key]
                key_to_rel_idx[join_key] = idx
                logical_pjk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
                parent_rel_idx = (
                    None
                    if logical_pjk is None
                    else key_to_rel_idx.get(logical_pjk)
                )
                col_start = len(model_items)
                t_specs = rel_specs_by_key[join_key]
                rel_offsets.append((join_key, edge, col_start, parent_rel_idx, t_specs))
                for t_spec in t_specs:
                    eff_col_jk = resolve_mti_join_key(join_key, t_spec.parent_join_key)
                    model_items.append(("col", (eff_col_jk, t_spec.column)))
                    if base_plan.has_group_by():
                        extra_group_cols.append((eff_col_jk, t_spec.column))

            key_col_idx = len(model_items)
            model_items.append(("col", ("__m2m__", m2m.through_from_col)))
            exec_items = tuple(model_items)
            exec_plan = joined_plan.with_select_items(_to_rust_select_items(exec_items)).with_filter(
                in_filter, False
            )
            if base_plan.has_group_by():
                assert source_qs is not None
                base_group = [
                    p for k, p in getattr(source_qs, "_native_group_by", ()) if k == "col"
                ]
                seen_grp = set(base_group)
                for ref in extra_group_cols:
                    if ref not in seen_grp:
                        seen_grp.add(ref)
                        base_group.append(ref)
                m2m_key_ref = ("__m2m__", m2m.through_from_col)
                if m2m_key_ref not in seen_grp:
                    base_group.append(m2m_key_ref)
                exec_plan = exec_plan.with_group_by(base_group)
                src_ord_joins = (
                    getattr(source_qs, "_native_order_joins", None)
                    if source_qs is not None
                    else None
                )
                if order_explicit and src_ord_joins:
                    exec_plan, joins_by_key = attach_default_ordering_joins(
                        exec_plan, target_schema, joins_by_key, True, src_ord_joins
                    )
            else:
                exec_plan, joins_by_key = attach_default_ordering_joins(
                    exec_plan,
                    target_schema,
                    joins_by_key,
                    bool(order_explicit),
                    getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
                )
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows = cursor.fetchall()
                bool_mask, base_converters, coercions = _resolve_items_converters(
                    target_schema, exec_items[:-1], joins_by_key, conn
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
                if coercions:
                    rows = apply_row_coercions(rows, coercions, conn.vendor == "sqlite", conn=conn)

                base_field_attnames = (
                    tuple(s.attname for s in target_specs)
                    if has_m2m_deferred
                    else target_schema.attnames
                )
                base_attnames = (
                    base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
                )
                rel_payload: list[Any] = []
                base_bool: list[bool] = bool_mask
                if rel_offsets:
                    base_len = len(base_attnames)
                    base_bool = bool_mask[:base_len]
                    for _, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
                        t_schema = edge.target_schema
                        t_len = len(t_specs)
                        t_bool = bool_mask[col_start : col_start + t_len]
                        t_attnames = tuple(s.attname for s in t_specs)
                        t_pk_idx = next(
                            i for i, s in enumerate(t_specs) if s.attname == t_schema.pk_spec.attname
                        )
                        rel_payload.append(
                            (
                                edge.cache_name,
                                t_schema.model,
                                t_attnames,
                                t_bool,
                                col_start,
                                col_start + t_pk_idx,
                                edge.reverse_cache_name,
                                parent_rel_idx,
                            )
                        )
                use_rust_hydrate = can_hydrate_model_natively(target_schema) and (
                    not select_related_keys
                    or all(
                        can_hydrate_model_natively(joins_by_key[jk].target_schema)
                        for jk in select_related_keys
                    )
                )
                if not use_rust_hydrate:
                    all_targets = hydrate_models_from_db(
                        target_schema.model,
                        db_alias,
                        base_field_attnames,
                        bool_mask,
                        rows,
                        ann_aliases=ann_aliases,
                        rel_payload=rel_payload if rel_payload else None,
                    )
                elif rel_payload:
                    all_targets = hydrate_models_with_relations(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        base_attnames,
                        base_bool,
                        rel_payload,
                        rows,
                    )
                else:
                    all_targets = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        base_attnames,
                        bool_mask,
                        rows,
                    )
                for row, child in zip(rows, all_targets):
                    grouped.setdefault(row[key_col_idx], []).append(child)
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)
        else:
            if has_m2m_deferred:
                target_cols = tuple(s.column for s in target_specs)
                target_attnames = tuple(s.attname for s in target_specs)
                select_cols = [(s.parent_join_key, s.column) for s in target_specs] + [
                    ("__m2m__", m2m.through_from_col)
                ]
            else:
                target_cols = target_schema.columns
                target_attnames = target_schema.attnames
                select_cols = list(target_schema.select_refs) + [
                    ("__m2m__", m2m.through_from_col)
                ]
            exec_plan = joined_plan.with_select_columns(select_cols).with_filter(in_filter, False)
            exec_plan, _ = attach_default_ordering_joins(
                exec_plan,
                target_schema,
                joins_by_key,
                bool(order_explicit),
                getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
            )
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(params, conn))
                    rows = cursor.fetchall()
                key_col_idx = len(target_cols)
                bool_mask, base_converters = (
                    resolve_colref_converters(
                        target_schema,
                        [(s.parent_join_key, s.column) for s in target_specs]
                        if has_m2m_deferred
                        else target_schema.select_refs,
                        joins_by_key,
                        conn,
                    )
                    if target_schema.is_mti
                    else resolve_column_converters(target_schema, target_cols, conn)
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

    preserve_m2m_state = has_m2m_deferred or needs_m2m_rich
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, m2m.source_attname)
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
                preserve_m2m_state,
            )

    return True, already_objs + all_targets, extra_lookups


def _has_conflicting_or_duplicate_lookups(lookups: tuple[Any, ...]) -> bool:
    seen_to_prefixes: set[str] = set()
    for lkp in lookups:
        if isinstance(lkp, Prefetch):
            path = lkp.prefetch_through
            qs = lkp.queryset
            prefetch_to = lkp.prefetch_to
        elif isinstance(lkp, str):
            path = lkp
            qs = None
            prefetch_to = lkp
        else:
            return True
        if not path or not prefetch_to:
            return True

        to_parts = prefetch_to.split("__")
        to_prefixes = ["__".join(to_parts[: i + 1]) for i in range(len(to_parts))]

        if qs is not None and prefetch_to in seen_to_prefixes:
            return True

        seen_to_prefixes.update(to_prefixes)
    return False


def _matches_failed_prefix(path: str, failed_prefixes: set[str]) -> bool:
    for prefix in failed_prefixes:
        if path == prefix or path.startswith(prefix + "__"):
            return True
    return False


def _prepare_pipelined_forward_fk(
    instances: list[Model],
    cur_model: type[Model],
    fk: ForwardFkSpec,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
    cur_full_to: str,
    edge_key: tuple[type[Model], str],
    lookup_idx: int,
    is_leaf: bool,
) -> dict[str, Any] | None:
    if target_schema.is_mti:
        return None
    desc = getattr(cur_model, fk.fk_name, None)
    if (
        not isinstance(desc, ForwardManyToOneDescriptor)
        or type(desc).get_queryset is not ForwardManyToOneDescriptor.get_queryset
        or type(desc).get_prefetch_querysets is not ForwardManyToOneDescriptor.get_prefetch_querysets
    ):
        return None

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
            return None
        source_qs = custom_qs
        base_plan = custom_qs._native_plan
        extra_lookups = _copy_prefetch_lookups(custom_qs)
    else:
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return None
            base_plan, _ = make_initial_plan(target_schema)
            extra_lookups = ()
        else:
            default_qs = _maybe_recover_prefetch_qs(
                mgr.db_manager(hints={"instance": instances[0]}).all()
            )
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
                return None
            source_qs = default_qs
            base_plan = default_qs._native_plan
            extra_lookups = _copy_prefetch_lookups(default_qs)

    if _qs_needs_rich_exec(source_qs, base_plan):
        return None
    target_spec = target_schema.fields_by_column.get(fk.target_join_col)
    if target_spec is None or not _is_supported_pk_spec(target_spec):
        return None

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            fc = obj._state.fields_cache
            if fk.fk_name in fc:
                cached_val = fc[fk.fk_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)

    if not uncached:
        return None

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        fk_val = _get_instance_attr_val(obj, fk.fk_attname)
        if fk_val is not None and fk_val not in seen_keys:
            ok_k, prepped_k = _prep_prefetch_key(target_spec, fk_val, "in")
            if not ok_k:
                return None
            seen_keys.add(fk_val)
            unique_keys.append(fk_val)
            prepped_keys.append(prepped_k)

    if not unique_keys:
        return None

    in_filter = NativeFilter.atom(
        fk.target_join_col, "in", prepped_keys, target_spec.parent_join_key
    )
    exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
    tz_key = _wire_tz_cache_key(conn) if target_schema.has_tz_sensitive_field else None
    eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
        target_schema, conn, tz_key
    )
    if not eligible:
        return None
    can_native = can_hydrate_model_natively(target_schema)
    if not custom_converters and can_native:
        wire_item = (
            exec_plan,
            0,
            (
                target_schema.model,
                ModelState,
                db_alias,
                target_schema.attnames,
                coercions_b,
                use_inline,
            ),
        )
        wire_mode = 0
    else:
        wire_item = (exec_plan, 1, (coercions_b,))
        wire_mode = 1

    return {
        "kind": "forward_fk",
        "lookup_idx": lookup_idx,
        "is_leaf": is_leaf,
        "cur_full_to": cur_full_to,
        "edge_key": edge_key,
        "wire_item": wire_item,
        "wire_mode": wire_mode,
        "exec_plan": exec_plan,
        "target_schema": target_schema,
        "can_native": can_native,
        "custom_converters": custom_converters,
        "fk": fk,
        "to_attr": to_attr,
        "uncached": uncached,
        "already_objs": already_objs,
        "extra_lookups": extra_lookups,
    }


def _prepare_pipelined_reverse_o2o(
    instances: list[Model],
    cur_model: type[Model],
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
    cur_full_to: str,
    edge_key: tuple[type[Model], str],
    lookup_idx: int,
    is_leaf: bool,
) -> dict[str, Any] | None:
    if target_schema.is_mti:
        return None
    desc = getattr(cur_model, rev.accessor_name, None)
    if (
        not isinstance(desc, ReverseOneToOneDescriptor)
        or type(desc).get_queryset is not ReverseOneToOneDescriptor.get_queryset
        or type(desc).get_prefetch_querysets is not ReverseOneToOneDescriptor.get_prefetch_querysets
    ):
        return None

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
            return None
        source_qs = custom_qs
        base_plan = custom_qs._native_plan
        extra_lookups = _copy_prefetch_lookups(custom_qs)
    else:
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=instances[0]) != db_alias:
                return None
            base_plan, _ = make_initial_plan(target_schema)
            extra_lookups = ()
        else:
            default_qs = _maybe_recover_prefetch_qs(
                mgr.db_manager(hints={"instance": instances[0]}).all()
            )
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
                return None
            source_qs = default_qs
            base_plan = default_qs._native_plan
            extra_lookups = _copy_prefetch_lookups(default_qs)

    if _qs_needs_rich_exec(source_qs, base_plan):
        return None
    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    target_fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
    if (
        src_spec is None
        or not _is_supported_pk_spec(src_spec)
        or target_fk_spec is None
        or not _is_supported_pk_spec(target_fk_spec)
    ):
        return None

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            fc = obj._state.fields_cache
            if rev.cache_name in fc:
                cached_val = fc[rev.cache_name]
                if cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)

    if not uncached:
        return None

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
        if pk_val is not None and pk_val not in seen_keys:
            ok_k, prepped_k = _prep_prefetch_key(target_fk_spec, pk_val, "in")
            if not ok_k:
                return None
            seen_keys.add(pk_val)
            unique_keys.append(pk_val)
            prepped_keys.append(prepped_k)

    if not unique_keys:
        return None

    in_filter = NativeFilter.atom(
        rev.target_fk_col, "in", prepped_keys, target_fk_spec.parent_join_key
    )
    exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
    tz_key = _wire_tz_cache_key(conn) if target_schema.has_tz_sensitive_field else None
    eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
        target_schema, conn, tz_key
    )
    if not eligible:
        return None
    can_native = can_hydrate_model_natively(target_schema)
    if not custom_converters and can_native:
        wire_item = (
            exec_plan,
            0,
            (
                target_schema.model,
                ModelState,
                db_alias,
                target_schema.attnames,
                coercions_b,
                use_inline,
            ),
        )
        wire_mode = 0
    else:
        wire_item = (exec_plan, 1, (coercions_b,))
        wire_mode = 1

    return {
        "kind": "reverse_o2o",
        "lookup_idx": lookup_idx,
        "is_leaf": is_leaf,
        "cur_full_to": cur_full_to,
        "edge_key": edge_key,
        "wire_item": wire_item,
        "wire_mode": wire_mode,
        "exec_plan": exec_plan,
        "target_schema": target_schema,
        "can_native": can_native,
        "custom_converters": custom_converters,
        "rev": rev,
        "to_attr": to_attr,
        "uncached": uncached,
        "already_objs": already_objs,
        "extra_lookups": extra_lookups,
    }


def _prepare_pipelined_reverse_fk(
    instances: list[Model],
    cur_model: type[Model],
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
    cur_full_to: str,
    edge_key: tuple[type[Model], str],
    lookup_idx: int,
    is_leaf: bool,
) -> dict[str, Any] | None:
    if target_schema.is_mti:
        return None
    desc = getattr(cur_model, rev.accessor_name, None)
    if type(desc) is not ReverseManyToOneDescriptor:
        return None

    source_qs: QuerySet | None = None
    base_joins: dict[str, Any] = {}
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
            return None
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
                return None
            base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
            order_explicit = False
        else:
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            default_qs = _maybe_recover_prefetch_qs(default_qs)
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
                return None
            source_qs = default_qs
            base_qs_cls = default_qs.__class__
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)
            order_explicit = getattr(default_qs, "_native_order_explicit", False)

    if _qs_needs_rich_exec(source_qs, base_plan):
        return None
    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return None
    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    target_fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
    if (
        src_spec is None
        or not _is_supported_pk_spec(src_spec)
        or target_fk_spec is None
        or not _is_supported_pk_spec(target_fk_spec)
    ):
        return None

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if isinstance(cached_val, list):
                    already_objs.extend(cached_val)
                elif cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and rev.cache_name in pc:
                cached_qs = pc[rev.cache_name]
                if cached_qs._result_cache is not None:
                    already_objs.extend(cached_qs._result_cache)
                else:
                    already_objs.extend(list(cached_qs))
            else:
                uncached.append(obj)

    if not uncached:
        return None

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    parent_by_key: dict[Any, Model] = {}
    non_null_count = 0
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, rev.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                ok_in, prepped_in = _prep_prefetch_key(target_fk_spec, pk_val, "in")
                if not ok_in:
                    return None
                ok_ex, prepped_ex = _prep_prefetch_key(target_fk_spec, pk_val, "exact")
                if not ok_ex:
                    return None
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
                prepped_keys.append(prepped_in)
                prepped_exact_by_key[pk_val] = prepped_ex
                parent_by_key[pk_val] = obj

    if not unique_keys:
        return None

    unique_parents = len(parent_by_key) == non_null_count
    skip_back_link = any(
        (lkp.prefetch_through if isinstance(lkp, Prefetch) else lkp).split("__", 1)[0]
        == rev.target_fk_name
        for lkp in extra_lookups
        if isinstance(lkp, (str, Prefetch))
    )
    use_back_link = unique_parents and not skip_back_link

    in_filter = NativeFilter.atom(
        rev.target_fk_col, "in", prepped_keys, target_fk_spec.parent_join_key
    )
    exec_plan = base_plan.with_filter(in_filter, False)
    exec_plan, _ = attach_default_ordering_joins(
        exec_plan,
        target_schema,
        dict(getattr(source_qs, "_native_joins", {})) if source_qs is not None else dict(base_joins),
        bool(order_explicit),
        getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
    )

    tz_key = _wire_tz_cache_key(conn) if target_schema.has_tz_sensitive_field else None
    eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
        target_schema, conn, tz_key
    )
    if not eligible:
        return None
    can_native = can_hydrate_model_natively(target_schema)
    if not custom_converters and can_native:
        wire_item = (
            exec_plan,
            0,
            (
                target_schema.model,
                ModelState,
                db_alias,
                target_schema.attnames,
                coercions_b,
                use_inline,
            ),
        )
        wire_mode = 0
    else:
        wire_item = (exec_plan, 1, (coercions_b,))
        wire_mode = 1

    return {
        "kind": "reverse_fk",
        "lookup_idx": lookup_idx,
        "is_leaf": is_leaf,
        "cur_full_to": cur_full_to,
        "edge_key": edge_key,
        "wire_item": wire_item,
        "wire_mode": wire_mode,
        "exec_plan": exec_plan,
        "target_schema": target_schema,
        "can_native": can_native,
        "custom_converters": custom_converters,
        "rev": rev,
        "to_attr": to_attr,
        "uncached": uncached,
        "already_objs": already_objs,
        "extra_lookups": extra_lookups,
        "base_qs_cls": base_qs_cls,
        "source_qs": source_qs,
        "base_plan": base_plan,
        "base_ops": base_ops,
        "order_explicit": order_explicit,
        "prepped_exact_by_key": prepped_exact_by_key,
        "parent_by_key": parent_by_key,
        "unique_parents": unique_parents,
        "use_back_link": use_back_link,
    }


def _prepare_pipelined_m2m(
    instances: list[Model],
    cur_model: type[Model],
    m2m: M2MRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
    cur_full_to: str,
    edge_key: tuple[type[Model], str],
    lookup_idx: int,
    is_leaf: bool,
) -> dict[str, Any] | None:
    if target_schema.is_mti:
        return None
    if to_attr is None and m2m.reverse_query_name is None:
        return None
    desc = getattr(cur_model, m2m.accessor_name, None)
    if type(desc) is not ManyToManyDescriptor:
        return None

    source_qs: QuerySet | None = None
    base_joins: dict[str, Any] = {}
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            db_alias,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            hints_instance=instances[0],
            for_m2m=True,
        ):
            return None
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
                return None
            base_qs_cls = getattr(type(mgr), "_queryset_class", QuerySet) or QuerySet
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
            order_explicit = False
        else:
            if (
                not instances[0]._is_pk_set()
                or _get_instance_attr_val(instances[0], m2m.source_attname) is None
            ):
                return None
            rel_mgr_cls = desc.related_manager_cls
            rel_mgr = rel_mgr_cls(instances[0])
            default_qs = super(rel_mgr_cls, rel_mgr).get_queryset()
            default_qs._add_hints(instance=instances[0])
            default_qs = _maybe_recover_prefetch_qs(default_qs)
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                db_alias,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                hints_instance=instances[0],
                for_m2m=True,
            ):
                return None
            source_qs = default_qs
            base_qs_cls = default_qs.__class__
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)
            order_explicit = getattr(default_qs, "_native_order_explicit", False)

    if (
        target_schema.has_unsupported_default_ordering
        and not order_explicit
        and not base_plan.has_group_by()
    ):
        return None
    src_spec = cur_schema.fields_by_column.get(m2m.source_col)
    if src_spec is None or not _is_supported_pk_spec(src_spec):
        return None
    target_pk_spec = target_schema.fields_by_column.get(m2m.target_pk_col)
    if target_pk_spec is None:
        return None

    m2m_deferred = (
        getattr(source_qs, "_native_deferred", (frozenset(), True))
        if source_qs is not None
        else (frozenset(), True)
    )
    if m2m_deferred[0]:
        return None
    select_related_keys = (
        getattr(source_qs, "_native_select_related", ()) if source_qs is not None else ()
    )
    joins_by_key = (
        dict(getattr(source_qs, "_native_joins", {}))
        if source_qs is not None
        else dict(base_joins)
    )
    if source_qs is not None:
        if any(
            edge.target_schema.table == m2m.through_table
            for edge in joins_by_key.values()
        ):
            return None
        if base_plan.has_group_by() and not m2m.through_model._meta.auto_created:
            return None
    annotations = (
        getattr(source_qs, "_native_annotations", None) if source_qs is not None else None
    ) or {}
    selected_annotations = {k: v for k, v in annotations.items() if v.selected} if annotations else {}
    if (
        select_related_keys
        or selected_annotations
        or base_plan.has_group_by()
        or base_plan.has_joins()
        or base_plan.is_distinct()
        or (source_qs is not None and getattr(source_qs, "_native_has_expr_order", False))
    ):
        return None

    uncached: list[Model] = []
    already_objs: list[Model] = []
    if to_attr is not None:
        for obj in instances:
            if _is_to_attr_fetched(cur_model, to_attr, obj):
                cached_val = getattr(obj, to_attr, None)
                if isinstance(cached_val, list):
                    already_objs.extend(cached_val)
                elif cached_val is not None:
                    already_objs.append(cached_val)
            else:
                uncached.append(obj)
    else:
        for obj in instances:
            pc = getattr(obj, "_prefetched_objects_cache", None)
            if pc is not None and m2m.cache_name in pc:
                cached_qs = pc[m2m.cache_name]
                if cached_qs._result_cache is not None:
                    already_objs.extend(cached_qs._result_cache)
                else:
                    already_objs.extend(list(cached_qs))
            else:
                uncached.append(obj)

    if not uncached:
        return None

    seen_keys: set[Any] = set()
    unique_keys: list[Any] = []
    prepped_keys: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] = {}
    non_null_count = 0
    for obj in uncached:
        pk_val = _get_instance_attr_val(obj, m2m.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                ok_in, prepped_in = _prep_prefetch_key(src_spec, pk_val, "in")
                if not ok_in:
                    return None
                ok_ex, prepped_ex = _prep_prefetch_key(src_spec, pk_val, "exact")
                if not ok_ex:
                    return None
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
                prepped_keys.append(prepped_in)
                prepped_exact_by_key[pk_val] = prepped_ex

    if not unique_keys:
        return None

    unique_parents = len(unique_keys) == non_null_count
    joined_plan = base_plan.with_join(
        "__m2m__",
        m2m.target_pk_col,
        m2m.through_table,
        m2m.through_to_col,
        False,
        [(m2m.through_from_col, False), (m2m.through_to_col, False)],
        target_pk_spec.parent_join_key,
    )
    select_cols = list(target_schema.select_refs) + [("__m2m__", m2m.through_from_col)]
    in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, "__m2m__")
    exec_plan = joined_plan.with_select_columns(select_cols).with_filter(in_filter, False)
    exec_plan, _ = attach_default_ordering_joins(
        exec_plan,
        target_schema,
        joins_by_key,
        bool(order_explicit),
        getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
    )

    tz_key = (
        _wire_tz_cache_key(conn)
        if (target_schema.has_tz_sensitive_field or src_spec.is_datetime)
        else None
    )
    eligible, base_coercions_b, use_inline, base_converters = _get_model_wire_meta_hybrid(
        target_schema, conn, tz_key
    )
    if not eligible:
        return None
    key_res = _field_hybrid_wire_coercion(src_spec, cur_schema.table, conn, tz_key)
    if key_res is None:
        return None
    key_tag, key_conv_entry = key_res
    full_coercions_b = base_coercions_b + bytes((key_tag,))
    all_converters = list(base_converters)
    if key_conv_entry is not None:
        all_converters.append((len(target_schema.columns), key_conv_entry[0], key_conv_entry[1]))

    can_native = can_hydrate_model_natively(target_schema)
    if not all_converters and can_native:
        wire_item = (
            exec_plan,
            2,
            (
                target_schema.model,
                ModelState,
                db_alias,
                target_schema.attnames,
                full_coercions_b,
                use_inline,
            ),
        )
        wire_mode = 2
    else:
        wire_item = (exec_plan, 1, (full_coercions_b,))
        wire_mode = 1

    return {
        "kind": "m2m",
        "lookup_idx": lookup_idx,
        "is_leaf": is_leaf,
        "cur_full_to": cur_full_to,
        "edge_key": edge_key,
        "wire_item": wire_item,
        "wire_mode": wire_mode,
        "exec_plan": exec_plan,
        "target_schema": target_schema,
        "can_native": can_native,
        "custom_converters": tuple(all_converters),
        "m2m": m2m,
        "to_attr": to_attr,
        "uncached": uncached,
        "already_objs": already_objs,
        "extra_lookups": extra_lookups,
        "base_qs_cls": base_qs_cls,
        "source_qs": source_qs,
        "joined_plan": joined_plan,
        "base_ops": base_ops,
        "order_explicit": order_explicit,
        "prepped_exact_by_key": prepped_exact_by_key,
        "unique_parents": unique_parents,
    }


def _try_run_pipelined_top_level_prefetch(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    conn: Any,
    done_queries: dict[str, list[Model]],
    done_prefix: str,
    followed_auto: frozenset[tuple[type[Model], str]] | None,
) -> tuple[
    set[int],
    dict[int, list[tuple[list[Model], tuple[Any, ...], tuple[type[Model], str], str]]],
]:
    if len(lookups) < 2 or not can_pipeline_pg_batch(conn):
        return set(), {}

    cur_model = type(instances[0])
    if not issubclass(cur_model, Model) or any(type(o) is not cur_model for o in instances):
        return set(), {}
    cur_schema = get_native_schema(cur_model)
    if cur_schema is None:
        return set(), {}

    rev_rels = get_reverse_rels_by_accessor(cur_schema)
    m2m_rels = get_m2m_rels_by_accessor(cur_schema)

    candidates: list[dict[str, Any]] = []
    seen_full_to: set[str] = set()
    seen_to_attrs: set[str] = set()
    skipped_prefixes: set[str] = set()

    for lookup_idx, lookup in enumerate(lookups):
        if isinstance(lookup, Prefetch):
            through = lookup.prefetch_through
            prefetch_to = lookup.prefetch_to
            custom_qs = (
                _maybe_recover_prefetch_qs(lookup.queryset)
                if lookup.queryset is not None
                else None
            )
            leaf_to_attr = lookup.to_attr
        elif isinstance(lookup, str):
            through = lookup
            prefetch_to = lookup
            custom_qs = None
            leaf_to_attr = None
        else:
            continue

        if skipped_prefixes and (
            _matches_failed_prefix(through, skipped_prefixes)
            or _matches_failed_prefix(prefetch_to, skipped_prefixes)
        ):
            skipped_prefixes.add(prefetch_to)
            continue

        parts = through.split("__")
        prefetch_to_parts = prefetch_to.split("__")
        attr_name = parts[0]
        cur_rel_to = prefetch_to_parts[0]
        cur_full_to = f"{done_prefix}__{cur_rel_to}" if done_prefix else cur_rel_to
        is_leaf = len(parts) == 1
        cur_to_attr = leaf_to_attr if is_leaf else None
        cur_custom_qs = custom_qs if is_leaf else None

        if cur_full_to in done_queries or cur_full_to in seen_full_to:
            continue
        if cur_to_attr is not None:
            if cur_to_attr in seen_to_attrs:
                skipped_prefixes.add(cur_rel_to)
                continue
            try:
                cur_model._meta.get_field(cur_to_attr)
                skipped_prefixes.add(cur_rel_to)
                continue
            except Exception:
                pass

        edge_key = (cur_model, attr_name)
        spec: dict[str, Any] | None = None

        fk = cur_schema.forward_fks_by_name.get(attr_name)
        if fk is not None:
            target_schema = get_native_schema(fk.target_model)
            if target_schema is not None:
                spec = _prepare_pipelined_forward_fk(
                    instances,
                    cur_model,
                    fk,
                    target_schema,
                    db_alias,
                    conn,
                    cur_custom_qs,
                    cur_to_attr,
                    cur_full_to,
                    edge_key,
                    lookup_idx,
                    is_leaf,
                )
        else:
            rev = rev_rels.get(attr_name)
            if rev is not None:
                target_schema = get_native_schema(rev.target_model)
                if target_schema is not None:
                    if rev.is_one_to_one:
                        spec = _prepare_pipelined_reverse_o2o(
                            instances,
                            cur_model,
                            rev,
                            cur_schema,
                            target_schema,
                            db_alias,
                            conn,
                            cur_custom_qs,
                            cur_to_attr,
                            cur_full_to,
                            edge_key,
                            lookup_idx,
                            is_leaf,
                        )
                    else:
                        spec = _prepare_pipelined_reverse_fk(
                            instances,
                            cur_model,
                            rev,
                            cur_schema,
                            target_schema,
                            db_alias,
                            conn,
                            cur_custom_qs,
                            cur_to_attr,
                            cur_full_to,
                            edge_key,
                            lookup_idx,
                            is_leaf,
                        )
            else:
                m2m = m2m_rels.get(attr_name)
                if m2m is not None:
                    through_schema = get_native_schema(m2m.through_model)
                    target_schema = get_native_schema(m2m.target_model)
                    if (
                        through_schema is not None
                        and not through_schema.is_mti
                        and target_schema is not None
                    ):
                        spec = _prepare_pipelined_m2m(
                            instances,
                            cur_model,
                            m2m,
                            cur_schema,
                            target_schema,
                            db_alias,
                            conn,
                            cur_custom_qs,
                            cur_to_attr,
                            cur_full_to,
                            edge_key,
                            lookup_idx,
                            is_leaf,
                        )

        if spec is None:
            skipped_prefixes.add(cur_rel_to)
            continue

        seen_full_to.add(cur_full_to)
        if cur_to_attr is not None:
            seen_to_attrs.add(cur_to_attr)
        candidates.append(spec)

    if len(candidates) < 2:
        return set(), {}

    wire_ok, batch_outputs = try_execute_wire_pipelined_batch(
        conn, [c["wire_item"] for c in candidates]
    )
    if not wire_ok or batch_outputs is None or len(batch_outputs) != len(candidates):
        return set(), {}

    pipelined_leaf_indices: set[int] = set()
    deferred_extra_by_lookup: dict[
        int, list[tuple[list[Model], tuple[Any, ...], tuple[type[Model], str], str]]
    ] = {}

    for cand, raw_out in zip(candidates, batch_outputs):
        kind = cand["kind"]
        target_schema: ModelNativeSchema = cand["target_schema"]
        custom_converters = cand["custom_converters"]
        can_native = cand["can_native"]
        to_attr = cand["to_attr"]
        uncached: list[Model] = cand["uncached"]
        already_objs: list[Model] = cand["already_objs"]
        exec_plan = cand["exec_plan"]

        if kind == "forward_fk":
            fk: ForwardFkSpec = cand["fk"]
            if cand["wire_mode"] == 0:
                hydrated_objs: list[Model] = raw_out
            else:
                rows = raw_out
                if custom_converters and rows:
                    rows = apply_row_converters(rows, list(custom_converters), conn)
                if can_native:
                    hydrated_objs = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        [False] * len(target_schema.attnames),
                        rows,
                    )
                else:
                    hydrated_objs = _hydrate_wire_rows_from_db(
                        target_schema.model, db_alias, target_schema.attnames, (), [], rows
                    )
            by_key: dict[Any, Model] = {}
            for rel_obj in hydrated_objs:
                by_key.setdefault(rel_obj.__dict__.get(fk.target_attname), rel_obj)
            for obj in uncached:
                fk_val = _get_instance_attr_val(obj, fk.fk_attname)
                target_obj = by_key.get(fk_val) if fk_val is not None else None
                if to_attr is not None:
                    setattr(obj, to_attr, target_obj)
                else:
                    obj._state.fields_cache[fk.fk_name] = target_obj
                    if target_obj is not None and fk.reverse_cache_name is not None:
                        target_obj._state.fields_cache[fk.reverse_cache_name] = obj
            next_objs = already_objs + hydrated_objs
            record_native_execution(
                empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
            )

        elif kind == "reverse_o2o":
            rev: ReverseRelSpec = cand["rev"]
            if cand["wire_mode"] == 0:
                hydrated_objs = raw_out
            else:
                rows = raw_out
                if custom_converters and rows:
                    rows = apply_row_converters(rows, list(custom_converters), conn)
                if can_native:
                    hydrated_objs = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        [False] * len(target_schema.attnames),
                        rows,
                    )
                else:
                    hydrated_objs = _hydrate_wire_rows_from_db(
                        target_schema.model, db_alias, target_schema.attnames, (), [], rows
                    )
            by_key = {}
            for child in hydrated_objs:
                by_key.setdefault(child.__dict__.get(rev.target_fk_attname), child)
            for obj in uncached:
                pk_val = _get_instance_attr_val(obj, rev.source_attname)
                child_obj = by_key.get(pk_val) if pk_val is not None else None
                if to_attr is not None:
                    setattr(obj, to_attr, child_obj)
                else:
                    obj._state.fields_cache[rev.cache_name] = child_obj
                    if child_obj is not None:
                        child_obj._state.fields_cache[rev.target_fk_name] = obj
            next_objs = already_objs + hydrated_objs
            record_native_execution(
                empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
            )

        elif kind == "reverse_fk":
            rev = cand["rev"]
            if cand["wire_mode"] == 0:
                all_children: list[Model] = raw_out
            else:
                rows = raw_out
                if custom_converters and rows:
                    rows = apply_row_converters(rows, list(custom_converters), conn)
                if can_native:
                    all_children = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        [False] * len(target_schema.attnames),
                        rows,
                    )
                else:
                    all_children = _hydrate_wire_rows_from_db(
                        target_schema.model, db_alias, target_schema.attnames, (), [], rows
                    )
            grouped: dict[Any, list[Model]] = {}
            fk_att = rev.target_fk_attname
            use_back_link = cand["use_back_link"]
            parent_by_key = cand["parent_by_key"]
            for child in all_children:
                key = child.__dict__.get(fk_att)
                grouped.setdefault(key, []).append(child)
                if use_back_link:
                    parent_obj = parent_by_key.get(key)
                    if parent_obj is not None:
                        child._state.fields_cache[rev.target_fk_name] = parent_obj
            unique_parents = cand["unique_parents"]
            prepped_exact_by_key = cand["prepped_exact_by_key"]
            for obj in uncached:
                pk_val = _get_instance_attr_val(obj, rev.source_attname)
                raw_vals = grouped.get(pk_val, []) if pk_val is not None else []
                vals = raw_vals if unique_parents else list(raw_vals)
                if to_attr is not None:
                    setattr(obj, to_attr, vals)
                else:
                    pc = _ensure_prefetched_cache(obj)
                    pc[rev.cache_name] = _make_cached_rev_fk_qs(
                        cand["base_qs_cls"],
                        cand["source_qs"],
                        cand["base_plan"],
                        cand["base_ops"],
                        target_schema,
                        rev,
                        obj,
                        pk_val,
                        prepped_exact_by_key.get(pk_val) if pk_val is not None else None,
                        vals,
                        db_alias,
                        cand["order_explicit"],
                        False,
                    )
            next_objs = already_objs + all_children
            record_native_execution(
                empty_short_circuit=(not all_children and exec_plan.is_known_empty())
            )

        else:
            m2m: M2MRelSpec = cand["m2m"]
            grouped = {}
            if cand["wire_mode"] == 2:
                all_targets, row_keys = raw_out
                for child, key in zip(all_targets, row_keys):
                    grouped.setdefault(key, []).append(child)
            else:
                rows = raw_out
                if custom_converters and rows:
                    rows = apply_row_converters(rows, list(custom_converters), conn)
                key_col_idx = len(target_schema.columns)
                if can_native:
                    all_targets, grouped = hydrate_and_group_by_key(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        [False] * len(target_schema.attnames),
                        key_col_idx,
                        None,
                        None,
                        rows,
                    )
                else:
                    all_targets = _hydrate_wire_rows_from_db(
                        target_schema.model, db_alias, target_schema.attnames, (), [], rows
                    )
                    for row, child in zip(rows, all_targets):
                        grouped.setdefault(row[key_col_idx], []).append(child)
            unique_parents = cand["unique_parents"]
            prepped_exact_by_key = cand["prepped_exact_by_key"]
            for obj in uncached:
                pk_val = _get_instance_attr_val(obj, m2m.source_attname)
                raw_vals = grouped.get(pk_val, []) if pk_val is not None else []
                vals = raw_vals if unique_parents else list(raw_vals)
                if to_attr is not None:
                    setattr(obj, to_attr, vals)
                else:
                    pc = _ensure_prefetched_cache(obj)
                    pc[m2m.cache_name] = _make_cached_m2m_qs(
                        cand["base_qs_cls"],
                        cand["source_qs"],
                        cand["joined_plan"],
                        cand["base_ops"],
                        target_schema,
                        m2m,
                        obj,
                        pk_val,
                        prepped_exact_by_key.get(pk_val) if pk_val is not None else None,
                        vals,
                        db_alias,
                        cand["order_explicit"],
                        False,
                    )
            next_objs = already_objs + all_targets
            record_native_execution(
                empty_short_circuit=(not all_targets and exec_plan.is_known_empty())
            )

        cur_full_to = cand["cur_full_to"]
        done_queries[cur_full_to] = next_objs
        if cand["is_leaf"]:
            pipelined_leaf_indices.add(cand["lookup_idx"])
        extra_lookups = cand["extra_lookups"]
        edge_key = cand["edge_key"]
        if (
            extra_lookups
            and next_objs
            and (followed_auto is None or edge_key not in followed_auto)
        ):
            deferred_extra_by_lookup.setdefault(cand["lookup_idx"], []).append(
                (next_objs, extra_lookups, edge_key, cur_full_to)
            )

    return pipelined_leaf_indices, deferred_extra_by_lookup


def run_native_prefetch_related(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    *,
    _followed_auto: frozenset[tuple[type[Model], str]] | None = None,
    _done_queries: dict[str, list[Model]] | None = None,
    _done_prefix: str = "",
) -> None:
    if not instances or not lookups:
        return

    if sql.Query.add_q is not _ORIG_QUERY_ADD_Q:
        record_fallback_execution("direct_query_access")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *lookups)
        return

    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        record_fallback_execution("unsupported_vendor")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *lookups)
        return

    if _has_conflicting_or_duplicate_lookups(lookups):
        record_fallback_execution("has_joins_or_relations")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *lookups)
        return

    for obj in instances:
        _ensure_prefetched_cache(obj)

    done_queries: dict[str, list[Model]] = {} if _done_queries is None else _done_queries
    fallback_lookups: list[Any] = []
    failed_prefixes: set[str] = set()

    pipelined_leaf_indices, pipelined_extra_by_lookup = _try_run_pipelined_top_level_prefetch(
        instances,
        lookups,
        db_alias,
        conn,
        done_queries,
        _done_prefix,
        _followed_auto,
    )

    for lookup_idx, lookup in enumerate(lookups):
        if lookup_idx in pipelined_leaf_indices:
            for e_objs, e_lkps, e_key, e_prefix in pipelined_extra_by_lookup.pop(lookup_idx, ()):
                next_followed = (frozenset() if _followed_auto is None else _followed_auto) | {
                    e_key
                }
                run_native_prefetch_related(
                    e_objs,
                    e_lkps,
                    db_alias,
                    _followed_auto=next_followed,
                    _done_queries=done_queries,
                    _done_prefix=e_prefix,
                )
            continue

        if isinstance(lookup, Prefetch):
            through = lookup.prefetch_through
            prefetch_to = lookup.prefetch_to
            custom_qs = (
                _maybe_recover_prefetch_qs(lookup.queryset)
                if lookup.queryset is not None
                else None
            )
            leaf_to_attr = lookup.to_attr
        elif isinstance(lookup, str):
            through = lookup
            prefetch_to = lookup
            custom_qs = None
            leaf_to_attr = None
        else:
            fallback_lookups.append(lookup)
            continue

        if failed_prefixes and (
            _matches_failed_prefix(through, failed_prefixes)
            or _matches_failed_prefix(prefetch_to, failed_prefixes)
        ):
            fallback_lookups.append(lookup)
            failed_prefixes.add(prefetch_to)
            continue

        full_prefetch_to = f"{_done_prefix}__{prefetch_to}" if _done_prefix else prefetch_to
        if full_prefetch_to in done_queries:
            if custom_qs is not None:
                raise ValueError(
                    "'%s' lookup was already seen with a different queryset. "
                    "You may need to adjust the ordering of your lookups."
                    % full_prefetch_to
                )
            continue

        parts = through.split("__")
        prefetch_to_parts = prefetch_to.split("__")
        level_instances: list[Model] = instances
        handled = True
        deferred_extra: list[
            tuple[list[Model], tuple[Any, ...], tuple[type[Model], str], str]
        ] = list(pipelined_extra_by_lookup.pop(lookup_idx, ()))

        for idx, attr_name in enumerate(parts):
            if not level_instances:
                break
            cur_rel_to = "__".join(prefetch_to_parts[: idx + 1])
            cur_full_to = f"{_done_prefix}__{cur_rel_to}" if _done_prefix else cur_rel_to
            if cur_full_to in done_queries:
                level_instances = done_queries[cur_full_to]
                continue

            cur_model = type(level_instances[0])
            if not issubclass(cur_model, Model) or any(type(o) is not cur_model for o in level_instances):
                handled = False
                break
            cur_schema = get_native_schema(cur_model)
            if cur_schema is None:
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
                if target_schema is None or (target_schema.is_mti and not target_schema.parent_joins):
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
                done_queries[cur_full_to] = next_objs
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key, cur_full_to))
                level_instances = next_objs
                continue

            rev = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
            if rev is not None:
                target_schema = get_native_schema(rev.target_model)
                if target_schema is None or (target_schema.is_mti and not target_schema.parent_joins):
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
                done_queries[cur_full_to] = next_objs
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key, cur_full_to))
                level_instances = next_objs
                continue

            m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
            if m2m is not None:
                through_schema = get_native_schema(m2m.through_model)
                target_schema = get_native_schema(m2m.target_model)
                if (
                    through_schema is None
                    or through_schema.is_mti
                    or target_schema is None
                    or (target_schema.is_mti and not target_schema.parent_joins)
                ):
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
                done_queries[cur_full_to] = next_objs
                if extra_lkps and next_objs and (_followed_auto is None or edge_key not in _followed_auto):
                    deferred_extra.append((next_objs, extra_lkps, edge_key, cur_full_to))
                level_instances = next_objs
                continue

            if not is_leaf and all(attr_name in o.__dict__ for o in level_instances):
                next_objs = []
                all_models = True
                for o in level_instances:
                    val = o.__dict__[attr_name]
                    if val is None:
                        continue
                    if isinstance(val, list):
                        for item in val:
                            if not isinstance(item, Model):
                                all_models = False
                                break
                            next_objs.append(item)
                    elif isinstance(val, Model):
                        next_objs.append(val)
                    else:
                        all_models = False
                    if not all_models:
                        break
                if all_models:
                    for nxt in next_objs:
                        _ensure_prefetched_cache(nxt)
                    level_instances = next_objs
                    continue

            handled = False
            break

        if handled:
            for e_objs, e_lkps, e_key, e_prefix in deferred_extra:
                next_followed = (frozenset() if _followed_auto is None else _followed_auto) | {
                    e_key
                }
                run_native_prefetch_related(
                    e_objs,
                    e_lkps,
                    db_alias,
                    _followed_auto=next_followed,
                    _done_queries=done_queries,
                    _done_prefix=e_prefix,
                )
        else:
            fallback_lookups.append(lookup)
            failed_prefixes.add(prefetch_to)

    if fallback_lookups:
        record_fallback_execution("has_joins_or_relations")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *fallback_lookups)


def native_prefetch_related_objects(model_instances: Any, *related_lookups: Any) -> None:
    if model_instances is None or not related_lookups:
        return
    if _shadow.is_in_shadow_stock_eval():
        _ORIG_PREFETCH_RELATED_OBJECTS(model_instances, *related_lookups)
        return
    instances = model_instances if isinstance(model_instances, list) else list(model_instances)
    if not instances:
        return
    first = instances[0]
    cur_model = type(first)
    if not issubclass(cur_model, Model) or any(type(o) is not cur_model for o in instances):
        record_fallback_execution("has_joins_or_relations")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *related_lookups)
        return
    first_db = first._state.db
    if any(o._state.db != first_db for o in instances):
        record_fallback_execution("has_joins_or_relations")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *related_lookups)
        return
    db_alias = first_db or router.db_for_read(cur_model, instance=first)
    run_native_prefetch_related(instances, related_lookups, db_alias)
