from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from django.db import models
from django.db.models import lookups as django_lookups
from django.db.models.signals import post_init, pre_init

from manouche._native import NativeSchema

STANDARD_LOOKUP_CLASSES: dict[str, type] = {
    "exact": django_lookups.Exact,
    "iexact": django_lookups.IExact,
    "gt": django_lookups.GreaterThan,
    "gte": django_lookups.GreaterThanOrEqual,
    "lt": django_lookups.LessThan,
    "lte": django_lookups.LessThanOrEqual,
    "in": django_lookups.In,
    "isnull": django_lookups.IsNull,
    "range": django_lookups.Range,
    "contains": django_lookups.Contains,
    "icontains": django_lookups.IContains,
    "startswith": django_lookups.StartsWith,
    "istartswith": django_lookups.IStartsWith,
    "endswith": django_lookups.EndsWith,
    "iendswith": django_lookups.IEndsWith,
}

FAST_INT_FIELD_TYPES = (
    models.AutoField,
    models.BigAutoField,
    models.SmallAutoField,
    models.IntegerField,
    models.BigIntegerField,
    models.SmallIntegerField,
    models.PositiveIntegerField,
    models.PositiveSmallIntegerField,
    models.PositiveBigIntegerField,
)

FAST_STR_FIELD_TYPES = (
    models.CharField,
    models.TextField,
    models.SlugField,
    models.EmailField,
    models.URLField,
)


@dataclass(frozen=True)
class FieldSpec:
    name: str
    attname: str
    column: str
    nullable: bool
    field: models.Field
    is_foreign_key: bool
    is_boolean: bool
    is_fast_int: bool
    is_fast_str: bool
    is_fast_float: bool


@dataclass
class ModelNativeSchema:
    model: type[models.Model]
    table: str
    pk_column: str
    concrete_fields: tuple[FieldSpec, ...]
    attnames: tuple[str, ...]
    columns: tuple[str, ...]
    bool_mask: tuple[bool, ...]
    fields_by_lookup_name: dict[str, FieldSpec]
    fields_by_column: dict[str, FieldSpec]
    default_ordering: tuple[tuple[str, bool], ...]
    has_unsupported_default_ordering: bool
    standard_model_methods: bool
    native_schema: NativeSchema


_SCHEMA_CACHE: WeakKeyDictionary[type[models.Model], ModelNativeSchema | None] = (
    WeakKeyDictionary()
)


def _is_standard_field_class(field: models.Field) -> bool:
    return type(field).__module__.startswith("django.db.models.fields")


def _build_field_spec(field: models.Field) -> FieldSpec:
    is_fk = isinstance(field, models.ForeignKey)
    target = field.target_field if is_fk else field
    is_bool = isinstance(target, models.BooleanField)
    is_fast_int = (
        not is_bool
        and isinstance(target, FAST_INT_FIELD_TYPES)
        and _is_standard_field_class(target)
    )
    is_fast_str = isinstance(target, FAST_STR_FIELD_TYPES) and _is_standard_field_class(target)
    is_fast_float = isinstance(target, models.FloatField) and _is_standard_field_class(target)
    return FieldSpec(
        name=field.name,
        attname=field.attname,
        column=field.column,
        nullable=bool(field.null),
        field=field,
        is_foreign_key=is_fk,
        is_boolean=is_bool,
        is_fast_int=is_fast_int,
        is_fast_str=is_fast_str,
        is_fast_float=is_fast_float,
    )


def _has_standard_model_methods(model: type[models.Model]) -> bool:
    if model.__init__ is not models.Model.__init__:
        return False
    from_db_func = getattr(model.from_db, "__func__", None)
    base_from_db_func = getattr(models.Model.from_db, "__func__", None)
    return from_db_func is base_from_db_func


def _build_model_schema(model: type[models.Model]) -> ModelNativeSchema | None:
    meta = model._meta
    if meta.abstract or meta.proxy or meta.parents:
        return None
    pk = meta.pk
    if pk is None or getattr(meta, "is_composite_pk", False) or getattr(pk, "column", None) is None:
        return None

    specs: list[FieldSpec] = []
    by_lookup: dict[str, FieldSpec] = {}
    by_column: dict[str, FieldSpec] = {}

    for field in meta.concrete_fields:
        if getattr(field, "column", None) is None:
            return None
        spec = _build_field_spec(field)
        specs.append(spec)
        by_lookup[field.name] = spec
        by_lookup[field.attname] = spec
        by_column[field.column] = spec

    pk_spec = by_lookup.get(pk.name)
    if pk_spec is None:
        return None
    by_lookup["pk"] = pk_spec

    default_ordering: list[tuple[str, bool]] = []
    has_unsupported_default_ordering = False
    for item in meta.ordering or ():
        if not isinstance(item, str) or item == "?" or "__" in item:
            has_unsupported_default_ordering = True
            default_ordering = []
            break
        descending = item.startswith("-")
        raw_name = item[1:] if descending else item
        if raw_name.startswith("+"):
            raw_name = raw_name[1:]
        order_spec = by_lookup.get(raw_name)
        if order_spec is None or (order_spec.is_foreign_key and raw_name == order_spec.name):
            has_unsupported_default_ordering = True
            default_ordering = []
            break
        default_ordering.append((order_spec.column, descending))

    native_schema = NativeSchema(
        meta.db_table,
        [(spec.column, spec.nullable) for spec in specs],
        default_ordering,
        pk_spec.column,
    )
    return ModelNativeSchema(
        model=model,
        table=meta.db_table,
        pk_column=pk_spec.column,
        concrete_fields=tuple(specs),
        attnames=tuple(spec.attname for spec in specs),
        columns=tuple(spec.column for spec in specs),
        bool_mask=tuple(spec.is_boolean for spec in specs),
        fields_by_lookup_name=by_lookup,
        fields_by_column=by_column,
        default_ordering=tuple(default_ordering),
        has_unsupported_default_ordering=has_unsupported_default_ordering,
        standard_model_methods=_has_standard_model_methods(model),
        native_schema=native_schema,
    )


def get_native_schema(model: type[models.Model] | None) -> ModelNativeSchema | None:
    if model is None or not isinstance(model, type) or not issubclass(model, models.Model):
        return None
    if model in _SCHEMA_CACHE:
        return _SCHEMA_CACHE[model]
    schema = _build_model_schema(model)
    _SCHEMA_CACHE[model] = schema
    return schema


def can_hydrate_model_natively(schema: ModelNativeSchema) -> bool:
    if not schema.standard_model_methods:
        return False
    if pre_init.has_listeners(schema.model) or post_init.has_listeners(schema.model):
        return False
    return True


def resolve_column_converters(
    schema: ModelNativeSchema,
    columns: tuple[str, ...],
    connection: Any,
) -> tuple[tuple[bool, ...], list[tuple[int, Any, list[Any]]]]:
    is_sqlite = connection.vendor == "sqlite"
    bool_mask: list[bool] = []
    converters: list[tuple[int, Any, list[Any]]] = []

    for idx, column in enumerate(columns):
        spec = schema.fields_by_column[column]
        if is_sqlite and spec.is_boolean and _is_standard_field_class(spec.field):
            bool_mask.append(True)
            continue

        bool_mask.append(False)
        col_expr = spec.field.get_col(schema.table)
        field_convs = spec.field.get_db_converters(connection)
        ops_convs = connection.ops.get_db_converters(col_expr)
        combined = field_convs + ops_convs
        if combined:
            converters.append((idx, col_expr, combined))

    return tuple(bool_mask), converters
