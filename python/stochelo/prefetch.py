import copy
import sys
from inspect import getattr_static
from typing import Any

from django.core.exceptions import FieldError
from django.db import connections, models, router
from django.db.models import Model, sql
from django.db.models.base import ModelState
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.db.models.fields.related_lookups import RelatedExact, RelatedIn
from django.db.models.lookups import Exact, In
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
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    attach_prefetch_forward_fk,
    attach_prefetch_gfk,
    attach_prefetch_m2m,
    attach_prefetch_reverse_fk,
    attach_prefetch_reverse_o2o,
    ensure_prefetched_caches,
    extract_gfk_groups,
    extract_unique_nonnull_attr,
    hydrate_models,
    hydrate_models_with_relations,
    partition_uncached_prefetch,
    validate_fast_prefetch_keys,
)
from stochelo.bridge import (
    DeferredDbPrep,
    _mv_edge_entry,
    _prep_scalar_value,
    apply_row_coercions,
    apply_row_converters,
    attach_default_ordering_joins,
    attach_select_related_joins,
    resolve_db_params,
    resolve_join_path,
)
from stochelo.coverage_ext import make_initial_plan
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    FieldSpec,
    ForwardFkSpec,
    HAS_FETCH_MODES,
    JoinEdge,
    M2MRelSpec,
    ModelNativeSchema,
    ReverseRelSpec,
    apply_fetch_mode_to_models,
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
    _get_base_cols_wire_coercions_hybrid,
    _get_model_wire_meta_hybrid,
    _hydrate_wire_rows_from_db,
    _wire_tz_cache_key,
    can_pipeline_pg_batch,
    is_debug_or_logged,
    is_direct_driver_enabled,
    is_supported_native_vendor,
    try_execute_wire_coerced_rows,
    try_execute_wire_model_select,
    try_execute_wire_models_with_key,
    try_execute_wire_pipelined_batch,
    try_execute_wire_plan_models,
)

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})


def _is_fast_pk_spec(spec: FieldSpec) -> bool:
    return spec.is_fast_int or spec.is_fast_str


def _is_custom_prefetch_key(spec: FieldSpec) -> bool:
    if not spec.is_custom_presave_ok:
        return False
    field = spec.field
    target = field.target_field if spec.is_foreign_key else field
    return (
        isinstance(target, (models.CharField, models.BooleanField))
        and type(target).get_db_prep_value is models.Field.get_db_prep_value
        and field.get_lookup("in") is (RelatedIn if spec.is_foreign_key else In)
        and field.get_lookup("exact") is (RelatedExact if spec.is_foreign_key else Exact)
    )


def _is_supported_pk_spec(spec: FieldSpec) -> bool:
    return (
        spec.is_fast_int
        or spec.is_fast_str
        or (spec.is_boolean and spec.fast_type_tag == 3)
        or spec.is_fast_float
        or spec.is_binary
        or spec.is_duration
        or spec.is_ip
        or spec.is_uuid
        or spec.is_decimal
        or spec.is_date
        or spec.is_datetime
        or spec.is_time
        or _is_custom_prefetch_key(spec)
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
    if _is_custom_prefetch_key(spec):
        field = spec.field.target_field if spec.is_foreign_key else spec.field
        return True, DeferredDbPrep(field, val, lookup_name)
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
    allow_compiled: bool = False,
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
    if not allow_compiled and (plan.is_sliced() or plan.has_distinct_on() or plan.has_qualify()):
        return False
    if plan.has_joins() and not allow_joins:
        return False
    annotations = getattr(qs, "_native_annotations", None) or {}
    selected_annotations = {k: v for k, v in annotations.items() if v.selected} if annotations else {}
    has_expr_order = bool(getattr(qs, "_native_has_expr_order", False))
    compiled_m2m = for_m2m and allow_compiled
    if not compiled_m2m and plan.is_distinct() and (selected_annotations or has_expr_order):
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
            if for_m2m and not allow_compiled:
                return False
            conn = connections[db_alias]
            if not conn.features.supports_over_clause:
                return False
            if has_excl and not conn.features.supports_frame_exclusion:
                return False
            if has_bounded and conn.features.only_supports_unbounded_with_preceding_and_following:
                return False
    if for_m2m and not allow_compiled and plan.has_group_by():
        gb_items = getattr(qs, "_native_group_by", ())
        if not gb_items or any(k != "col" for k, _ in gb_items):
            return False
    select_related_keys = getattr(qs, "_native_select_related", ())
    if select_related_keys and not allow_select_related:
        return False
    deferred = getattr(qs, "_native_deferred", (frozenset(), True))
    is_deferred_active = bool(deferred[0])
    joins_by_key = getattr(qs, "_native_joins", {})
    if select_related_keys:
        joins_by_key = joins_by_key | qs._native_related_joins
    from stochelo.patch import _resolve_deferred_projection

    if is_deferred_active:
        if not allow_deferred:
            return False
        try:
            ok_def, base_specs, rel_specs_by_key = _resolve_deferred_projection(
                target_schema,
                deferred,
                select_related_keys,
                joins_by_key,
            )
        except FieldError:
            return False
        if not ok_def or base_specs is None or rel_specs_by_key is None:
            return False
        if required_attname is not None and not any(
            s.attname == required_attname for s in base_specs
        ):
            if HAS_FETCH_MODES:
                from django.db.models.fetch_modes import FETCH_RAISE

                if qs._fetch_mode is FETCH_RAISE:
                    return False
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
    if plan.is_distinct() and not compiled_m2m:
        selected_set = {(s.parent_join_key, s.column) for s in base_specs}
        for jk in select_related_keys:
            for t_spec in rel_specs_by_key[jk]:
                selected_set.add((resolve_mti_join_key(jk, t_spec.parent_join_key), t_spec.column))
        if any(ref not in selected_set for ref in plan.effective_order_refs()):
            return False
    if not allow_compiled and getattr(qs, "_native_for_update", None) is not None:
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
    fetch_mode: Any = None,
) -> tuple[bool, list[Model]]:
    from stochelo.patch import _can_execute_plan, _clone_native_queryset

    exec_qs = _clone_native_queryset(source_qs, exec_plan, exec_ops)
    exec_qs._db = db_alias
    exec_qs._prefetch_related_lookups = ()
    exec_qs._prefetch_done = True
    if HAS_FETCH_MODES and fetch_mode is not None:
        exec_qs._fetch_mode = fetch_mode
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


def _partition_uncached(
    instances: list[Model],
    cur_model: type[Model],
    cache_name: str,
    to_attr: str | None,
    *,
    is_multi: bool,
) -> tuple[list[Model], list[Model]]:
    if to_attr is not None:
        is_cp = isinstance(getattr(cur_model, to_attr, None), cached_property)
        return partition_uncached_prefetch(instances, 2, to_attr, is_cp, is_multi)
    return partition_uncached_prefetch(
        instances, 1 if is_multi else 0, cache_name, False, is_multi
    )


def _partition_model_prefetch(
    instances: list[Model],
    cur_model: type[Model],
    cache_name: str,
    to_attr: str | None,
    custom_qs: QuerySet | None,
    *,
    is_multi: bool,
) -> tuple[list[Model], list[Model], str | None, QuerySet | None]:
    pending, cached = _partition_uncached(
        instances, cur_model, cache_name, to_attr, is_multi=is_multi
    )
    if to_attr is not None and not pending and not is_multi:
        if HAS_FETCH_MODES and instances[0]._state.fetch_mode is models.FETCH_RAISE:
            for instance in instances:
                getattr(instance, cache_name)
        pending, cached = _partition_uncached(
            instances, cur_model, cache_name, None, is_multi=False
        )
        return pending, cached, None, None
    return pending, cached, to_attr, custom_qs


def _extract_and_prep_keys(
    uncached: list[Model],
    attr_name: str,
    key_spec: FieldSpec,
    *,
    need_exact_map: bool,
) -> tuple[bool, list[Any], list[Any], dict[Any, Any] | None]:
    unique_keys = extract_unique_nonnull_attr(uncached, attr_name)
    if not unique_keys:
        return True, unique_keys, unique_keys, None
    if key_spec.is_fast_int and validate_fast_prefetch_keys(
        unique_keys, True, key_spec.int_min, key_spec.int_max
    ):
        return True, unique_keys, unique_keys, None
    if key_spec.is_fast_str and validate_fast_prefetch_keys(unique_keys, False):
        return True, unique_keys, unique_keys, None
    prepped_in_list: list[Any] = []
    prepped_exact_by_key: dict[Any, Any] | None = {} if need_exact_map else None
    for val in unique_keys:
        ok_in, p_in = _prep_prefetch_key(key_spec, val, "in")
        if not ok_in:
            return False, [], [], None
        prepped_in_list.append(p_in)
        if prepped_exact_by_key is not None:
            ok_ex, p_ex = _prep_prefetch_key(key_spec, val, "exact")
            if not ok_ex:
                return False, [], [], None
            prepped_exact_by_key[val] = p_ex
    return True, unique_keys, prepped_in_list, prepped_exact_by_key


