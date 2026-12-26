from __future__ import annotations

from typing import Any

from django.core.exceptions import FieldDoesNotExist, FieldError

from stochelo.schema import JoinEdge, ModelNativeSchema, logical_parent_join_key


def _build_only_select_mask(
    opts: Any,
    mask: dict[str, Any],
    select_mask: dict[Any, dict[Any, Any]] | None = None,
) -> dict[Any, dict[Any, Any]]:
    if select_mask is None:
        select_mask = {}
    for pk_f in opts.pk_fields:
        select_mask[pk_f] = {}
    for field_name, field_mask in mask.items():
        field = opts.get_field(field_name)
        if getattr(opts, "is_composite_pk", False) and field is opts.pk:
            for pk_f in opts.pk_fields:
                select_mask.setdefault(pk_f, {})
            continue
        field_select_mask = select_mask.setdefault(field, {})
        if field_mask:
            if not field.is_relation:
                raise FieldError(next(iter(field_mask)))
            related_model = field.remote_field.model._meta.concrete_model
            _build_only_select_mask(related_model._meta, field_mask, field_select_mask)
    return select_mask


def _build_defer_select_mask(
    opts: Any,
    mask: dict[str, Any],
    filtered_relations: dict[str, Any],
    select_mask: dict[Any, dict[Any, Any]] | None = None,
    *,
    is_root: bool = True,
) -> dict[Any, dict[Any, Any]] | None:
    if select_mask is None:
        select_mask = {}
    for pk_f in opts.pk_fields:
        select_mask[pk_f] = {}
    for field in opts.concrete_fields + opts.related_objects:
        field_mask = mask.pop(field.name, None)
        field_att_mask = None
        if field_attname := getattr(field, "attname", None):
            field_att_mask = mask.pop(field_attname, None)
        if field_mask is None and field_att_mask is None:
            select_mask.setdefault(field, {})
        elif field_mask:
            if not field.is_relation:
                raise FieldError(next(iter(field_mask)))
            if field.many_to_many:
                continue
            field_select_mask = select_mask.setdefault(field, {})
            related_model = field.related_model._meta.concrete_model
            sub = _build_defer_select_mask(
                related_model._meta,
                field_mask,
                {},
                field_select_mask,
                is_root=False,
            )
            if sub is None:
                return None
    for field_name, field_mask in mask.items():
        if is_root and filtered_relations and field_name in filtered_relations:
            fr_meta = filtered_relations[field_name]
            if len(fr_meta.edges) != 1:
                return None
            relation = opts.get_field(fr_meta.relation_name)
            field_select_mask = select_mask.setdefault((field_name, relation), {})
            related_model = relation.related_model._meta.concrete_model
            sub = _build_defer_select_mask(
                related_model._meta,
                field_mask,
                {},
                field_select_mask,
                is_root=False,
            )
            if sub is None:
                return None
        else:
            opts.get_field(field_name)
    return select_mask


def validate_deferred_fields(qs: Any, *, include_related: bool = False) -> None:
    if qs._fields is not None or not qs._native_deferred[0]:
        return
    if include_related and qs._native_select_related:
        resolve_deferred_projection(
            qs._native_schema,
            qs._native_deferred,
            qs._native_select_related,
            qs._native_joins | qs._native_related_joins,
            select_related_restricted=qs._native_select_related_restricted,
            filtered_relations=qs._native_filtered_relations,
        )
    else:
        build_select_mask(qs.model, qs._native_deferred, qs._native_filtered_relations)


