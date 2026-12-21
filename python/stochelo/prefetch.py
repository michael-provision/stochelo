from typing import Any

from django.db import connections
from django.db.models import Model, sql
from django.db.models.base import ModelState
from django.db.models.query import Prefetch, QuerySet, prefetch_related_objects

_ORIG_QUERY_ADD_Q = sql.Query.add_q

from stochelo._native import (
    NativeFilter,
    NativeQueryPlan,
    hydrate_and_group_by_key,
    hydrate_models,
)
from stochelo.bridge import apply_row_converters, resolve_db_params
from stochelo.schema import (
    ForwardFkSpec,
    M2MRelSpec,
    ModelNativeSchema,
    ReverseRelSpec,
    can_hydrate_model_natively,
    get_m2m_rels_by_accessor,
    get_native_schema,
    get_reverse_rels_by_accessor,
    has_standard_manager,
    hydrate_models_from_db,
    resolve_column_converters,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})


def _is_fast_pk_spec(spec) -> bool:
    return spec.is_fast_int or spec.is_fast_str


def _is_compatible_custom_qs(
    qs: QuerySet,
    target_model: type[Model],
    db_alias: str,
    *,
    allow_joins: bool = False,
) -> bool:
    if not isinstance(qs, QuerySet) or qs.model is not target_model:
        return False
    if qs._result_cache is not None:
        return False
    if qs._fields is not None:
        return False
    if qs._db is not None and qs._db != db_alias:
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
    if not allow_joins and plan.has_joins():
        return False
    if getattr(qs, "_native_annotations", None):
        return False
    if getattr(qs, "_native_select_related", None):
        return False
    if getattr(qs, "_native_has_expr_order", False):
        return False
    if getattr(qs, "_native_deferred", (frozenset(), True)) != (frozenset(), True):
        return False
    if getattr(qs, "_native_for_update", None) is not None:
        return False
    return True


def _make_cached_rev_fk_qs(
    base_qs_cls: type[QuerySet],
    base_plan: NativeQueryPlan,
    base_ops: tuple[Any, ...],
    target_schema: ModelNativeSchema,
    rev: ReverseRelSpec,
    parent_obj: Model,
    parent_pk: Any,
    vals: list[Model],
    db_alias: str,
    order_explicit: bool,
) -> QuerySet:
    from stochelo.patch import _init_native_qs_shell

    if parent_pk is None:
        plan = base_plan.with_empty()
        ops = base_ops + (("empty", None),)
    else:
        plan = base_plan.with_filter(
            NativeFilter.atom(rev.target_fk_col, "exact", parent_pk, None), False
        )
        ops = base_ops + (("filter", (False, (), {rev.target_fk_attname: parent_pk})),)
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
    base_plan: NativeQueryPlan,
    base_ops: tuple[Any, ...],
    target_schema: ModelNativeSchema,
    m2m: M2MRelSpec,
    parent_obj: Model,
    parent_pk: Any,
    vals: list[Model],
    db_alias: str,
    order_explicit: bool,
) -> QuerySet:
    from stochelo.patch import _init_native_qs_shell

    if parent_pk is None:
        plan = base_plan.with_empty()
        ops = base_ops + (("empty", None),)
    else:
        plan = base_plan.with_filter(
            NativeFilter.atom(m2m.through_from_col, "exact", parent_pk, "__m2m__"), False
        )
        ops = base_ops + (("filter", (False, (), {f"{m2m.reverse_query_name}__{m2m.source_attname}": parent_pk})),)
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
    fk: ForwardFkSpec,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    if custom_qs is not None:
        if not _is_compatible_custom_qs(custom_qs, target_schema.model, db_alias):
            return False, [], ()
        base_plan = custom_qs._native_plan
        extra_lookups = tuple(custom_qs._prefetch_related_lookups)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        if not has_standard_manager(target_schema.model):
            return False, [], ()
        base_plan = NativeQueryPlan(target_schema.native_schema)
        extra_lookups = ()
        order_explicit = False

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    target_spec = target_schema.fields_by_column.get(fk.target_join_col)
    if target_spec is None or not _is_fast_pk_spec(target_spec):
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
    for obj in uncached:
        fk_val = obj.__dict__.get(fk.fk_attname)
        if fk_val is not None and fk_val not in seen_keys:
            seen_keys.add(fk_val)
            unique_keys.append(fk_val)

    by_key: dict[Any, Model] = {}
    hydrated_objs: list[Model] = []
    if unique_keys:
        in_filter = NativeFilter.atom(fk.target_join_col, "in", unique_keys, None)
        exec_plan = base_plan.with_filter(in_filter, False)
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
        if not is_empty:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            bool_mask, converters = resolve_column_converters(target_schema, target_schema.columns, conn)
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
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    if custom_qs is not None:
        if not _is_compatible_custom_qs(custom_qs, target_schema.model, db_alias):
            return False, [], ()
        base_plan = custom_qs._native_plan
        extra_lookups = tuple(custom_qs._prefetch_related_lookups)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        if not has_standard_manager(target_schema.model):
            return False, [], ()
        base_plan = NativeQueryPlan(target_schema.native_schema)
        extra_lookups = ()
        order_explicit = False

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    if src_spec is None or not _is_fast_pk_spec(src_spec):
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
    for obj in uncached:
        pk_val = obj.__dict__.get(rev.source_attname)
        if pk_val is not None and pk_val not in seen_keys:
            seen_keys.add(pk_val)
            unique_keys.append(pk_val)

    by_key: dict[Any, Model] = {}
    hydrated_objs: list[Model] = []
    if unique_keys:
        in_filter = NativeFilter.atom(rev.target_fk_col, "in", unique_keys, None)
        exec_plan = base_plan.with_filter(in_filter, False)
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
        if not is_empty:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            bool_mask, converters = resolve_column_converters(target_schema, target_schema.columns, conn)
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
    rev: ReverseRelSpec,
    cur_schema: ModelNativeSchema,
    target_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    custom_qs: QuerySet | None,
    to_attr: str | None,
) -> tuple[bool, list[Model], tuple[Any, ...]]:
    if custom_qs is not None:
        if not _is_compatible_custom_qs(custom_qs, target_schema.model, db_alias):
            return False, [], ()
        base_qs_cls = custom_qs.__class__
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = tuple(custom_qs._prefetch_related_lookups)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        if not has_standard_manager(target_schema.model):
            return False, [], ()
        base_qs_cls = QuerySet
        base_plan = NativeQueryPlan(target_schema.native_schema)
        base_ops = ()
        extra_lookups = ()
        order_explicit = False

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    src_spec = cur_schema.fields_by_column.get(rev.source_col)
    if src_spec is None or not _is_fast_pk_spec(src_spec):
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
    parent_by_key: dict[Any, Model] = {}
    non_null_count = 0
    for obj in instances:
        pk_val = obj.__dict__.get(rev.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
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

    all_children: list[Model] = []
    grouped: dict[Any, list[Model]] = {}
    if unique_keys:
        in_filter = NativeFilter.atom(rev.target_fk_col, "in", unique_keys, None)
        exec_plan = base_plan.with_filter(in_filter, False)
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
        if not is_empty:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            bool_mask, converters = resolve_column_converters(target_schema, target_schema.columns, conn)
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
                base_plan,
                base_ops,
                target_schema,
                rev,
                obj,
                pk_val,
                vals,
                db_alias,
                order_explicit,
            )

    return True, all_children, extra_lookups


