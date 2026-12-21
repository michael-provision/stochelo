from collections import defaultdict, deque
from dataclasses import dataclass
import datetime
from decimal import Decimal
from itertools import chain
from typing import Any
import uuid
from weakref import WeakKeyDictionary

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
from django.db.models.expressions import BaseExpression, Combinable
from django.db.models.signals import post_delete, pre_delete
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE
from django.utils import timezone

from stochelo._native import NativeQueryPlan, hydrate_models
from stochelo.bridge import apply_row_converters, resolve_db_params
from stochelo.schema import (
    FieldSpec,
    ModelNativeSchema,
    can_hydrate_model_natively,
    can_native_delete,
    get_native_schema,
    resolve_colref_converters,
    resolve_field_converter,
)
from stochelo.telemetry import record_native_execution
from stochelo.wire import try_execute_wire_write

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
    action: str  # "cascade" | "set_null" | "set_default" | "protect" | "restrict"
    default_val: Any = None


@dataclass(frozen=True)
class CascadeGraphPlan:
    root_model: type[models.Model]
    edges_by_parent: dict[type[models.Model], tuple[CascadeEdge, ...]]
    schemas_by_model: dict[type[models.Model], ModelNativeSchema]
    visited_models: tuple[type[models.Model], ...]
    fast_deletable_leaves: frozenset[type[models.Model]]
    cycle_models: frozenset[type[models.Model]]


_CASCADE_GRAPH_CACHE: WeakKeyDictionary[
    type[models.Model],
    tuple[tuple[tuple[type[models.Model], int], ...], CascadeGraphPlan | None, str | None],
] = WeakKeyDictionary()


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


def _pk_is_supported_scalar(schema: ModelNativeSchema) -> bool:
    pk = schema.pk_spec
    return (
        pk.is_fast_int
        or pk.is_fast_str
        or pk.is_uuid
        or pk.is_decimal
        or pk.is_date
        or pk.is_datetime
        or pk.is_time
    )


def _convert_pk_values(schema: ModelNativeSchema, raw_pks: list[Any], conn: Any) -> list[Any]:
    if not raw_pks or _pk_is_fast_primitive(schema.pk_spec):
        return raw_pks
    _, conv_entry = resolve_field_converter(schema, schema.pk_column, conn)
    if conv_entry is None:
        return raw_pks
    col_expr, combined = conv_entry
    out: list[Any] = []
    for v in raw_pks:
        cur = v
        for conv in combined:
            cur = conv(cur, col_expr, conn)
        out.append(cur)
    return out


def _prep_pk_param(pk_spec: FieldSpec, pk: Any, conn: Any) -> Any:
    if _pk_is_fast_primitive(pk_spec):
        return pk
    return pk_spec.field.get_db_prep_value(pk, connection=conn, prepared=False)


def _prep_pk_params(pk_spec: FieldSpec, pks: list[Any], conn: Any) -> list[Any]:
    if _pk_is_fast_primitive(pk_spec):
        return pks
    field = pk_spec.field
    return [field.get_db_prep_value(pk, connection=conn, prepared=False) for pk in pks]


def _normalize_instance_pk(pk_spec: FieldSpec, pk: Any) -> Any:
    if _pk_is_fast_primitive(pk_spec):
        return pk
    if pk_spec.is_uuid and isinstance(pk, uuid.UUID):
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
            tuple((bool(v) if (b and v is not None) else v) for v, b in zip(row, bool_mask_t))
            for row in rows
        ]
    return [model.from_db(db_alias, schema.attnames, row) for row in rows]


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

    while queue:
        model = queue.popleft()
        opts = model._meta
        if any(hasattr(f, "bulk_related_objects") for f in opts.private_fields):
            return None, "has_cascade_or_private_relations"
        if not _has_standard_base_manager(model):
            return None, "has_cascade_or_private_relations"

        model_edges: list[CascadeEdge] = []
        for rel in get_candidate_relations_to_delete(opts):
            field = rel.field
            on_delete = field.remote_field.on_delete
            if on_delete is DO_NOTHING:
                continue
            if on_delete not in _SUPPORTED_ON_DELETE:
                return None, "has_cascade_or_private_relations"
            if getattr(field, "column", None) is None:
                return None, "has_cascade_or_private_relations"
            foreign_rel_fields = getattr(field, "foreign_related_fields", None)
            if not foreign_rel_fields or len(foreign_rel_fields) != 1 or foreign_rel_fields[0] != opts.pk:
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
                    action=action,
                    default_val=def_val,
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

    return (
        CascadeGraphPlan(
            root_model=root_model,
            edges_by_parent=edges_by_parent,
            schemas_by_model=schemas_by_model,
            visited_models=tuple(visited),
            fast_deletable_leaves=frozenset(fast_leaves),
            cycle_models=cycle_models,
        ),
        None,
    )