def build_select_mask(
    model: type[Any],
    deferred: tuple[frozenset[str], bool],
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[bool, dict[Any, dict[Any, Any]]]:
    """Build Django's select_mask tree for `(field_names, is_defer)`.

    Returns `(True, select_mask)` when natively handled (with an empty dict meaning
    all fields are selected), or `(False, {})` when fallback is required.
    Raises `FieldDoesNotExist` / `FieldError` identically to stock Django.
    """
    field_names, is_defer = deferred
    if not field_names:
        return True, {}
    mask: dict[str, Any] = {}
    for field_name in field_names:
        part_mask = mask
        for part in field_name.split("__"):
            part_mask = part_mask.setdefault(part, {})
    opts = model._meta
    if is_defer:
        built = _build_defer_select_mask(opts, mask, filtered_relations or {})
        if built is None:
            return False, {}
        return True, built
    return True, _build_only_select_mask(opts, mask)


def _lookup_parent_relation_field(parent_opts: Any, seg: str) -> Any:
    try:
        return parent_opts.get_field(seg)
    except FieldDoesNotExist:
        for rel_obj in parent_opts.related_objects:
            if rel_obj.field.unique and not rel_obj.many_to_many:
                if rel_obj.get_accessor_name() == seg:
                    return rel_obj
        raise


def resolve_deferred_projection(
    schema: ModelNativeSchema,
    deferred: tuple[frozenset[str], bool],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, JoinEdge],
    *,
    select_related_restricted: bool = True,
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[bool, tuple[Any, ...] | None, dict[str, tuple[Any, ...]] | None]:
    """Resolve concrete field projections for the base model and every
    `select_related` join edge (arbitrary depth, forward FK/O2O and reverse O2O).

    Matches Django `Query.get_select_mask()` + `select_related_descend()`
    + `SQLCompiler.get_default_columns()`, raising exact `FieldError` and
    `FieldDoesNotExist` exceptions natively.
    """
    fields_set, _ = deferred
    if not fields_set:
        return (
            True,
            schema.concrete_fields,
            (
                {jk: joins_by_key[jk].target_schema.concrete_fields for jk in select_related_keys}
                if select_related_keys
                else {}
            ),
        )
    if select_related_keys and any(
        joins_by_key[jk].is_parent_link_reverse for jk in select_related_keys
    ):
        return False, None, None

    ok_mask, select_mask = build_select_mask(schema.model, deferred, filtered_relations)
    if not ok_mask:
        return False, None, None

    if not select_mask:
        return (
            True,
            schema.concrete_fields,
            (
                {jk: joins_by_key[jk].target_schema.concrete_fields for jk in select_related_keys}
                if select_related_keys
                else {}
            ),
        )

    base_specs = tuple(s for s in schema.concrete_fields if s.field in select_mask)
    base_attnames = {s.attname for s in base_specs}
    if any(pks.attname not in base_attnames for pks in schema.pk_specs):
        return False, None, None

    mask_by_join_key: dict[str, dict[Any, Any]] = {}
    rel_specs_by_key: dict[str, tuple[Any, ...]] = {}
    active_fr = filtered_relations or {}

    for jk in select_related_keys:
        edge = joins_by_key[jk]
        parent_jk = logical_parent_join_key(edge.parent_join_key, joins_by_key)
        if parent_jk is None:
            parent_opts = schema.model._meta
            parent_mask = select_mask
        else:
            parent_opts = joins_by_key[parent_jk].target_schema.model._meta
            parent_mask = mask_by_join_key.get(parent_jk, {})

        if parent_jk is None and jk in active_fr:
            fr_meta = active_fr[jk]
            if len(fr_meta.edges) != 1:
                return False, None, None
            rel_field = parent_opts.get_field(fr_meta.relation_name)
            rel_mask = parent_mask.get((jk, rel_field)) or {}
        else:
            seg = jk.rsplit("__", 1)[-1]
            try:
                rel_field = _lookup_parent_relation_field(parent_opts, seg)
            except FieldDoesNotExist:
                return False, None, None
            if select_related_restricted and parent_mask and rel_field not in parent_mask:
                raise FieldError(
                    f"Field {rel_field.model._meta.object_name}.{rel_field.name} cannot be both "
                    "deferred and traversed using select_related at the same time."
                )
            rel_mask = parent_mask.get(rel_field) or {}

        mask_by_join_key[jk] = rel_mask
        t_schema = edge.target_schema
        if not rel_mask:
            rel_specs_by_key[jk] = t_schema.concrete_fields
        else:
            t_specs = tuple(s for s in t_schema.concrete_fields if s.field in rel_mask)
            t_attnames = {s.attname for s in t_specs}
            if any(pks.attname not in t_attnames for pks in t_schema.pk_specs):
                return False, None, None
            rel_specs_by_key[jk] = t_specs

    return True, base_specs, rel_specs_by_key
