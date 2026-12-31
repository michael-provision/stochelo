from collections import defaultdict, deque
from dataclasses import dataclass
import datetime
from decimal import Decimal
from itertools import chain
import sys
from typing import Any
import uuid

from django.conf import settings
from django.db import connections, models, router, transaction
from django.db.models.base import ModelState
from django.db.models.deletion import (
    CASCADE,
    DO_NOTHING,
    PROTECT,
    RESTRICT,
    SET_DEFAULT,
    SET_NULL,
    ProtectedError,
    RestrictedError,
    get_candidate_relations_to_delete,
)
from django.db.models.expressions import BaseExpression, Combinable, Value
from django.db.models.signals import post_delete, pre_delete
from django.db.models.sql import UpdateQuery
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE
from django.utils import timezone

from stochelo._native import NativeQueryPlan, hydrate_models
from stochelo.bridge import (
    apply_row_converters,
    resolve_db_params,
    validate_function_features,
    validate_pg_integer_bindings,
    validate_pg_write_bindings,
)
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    DELETION_SKIP_COLLECTION,
    FieldSpec,
    ModelNativeSchema,
    _is_supported_custom_key,
    can_hydrate_model_natively,
    can_native_delete,
    get_native_schema,
    native_connection_fallback,
    resolve_colref_converters,
    resolve_field_converter,
)
from stochelo.telemetry import record_native_execution
from stochelo.wire import (
    LazyCursor,
    try_execute_wire_model_select,
    try_execute_wire_plan_models,
    try_execute_wire_plan_values_list,
    try_execute_wire_rows,
    try_execute_wire_values_list,
    try_execute_wire_write,
)

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})
_SUPPORTED_ON_DELETE = (CASCADE, SET_NULL, SET_DEFAULT, PROTECT, RESTRICT)


@dataclass(frozen=True)
class CascadeEdge:
    parent_model: type[models.Model]
    child_model: type[models.Model]
    child_schema: ModelNativeSchema
    field: models.Field
    fk_col: str
    fk_nullable: bool
    parent_target_spec: FieldSpec
    action: str  # "cascade" | "generic_cascade" | "set_null" | "set_default" | "set_value" | "set_callable" | "protect" | "restrict"
    default_val: Any = None
    set_callable: Any = None
    generic_ct_field: models.Field | None = None
    generic_ct_col: str | None = None
    generic_oid_field: models.Field | None = None
    generic_owner_model: type[models.Model] | None = None
    generic_for_concrete_model: bool = True


def _get_generic_relation_cls() -> type | None:
    mod = sys.modules.get("django.contrib.contenttypes.fields")
    if mod is None:
        return None
    return getattr(mod, "GenericRelation", None)


@dataclass(frozen=True)
class CascadeGraphPlan:
    root_model: type[models.Model]
    edges_by_parent: dict[type[models.Model], tuple[CascadeEdge, ...]]
    schemas_by_model: dict[type[models.Model], ModelNativeSchema]
    visited_models: tuple[type[models.Model], ...]
    fast_deletable_leaves: frozenset[type[models.Model]]
    cycle_models: frozenset[type[models.Model]]
    referenced_specs_by_model: dict[type[models.Model], tuple[FieldSpec, ...]]


_CASCADE_GRAPH_CACHE_ATTR = "_stochelo_cascade_graph_entry"


def _has_standard_base_manager(model: type[models.Model]) -> bool:
    mgr = getattr(model, "_base_manager", None)
    if mgr is None:
        return False
    mgr_cls = type(mgr)
    if mgr_cls is models.Manager:
        return True
    if mgr_cls.__name__ == "StocheloManager" and mgr_cls.__module__ == "stochelo.queryset":
        return True
    if mgr_cls.get_queryset is models.Manager.get_queryset:
        qs_cls = getattr(mgr_cls, "_queryset_class", None)
        if (
            qs_cls is not None
            and qs_cls.__init__ is models.QuerySet.__init__
            and qs_cls.filter is models.QuerySet.filter
            and qs_cls._filter_or_exclude is models.QuerySet._filter_or_exclude
            and qs_cls._filter_or_exclude_inplace is models.QuerySet._filter_or_exclude_inplace
            and qs_cls._raw_delete is models.QuerySet._raw_delete
            and qs_cls.update is models.QuerySet.update
        ):
            return True
    return False


def _pk_is_fast_primitive(pk_spec: FieldSpec) -> bool:
    return pk_spec.is_fast_int or pk_spec.is_fast_str


def _field_is_supported_scalar(spec: FieldSpec) -> bool:
    return (
        spec.is_fast_int
        or spec.is_fast_str
        or spec.is_uuid
        or spec.is_decimal
        or spec.is_date
        or spec.is_datetime
        or spec.is_time
    )


def _is_supported_delete_key(spec: FieldSpec) -> bool:
    return (
        _field_is_supported_scalar(spec)
        or (spec.is_boolean and spec.fast_type_tag == 3)
        or spec.is_fast_float
        or spec.is_binary
        or spec.is_duration
        or spec.is_ip
        or _is_supported_custom_key(spec)
    )


def _pk_is_supported_scalar(schema: ModelNativeSchema) -> bool:
    return not schema.is_composite_pk and _is_supported_delete_key(schema.pk_spec)


def _convert_field_values(
    schema: ModelNativeSchema,
    spec: FieldSpec,
    raw_vals: list[Any],
    conn: Any,
) -> list[Any]:
    if not raw_vals or _pk_is_fast_primitive(spec):
        return raw_vals
    _, conv_entry = resolve_field_converter(schema, spec.column, conn)
    if conv_entry is None:
        return raw_vals
    col_expr, combined = conv_entry
    out: list[Any] = []
    for v in raw_vals:
        cur = v
        for conv in combined:
            cur = conv(cur, col_expr, conn)
        out.append(cur)
    return out


def _convert_pk_values(schema: ModelNativeSchema, raw_pks: list[Any], conn: Any) -> list[Any]:
    return _convert_field_values(schema, schema.pk_spec, raw_pks, conn)


def supports_native_delete_pk(instance: models.Model) -> bool:
    if type(instance).__hash__ is not models.Model.__hash__:
        return False
    pk = instance.pk
    if type(pk) is int or type(pk) is str:
        return True
    try:
        hash(pk)
    except TypeError:
        return False
    if isinstance(pk, tuple):
        return not any(hasattr(value, "resolve_expression") for value in pk)
    return not hasattr(pk, "resolve_expression")


def _prep_pk_param(pk_spec: FieldSpec, pk: Any, conn: Any) -> Any:
    if (pk_spec.is_fast_int and type(pk) is int) or (pk_spec.is_fast_str and type(pk) is str):
        return pk
    if pk_spec.is_fast_int and conn.vendor == "postgresql":
        return pk_spec.field.get_prep_value(pk)
    return pk_spec.field.get_db_prep_value(pk, connection=conn, prepared=False)


def _prep_pk_params(pk_spec: FieldSpec, pks: list[Any], conn: Any) -> list[Any]:
    if pk_spec.is_fast_int:
        if all(type(pk) is int for pk in pks):
            if conn.vendor == "postgresql" and conn.settings_dict["OPTIONS"].get("server_side_binding"):
                validate_pg_integer_bindings(conn, pk_spec, pks, mark_rollback=False)
            return pks
    elif pk_spec.is_fast_str:
        if all(type(pk) is str for pk in pks):
            return pks
    field = pk_spec.field
    return [field.get_db_prep_value(pk, connection=conn, prepared=False) for pk in pks]


def _normalize_instance_pk(pk_spec: FieldSpec, pk: Any) -> Any:
    if pk_spec.is_fast_int:
        if type(pk) is int:
            return pk
        return pk_spec.field.get_prep_value(pk)
    if pk_spec.is_fast_str and type(pk) is str:
        return pk
    if pk_spec.is_uuid and type(pk) is uuid.UUID:
        return pk
    return pk_spec.field.to_python(pk)


def _model_has_delete_signals(model: type[models.Model]) -> bool:
    if model._meta.auto_created:
        return False
    return bool(pre_delete.has_listeners(model) or post_delete.has_listeners(model))