def _build_prefetch_qs_template_dict(
    source_qs: QuerySet | None,
    target_schema: ModelNativeSchema,
    db_alias: str,
    order_explicit: bool,
    preserve_qs_state: bool,
) -> tuple[dict[str, Any], bool]:
    if preserve_qs_state and source_qs is not None:
        from stochelo.patch import (
            _MASK_CLONE_MUTABLE,
            _MASK_STICKY_FILTER,
            _MASK_STICKY_MV,
        )

        d = source_qs.__dict__.copy()
        d["_db"] = db_alias
        d["_query"] = None
        d["_prefetch_done"] = True
        d["_defer_next_filter"] = False
        d["_deferred_filter"] = None
        if HAS_FETCH_MODES:
            d["_cloning_enabled"] = True
        d.pop("_native_fallback_reason", None)
        mask = d.get("_native_state_mask", 0)
        if mask & (_MASK_STICKY_FILTER | _MASK_STICKY_MV):
            was_sticky = bool(d.pop("_native_filter_is_sticky", False))
            mask &= ~_MASK_STICKY_FILTER
            if not was_sticky and (mask & _MASK_STICKY_MV):
                d.pop("_native_sticky_used_mv", None)
                mask &= ~_MASK_STICKY_MV
            d["_native_state_mask"] = mask
        if source_qs._sticky_filter:
            d["_native_filter_is_sticky"] = True
            d["_sticky_filter"] = False
            d["_native_state_mask"] = mask | _MASK_STICKY_FILTER
        copy_mutable = bool(
            (d.get("_native_state_mask", 0) & _MASK_CLONE_MUTABLE)
            or ("_native_order_joins" in d and d["_native_order_joins"])
        )
        return d, copy_mutable

    lookups = source_qs._prefetch_related_lookups if source_qs is not None else ()
    base_qs_dict = target_schema._base_qs_dict
    if base_qs_dict is not None:
        d = base_qs_dict.copy()
        d["_db"] = db_alias
        d["_prefetch_done"] = True
        d["_prefetch_related_lookups"] = lookups
        if HAS_FETCH_MODES and source_qs is not None:
            d["_fetch_mode"] = getattr(source_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        if order_explicit:
            d["_native_order_explicit"] = True
        return d, False

    d = {
        "model": target_schema.model,
        "_db": db_alias,
        "_hints": None,
        "_query": None,
        "_result_cache": None,
        "_sticky_filter": False,
        "_for_write": False,
        "_prefetch_related_lookups": lookups,
        "_prefetch_done": True,
        "_known_related_objects": None,
        "_iterable_class": ModelIterable,
        "_fields": None,
        "_defer_next_filter": False,
        "_deferred_filter": None,
        "_native_plan": None,
        "_native_ops": _OPS_EMPTY,
        "_native_schema": target_schema,
        "_native_select_keys": target_schema.attnames,
        "_native_select_refs": target_schema.select_refs,
        "_native_select_items": target_schema.default_select_items,
    }
    if HAS_FETCH_MODES:
        d["_fetch_mode"] = (
            getattr(source_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
            if source_qs is not None
            else DEFAULT_FETCH_MODE
        )
        d["_cloning_enabled"] = True
    copy_mutable = False
    if target_schema.parent_joins:
        from stochelo.patch import _MASK_JOINS

        d["_native_joins"] = {e.join_key: e for e in target_schema.parent_joins}
        d["_native_state_mask"] = _MASK_JOINS
        copy_mutable = True
    if order_explicit:
        d["_native_order_explicit"] = True
    return d, copy_mutable


def _ensure_prefetched_cache(obj: Model) -> dict[str, Any]:
    cache = getattr(obj, "_prefetched_objects_cache", None)
    if cache is None:
        cache = {}
        obj._prefetched_objects_cache = cache
    return cache


def _get_generic_fk_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.fields")
    return getattr(mod, "GenericForeignKey", None) if mod is not None else None


def _get_generic_fk_desc_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.fields")
    return getattr(mod, "GenericForeignKeyDescriptor", None) if mod is not None else None


def _get_generic_prefetch_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.prefetch")
    return getattr(mod, "GenericPrefetch", None) if mod is not None else None


def _get_content_type_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.models")
    return getattr(mod, "ContentType", None) if mod is not None else None


def _get_generic_rel_desc_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.fields")
    return getattr(mod, "ReverseGenericManyToOneDescriptor", None) if mod is not None else None


def _resolve_standard_gfk(cur_model: type[Model], attr_name: str) -> Any | None:
    gfk_cls = _get_generic_fk_cls()
    if gfk_cls is None:
        return None
    desc = getattr(cur_model, attr_name, None)
    if desc is None:
        return None
    desc_cls = _get_generic_fk_desc_cls()
    if desc_cls is not None and isinstance(desc, desc_cls):
        field = getattr(desc, "field", None)
        if (
            field is None
            or not isinstance(field, gfk_cls)
            or type(desc).get_prefetch_querysets is not desc_cls.get_prefetch_querysets
            or type(desc).is_cached is not desc_cls.is_cached
            or type(field).get_content_type is not gfk_cls.get_content_type
            or type(field).is_cached is not gfk_cls.is_cached
            or type(field).get_cached_value is not gfk_cls.get_cached_value
            or type(field).set_cached_value is not gfk_cls.set_cached_value
        ):
            return None
        return field
    if (
        not isinstance(desc, gfk_cls)
        or type(desc).get_prefetch_querysets is not gfk_cls.get_prefetch_querysets
        or type(desc).get_content_type is not gfk_cls.get_content_type
        or type(desc).is_cached is not gfk_cls.is_cached
        or type(desc).get_cached_value is not gfk_cls.get_cached_value
        or type(desc).set_cached_value is not gfk_cls.set_cached_value
    ):
        return None
    return desc


def _unpack_prefetch_lookup(
    lookup: Any,
) -> tuple[bool, str, str, QuerySet | None, Any | None, bool, str | None]:
    gp_cls = _get_generic_prefetch_cls()
    if isinstance(lookup, Prefetch):
        through = lookup.prefetch_through
        prefetch_to = lookup.prefetch_to
        leaf_to_attr = lookup.to_attr
        if gp_cls is not None and isinstance(lookup, gp_cls):
            raw_qss = lookup.querysets
            if raw_qss is None:
                return True, through, prefetch_to, None, None, False, leaf_to_attr
            if isinstance(raw_qss, (list, tuple)):
                if not raw_qss:
                    return True, through, prefetch_to, None, raw_qss, False, leaf_to_attr
                if len(raw_qss) == 1 and isinstance(raw_qss[0], QuerySet):
                    return (
                        True,
                        through,
                        prefetch_to,
                        _maybe_recover_prefetch_qs(raw_qss[0]),
                        raw_qss,
                        False,
                        leaf_to_attr,
                    )
                return True, through, prefetch_to, None, raw_qss, True, leaf_to_attr
            return True, through, prefetch_to, None, raw_qss, True, leaf_to_attr
        custom_qs = (
            _maybe_recover_prefetch_qs(lookup.queryset)
            if lookup.queryset is not None
            else None
        )
        custom_querysets = [lookup.queryset] if lookup.queryset is not None else None
        return True, through, prefetch_to, custom_qs, custom_querysets, False, leaf_to_attr
    if isinstance(lookup, str):
        return True, lookup, lookup, None, None, False, None
    return False, "", "", None, None, False, None


def _prep_gfk_pk_keys(
    raw_keys: list[Any],
    target_pk_spec: FieldSpec,
) -> tuple[bool, list[Any], list[Any]]:
    if not raw_keys:
        return True, [], []
    if target_pk_spec.is_fast_int and validate_fast_prefetch_keys(
        raw_keys, True, target_pk_spec.int_min, target_pk_spec.int_max
    ):
        return True, raw_keys, raw_keys
    if target_pk_spec.is_fast_str and validate_fast_prefetch_keys(raw_keys, False):
        return True, raw_keys, raw_keys

    prepped_list: list[Any] = []
    valid_raw: list[Any] = []
    seen_prepped: set[Any] = set()
    for val in raw_keys:
        ok, prepped = _prep_prefetch_key(target_pk_spec, val, "in")
        if ok:
            dedup_key = prepped.value if isinstance(prepped, DeferredDbPrep) else prepped
            try:
                is_new = dedup_key not in seen_prepped
                if is_new:
                    seen_prepped.add(dedup_key)
            except TypeError:
                is_new = True
            if is_new:
                prepped_list.append(prepped)
            valid_raw.append(val)
            continue

        if (
            (target_pk_spec.is_fast_int and isinstance(val, (str, int)) and not isinstance(val, bool))
            or (target_pk_spec.is_uuid and isinstance(val, (str, int)) and not isinstance(val, bool))
            or (target_pk_spec.is_decimal and isinstance(val, str))
            or (target_pk_spec.is_date and isinstance(val, str))
            or (target_pk_spec.is_time and isinstance(val, str))
        ):
            continue
        return False, [], []
    return True, prepped_list, valid_raw


def _prepare_gfk_ct_tasks(
    uncached: list[Model],
    cur_model: type[Model],
    gfk: Any,
    custom_querysets: Any | None,
) -> tuple[bool, tuple[str, str, list[dict[str, Any]]] | None]:
    ct_cls = _get_content_type_cls()
    if ct_cls is None:
        return False, None

    custom_queryset_dict: dict[int, QuerySet] = {}
    if custom_querysets is not None:
        for qs in custom_querysets:
            if not isinstance(qs, QuerySet):
                return False, None
            qs_db = qs._db or router.db_for_read(qs.model, **(qs._hints or {}))
            ct_id = gfk.get_content_type(model=qs.model, using=qs_db).pk
            if ct_id in custom_queryset_dict:
                raise ValueError("Only one queryset is allowed for each content type.")
            custom_queryset_dict[ct_id] = _maybe_recover_prefetch_qs(qs)

    ct_attname = cur_model._meta.get_field(gfk.ct_field).attname
    fk_field = gfk.fk_field
    ct_groups = extract_gfk_groups(uncached, ct_attname, fk_field)

    ct_tasks: list[dict[str, Any]] = []
    for ct_id, raw_fkeys, sample_parent in ct_groups:
        ct = gfk.get_content_type(id=ct_id, using=sample_parent._state.db)
        ct_model_cls = ct.model_class()
        if ct_model_cls is None:
            ct_tasks.append({"stale": True, "ct_id": ct_id})
            continue

        explicit_qs: QuerySet | None = None
        if ct_id in custom_queryset_dict:
            c_qs = custom_queryset_dict[ct_id]
            explicit_qs = c_qs
            target_model = c_qs.model
            target_db = c_qs._db or router.db_for_read(target_model, **(c_qs._hints or {}))
            target_conn = connections[target_db]
            if not is_supported_native_vendor(target_conn):
                return False, None
            target_schema = get_native_schema(target_model)
            if target_schema is None or (target_schema.is_mti and not target_schema.parent_joins):
                return False, None
            if not _is_compatible_custom_qs(
                c_qs,
                target_schema,
                target_db,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                required_attname=target_schema.pk_spec.attname,
                hints_instance=None,
            ):
                return False, None
            source_qs: QuerySet | None = c_qs
            base_plan = c_qs._native_plan
            base_ops = c_qs._native_ops
            base_joins = dict(getattr(c_qs, "_native_joins", {}))
            extra_lookups = _copy_prefetch_lookups(c_qs)
        else:
            target_model = ct_model_cls
            target_schema = get_native_schema(target_model)
            if target_schema is None or (target_schema.is_mti and not target_schema.parent_joins):
                return False, None
            mgr = target_model._base_manager
            if _is_plain_manager(mgr):
                target_db = router.db_for_read(target_model)
                target_conn = connections[target_db]
                if not is_supported_native_vendor(target_conn):
                    return False, None
                source_qs = None
                base_plan, base_joins = make_initial_plan(target_schema)
                base_ops = _OPS_EMPTY
                extra_lookups = ()
            else:
                default_qs = _maybe_recover_prefetch_qs(mgr.all())
                target_db = default_qs._db or router.db_for_read(
                    target_model, **(default_qs._hints or {})
                )
                target_conn = connections[target_db]
                if not is_supported_native_vendor(target_conn):
                    return False, None
                if not _is_compatible_custom_qs(
                    default_qs,
                    target_schema,
                    target_db,
                    allow_joins=True,
                    allow_select_related=True,
                    allow_deferred=True,
                    required_attname=target_schema.pk_spec.attname,
                    hints_instance=None,
                ):
                    return False, None
                source_qs = default_qs
                base_plan = default_qs._native_plan
                base_ops = default_qs._native_ops
                base_joins = dict(getattr(default_qs, "_native_joins", {}))
                extra_lookups = _copy_prefetch_lookups(default_qs)

        target_pk_spec = target_schema.pk_spec
        if not _is_supported_pk_spec(target_pk_spec):
            return False, None

        ok_keys, prepped_pks, valid_raw_pks = _prep_gfk_pk_keys(raw_fkeys, target_pk_spec)
        if not ok_keys:
            return False, None

        needs_rich = _qs_needs_rich_exec(source_qs, base_plan)
        if prepped_pks:
            in_filter = NativeFilter.atom(
                target_pk_spec.column, "in", prepped_pks, target_pk_spec.parent_join_key
            )
            exec_plan = (
                base_plan.with_filter(in_filter, False)
                if needs_rich
                else base_plan.with_order_by([]).with_filter(in_filter, False)
            )
        else:
            exec_plan = None

        ct_tasks.append(
            {
                "stale": False,
                "ct_id": ct_id,
                "ct_model_cls": ct_model_cls,
                "target_model": target_model,
                "target_schema": target_schema,
                "target_pk_spec": target_pk_spec,
                "target_db": target_db,
                "target_conn": target_conn,
                "source_qs": source_qs,
                "base_plan": base_plan,
                "base_ops": base_ops,
                "base_joins": base_joins,
                "extra_lookups": extra_lookups,
                "explicit_qs": explicit_qs,
                "needs_rich": needs_rich,
                "valid_raw_pks": valid_raw_pks,
                "exec_plan": exec_plan,
                "match_class_ok": target_model is ct_model_cls,
                "fetch_mode": getattr(uncached[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
                if HAS_FETCH_MODES
                else None,
            }
        )

    return True, (ct_attname, fk_field, ct_tasks)


def _build_gfk_wire_item(
    task: dict[str, Any],
) -> tuple[Any, int, bool, tuple[Any, ...]] | None:
    if task["stale"] or task["needs_rich"] or task["exec_plan"] is None:
        return None
    target_schema: ModelNativeSchema = task["target_schema"]
    if target_schema.is_mti:
        return None
    target_conn = task["target_conn"]
    target_db = task["target_db"]
    exec_plan = task["exec_plan"]
    tz_key = _wire_tz_cache_key(target_conn) if target_schema.has_tz_sensitive_field else None
    eligible, coercions_b, use_inline, custom_converters = _get_model_wire_meta_hybrid(
        target_schema, target_conn, tz_key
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
                target_db,
                target_schema.attnames,
                coercions_b,
                use_inline,
            ),
        )
        return wire_item, 0, can_native, custom_converters
    wire_item = (exec_plan, 1, (coercions_b,))
    return wire_item, 1, can_native, custom_converters


def _hydrate_pipelined_model_output(
    raw_out: Any,
    wire_mode: int,
    target_schema: ModelNativeSchema,
    target_db: str,
    target_conn: Any,
    can_native: bool,
    custom_converters: tuple[Any, ...],
    fetch_mode: Any = None,
) -> list[Model]:
    if wire_mode == 0:
        apply_fetch_mode_to_models(raw_out, fetch_mode)
        return raw_out
    rows = raw_out
    if custom_converters and rows:
        rows = apply_row_converters(rows, list(custom_converters), target_conn)
    if can_native:
        objs = hydrate_models(
            target_schema.model,
            ModelState,
            target_db,
            target_schema.attnames,
            [False] * len(target_schema.attnames),
            rows,
        )
        apply_fetch_mode_to_models(objs, fetch_mode)
        return objs
    return _hydrate_wire_rows_from_db(
        target_schema.model,
        target_db,
        target_schema.attnames,
        (),
        [],
        rows,
        fetch_mode=fetch_mode,
    )


def _execute_single_gfk_ct_task(task: dict[str, Any]) -> tuple[bool, list[Model]]:
    if task["stale"]:
        return True, []
    exec_plan = task["exec_plan"]
    if exec_plan is None:
        record_native_execution(empty_short_circuit=True)
        return True, []
    target_schema: ModelNativeSchema = task["target_schema"]
    target_pk_spec: FieldSpec = task["target_pk_spec"]
    target_db: str = task["target_db"]
    target_conn = task["target_conn"]
    task_fetch_mode = task.get("fetch_mode")
    if task["needs_rich"]:
        source_qs = task["source_qs"]
        assert source_qs is not None
        exec_ops = _push_op(
            task["base_ops"],
            "filter",
            (False, (), {f"{target_pk_spec.attname}__in": task["valid_raw_pks"]}),
        )
        return _execute_rich_prefetch_qs(
            source_qs,
            exec_plan,
            exec_ops,
            target_db,
            clear_ordering=False,
            required_attname=target_pk_spec.attname,
            fetch_mode=task_fetch_mode,
        )

    wire_ok, wire_objs = try_execute_wire_plan_models(
        target_conn, target_schema, target_db, exec_plan, fetch_mode=task_fetch_mode
    )
    if wire_ok and wire_objs is not None:
        record_native_execution(
            empty_short_circuit=(not wire_objs and exec_plan.is_known_empty())
        )
        return True, wire_objs

    is_empty, sql_str, params = exec_plan.compile_select(target_conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return True, []
    with target_conn.cursor() as cursor:
        cursor.execute(sql_str, resolve_db_params(params, target_conn))
        rows = cursor.fetchall()
    base_joins = task["base_joins"]
    bool_mask, converters = (
        resolve_colref_converters(
            target_schema, target_schema.select_refs, base_joins, target_conn
        )
        if target_schema.is_mti
        else resolve_column_converters(target_schema, target_schema.columns, target_conn)
    )
    if converters:
        rows = apply_row_converters(rows, converters, target_conn)
    if can_hydrate_model_natively(target_schema):
        objs = hydrate_models(
            target_schema.model,
            ModelState,
            target_db,
            target_schema.attnames,
            list(bool_mask),
            rows,
        )
        apply_fetch_mode_to_models(objs, task_fetch_mode)
    else:
        objs = hydrate_models_from_db(
            target_schema.model,
            target_db,
            target_schema.attnames,
            list(bool_mask),
            rows,
            fetch_mode=task_fetch_mode,
        )
    record_native_execution(empty_short_circuit=False)
    return True, objs


def _prefetch_generic_fk(
    instances: list[Model],
    cur_model: type[Model],
    gfk: Any,
    custom_querysets: Any | None,
    to_attr: str | None,
) -> tuple[
    bool,
    list[Model],
    list[tuple[list[Model], tuple[Any, ...], tuple[type[Model], str], str]],
]:
    uncached, already_objs = _partition_uncached(
        instances, cur_model, gfk.name, to_attr, is_multi=False
    )
    if not uncached:
        return True, already_objs, []

    ok, prepared = _prepare_gfk_ct_tasks(uncached, cur_model, gfk, custom_querysets)
    if not ok or prepared is None:
        return False, [], []

    ct_attname, fk_field, ct_tasks = prepared
    results_by_task_idx: dict[int, list[Model]] = {}

    pipe_by_db: dict[str, list[tuple[int, dict[str, Any], Any, int, bool, tuple[Any, ...]]]] = {}
    for task_idx, task in enumerate(ct_tasks):
        if task["stale"] or task["exec_plan"] is None or task["exec_plan"].is_known_empty():
            continue
        if not can_pipeline_pg_batch(task["target_conn"]):
            continue
        built = _build_gfk_wire_item(task)
        if built is None:
            continue
        wire_item, wire_mode, can_native, custom_converters = built
        pipe_by_db.setdefault(task["target_db"], []).append(
            (task_idx, task, wire_item, wire_mode, can_native, custom_converters)
        )

    for _, pipe_entries in pipe_by_db.items():
        if len(pipe_entries) < 2:
            continue
        target_conn = pipe_entries[0][1]["target_conn"]
        wire_ok, batch_outputs = try_execute_wire_pipelined_batch(
            target_conn, [e[2] for e in pipe_entries]
        )
        if wire_ok and batch_outputs is not None and len(batch_outputs) == len(pipe_entries):
            for entry, raw_out in zip(pipe_entries, batch_outputs):
                task_idx, task, _, wire_mode, can_native, custom_converters = entry
                hydrated = _hydrate_pipelined_model_output(
                    raw_out,
                    wire_mode,
                    task["target_schema"],
                    task["target_db"],
                    task["target_conn"],
                    can_native,
                    custom_converters,
                    fetch_mode=task.get("fetch_mode"),
                )
                results_by_task_idx[task_idx] = hydrated
                record_native_execution(
                    empty_short_circuit=(not hydrated and task["exec_plan"].is_known_empty())
                )

    for task_idx, task in enumerate(ct_tasks):
        if task_idx in results_by_task_idx:
            continue
        ok_exec, ct_objs = _execute_single_gfk_ct_task(task)
        if not ok_exec:
            return False, [], []
        results_by_task_idx[task_idx] = ct_objs

    targets_by_ct: list[tuple[Any, str, list[Model]]] = []
    all_hydrated_objs: list[Model] = []
    ct_deferred_extras: list[
        tuple[list[Model], tuple[Any, ...], tuple[type[Model], str], str, Any]
    ] = []
    for task_idx, task in enumerate(ct_tasks):
        ct_objs = results_by_task_idx[task_idx]
        if task["stale"]:
            continue
        all_hydrated_objs.extend(ct_objs)
        if ct_objs and task["match_class_ok"]:
            targets_by_ct.append((task["ct_id"], task["target_pk_spec"].attname, ct_objs))
        if ct_objs and task["extra_lookups"]:
            ct_deferred_extras.append(
                (
                    ct_objs,
                    task["extra_lookups"],
                    (task["target_model"], gfk.name),
                    task["target_db"],
                    task["explicit_qs"],
                )
            )

    attach_prefetch_gfk(
        uncached,
        targets_by_ct,
        ct_attname,
        fk_field,
        gfk.name,
        to_attr,
    )

    return True, all_hydrated_objs, ct_deferred_extras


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

    uncached, already_objs, to_attr, custom_qs = _partition_model_prefetch(
        instances, cur_model, fk.fk_name, to_attr, custom_qs, is_multi=False
    )
    if not uncached:
        return True, already_objs, ()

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

    ok_keys, unique_keys, prepped_keys, _ = _extract_and_prep_keys(
        uncached, fk.fk_attname, target_spec, need_exact_map=False
    )
    if not ok_keys:
        return False, [], ()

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
            eff_fm = (
                getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                if custom_qs is not None
                else getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
            ) if HAS_FETCH_MODES else None
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                db_alias,
                clear_ordering=True,
                required_attname=fk.target_attname,
                fetch_mode=eff_fm,
            )
            if not ok_rich:
                return False, [], ()
        else:
            eff_fm = (
                getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                if custom_qs is not None
                else getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
            ) if HAS_FETCH_MODES else None
            wire_ok, wire_objs = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan, fetch_mode=eff_fm
            )
            if wire_ok and wire_objs is not None:
                hydrated_objs = wire_objs
                record_native_execution(
                    empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    wire_ok, wire_objs = try_execute_wire_model_select(
                        conn, target_schema, db_alias, sql_str, params, fetch_mode=eff_fm
                    )
                    if wire_ok and wire_objs is not None:
                        hydrated_objs = wire_objs
                        record_native_execution(empty_short_circuit=False)
                    else:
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
                            apply_fetch_mode_to_models(hydrated_objs, eff_fm)
                        else:
                            hydrated_objs = hydrate_models_from_db(
                                target_schema.model,
                                db_alias,
                                target_schema.attnames,
                                list(bool_mask),
                                rows,
                                fetch_mode=eff_fm,
                            )
                        record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    attach_prefetch_forward_fk(
        uncached,
        hydrated_objs,
        fk.fk_attname,
        fk.target_attname,
        fk.fk_name,
        to_attr,
        reverse_cache_name=fk.reverse_cache_name,
    )

    return True, hydrated_objs, extra_lookups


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

    uncached, already_objs, to_attr, custom_qs = _partition_model_prefetch(
        instances, cur_model, rev.cache_name, to_attr, custom_qs, is_multi=False
    )
    if not uncached:
        return True, already_objs, ()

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

    ok_keys, unique_keys, prepped_keys, _ = _extract_and_prep_keys(
        uncached, rev.source_attname, target_fk_spec, need_exact_map=False
    )
    if not ok_keys:
        return False, [], ()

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
            eff_fm = (
                getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                if custom_qs is not None
                else getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
            ) if HAS_FETCH_MODES else None
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                db_alias,
                clear_ordering=True,
                required_attname=rev.target_fk_attname,
                fetch_mode=eff_fm,
            )
            if not ok_rich:
                return False, [], ()
        else:
            eff_fm = (
                getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                if custom_qs is not None
                else getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
            ) if HAS_FETCH_MODES else None
            wire_ok, wire_objs = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan, fetch_mode=eff_fm
            )
            if wire_ok and wire_objs is not None:
                hydrated_objs = wire_objs
                record_native_execution(
                    empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    wire_ok, wire_objs = try_execute_wire_model_select(
                        conn, target_schema, db_alias, sql_str, params, fetch_mode=eff_fm
                    )
                    if wire_ok and wire_objs is not None:
                        hydrated_objs = wire_objs
                        record_native_execution(empty_short_circuit=False)
                    else:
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
                            apply_fetch_mode_to_models(hydrated_objs, eff_fm)
                        else:
                            hydrated_objs = hydrate_models_from_db(
                                target_schema.model,
                                db_alias,
                                target_schema.attnames,
                                list(bool_mask),
                                rows,
                                fetch_mode=eff_fm,
                            )
                        record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    attach_prefetch_reverse_o2o(
        uncached,
        hydrated_objs,
        rev.source_attname,
        rev.target_fk_attname,
        rev.cache_name,
        to_attr,
        child_back_link_name=rev.target_fk_name,
    )

    return True, hydrated_objs, extra_lookups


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

    uncached, already_objs = _partition_uncached(
        instances, cur_model, rev.cache_name, to_attr, is_multi=True
    )
    if not uncached:
        return True, already_objs, ()

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, rev.source_attname, target_fk_spec, need_exact_map=(to_attr is None)
    )
    if not ok_keys:
        return False, [], ()

    skip_back_link = any(
        (lkp.prefetch_to if isinstance(lkp, Prefetch) else lkp).split("__", 1)[0]
        == rev.target_fk_name
        for lkp in extra_lookups
        if isinstance(lkp, (str, Prefetch))
    )
    back_link_name = None if skip_back_link else rev.target_fk_name
    needs_rich_exec = _qs_needs_rich_exec(source_qs, base_plan)

    all_children: list[Model] = []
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
        else:
            exec_plan, _ = attach_default_ordering_joins(
                exec_plan,
                target_schema,
                getattr(source_qs, "_native_joins", {}) if source_qs is not None else base_joins,
                bool(order_explicit),
                getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
            )
            eff_fm = (
                getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                if (HAS_FETCH_MODES and custom_qs is not None)
                else None
            )
            wire_ok, wire_children = try_execute_wire_plan_models(
                conn, target_schema, db_alias, exec_plan, fetch_mode=eff_fm
            )
            if wire_ok and wire_children is not None:
                all_children = wire_children
                record_native_execution(
                    empty_short_circuit=(not all_children and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
                if not is_empty:
                    wire_ok, wire_children = try_execute_wire_model_select(
                        conn, target_schema, db_alias, sql_str, params, fetch_mode=eff_fm
                    )
                    if wire_ok and wire_children is not None:
                        all_children = wire_children
                        record_native_execution(empty_short_circuit=False)
                    else:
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
                            all_children = hydrate_models(
                                target_schema.model,
                                ModelState,
                                db_alias,
                                target_schema.attnames,
                                list(bool_mask),
                                rows,
                            )
                            apply_fetch_mode_to_models(all_children, eff_fm)
                        else:
                            all_children = hydrate_models_from_db(
                                target_schema.model,
                                db_alias,
                                target_schema.attnames,
                                list(bool_mask),
                                rows,
                                fetch_mode=eff_fm,
                            )
                        record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    if to_attr is not None:
        attach_prefetch_reverse_fk(
            uncached,
            all_children,
            rev.source_attname,
            rev.target_fk_attname,
            rev.cache_name,
            to_attr,
            None,
            back_link_name=back_link_name,
        )
    else:
        tmpl_dict, copy_mut = _build_prefetch_qs_template_dict(
            source_qs, target_schema, db_alias, order_explicit, needs_rich_exec
        )
        fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
        fk_parent_jk = fk_spec.parent_join_key if fk_spec is not None else None
        attach_prefetch_reverse_fk(
            uncached,
            all_children,
            rev.source_attname,
            rev.target_fk_attname,
            rev.cache_name,
            None,
            None,
            back_link_name=back_link_name,
            qs_cls=base_qs_cls,
            template_dict=tmpl_dict,
            base_plan=base_plan,
            base_ops=base_ops,
            filter_col=rev.target_fk_col,
            filter_join_key=fk_parent_jk,
            op_filter_key=rev.target_fk_attname,
            known_related_field=rev.target_fk_field,
            prepped_exact_by_key=prepped_exact_by_key,
            copy_mutable_dicts=copy_mut,
        )

    return True, all_children, extra_lookups


def _m2m_cache_edge(target_schema: ModelNativeSchema, m2m: M2MRelSpec) -> JoinEdge | None:
    if m2m.reverse_query_name is None:
        return None
    edges, _, _, _, _ = resolve_join_path(
        target_schema, (m2m.reverse_query_name,), allow_multi_valued=True, for_select_related=False
    )
    if not edges or edges[0].target_schema.model is not m2m.through_model:
        return None
    return edges[0]


def _set_m2m_cache_filter(template: dict[str, Any], through: JoinEdge) -> None:
    from stochelo.patch import _MASK_JOINS, _MASK_STICKY_FILTER, _MASK_STICKY_MV

    used = frozenset((_mv_edge_entry(through),))
    template["_native_joins"] = {**template.get("_native_joins", {}), through.join_key: through}
    template["_native_multi_valued_joins"] = (
        template.get("_native_multi_valued_joins", frozenset()) | used
    )
    template["_native_filter_is_sticky"] = True
    template["_native_sticky_used_mv"] = used
    template["_native_state_mask"] = (
        template.get("_native_state_mask", 0) | _MASK_JOINS | _MASK_STICKY_FILTER | _MASK_STICKY_MV
    )


def _m2m_prefetch_val_alias(desc: Any, m2m: M2MRelSpec) -> str:
    src_field_name = (
        desc.field.m2m_reverse_field_name() if desc.reverse else desc.field.m2m_field_name()
    )
    fk = m2m.through_model._meta.get_field(src_field_name)
    return f"_prefetch_related_val_{fk.local_related_fields[0].attname}"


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
    cache_edge = _m2m_cache_edge(target_schema, m2m) if to_attr is None else None
    if to_attr is None and cache_edge is None:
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

    uncached, already_objs = _partition_uncached(
        instances, cur_model, m2m.cache_name, to_attr, is_multi=True
    )
    if not uncached:
        return True, already_objs, ()

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, m2m.source_attname, src_spec, need_exact_map=(to_attr is None)
    )
    if not ok_keys:
        return False, [], ()

    through_join_key = cache_edge.join_key if cache_edge is not None else "__m2m__"
    joined_plan = base_plan.with_join(
        through_join_key,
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
    if select_related_keys:
        joined_plan, joins_by_key = attach_select_related_joins(source_qs, joined_plan, joins_by_key)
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
    m2m_rows: list[Any] = []
    m2m_key_col_idx: int | None = None
    if unique_keys:
        in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, through_join_key)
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
            model_items.append(("col", (through_join_key, m2m.through_from_col)))
            exec_items = tuple(model_items)
            rust_select_items = _to_rust_select_items(exec_items)
            if is_debug_or_logged(conn):
                rust_select_items = list(rust_select_items)
                rust_select_items[key_col_idx] = (
                    "expr",
                    (
                        _m2m_prefetch_val_alias(desc, m2m),
                        NativeExpr.col(m2m.through_from_col, through_join_key),
                    ),
                )
            exec_plan = joined_plan.with_select_items(rust_select_items).with_filter(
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
                m2m_key_ref = (through_join_key, m2m.through_from_col)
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
                m2m_fm = (
                    getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                    if (HAS_FETCH_MODES and custom_qs is not None)
                    else None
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
                        fetch_mode=m2m_fm,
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
                    apply_fetch_mode_to_models(
                        all_targets,
                        m2m_fm,
                        tuple((rp[0], rp[7]) for rp in rel_payload),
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
                    apply_fetch_mode_to_models(all_targets, m2m_fm)
                m2m_rows = rows
                m2m_key_col_idx = key_col_idx
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)
        else:
            if has_m2m_deferred:
                target_cols = tuple(s.column for s in target_specs)
                target_attnames = tuple(s.attname for s in target_specs)
                base_select_cols = [(s.parent_join_key, s.column) for s in target_specs]
            else:
                target_cols = target_schema.columns
                target_attnames = target_schema.attnames
                base_select_cols = list(target_schema.select_refs)
            if is_debug_or_logged(conn):
                debug_m2m_items: list[tuple[str, Any]] = [
                    ("col", col_ref) for col_ref in base_select_cols
                ]
                debug_m2m_items.append(
                    (
                        "expr",
                        (
                            _m2m_prefetch_val_alias(desc, m2m),
                            NativeExpr.col(m2m.through_from_col, through_join_key),
                        ),
                    )
                )
                exec_plan = joined_plan.with_select_items(debug_m2m_items).with_filter(
                    in_filter, False
                )
            else:
                select_cols = base_select_cols + [(through_join_key, m2m.through_from_col)]
                exec_plan = joined_plan.with_select_columns(select_cols).with_filter(
                    in_filter, False
                )
            exec_plan, _ = attach_default_ordering_joins(
                exec_plan,
                target_schema,
                joins_by_key,
                bool(order_explicit),
                getattr(source_qs, "_native_order_joins", None) if source_qs is not None else None,
            )
            is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
            if not is_empty:
                key_col_idx = len(target_cols)
                keyed_models = None
                wire_used = False
                wire_rows_out: list[tuple[Any, ...]] | None = None
                wire_dbapi_fb = False
                wire_hybrid_convs: list[tuple[int, Any, list[Any]]] = []
                if is_direct_driver_enabled() and not target_schema.is_mti:
                    tz_key = (
                        _wire_tz_cache_key(conn)
                        if (target_schema.has_tz_sensitive_field or src_spec.is_datetime)
                        else None
                    )
                    if has_m2m_deferred:
                        t_exec_items = tuple(("col", (None, s.column)) for s in target_specs)
                        c_vals = _get_base_cols_wire_coercions_hybrid(
                            target_schema, t_exec_items, conn, tz_key
                        )
                        t_ok = bool(c_vals is not None and c_vals[0])
                        base_c_b = c_vals[1] if t_ok and c_vals is not None else b""
                        base_c_convs = c_vals[2] if t_ok and c_vals is not None else ()
                    else:
                        t_ok, base_c_b, use_inline, base_c_convs = _get_model_wire_meta_hybrid(
                            target_schema, conn, tz_key
                        )
                    if t_ok:
                        key_res = _field_hybrid_wire_coercion(
                            src_spec, cur_schema.table, conn, tz_key
                        )
                        if key_res is not None:
                            key_tag, key_conv_entry = key_res
                            full_c_b = base_c_b + bytes((key_tag,))
                            wire_hybrid_convs = list(base_c_convs)
                            if key_conv_entry is not None:
                                wire_hybrid_convs.append(
                                    (key_col_idx, key_conv_entry[0], key_conv_entry[1])
                                )
                            if not has_m2m_deferred and not wire_hybrid_convs:
                                keyed_models = try_execute_wire_models_with_key(
                                    conn, target_schema, db_alias, sql_str, params, full_c_b, use_inline
                                )
                            if keyed_models is None:
                                wire_used, wire_rows_out, wire_dbapi_fb = (
                                    try_execute_wire_coerced_rows(conn, full_c_b, sql_str, params)
                                )
                m2m_fm = (
                    getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                    if (HAS_FETCH_MODES and custom_qs is not None)
                    else None
                )
                if keyed_models is not None:
                    all_targets, rows = keyed_models
                    key_col_idx = None
                    apply_fetch_mode_to_models(all_targets, m2m_fm)
                elif wire_used and wire_rows_out is not None and not wire_dbapi_fb:
                    rows = wire_rows_out
                    if wire_hybrid_convs and rows:
                        rows = apply_row_converters(rows, wire_hybrid_convs, conn)
                    if can_hydrate_model_natively(target_schema):
                        all_targets = hydrate_models(
                            target_schema.model,
                            ModelState,
                            db_alias,
                            target_attnames,
                            [False] * len(target_attnames),
                            rows,
                        )
                        apply_fetch_mode_to_models(all_targets, m2m_fm)
                    else:
                        all_targets = _hydrate_wire_rows_from_db(
                            target_schema.model,
                            db_alias,
                            target_attnames,
                            (),
                            [],
                            rows,
                            fetch_mode=m2m_fm,
                        )
                else:
                    if wire_used and wire_rows_out is not None:
                        rows = wire_rows_out
                    else:
                        with conn.cursor() as cursor:
                            cursor.execute(sql_str, resolve_db_params(params, conn))
                            rows = cursor.fetchall()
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
                        all_targets = hydrate_models(
                            target_schema.model,
                            ModelState,
                            db_alias,
                            target_attnames,
                            list(bool_mask),
                            rows,
                        )
                        apply_fetch_mode_to_models(all_targets, m2m_fm)
                    else:
                        all_targets = hydrate_models_from_db(
                            target_schema.model,
                            db_alias,
                            target_attnames,
                            list(bool_mask),
                            rows,
                            fetch_mode=m2m_fm,
                        )
                m2m_rows = rows
                m2m_key_col_idx = key_col_idx
                record_native_execution(empty_short_circuit=False)
            else:
                record_native_execution(empty_short_circuit=True)

    preserve_m2m_state = has_m2m_deferred or needs_m2m_rich
    if to_attr is not None:
        attach_prefetch_m2m(
            uncached,
            all_targets,
            m2m_rows,
            m2m.source_attname,
            None,
            m2m.cache_name,
            to_attr,
            None,
            None,
            key_col_idx=m2m_key_col_idx,
        )
    else:
        tmpl_dict, _ = _build_prefetch_qs_template_dict(
            source_qs, target_schema, db_alias, order_explicit, preserve_m2m_state
        )
        assert cache_edge is not None
        _set_m2m_cache_filter(tmpl_dict, cache_edge)
        attach_prefetch_m2m(
            uncached,
            all_targets,
            m2m_rows,
            m2m.source_attname,
            None,
            m2m.cache_name,
            None,
            base_qs_cls,
            tmpl_dict,
            key_col_idx=m2m_key_col_idx,
            base_plan=joined_plan,
            base_ops=base_ops,
            filter_col=m2m.through_from_col,
            filter_join_key=cache_edge.join_key,
            op_filter_key=f"{m2m.reverse_query_name}__{m2m.source_attname}",
            prepped_exact_by_key=prepped_exact_by_key,
            copy_mutable_dicts=True,
        )

    return True, all_targets, extra_lookups


def _has_conflicting_or_duplicate_lookups(lookups: tuple[Any, ...]) -> bool:
    gp_cls = _get_generic_prefetch_cls()
    seen_to_prefixes: set[str] = set()
    for lkp in lookups:
        if isinstance(lkp, Prefetch):
            path = lkp.prefetch_through
            has_custom_qs = lkp.queryset is not None or (
                gp_cls is not None and isinstance(lkp, gp_cls) and bool(lkp.querysets)
            )
            prefetch_to = lkp.prefetch_to
        elif isinstance(lkp, str):
            path = lkp
            has_custom_qs = False
            prefetch_to = lkp
        else:
            return True
        if not path or not prefetch_to:
            return True

        to_parts = prefetch_to.split("__")
        to_prefixes = ["__".join(to_parts[: i + 1]) for i in range(len(to_parts))]

        if has_custom_qs and prefetch_to in seen_to_prefixes:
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

    uncached, _ = _partition_uncached(
        instances, cur_model, fk.fk_name, to_attr, is_multi=False
    )
    if not uncached:
        return None

    ok_keys, unique_keys, prepped_keys, _ = _extract_and_prep_keys(
        uncached, fk.fk_attname, target_spec, need_exact_map=False
    )
    if not ok_keys or not unique_keys:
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

    uncached, _ = _partition_uncached(
        instances, cur_model, rev.cache_name, to_attr, is_multi=False
    )
    if not uncached:
        return None

    ok_keys, unique_keys, prepped_keys, _ = _extract_and_prep_keys(
        uncached, rev.source_attname, target_fk_spec, need_exact_map=False
    )
    if not ok_keys or not unique_keys:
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

    uncached, _ = _partition_uncached(
        instances, cur_model, rev.cache_name, to_attr, is_multi=True
    )
    if not uncached:
        return None

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, rev.source_attname, target_fk_spec, need_exact_map=(to_attr is None)
    )
    if not ok_keys or not unique_keys:
        return None

    skip_back_link = any(
        (lkp.prefetch_to if isinstance(lkp, Prefetch) else lkp).split("__", 1)[0]
        == rev.target_fk_name
        for lkp in extra_lookups
        if isinstance(lkp, (str, Prefetch))
    )
    back_link_name = None if skip_back_link else rev.target_fk_name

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
        "extra_lookups": extra_lookups,
        "base_qs_cls": base_qs_cls,
        "source_qs": source_qs,
        "base_plan": base_plan,
        "base_ops": base_ops,
        "order_explicit": order_explicit,
        "prepped_exact_by_key": prepped_exact_by_key,
        "back_link_name": back_link_name,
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
    cache_edge = _m2m_cache_edge(target_schema, m2m) if to_attr is None else None
    if to_attr is None and cache_edge is None:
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

    uncached, _ = _partition_uncached(
        instances, cur_model, m2m.cache_name, to_attr, is_multi=True
    )
    if not uncached:
        return None

    ok_keys, unique_keys, prepped_keys, prepped_exact_by_key = _extract_and_prep_keys(
        uncached, m2m.source_attname, src_spec, need_exact_map=(to_attr is None)
    )
    if not ok_keys or not unique_keys:
        return None

    through_join_key = cache_edge.join_key if cache_edge is not None else "__m2m__"
    joined_plan = base_plan.with_join(
        through_join_key,
        m2m.target_pk_col,
        m2m.through_table,
        m2m.through_to_col,
        False,
        [(m2m.through_from_col, False), (m2m.through_to_col, False)],
        target_pk_spec.parent_join_key,
    )
    select_cols = list(target_schema.select_refs) + [(through_join_key, m2m.through_from_col)]
    in_filter = NativeFilter.atom(m2m.through_from_col, "in", prepped_keys, through_join_key)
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
        "extra_lookups": extra_lookups,
        "base_qs_cls": base_qs_cls,
        "source_qs": source_qs,
        "cache_edge": cache_edge,
        "joined_plan": joined_plan,
        "base_ops": base_ops,
        "order_explicit": order_explicit,
        "prepped_exact_by_key": prepped_exact_by_key,
    }


def _prepare_pipelined_generic_fk(
    instances: list[Model],
    cur_model: type[Model],
    gfk: Any,
    db_alias: str,
    custom_querysets: Any | None,
    to_attr: str | None,
    cur_full_to: str,
    edge_key: tuple[type[Model], str],
    lookup_idx: int,
    is_leaf: bool,
) -> dict[str, Any] | None:
    uncached, _ = _partition_uncached(
        instances, cur_model, gfk.name, to_attr, is_multi=False
    )
    if not uncached:
        return None
    try:
        ok, prepared = _prepare_gfk_ct_tasks(uncached, cur_model, gfk, custom_querysets)
    except Exception:
        return None
    if not ok or prepared is None:
        return None

    ct_attname, fk_field, ct_tasks = prepared
    wire_items: list[Any] = []
    wire_meta: list[tuple[int, int, bool, tuple[Any, ...]]] = []
    for task_idx, task in enumerate(ct_tasks):
        if task["stale"]:
            continue
        exec_plan = task["exec_plan"]
        if exec_plan is None or exec_plan.is_known_empty():
            continue
        if task["target_db"] != db_alias:
            return None
        built = _build_gfk_wire_item(task)
        if built is None:
            return None
        wire_item, wire_mode, can_native, custom_converters = built
        wire_items.append(wire_item)
        wire_meta.append((task_idx, wire_mode, can_native, custom_converters))

    if not wire_items:
        return None

    return {
        "kind": "generic_fk",
        "lookup_idx": lookup_idx,
        "is_leaf": is_leaf,
        "cur_full_to": cur_full_to,
        "edge_key": edge_key,
        "wire_items": wire_items,
        "wire_meta": wire_meta,
        "ct_attname": ct_attname,
        "fk_field": fk_field,
        "ct_tasks": ct_tasks,
        "gfk": gfk,
        "to_attr": to_attr,
        "uncached": uncached,
    }


def _should_follow_prefetch_extra(
    explicit_qs: Any,
    edge_key: tuple[type[Model], str],
    followed_auto: frozenset[tuple[type[Model], str]] | None,
    followed_explicit_qs: tuple[Any, ...],
) -> bool:
    if explicit_qs is not None:
        return not any(prev is explicit_qs for prev in followed_explicit_qs)
    return followed_auto is None or edge_key not in followed_auto


def _try_run_pipelined_top_level_prefetch(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    conn: Any,
    done_queries: dict[str, list[Model]],
    done_prefix: str,
    followed_auto: frozenset[tuple[type[Model], str]] | None,
    followed_explicit_qs: tuple[Any, ...] = (),
) -> tuple[
    set[int],
    dict[
        int,
        list[
            tuple[
                list[Model],
                tuple[Any, ...],
                tuple[type[Model], str],
                str | None,
                str,
                Any,
            ]
        ],
    ],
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
    all_wire_items: list[Any] = []
    seen_full_to: set[str] = set()
    seen_to_attrs: set[str] = set()
    skipped_prefixes: set[str] = set()

    for lookup_idx, lookup in enumerate(lookups):
        (
            ok_lkp,
            through,
            prefetch_to,
            custom_qs,
            custom_querysets,
            is_gp_invalid_non_gfk,
            leaf_to_attr,
        ) = _unpack_prefetch_lookup(lookup)
        if not ok_lkp:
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
        cur_custom_querysets = custom_querysets if is_leaf else None
        cur_gp_invalid_non_gfk = is_gp_invalid_non_gfk if is_leaf else False

        if cur_full_to in done_queries or cur_full_to in seen_full_to:
            continue
        if cur_to_attr is not None:
            destination = getattr_static(cur_model, cur_to_attr, None)
            if cur_to_attr in seen_to_attrs or (
                hasattr(type(destination), "__get__") and not isinstance(destination, cached_property)
            ):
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
            if not cur_gp_invalid_non_gfk:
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
                if not cur_gp_invalid_non_gfk:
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
                    if not cur_gp_invalid_non_gfk:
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
                else:
                    gfk = _resolve_standard_gfk(cur_model, attr_name)
                    if gfk is not None:
                        spec = _prepare_pipelined_generic_fk(
                            instances,
                            cur_model,
                            gfk,
                            db_alias,
                            cur_custom_querysets,
                            cur_to_attr,
                            cur_full_to,
                            edge_key,
                            lookup_idx,
                            is_leaf,
                        )

        if spec is None:
            if not hasattr(cur_model, attr_name) and attr_name not in instances[0].__dict__:
                break
            skipped_prefixes.add(cur_rel_to)
            continue

        spec["explicit_qs"] = cur_custom_qs
        if HAS_FETCH_MODES:
            if spec["kind"] in ("forward_fk", "reverse_o2o"):
                spec["fetch_mode"] = (
                    getattr(cur_custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                    if cur_custom_qs is not None
                    else getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
                )
            elif spec["kind"] == "generic_fk":
                spec["fetch_mode"] = getattr(instances[0]._state, "fetch_mode", DEFAULT_FETCH_MODE)
            else:
                spec["fetch_mode"] = (
                    getattr(cur_custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
                    if cur_custom_qs is not None
                    else DEFAULT_FETCH_MODE
                )
        seen_full_to.add(cur_full_to)
        if cur_to_attr is not None:
            seen_to_attrs.add(cur_to_attr)
        if spec["kind"] == "generic_fk":
            start = len(all_wire_items)
            all_wire_items.extend(spec["wire_items"])
            spec["wire_slice"] = (start, len(all_wire_items))
        else:
            start = len(all_wire_items)
            all_wire_items.append(spec["wire_item"])
            spec["wire_slice"] = (start, start + 1)
        candidates.append(spec)

    if len(all_wire_items) < 2:
        return set(), {}

    wire_ok, batch_outputs = try_execute_wire_pipelined_batch(conn, all_wire_items)
    if not wire_ok or batch_outputs is None or len(batch_outputs) != len(all_wire_items):
        return set(), {}

    pipelined_leaf_indices: set[int] = set()
    deferred_extra_by_lookup: dict[
        int,
        list[
            tuple[
                list[Model],
                tuple[Any, ...],
                tuple[type[Model], str],
                str | None,
                str,
                Any,
            ]
        ],
    ] = {}

    for cand in candidates:
        kind = cand["kind"]
        start, end = cand["wire_slice"]
        to_attr = cand["to_attr"]
        uncached: list[Model] = cand["uncached"]
        cur_full_to = cand["cur_full_to"]

        if kind == "generic_fk":
            gfk = cand["gfk"]
            ct_tasks = cand["ct_tasks"]
            wire_meta = cand["wire_meta"]
            results_by_task_idx: dict[int, list[Model]] = {}
            for (task_idx, wire_mode, can_native, custom_converters), raw_out in zip(
                wire_meta, batch_outputs[start:end]
            ):
                task = ct_tasks[task_idx]
                hydrated = _hydrate_pipelined_model_output(
                    raw_out,
                    wire_mode,
                    task["target_schema"],
                    task["target_db"],
                    task["target_conn"],
                    can_native,
                    custom_converters,
                    fetch_mode=task.get("fetch_mode"),
                )
                results_by_task_idx[task_idx] = hydrated
                record_native_execution(
                    empty_short_circuit=(not hydrated and task["exec_plan"].is_known_empty())
                )
            targets_by_ct: list[tuple[Any, str, list[Model]]] = []
            all_hydrated_objs: list[Model] = []
            for task_idx, task in enumerate(ct_tasks):
                if task["stale"]:
                    continue
                if task_idx not in results_by_task_idx:
                    record_native_execution(empty_short_circuit=True)
                    ct_objs: list[Model] = []
                else:
                    ct_objs = results_by_task_idx[task_idx]
                all_hydrated_objs.extend(ct_objs)
                if ct_objs and task["match_class_ok"]:
                    targets_by_ct.append(
                        (task["ct_id"], task["target_pk_spec"].attname, ct_objs)
                    )
                if ct_objs and task["extra_lookups"]:
                    t_edge = (task["target_model"], gfk.name)
                    t_exp_qs = task["explicit_qs"]
                    if _should_follow_prefetch_extra(
                        t_exp_qs, t_edge, followed_auto, followed_explicit_qs
                    ):
                        deferred_extra_by_lookup.setdefault(cand["lookup_idx"], []).append(
                            (
                                ct_objs,
                                task["extra_lookups"],
                                t_edge,
                                None,
                                task["target_db"],
                                t_exp_qs,
                            )
                        )
            attach_prefetch_gfk(
                uncached,
                targets_by_ct,
                cand["ct_attname"],
                cand["fk_field"],
                gfk.name,
                to_attr,
            )
            next_objs = all_hydrated_objs
            done_queries[cur_full_to] = next_objs
            if cand["is_leaf"]:
                pipelined_leaf_indices.add(cand["lookup_idx"])
            continue

        raw_out = batch_outputs[start]
        target_schema: ModelNativeSchema = cand["target_schema"]
        custom_converters = cand["custom_converters"]
        can_native = cand["can_native"]
        exec_plan = cand["exec_plan"]

        cand_fm = cand.get("fetch_mode")
        if kind == "forward_fk":
            fk: ForwardFkSpec = cand["fk"]
            if cand["wire_mode"] == 0:
                hydrated_objs: list[Model] = raw_out
                apply_fetch_mode_to_models(hydrated_objs, cand_fm)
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
                    apply_fetch_mode_to_models(hydrated_objs, cand_fm)
                else:
                    hydrated_objs = _hydrate_wire_rows_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        (),
                        [],
                        rows,
                        fetch_mode=cand_fm,
                    )
            attach_prefetch_forward_fk(
                uncached,
                hydrated_objs,
                fk.fk_attname,
                fk.target_attname,
                fk.fk_name,
                to_attr,
                reverse_cache_name=fk.reverse_cache_name,
            )
            next_objs = hydrated_objs
            record_native_execution(
                empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
            )

        elif kind == "reverse_o2o":
            rev: ReverseRelSpec = cand["rev"]
            if cand["wire_mode"] == 0:
                hydrated_objs = raw_out
                apply_fetch_mode_to_models(hydrated_objs, cand_fm)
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
                    apply_fetch_mode_to_models(hydrated_objs, cand_fm)
                else:
                    hydrated_objs = _hydrate_wire_rows_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        (),
                        [],
                        rows,
                        fetch_mode=cand_fm,
                    )
            attach_prefetch_reverse_o2o(
                uncached,
                hydrated_objs,
                rev.source_attname,
                rev.target_fk_attname,
                rev.cache_name,
                to_attr,
                child_back_link_name=rev.target_fk_name,
            )
            next_objs = hydrated_objs
            record_native_execution(
                empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
            )

        elif kind == "reverse_fk":
            rev = cand["rev"]
            if cand["wire_mode"] == 0:
                all_children: list[Model] = raw_out
                apply_fetch_mode_to_models(all_children, cand_fm)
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
                    apply_fetch_mode_to_models(all_children, cand_fm)
                else:
                    all_children = _hydrate_wire_rows_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        (),
                        [],
                        rows,
                        fetch_mode=cand_fm,
                    )
            if to_attr is not None:
                attach_prefetch_reverse_fk(
                    uncached,
                    all_children,
                    rev.source_attname,
                    rev.target_fk_attname,
                    rev.cache_name,
                    to_attr,
                    None,
                    back_link_name=cand["back_link_name"],
                )
            else:
                tmpl_dict, copy_mut = _build_prefetch_qs_template_dict(
                    cand["source_qs"],
                    target_schema,
                    db_alias,
                    cand["order_explicit"],
                    False,
                )
                fk_spec = target_schema.fields_by_column.get(rev.target_fk_col)
                fk_parent_jk = fk_spec.parent_join_key if fk_spec is not None else None
                attach_prefetch_reverse_fk(
                    uncached,
                    all_children,
                    rev.source_attname,
                    rev.target_fk_attname,
                    rev.cache_name,
                    None,
                    None,
                    back_link_name=cand["back_link_name"],
                    qs_cls=cand["base_qs_cls"],
                    template_dict=tmpl_dict,
                    base_plan=cand["base_plan"],
                    base_ops=cand["base_ops"],
                    filter_col=rev.target_fk_col,
                    filter_join_key=fk_parent_jk,
                    op_filter_key=rev.target_fk_attname,
                    known_related_field=rev.target_fk_field,
                    prepped_exact_by_key=cand["prepped_exact_by_key"],
                    copy_mutable_dicts=copy_mut,
                )
            next_objs = all_children
            record_native_execution(
                empty_short_circuit=(not all_children and exec_plan.is_known_empty())
            )

        else:
            m2m: M2MRelSpec = cand["m2m"]
            if cand["wire_mode"] == 2:
                all_targets, m2m_pair_src = raw_out
                apply_fetch_mode_to_models(all_targets, cand_fm)
                m2m_key_col: int | None = None
            else:
                rows = raw_out
                if custom_converters and rows:
                    rows = apply_row_converters(rows, list(custom_converters), conn)
                m2m_key_col = len(target_schema.columns)
                if can_native:
                    all_targets = hydrate_models(
                        target_schema.model,
                        ModelState,
                        db_alias,
                        target_schema.attnames,
                        [False] * len(target_schema.attnames),
                        rows,
                    )
                    apply_fetch_mode_to_models(all_targets, cand_fm)
                else:
                    all_targets = _hydrate_wire_rows_from_db(
                        target_schema.model,
                        db_alias,
                        target_schema.attnames,
                        (),
                        [],
                        rows,
                        fetch_mode=cand_fm,
                    )
                m2m_pair_src = rows
            if to_attr is not None:
                attach_prefetch_m2m(
                    uncached,
                    all_targets,
                    m2m_pair_src,
                    m2m.source_attname,
                    None,
                    m2m.cache_name,
                    to_attr,
                    None,
                    None,
                    key_col_idx=m2m_key_col,
                )
            else:
                tmpl_dict, _ = _build_prefetch_qs_template_dict(
                    cand["source_qs"],
                    target_schema,
                    db_alias,
                    cand["order_explicit"],
                    False,
                )
                _set_m2m_cache_filter(tmpl_dict, cand["cache_edge"])
                attach_prefetch_m2m(
                    uncached,
                    all_targets,
                    m2m_pair_src,
                    m2m.source_attname,
                    None,
                    m2m.cache_name,
                    None,
                    cand["base_qs_cls"],
                    tmpl_dict,
                    key_col_idx=m2m_key_col,
                    base_plan=cand["joined_plan"],
                    base_ops=cand["base_ops"],
                    filter_col=m2m.through_from_col,
                    filter_join_key=cand["cache_edge"].join_key,
                    op_filter_key=f"{m2m.reverse_query_name}__{m2m.source_attname}",
                    prepped_exact_by_key=cand["prepped_exact_by_key"],
                    copy_mutable_dicts=True,
                )
            next_objs = all_targets
            record_native_execution(
                empty_short_circuit=(not all_targets and exec_plan.is_known_empty())
            )

        done_queries[cur_full_to] = next_objs
        if cand["is_leaf"]:
            pipelined_leaf_indices.add(cand["lookup_idx"])
        extra_lookups = cand["extra_lookups"]
        edge_key = cand["edge_key"]
        exp_qs = cand.get("explicit_qs")
        if (
            extra_lookups
            and next_objs
            and _should_follow_prefetch_extra(
                exp_qs, edge_key, followed_auto, followed_explicit_qs
            )
        ):
            deferred_extra_by_lookup.setdefault(cand["lookup_idx"], []).append(
                (next_objs, extra_lookups, edge_key, cur_full_to, db_alias, exp_qs)
            )

    return pipelined_leaf_indices, deferred_extra_by_lookup


def _prefetch_heterogeneous_merged_forward_fk(
    group_specs: list[tuple[type[Model], list[Model], ForwardFkSpec]],
    target_schema: ModelNativeSchema,
    target_join_col: str,
    target_attname: str,
    target_db: str,
    target_conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    first_inst = group_specs[0][1][0]
    for grp_model, _, fk in group_specs:
        desc = getattr(grp_model, fk.fk_name, None)
        if (
            not isinstance(desc, ForwardManyToOneDescriptor)
            or type(desc).get_queryset is not ForwardManyToOneDescriptor.get_queryset
            or type(desc).get_prefetch_querysets
            is not ForwardManyToOneDescriptor.get_prefetch_querysets
        ):
            return False, [], ()

    source_qs: QuerySet | None = None
    base_joins: dict[str, Any] = {}
    if custom_qs is not None:
        if not _is_compatible_custom_qs(
            custom_qs,
            target_schema,
            target_db,
            allow_joins=True,
            allow_select_related=True,
            allow_deferred=True,
            required_attname=target_attname,
            hints_instance=first_inst,
        ):
            return False, [], ()
        source_qs = custom_qs
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = _copy_prefetch_lookups(custom_qs)
    else:
        mgr = target_schema.model._base_manager
        if _is_plain_manager(mgr):
            if router.db_for_read(target_schema.model, instance=first_inst) != target_db:
                return False, [], ()
            base_plan, base_joins = make_initial_plan(target_schema)
            base_ops = _OPS_EMPTY
            extra_lookups = ()
        else:
            default_qs = _maybe_recover_prefetch_qs(
                mgr.db_manager(hints={"instance": first_inst}).all()
            )
            if not _is_compatible_custom_qs(
                default_qs,
                target_schema,
                target_db,
                allow_joins=True,
                allow_select_related=True,
                allow_deferred=True,
                required_attname=target_attname,
                hints_instance=first_inst,
            ):
                return False, [], ()
            source_qs = default_qs
            base_plan = default_qs._native_plan
            base_ops = default_qs._native_ops
            extra_lookups = _copy_prefetch_lookups(default_qs)

    target_spec = target_schema.fields_by_column.get(target_join_col)
    if target_spec is None or not _is_supported_pk_spec(target_spec):
        return False, [], ()

    uncached_per_group: list[tuple[list[Model], ForwardFkSpec]] = []
    all_already: list[Model] = []
    combined_unique: list[Any] = []
    combined_prepped: list[Any] = []
    seen_unique: set[Any] = set()

    for grp_model, grp_objs, fk in group_specs:
        uncached, already_objs = _partition_uncached(
            grp_objs, grp_model, fk.fk_name, to_attr, is_multi=False
        )
        all_already.extend(already_objs)
        if not uncached:
            continue
        ok_keys, u_keys, p_keys, _ = _extract_and_prep_keys(
            uncached, fk.fk_attname, target_spec, need_exact_map=False
        )
        if not ok_keys:
            return False, [], ()
        uncached_per_group.append((uncached, fk))
        for uv, pv in zip(u_keys, p_keys):
            try:
                is_new = uv not in seen_unique
                if is_new:
                    seen_unique.add(uv)
            except TypeError:
                is_new = True
            if is_new:
                combined_unique.append(uv)
                combined_prepped.append(pv)

    if not uncached_per_group:
        return True, all_already, ()

    hydrated_objs: list[Model] = []
    if combined_unique:
        in_filter = NativeFilter.atom(
            target_join_col, "in", combined_prepped, target_spec.parent_join_key
        )
        exec_plan = base_plan.with_order_by([]).with_filter(in_filter, False)
        multi_fm = (
            getattr(custom_qs, "_fetch_mode", DEFAULT_FETCH_MODE)
            if custom_qs is not None
            else getattr(first_inst._state, "fetch_mode", DEFAULT_FETCH_MODE)
        ) if HAS_FETCH_MODES else None
        if _qs_needs_rich_exec(source_qs, base_plan):
            assert source_qs is not None
            exec_ops = _push_op(
                _push_op(
                    base_ops,
                    "filter",
                    (False, (), {f"{target_attname}__in": combined_unique}),
                ),
                "order_by",
                (),
            )
            ok_rich, hydrated_objs = _execute_rich_prefetch_qs(
                source_qs,
                exec_plan,
                exec_ops,
                target_db,
                clear_ordering=True,
                required_attname=target_attname,
                fetch_mode=multi_fm,
            )
            if not ok_rich:
                return False, [], ()
        else:
            wire_ok, wire_objs = try_execute_wire_plan_models(
                target_conn, target_schema, target_db, exec_plan, fetch_mode=multi_fm
            )
            if wire_ok and wire_objs is not None:
                hydrated_objs = wire_objs
                record_native_execution(
                    empty_short_circuit=(not hydrated_objs and exec_plan.is_known_empty())
                )
            else:
                is_empty, sql_str, params = exec_plan.compile_select(target_conn.vendor)
                if not is_empty:
                    with target_conn.cursor() as cursor:
                        cursor.execute(sql_str, resolve_db_params(params, target_conn))
                        rows = cursor.fetchall()
                    bool_mask, converters = (
                        resolve_colref_converters(
                            target_schema, target_schema.select_refs, base_joins, target_conn
                        )
                        if target_schema.is_mti
                        else resolve_column_converters(
                            target_schema, target_schema.columns, target_conn
                        )
                    )
                    if converters:
                        rows = apply_row_converters(rows, converters, target_conn)
                    if can_hydrate_model_natively(target_schema):
                        hydrated_objs = hydrate_models(
                            target_schema.model,
                            ModelState,
                            target_db,
                            target_schema.attnames,
                            list(bool_mask),
                            rows,
                        )
                        apply_fetch_mode_to_models(hydrated_objs, multi_fm)
                    else:
                        hydrated_objs = hydrate_models_from_db(
                            target_schema.model,
                            target_db,
                            target_schema.attnames,
                            list(bool_mask),
                            rows,
                            fetch_mode=multi_fm,
                        )
                    record_native_execution(empty_short_circuit=False)
                else:
                    record_native_execution(empty_short_circuit=True)

    for uncached, fk in uncached_per_group:
        attach_prefetch_forward_fk(
            uncached,
            hydrated_objs,
            fk.fk_attname,
            fk.target_attname,
            fk.fk_name,
            to_attr,
            reverse_cache_name=fk.reverse_cache_name,
        )

    return True, hydrated_objs, extra_lookups


def _prefetch_heterogeneous_level(
    level_instances: list[Model],
    attr_name: str,
    db_alias: str,
    is_leaf: bool,
    cur_custom_qs: QuerySet | None,
    cur_custom_querysets: Any | None,
    cur_gp_invalid_non_gfk: bool,
    cur_to_attr: str | None,
    cur_full_to: str,
    followed_auto: frozenset[tuple[type[Model], str]] | None,
    followed_explicit_qs: tuple[Any, ...] = (),
) -> tuple[
    bool,
    list[Model],
    list[
        tuple[
            list[Model],
            tuple[Any, ...],
            tuple[type[Model], str],
            str | None,
            str,
            Any,
        ]
    ],
]:
    ensure_prefetched_caches(level_instances)

    groups_map: dict[type[Model], list[Model]] = {}
    for o in level_instances:
        groups_map.setdefault(type(o), []).append(o)
    groups = list(groups_map.items())

    generic_rel_cls = _get_generic_rel_desc_cls()
    classified: list[tuple[str, type[Model], list[Model], Any, Any, str]] = []

    for grp_model, grp_objs in groups:
        if cur_to_attr is not None:
            try:
                grp_model._meta.get_field(cur_to_attr)
                return False, [], []
            except Exception:
                pass

        if generic_rel_cls is not None and isinstance(
            getattr(grp_model, attr_name, None), generic_rel_cls
        ):
            return False, [], []

        grp_first_db = grp_objs[0]._state.db
        if any(o._state.db != grp_first_db for o in grp_objs):
            return False, [], []
        grp_db = grp_first_db or db_alias
        if not is_supported_native_vendor(connections[grp_db]):
            return False, [], []

        grp_schema = get_native_schema(grp_model)
        if grp_schema is None:
            return False, [], []

        fk = grp_schema.forward_fks_by_name.get(attr_name)
        if fk is not None:
            if cur_gp_invalid_non_gfk:
                return False, [], []
            t_schema = get_native_schema(fk.target_model)
            if t_schema is None or (t_schema.is_mti and not t_schema.parent_joins):
                return False, [], []
            classified.append(("forward_fk", grp_model, grp_objs, (grp_schema, fk), t_schema, grp_db))
            continue

        rev = get_reverse_rels_by_accessor(grp_schema).get(attr_name)
        if rev is not None:
            if cur_gp_invalid_non_gfk:
                return False, [], []
            t_schema = get_native_schema(rev.target_model)
            if t_schema is None or (t_schema.is_mti and not t_schema.parent_joins):
                return False, [], []
            classified.append(
                (
                    "reverse_o2o" if rev.is_one_to_one else "reverse_fk",
                    grp_model,
                    grp_objs,
                    (grp_schema, rev),
                    t_schema,
                    grp_db,
                )
            )
            continue

        m2m = get_m2m_rels_by_accessor(grp_schema).get(attr_name)
        if m2m is not None:
            if cur_gp_invalid_non_gfk:
                return False, [], []
            th_schema = get_native_schema(m2m.through_model)
            t_schema = get_native_schema(m2m.target_model)
            if (
                th_schema is None
                or th_schema.is_mti
                or t_schema is None
                or (t_schema.is_mti and not t_schema.parent_joins)
            ):
                return False, [], []
            classified.append(("m2m", grp_model, grp_objs, (grp_schema, m2m), t_schema, grp_db))
            continue

        gfk = _resolve_standard_gfk(grp_model, attr_name)
        if gfk is not None:
            classified.append(("generic_fk", grp_model, grp_objs, (grp_schema, gfk), None, grp_db))
            continue

        if not is_leaf and all(attr_name in o.__dict__ for o in grp_objs):
            classified.append(("cached_attr", grp_model, grp_objs, None, None, grp_db))
            continue

        return False, [], []

    # Same-target ForwardFK merge: execute ONE shared target query matching Django's query count.
    if all(entry[0] == "forward_fk" for entry in classified):
        first_fk: ForwardFkSpec = classified[0][3][1]
        first_target_schema: ModelNativeSchema = classified[0][4]
        first_grp_db = classified[0][5]
        if all(
            entry[3][1].target_model is first_fk.target_model
            and entry[3][1].target_join_col == first_fk.target_join_col
            and entry[3][1].target_attname == first_fk.target_attname
            and entry[5] == first_grp_db
            for entry in classified
        ):
            target_conn = connections[first_grp_db]
            ok_merge, merged_objs, extra_lkps = _prefetch_heterogeneous_merged_forward_fk(
                [(entry[1], entry[2], entry[3][1]) for entry in classified],
                first_target_schema,
                first_fk.target_join_col,
                first_fk.target_attname,
                first_grp_db,
                target_conn,
                cur_custom_qs,
                cur_to_attr,
            )
            if ok_merge:
                extras: list[
                    tuple[
                        list[Model],
                        tuple[Any, ...],
                        tuple[type[Model], str],
                        str | None,
                        str,
                        Any,
                    ]
                ] = []
                edge_key = (first_target_schema.model, attr_name)
                if (
                    extra_lkps
                    and merged_objs
                    and _should_follow_prefetch_extra(
                        cur_custom_qs, edge_key, followed_auto, followed_explicit_qs
                    )
                ):
                    extras.append(
                        (
                            merged_objs,
                            extra_lkps,
                            edge_key,
                            cur_full_to,
                            first_grp_db,
                            cur_custom_qs,
                        )
                    )
                return True, merged_objs, extras

    all_next_objs: list[Model] = []
    all_extras: list[
        tuple[
            list[Model],
            tuple[Any, ...],
            tuple[type[Model], str],
            str | None,
            str,
            Any,
        ]
    ] = []

    for kind, grp_model, grp_objs, rel_info, t_schema, grp_db in classified:
        grp_conn = connections[grp_db]
        edge_key = (grp_model, attr_name)
        if kind == "forward_fk":
            _, fk = rel_info
            ok, next_objs, extra_lkps = _prefetch_forward_fk(
                grp_objs,
                grp_model,
                fk,
                t_schema,
                grp_db,
                grp_conn,
                cur_custom_qs,
                cur_to_attr,
            )
            if not ok:
                return False, [], []
            all_next_objs.extend(next_objs)
            if (
                extra_lkps
                and next_objs
                and _should_follow_prefetch_extra(
                    cur_custom_qs, edge_key, followed_auto, followed_explicit_qs
                )
            ):
                all_extras.append(
                    (next_objs, extra_lkps, edge_key, cur_full_to, grp_db, cur_custom_qs)
                )
        elif kind == "reverse_o2o":
            grp_schema, rev = rel_info
            ok, next_objs, extra_lkps = _prefetch_reverse_o2o(
                grp_objs,
                grp_model,
                rev,
                grp_schema,
                t_schema,
                grp_db,
                grp_conn,
                cur_custom_qs,
                cur_to_attr,
            )
            if not ok:
                return False, [], []
            all_next_objs.extend(next_objs)
            if (
                extra_lkps
                and next_objs
                and _should_follow_prefetch_extra(
                    cur_custom_qs, edge_key, followed_auto, followed_explicit_qs
                )
            ):
                all_extras.append(
                    (next_objs, extra_lkps, edge_key, cur_full_to, grp_db, cur_custom_qs)
                )
        elif kind == "reverse_fk":
            grp_schema, rev = rel_info
            ok, next_objs, extra_lkps = _prefetch_reverse_fk(
                grp_objs,
                grp_model,
                rev,
                grp_schema,
                t_schema,
                grp_db,
                grp_conn,
                cur_custom_qs,
                cur_to_attr,
            )
            if not ok:
                return False, [], []
            all_next_objs.extend(next_objs)
            if (
                extra_lkps
                and next_objs
                and _should_follow_prefetch_extra(
                    cur_custom_qs, edge_key, followed_auto, followed_explicit_qs
                )
            ):
                all_extras.append(
                    (next_objs, extra_lkps, edge_key, cur_full_to, grp_db, cur_custom_qs)
                )
        elif kind == "m2m":
            grp_schema, m2m = rel_info
            ok, next_objs, extra_lkps = _prefetch_m2m(
                grp_objs,
                grp_model,
                m2m,
                grp_schema,
                t_schema,
                grp_db,
                grp_conn,
                cur_custom_qs,
                cur_to_attr,
            )
            if not ok:
                return False, [], []
            all_next_objs.extend(next_objs)
            if (
                extra_lkps
                and next_objs
                and _should_follow_prefetch_extra(
                    cur_custom_qs, edge_key, followed_auto, followed_explicit_qs
                )
            ):
                all_extras.append(
                    (next_objs, extra_lkps, edge_key, cur_full_to, grp_db, cur_custom_qs)
                )
        elif kind == "generic_fk":
            _, gfk = rel_info
            ok, next_objs, ct_extras = _prefetch_generic_fk(
                grp_objs,
                grp_model,
                gfk,
                cur_custom_querysets,
                cur_to_attr,
            )
            if not ok:
                return False, [], []
            all_next_objs.extend(next_objs)
            for e_objs, e_lkps, e_key, e_db, e_exp_qs in ct_extras:
                if _should_follow_prefetch_extra(
                    e_exp_qs, e_key, followed_auto, followed_explicit_qs
                ):
                    all_extras.append((e_objs, e_lkps, e_key, None, e_db, e_exp_qs))
        else:
            for o in grp_objs:
                val = o.__dict__[attr_name]
                if val is None:
                    continue
                if isinstance(val, list):
                    for item in val:
                        if not isinstance(item, Model):
                            return False, [], []
                        all_next_objs.append(item)
                elif isinstance(val, Model):
                    all_next_objs.append(val)
                else:
                    return False, [], []

    return True, all_next_objs, all_extras


def run_native_prefetch_related(
    instances: list[Model],
    lookups: tuple[Any, ...],
    db_alias: str,
    *,
    _followed_auto: frozenset[tuple[type[Model], str]] | None = None,
    _followed_explicit_qs: tuple[Any, ...] = (),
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
    if not is_supported_native_vendor(conn):
        record_fallback_execution("unsupported_vendor")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *lookups)
        return

    if _has_conflicting_or_duplicate_lookups(lookups):
        record_fallback_execution("has_joins_or_relations")
        _ORIG_PREFETCH_RELATED_OBJECTS(instances, *lookups)
        return

    ensure_prefetched_caches(instances)

    done_queries: dict[str, list[Model]] = {} if _done_queries is None else _done_queries
    fallback_lookups: list[Any] = []

    pipelined_leaf_indices, pipelined_extra_by_lookup = _try_run_pipelined_top_level_prefetch(
        instances,
        lookups,
        db_alias,
        conn,
        done_queries,
        _done_prefix,
        _followed_auto,
        _followed_explicit_qs,
    )

    for lookup_idx, lookup in enumerate(lookups):
        if lookup_idx in pipelined_leaf_indices:
            for e_objs, e_lkps, e_key, e_prefix, e_db, e_exp_qs in pipelined_extra_by_lookup.pop(
                lookup_idx, ()
            ):
                if e_exp_qs is not None:
                    next_followed_auto = _followed_auto
                    next_followed_explicit = (*_followed_explicit_qs, e_exp_qs)
                else:
                    next_followed_auto = (
                        frozenset() if _followed_auto is None else _followed_auto
                    ) | {e_key}
                    next_followed_explicit = _followed_explicit_qs
                if e_prefix is None:
                    run_native_prefetch_related(
                        e_objs,
                        e_lkps,
                        e_db,
                        _followed_auto=next_followed_auto,
                        _followed_explicit_qs=next_followed_explicit,
                    )
                else:
                    run_native_prefetch_related(
                        e_objs,
                        e_lkps,
                        e_db,
                        _followed_auto=next_followed_auto,
                        _followed_explicit_qs=next_followed_explicit,
                        _done_queries=done_queries,
                        _done_prefix=e_prefix,
                    )
            continue

        (
            ok_lkp,
            through,
            prefetch_to,
            custom_qs,
            custom_querysets,
            is_gp_invalid_non_gfk,
            leaf_to_attr,
        ) = _unpack_prefetch_lookup(lookup)
        if not ok_lkp or fallback_lookups:
            fallback_lookups.append(lookup)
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
            tuple[
                list[Model],
                tuple[Any, ...],
                tuple[type[Model], str],
                str | None,
                str,
                Any,
            ]
        ] = list(pipelined_extra_by_lookup.pop(lookup_idx, ()))

        for idx, attr_name in enumerate(parts):
            if not level_instances:
                break
            cur_rel_to = "__".join(prefetch_to_parts[: idx + 1])
            cur_full_to = f"{_done_prefix}__{cur_rel_to}" if _done_prefix else cur_rel_to
            if cur_full_to in done_queries:
                level_instances = done_queries[cur_full_to]
                continue

            is_leaf = idx == len(parts) - 1
            cur_to_attr = leaf_to_attr if is_leaf else None
            cur_custom_qs = custom_qs if is_leaf else None
            cur_custom_querysets = custom_querysets if is_leaf else None
            cur_gp_invalid_non_gfk = is_gp_invalid_non_gfk if is_leaf else False

            cur_model = type(level_instances[0])
            if not issubclass(cur_model, Model):
                handled = False
                break
            if any(type(o) is not cur_model for o in level_instances):
                if idx == 0 or not all(isinstance(o, Model) for o in level_instances):
                    handled = False
                    break
                ok_het, next_objs, het_extras = _prefetch_heterogeneous_level(
                    level_instances,
                    attr_name,
                    db_alias,
                    is_leaf,
                    cur_custom_qs,
                    cur_custom_querysets,
                    cur_gp_invalid_non_gfk,
                    cur_to_attr,
                    cur_full_to,
                    _followed_auto,
                    _followed_explicit_qs,
                )
                if not ok_het:
                    handled = False
                    break
                done_queries[cur_full_to] = next_objs
                deferred_extra.extend(het_extras)
                level_instances = next_objs
                continue

            cur_schema = get_native_schema(cur_model)
            if cur_schema is None:
                handled = False
                break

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
                if cur_gp_invalid_non_gfk:
                    handled = False
                    break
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
                if (
                    extra_lkps
                    and next_objs
                    and _should_follow_prefetch_extra(
                        cur_custom_qs, edge_key, _followed_auto, _followed_explicit_qs
                    )
                ):
                    deferred_extra.append(
                        (next_objs, extra_lkps, edge_key, cur_full_to, db_alias, cur_custom_qs)
                    )
                level_instances = next_objs
                continue

            rev = get_reverse_rels_by_accessor(cur_schema).get(attr_name)
            if rev is not None:
                if cur_gp_invalid_non_gfk:
                    handled = False
                    break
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
                if (
                    extra_lkps
                    and next_objs
                    and _should_follow_prefetch_extra(
                        cur_custom_qs, edge_key, _followed_auto, _followed_explicit_qs
                    )
                ):
                    deferred_extra.append(
                        (next_objs, extra_lkps, edge_key, cur_full_to, db_alias, cur_custom_qs)
                    )
                level_instances = next_objs
                continue

            m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
            if m2m is not None:
                if cur_gp_invalid_non_gfk:
                    handled = False
                    break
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
                if (
                    extra_lkps
                    and next_objs
                    and _should_follow_prefetch_extra(
                        cur_custom_qs, edge_key, _followed_auto, _followed_explicit_qs
                    )
                ):
                    deferred_extra.append(
                        (next_objs, extra_lkps, edge_key, cur_full_to, db_alias, cur_custom_qs)
                    )
                level_instances = next_objs
                continue

            gfk = _resolve_standard_gfk(cur_model, attr_name)
            if gfk is not None:
                ok, next_objs, ct_extras = _prefetch_generic_fk(
                    level_instances,
                    cur_model,
                    gfk,
                    cur_custom_querysets,
                    cur_to_attr,
                )
                if not ok:
                    handled = False
                    break
                done_queries[cur_full_to] = next_objs
                for e_objs, e_lkps, e_key, e_db, e_exp_qs in ct_extras:
                    if _should_follow_prefetch_extra(
                        e_exp_qs, e_key, _followed_auto, _followed_explicit_qs
                    ):
                        deferred_extra.append((e_objs, e_lkps, e_key, None, e_db, e_exp_qs))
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
                    ensure_prefetched_caches(next_objs)
                    level_instances = next_objs
                    continue

            handled = False
            break

        if handled:
            for e_objs, e_lkps, e_key, e_prefix, e_db, e_exp_qs in deferred_extra:
                if e_exp_qs is not None:
                    next_followed_auto = _followed_auto
                    next_followed_explicit = (*_followed_explicit_qs, e_exp_qs)
                else:
                    next_followed_auto = (
                        frozenset() if _followed_auto is None else _followed_auto
                    ) | {e_key}
                    next_followed_explicit = _followed_explicit_qs
                if e_prefix is None:
                    run_native_prefetch_related(
                        e_objs,
                        e_lkps,
                        e_db,
                        _followed_auto=next_followed_auto,
                        _followed_explicit_qs=next_followed_explicit,
                    )
                else:
                    run_native_prefetch_related(
                        e_objs,
                        e_lkps,
                        e_db,
                        _followed_auto=next_followed_auto,
                        _followed_explicit_qs=next_followed_explicit,
                        _done_queries=done_queries,
                        _done_prefix=e_prefix,
                    )
        else:
            fallback_lookups.append(lookup)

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