def _prefetch_m2m(
    instances: list[Model],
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

    if custom_qs is not None:
        if not _is_compatible_custom_qs(custom_qs, target_schema.model, db_alias):
            return False, [], ()
        base_qs_cls = custom_qs.__class__
        base_plan = custom_qs._native_plan
        base_ops = custom_qs._native_ops
        extra_lookups = tuple(custom_qs._prefetch_related_lookups)
        order_explicit = getattr(custom_qs, "_native_order_explicit", False)
    else:
        if not has_standard_manager(target_schema.model):
            return False, [], ()
        base_qs_cls = QuerySet
        base_plan = NativeQueryPlan(target_schema.native_schema)
        base_ops = ()
        extra_lookups = ()
        order_explicit = False

    if target_schema.has_unsupported_default_ordering and not order_explicit:
        return False, [], ()
    if not _is_fast_pk_spec(cur_schema.pk_spec):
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
    non_null_count = 0
    for obj in instances:
        pk_val = obj.__dict__.get(m2m.source_attname)
        if pk_val is not None:
            non_null_count += 1
            if pk_val not in seen_keys:
                seen_keys.add(pk_val)
                unique_keys.append(pk_val)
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

    all_targets: list[Model] = []
    grouped: dict[Any, list[Model]] = {}
    if unique_keys:
        select_cols = [(None, col) for col in target_schema.columns] + [
            ("__m2m__", m2m.through_from_col)
        ]
        in_filter = NativeFilter.atom(m2m.through_from_col, "in", unique_keys, "__m2m__")
        exec_plan = joined_plan.with_select_columns(select_cols).with_filter(in_filter, False)
        is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
        if not is_empty:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(params, conn))
                rows = cursor.fetchall()
            bool_mask, converters = resolve_column_converters(target_schema, target_schema.columns, conn)
            if converters:
                rows = apply_row_converters(rows, converters, conn)
            if can_hydrate_model_natively(target_schema):
                all_targets, grouped = hydrate_and_group_by_key(
                    target_schema.model,
                    ModelState,
                    db_alias,
                    target_schema.attnames,
                    list(bool_mask),
                    len(target_schema.columns),
                    None,
                    None,
                    rows,
                )
            else:
                key_col_idx = len(target_schema.columns)
                all_targets = hydrate_models_from_db(
                    target_schema.model,
                    db_alias,
                    target_schema.attnames,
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
                joined_plan,
                base_ops,
                target_schema,
                m2m,
                obj,
                pk_val,
                vals,
                db_alias,
                order_explicit,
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

            fk = cur_schema.forward_fks_by_name.get(attr_name)
            if fk is not None:
                target_schema = get_native_schema(fk.target_model)
                if target_schema is None or target_schema.is_mti:
                    handled = False
                    break
                ok, next_objs, extra_lkps = _prefetch_forward_fk(
                    level_instances, fk, target_schema, db_alias, conn, cur_custom_qs, cur_to_attr
                )
                if not ok:
                    handled = False
                    break
                if extra_lkps and next_objs:
                    run_native_prefetch_related(next_objs, extra_lkps, db_alias)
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
                if extra_lkps and next_objs:
                    run_native_prefetch_related(next_objs, extra_lkps, db_alias)
                level_instances = next_objs
                continue

            m2m = get_m2m_rels_by_accessor(cur_schema).get(attr_name)
            if m2m is not None:
                target_schema = get_native_schema(m2m.target_model)
                if target_schema is None or target_schema.is_mti:
                    handled = False
                    break
                ok, next_objs, extra_lkps = _prefetch_m2m(
                    level_instances,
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
                if extra_lkps and next_objs:
                    run_native_prefetch_related(next_objs, extra_lkps, db_alias)
                level_instances = next_objs
                continue

            handled = False
            break

        if not handled:
            fallback_lookups.append(lookup)

    if fallback_lookups:
        record_fallback_execution("has_joins_or_relations")
        prefetch_related_objects(instances, *fallback_lookups)