def _hydrate_model_rows(
    model: type[models.Model],
    schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    rows: list[tuple[Any, ...]],
) -> list[models.Model]:
    if not rows:
        return []
    bool_mask_t, converters = resolve_colref_converters(schema, schema.select_refs, {}, conn)
    if converters:
        rows = apply_row_converters(rows, converters, conn)
    if can_hydrate_model_natively(schema):
        return hydrate_models(
            model,
            ModelState,
            db_alias,
            schema.attnames,
            list(bool_mask_t),
            rows,
        )
    if any(bool_mask_t):
        rows = [
            tuple((bool(v) if (b and v in (1, 0)) else v) for v, b in zip(row, bool_mask_t))
            for row in rows
        ]
    return [model.from_db(db_alias, schema.attnames, row) for row in rows]


def _validate_static_set_value(field: models.Field, val: Any) -> tuple[bool, Any]:
    if val is None:
        return bool(field.null), None
    if isinstance(val, (BaseExpression, Combinable)):
        return False, None
    if isinstance(val, models.Model):
        if isinstance(field, models.ForeignKey) and isinstance(val, field.related_model):
            return True, val
        return False, None
    target = field.target_field if isinstance(field, models.ForeignKey) else field
    if isinstance(target, (models.IntegerField, models.AutoField)):
        if type(val) is int:
            return True, val
        return False, None
    if isinstance(target, (models.CharField, models.TextField)):
        if type(val) is str:
            return True, val
        return False, None
    if isinstance(target, models.UUIDField):
        if isinstance(val, uuid.UUID):
            return True, val
        if isinstance(val, str):
            try:
                return True, uuid.UUID(val)
            except (ValueError, AttributeError):
                return False, None
        return False, None
    if isinstance(target, models.DecimalField):
        if isinstance(val, Decimal) and val.is_finite():
            return True, val
        if type(val) is int:
            return True, Decimal(val)
        return False, None
    if isinstance(target, models.DateTimeField):
        if type(val) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(val):
                return False, None
            return True, val
        return False, None
    if isinstance(target, models.DateField):
        if type(val) is datetime.date:
            return True, val
        return False, None
    if isinstance(target, models.TimeField):
        if type(val) is datetime.time and val.tzinfo is None:
            return True, val
        return False, None
    return False, None


def _extract_set_on_delete(
    on_delete: Any,
    field: models.Field,
) -> tuple[str | None, Any, Any]:
    if (
        not callable(on_delete)
        or getattr(on_delete, "__name__", None) != "set_on_delete"
        or getattr(on_delete, "__module__", None) != "django.db.models.deletion"
    ):
        return None, None, None
    deconstruct = getattr(on_delete, "deconstruct", None)
    if not callable(deconstruct):
        return None, None, None
    try:
        path, args, kwargs = deconstruct()
    except Exception:
        return None, None, None
    if path != "django.db.models.SET" or len(args) != 1 or kwargs:
        return None, None, None
    arg = args[0]
    if callable(arg):
        return "set_callable", None, arg
    ok_val, static_val = _validate_static_set_value(field, arg)
    if not ok_val:
        return None, None, None
    return "set_value", static_val, None


def _resolve_runtime_set_value(
    field: models.Field,
    child_model: type[models.Model],
    val: Any,
) -> Any:
    if isinstance(val, models.Model):
        if not isinstance(field, models.ForeignKey) or not isinstance(val, field.related_model):
            raise ValueError(
                f'Cannot assign "{val!r}": "{child_model._meta.object_name}.{field.name}" '
                f'must be a "{field.related_model._meta.object_name}" instance.'
            )
        target_val = getattr(val, field.target_field.attname)
        if not val._is_pk_set() or target_val is None:
            raise ValueError(
                f'Cannot assign "{val!r}": "{child_model._meta.object_name}.{field.name}" '
                f'must be a saved "{field.related_model._meta.object_name}" instance.'
            )
        return target_val
    if type(val) is Value and not isinstance(val.value, (BaseExpression, Combinable)):
        return val.value
    return val


def _extract_static_default(field: models.Field) -> tuple[bool, Any]:
    if getattr(field, "db_default", models.NOT_PROVIDED) is not models.NOT_PROVIDED:
        return False, None
    if not field.has_default():
        return False, None
    if callable(field.default):
        return False, None
    val = field.get_default()
    if val is None:
        return bool(field.null), None
    if isinstance(val, (BaseExpression, Combinable, models.Model)):
        return False, None
    target = field.target_field if isinstance(field, models.ForeignKey) else field
    if isinstance(target, (models.IntegerField, models.AutoField)):
        if type(val) is int:
            return True, val
        return False, None
    if isinstance(target, (models.CharField, models.TextField)):
        if type(val) is str:
            return True, val
        return False, None
    if isinstance(target, models.UUIDField):
        if isinstance(val, uuid.UUID):
            return True, val
        if isinstance(val, str):
            try:
                return True, uuid.UUID(val)
            except (ValueError, AttributeError):
                return False, None
        return False, None
    if isinstance(target, models.DecimalField):
        if isinstance(val, Decimal) and val.is_finite():
            return True, val
        if type(val) is int:
            return True, Decimal(val)
        return False, None
    if isinstance(target, models.DateTimeField):
        if type(val) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(val):
                return False, None
            return True, val
        return False, None
    if isinstance(target, models.DateField):
        if type(val) is datetime.date:
            return True, val
        return False, None
    if isinstance(target, models.TimeField):
        if type(val) is datetime.time and val.tzinfo is None:
            return True, val
        return False, None
    return False, None


def _has_cycle_in_edges(
    nodes: set[type[models.Model]],
    adj: dict[type[models.Model], set[type[models.Model]]],
) -> bool:
    # Standard 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=done).
    color: dict[type[models.Model], int] = {n: 0 for n in nodes}
    for start in nodes:
        if color[start] != 0:
            continue
        stack: list[tuple[type[models.Model], Any]] = [(start, iter(adj.get(start, ())))]
        color[start] = 1
        while stack:
            node, it = stack[-1]
            try:
                nxt = next(it)
                st = color.get(nxt, 0)
                if st == 1:
                    return True
                if st == 0:
                    color[nxt] = 1
                    stack.append((nxt, iter(adj.get(nxt, ()))))
            except StopIteration:
                color[node] = 2
                stack.pop()
    return False


def _models_in_any_cycle(
    nodes: set[type[models.Model]],
    adj: dict[type[models.Model], set[type[models.Model]]],
) -> frozenset[type[models.Model]]:
    # Find all nodes that can reach themselves via >= 1 directed edge.
    in_cycle: set[type[models.Model]] = set()
    for start in nodes:
        seen: set[type[models.Model]] = set()
        queue = deque(adj.get(start, ()))
        while queue:
            cur = queue.popleft()
            if cur is start:
                in_cycle.add(start)
                break
            if cur not in seen:
                seen.add(cur)
                queue.extend(adj.get(cur, ()))
    return frozenset(in_cycle)


