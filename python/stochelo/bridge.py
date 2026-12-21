from dataclasses import dataclass
import math
from typing import Any

from django.db import models
from django.db.models import Q
from django.db.models.expressions import BaseExpression, Combinable
from django.db.models.query import QuerySet

from stochelo._native import NativeFilter
from stochelo.schema import (
    STANDARD_LOOKUP_CLASSES,
    FieldSpec,
    ModelNativeSchema,
)

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1

TEXT_LOOKUPS = frozenset(
    {
        "iexact",
        "contains",
        "icontains",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
    }
)


@dataclass(frozen=True)
class DeferredDbPrep:
    field: models.Field
    value: Any
    lookup_name: str


def _lookup_class_is_standard(field: models.Field, lookup_name: str) -> bool:
    expected = STANDARD_LOOKUP_CLASSES.get(lookup_name)
    if expected is None:
        return False
    actual = field.get_lookup(lookup_name)
    if actual is None:
        return False
    if actual is expected:
        return True
    if issubclass(actual, expected) and actual.__module__ in (
        "django.db.models.lookups",
        "django.db.models.fields.related_lookups",
    ):
        return True
    return False


def _prep_scalar_value(
    spec: FieldSpec,
    value: Any,
    lookup_name: str,
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None

    if spec.is_foreign_key:
        fk = spec.field
        if isinstance(value, models.Model):
            if not isinstance(value, fk.related_model):
                return False, None
            pk_val = getattr(value, fk.target_field.attname)
            if pk_val is None:
                return False, None
            value = pk_val

    if spec.is_fast_int:
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, value
        return False, None

    if spec.is_fast_str:
        if type(value) is str:
            return True, value
        return False, None

    if spec.is_boolean:
        if type(value) is bool:
            return True, value
        return False, None

    if spec.is_fast_float:
        if type(value) in (float, int) and math.isfinite(float(value)):
            return True, float(value)
        return False, None

    return False, None


def _build_atom_filter(
    schema: ModelNativeSchema,
    key: str,
    value: Any,
) -> tuple[NativeFilter | None, str | None]:
    if not isinstance(key, str) or not key:
        return None, "has_unsupported_lookup"

    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return None, "has_annotations_or_expressions"

    if "__" in key:
        parts = key.split("__")
        if len(parts) != 2:
            return None, "has_joins_or_relations"
        field_name, lookup_name = parts
    else:
        field_name, lookup_name = key, "exact"

    spec = schema.fields_by_lookup_name.get(field_name)
    if spec is None:
        return None, "has_joins_or_relations"

    if "__" in key and spec.is_foreign_key and field_name == spec.name:
        related_meta = spec.field.related_model._meta
        try:
            related_meta.get_field(lookup_name)
            return None, "has_joins_or_relations"
        except Exception:
            pass
        if lookup_name == "pk":
            return None, "has_joins_or_relations"

    if lookup_name not in STANDARD_LOOKUP_CLASSES:
        if spec.is_foreign_key:
            return None, "has_joins_or_relations"
        return None, "has_unsupported_lookup"

    if not _lookup_class_is_standard(spec.field, lookup_name):
        return None, "has_unsupported_lookup"

    if lookup_name == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "isnull", value), None

    if lookup_name == "exact":
        if value is None:
            return NativeFilter.atom(spec.column, "exact", None), None
        ok, prepped = _prep_scalar_value(spec, value, "exact")
        if not ok:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "exact", prepped), None

    if lookup_name in ("gt", "gte", "lt", "lte"):
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = _prep_scalar_value(spec, value, lookup_name)
        if not ok:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, lookup_name, prepped), None

    if lookup_name in TEXT_LOOKUPS:
        if type(value) is not str:
            return None, "has_unsupported_lookup"
        if not spec.is_fast_str:
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, lookup_name, value), None

    if lookup_name == "in":
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        prepped_items: list[Any] = []
        for item in value:
            if item is None:
                prepped_items.append(None)
                continue
            ok, prepped = _prep_scalar_value(spec, item, "in")
            if not ok:
                return None, "has_unsupported_lookup"
            prepped_items.append(prepped)
        return NativeFilter.atom(spec.column, "in", prepped_items), None

    if lookup_name == "range":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if lo_raw is None or hi_raw is None:
            return None, "has_unsupported_lookup"
        ok_lo, lo = _prep_scalar_value(spec, lo_raw, "range")
        ok_hi, hi = _prep_scalar_value(spec, hi_raw, "range")
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.atom(spec.column, "range", (lo, hi)), None

    return None, "has_unsupported_lookup"