def build_cascade_graph(
    root_schema: ModelNativeSchema,
) -> tuple[CascadeGraphPlan | None, str | None]:
    root_model = root_schema.model
    cached = _CASCADE_GRAPH_CACHE.get(root_model)
    graph: CascadeGraphPlan | None = None
    reason: str | None = None
    if cached is not None:
        stamp, c_graph, c_reason = cached
        if all(id(m._meta.related_objects) == rel_id for m, rel_id in stamp):
            graph, reason = c_graph, c_reason
        else:
            cached = None
    if cached is None:
        graph, reason = _build_static_cascade_graph(root_schema)
        if graph is not None:
            stamp = tuple((m, id(m._meta.related_objects)) for m in graph.visited_models)
        else:
            stamp = ((root_model, id(root_model._meta.related_objects)),)
        _CASCADE_GRAPH_CACHE[root_model] = (stamp, graph, reason)

    if graph is None:
        return None, reason

    return graph, None


def _fetch_pks_by_fk(
    cursor: Any,
    conn: Any,
    child_schema: ModelNativeSchema,
    fk_col: str,
    parent_pk_spec: FieldSpec,
    parent_pks: list[Any],
    batch_size: int,
) -> list[Any]:
    qn = conn.ops.quote_name
    table_q = qn(child_schema.table)
    pk_q = qn(child_schema.pk_column)
    fk_q = qn(fk_col)
    raw_found: list[Any] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        params = _prep_pk_params(parent_pk_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {pk_q} FROM {table_q} WHERE {fk_q} IN ({placeholders})"
        cursor.execute(sql_str, params)
        for row in cursor.fetchall():
            raw_found.append(row[0])
    return _convert_pk_values(child_schema, raw_found, conn)


def _fetch_instances_by_fk(
    cursor: Any,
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
    cols_q = ", ".join(qn(c) for c in child_schema.columns)
    fk_q = qn(fk_col)
    raw_rows: list[tuple[Any, ...]] = []
    for start in range(0, len(parent_pks), batch_size):
        batch = parent_pks[start : start + batch_size]
        params = _prep_pk_params(parent_pk_spec, batch, conn)
        placeholders = ", ".join(["%s"] * len(params))
        sql_str = f"SELECT {cols_q} FROM {table_q} WHERE {fk_q} IN ({placeholders})"
        cursor.execute(sql_str, params)
        raw_rows.extend(cursor.fetchall())
    return _hydrate_model_rows(child_model, child_schema, db_alias, conn, raw_rows)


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
    dependencies: dict[type[models.Model], set[type[models.Model]]] = defaultdict(set)
    # Fast-deletes: (child_model, child_schema, tuple_of_fk_cols, parent_pk_spec, parent_pks_list)
    fast_deletes: list[
        tuple[type[models.Model], ModelNativeSchema, tuple[str, ...], FieldSpec, list[Any]]
    ] = []
    # Field updates: (child_schema, field, fk_col, new_value, parent_pk_spec, parent_pks_list)
    field_updates: list[
        tuple[ModelNativeSchema, models.Field, str, Any, FieldSpec, list[Any]]
    ] = []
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

        parent_pk_spec = graph.schemas_by_model[model].pk_spec
        model_fast_deletes: dict[type[models.Model], list[str]] = defaultdict(list)
        protected_by_key: dict[str, list[Any]] = defaultdict(list)

        for edge in edges:
            if edge.action == "cascade":
                if edge.child_model in effective_fast_leaves:
                    model_fast_deletes[edge.child_model].append(edge.fk_col)
                    continue
                bs = _batch_size_for([edge.field], len(new_pks))
                child_inst_map: dict[Any, models.Model] | None = None
                if edge.child_model in signal_models:
                    child_objs = _fetch_instances_by_fk(
                        cur,
                        conn,
                        db_alias,
                        edge.child_model,
                        edge.child_schema,
                        edge.fk_col,
                        parent_pk_spec,
                        new_pks,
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
                    child_pks = _fetch_pks_by_fk(
                        cur,
                        conn,
                        edge.child_schema,
                        edge.fk_col,
                        parent_pk_spec,
                        new_pks,
                        bs,
                    )
                if child_pks:
                    if not edge.fk_nullable:
                        dependencies[model].add(edge.child_model)
                    elif not can_defer:
                        field_updates.append(
                            (edge.child_schema, edge.field, edge.fk_col, None, parent_pk_spec, new_pks)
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
                                    parent_pk_spec,
                                    new_pks,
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
                bs = _batch_size_for([edge.field], len(new_pks))
                prot_pks = _fetch_pks_by_fk(
                    cur,
                    conn,
                    edge.child_schema,
                    edge.fk_col,
                    parent_pk_spec,
                    new_pks,
                    bs,
                )
                if prot_pks:
                    objs = list(
                        edge.child_model._base_manager.using(db_alias).filter(pk__in=prot_pks)
                    )
                    key = f"'{edge.child_model.__name__}.{edge.field.name}'"
                    protected_by_key[key].extend(objs)
            elif edge.action == "restrict":
                bs = _batch_size_for([edge.field], len(new_pks))
                rest_pks = _fetch_pks_by_fk(
                    cur,
                    conn,
                    edge.child_schema,
                    edge.fk_col,
                    parent_pk_spec,
                    new_pks,
                    bs,
                )
                if rest_pks:
                    restricted_pks[edge.child_model][edge.field].update(rest_pks)
                    dependencies[model].add(edge.child_model)
            elif edge.action == "set_null":
                field_updates.append(
                    (edge.child_schema, edge.field, edge.fk_col, None, parent_pk_spec, new_pks)
                )
            elif edge.action == "set_default":
                field_updates.append(
                    (
                        edge.child_schema,
                        edge.field,
                        edge.fk_col,
                        edge.default_val,
                        parent_pk_spec,
                        new_pks,
                    )
                )

        if protected_by_key:
            raise ProtectedError(
                "Cannot delete some instances of model %r because they are "
                "referenced through protected foreign keys: %s."
                % (model.__name__, ", ".join(protected_by_key)),
                set(chain.from_iterable(protected_by_key.values())),
            )

        for child_model, fk_cols in model_fast_deletes.items():
            fast_deletes.append(
                (
                    child_model,
                    graph.schemas_by_model[child_model],
                    tuple(fk_cols),
                    parent_pk_spec,
                    new_pks,
                )
            )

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
        with conn.cursor() as disc_cursor:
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
            with conn.cursor() as del_cursor:
                # 1. Execute leaf CASCADE fast-deletes (includes auto-created M2M through tables).
                for child_model, child_schema, fk_cols, parent_pk_spec, parent_pks in fast_deletes:
                    table_q = qn(child_schema.table)
                    fk_fields_dummy = [child_schema.pk_spec.field] * len(fk_cols)
                    bs = _batch_size_for(fk_fields_dummy, len(parent_pks))
                    for start in range(0, len(parent_pks), bs):
                        batch = _prep_pk_params(parent_pk_spec, parent_pks[start : start + bs], conn)
                        placeholders = ", ".join(["%s"] * len(batch))
                        if len(fk_cols) == 1:
                            sql_str = f"DELETE FROM {table_q} WHERE {qn(fk_cols[0])} IN ({placeholders})"
                            params = batch
                        else:
                            conds = " OR ".join(f"{qn(c)} IN ({placeholders})" for c in fk_cols)
                            sql_str = f"DELETE FROM {table_q} WHERE {conds}"
                            params = batch * len(fk_cols)
                        del_cursor.execute(sql_str, params)
                        rc = int(del_cursor.rowcount) if del_cursor.rowcount and del_cursor.rowcount > 0 else 0
                        if rc:
                            label = child_model._meta.label
                            deleted_counter[label] = deleted_counter.get(label, 0) + rc

                # 2. Execute SET_NULL / SET_DEFAULT / cycle-breaking field updates.
                for child_schema, edge_field, fk_col, set_val, parent_pk_spec, parent_pks in field_updates:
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
                        del_cursor.execute(sql_str, params)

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
            with conn.cursor() as del_cursor:
                for start in range(0, len(m_pks), GET_ITERATOR_CHUNK_SIZE):
                    batch = _prep_pk_params(
                        m_schema.pk_spec, m_pks[start : start + GET_ITERATOR_CHUNK_SIZE], conn
                    )
                    placeholders = ", ".join(["%s"] * len(batch))
                    sql_str = f"DELETE FROM {table_q} WHERE {pk_q} IN ({placeholders})"
                    del_cursor.execute(sql_str, batch)
                    rc = int(del_cursor.rowcount) if del_cursor.rowcount and del_cursor.rowcount > 0 else 0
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
    if conn.vendor not in SUPPORTED_VENDORS:
        return False, None, "unsupported_vendor"

    signal_models = {m for m in graph.visited_models if _model_has_delete_signals(m)}
    root_needs_instances = schema.model in signal_models

    if root_needs_instances:
        root_plan = plan.with_order_by([]).with_select_columns(list(schema.select_refs))
    else:
        root_plan = plan.with_order_by([]).with_select_columns([(None, schema.pk_column)])

    is_empty, root_sql, root_params = root_plan.compile_select(conn.vendor)
    if is_empty:
        qs._result_cache = None
        record_native_execution(empty_short_circuit=True)
        return True, (0, {}), None

    with conn.cursor() as cursor:
        cursor.execute(root_sql, resolve_db_params(root_params, conn))
        root_rows = cursor.fetchall()

    if not root_rows:
        qs._result_cache = None
        record_native_execution(empty_short_circuit=False)
        return True, (0, {}), None

    root_instances_by_pk: dict[Any, models.Model] | None = None
    if root_needs_instances:
        hydrated_roots = _hydrate_model_rows(schema.model, schema, db_alias, conn, root_rows)
        root_instances_by_pk = {}
        root_pks: list[Any] = []
        pk_att = schema.pk_spec.attname
        for obj in hydrated_roots:
            pk_val = _normalize_instance_pk(schema.pk_spec, getattr(obj, pk_att))
            if pk_val not in root_instances_by_pk:
                root_instances_by_pk[pk_val] = obj
                root_pks.append(pk_val)
    else:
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


def try_native_model_delete(
    instance: models.Model,
    using: str | None = None,
    keep_parents: bool = False,
) -> tuple[bool, tuple[int, dict[str, int]] | None, str | None]:
    model = instance.__class__
    schema = get_native_schema(model)
    if schema is None or schema.is_mti or model._meta.proxy:
        return False, None, "model_inheritance_or_proxy"
    if not _pk_is_supported_scalar(schema):
        return False, None, "has_cascade_or_private_relations"

    db_alias = using or router.db_for_write(model, instance=instance)
    conn = connections[db_alias]
    if conn.vendor not in SUPPORTED_VENDORS:
        return False, None, "unsupported_vendor"

    raw_pk = getattr(instance, schema.pk_spec.attname)
    ok_del, del_reason = can_native_delete(schema)
    if ok_del:
        qn = conn.ops.quote_name
        pk_param = _prep_pk_param(schema.pk_spec, raw_pk, conn)
        sql_str = f"DELETE FROM {qn(schema.table)} WHERE {qn(schema.pk_column)} IN (%s)"
        with transaction.mark_for_rollback_on_error(using=db_alias):
            wire_ok, wire_res = try_execute_wire_write(conn, sql_str, (pk_param,))
            if wire_ok and wire_res is not None:
                deleted = wire_res[0]
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, [pk_param])
                    deleted = cursor.rowcount
        setattr(instance, model._meta.pk.attname, None)
        record_native_execution(empty_short_circuit=False)
        count = int(deleted) if deleted and deleted > 0 else 0
        return True, (count, {model._meta.label: count}), None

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