def _build_static_cascade_graph(
    root_schema: ModelNativeSchema,
) -> tuple[CascadeGraphPlan | None, str | None]:
    root_model = root_schema.model
    if root_schema.is_mti or root_model._meta.proxy:
        return None, "model_inheritance_or_proxy"
    if not _pk_is_supported_scalar(root_schema):
        return None, "has_cascade_or_private_relations"

    schemas_by_model: dict[type[models.Model], ModelNativeSchema] = {root_model: root_schema}
    edges_by_parent: dict[type[models.Model], tuple[CascadeEdge, ...]] = {}
    restrict_targets: set[type[models.Model]] = set()
    non_null_dep_adj: dict[type[models.Model], set[type[models.Model]]] = defaultdict(set)
    full_cascade_adj: dict[type[models.Model], set[type[models.Model]]] = defaultdict(set)

    queue: deque[type[models.Model]] = deque([root_model])
    visited: set[type[models.Model]] = {root_model}

    generic_rel_cls = _get_generic_relation_cls()

    while queue:
        model = queue.popleft()
        opts = model._meta
        if not _has_standard_base_manager(model):
            return None, "has_cascade_or_private_relations"

        parent_schema = schemas_by_model[model]
        model_edges: list[CascadeEdge] = []
        for rel in get_candidate_relations_to_delete(opts):
            field = rel.field
            on_delete = field.remote_field.on_delete
            if on_delete in DELETION_SKIP_COLLECTION:
                continue
            set_action: str | None = None
            set_static_val: Any = None
            set_callable: Any = None
            if on_delete not in _SUPPORTED_ON_DELETE:
                set_action, set_static_val, set_callable = _extract_set_on_delete(on_delete, field)
                if set_action is None:
                    return None, "has_cascade_or_private_relations"
            if getattr(field, "column", None) is None:
                return None, "has_cascade_or_private_relations"
            foreign_rel_fields = getattr(field, "foreign_related_fields", None)
            if not foreign_rel_fields or len(foreign_rel_fields) != 1:
                return None, "has_cascade_or_private_relations"
            parent_target_field = foreign_rel_fields[0]
            parent_target_col = getattr(parent_target_field, "column", None)
            if parent_target_col is None:
                return None, "has_cascade_or_private_relations"
            parent_target_spec = parent_schema.local_fields_by_column.get(parent_target_col)
            if parent_target_spec is None or not _is_supported_delete_key(parent_target_spec):
                return None, "has_cascade_or_private_relations"

            child_model = rel.related_model
            child_schema = get_native_schema(child_model)
            if (
                child_schema is None
                or child_schema.is_mti
                or child_model._meta.proxy
                or not _pk_is_supported_scalar(child_schema)
            ):
                return None, "has_cascade_or_private_relations"
            if not _has_standard_base_manager(child_model):
                return None, "has_cascade_or_private_relations"
            schemas_by_model[child_model] = child_schema

            if on_delete is CASCADE:
                action = "cascade"
                def_val = None
                full_cascade_adj[model].add(child_model)
                if not field.null:
                    non_null_dep_adj[model].add(child_model)
                if child_model not in visited:
                    visited.add(child_model)
                    queue.append(child_model)
            elif on_delete is SET_NULL:
                if not field.null:
                    return None, "has_cascade_or_private_relations"
                action = "set_null"
                def_val = None
            elif on_delete is SET_DEFAULT:
                ok_def, def_val = _extract_static_default(field)
                if not ok_def:
                    return None, "has_cascade_or_private_relations"
                action = "set_default"
            elif set_action is not None:
                action = set_action
                def_val = set_static_val
            elif on_delete is PROTECT:
                action = "protect"
                def_val = None
            elif on_delete is RESTRICT:
                action = "restrict"
                def_val = None
                restrict_targets.add(child_model)
                non_null_dep_adj[model].add(child_model)
            else:
                return None, "has_cascade_or_private_relations"

            model_edges.append(
                CascadeEdge(
                    parent_model=model,
                    child_model=child_model,
                    child_schema=child_schema,
                    field=field,
                    fk_col=field.column,
                    fk_nullable=bool(field.null),
                    parent_target_spec=parent_target_spec,
                    action=action,
                    default_val=def_val,
                    set_callable=set_callable,
                )
            )

        for priv_f in opts.private_fields:
            if not hasattr(priv_f, "bulk_related_objects"):
                continue
            if (
                generic_rel_cls is None
                or not isinstance(priv_f, generic_rel_cls)
                or type(priv_f).bulk_related_objects is not generic_rel_cls.bulk_related_objects
                or priv_f.model is not model
            ):
                return None, "has_cascade_or_private_relations"
            child_model = priv_f.remote_field.model
            if not isinstance(child_model, type) or not issubclass(child_model, models.Model):
                return None, "has_cascade_or_private_relations"
            child_schema = get_native_schema(child_model)
            if (
                child_schema is None
                or child_schema.is_mti
                or child_model._meta.proxy
                or not _pk_is_supported_scalar(child_schema)
            ):
                return None, "has_cascade_or_private_relations"
            if not _has_standard_base_manager(child_model):
                return None, "has_cascade_or_private_relations"
            try:
                ct_field = child_model._meta.get_field(priv_f.content_type_field_name)
                oid_field = child_model._meta.get_field(priv_f.object_id_field_name)
            except Exception:
                return None, "has_cascade_or_private_relations"
            if not isinstance(ct_field, models.ForeignKey):
                return None, "has_cascade_or_private_relations"
            ct_target = getattr(ct_field, "target_field", None)
            if (
                ct_target is None
                or ct_field.related_model is None
                or ct_target is not ct_field.related_model._meta.pk
            ):
                return None, "has_cascade_or_private_relations"
            ct_col = getattr(ct_field, "column", None)
            oid_col = getattr(oid_field, "column", None)
            if ct_col is None or oid_col is None:
                return None, "has_cascade_or_private_relations"
            ct_spec = child_schema.local_fields_by_column.get(ct_col)
            oid_spec = child_schema.local_fields_by_column.get(oid_col)
            if (
                ct_spec is None
                or oid_spec is None
                or not _field_is_supported_scalar(ct_spec)
                or not _field_is_supported_scalar(oid_spec)
            ):
                return None, "has_cascade_or_private_relations"
            schemas_by_model[child_model] = child_schema
            full_cascade_adj[model].add(child_model)
            if child_model not in visited:
                visited.add(child_model)
                queue.append(child_model)
            model_edges.append(
                CascadeEdge(
                    parent_model=model,
                    child_model=child_model,
                    child_schema=child_schema,
                    field=priv_f,
                    fk_col=oid_col,
                    fk_nullable=True,
                    parent_target_spec=parent_schema.pk_spec,
                    action="generic_cascade",
                    generic_ct_field=ct_field,
                    generic_ct_col=ct_col,
                    generic_oid_field=oid_field,
                    generic_owner_model=priv_f.model,
                    generic_for_concrete_model=bool(priv_f.for_concrete_model),
                )
            )

        edges_by_parent[model] = tuple(model_edges)

    all_nodes = set(schemas_by_model.keys())
    if _has_cycle_in_edges(all_nodes, non_null_dep_adj):
        return None, "has_cascade_or_private_relations"

    cycle_models = _models_in_any_cycle(all_nodes, full_cascade_adj)

    # A model is a statically fast-deletable leaf iff:
    # - it is not the root model
    # - it has zero non-DO_NOTHING outgoing reverse edges
    # - it is not targeted by any RESTRICT edge in the graph
    # - it is not part of any cycle
    fast_leaves: set[type[models.Model]] = set()
    for m in visited:
        if m is root_model:
            continue
        if m in restrict_targets or m in cycle_models:
            continue
        if not edges_by_parent.get(m):
            fast_leaves.add(m)

    referenced_specs_by_model: dict[type[models.Model], tuple[FieldSpec, ...]] = {}
    for m in visited:
        m_schema = schemas_by_model[m]
        ref_cols = {m_schema.pk_column}
        for edge in edges_by_parent.get(m, ()):
            ref_cols.add(edge.parent_target_spec.column)
        referenced_specs_by_model[m] = tuple(
            s for s in m_schema.concrete_fields if s.column in ref_cols
        )

    return (
        CascadeGraphPlan(
            root_model=root_model,
            edges_by_parent=edges_by_parent,
            schemas_by_model=schemas_by_model,
            visited_models=tuple(visited),
            fast_deletable_leaves=frozenset(fast_leaves),
            cycle_models=cycle_models,
            referenced_specs_by_model=referenced_specs_by_model,
        ),
        None,
    )


def build_cascade_graph(
    root_schema: ModelNativeSchema,
) -> tuple[CascadeGraphPlan | None, str | None]:
    root_model = root_schema.model
    cached = root_model.__dict__.get(_CASCADE_GRAPH_CACHE_ATTR)
    graph: CascadeGraphPlan | None = None
    reason: str | None = None
    if cached is not None:
        stamp, c_graph, c_reason = cached
        if (
            c_graph is None or c_graph.schemas_by_model.get(root_model) is root_schema
        ) and all(id(m._meta.related_objects) == rel_id for m, rel_id in stamp):
            graph, reason = c_graph, c_reason
        else:
            cached = None
    if cached is None:
        graph, reason = _build_static_cascade_graph(root_schema)
        if graph is not None:
            stamp = tuple((m, id(m._meta.related_objects)) for m in graph.visited_models)
        else:
            stamp = ((root_model, id(root_model._meta.related_objects)),)
        setattr(root_model, _CASCADE_GRAPH_CACHE_ATTR, (stamp, graph, reason))

    if graph is None:
        return None, reason

    return graph, None