def _build_q_filter(
    schema: ModelNativeSchema,
    q_obj: Q,
) -> tuple[NativeFilter | None, str | None, bool]:
    if type(q_obj) is not Q:
        return None, "has_annotations_or_expressions", False
    if q_obj.connector not in (Q.AND, Q.OR):
        return None, "has_unsupported_lookup", False

    child_filters: list[NativeFilter] = []
    for child in q_obj.children:
        if isinstance(child, Q):
            sub_filter, reason, is_empty = _build_q_filter(schema, child)
            if reason is not None:
                return None, reason, False
            if not is_empty and sub_filter is not None:
                child_filters.append(sub_filter)
        elif isinstance(child, tuple) and len(child) == 2:
            key, val = child
            atom_filter, reason = _build_atom_filter(schema, key, val)
            if reason is not None:
                return None, reason, False
            if atom_filter is not None:
                child_filters.append(atom_filter)
        else:
            return None, "has_annotations_or_expressions", False

    if not child_filters:
        return None, None, True

    combined = child_filters[0]
    for nxt in child_filters[1:]:
        if q_obj.connector == Q.AND:
            combined = NativeFilter.combine_and(combined, nxt)
        else:
            combined = NativeFilter.combine_or(combined, nxt)

    if q_obj.negated:
        combined = NativeFilter.negate(combined)

    return combined, None, False


def build_native_filter(
    schema: ModelNativeSchema,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[NativeFilter | None, str | None, bool]:
    parts: list[NativeFilter] = []

    for arg in args:
        if isinstance(arg, Q):
            sub_filter, reason, is_empty = _build_q_filter(schema, arg)
            if reason is not None:
                return None, reason, False
            if not is_empty and sub_filter is not None:
                parts.append(sub_filter)
        else:
            return None, "has_annotations_or_expressions", False

    for key, val in kwargs.items():
        atom_filter, reason = _build_atom_filter(schema, key, val)
        if reason is not None:
            return None, reason, False
        if atom_filter is not None:
            parts.append(atom_filter)

    if not parts:
        return None, None, True

    combined = parts[0]
    for nxt in parts[1:]:
        combined = NativeFilter.combine_and(combined, nxt)

    return combined, None, False


def build_native_order_by(
    schema: ModelNativeSchema,
    field_names: tuple[Any, ...],
) -> tuple[list[tuple[str, bool]] | None, str | None]:
    terms: list[tuple[str, bool]] = []
    for item in field_names:
        if not isinstance(item, str) or item == "?" or "__" in item:
            return None, "has_annotations_or_expressions"
        descending = item.startswith("-")
        raw = item[1:] if descending else item
        if raw.startswith("+"):
            raw = raw[1:]
        spec = schema.fields_by_lookup_name.get(raw)
        if spec is None or (spec.is_foreign_key and raw == spec.name):
            return None, "has_joins_or_relations"
        terms.append((spec.column, descending))
    return terms, None


def build_native_select_fields(
    schema: ModelNativeSchema,
    fields: tuple[Any, ...],
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None, str | None]:
    if not fields:
        attnames = schema.attnames
        columns = schema.columns
        return attnames, columns, None

    out_keys: list[str] = []
    out_cols: list[str] = []
    for item in fields:
        if not isinstance(item, str) or "__" in item:
            return None, None, "has_joins_or_relations"
        spec = schema.fields_by_lookup_name.get(item)
        if spec is None:
            return None, None, "has_joins_or_relations"
        out_keys.append(item)
        out_cols.append(spec.column)

    return tuple(out_keys), tuple(out_cols), None


def apply_row_converters(
    rows: list[tuple[Any, ...]],
    converters: list[tuple[int, Any, list[Any]]],
    connection: Any,
) -> list[tuple[Any, ...]]:
    if not converters or not rows:
        return rows
    converted: list[tuple[Any, ...]] = []
    for row in rows:
        mutable = list(row)
        for col_idx, col_expr, conv_fns in converters:
            val = mutable[col_idx]
            for fn in conv_fns:
                val = fn(val, col_expr, connection)
            mutable[col_idx] = val
        converted.append(tuple(mutable))
    return converted


def _prep_write_scalar(spec: FieldSpec, value: Any) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if value is None:
        return True, None
    if spec.is_fast_int:
        if type(value) is int and I64_MIN <= value <= I64_MAX:
            return True, value
        return False, None
    if spec.is_fast_str:
        if type(value) is str:
            return True, value
        return False, None
    if spec.is_boolean:
        if type(value) is bool:
            return True, value
        return False, None
    if spec.is_fast_float:
        if type(value) is float and math.isfinite(value):
            return True, value
        return False, None
    return False, None


def prepare_create_payload(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[bool, tuple[Any, ...] | None, tuple[Any, ...] | None, dict[str, Any] | None, bool, str | None]:
    provided_by_attname: dict[str, Any] = {}
    fields_cache: dict[str, Any] = {}

    for key, val in kwargs.items():
        if isinstance(val, (BaseExpression, Combinable, QuerySet)):
            return False, None, None, None, False, "has_annotations_or_expressions"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return False, None, None, None, False, "unsupported_filter_or_value"
        if spec.attname in provided_by_attname:
            return False, None, None, None, False, "unsupported_filter_or_value"

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                if not spec.nullable:
                    return False, None, None, None, False, "unsupported_filter_or_value"
                provided_by_attname[spec.attname] = None
                fields_cache[spec.name] = None
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model):
                return False, None, None, None, False, "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return False, None, None, None, False, "unsupported_filter_or_value"
            ok, prepped = _prep_write_scalar(spec, pk_val)
            if not ok:
                return False, None, None, None, False, "unsupported_filter_or_value"
            provided_by_attname[spec.attname] = prepped
            fields_cache[spec.name] = val
            continue

        ok, prepped = _prep_write_scalar(spec, val)
        if not ok:
            return False, None, None, None, False, "unsupported_filter_or_value"
        provided_by_attname[spec.attname] = prepped

    pk_attname = schema.pk_spec.attname
    explicit_pk = provided_by_attname.get(pk_attname)
    include_pk = (not schema.pk_is_auto) or (explicit_pk is not None)

    insert_fields = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
    db_params: list[Any] = []
    all_values: list[Any] = []

    for spec in schema.concrete_fields:
        if spec.attname in provided_by_attname:
            val = provided_by_attname[spec.attname]
        elif spec.attname == pk_attname and not include_pk:
            val = None
        else:
            val = spec.field.get_default()
            if val is not None:
                ok, val = _prep_write_scalar(spec, val)
                if not ok:
                    return False, None, None, None, False, "custom_field_presave_or_default"
        all_values.append(val)
        if include_pk or spec.attname != pk_attname:
            db_params.append(val)

    if len(db_params) != len(insert_fields):
        return False, None, None, None, False, "unsupported_filter_or_value"

    return True, tuple(db_params), tuple(all_values), fields_cache, include_pk, None


def prepare_update_assignments(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[list[tuple[str, Any]] | None, str | None]:
    assignments: list[tuple[str, Any]] = []
    seen_columns: set[str] = set()

    for key, val in kwargs.items():
        if isinstance(val, (BaseExpression, Combinable, QuerySet)):
            return None, "has_annotations_or_expressions"
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None:
            return None, "unsupported_filter_or_value"
        if spec.column in seen_columns:
            return None, "unsupported_filter_or_value"
        seen_columns.add(spec.column)

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                assignments.append((spec.column, None))
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model):
                return None, "unsupported_filter_or_value"
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return None, "unsupported_filter_or_value"
            ok, prepped = _prep_write_scalar(spec, pk_val)
            if not ok:
                return None, "unsupported_filter_or_value"
            assignments.append((spec.column, prepped))
            continue

        ok, prepped = _prep_write_scalar(spec, val)
        if not ok:
            return None, "unsupported_filter_or_value"
        assignments.append((spec.column, prepped))

    return assignments, None