def _exec_write_rowcount(
    conn: Any,
    lazy_cur: LazyCursor,
    sql_str: str,
    params: list[Any] | tuple[Any, ...],
) -> int:
    wire_ok, wire_res = try_execute_wire_write(conn, sql_str, params)
    if wire_ok and wire_res is not None:
        rc = wire_res[0]
        return int(rc) if rc and rc > 0 else 0
    cur = lazy_cur.get()
    cur.execute(sql_str, params)
    return int(cur.rowcount) if cur.rowcount and cur.rowcount > 0 else 0


def _convert_rows_by_specs(
    schema: ModelNativeSchema,
    ref_specs: tuple[FieldSpec, ...],
    raw_rows: list[tuple[Any, ...]],
    conn: Any,
) -> list[tuple[Any, ...]]:
    if not raw_rows:
        return []
    converted_cols: list[list[Any]] = [
        _convert_field_values(schema, spec, [r[i] for r in raw_rows], conn)
        for i, spec in enumerate(ref_specs)
    ]
    return list(zip(*converted_cols))


def _fetch_parent_target_values(
    lazy_cur: LazyCursor,
    conn: Any,
    parent_schema: ModelNativeSchema,
    target_spec: FieldSpec,
    parent_pks: list[Any],
    batch_size: int,
) -> list[Any]:
    qn = conn.ops.quote_name
    table_q = qn(parent_schema.table)
    pk_q = qn(parent_schema.pk_column)
    target_q = qn(target_spec.column)
    converted_found: list[Any] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        params = _prep_pk_params(parent_schema.pk_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {target_q} FROM {table_q} WHERE {pk_q} IN ({placeholders})"
        wire_ok, wire_vals = try_execute_wire_values_list(
            conn, parent_schema, target_spec, sql_str, params, flat=True
        )
        if wire_ok and wire_vals is not None:
            for val in wire_vals:
                if val is not None:
                    converted_found.append(val)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = [row[0] for row in cur.fetchall() if row[0] is not None]
        if raw_batch:
            converted_found.extend(
                _convert_field_values(parent_schema, target_spec, raw_batch, conn)
            )
    if not converted_found:
        return []
    return list(dict.fromkeys(v for v in converted_found if v is not None))


def _fetch_pks_by_fk(
    lazy_cur: LazyCursor,
    conn: Any,
    child_schema: ModelNativeSchema,
    fk_col: str,
    parent_pk_spec: FieldSpec,
    parent_pks: list[Any],
    batch_size: int,
) -> list[Any]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    pk_q = f"{table_q}.{qn(child_schema.pk_column)}"
    fk_q = f"{table_q}.{qn(fk_col)}"
    found: list[Any] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        params = _prep_pk_params(parent_pk_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {pk_q} FROM {table_q} WHERE {fk_q} IN ({placeholders})"
        wire_ok, wire_vals = try_execute_wire_values_list(
            conn, child_schema, child_schema.pk_spec, sql_str, params, flat=True
        )
        if wire_ok and wire_vals is not None:
            found.extend(wire_vals)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = [row[0] for row in cur.fetchall()]
        if raw_batch:
            found.extend(_convert_pk_values(child_schema, raw_batch, conn))
    return found


def _fetch_referenced_cols_by_fk(
    lazy_cur: LazyCursor,
    conn: Any,
    child_schema: ModelNativeSchema,
    ref_specs: tuple[FieldSpec, ...],
    fk_col: str,
    parent_target_spec: FieldSpec,
    parent_vals: list[Any],
    batch_size: int,
) -> tuple[list[Any], dict[str, dict[Any, Any]]]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    cols_q = ", ".join(f"{table_q}.{qn(s.column)}" for s in ref_specs)
    fk_q = f"{table_q}.{qn(fk_col)}"
    rows: list[tuple[Any, ...]] = []
    for start in range(0, len(parent_vals), batch_size):
        batch = parent_vals[start : start + batch_size]
        params = _prep_pk_params(parent_target_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {cols_q} FROM {table_q} WHERE {fk_q} IN ({placeholders})"
        wire_ok, wire_rows = try_execute_wire_rows(conn, child_schema, ref_specs, sql_str, params)
        if wire_ok and wire_rows is not None:
            rows.extend(wire_rows)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = cur.fetchall()
        if raw_batch:
            rows.extend(_convert_rows_by_specs(child_schema, ref_specs, raw_batch, conn))
    if not rows:
        return [], {}
    pk_idx = next(i for i, s in enumerate(ref_specs) if s.column == child_schema.pk_column)
    child_pks = [r[pk_idx] for r in rows]
    extra_by_col: dict[str, dict[Any, Any]] = {}
    for i, spec in enumerate(ref_specs):
        if i == pk_idx:
            continue
        col_map: dict[Any, Any] = {}
        for r in rows:
            col_v = r[i]
            if col_v is not None:
                col_map[r[pk_idx]] = col_v
        extra_by_col[spec.column] = col_map
    return child_pks, extra_by_col


def _fetch_instances_by_fk(
    lazy_cur: LazyCursor,
    conn: Any,
    db_alias: str,
    child_model: type[models.Model],
    child_schema: ModelNativeSchema,
    fk_col: str,
    parent_pk_spec: FieldSpec,
    parent_pks: list[Any],
    batch_size: int,
) -> list[models.Model]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    cols_q = ", ".join(f"{table_q}.{qn(c)}" for c in child_schema.columns)
    fk_q = f"{table_q}.{qn(fk_col)}"
    instances: list[models.Model] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        params = _prep_pk_params(parent_pk_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {cols_q} FROM {table_q} WHERE {fk_q} IN ({placeholders})"
        wire_ok, wire_objs = try_execute_wire_model_select(
            conn, child_schema, db_alias, sql_str, params
        )
        if wire_ok and wire_objs is not None:
            instances.extend(wire_objs)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = cur.fetchall()
        if raw_batch:
            instances.extend(_hydrate_model_rows(child_model, child_schema, db_alias, conn, raw_batch))
    return instances


def _fetch_referenced_cols_by_generic(
    lazy_cur: LazyCursor,
    conn: Any,
    child_schema: ModelNativeSchema,
    ref_specs: tuple[FieldSpec, ...],
    ct_col: str,
    ct_param: Any,
    oid_col: str,
    oid_field: models.Field,
    parent_pks: list[Any],
    batch_size: int,
) -> tuple[list[Any], dict[str, dict[Any, Any]]]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    cols_q = ", ".join(f"{table_q}.{qn(s.column)}" for s in ref_specs)
    ct_q = f"{table_q}.{qn(ct_col)}"
    oid_q = f"{table_q}.{qn(oid_col)}"
    rows: list[tuple[Any, ...]] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        oid_params = [oid_field.get_db_prep_value(pk, connection=conn, prepared=False) for pk in batch]
        placeholders = ", ".join(["%s"] * len(oid_params))
        sql_str = f"SELECT {cols_q} FROM {table_q} WHERE {ct_q} = %s AND {oid_q} IN ({placeholders})"
        params = [ct_param, *oid_params]
        wire_ok, wire_rows = try_execute_wire_rows(conn, child_schema, ref_specs, sql_str, params)
        if wire_ok and wire_rows is not None:
            rows.extend(wire_rows)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = cur.fetchall()
        if raw_batch:
            rows.extend(_convert_rows_by_specs(child_schema, ref_specs, raw_batch, conn))
    if not rows:
        return [], {}
    pk_idx = next(i for i, s in enumerate(ref_specs) if s.column == child_schema.pk_column)
    child_pks = [r[pk_idx] for r in rows]
    extra_by_col: dict[str, dict[Any, Any]] = {}
    for i, spec in enumerate(ref_specs):
        if i == pk_idx:
            continue
        col_map: dict[Any, Any] = {}
        for r in rows:
            col_v = r[i]
            if col_v is not None:
                col_map[r[pk_idx]] = col_v
        extra_by_col[spec.column] = col_map
    return child_pks, extra_by_col


def _fetch_instances_by_generic(
    lazy_cur: LazyCursor,
    conn: Any,
    db_alias: str,
    child_model: type[models.Model],
    child_schema: ModelNativeSchema,
    ct_col: str,
    ct_param: Any,
    oid_col: str,
    oid_field: models.Field,
    parent_pks: list[Any],
    batch_size: int,
) -> list[models.Model]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    cols_q = ", ".join(f"{table_q}.{qn(c)}" for c in child_schema.columns)
    ct_q = f"{table_q}.{qn(ct_col)}"
    oid_q = f"{table_q}.{qn(oid_col)}"
    instances: list[models.Model] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        oid_params = [oid_field.get_db_prep_value(pk, connection=conn, prepared=False) for pk in batch]
        placeholders = ", ".join(["%s"] * len(oid_params))
        sql_str = f"SELECT {cols_q} FROM {table_q} WHERE {ct_q} = %s AND {oid_q} IN ({placeholders})"
        params = [ct_param, *oid_params]
        wire_ok, wire_objs = try_execute_wire_model_select(
            conn, child_schema, db_alias, sql_str, params
        )
        if wire_ok and wire_objs is not None:
            instances.extend(wire_objs)
            continue
        cur = lazy_cur.get()
        cur.execute(sql_str, params)
        raw_batch = cur.fetchall()
        if raw_batch:
            instances.extend(_hydrate_model_rows(child_model, child_schema, db_alias, conn, raw_batch))
    return instances


def _topological_delete_order(
    models_to_delete: list[type[models.Model]],
    dependencies: dict[type[models.Model], set[type[models.Model]]],
) -> list[type[models.Model]]:
    """Order models so every dependency (child) is deleted before any model depending on it."""
    ordered: list[type[models.Model]] = []
    placed: set[type[models.Model]] = set()
    remaining = list(models_to_delete)
    while len(ordered) < len(remaining):
        progressed = False
        for m in remaining:
            if m in placed:
                continue
            deps = dependencies.get(m)
            if not (deps and deps.difference(placed)):
                ordered.append(m)
                placed.add(m)
                progressed = True
        if not progressed:
            for m in remaining:
                if m not in placed:
                    ordered.append(m)
                    placed.add(m)
            break
    return ordered


@dataclass
class _CollectedFieldUpdate:
    field: models.Field
    value: Any
    pks: set[Any]

    def execute(self, conn: Any, cursor: LazyCursor, using: str) -> None:
        query = UpdateQuery(self.field.model)
        query.add_update_values({self.field.name: self.value})
        pks = list(self.pks)
        for start in range(0, len(pks), GET_ITERATOR_CHUNK_SIZE):
            query.clear_where()
            query.add_filter("pk__in", pks[start : start + GET_ITERATOR_CHUNK_SIZE])
            sql, params = query.get_compiler(using).as_sql()
            _exec_write_rowcount(conn, cursor, sql, params)


def _execute_cascade_delete_core(
    *,
    graph: CascadeGraphPlan,
    root_schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    origin: Any,
    root_pks: list[Any],
    root_instances_by_pk: dict[Any, models.Model] | None,
    signal_models: set[type[models.Model]],
) -> tuple[int, dict[str, int]]:
    qn = conn.ops.quote_name
    can_defer = bool(conn.features.can_defer_constraint_checks)
    effective_fast_leaves = graph.fast_deletable_leaves - signal_models

    collected_pks: dict[type[models.Model], set[Any]] = {}
    collected_instances: dict[type[models.Model], dict[Any, models.Model]] = {}
    prefetched_target_vals: dict[tuple[type[models.Model], str], dict[Any, Any]] = defaultdict(dict)
    dependencies: dict[type[models.Model], set[type[models.Model]]] = defaultdict(set)
    # Fast-deletes:
    # ("fk", child_model, child_schema, tuple_of_(fk_col, parent_target_spec, parent_vals))
    # ("generic", child_model, child_schema, ct_col, ct_param, oid_col, oid_field, parent_pks)
    fast_deletes: list[tuple[Any, ...]] = []
    # Field updates: (child_schema, field, fk_col, new_value, parent_pk_spec, parent_pks_list)
    field_updates: list[
        tuple[ModelNativeSchema, models.Field, str, Any, FieldSpec, list[Any]]
        | _CollectedFieldUpdate
    ] = []
    collected_updates: dict[tuple[models.Field, Any], _CollectedFieldUpdate] = {}
    # Restricted tracking: {child_model: {field: set_of_child_pks}}
    restricted_pks: dict[type[models.Model], dict[models.Field, set[Any]]] = defaultdict(
        lambda: defaultdict(set)
    )

    def _batch_size_for(field_list: list[models.Field], count: int) -> int:
        bs = conn.ops.bulk_batch_size(field_list, range(max(count, 1)))
        return max(int(bs), 1)

    def _collect(
        cur: Any,
        model: type[models.Model],
        pks: list[Any],
        instances_by_pk: dict[Any, models.Model] | None = None,
    ) -> None:
        if not pks:
            return
        seen = collected_pks.setdefault(model, set())
        new_pks = [pk for pk in pks if pk not in seen]
        if not new_pks:
            return
        seen.update(new_pks)

        if instances_by_pk is not None:
            inst_map = collected_instances.setdefault(model, {})
            for pk in new_pks:
                inst = instances_by_pk.get(pk)
                if inst is not None:
                    inst_map.setdefault(pk, inst)

        edges = graph.edges_by_parent.get(model, ())
        if not edges:
            return

        parent_schema = graph.schemas_by_model[model]
        parent_pk_spec = parent_schema.pk_spec
        parent_vals_cache: dict[str, list[Any]] = {parent_pk_spec.column: new_pks}

        def _get_parent_join_vals(target_spec: FieldSpec) -> list[Any]:
            col = target_spec.column
            cached_vals = parent_vals_cache.get(col)
            if cached_vals is not None:
                return cached_vals
            prefetched_map = prefetched_target_vals.get((model, col))
            if prefetched_map is not None and all(pk in prefetched_map for pk in new_pks):
                vals = list(dict.fromkeys(prefetched_map[pk] for pk in new_pks if prefetched_map[pk] is not None))
            elif instances_by_pk is not None and all(
                pk in instances_by_pk and target_spec.attname in instances_by_pk[pk].__dict__
                for pk in new_pks
            ):
                extracted: list[Any] = []
                for pk in new_pks:
                    raw_v = instances_by_pk[pk].__dict__[target_spec.attname]
                    if raw_v is not None:
                        extracted.append(_normalize_instance_pk(target_spec, raw_v))
                vals = list(dict.fromkeys(extracted))
            else:
                bs_parent = _batch_size_for([parent_pk_spec.field], len(new_pks))
                vals = _fetch_parent_target_values(
                    cur, conn, parent_schema, target_spec, new_pks, bs_parent
                )
            parent_vals_cache[col] = vals
            return vals

        model_fast_deletes: dict[
            type[models.Model], list[tuple[str, FieldSpec, list[Any]]]
        ] = defaultdict(list)
        protected_by_key: dict[str, list[Any]] = defaultdict(list)
        generic_edges: list[CascadeEdge] = []

        for edge in edges:
            if edge.action == "generic_cascade":
                generic_edges.append(edge)
                continue
            target_spec = edge.parent_target_spec
            join_vals = _get_parent_join_vals(target_spec)
            if not join_vals:
                continue

            if edge.action == "cascade":
                if edge.child_model in effective_fast_leaves:
                    model_fast_deletes[edge.child_model].append(
                        (edge.fk_col, target_spec, join_vals)
                    )
                    continue
                bs = _batch_size_for([edge.field], len(join_vals))
                child_inst_map: dict[Any, models.Model] | None = None
                if edge.child_model in signal_models:
                    child_objs = _fetch_instances_by_fk(
                        cur,
                        conn,
                        db_alias,
                        edge.child_model,
                        edge.child_schema,
                        edge.fk_col,
                        target_spec,
                        join_vals,
                        bs,
                    )
                    child_inst_map = {}
                    child_pks: list[Any] = []
                    c_pk_spec = edge.child_schema.pk_spec
                    c_pk_att = c_pk_spec.attname
                    for obj in child_objs:
                        c_pk = _normalize_instance_pk(c_pk_spec, getattr(obj, c_pk_att))
                        if c_pk not in child_inst_map:
                            child_inst_map[c_pk] = obj
                            child_pks.append(c_pk)
                else:
                    child_ref_specs = graph.referenced_specs_by_model.get(
                        edge.child_model, (edge.child_schema.pk_spec,)
                    )
                    child_pks, extra_col_maps = _fetch_referenced_cols_by_fk(
                        cur,
                        conn,
                        edge.child_schema,
                        child_ref_specs,
                        edge.fk_col,
                        target_spec,
                        join_vals,
                        bs,
                    )
                    for extra_col, col_map in extra_col_maps.items():
                        prefetched_target_vals[(edge.child_model, extra_col)].update(col_map)
                if child_pks:
                    if not edge.fk_nullable:
                        dependencies[model].add(edge.child_model)
                    elif not can_defer:
                        field_updates.append(
                            (edge.child_schema, edge.field, edge.fk_col, None, target_spec, join_vals)
                        )
                    elif not signal_models:
                        if edge.child_model is model or (
                            model in graph.cycle_models and edge.child_model in graph.cycle_models
                        ):
                            field_updates.append(
                                (
                                    edge.child_schema,
                                    edge.field,
                                    edge.fk_col,
                                    None,
                                    target_spec,
                                    join_vals,
                                )
                            )
                        else:
                            dependencies[model].add(edge.child_model)
                    try:
                        _collect(cur, edge.child_model, child_pks, child_inst_map)
                    except ProtectedError as err:
                        key = f"'{edge.field.model.__name__}.{edge.field.name}'"
                        protected_by_key[key].extend(err.protected_objects)
            elif edge.action == "protect":
                bs = _batch_size_for([edge.field], len(join_vals))
                prot_pks = _fetch_pks_by_fk(
                    cur,
                    conn,
                    edge.child_schema,
                    edge.fk_col,
                    target_spec,
                    join_vals,
                    bs,
                )
                if prot_pks:
                    objs = list(
                        edge.child_model._base_manager.using(db_alias).filter(pk__in=prot_pks)
                    )
                    key = f"'{edge.child_model.__name__}.{edge.field.name}'"
                    protected_by_key[key].extend(objs)
            elif edge.action == "restrict":
                bs = _batch_size_for([edge.field], len(join_vals))
                rest_pks = _fetch_pks_by_fk(
                    cur,
                    conn,
                    edge.child_schema,
                    edge.fk_col,
                    target_spec,
                    join_vals,
                    bs,
                )
                if rest_pks:
                    restricted_pks[edge.child_model][edge.field].update(rest_pks)
                    dependencies[model].add(edge.child_model)
            elif edge.action == "set_null":
                field_updates.append(
                    (edge.child_schema, edge.field, edge.fk_col, None, target_spec, join_vals)
                )
            elif edge.action == "set_value":
                resolved_val = _resolve_runtime_set_value(
                    edge.field, edge.child_model, edge.default_val
                )
                field_updates.append(
                    (
                        edge.child_schema,
                        edge.field,
                        edge.fk_col,
                        resolved_val,
                        target_spec,
                        join_vals,
                    )
                )
            elif edge.action in ("set_default", "set_callable"):
                bs = _batch_size_for([edge.field], len(join_vals))
                for start in range(0, len(join_vals), bs):
                    val_batch = join_vals[start : start + bs]
                    matching_pks = _fetch_pks_by_fk(
                        cur,
                        conn,
                        edge.child_schema,
                        edge.fk_col,
                        target_spec,
                        val_batch,
                        bs,
                    )
                    if not matching_pks:
                        continue
                    value = edge.set_callable() if edge.action == "set_callable" else edge.default_val
                    key = (edge.field, value)
                    update = collected_updates.get(key)
                    if update is None:
                        update = _CollectedFieldUpdate(edge.field, value, set())
                        collected_updates[key] = update
                        field_updates.append(update)
                    update.pks.update(matching_pks)

        if protected_by_key:
            raise ProtectedError(
                "Cannot delete some instances of model %r because they are "
                "referenced through protected foreign keys: %s."
                % (model.__name__, ", ".join(protected_by_key)),
                set(chain.from_iterable(protected_by_key.values())),
            )

        for child_model, clauses in model_fast_deletes.items():
            fast_deletes.append(
                (
                    "fk",
                    child_model,
                    graph.schemas_by_model[child_model],
                    tuple(clauses),
                )
            )

        if generic_edges:
            from django.contrib.contenttypes.models import ContentType

            for edge in generic_edges:
                assert edge.generic_ct_field is not None
                assert edge.generic_ct_col is not None
                assert edge.generic_oid_field is not None
                assert edge.generic_owner_model is not None
                ct_pk = (
                    ContentType.objects.db_manager(db_alias)
                    .get_for_model(
                        edge.generic_owner_model,
                        for_concrete_model=edge.generic_for_concrete_model,
                    )
                    .pk
                )
                ct_param = edge.generic_ct_field.get_db_prep_value(
                    ct_pk, connection=conn, prepared=False
                )
                if edge.child_model in effective_fast_leaves:
                    fast_deletes.append(
                        (
                            "generic",
                            edge.child_model,
                            edge.child_schema,
                            edge.generic_ct_col,
                            ct_param,
                            edge.fk_col,
                            edge.generic_oid_field,
                            new_pks,
                        )
                    )
                    continue
                bs = max(_batch_size_for([edge.generic_oid_field], len(new_pks)) - 1, 1)
                child_inst_map = None
                if edge.child_model in signal_models:
                    child_objs = _fetch_instances_by_generic(
                        cur,
                        conn,
                        db_alias,
                        edge.child_model,
                        edge.child_schema,
                        edge.generic_ct_col,
                        ct_param,
                        edge.fk_col,
                        edge.generic_oid_field,
                        new_pks,
                        bs,
                    )
                    child_inst_map = {}
                    child_pks = []
                    c_pk_spec = edge.child_schema.pk_spec
                    c_pk_att = c_pk_spec.attname
                    for obj in child_objs:
                        c_pk = _normalize_instance_pk(c_pk_spec, getattr(obj, c_pk_att))
                        if c_pk not in child_inst_map:
                            child_inst_map[c_pk] = obj
                            child_pks.append(c_pk)
                else:
                    child_ref_specs = graph.referenced_specs_by_model.get(
                        edge.child_model, (edge.child_schema.pk_spec,)
                    )
                    child_pks, extra_col_maps = _fetch_referenced_cols_by_generic(
                        cur,
                        conn,
                        edge.child_schema,
                        child_ref_specs,
                        edge.generic_ct_col,
                        ct_param,
                        edge.fk_col,
                        edge.generic_oid_field,
                        new_pks,
                        bs,
                    )
                    for extra_col, col_map in extra_col_maps.items():
                        prefetched_target_vals[(edge.child_model, extra_col)].update(col_map)
                if child_pks:
                    _collect(cur, edge.child_model, child_pks, child_inst_map)

    def _run_discovery(cur: Any) -> None:
        _collect(cur, root_schema.model, root_pks, root_instances_by_pk)
        if restricted_pks:
            unresolved_by_key: dict[str, list[Any]] = defaultdict(list)
            for child_model, fields_map in restricted_pks.items():
                cascaded_set = collected_pks.get(child_model, set())
                for field, pks_set in fields_map.items():
                    rem = pks_set - cascaded_set
                    if rem:
                        objs = list(
                            child_model._base_manager.using(db_alias).filter(pk__in=rem)
                        )
                        key = f"'{child_model.__name__}.{field.name}'"
                        unresolved_by_key[key].extend(objs)
            if unresolved_by_key:
                raise RestrictedError(
                    "Cannot delete some instances of model %r because "
                    "they are referenced through restricted foreign keys: %s."
                    % (root_schema.model.__name__, ", ".join(unresolved_by_key)),
                    set(chain.from_iterable(unresolved_by_key.values())),
                )

    # Match Django Collector: perform discovery and PROTECT/RESTRICT validation
    # before entering transaction.atomic(savepoint=False) so raising ProtectedError
    # or RestrictedError does not poison an enclosing transaction.atomic() block.
    if graph.edges_by_parent.get(root_schema.model):
        with LazyCursor(conn) as disc_cursor:
            _run_discovery(disc_cursor)
    else:
        _run_discovery(None)

    sorted_models = _topological_delete_order(list(collected_pks.keys()), dependencies)
    sorted_insts_by_model: dict[type[models.Model], list[models.Model]] = {}
    if signal_models:
        for m in sorted_models:
            if m in signal_models:
                inst_map = collected_instances.get(m, {})
                sorted_insts_by_model[m] = [inst_map[pk] for pk in sorted(inst_map.keys())]

    deleted_counter: dict[str, int] = {}

    with transaction.atomic(using=db_alias, savepoint=False):
        # 0. Send pre_delete signals in topological model order, ascending PK order.
        if signal_models:
            for model in sorted_models:
                if model in signal_models and pre_delete.has_listeners(model):
                    for obj in sorted_insts_by_model[model]:
                        pre_delete.send(
                            sender=model,
                            instance=obj,
                            using=db_alias,
                            origin=origin,
                        )

        if fast_deletes or field_updates:
            with LazyCursor(conn) as del_cursor:
                # 1. Execute leaf CASCADE fast-deletes (includes auto-created M2M through tables and GenericRelation leaves).
                max_query_params = conn.features.max_query_params
                for fd_entry in fast_deletes:
                    if fd_entry[0] == "generic":
                        (
                            _,
                            child_model,
                            child_schema,
                            ct_col,
                            ct_param,
                            oid_col,
                            oid_field,
                            parent_pks,
                        ) = fd_entry
                        table_q = qn(child_schema.table)
                        ct_q = qn(ct_col)
                        oid_q = qn(oid_col)
                        bs = max(_batch_size_for([oid_field], len(parent_pks)) - 1, 1)
                        for start in range(0, len(parent_pks), bs):
                            batch_pks = parent_pks[start : start + bs]
                            oid_params = [
                                oid_field.get_db_prep_value(pk, connection=conn, prepared=False)
                                for pk in batch_pks
                            ]
                            placeholders = ", ".join(["%s"] * len(oid_params))
                            sql_str = (
                                f"DELETE FROM {table_q} WHERE {ct_q} = %s "
                                f"AND {oid_q} IN ({placeholders})"
                            )
                            rc = _exec_write_rowcount(
                                conn, del_cursor, sql_str, [ct_param, *oid_params]
                            )
                            if rc:
                                label = child_model._meta.label
                                deleted_counter[label] = deleted_counter.get(label, 0) + rc
                        continue

                    _, child_model, child_schema, clauses = fd_entry
                    table_q = qn(child_schema.table)
                    total_params = sum(len(vals) for _, _, vals in clauses)
                    if len(clauses) > 1 and (max_query_params is None or total_params <= max_query_params):
                        cond_parts: list[str] = []
                        combined_params: list[Any] = []
                        for fk_col, target_spec, p_vals in clauses:
                            prepped = _prep_pk_params(target_spec, p_vals, conn)
                            placeholders = ", ".join(["%s"] * len(prepped))
                            cond_parts.append(f"{qn(fk_col)} IN ({placeholders})")
                            combined_params.extend(prepped)
                        sql_str = f"DELETE FROM {table_q} WHERE {' OR '.join(cond_parts)}"
                        rc = _exec_write_rowcount(conn, del_cursor, sql_str, combined_params)
                        if rc:
                            label = child_model._meta.label
                            deleted_counter[label] = deleted_counter.get(label, 0) + rc
                    else:
                        for fk_col, target_spec, p_vals in clauses:
                            bs = _batch_size_for([child_schema.pk_spec.field], len(p_vals))
                            for start in range(0, len(p_vals), bs):
                                batch = _prep_pk_params(
                                    target_spec, p_vals[start : start + bs], conn
                                )
                                placeholders = ", ".join(["%s"] * len(batch))
                                sql_str = f"DELETE FROM {table_q} WHERE {qn(fk_col)} IN ({placeholders})"
                                rc = _exec_write_rowcount(conn, del_cursor, sql_str, batch)
                                if rc:
                                    label = child_model._meta.label
                                    deleted_counter[label] = deleted_counter.get(label, 0) + rc

                # 2. Execute SET_NULL / SET_DEFAULT / cycle-breaking field updates.
                for update in field_updates:
                    if isinstance(update, _CollectedFieldUpdate):
                        update.execute(conn, del_cursor, db_alias)
                        continue
                    child_schema, edge_field, fk_col, set_val, parent_pk_spec, parent_pks = update
                    table_q = qn(child_schema.table)
                    fk_q = qn(fk_col)
                    raw_bs = _batch_size_for([child_schema.pk_spec.field], len(parent_pks))
                    bs = max(raw_bs - (0 if set_val is None else 1), 1)
                    prepped_set_val = (
                        None
                        if set_val is None
                        else edge_field.get_db_prep_save(set_val, connection=conn)
                    )
                    for start in range(0, len(parent_pks), bs):
                        batch = _prep_pk_params(parent_pk_spec, parent_pks[start : start + bs], conn)
                        placeholders = ", ".join(["%s"] * len(batch))
                        if prepped_set_val is None:
                            sql_str = f"UPDATE {table_q} SET {fk_q} = NULL WHERE {fk_q} IN ({placeholders})"
                            params = batch
                        else:
                            sql_str = f"UPDATE {table_q} SET {fk_q} = %s WHERE {fk_q} IN ({placeholders})"
                            params = [prepped_set_val, *batch]
                        _exec_write_rowcount(conn, del_cursor, sql_str, params)

        # 3. Delete collected models in dependency order (children before parents),
        # firing post_delete for each model immediately after deleting its rows
        # in descending PK order (matching Django Collector.delete()).
        for model in sorted_models:
            m_pks = sorted(collected_pks[model], reverse=True)
            if not m_pks:
                continue
            m_schema = graph.schemas_by_model[model]
            table_q = qn(m_schema.table)
            pk_q = qn(m_schema.pk_column)
            with LazyCursor(conn) as del_cursor:
                for start in range(0, len(m_pks), GET_ITERATOR_CHUNK_SIZE):
                    batch = _prep_pk_params(
                        m_schema.pk_spec, m_pks[start : start + GET_ITERATOR_CHUNK_SIZE], conn
                    )
                    placeholders = ", ".join(["%s"] * len(batch))
                    sql_str = f"DELETE FROM {table_q} WHERE {pk_q} IN ({placeholders})"
                    rc = _exec_write_rowcount(conn, del_cursor, sql_str, batch)
                    if rc:
                        label = model._meta.label
                        deleted_counter[label] = deleted_counter.get(label, 0) + rc

            if model in signal_models and post_delete.has_listeners(model):
                for obj in reversed(sorted_insts_by_model[model]):
                    post_delete.send(
                        sender=model,
                        instance=obj,
                        using=db_alias,
                        origin=origin,
                    )

    for model, inst_map in collected_instances.items():
        pk_attname = model._meta.pk.attname
        for inst in inst_map.values():
            setattr(inst, pk_attname, None)

    return sum(deleted_counter.values()), deleted_counter


def compile_joined_delete(
    plan: NativeQueryPlan, schema: ModelNativeSchema, conn: Any
) -> tuple[bool, str, tuple[Any, ...]]:
    pk_plan = plan.with_order_by([]).with_select_columns(
        [(None, spec.column) for spec in schema.pk_specs]
    )
    is_empty, pk_sql, params = pk_plan.compile_select(conn.vendor)
    if is_empty:
        return True, "", ()
    qn = conn.ops.quote_name
    columns = ", ".join(qn(spec.column) for spec in schema.pk_specs)
    if schema.is_composite_pk:
        columns = f"({columns})"
    return False, f"DELETE FROM {qn(schema.table)} WHERE {columns} IN ({pk_sql})", params


def try_native_cascade_delete(
    qs: Any,
    plan: NativeQueryPlan,
    schema: ModelNativeSchema,
) -> tuple[bool, tuple[int, dict[str, int]] | None, str | None]:
    graph, reason = build_cascade_graph(schema)
    if graph is None:
        return False, None, reason

    del_qs = qs._chain()
    del_qs._for_write = True
    db_alias = del_qs.db
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn)) is not None:
        return False, None, connection_reason

    signal_models = {m for m in graph.visited_models if _model_has_delete_signals(m)}
    root_needs_instances = schema.model in signal_models
    if qs._prefetch_related_lookups or (
        root_needs_instances
        and (
            qs._native_deferred[0]
            or getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE) is not DEFAULT_FETCH_MODE
        )
    ):
        return False, None, "cascade_queryset_loading"
    if qs._native_deferred[0]:
        del_qs.query.get_select_mask()

    if root_needs_instances:
        root_plan = plan.with_order_by([]).with_select_columns(list(schema.select_refs))
    else:
        root_plan = plan.with_order_by([]).with_select_columns([(None, schema.pk_column)])

    flags = root_plan.function_flags()
    if flags and validate_function_features(flags, conn):
        root_plan = root_plan.with_pg_legacy_uuid4()
    if root_plan.is_known_empty():
        qs._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return True, (0, {}), None

    root_instances_by_pk: dict[Any, models.Model] | None = None
    if root_needs_instances:
        wire_ok, wire_objs = try_execute_wire_plan_models(
            conn, schema, db_alias, root_plan
        )
        if wire_ok and wire_objs is not None:
            hydrated_roots = wire_objs
        else:
            is_empty, root_sql, root_params = root_plan.compile_select(conn.vendor)
            if is_empty:
                qs._result_cache = None
                record_native_execution(empty_short_circuit=True)
                return True, (0, {}), None
            wire_ok, wire_objs = try_execute_wire_model_select(
                conn, schema, db_alias, root_sql, root_params
            )
            if wire_ok and wire_objs is not None:
                hydrated_roots = wire_objs
            else:
                with conn.cursor() as cursor:
                    cursor.execute(root_sql, resolve_db_params(root_params, conn))
                    root_rows = cursor.fetchall()
                if not root_rows:
                    qs._result_cache = None
                    record_native_execution(empty_short_circuit=False)
                    return True, (0, {}), None
                hydrated_roots = _hydrate_model_rows(schema.model, schema, db_alias, conn, root_rows)
        if not hydrated_roots:
            qs._result_cache = None
            record_native_execution(empty_short_circuit=False)
            return True, (0, {}), None
        if del_qs._known_related_objects:
            from stochelo.upserts import _apply_known_related_objects

            _apply_known_related_objects(del_qs, hydrated_roots)
        root_instances_by_pk = {}
        root_pks: list[Any] = []
        pk_att = schema.pk_spec.attname
        for obj in hydrated_roots:
            pk_val = _normalize_instance_pk(schema.pk_spec, getattr(obj, pk_att))
            if pk_val not in root_instances_by_pk:
                root_instances_by_pk[pk_val] = obj
                root_pks.append(pk_val)
    else:
        wire_ok, wire_pks = try_execute_wire_plan_values_list(
            conn, schema, (("col", (None, schema.pk_spec.column)),), {}, root_plan, flat=True
        )
        if wire_ok and wire_pks is not None:
            if not wire_pks:
                qs._result_cache = None
                record_native_execution(empty_short_circuit=False)
                return True, (0, {}), None
            root_pks = list(dict.fromkeys(wire_pks))
        else:
            is_empty, root_sql, root_params = root_plan.compile_select(conn.vendor)
            if is_empty:
                qs._result_cache = None
                record_native_execution(empty_short_circuit=True)
                return True, (0, {}), None
            wire_ok, wire_pks = try_execute_wire_values_list(
                conn, schema, schema.pk_spec, root_sql, root_params, flat=True
            )
            if wire_ok and wire_pks is not None:
                if not wire_pks:
                    qs._result_cache = None
                    record_native_execution(empty_short_circuit=False)
                    return True, (0, {}), None
                root_pks = list(dict.fromkeys(wire_pks))
            else:
                with conn.cursor() as cursor:
                    cursor.execute(root_sql, resolve_db_params(root_params, conn))
                    root_rows = cursor.fetchall()
                if not root_rows:
                    qs._result_cache = None
                    record_native_execution(empty_short_circuit=False)
                    return True, (0, {}), None
                raw_pks = list(dict.fromkeys(r[0] for r in root_rows))
                root_pks = list(dict.fromkeys(_convert_pk_values(schema, raw_pks, conn)))

    total, deleted_counter = _execute_cascade_delete_core(
        graph=graph,
        root_schema=schema,
        db_alias=db_alias,
        conn=conn,
        origin=qs,
        root_pks=root_pks,
        root_instances_by_pk=root_instances_by_pk,
        signal_models=signal_models,
    )

    qs._result_cache = None
    record_native_execution(empty_short_circuit=False)
    return True, (total, deleted_counter), None


def compile_instance_delete(
    instance: models.Model,
    schema: ModelNativeSchema,
    conn: Any,
) -> tuple[str, tuple[Any, ...]]:
    qn = conn.ops.quote_name
    if schema.is_composite_pk:
        params = tuple(
            _prep_pk_param(spec, getattr(instance, spec.attname), conn)
            for spec in schema.pk_specs
        )
        predicate = " AND ".join(f"{qn(spec.column)} = %s" for spec in schema.pk_specs)
    else:
        raw_pk = getattr(instance, schema.pk_spec.attname)
        params = (_prep_pk_param(schema.pk_spec, raw_pk, conn),)
        predicate = f"{qn(schema.pk_column)} IN (%s)"
    return f"DELETE FROM {qn(schema.table)} WHERE {predicate}", params


def try_native_model_delete(
    instance: models.Model,
    using: str | None = None,
    keep_parents: bool = False,
) -> tuple[bool, tuple[int, dict[str, int]] | None, str | None]:
    model = instance.__class__
    schema = get_native_schema(model)
    if schema is None or schema.is_mti or model._meta.proxy:
        return False, None, "model_inheritance_or_proxy"
    if not all(_is_supported_delete_key(s) for s in schema.pk_specs):
        return False, None, "has_cascade_or_private_relations"

    db_alias = using or router.db_for_write(model, instance=instance)
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn)) is not None:
        return False, None, connection_reason

    ok_del, del_reason = can_native_delete(schema)
    if ok_del:
        with transaction.mark_for_rollback_on_error(using=db_alias):
            sql_str, pk_params = compile_instance_delete(instance, schema, conn)
            validate_pg_write_bindings(conn, schema.pk_specs, pk_params, mark_rollback=False)
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, pk_params)
            if wire_ok and wire_res is not None:
                deleted = wire_res[0]
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, list(pk_params))
                    deleted = cursor.rowcount
        setattr(instance, model._meta.pk.attname, None)
        record_native_execution(empty_short_circuit=False)
        count = int(deleted) if deleted and deleted > 0 else 0
        return True, (count, {model._meta.label: count}), None

    if schema.is_composite_pk:
        return False, None, del_reason

    raw_pk = getattr(instance, schema.pk_spec.attname)

    graph, reason = build_cascade_graph(schema)
    if graph is None:
        return False, None, reason or del_reason

    norm_pk = _normalize_instance_pk(schema.pk_spec, raw_pk)
    signal_models = {m for m in graph.visited_models if _model_has_delete_signals(m)}
    total, deleted_counter = _execute_cascade_delete_core(
        graph=graph,
        root_schema=schema,
        db_alias=db_alias,
        conn=conn,
        origin=instance,
        root_pks=[norm_pk],
        root_instances_by_pk={norm_pk: instance},
        signal_models=signal_models,
    )
    record_native_execution(empty_short_circuit=False)
    return True, (total, deleted_counter), None
