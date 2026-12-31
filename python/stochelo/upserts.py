from contextlib import contextmanager, nullcontext
import copy
from dataclasses import dataclass, field
import datetime
from decimal import Decimal
from itertools import batched
import math
import operator
import struct
import threading
from typing import Any, Iterator, NamedTuple

import django
from django.conf import settings
from django.core.exceptions import EmptyResultSet, FullResultSet, ValidationError
from django.db import DEFAULT_DB_ALIAS, DataError, IntegrityError, connections, models, router, transaction
from django.db.models.base import ModelState
from django.db.models.constants import OnConflict
from django.db.models.expressions import BaseExpression, Combinable, DatabaseDefault
from django.db.models.fields.json import JSONExact
from django.db.models.query import MAX_GET_RESULTS, ModelIterable, PROHIBITED_FILTER_KWARGS, QuerySet
from django.db.models.signals import post_save, pre_save
from django.db.models.utils import resolve_callables
from django.db.transaction import TransactionManagementError
from django.utils import timezone
from django.utils.functional import empty as _EMPTY_SETTING

from stochelo._native import (
    NativeFilter,
    NativeQueryPlan,
    apply_refresh_row,
    compile_bulk_update,
    compile_exact_lookup,
    compile_multi_pk_update,
    compile_pg_unnest_insert,
    compile_pg_unnest_upsert,
    compile_pk_update,
    compile_upsert,
    extract_bulk_insert_columnar,
    extract_bulk_insert_params,
    extract_bulk_update_batches,
    extract_instance_field_params,
    fast_create_instance_and_params,
    finalize_bulk_insert_objs,
    hydrate_models,
    hydrate_single_model,
)
from stochelo.oplog import _OPS_EMPTY, _has_op_not_in, _has_ops
from stochelo.query_proxy import drop_valid_tracked_query, has_non_shadow_query
from stochelo.query_recovery import (
    has_native_join_filter,
    with_native_join_guards,
    with_write_subquery,
)
from stochelo.bridge import (
    I64_MAX,
    DeferredDbPrep,
    PrepareWriteValue,
    _is_valid_json_value,
    _lookup_class_is_standard,
    _prep_scalar_value,
    _is_scalar_subclass,
    _prep_write_scalar,
    apply_row_converters,
    commit_uncommitted_file_fields,
    kwargs_has_uncommitted_file,
    materialize_expr_in_iterables,
    materialize_filter_args_kwargs,
    prepare_bulk_create_rich_params,
    prepare_create_payload,
    prepare_internal_update_assignments,
    prepare_pg_update_binding,
    prepare_related_fields_for_bulk,
    resolve_db_params,
    validate_pg_integer_bindings,
    validate_pg_write_bindings,
)
from stochelo.cascade import compile_joined_delete
from stochelo.combinators import has_set_returning_default
from stochelo.schema import (
    DEFAULT_FETCH_MODE,
    HAS_FETCH_MODES,
    FieldSpec,
    ModelNativeSchema,
    apply_bulk_auto_now_fields,
    apply_fetch_mode_to_models,
    can_fast_direct_create,
    can_hydrate_model_natively,
    can_native_bulk_create,
    can_native_create,
    compute_auto_now_value,
    get_fast_create_meta,
    get_fast_save_meta,
    get_native_schema,
    get_write_schema,
    has_custom_save_preparation,
    has_standard_save_internals,
    hydrate_models_from_db,
    is_json_null,
    is_standard_base_manager,
    is_standard_insert_base_manager,
    native_connection_fallback,
    resolve_colref_converters,
    resolve_const_db_default,
    resolve_field_converter,
)
from stochelo.telemetry import (
    record_fallback_execution,
    record_native_execution,
)
from stochelo.wire import (
    LazyCursor,
    _get_unified_session_fast,
    _is_unified_conn,
    is_direct_driver_enabled,
    record_copy_bulk_insert,
    record_external_wire_execution,
    try_execute_wire_get_pk,
    try_execute_wire_get_pk_rows,
    try_execute_wire_model_select,
    try_execute_wire_plan_models,
    try_execute_wire_rows,
    try_execute_wire_write,
    try_execute_wire_write_returning,
)

try:
    from django.contrib.postgres.fields.array import ArrayField as _PgBulkArrayField
except Exception:
    _PgBulkArrayField = None

_PG_COL_INT2 = 1
_PG_COL_INT4 = 2
_PG_COL_INT8 = 3
_PG_COL_FLOAT4 = 4
_PG_COL_FLOAT8 = 5
_PG_COL_BOOL = 6
_PG_COL_TEXT = 7
_PG_COL_VARCHAR = 8
_PG_COL_BYTEA = 9
_PG_COL_UUID = 10
_PG_COL_DATE = 11
_PG_COL_TIMESTAMP = 12
_PG_COL_TIMESTAMPTZ = 13
_PG_COL_TIME = 14
_PG_COL_INTERVAL = 15
_PG_COL_NUMERIC = 16
_PG_COL_JSON = 17
_PG_COL_JSONB = 18
_PG_COL_INET = 19
_PG_COL_CIDR = 20
_PG_COL_ARRAY_1D = 21

_PG_MAX_BIND_PARAMS = 65_535
_PG_BULK_MIN_COPY_ROWS = 8

_PG_BULK_SCALAR_FIELD_TAGS: dict[type, int] = {
    models.SmallAutoField: _PG_COL_INT2,
    models.SmallIntegerField: _PG_COL_INT2,
    models.PositiveSmallIntegerField: _PG_COL_INT2,
    models.AutoField: _PG_COL_INT4,
    models.IntegerField: _PG_COL_INT4,
    models.PositiveIntegerField: _PG_COL_INT4,
    models.BigAutoField: _PG_COL_INT8,
    models.BigIntegerField: _PG_COL_INT8,
    models.PositiveBigIntegerField: _PG_COL_INT8,
    models.FloatField: _PG_COL_FLOAT8,
    models.BooleanField: _PG_COL_BOOL,
    models.TextField: _PG_COL_TEXT,
    models.CharField: _PG_COL_VARCHAR,
    models.SlugField: _PG_COL_VARCHAR,
    models.EmailField: _PG_COL_VARCHAR,
    models.URLField: _PG_COL_VARCHAR,
    models.BinaryField: _PG_COL_BYTEA,
    models.UUIDField: _PG_COL_UUID,
    models.DateField: _PG_COL_DATE,
    models.DateTimeField: _PG_COL_TIMESTAMPTZ,
    models.TimeField: _PG_COL_TIME,
    models.DurationField: _PG_COL_INTERVAL,
    models.DecimalField: _PG_COL_NUMERIC,
    models.JSONField: _PG_COL_JSONB,
    models.GenericIPAddressField: _PG_COL_INET,
}


def _is_prequoted_ident(ident: str) -> bool:
    n = len(ident)
    if n < 3 or ident[0] != '"' or ident[-1] != '"':
        return False
    i = 0
    while i < n:
        if ident[i] != '"':
            return False
        i += 1
        content_start = i
        closed = False
        while i < n:
            if ident[i] == '"':
                if i + 1 < n and ident[i + 1] == '"':
                    i += 2
                    continue
                if i == content_start:
                    return False
                i += 1
                closed = True
                break
            i += 1
        if not closed:
            return False
        if i < n:
            if ident[i] != ".":
                return False
            i += 1
            if i == n:
                return False
    return True


def _quote_pg_ident(ident: str) -> str:
    if _is_prequoted_ident(ident):
        return ident
    return '"' + ident.replace('"', '""') + '"'


def _resolve_pg_bulk_col_spec(
    field: Any, *, allow_array: bool
) -> tuple[int, int] | None:
    target = field.target_field if isinstance(field, models.ForeignKey) else field
    target_cls = type(target)
    scalar_tag = _PG_BULK_SCALAR_FIELD_TAGS.get(target_cls)
    if scalar_tag is not None:
        if target_cls is models.JSONField and getattr(target, "encoder", None) is not None:
            return None
        if target_cls is models.GenericIPAddressField and getattr(target, "unpack_ipv4", False):
            return None
        if not allow_array and getattr(target, "db_collation", None):
            return None
        return (scalar_tag, 0)
    if (
        allow_array
        and _PgBulkArrayField is not None
        and target_cls is _PgBulkArrayField
    ):
        base_field = getattr(target, "base_field", None)
        if base_field is None:
            return None
        base_cls = type(base_field)
        base_tag = _PG_BULK_SCALAR_FIELD_TAGS.get(base_cls)
        if base_tag is None:
            return None
        if base_cls is models.JSONField and getattr(base_field, "encoder", None) is not None:
            return None
        if base_cls is models.GenericIPAddressField and getattr(base_field, "unpack_ipv4", False):
            return None
        return (_PG_COL_ARRAY_1D, base_tag)
    return None


@dataclass(frozen=True)
class _PgBulkPlanMeta:
    eligible_copy: bool
    eligible_unnest: bool
    has_fk_or_private_rel: bool
    has_auto_now: bool
    has_db_default: bool
    has_file_fields: bool
    copy_sql: str
    copy_attnames: tuple[str, ...]
    copy_col_specs: list[tuple[int, int]]
    copy_pk_col_idx: int
    copy_array_widths: tuple[int | None, ...] | None
    unnest_sql: str
    unnest_attnames: tuple[str, ...]
    unnest_col_specs: list[tuple[int, int]]
    pk_attname: str


def _get_pg_bulk_plan_meta(schema: ModelNativeSchema, conn: Any) -> _PgBulkPlanMeta:
    cached: _PgBulkPlanMeta | None = schema.__dict__.get("_pg_bulk_plan_meta")
    if cached is not None:
        return cached

    opts = schema.model._meta
    has_fk = any(s.is_foreign_key for s in schema.concrete_fields)
    has_priv_rel = any(
        f.is_relation and hasattr(f, "fk_field") for f in opts.private_fields
    )
    has_auto_now = bool(schema.auto_now_or_add_fields)
    has_db_default = bool(schema.const_db_default_fields or schema.now_db_default_fields)
    has_file = bool(schema.file_fields)
    has_custom_presave = any(s.is_custom_presave_ok for s in schema.concrete_fields)

    base_ok = (
        not schema.is_mti
        and not schema.is_composite_pk
        and not schema.generated_fields
        and not has_file
        and not has_custom_presave
        and not has_db_default
    )

    copy_specs: list[tuple[int, int]] = []
    eligible_copy = base_ok and bool(schema.insert_fields_with_pk)
    copy_pk_col_idx = -1
    if eligible_copy:
        for idx, s in enumerate(schema.insert_fields_with_pk):
            if s.attname == schema.pk_spec.attname:
                copy_pk_col_idx = idx
            cs = _resolve_pg_bulk_col_spec(s.field, allow_array=True)
            if cs is None:
                eligible_copy = False
                copy_specs = []
                break
            copy_specs.append(cs)
    if eligible_copy and copy_pk_col_idx < 0:
        eligible_copy = False

    copy_sql = ""
    copy_array_widths = None
    if eligible_copy and (_PG_COL_ARRAY_1D, _PG_COL_VARCHAR) in copy_specs:
        copy_array_widths = tuple(
            spec.field.base_field.max_length
            if spec.is_pg_array and tags == (_PG_COL_ARRAY_1D, _PG_COL_VARCHAR) else None
            for spec, tags in zip(schema.insert_fields_with_pk, copy_specs)
        )
    if eligible_copy:
        cols_sql = ", ".join(_quote_pg_ident(c) for c in schema.insert_columns_with_pk)
        copy_sql = f"COPY {_quote_pg_ident(schema.table)} ({cols_sql}) FROM STDIN (FORMAT BINARY)"

    unnest_specs: list[tuple[int, int]] = []
    eligible_unnest = (
        base_ok
        and schema.pk_is_auto
        and bool(schema.insert_fields_without_pk)
        and type(schema.pk_spec.field)
        in (models.SmallAutoField, models.AutoField, models.BigAutoField)
    )
    unnest_sql = ""
    if eligible_unnest:
        cast_types: list[str] = []
        for s in schema.insert_fields_without_pk:
            cs = _resolve_pg_bulk_col_spec(s.field, allow_array=False)
            if cs is None:
                eligible_unnest = False
                unnest_specs = []
                break
            unnest_specs.append(cs)
            target = s.field.target_field if s.is_foreign_key else s.field
            raw_ct = target.cast_db_type(conn)
            if "(" in raw_ct and ")" in raw_ct:
                raw_ct = raw_ct[: raw_ct.index("(")] + raw_ct[raw_ct.rindex(")") + 1 :]
            cast_types.append(raw_ct)
        if eligible_unnest:
            table_q = _quote_pg_ident(schema.table)
            cols_sql = ", ".join(_quote_pg_ident(c) for c in schema.insert_columns_without_pk)
            unnest_args = ", ".join(
                f"${idx + 1}::{ct}[]" for idx, ct in enumerate(cast_types)
            )
            ret_col = f"{table_q}.{_quote_pg_ident(schema.pk_column)}"
            unnest_sql = (
                f"INSERT INTO {table_q} ({cols_sql}) "
                f"SELECT * FROM UNNEST({unnest_args}) RETURNING {ret_col}"
            )

    meta = _PgBulkPlanMeta(
        eligible_copy=eligible_copy,
        eligible_unnest=eligible_unnest,
        has_fk_or_private_rel=has_fk or has_priv_rel,
        has_auto_now=has_auto_now,
        has_db_default=has_db_default,
        has_file_fields=has_file,
        copy_sql=copy_sql,
        copy_attnames=schema.insert_attnames_with_pk,
        copy_col_specs=copy_specs,
        copy_pk_col_idx=copy_pk_col_idx,
        copy_array_widths=copy_array_widths,
        unnest_sql=unnest_sql,
        unnest_attnames=schema.insert_attnames_without_pk,
        unnest_col_specs=unnest_specs,
        pk_attname=schema.pk_spec.attname,
    )
    schema.__dict__["_pg_bulk_plan_meta"] = meta
    return meta


def _resolve_use_tz_fast() -> bool:
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    return bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)


def needs_django_integer_binding(conn: Any, schema: ModelNativeSchema, objs: list[Any]) -> bool:
    """Let Django choose scalar or array binding when an integer may exceed its wire width."""
    if conn.vendor != "postgresql" or not conn.settings_dict["OPTIONS"].get("server_side_binding"):
        return False
    for spec in schema.insert_fields_with_pk:
        if not spec.is_fast_int:
            continue
        maximum = spec.int_max if spec.int_max is not None else I64_MAX
        minimum = -maximum - 1
        for obj in objs:
            if type(obj) is not schema.model:
                return True
            value = obj.__dict__.get(spec.attname)
            if value is not None and (type(value) is not int or not minimum <= value <= maximum):
                return True
    return False


def try_pg_direct_bulk_create_all(
    conn: Any,
    schema: ModelNativeSchema,
    model_cls: type,
    objs_list: list[Any],
    db_alias: str,
    batch_size: int | None,
) -> bool:
    if (
        conn.vendor != "postgresql"
        or not is_direct_driver_enabled()
        or not _is_unified_conn(conn)
    ):
        return False
    n = len(objs_list)
    if n < 2:
        return False
    if batch_size is not None and batch_size < n:
        return False

    meta = _get_pg_bulk_plan_meta(schema, conn)
    if meta.has_fk_or_private_rel or meta.has_auto_now or meta.has_db_default or meta.has_file_fields:
        return False

    session = _get_unified_session_fast(conn)
    if session is None:
        return False

    use_tz = _resolve_use_tz_fast()
    if not schema.pk_is_auto:
        if not meta.eligible_copy or n < _PG_BULK_MIN_COPY_ROWS:
            return False
        with conn.wrap_database_errors:
            ok = session.exec_fast_bulk_copy(
                meta.copy_sql,
                meta.copy_attnames,
                meta.copy_col_specs,
                objs_list,
                0,
                n,
                db_alias,
                use_tz,
                model_cls,
                meta.copy_pk_col_idx,
                meta.copy_array_widths,
            )
        if not ok:
            return False
        record_copy_bulk_insert()
        record_native_execution(empty_short_circuit=False)
        return True

    if not meta.eligible_unnest:
        return False
    with conn.wrap_database_errors:
        ok = session.exec_fast_bulk_insert_unnest(
            meta.unnest_sql,
            meta.unnest_attnames,
            meta.unnest_col_specs,
            meta.pk_attname,
            objs_list,
            0,
            n,
            db_alias,
            use_tz,
            model_cls,
            True,
        )
    if not ok:
        return False
    record_external_wire_execution()
    record_native_execution(empty_short_circuit=False)
    return True


def try_pg_copy_bulk_group(
    conn: Any,
    schema: ModelNativeSchema,
    objs_with_pk: list[Any],
    db_alias: str,
    step_with_pk: int,
) -> bool:
    if (
        conn.vendor != "postgresql"
        or not is_direct_driver_enabled()
        or not _is_unified_conn(conn)
    ):
        return False
    n = len(objs_with_pk)
    if n < _PG_BULK_MIN_COPY_ROWS or step_with_pk < n:
        return False
    meta = _get_pg_bulk_plan_meta(schema, conn)
    if not meta.eligible_copy:
        return False
    session = _get_unified_session_fast(conn)
    if session is None:
        return False
    use_tz = _resolve_use_tz_fast()
    with conn.wrap_database_errors:
        ok = session.exec_fast_bulk_copy(
            meta.copy_sql,
            meta.copy_attnames,
            meta.copy_col_specs,
            objs_with_pk,
            0,
            n,
            db_alias,
            use_tz,
            None,
            None,
            meta.copy_array_widths,
        )
    if not ok:
        return False
    record_copy_bulk_insert()
    return True


def try_pg_unnest_bulk_group(
    conn: Any,
    schema: ModelNativeSchema,
    objs_without_pk: list[Any],
    db_alias: str,
    step_without_pk: int,
) -> bool:
    if (
        conn.vendor != "postgresql"
        or not is_direct_driver_enabled()
        or not _is_unified_conn(conn)
    ):
        return False
    n = len(objs_without_pk)
    if n < 2 or step_without_pk < n:
        return False
    meta = _get_pg_bulk_plan_meta(schema, conn)
    if not meta.eligible_unnest:
        return False
    session = _get_unified_session_fast(conn)
    if session is None:
        return False
    use_tz = _resolve_use_tz_fast()
    with conn.wrap_database_errors:
        ok = session.exec_fast_bulk_insert_unnest(
            meta.unnest_sql,
            meta.unnest_attnames,
            meta.unnest_col_specs,
            meta.pk_attname,
            objs_without_pk,
            0,
            n,
            db_alias,
            use_tz,
            None,
            False,
        )
    if not ok:
        return False
    record_external_wire_execution()
    return True

SUPPORTED_VENDORS = frozenset({"sqlite", "postgresql"})
_OBJ_GETATTR = object.__getattribute__


def requires_model_init(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    db_alias: str,
    *,
    in_transaction: bool = False,
) -> bool:
    if in_transaction and schema.callable_default_attnames:
        if any(name not in kwargs for name in schema.callable_default_attnames):
            return True
    if not schema.pk_is_auto:
        for key in schema.pk_specs:
            if "pk" in kwargs or kwargs.get(key.attname, models.NOT_PROVIDED) is None:
                if key.field.has_default() and callable(key.field.default):
                    return True
    foreign_objects = schema.forward_foreign_objects_by_name
    if foreign_objects and not foreign_objects.keys().isdisjoint(kwargs):
        return True
    if not schema.has_foreign_keys:
        return False
    for name, fk in schema.forward_fks_by_name.items():
        if name not in kwargs:
            continue
        if fk.fk_attname in kwargs:
            return True
        value = kwargs[name]
        if value is None and fk.nullable:
            continue
        if (
            router.routers
            or not isinstance(value, fk.target_model)
            or value._state.db != db_alias
            or not value._is_pk_set()
        ):
            return True
    return False


def _current_time() -> datetime.time:
    return datetime.datetime.now().time()


def mark_write_error(conn: Any, exc: Exception | None, async_tx: Any = None) -> None:
    if conn.in_atomic_block:
        conn.needs_rollback = True
        if exc is not None:
            conn.rollback_exc = exc
    if async_tx is not None:
        async_tx.needs_rollback = True
        if exc is not None:
            async_tx.rollback_exc = exc


def try_fast_create_instance_and_params(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    db_alias: str,
    conn: Any,
    *,
    extract_params: bool,
    adding: bool,
) -> tuple[Any, tuple[Any, ...] | None, bool, list[tuple[Any, str]] | None] | None:
    if schema.allowed_db_returning_field_objs:
        return None
    fc_meta = get_fast_create_meta(schema)
    if fc_meta is None:
        return None
    wrapped = _OBJ_GETATTR(settings, "_wrapped")
    use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
    needs_clock = extract_params and schema.auto_now_or_add_fields
    return fast_create_instance_and_params(
        fc_meta,
        kwargs,
        db_alias,
        conn.vendor == "sqlite",
        use_tz,
        extract_params,
        adding,
        conn,
        timezone.now if needs_clock else None,
        datetime.date.today if needs_clock else None,
        _current_time if needs_clock else None,
    )

_BULK_DEFAULT_MARKER = object()
_SQLITE_NOW_DEFAULT_SQL = "STRFTIME('%%Y-%%m-%%d %%H:%%M:%%f', 'NOW')"
_SQLITE_NOW_DEFAULT_WIRE_SQL = "STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')"

_FALLBACK_GUARD = threading.local()


@contextmanager
def suppress_nested_fallback_telemetry() -> Iterator[None]:
    depth = getattr(_FALLBACK_GUARD, "depth", 0)
    _FALLBACK_GUARD.depth = depth + 1
    try:
        yield
    finally:
        _FALLBACK_GUARD.depth = depth


def _is_nested_fallback() -> bool:
    return getattr(_FALLBACK_GUARD, "depth", 0) > 0


@dataclass(frozen=True)
class _ModelWriteMeta:
    schema: ModelNativeSchema
    non_pk_fields: tuple[FieldSpec, ...]
    non_pk_attnames: tuple[str, ...]
    non_pk_columns: tuple[str, ...]
    non_pk_type_tags: tuple[int, ...]
    full_update_specs: tuple[FieldSpec, ...]
    full_update_attnames: tuple[str, ...]
    full_update_type_tags: tuple[int, ...]
    full_update_sql: str
    full_refresh_sql: str
    all_fields_fast: bool
    sqlite_bool_mask: tuple[bool, ...]
    pg_bool_mask: tuple[bool, ...]
    pk_has_default: bool
    has_private_relations: bool
    select_on_save: bool
    auto_created: bool
    standard_save_internals: bool
    standard_base_manager: bool
    standard_returning_fields: bool
    extra_uoc_update_fields: frozenset[str] = frozenset()
    extra_uoc_specs: tuple[FieldSpec, ...] = ()
    update_fields_plan_cache: dict[
        frozenset[str],
        tuple[tuple[FieldSpec, ...], tuple[str, ...], list[int], str, bool],
    ] = field(default_factory=dict)


_WRITE_META_CACHE_ATTR = "_stochelo_write_meta_entry"
_PK_UPDATE_SQL_CACHE: dict[tuple[str, str, tuple[str, ...]], str] = {}
_EXACT_LOOKUP_SQL_CACHE: dict[
    tuple[str, tuple[str, ...], tuple[tuple[str, bool], ...], int | None, bool], str
] = {}


def _get_write_meta(schema: ModelNativeSchema) -> _ModelWriteMeta:
    model = schema.model
    cached = model.__dict__.get(_WRITE_META_CACHE_ATTR)
    if cached is not None and cached.schema is schema:
        return cached

    opts = model._meta
    concrete_cls = opts.concrete_model if opts.proxy else model
    concrete_opts = concrete_cls._meta
    pk_specs = schema.pk_specs
    pk_attname = schema.pk_spec.attname
    pk_attnames_set = {s.attname for s in pk_specs}
    non_pk_fields = tuple(
        s for s in schema.concrete_fields if s.attname not in pk_attnames_set and not s.is_generated
    )
    non_pk_attnames = tuple(s.attname for s in non_pk_fields)
    non_pk_columns = tuple(s.column for s in non_pk_fields)
    non_pk_type_tags = tuple(s.fast_type_tag for s in non_pk_fields)
    full_update_specs = non_pk_fields + pk_specs
    full_update_attnames = non_pk_attnames + tuple(s.attname for s in pk_specs)
    full_update_type_tags = non_pk_type_tags + tuple(s.fast_type_tag for s in pk_specs)
    if non_pk_columns:
        if schema.is_composite_pk or schema.pg_write_casts:
            full_update_sql = compile_multi_pk_update(
                schema.table,
                [s.column for s in pk_specs],
                list(non_pk_columns),
                pg_casts=schema.pg_write_casts,
            )
        else:
            full_update_sql = compile_pk_update(schema.table, schema.pk_column, list(non_pk_columns))
    else:
        full_update_sql = ""
    full_refresh_sql = compile_exact_lookup(
        schema.table,
        list(schema.columns),
        [(s.column, False) for s in pk_specs],
        2,
        False,
    )
    all_fields_fast = all(s.fast_type_tag != 0 for s in schema.concrete_fields)
    sqlite_bool_mask = tuple(s.is_boolean for s in schema.concrete_fields)
    pg_bool_mask = tuple(False for _ in schema.concrete_fields)
    pk_has_default = (
        all(f.has_default() or f.has_db_default() for f in concrete_opts.pk_fields)
        if schema.is_composite_pk
        else bool(opts.pk.has_default() or opts.pk.has_db_default())
    )
    has_private_relations = any(getattr(f, "is_relation", False) for f in opts.private_fields)
    standard_save_internals = has_standard_save_internals(model)
    allowed_ret = schema.allowed_db_returning_field_objs
    standard_returning_fields = not concrete_opts.db_returning_fields or all(
        f == concrete_opts.pk or f in allowed_ret for f in concrete_opts.db_returning_fields
    )
    extra_uoc: set[str] = set()
    extra_uoc_specs_list: list[FieldSpec] = []
    pk_fields_set = set(concrete_opts.pk_fields)
    for s in non_pk_fields:
        f = s.field
        if not (f in pk_fields_set or f.__class__.pre_save is models.Field.pre_save):
            extra_uoc.add(f.name)
            if f.name != f.attname:
                extra_uoc.add(f.attname)
            extra_uoc_specs_list.append(s)

    meta = _ModelWriteMeta(
        schema=schema,
        non_pk_fields=non_pk_fields,
        non_pk_attnames=non_pk_attnames,
        non_pk_columns=non_pk_columns,
        non_pk_type_tags=non_pk_type_tags,
        full_update_specs=full_update_specs,
        full_update_attnames=full_update_attnames,
        full_update_type_tags=full_update_type_tags,
        full_update_sql=full_update_sql,
        full_refresh_sql=full_refresh_sql,
        all_fields_fast=all_fields_fast,
        sqlite_bool_mask=sqlite_bool_mask,
        pg_bool_mask=pg_bool_mask,
        pk_has_default=pk_has_default,
        has_private_relations=has_private_relations,
        select_on_save=bool(opts.select_on_save or concrete_opts.select_on_save),
        auto_created=bool(concrete_opts.auto_created),
        standard_save_internals=standard_save_internals,
        standard_base_manager=is_standard_base_manager(concrete_cls),
        standard_returning_fields=standard_returning_fields,
        extra_uoc_update_fields=frozenset(extra_uoc),
        extra_uoc_specs=tuple(extra_uoc_specs_list),
    )
    setattr(model, _WRITE_META_CACHE_ATTR, meta)
    return meta


def _get_pk_update_sql(table: str, pk_col: str, update_cols: tuple[str, ...]) -> str:
    key = (table, pk_col, update_cols)
    sql = _PK_UPDATE_SQL_CACHE.get(key)
    if sql is None:
        sql = compile_pk_update(table, pk_col, list(update_cols))
        if len(_PK_UPDATE_SQL_CACHE) < 4096:
            _PK_UPDATE_SQL_CACHE[key] = sql
    return sql


def _get_exact_lookup_sql(
    table: str,
    select_cols: tuple[str, ...],
    filter_terms: tuple[tuple[str, bool], ...],
    limit: int | None,
    for_update: bool,
) -> str:
    key = (table, select_cols, filter_terms, limit, for_update)
    sql = _EXACT_LOOKUP_SQL_CACHE.get(key)
    if sql is None:
        sql = compile_exact_lookup(table, list(select_cols), list(filter_terms), limit, for_update)
        if len(_EXACT_LOOKUP_SQL_CACHE) < 4096:
            _EXACT_LOOKUP_SQL_CACHE[key] = sql
    return sql


def _prep_upsert_write_scalar(
    spec: FieldSpec,
    value: Any,
    conn: Any,
) -> tuple[bool, Any]:
    ok, db_param, _ = _prep_write_scalar(spec, value)
    if ok:
        if type(db_param) is DeferredDbPrep:
            return True, db_param.prepare_save(conn)
        return True, db_param
    if isinstance(value, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False, None
    if spec.is_fast_str and isinstance(value, int) and type(value).__str__ is int.__repr__:
        return True, str(value)
    if spec.is_fast_float:
        if isinstance(value, int) and not isinstance(value, bool) and type(value).__float__ is int.__float__:
            fv = float(value)
            return (True, fv) if math.isfinite(fv) else (False, None)
        if type(value) is Decimal and value.is_finite():
            fv = float(value)
            return (True, fv) if math.isfinite(fv) else (False, None)
        if type(value) is str:
            try:
                fv = float(value)
            except ValueError:
                return False, None
            return (True, fv) if math.isfinite(fv) else (False, None)
        return False, None
    return False, None


def _save_pk_needs_compiler(schema: ModelNativeSchema, data: dict[str, Any], conn: Any) -> bool:
    spec = schema.pk_spec
    if schema.is_composite_pk or not spec.is_fast_int or spec.is_foreign_key:
        return False
    value = data.get(spec.attname)
    if type(value) not in (int, str, bool, float, Decimal, bytes, bytearray, memoryview):
        return False
    ok, key, _ = _prep_write_scalar(spec, value)
    if not ok:
        return True
    low, high = conn.ops.integer_field_range(spec.field.get_internal_type())
    return (low is not None and key < low) or (high is not None and key > high)


def _extract_instance_params_any(
    instance: models.Model,
    specs: tuple[FieldSpec, ...],
    attnames: tuple[str, ...],
    tags: list[int] | tuple[int, ...],
    conn: Any,
    *,
    all_fast: bool,
    load_deferred: bool = False,
    pending_defaults: list[tuple[str, Any]] | None = None,
    prepare_value: PrepareWriteValue | None = None,
    async_tx: Any = None,
) -> tuple[Any, ...] | None:
    if all_fast:
        fast_params = extract_instance_field_params(instance, attnames, tags)
        if fast_params is not None:
            return fast_params

    inst_dict = instance.__dict__
    out: list[Any] = []
    for spec in specs:
        if spec.attname not in inst_dict:
            if not load_deferred:
                return None
            raw_val = getattr(instance, spec.attname)
        else:
            raw_val = inst_dict[spec.attname]
        if isinstance(raw_val, DatabaseDefault):
            if (
                not spec.has_const_db_default
                or not spec.field.has_db_default()
                or getattr(raw_val, "expression", None) != spec.field._db_default_expression
            ):
                return None
            raw_val = resolve_const_db_default(spec)
            if pending_defaults is not None:
                pending_defaults.append((spec.attname, raw_val))
            else:
                inst_dict[spec.attname] = raw_val
        if spec.is_json and is_json_null(raw_val) and pending_defaults is not None:
            pending_defaults.append((spec.attname, None))
        try:
            ok, db_param = _prep_upsert_write_scalar(spec, raw_val, conn)
        except Exception as exc:
            mark_write_error(conn, exc, async_tx)
            raise
        if not ok and prepare_value is not None:
            ok, db_param = prepare_value(spec, raw_val)
        if not ok:
            return None
        out.append(db_param)
    return tuple(out)


def _defer_bulk_update_value(spec: FieldSpec, value: Any) -> bool:
    value_type = type(value)
    if not _is_scalar_subclass(value):
        return False
    if spec.is_fast_str:
        return not issubclass(value_type, str)
    if spec.is_fast_int:
        return getattr(value_type, "__int__", None) is not int.__int__
    return True


def _extract_bulk_update_batches_rich(
    objs: list[Any],
    pk_specs: tuple[FieldSpec, ...],
    field_specs: list[FieldSpec],
    effective_batch: int,
    conn: Any,
    prepare_value: PrepareWriteValue | None,
) -> list[tuple[Any, ...]] | None:
    batches: list[tuple[Any, ...]] = []
    total = len(objs)
    for start in range(0, total, effective_batch):
        chunk = objs[start : min(start + effective_batch, total)]
        pk_params: list[Any] = []
        for obj in chunk:
            key = []
            for spec in pk_specs:
                raw_pk = obj.__dict__.get(spec.attname)
                if raw_pk is None:
                    return None
                ok, value = _prep_upsert_write_scalar(spec, raw_pk, conn)
                if not ok and prepare_value is not None:
                    ok, value = prepare_value(spec, raw_pk)
                if not ok:
                    return None
                key.append(value)
            pk_params.append(key[0] if len(key) == 1 else tuple(key))

        params: list[Any] = []
        for spec in field_specs:
            att = spec.attname
            for idx, obj in enumerate(chunk):
                if att not in obj.__dict__:
                    raw_val = getattr(obj, att)
                else:
                    raw_val = obj.__dict__[att]
                if _defer_bulk_update_value(spec, raw_val):
                    return None
                ok, val_p = _prep_upsert_write_scalar(spec, raw_val, conn)
                if not ok and prepare_value is not None:
                    ok, val_p = prepare_value(spec, raw_val)
                if not ok:
                    if conn.vendor != "postgresql" or not spec.is_fast_int or type(raw_val) not in (int, str):
                        return None
                    try:
                        val_p = int(raw_val)
                    except ValueError:
                        return None
                params.append(pk_params[idx])
                params.append(val_p)
        params.extend(pk_params)
        batches.append(tuple(params))
    return batches


def _prepare_bulk_create_extended_params(
    objs: list[Any],
    specs: tuple[FieldSpec, ...],
    conn: Any,
    *,
    columnar: bool,
) -> tuple[Any, ...] | None:
    col_count = len(specs)
    if columnar:
        col_lists: list[list[Any]] = [[] for _ in range(col_count)]
    else:
        flat_params: list[Any] = []
    for obj in objs:
        obj_dict = obj.__dict__
        for col_idx, spec in enumerate(specs):
            if spec.attname not in obj_dict:
                return None
            raw_val = obj_dict[spec.attname]
            if isinstance(raw_val, DatabaseDefault):
                return None
            try:
                ok, prepped = _prep_upsert_write_scalar(spec, raw_val, conn)
            except ValueError:
                if spec.is_ip:
                    return None
                raise
            if not ok:
                return None
            if columnar:
                col_lists[col_idx].append(prepped)
            else:
                flat_params.append(prepped)
    if columnar:
        return tuple(col_lists)
    return tuple(flat_params)


def _convert_returning_row(
    schema: ModelNativeSchema,
    ret_specs: tuple[FieldSpec, ...] | list[FieldSpec],
    row: tuple[Any, ...],
    conn: Any,
    resolved_convs: list[tuple[bool, tuple[Any, list[Any]] | None]] | None = None,
) -> list[Any]:
    out: list[Any] = []
    for idx, rspec in enumerate(ret_specs):
        val = row[idx]
        if resolved_convs is not None:
            is_bool, conv_entry = resolved_convs[idx]
        else:
            is_bool, conv_entry = resolve_field_converter(schema, rspec.column, conn)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            for conv in combined:
                val = conv(val, col_expr, conn)
        elif is_bool and val in (1, 0):
            val = bool(val)
        out.append(val)
    return out


_InsertReturning = tuple[str, tuple[FieldSpec, ...]]


def _write_placeholders(schema: ModelNativeSchema, specs: tuple[FieldSpec, ...]) -> list[str]:
    casts = schema.pg_write_casts
    if not casts:
        return ["%s"] * len(specs)
    return [f"%s::{casts[spec.column]}" if spec.column in casts else "%s" for spec in specs]


def build_insert_returning_sql(
    schema: ModelNativeSchema,
    conn: Any,
    active_specs: tuple[FieldSpec, ...],
) -> _InsertReturning:
    cache_key = (conn.alias, type(conn.ops), active_specs)
    cached = schema.__dict__.get("_insert_returning_sql")
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    qn = conn.ops.quote_name
    table_q = qn(schema.table)
    ret_specs = tuple(spec for spec in schema.concrete_fields if spec.field.db_returning)
    if active_specs:
        cols_sql = ", ".join(qn(s.column) for s in active_specs)
        ph_sql = ", ".join(_write_placeholders(schema, active_specs))
        sql = f"INSERT INTO {table_q} ({cols_sql}) VALUES ({ph_sql})"
    else:
        sql = f"INSERT INTO {table_q} DEFAULT VALUES"
    ret_sql = ", ".join(qn(s.column) for s in ret_specs)
    result = (f"{sql} RETURNING {ret_sql}", ret_specs)
    schema.__dict__["_insert_returning_sql"] = (cache_key, result)
    return result


def prepare_save_insert(
    schema: ModelNativeSchema,
    instance: models.Model,
    include_pk: bool,
    conn: Any,
    pending_defaults: list[tuple[str, Any]],
    *,
    prepare_value: PrepareWriteValue | None = None,
    async_tx: Any = None,
) -> tuple[tuple[FieldSpec, ...], tuple[Any, ...], _InsertReturning] | None:
    data = instance.__dict__
    omitted = frozenset(
        spec.attname
        for spec in schema.const_db_default_fields + schema.now_db_default_fields
        if isinstance(data.get(spec.attname), DatabaseDefault)
    )
    key = (conn.alias, type(conn.ops), include_pk, omitted)
    cache = schema.__dict__.get("_save_insert_plans")
    layout = cache.get(key) if cache else None
    if layout is None:
        insert_specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        active_specs = (
            tuple(s for s in insert_specs if s.attname not in omitted) if omitted else insert_specs
        )
        attnames = tuple(s.attname for s in active_specs)
        tags = tuple(s.fast_type_tag for s in active_specs)
        statement = build_insert_returning_sql(schema, conn, active_specs)
        layout = active_specs, attnames, tags, 0 not in tags, statement
        if cache is None or len(cache) >= 16:
            schema.__dict__["_save_insert_plans"] = cache = {}
        cache[key] = layout
    active_specs, attnames, tags, all_fast, statement = layout
    if not active_specs:
        return (), (), statement
    params = _extract_instance_params_any(
        instance,
        active_specs,
        attnames,
        tags,
        conn,
        all_fast=all_fast,
        load_deferred=True,
        pending_defaults=pending_defaults,
        prepare_value=prepare_value,
        async_tx=async_tx,
    )
    if params is None:
        return None
    return active_specs, params, statement


def _execute_insert_returning(
    schema: ModelNativeSchema,
    conn: Any,
    active_specs: tuple[FieldSpec, ...],
    db_params: tuple[Any, ...],
    statement: _InsertReturning | None = None,
) -> list[tuple[FieldSpec, Any]]:
    sql, ret_specs = statement or build_insert_returning_sql(schema, conn, active_specs)
    params = resolve_db_params(db_params, conn)
    validate_pg_write_bindings(conn, active_specs, params)
    wire_ok, wire_rows = try_execute_wire_write_returning(conn, schema, ret_specs, sql, params)
    if wire_ok and wire_rows is not None:
        if not wire_rows:
            raise RuntimeError("INSERT RETURNING did not return expected columns")
        return list(zip(ret_specs, wire_rows[0]))

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("INSERT RETURNING did not return expected columns")
    converted = _convert_returning_row(schema, ret_specs, row, conn)
    return list(zip(ret_specs, converted))


def needs_bulk_returning_plan(schema: ModelNativeSchema, objs_with_pk: list[Any]) -> bool:
    if schema.allowed_db_returning_field_objs:
        return True
    if not objs_with_pk or django.VERSION < (6, 1) or not schema.pk_is_auto:
        return False
    attname = schema.pk_spec.attname
    return any(type(obj.__dict__[attname]) is not int for obj in objs_with_pk)


class _BulkCreatePlan(NamedTuple):
    active_specs: tuple[FieldSpec, ...]
    mixed_col_indices: frozenset[int]
    ret_specs: tuple[FieldSpec, ...]
    row_values: list[list[Any]]


def bulk_create_batch_steps(
    conn: Any,
    schema: ModelNativeSchema,
    objs_with_pk: list[Any],
    objs_without_pk: list[Any],
    batch_size: int | None,
) -> tuple[int, int, bool]:
    def step(group: list[Any], specs: tuple[FieldSpec, ...]) -> int:
        if not group:
            return 1
        limit = conn.ops.bulk_batch_size([s.field for s in specs], group)
        return max(min(batch_size, limit) if batch_size else limit, 1)

    with_pk = step(objs_with_pk, schema.insert_fields_with_pk)
    without_pk = step(objs_without_pk, schema.insert_fields_without_pk)
    split = (
        bool(objs_with_pk and objs_without_pk)
        or len(objs_with_pk) > with_pk
        or len(objs_without_pk) > without_pk
    )
    return with_pk, without_pk, split


def prepare_bulk_create_groups(
    objs: list[Any], schema: ModelNativeSchema
) -> tuple[list[Any], list[Any]]:
    prepare_related_fields_for_bulk(objs, schema, "bulk_create")
    if schema.auto_now_or_add_fields:
        apply_bulk_auto_now_fields(objs, schema.auto_now_or_add_fields)
    with_pk: list[Any] = []
    without_pk: list[Any] = []
    pk_attname = schema.pk_spec.attname
    for obj in objs:
        if schema.pk_is_auto:
            has_pk = obj.__dict__.get(pk_attname) is not None
        elif not schema.is_composite_pk and isinstance(obj.__dict__.get(pk_attname), DatabaseDefault):
            has_pk = False
        else:
            has_pk = True
            for spec in schema.pk_specs:
                value = obj.__dict__.get(spec.attname)
                if value is None or isinstance(value, DatabaseDefault):
                    if not obj._is_pk_set():
                        obj.pk = obj._meta.pk.get_pk_value_on_save(obj)
                    has_pk = obj._is_pk_set()
                    break
        if has_pk:
            with_pk.append(obj)
        else:
            without_pk.append(obj)
    return with_pk, without_pk


def bulk_create_returning_specs(
    schema: ModelNativeSchema, is_with_pk: bool, on_conflict: Any
) -> tuple[FieldSpec, ...]:
    if on_conflict is not None and on_conflict != OnConflict.UPDATE:
        return ()
    return_pk = not is_with_pk or django.VERSION >= (6, 1)
    return tuple(
        spec for spec in schema.concrete_fields
        if spec.field.db_returning and (return_pk or spec is not schema.pk_spec)
    )


def prepare_bulk_create_returning_group(
    schema: ModelNativeSchema,
    objs: list[Any],
    base_specs: tuple[FieldSpec, ...],
    conn: Any,
    *,
    is_with_pk: bool,
    on_conflict: Any,
    can_return: bool,
    prepare_value: PrepareWriteValue | None = None,
) -> _BulkCreatePlan | None:
    if not objs:
        return None
    active_specs_list: list[FieldSpec] = []
    mixed_col_indices: set[int] = set()

    for spec in base_specs:
        if spec.has_now_db_default or spec.has_const_db_default:
            default_count = sum(
                1 for obj in objs if isinstance(obj.__dict__.get(spec.attname), DatabaseDefault)
            )
            if default_count == len(objs):
                continue
            if default_count and (spec.has_now_db_default or conn.vendor == "postgresql"):
                mixed_col_indices.add(len(active_specs_list))
        active_specs_list.append(spec)

    active_specs = tuple(active_specs_list)
    row_values: list[list[Any]] = []
    for obj in objs:
        obj_dict = obj.__dict__
        rvals: list[Any] = []
        for col_idx, spec in enumerate(active_specs):
            if spec.attname not in obj_dict:
                return None
            raw_val = obj_dict[spec.attname]
            if isinstance(raw_val, DatabaseDefault):
                if col_idx in mixed_col_indices:
                    rvals.append(_BULK_DEFAULT_MARKER)
                    continue
                if (
                    not spec.has_const_db_default
                    or not spec.field.has_db_default()
                    or getattr(raw_val, "expression", None) != spec.field._db_default_expression
                ):
                    return None
                raw_val = resolve_const_db_default(spec)
            try:
                ok, prepped = _prep_upsert_write_scalar(spec, raw_val, conn)
            except ValueError:
                if spec.is_ip and prepare_value is None:
                    return None
                raise
            if not ok and prepare_value is not None:
                ok, prepped = prepare_value(spec, raw_val)
            if not ok:
                return None
            rvals.append(prepped)
        row_values.append(rvals)

    ret_specs = bulk_create_returning_specs(schema, is_with_pk, on_conflict) if can_return else ()
    return _BulkCreatePlan(active_specs, frozenset(mixed_col_indices), ret_specs, row_values)


def iter_bulk_create_statements(
    schema: ModelNativeSchema,
    plan: _BulkCreatePlan,
    conn: Any,
    step: int,
    on_conflict: Any,
    unique_cols: list[str],
    update_cols: list[str],
) -> Iterator[tuple[str, list[Any]]]:
    active_specs, mixed_col_indices, ret_specs, row_values = plan
    qn = conn.ops.quote_name
    table_q = qn(schema.table)
    insert_stmt = conn.ops.insert_statement(on_conflict=on_conflict)
    active_field_objs = [s.field for s in active_specs]
    conflict_suffix = (
        conn.ops.on_conflict_suffix_sql(active_field_objs, on_conflict, update_cols, unique_cols)
        if on_conflict is not None
        else ""
    )
    ret_sql = f" RETURNING {', '.join(qn(s.column) for s in ret_specs)}" if ret_specs else ""
    if (
        conn.vendor == "postgresql"
        and len(row_values) > 1
        and active_specs
        and not mixed_col_indices
        and not any(
            s.is_json or s.is_binary or s.is_pg_array or s.is_pg_range or s.is_pg_hstore
            or s.is_pg_search_vector or s.is_custom_presave_ok
            for s in active_specs
        )
    ):
        sql = compile_pg_unnest_insert(
            schema.table,
            [s.column for s in active_specs],
            _pg_cast_types(active_specs, conn),
            None,
            False,
        )
        if conflict_suffix:
            sql += " " + conflict_suffix
        for start in range(0, len(row_values), step):
            block = row_values[start : start + step]
            yield sql + ret_sql, [list(col) for col in zip(*block)]
        return

    placeholders = _write_placeholders(schema, active_specs)
    sqlite_mixed_sql_by_col: dict[int, str] = {}
    if mixed_col_indices and conn.vendor == "sqlite":
        for ci in mixed_col_indices:
            kind = active_specs[ci].expr_db_default_kind
            if kind == "uuid4":
                sqlite_mixed_sql_by_col[ci] = "UUIDV4()"
            elif kind == "uuid7":
                sqlite_mixed_sql_by_col[ci] = "UUIDV7()"
            elif kind == "json_null":
                sqlite_mixed_sql_by_col[ci] = "'null'"
            else:
                sqlite_mixed_sql_by_col[ci] = _SQLITE_NOW_DEFAULT_SQL

    for start in range(0, len(row_values), step):
        end = min(start + step, len(row_values))
        chunk_rows = row_values[start:end]
        if not active_specs:
            pk_def = conn.ops.pk_default_value()
            cols_sql = qn(schema.pk_column)
            values_sql = ", ".join(f"({pk_def})" for _ in chunk_rows)
            chunk_params: list[Any] = []
        else:
            cols_sql = ", ".join(qn(s.column) for s in active_specs)
            chunk_params = []
            if not mixed_col_indices:
                single_row_ph = f"({', '.join(placeholders)})"
                values_sql = ", ".join([single_row_ph] * len(chunk_rows))
                for rvals in chunk_rows:
                    chunk_params.extend(rvals)
            else:
                row_ph_strs: list[str] = []
                for rvals in chunk_rows:
                    phs: list[str] = []
                    for col_i, val in enumerate(rvals):
                        if val is _BULK_DEFAULT_MARKER:
                            phs.append(
                                "DEFAULT"
                                if conn.vendor == "postgresql"
                                else sqlite_mixed_sql_by_col[col_i]
                            )
                        else:
                            phs.append(placeholders[col_i])
                            chunk_params.append(val)
                    row_ph_strs.append(f"({', '.join(phs)})")
                values_sql = ", ".join(row_ph_strs)

        parts = [f"{insert_stmt} {table_q} ({cols_sql}) VALUES {values_sql}"]
        if conflict_suffix:
            parts.append(conflict_suffix)
        yield " ".join(parts) + ret_sql, chunk_params


def apply_bulk_create_results(
    objs: list[Any],
    db_alias: str,
    is_with_pk: bool,
    ret_specs: tuple[FieldSpec, ...],
    rows: list[Any],
) -> None:
    if ret_specs:
        for obj, row in zip(objs, rows):
            for spec, value in zip(ret_specs, row):
                setattr(obj, spec.attname, value)
            obj._state.adding = False
            obj._state.db = db_alias
    elif is_with_pk:
        for obj in objs:
            obj._state.adding = False
            obj._state.db = db_alias


def execute_bulk_create_returning_group(
    schema: ModelNativeSchema,
    objs: list[Any],
    plan: _BulkCreatePlan,
    conn: Any,
    db_alias: str,
    step: int,
    *,
    is_with_pk: bool,
    on_conflict: Any,
    unique_cols: list[str],
    update_cols: list[str],
) -> None:
    ret_specs = plan.ret_specs
    converted_returned_rows: list[Any] = []
    resolved_convs: list[Any] | None = None
    statements = iter_bulk_create_statements(
        schema, plan, conn, step, on_conflict, unique_cols, update_cols
    )
    with LazyCursor(conn) as lazy_cur:
        for sql_str, chunk_params in statements:
            wire_sql_str = (
                sql_str.replace(_SQLITE_NOW_DEFAULT_SQL, _SQLITE_NOW_DEFAULT_WIRE_SQL)
                if (plan.mixed_col_indices and conn.vendor == "sqlite")
                else sql_str
            )
            if ret_specs:
                wire_ok, wire_rows = try_execute_wire_write_returning(
                    conn, schema, ret_specs, wire_sql_str, chunk_params
                )
                if wire_ok and wire_rows is not None:
                    converted_returned_rows.extend(wire_rows)
                    continue
                cur = lazy_cur.get()
                cur.execute(sql_str, chunk_params)
                if resolved_convs is None:
                    resolved_convs = [resolve_field_converter(schema, s.column, conn) for s in ret_specs]
                for ret_row in cur.fetchall():
                    converted_returned_rows.append(
                        _convert_returning_row(schema, ret_specs, ret_row, conn, resolved_convs)
                    )
            else:
                wire_ok, _ = try_execute_wire_write(conn, wire_sql_str, chunk_params)
                if not wire_ok:
                    cur = lazy_cur.get()
                    cur.execute(sql_str, chunk_params)

    apply_bulk_create_results(objs, db_alias, is_with_pk, ret_specs, converted_returned_rows)


def _pg_cast_types(specs: tuple[FieldSpec, ...] | list[FieldSpec], conn: Any) -> list[str]:
    types: list[str] = []
    for s in specs:
        target = s.field.target_field if s.is_foreign_key else s.field
        raw_ct = target.cast_db_type(conn)
        if "(" in raw_ct and ")" in raw_ct:
            raw_ct = raw_ct[: raw_ct.index("(")] + raw_ct[raw_ct.rindex(")") + 1 :]
        types.append(raw_ct)
    return types


def _resolve_upsert_deferred_specs(
    schema: ModelNativeSchema,
    deferred: tuple[frozenset[str], bool] | None,
) -> tuple[bool, bool, tuple[FieldSpec, ...]]:
    if deferred is None:
        return True, False, schema.concrete_fields
    fields_set, is_defer = deferred
    if not fields_set:
        return True, False, schema.concrete_fields
    for entry in fields_set:
        if "__" in entry:
            return False, False, ()
        if is_defer and entry == "pk" and schema.pk_spec.name != "pk":
            return False, False, ()
        if entry not in schema.fields_by_lookup_name:
            return False, False, ()
    target_attnames = {schema.fields_by_lookup_name[n].attname for n in fields_set}
    pk_atts = {s.attname for s in schema.pk_specs}
    if is_defer:
        selected = tuple(
            s for s in schema.concrete_fields if s.attname in pk_atts or s.attname not in target_attnames
        )
    else:
        selected = tuple(
            s for s in schema.concrete_fields if s.attname in pk_atts or s.attname in target_attnames
        )
    return True, len(selected) < len(schema.concrete_fields), selected


def _has_non_defer_ops(qs: QuerySet, plan: Any) -> bool:
    if plan.is_force_empty():
        return True
    ops = getattr(qs, "_native_ops", _OPS_EMPTY)
    return _has_op_not_in(ops, ("only", "defer"))


def _has_standard_qs_methods(qs: QuerySet, names: tuple[str, ...]) -> bool:
    qs_cls = type(qs)
    if qs_cls is QuerySet:
        return True
    if qs_cls.__name__ == "StocheloQuerySet" and qs_cls.__module__ == "stochelo.queryset":
        return True
    return all(getattr(qs_cls, name) is getattr(QuerySet, name) for name in names)


_FILTER_METHODS = ("filter", "_filter_or_exclude", "_filter_or_exclude_inplace", "_chain", "_clone")
_GET_METHODS = ("get", *_FILTER_METHODS, "order_by", "__getitem__", "__len__", "_fetch_all")
_GET_OR_CREATE_METHODS = ("get_or_create", "create", *_GET_METHODS)
_UPDATE_OR_CREATE_METHODS = ("update_or_create", "select_for_update", *_GET_OR_CREATE_METHODS)
_BULK_UPDATE_METHODS = ("bulk_update", "using", "update", *_FILTER_METHODS)
_EDGE_METHODS = ("_chain", "_clone", "__getitem__", "__iter__", "_fetch_all", "order_by")
_READ_METHODS = {
    "get": _GET_METHODS,
    "first": ("first", *_EDGE_METHODS),
    "last": ("last", "reverse", *_EDGE_METHODS),
    "earliest": ("earliest", "_earliest", *_GET_METHODS),
    "latest": ("latest", "reverse", "_earliest", *_GET_METHODS),
    "in_bulk": ("in_bulk", *_FILTER_METHODS, "__iter__", "_fetch_all"),
}


def _has_standard_read_methods(qs: QuerySet, method: str) -> bool:
    return type(qs) is QuerySet or _has_standard_qs_methods(qs, _READ_METHODS[method])


def _apply_known_related_objects(qs: QuerySet, objs: list[Any]) -> None:
    known_map = getattr(qs, "_known_related_objects", None)
    if not known_map or not objs:
        return
    known = [
        (
            field_obj,
            related_objs,
            tuple(
                field_obj.attname
                if from_field == "self"
                else qs.model._meta.get_field(from_field).attname
                for from_field in field_obj.from_fields
            ),
            operator.attrgetter(
                *[
                    (
                        field_obj.attname
                        if from_field == "self"
                        else qs.model._meta.get_field(from_field).attname
                    )
                    for from_field in field_obj.from_fields
                ]
            ),
        )
        for field_obj, related_objs in known_map.items()
    ]
    for obj in objs:
        obj_dict = obj.__dict__
        for field_obj, rel_objs, rel_attnames, rel_getter in known:
            if field_obj.is_cached(obj):
                continue
            if HAS_FETCH_MODES and any(att not in obj_dict for att in rel_attnames):
                continue
            rel_obj_id = rel_getter(obj)
            try:
                rel_obj = rel_objs[rel_obj_id]
            except KeyError:
                pass
            else:
                setattr(obj, field_obj.name, rel_obj)


def _bulk_update_row_width(pk_count: int, field_count: int) -> int:
    return (pk_count + 1) * field_count + pk_count


def _bulk_update_parameter_limit(conn: Any, async_wire: bool) -> int | None:
    limit = conn.features.max_query_params
    if conn.vendor == "postgresql" and (
        async_wire
        or _is_unified_conn(conn)
        or (conn.settings_dict.get("OPTIONS") or {}).get("server_side_binding") is True
    ):
        return _PG_MAX_BIND_PARAMS if limit is None else min(limit, _PG_MAX_BIND_PARAMS)
    return limit


def _get_bulk_update_batch_size(
    conn: Any,
    size: int,
    row_width: int,
    where_param_count: int,
    *,
    async_wire: bool = False,
) -> int:
    """Budget one key/value pair per CASE and one key per row in the IN list."""
    limit = _bulk_update_parameter_limit(conn, async_wire)
    if limit is None:
        return size
    return min(size, (limit - where_param_count) // row_width)


def _regroup_bulk_updates(
    batches: list[tuple[Any, ...]],
    field_count: int,
    size: int,
    limit: int,
) -> list[tuple[Any, ...]] | None:
    """Keep the first WHEN per prepared key within each Django batch."""
    width = 2 * field_count + 1
    seen = set()
    total = 0
    for params in batches:
        count = len(params) // width
        total += count
        try:
            seen.update(params[-count:])
        except TypeError:
            return None
    if len(seen) == total:
        return batches
    del seen

    def rows() -> Iterator[tuple[Any, ...]]:
        for params in batches:
            count = len(params) // width
            columns = [
                params[start + 1 : start + 2 * count : 2]
                for start in range(0, len(params) - count, 2 * count)
            ]
            yield from zip(params[-count:], *columns)

    result = []
    for batch in batched(rows(), min(size, total)):
        first = {}
        for row in batch:
            first.setdefault(row[0], row)
        for chunk in batched(first.values(), limit):
            values = []
            for col in range(1, field_count + 1):
                for row in chunk:
                    values.extend((row[0], row[col]))
            values.extend(row[0] for row in chunk)
            result.append(tuple(values))
    return result


def _prepare_bulk_update_batches(
    conn: Any,
    objs: list[Any],
    pk_specs: tuple[FieldSpec, ...],
    field_specs: list[FieldSpec],
    backend_batch_size: int,
    batch_size: int | None,
    where_param_count: int,
    *,
    where_is_empty: bool,
    async_wire: bool = False,
    prepare_value: PrepareWriteValue | None = None,
) -> list[tuple[Any, ...]] | None:
    size = min(batch_size, backend_batch_size) if batch_size else backend_batch_size
    row_width = _bulk_update_row_width(len(pk_specs), len(field_specs))
    limit = _get_bulk_update_batch_size(
        conn, size, row_width, where_param_count, async_wire=async_wire
    )
    if limit < 1:
        return None

    field_type_tags = [spec.fast_type_tag for spec in field_specs]
    batches = None
    pk_spec = pk_specs[0]
    if len(pk_specs) == 1 and pk_spec.fast_type_tag and all(field_type_tags):
        batches = extract_bulk_update_batches(
            objs,
            pk_spec.attname,
            pk_spec.fast_type_tag,
            tuple(spec.attname for spec in field_specs),
            field_type_tags,
            limit,
        )
    if batches is None:
        try:
            batches = _extract_bulk_update_batches_rich(
                objs, pk_specs, field_specs, limit, conn, prepare_value
            )
        except (TypeError, ValueError, ValidationError, DataError, OverflowError, struct.error) as exc:
            if async_wire:
                raise
            if size < len(objs):
                return None
            mark_write_error(conn, exc)
            raise
    if (
        batches is not None
        and not where_is_empty
        and conn.vendor == "postgresql"
        and conn.settings_dict["OPTIONS"].get("server_side_binding") is True
    ):
        split = not async_wire and size < len(objs)
        mark_rollback = not async_wire and not split
        try:
            for params in batches:
                count = len(params) // (2 * len(field_specs) + 1)
                for index, spec in enumerate(pk_specs):
                    if spec.is_fast_int:
                        keys = params[-count:]
                        if len(pk_specs) > 1:
                            keys = tuple(key[index] for key in keys)
                        validate_pg_integer_bindings(conn, spec, keys, mark_rollback=mark_rollback)
                for i, spec in enumerate(field_specs):
                    if spec.is_fast_int:
                        start = 2 * i * count
                        validate_pg_integer_bindings(
                            conn, spec, params[start + 1 : start + 2 * count : 2],
                            mark_rollback=mark_rollback,
                        )
        except (DataError, OverflowError, struct.error):
            if split:
                return None
            raise
    if batches is not None and limit < min(size, len(objs)):
        batches = _regroup_bulk_updates(batches, len(field_specs), size, limit)
    if batches is not None and len(pk_specs) > 1:
        return [_expand_bulk_update_keys(params, len(field_specs)) for params in batches]
    return batches


def _expand_bulk_update_keys(params: tuple[Any, ...], field_count: int) -> tuple[Any, ...]:
    """Expand prepared tuple keys after duplicate handling and before binding."""
    count = len(params) // (2 * field_count + 1)
    expanded = []
    for index in range(0, len(params) - count, 2):
        expanded.extend(params[index])
        expanded.append(params[index + 1])
    for key in params[-count:]:
        expanded.extend(key)
    return tuple(expanded)


def _compile_bulk_update_where(
    qs: QuerySet,
    plan: Any,
    schema: ModelNativeSchema,
    conn: Any,
    db_alias: str,
) -> tuple[bool, bool, str, tuple[Any, ...], str | None]:
    sub_dbs = getattr(qs, "_native_subquery_dbs", None)
    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return False, False, "", (), "cross_db_subquery"

    if plan.has_joins():
        is_empty, del_sql, del_params = compile_joined_delete(plan, schema, conn)
    elif not _has_ops(getattr(qs, "_native_ops", _OPS_EMPTY)) and not plan.is_force_empty():
        return True, False, "", (), None
    else:
        is_empty, del_sql, del_params = plan.compile_delete(conn.vendor)
    if is_empty:
        return True, True, "", (), None

    del_prefix = f"DELETE FROM {conn.ops.quote_name(schema.table)}"
    if del_sql == del_prefix:
        return True, False, "", (), None
    where_prefix = f"{del_prefix} WHERE "
    if del_sql.startswith(where_prefix):
        where_expr = del_sql[len(where_prefix) :]
        return True, False, f" AND ({where_expr})", tuple(del_params), None
    return False, False, "", (), "direct_query_access"


def _build_exact_lookup_plan(
    plan: Any,
    schema: ModelNativeSchema,
    filter_terms: tuple[tuple[str, bool], ...],
    filter_params: tuple[Any, ...],
    *,
    is_deferred_active: bool,
    select_refs: tuple[tuple[str | None, str], ...],
    for_update: bool,
) -> Any:
    n_terms = len(filter_terms)
    if n_terms == 0:
        lookup_plan = plan
    elif n_terms == 1:
        col, is_null = filter_terms[0]
        val = None if is_null else filter_params[0]
        lookup_plan = plan.with_simple_eq_filter(None, col, val, False)
    else:
        combined: Any = None
        p_idx = 0
        for col, is_null in filter_terms:
            if is_null:
                atom = NativeFilter.atom(col, "isnull", True, None)
            else:
                atom = NativeFilter.atom(col, "exact", filter_params[p_idx], None)
                p_idx += 1
            combined = atom if combined is None else NativeFilter.combine_and(combined, atom)
        lookup_plan = plan.with_filter(combined, False)
    if is_deferred_active:
        lookup_plan = lookup_plan.with_select_columns(list(select_refs))
    if schema.default_ordering:
        lookup_plan = lookup_plan.with_order_by([])
    lookup_plan = lookup_plan.with_slice(0, MAX_GET_RESULTS)
    if for_update:
        lookup_plan = lookup_plan.with_for_update(False, False, False, [])
    return lookup_plan


def _build_upsert_lookup_plan(
    qs: QuerySet,
    plan: Any,
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
    conn: Any,
    db_alias: str,
    *,
    force_for_update: bool,
    select_refs: tuple[tuple[str | None, str], ...] | None = None,
    in_async_transaction: bool = False,
) -> tuple[bool, bool, Any, str | None]:
    if PROHIBITED_FILTER_KWARGS.intersection(kwargs):
        return False, False, None, "unsupported_filter_or_value"

    lookup = qs
    lookup_plan = plan
    if kwargs:
        _, materialized = materialize_filter_args_kwargs((), kwargs)
        if materialized is not kwargs:
            kwargs.update(materialized)
        lookup = qs.filter(**kwargs)
        lookup_plan = getattr(lookup, "_native_plan", None)
        if (
            lookup_plan is None
            or has_non_shadow_query(lookup)
            or getattr(lookup, "_native_has_outer_ref", False)
            or getattr(lookup, "_deferred_filter", None) is not None
        ):
            return False, False, None, "unsupported_filter_or_value"

    if lookup._native_raw_sqls:
        from stochelo.patch import _references_joined_table

        if _references_joined_table(lookup):
            return False, False, None, "has_joins_or_relations"

    sub_dbs = getattr(lookup, "_native_subquery_dbs", ())

    if sub_dbs and any(sdb != db_alias for sdb in sub_dbs):
        return False, False, None, "cross_db_subquery"

    lookup_plan = (
        lookup_plan.with_order_by([])
        .with_select_columns(list(select_refs) if select_refs is not None else list(schema.select_refs))
        .with_slice(0, MAX_GET_RESULTS)
    )

    if lookup_plan.is_known_empty():
        return True, True, None, None

    for_update_spec = (
        (False, False, (), False)
        if force_for_update
        else getattr(qs, "_native_for_update", None)
    )
    if for_update_spec is not None and conn.features.has_select_for_update:
        from stochelo.patch import _needs_inherited_lock_compiler

        if _needs_inherited_lock_compiler(lookup, for_exists=False):
            return False, False, None, "has_joins_or_relations"
        fu_nowait, fu_skip, fu_of, fu_nokey = for_update_spec
        of_join_keys: list[str | None] = []
        for name in fu_of:
            if name == "self":
                of_join_keys.append(None)
            else:
                return False, False, None, "has_joins_or_relations"
        if not force_for_update and not in_async_transaction and conn.get_autocommit():
            raise TransactionManagementError(
                "select_for_update cannot be used outside of a transaction."
            )
        lookup_plan = lookup_plan.with_for_update(fu_nowait, fu_skip, fu_nokey, of_join_keys)

    return True, False, lookup_plan, None


def _execute_upsert_lookup(
    conn: Any,
    schema: ModelNativeSchema,
    write_meta: _ModelWriteMeta,
    db_alias: str,
    *,
    is_pk_fast: bool,
    pk_val: Any,
    lookup_plan: Any,
    used_fast_lookup: bool,
    select_cols: tuple[str, ...],
    filter_terms: tuple[tuple[str, bool], ...] | None,
    filter_params: tuple[Any, ...] | None,
    use_for_update: bool,
    hydrate_specs: tuple[FieldSpec, ...] | None,
    fetch_mode: Any = None,
) -> list[Any]:
    if is_pk_fast:
        wire_ok, wire_objs = try_execute_wire_get_pk(
            conn,
            schema,
            pk_val,
            db_alias,
            selected_specs=hydrate_specs,
            fetch_mode=fetch_mode,
        )
        if wire_ok and wire_objs is not None:
            return wire_objs
    elif lookup_plan is not None:
        wire_ok, wire_objs = try_execute_wire_plan_models(
            conn,
            schema,
            db_alias,
            lookup_plan,
            selected_specs=hydrate_specs,
            fetch_mode=fetch_mode,
        )
        if wire_ok and wire_objs is not None:
            return wire_objs

    if used_fast_lookup and filter_terms is not None and filter_params is not None:
        sql_sel = _get_exact_lookup_sql(
            schema.table, select_cols, filter_terms, MAX_GET_RESULTS, use_for_update
        )
        raw_params = filter_params
    else:
        is_empty, sql_sel, raw_params = lookup_plan.compile_select(conn.vendor)
        if is_empty:
            return []

    wire_ok, wire_objs = try_execute_wire_model_select(
        conn,
        schema,
        db_alias,
        sql_sel,
        raw_params,
        selected_specs=hydrate_specs,
        fetch_mode=fetch_mode,
    )
    if wire_ok and wire_objs is not None:
        return wire_objs
    with conn.cursor() as cursor:
        cursor.execute(sql_sel, resolve_db_params(raw_params, conn))
        rows = cursor.fetchall()
    if not rows:
        return []
    return _hydrate_fetched_rows(
        schema,
        write_meta,
        db_alias,
        conn,
        rows,
        selected_specs=hydrate_specs,
        fetch_mode=fetch_mode,
    )


def get_bulk_identity_queryset(qs: QuerySet) -> QuerySet:
    """Keep resolved filters and bind internal batch lookups to the model key."""
    if "pk" not in qs._native_annotations and (
        qs._query is None or "pk" not in qs._query.annotations
    ):
        return qs
    grouped = qs._native_group_by or (qs._query is not None and qs._query.group_by is not None)
    if qs._fields is None and (not grouped or qs.query.count_active_tables() <= 1):
        return qs.alias(pk=models.F(qs.model._meta.pk.attname))
    target = qs._clone()
    query = qs.query.clone()
    key = qs.model._meta.pk.get_col(query.get_initial_alias())
    if query.group_by is not None:
        if query.order_by:
            query.order_by = tuple(expr for expr, _ in query.get_compiler(using=qs.db).get_order_by())
            query.standard_ordering = True
        if "pk" in query.annotation_select:
            columns = query.annotations["pk"].get_group_by_cols()
            if columns:
                groups = (key,) if query.group_by is True else query.group_by
                query.group_by = (*groups, *columns)
        if query.count_active_tables() > 1:
            query._stochelo_fallback_reason = "has_joins_or_relations"
    query.add_annotation(key, "pk", select=False)
    target.query = query
    return target


def prepare_bulk_identity(
    qs: QuerySet, objs: tuple[Any, ...], fields: list[models.Field],
) -> tuple[QuerySet, tuple[Any, ...]]:
    target = get_bulk_identity_queryset(qs)
    if target is qs:
        return qs, objs
    qs._for_write = True
    return target, prepare_bulk_expressions(objs, fields, qs.query.clone())


def prepare_bulk_expressions(
    objs: tuple[Any, ...], fields: list[models.Field], source: Any = None,
) -> tuple[Any, ...]:
    """Keep one-shot lookup inputs available for every batch and compilation pass."""
    materialized: dict[int, Any] = {}
    prepared = None
    for index, obj in enumerate(objs):
        item = obj
        for field in fields:
            expr = obj.__dict__.get(field.attname)
            if not hasattr(expr, "resolve_expression"):
                continue
            value = materialized.get(id(expr))
            if value is None:
                value, changed = materialize_expr_in_iterables(expr)
                if changed:
                    materialized[id(expr)] = value
                elif source is None:
                    continue
            if source is not None:
                value = value.resolve_expression(source, allow_joins=False, for_save=True)
            if item is obj:
                if prepared is None:
                    prepared = list(objs)
                item = prepared[index] = copy.copy(obj)
            setattr(item, field.attname, value)
    return objs if prepared is None else tuple(prepared)


def _extra_bulk_update_params(
    compiler: Any, objs: tuple[Any, ...], fields: list[models.Field],
) -> int:
    """Count extra parameters in the row with the largest set of assigned expressions."""
    extra = 0
    for obj in objs:
        row_extra = 0
        for field in fields:
            value = obj.__dict__.get(field.attname)
            if not hasattr(value, "resolve_expression"):
                continue
            resolved = value.resolve_expression(compiler.query, allow_joins=False, for_save=True)
            try:
                _, params = compiler.compile(resolved)
            except (EmptyResultSet, FullResultSet):
                continue
            row_extra += max(0, len(params) - 1)
        extra = max(extra, row_extra)
    return extra


class _WindowBulkGroup(NamedTuple):
    start: int
    stop: int
    queries: list[QuerySet]


def get_window_bulk_queries(
    qs: QuerySet, objs: tuple[Any, ...], fields: list[models.Field], batch_size: int | None,
    *, async_wire: bool = False,
) -> tuple[QuerySet, int, list[_WindowBulkGroup]] | None:
    """Read all ranks before writing, keeping each parameter-limited split inside its Django batch."""
    plan = qs._native_plan
    if plan is not None and not plan.has_qualify():
        return None
    if plan is None and qs._query is None:
        return None
    query = qs.query
    if not query.where.contains_over_clause:
        return None
    if has_native_join_filter(qs):
        query = with_native_join_guards(query)
    scoped = with_write_subquery(query, qs.db)
    if scoped is query:
        return None
    qs._for_write = True
    target = qs._clone()
    target._db = qs.db
    scoped._stochelo_fallback_reason = "window_bulk_update" if async_wire else "has_annotations_or_expressions"
    target.query = scoped

    opts = qs.model._meta
    conn = connections[target.db]
    key_width = len(opts.pk_fields)
    compiler = scoped.get_compiler(connection=conn)
    width = _bulk_update_row_width(key_width, len(fields))
    if _bulk_update_parameter_limit(conn, async_wire) is not None:
        width += _extra_bulk_update_params(compiler, objs, fields)
    maximum = conn.ops.bulk_batch_size([opts.pk, opts.pk, *fields], objs)
    step = max(1, min(batch_size or maximum, maximum))
    try:
        _, params = compiler.compile(scoped.where)
    except (EmptyResultSet, FullResultSet):
        params = ()
    direct = _get_bulk_update_batch_size(
        conn, len(objs), width, len(params), async_wire=async_wire,
    )
    if direct >= len(objs) and step >= len(objs):
        return target, step, []
    key_limit = _get_bulk_update_batch_size(
        conn, len(objs), key_width, len(params), async_wire=async_wire,
    )
    key_limit = max(1, key_limit)
    limit = _get_bulk_update_batch_size(
        conn, len(objs), width + key_width, 0, async_wire=async_wire,
    )
    limit = max(1, limit)
    span = max(1, limit // step) * step
    column = opts.pk.get_col(scoped.get_initial_alias())
    selections = []
    for offset in range(0, len(objs), span):
        end = min(offset + span, len(objs))
        for start in range(offset, end, limit):
            stop = min(start + limit, end)
            keys = [obj.pk for obj in objs[start:stop]]
            queries = [
                target.filter(pk__in=keys[i : i + key_limit]).order_by().values_list(column, flat=True)
                for i in range(0, len(keys), key_limit)
            ]
            selections.append(_WindowBulkGroup(start, stop, queries))
    target.query.clear_where()
    return target, step, selections


def iter_window_bulk_batches(
    target: QuerySet, step: int, groups: list[_WindowBulkGroup], eligible: list[list[Any]],
) -> Iterator[tuple[int, int, QuerySet]]:
    """Keep the first match per database key, resetting at the next Django batch."""
    seen = set()
    for group, keys in zip(groups, eligible, strict=True):
        if group.start % step:
            keys = [key for key in keys if key not in seen]
        else:
            seen.clear()
        if group.stop % step and group is not groups[-1]:
            seen.update(keys)
        selected = target.filter(pk__in=keys)
        for start in range(group.start, group.stop, step):
            yield start, min(start + step, group.stop), selected


def native_bulk_update(
    qs: QuerySet,
    objs: Any,
    fields: Any,
    batch_size: int | None,
    orig_bulk_update: Any,
) -> int:
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")
    if not fields:
        raise ValueError("Field names must be given to bulk_update().")
    objs_tuple = tuple(objs)
    if not all(obj._is_pk_set() for obj in objs_tuple):
        raise ValueError("All bulk_update() objects must have a primary key set.")

    opts = qs.model._meta
    field_objs = [opts.get_field(name) for name in fields]
    if any(not f.concrete for f in field_objs):
        raise ValueError("bulk_update() can only be used with concrete fields.")
    all_pk_fields = set(opts.pk_fields)
    for parent in opts.all_parents:
        all_pk_fields.update(parent._meta.pk_fields)
    if any(f in all_pk_fields for f in field_objs):
        raise ValueError("bulk_update() cannot be used with primary key fields.")

    if not objs_tuple:
        record_native_execution(empty_short_circuit=True)
        return 0

    qs, objs_tuple = prepare_bulk_identity(qs, objs_tuple, field_objs)

    def _fallback(reason: str) -> int:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            names = [f.name for f in field_objs]
            prepared = prepare_bulk_expressions(objs_tuple, field_objs)
            window = get_window_bulk_queries(qs, prepared, field_objs, batch_size)
            if window is None:
                return orig_bulk_update(qs, prepared, names, batch_size=batch_size)
            target, step, selections = window
            if not selections:
                return orig_bulk_update(target, prepared, names, batch_size=batch_size)
            with transaction.atomic(using=target.db, savepoint=False):
                eligible = [[key for rows in group.queries for key in rows] for group in selections]
                affected = 0
                for start, stop, selected in iter_window_bulk_batches(target, step, selections, eligible):
                    affected += orig_bulk_update(selected, prepared[start:stop], names, batch_size=batch_size)
                return affected

    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)

    plan = getattr(qs, "_native_plan", None)
    schema: ModelNativeSchema | None = getattr(qs, "_native_schema", None)
    if schema is None:
        schema = get_native_schema(qs.model)
    if schema is None or schema.is_mti:
        return _fallback("model_inheritance_or_proxy")

    if (
        plan is None
        or has_non_shadow_query(qs)
        or getattr(qs, "_native_combinator_plan", None) is not None
        or getattr(qs, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(qs, "_native_annotations", None)
        or getattr(qs, "_native_filtered_relations", None)
        or getattr(qs, "_native_has_outer_ref", False)
    ):
        return _fallback("direct_query_access")
    if not _has_standard_qs_methods(qs, _BULK_UPDATE_METHODS):
        return _fallback("custom_queryset_method")

    if any(
        not (spec.fast_type_tag or spec.is_rich or spec.is_custom_presave_ok)
        for spec in schema.pk_specs
    ):
        return _fallback("unsupported_filter_or_value")

    field_specs: list[FieldSpec] = []
    seen_attnames: set[str] = set()
    for f in field_objs:
        if getattr(f, "generated", False) or has_custom_save_preparation(f):
            return _fallback("custom_field_presave_or_default")
        spec = schema.fields_by_lookup_name.get(f.attname)
        if spec is None or (
            spec.fast_type_tag == 0 and not spec.is_rich and not spec.is_custom_presave_ok
        ):
            return _fallback("unsupported_filter_or_value")
        if spec.attname not in seen_attnames:
            seen_attnames.add(spec.attname)
            field_specs.append(spec)

    model_cls = qs.model
    objs_list = list(objs_tuple)
    for obj in objs_list:
        if type(obj) is not model_cls:
            return _fallback("unsupported_filter_or_value")

    qs._for_write = True
    db_alias = qs.db
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        return _fallback(connection_reason)

    prepare_related_fields_for_bulk(
        objs_list,
        schema,
        "bulk_update",
        field_specs=field_specs,
        field_objs=field_objs,
    )

    from stochelo.patch import _prepare_function_plan

    plan = _prepare_function_plan(plan, conn, for_write=True)
    ok_where, where_is_empty, extra_where_sql, extra_where_params, where_reason = (
        _compile_bulk_update_where(qs, plan, schema, conn, db_alias)
    )
    if not ok_where:
        return _fallback(where_reason or "direct_query_access")

    max_batch_size = conn.ops.bulk_batch_size([opts.pk, opts.pk, *field_objs], objs_tuple)
    batches_params = _prepare_bulk_update_batches(
        conn, objs_list, schema.pk_specs, field_specs, max_batch_size, batch_size, len(extra_where_params),
        where_is_empty=where_is_empty,
    )
    if batches_params is None:
        return _fallback("unsupported_filter_or_value")

    if where_is_empty:
        record_native_execution(empty_short_circuit=True)
        return 0

    field_columns = [spec.column for spec in field_specs]
    extra_pk_cols = [spec.column for spec in schema.pk_specs[1:]] or None
    row_width = _bulk_update_row_width(len(schema.pk_specs), len(field_specs))
    pg_cast = None
    if conn.vendor == "postgresql":
        pg_cast = [spec.field.cast_db_type(conn) for spec in field_specs]
        if any(not t for t in pg_cast):
            return _fallback("unsupported_filter_or_value")
    sql_by_chunk_len: dict[int, str] = {}

    rows_updated = 0
    with transaction.atomic(using=db_alias, savepoint=False):
        with LazyCursor(conn) as lazy_cur:
            for batch_params in batches_params:
                chunk_len = len(batch_params) // row_width
                sql_str = sql_by_chunk_len.get(chunk_len)
                if sql_str is None:
                    sql_str = compile_bulk_update(
                        schema.table,
                        schema.pk_column,
                        field_columns,
                        chunk_len,
                        pg_cast,
                        extra_pk_cols,
                    )
                    if extra_where_sql:
                        sql_str = f"{sql_str}{extra_where_sql}"
                    sql_by_chunk_len[chunk_len] = sql_str
                exec_params = (
                    batch_params + extra_where_params if extra_where_params else batch_params
                )
                wire_ok, wire_res = try_execute_wire_write(conn, sql_str, exec_params)
                if wire_ok and wire_res is not None:
                    if wire_res[0] and wire_res[0] > 0:
                        rows_updated += int(wire_res[0])
                else:
                    cur = lazy_cur.get()
                    if extra_where_params:
                        resolved = resolve_db_params(extra_where_params, conn)
                        if resolved is not extra_where_params:
                            exec_params = batch_params + resolved
                    cur.execute(sql_str, exec_params)
                    if cur.rowcount and cur.rowcount > 0:
                        rows_updated += int(cur.rowcount)

    record_native_execution(empty_short_circuit=False)
    return rows_updated


def _upsert_returns_supplied_pk(schema: ModelNativeSchema, on_conflict: OnConflict | None) -> bool:
    return (
        django.VERSION >= (6, 1)
        and on_conflict == OnConflict.UPDATE
        and schema.pk_spec.field.db_returning
    )


def native_bulk_create_with_conflicts(
    qs: QuerySet,
    objs: Any,
    *,
    batch_size: int | None,
    ignore_conflicts: bool,
    update_conflicts: bool,
    update_fields: Any,
    unique_fields: Any,
    orig_bulk_create: Any,
) -> list[Any]:
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")

    for parent in qs.model._meta.all_parents:
        if parent._meta.concrete_model is not qs.model._meta.concrete_model:
            raise ValueError("Can't bulk create a multi-table inherited model")

    if not objs:
        return objs

    opts = qs.model._meta
    unique_fields = tuple(unique_fields) if unique_fields else None
    resolved_unique_fields = (
        [opts.get_field(opts.pk.name if name == "pk" else name) for name in unique_fields]
        if unique_fields
        else None
    )
    update_fields = tuple(update_fields) if update_fields else None
    resolved_update_fields = (
        [opts.get_field(name) for name in update_fields]
        if update_fields
        else None
    )

    on_conflict = qs._check_bulk_create_options(
        ignore_conflicts,
        update_conflicts,
        resolved_update_fields,
        resolved_unique_fields,
    )

    objs_list = list(objs)
    if not objs_list:
        return objs_list

    def _fallback(reason: str) -> list[Any]:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            return orig_bulk_create(
                qs,
                objs_list,
                batch_size=batch_size,
                ignore_conflicts=ignore_conflicts,
                update_conflicts=update_conflicts,
                update_fields=update_fields,
                unique_fields=unique_fields,
            )

    schema = get_write_schema(getattr(qs, "_native_schema", None) or get_native_schema(qs.model))
    if schema is None or schema.is_mti:
        return _fallback("model_inheritance_or_proxy")
    if schema.is_composite_pk:
        return _fallback("unsupported_write_option")

    ok_bulk, reason = can_native_bulk_create(schema)
    if not ok_bulk:
        return _fallback(reason or "custom_field_presave_or_default")

    qs._for_write = True
    db_alias = qs.db
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        return _fallback(connection_reason)

    if needs_django_integer_binding(conn, schema, objs_list):
        return _fallback("unsupported_filter_or_value")

    can_return = bool(conn.features.can_return_rows_from_bulk_insert)
    if on_conflict is None and not can_return:
        return _fallback("unsupported_vendor")

    model_cls = qs.model
    pk_attname = schema.pk_spec.attname

    for obj in objs_list:
        if type(obj) is not model_cls:
            return _fallback("unsupported_filter_or_value")

    objs_with_pk, objs_without_pk = prepare_bulk_create_groups(objs_list, schema)

    if objs_without_pk and not schema.insert_columns_without_pk and not schema.generated_fields:
        return _fallback("unsupported_write_option")

    step_with_pk, step_without_pk, split = bulk_create_batch_steps(
        conn, schema, objs_with_pk, objs_without_pk, batch_size
    )
    if schema.file_fields:
        if split and any(kwargs_has_uncommitted_file(schema, obj.__dict__) for obj in objs_list):
            return _fallback("uncommitted_file")
        for obj in objs_list:
            commit_uncommitted_file_fields(obj, schema.file_fields, add=True)

    has_non_unnest_field = any(
        s.is_json
        or s.is_binary
        or s.is_pg_array
        or s.is_pg_range
        or s.is_pg_hstore
        or s.is_pg_search_vector
        or s.is_generated
        or s.is_custom_presave_ok
        for s in schema.concrete_fields
    )
    use_pg_unnest = conn.vendor == "postgresql" and not has_non_unnest_field

    want_returning_with_pk = can_return and _upsert_returns_supplied_pk(schema, on_conflict)
    want_returning_without_pk = (
        can_return and (on_conflict is None or on_conflict == OnConflict.UPDATE)
    )
    returning_plan_with = None
    params_with_pk = None
    if objs_with_pk:
        if schema.pg_write_casts or schema.allowed_db_returning_field_objs:
            returning_plan_with = prepare_bulk_create_returning_group(
                schema,
                objs_with_pk,
                schema.insert_fields_with_pk,
                conn,
                is_with_pk=True,
                on_conflict=on_conflict,
                can_return=can_return,
            )
            if returning_plan_with is None:
                return _fallback("unsupported_filter_or_value")
        else:
            want_columnar = use_pg_unnest and len(objs_with_pk) > 1
            if schema.all_fields_with_pk_fast:
                extractor = extract_bulk_insert_columnar if want_columnar else extract_bulk_insert_params
                params_with_pk = extractor(
                    objs_with_pk,
                    schema.insert_attnames_with_pk,
                    list(schema.insert_type_tags_with_pk),
                    False,
                )
            if params_with_pk is None and schema.all_fields_with_pk_rich_ok:
                params_with_pk = prepare_bulk_create_rich_params(
                    objs_with_pk,
                    schema.insert_fields_with_pk,
                    conn,
                    columnar=want_columnar,
                    check_empty_fields_cache=False,
                )
            if params_with_pk is None and schema.all_fields_with_pk_rich_ok:
                params_with_pk = _prepare_bulk_create_extended_params(
                    objs_with_pk,
                    schema.insert_fields_with_pk,
                    conn,
                    columnar=want_columnar,
                )
            if params_with_pk is None:
                return _fallback("unsupported_filter_or_value")

    returning_plan_without = None
    params_without_pk = None
    if objs_without_pk:
        if schema.pg_write_casts or schema.allowed_db_returning_field_objs:
            returning_plan_without = prepare_bulk_create_returning_group(
                schema,
                objs_without_pk,
                schema.insert_fields_without_pk,
                conn,
                is_with_pk=False,
                on_conflict=on_conflict,
                can_return=can_return,
            )
            if returning_plan_without is None:
                return _fallback("unsupported_filter_or_value")
        else:
            want_columnar = use_pg_unnest and len(objs_without_pk) > 1
            if schema.all_fields_without_pk_fast:
                extractor = extract_bulk_insert_columnar if want_columnar else extract_bulk_insert_params
                params_without_pk = extractor(
                    objs_without_pk,
                    schema.insert_attnames_without_pk,
                    list(schema.insert_type_tags_without_pk),
                    False,
                )
            if params_without_pk is None and schema.all_fields_without_pk_rich_ok:
                params_without_pk = prepare_bulk_create_rich_params(
                    objs_without_pk,
                    schema.insert_fields_without_pk,
                    conn,
                    columnar=want_columnar,
                    check_empty_fields_cache=False,
                )
            if params_without_pk is None and schema.all_fields_without_pk_rich_ok:
                params_without_pk = _prepare_bulk_create_extended_params(
                    objs_without_pk,
                    schema.insert_fields_without_pk,
                    conn,
                    columnar=want_columnar,
                )
            if params_without_pk is None:
                return _fallback("unsupported_filter_or_value")

    if on_conflict == OnConflict.IGNORE:
        conflict_mode = "sqlite_ignore" if conn.vendor == "sqlite" else "ignore"
    else:
        conflict_mode = "update" if on_conflict == OnConflict.UPDATE else ""
    unique_cols = [f.column for f in resolved_unique_fields] if resolved_unique_fields else []
    update_cols = [f.column for f in resolved_update_fields] if resolved_update_fields else []

    outer_ctx = (
        transaction.atomic(using=db_alias, savepoint=False)
        if split
        else nullcontext()
    )

    with outer_ctx:
        if objs_with_pk and returning_plan_with is not None:
            execute_bulk_create_returning_group(
                schema,
                objs_with_pk,
                returning_plan_with,
                conn,
                db_alias,
                step_with_pk,
                is_with_pk=True,
                on_conflict=on_conflict,
                unique_cols=unique_cols,
                update_cols=update_cols,
            )
        elif objs_with_pk and params_with_pk is not None:
            cols = list(schema.insert_columns_with_pk)
            col_count = len(cols)
            ret_col = schema.pk_column if want_returning_with_pk else None
            columnar_with = use_pg_unnest and len(objs_with_pk) > 1
            unnest_sql = (
                compile_pg_unnest_upsert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_with_pk, conn),
                    conflict_mode,
                    unique_cols,
                    update_cols,
                    ret_col,
                )
                if columnar_with
                else None
            )
            returned_with_pk = [] if want_returning_with_pk else None
            with LazyCursor(conn) as lazy_cur:
                for start in range(0, len(objs_with_pk), step_with_pk):
                    end = min(start + step_with_pk, len(objs_with_pk))
                    chunk_len = end - start
                    if columnar_with and unnest_sql is not None:
                        exec_sql = unnest_sql
                        chunk_params = (
                            params_with_pk
                            if (start == 0 and end == len(objs_with_pk))
                            else tuple(col_arr[start:end] for col_arr in params_with_pk)
                        )
                    else:
                        exec_sql = compile_upsert(
                            schema.table,
                            cols,
                            chunk_len,
                            conflict_mode,
                            unique_cols,
                            update_cols,
                            ret_col,
                        )
                        chunk_params = params_with_pk[start * col_count : end * col_count]
                    if returned_with_pk is not None:
                        wire_ok, wire_rows = try_execute_wire_write_returning(
                            conn, schema, (schema.pk_spec,), exec_sql, chunk_params
                        )
                        if wire_ok and wire_rows is not None:
                            returned_with_pk.extend(wire_rows)
                        else:
                            cur = lazy_cur.get()
                            cur.execute(exec_sql, chunk_params)
                            returned_with_pk.extend(cur.fetchall())
                        continue
                    wire_ok, _ = try_execute_wire_write(conn, exec_sql, chunk_params)
                    if not wire_ok:
                        cur = lazy_cur.get()
                        cur.execute(exec_sql, chunk_params)
            finalize_bulk_insert_objs(objs_with_pk, pk_attname, db_alias, returned_with_pk)

        if objs_without_pk and returning_plan_without is not None:
            execute_bulk_create_returning_group(
                schema,
                objs_without_pk,
                returning_plan_without,
                conn,
                db_alias,
                step_without_pk,
                is_with_pk=False,
                on_conflict=on_conflict,
                unique_cols=unique_cols,
                update_cols=update_cols,
            )
        elif objs_without_pk and params_without_pk is not None:
            cols = list(schema.insert_columns_without_pk)
            col_count = len(cols)
            ret_col = schema.pk_column if want_returning_without_pk else None
            columnar_without = use_pg_unnest and len(objs_without_pk) > 1
            unnest_sql = (
                compile_pg_unnest_upsert(
                    schema.table,
                    cols,
                    _pg_cast_types(schema.insert_fields_without_pk, conn),
                    conflict_mode,
                    unique_cols,
                    update_cols,
                    ret_col,
                )
                if columnar_without
                else None
            )
            returned_rows: list[Any] = []
            ret_pk_specs = (schema.pk_spec,)
            with LazyCursor(conn) as lazy_cur:
                for start in range(0, len(objs_without_pk), step_without_pk):
                    end = min(start + step_without_pk, len(objs_without_pk))
                    chunk_len = end - start
                    if columnar_without and unnest_sql is not None:
                        exec_sql = unnest_sql
                        chunk_params = (
                            params_without_pk
                            if (start == 0 and end == len(objs_without_pk))
                            else tuple(col_arr[start:end] for col_arr in params_without_pk)
                        )
                    else:
                        exec_sql = compile_upsert(
                            schema.table,
                            cols,
                            chunk_len,
                            conflict_mode,
                            unique_cols,
                            update_cols,
                            ret_col,
                        )
                        chunk_params = params_without_pk[start * col_count : end * col_count]
                    if want_returning_without_pk:
                        wire_ok, wire_rows = try_execute_wire_write_returning(
                            conn, schema, ret_pk_specs, exec_sql, chunk_params
                        )
                        if wire_ok and wire_rows is not None:
                            returned_rows.extend(wire_rows)
                            continue
                        cur = lazy_cur.get()
                        cur.execute(exec_sql, chunk_params)
                        returned_rows.extend(cur.fetchall())
                    else:
                        wire_ok, _ = try_execute_wire_write(conn, exec_sql, chunk_params)
                        if not wire_ok:
                            cur = lazy_cur.get()
                            cur.execute(exec_sql, chunk_params)
            if want_returning_without_pk:
                finalize_bulk_insert_objs(objs_without_pk, pk_attname, db_alias, returned_rows)

    record_native_execution(empty_short_circuit=False)
    return objs_list


def _prepare_exact_lookup_kwargs(
    schema: ModelNativeSchema,
    kwargs: dict[str, Any],
) -> tuple[bool, tuple[tuple[str, bool], ...] | None, tuple[Any, ...] | None]:
    if PROHIBITED_FILTER_KWARGS.intersection(kwargs):
        return False, None, None
    terms: list[tuple[str, bool]] = []
    params: list[Any] = []
    seen_cols: set[str] = set()

    for key, val in kwargs.items():
        if "__" in key:
            return False, None, None
        if schema.is_composite_pk and key == "pk":
            if not isinstance(val, (tuple, list)) or len(val) != len(schema.pk_specs):
                return False, None, None
            for pks, pk_v in zip(schema.pk_specs, val):
                if pks.column in seen_cols or not _lookup_class_is_standard(pks.field, "exact"):
                    return False, None, None
                seen_cols.add(pks.column)
                if pk_v is None:
                    terms.append((pks.column, True))
                    continue
                ok_p, prepped_p = _prep_scalar_value(pks, pk_v, "exact")
                if not ok_p:
                    return False, None, None
                terms.append((pks.column, False))
                params.append(prepped_p)
            continue
        spec = schema.fields_by_lookup_name.get(key)
        if spec is None or spec.column in seen_cols:
            return False, None, None
        seen_cols.add(spec.column)

        if spec.is_json:
            if spec.field.get_lookup("exact") is not JSONExact:
                return False, None, None
            if is_json_null(val):
                val = None
            elif isinstance(val, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
                return False, None, None
            target = spec.field.target_field if spec.is_foreign_key else spec.field
            if target.encoder is None and not _is_valid_json_value(val):
                return False, None, None
            terms.append((spec.column, False))
            params.append(DeferredDbPrep(target, val, "exact", for_save=False))
            continue

        if not _lookup_class_is_standard(spec.field, "exact"):
            return False, None, None

        if spec.is_foreign_key and key == spec.name:
            if val is None:
                terms.append((spec.column, True))
                continue
            fk = spec.field
            if not isinstance(val, fk.related_model):
                return False, None, None
            pk_val = getattr(val, fk.target_field.attname)
            if pk_val is None:
                return False, None, None
            ok, prepped = _prep_scalar_value(spec, pk_val, "exact")
            if not ok:
                return False, None, None
            terms.append((spec.column, False))
            params.append(prepped)
            continue

        if val is None:
            terms.append((spec.column, True))
            continue

        ok, prepped = _prep_scalar_value(spec, val, "exact")
        if not ok:
            return False, None, None
        terms.append((spec.column, False))
        params.append(prepped)

    return True, tuple(terms), tuple(params)


def _hydrate_fetched_rows(
    schema: ModelNativeSchema,
    write_meta: _ModelWriteMeta,
    db_alias: str,
    conn: Any,
    rows: list[tuple[Any, ...]],
    selected_specs: tuple[FieldSpec, ...] | None = None,
    fetch_mode: Any = None,
) -> list[Any]:
    if selected_specs is None:
        attnames = schema.attnames
        if write_meta.all_fields_fast:
            bool_mask = (
                list(write_meta.sqlite_bool_mask)
                if conn.vendor == "sqlite"
                else list(write_meta.pg_bool_mask)
            )
        else:
            bool_mask_t, converters = resolve_colref_converters(schema, schema.select_refs, {}, conn)
            bool_mask = list(bool_mask_t)
            if converters:
                rows = apply_row_converters(rows, converters, conn)
    else:
        attnames = tuple(s.attname for s in selected_specs)
        if all(s.fast_type_tag != 0 for s in selected_specs):
            bool_mask = (
                [s.is_boolean for s in selected_specs]
                if conn.vendor == "sqlite"
                else [False] * len(selected_specs)
            )
        else:
            refs = tuple((s.parent_join_key, s.column) for s in selected_specs)
            bool_mask_t, converters = resolve_colref_converters(schema, refs, {}, conn)
            bool_mask = list(bool_mask_t)
            if converters:
                rows = apply_row_converters(rows, converters, conn)
    if can_hydrate_model_natively(schema):
        res = hydrate_models(
            schema.model,
            ModelState,
            db_alias,
            attnames,
            bool_mask,
            rows,
        )
        apply_fetch_mode_to_models(res, fetch_mode)
        return res
    return hydrate_models_from_db(
        schema.model,
        db_alias,
        attnames,
        bool_mask,
        rows,
        fetch_mode=fetch_mode,
    )


def _execute_native_insert(
    schema: ModelNativeSchema,
    db_alias: str,
    conn: Any,
    db_params: tuple[Any, ...],
    all_values: tuple[Any, ...],
    fields_cache: dict[str, Any] | None,
    include_pk: bool,
    omitted_entries: tuple[tuple[int, FieldSpec], ...] = (),
) -> Any:
    returning_pk = (not include_pk) and schema.pk_is_auto

    if schema.allowed_db_returning_field_objs:
        base_specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        omitted_attnames = {s.attname for _, s in omitted_entries}
        active_specs = tuple(s for s in base_specs if s.attname not in omitted_attnames)
        returned_pairs = _execute_insert_returning(schema, conn, active_specs, db_params)
        values_list = list(all_values)
        for spec, value in returned_pairs:
            values_list[schema.col_index_by_column[spec.column]] = value
        final_values = tuple(values_list)
    else:
        specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        validate_pg_write_bindings(conn, specs, db_params)
        sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
        wire_ok, wire_res = try_execute_wire_write(
            conn, sql_str, db_params, returning_single=returning_pk
        )
        if wire_ok and wire_res is not None:
            if returning_pk:
                _, ret_val = wire_res
                if ret_val is None:
                    raise RuntimeError("INSERT RETURNING did not return generated primary key")
                values_list = list(all_values)
                values_list[schema.pk_index] = ret_val
                final_values = tuple(values_list)
            else:
                final_values = all_values
        else:
            with conn.cursor() as cursor:
                cursor.execute(sql_str, resolve_db_params(db_params, conn))
                if returning_pk:
                    row = cursor.fetchone()
                    if row is None:
                        raise RuntimeError("INSERT RETURNING did not return generated primary key")
                    values_list = list(all_values)
                    values_list[schema.pk_index] = row[0]
                    final_values = tuple(values_list)
                else:
                    final_values = all_values

    instance = hydrate_single_model(
        schema.model,
        ModelState,
        db_alias,
        schema.attnames,
        final_values,
        fields_cache if fields_cache else None,
    )
    if fields_cache:
        for fk_name, rel_obj in fields_cache.items():
            if rel_obj is not None:
                fk_spec = schema.forward_fks_by_name.get(fk_name)
                if fk_spec is not None and fk_spec.reverse_cache_name is not None:
                    rel_obj._state.fields_cache[fk_spec.reverse_cache_name] = instance
    return instance


def _raise_multiple_objects(model: type[models.Model], count: int) -> None:
    returned_desc = count if count < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise model.MultipleObjectsReturned(
        f"get() returned more than one {model._meta.object_name} -- "
        f"it returned {returned_desc}!"
    )


def _create_instance_for_upsert(
    qs: QuerySet,
    schema: ModelNativeSchema,
    resolved: dict[str, Any],
    db_alias: str,
    conn: Any,
    orig_create: Any,
    orig_model_save: Any,
    *,
    has_custom_save: bool,
) -> Any:
    cls = qs.model
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    init_required = requires_model_init(schema, resolved, db_alias)
    if not init_required and can_fast_direct_create(schema) and not (
        schema.file_fields and kwargs_has_uncommitted_file(schema, resolved)
    ):
        fast_res = try_fast_create_instance_and_params(
            schema, resolved, db_alias, conn, extract_params=True, adding=False
        )
        if fast_res is not None:
            instance, db_params, include_pk, reverse_o2o = fast_res
            assert db_params is not None
            returning_pk = (not include_pk) and schema.pk_is_auto
            specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
            validate_pg_write_bindings(conn, specs, db_params)
            sql_str = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk
            wire_ok, wire_res = try_execute_wire_write(
                conn, sql_str, db_params, returning_single=returning_pk
            )
            if wire_ok and wire_res is not None:
                if returning_pk:
                    _, ret_val = wire_res
                    if ret_val is None:
                        raise RuntimeError("INSERT RETURNING did not return generated primary key")
                    instance.__dict__[schema.pk_spec.attname] = ret_val
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_str, resolve_db_params(db_params, conn))
                    if returning_pk:
                        row = cursor.fetchone()
                        if row is None:
                            raise RuntimeError(
                                "INSERT RETURNING did not return generated primary key"
                            )
                        instance.__dict__[schema.pk_spec.attname] = row[0]
            if reverse_o2o:
                for rel_obj, rev_name in reverse_o2o:
                    rel_obj._state.fields_cache[rev_name] = instance
            record_native_execution(empty_short_circuit=False)
            if not concrete_cls._meta.auto_created and post_save.has_listeners(cls):
                post_save.send(
                    sender=cls,
                    instance=instance,
                    created=True,
                    update_fields=None,
                    raw=False,
                    using=db_alias,
                )
            if HAS_FETCH_MODES:
                instance._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
            return instance

        (
            ok_payload,
            db_params,
            all_values,
            fields_cache,
            include_pk,
            omitted_entries,
            payload_reason,
        ) = prepare_create_payload(schema, resolved)
        if (
            not ok_payload
            or db_params is None
            or all_values is None
            or (schema.allowed_db_returning_field_objs and not conn.features.can_return_columns_from_insert)
        ):
            record_fallback_execution(payload_reason or "unsupported_filter_or_value")
            with suppress_nested_fallback_telemetry():
                return orig_create(qs, **resolved)
        instance = _execute_native_insert(
            schema,
            db_alias,
            conn,
            db_params,
            all_values,
            fields_cache,
            include_pk,
            omitted_entries,
        )
        record_native_execution(empty_short_circuit=False)
        if not concrete_cls._meta.auto_created and post_save.has_listeners(cls):
            post_save.send(
                sender=cls,
                instance=instance,
                created=True,
                update_fields=None,
                raw=False,
                using=db_alias,
            )
        if HAS_FETCH_MODES:
            instance._state.fetch_mode = getattr(qs, "_fetch_mode", DEFAULT_FETCH_MODE)
        return instance

    reverse_o2o = frozenset(resolved).intersection(cls._meta._reverse_one_to_one_field_names)
    if reverse_o2o:
        raise ValueError(
            "The following fields do not exist in this model: %s" % ", ".join(reverse_o2o)
        )
    obj = None
    if not init_required and can_hydrate_model_natively(schema):
        fast_inst = try_fast_create_instance_and_params(
            schema, resolved, db_alias, conn, extract_params=False, adding=True
        )
        if fast_inst is not None:
            obj, _, _, rev_o2o_entries = fast_inst
            if rev_o2o_entries:
                for rel_obj, rev_name in rev_o2o_entries:
                    rel_obj._state.fields_cache[rev_name] = obj
    if obj is None:
        obj = cls(**resolved)
    if has_custom_save:
        obj.save(force_insert=True, using=db_alias)
    else:
        native_model_save(
            obj,
            force_insert=True,
            force_update=False,
            using=db_alias,
            update_fields=None,
            orig_save=orig_model_save,
        )
    return obj


def native_get_or_create(
    qs: QuerySet,
    defaults: dict[str, Any] | None,
    orig_get_or_create: Any,
    orig_create: Any,
    kwargs: dict[str, Any],
    orig_model_save: Any = models.Model.save,
    model_save_patched: bool = True,
) -> tuple[Any, bool]:
    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)

    plan = getattr(qs, "_native_plan", None)
    schema = get_write_schema(getattr(qs, "_native_schema", None))

    def _fallback(reason: str) -> tuple[Any, bool]:
        if not _is_nested_fallback():
            record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            return orig_get_or_create(qs, defaults=defaults, **kwargs)

    if (
        plan is None
        or schema is None
        or schema.is_mti
        or has_non_shadow_query(qs)
        or getattr(qs, "_native_combinator_plan", None) is not None
    ):
        return _fallback(
            "model_inheritance_or_proxy"
            if schema is not None and schema.is_mti
            else (getattr(qs, "_native_fallback_reason", None) or "direct_query_access")
        )

    if (
        getattr(qs, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or has_set_returning_default(qs)
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(qs, "_native_annotations", None)
        or getattr(qs, "_native_filtered_relations", None)
        or getattr(qs, "_native_has_outer_ref", False)
        or getattr(qs, "_native_select_related", ())
        or getattr(qs, "_prefetch_related_lookups", ())
        or qs._iterable_class is not ModelIterable
        or qs._fields is not None
    ):
        return _fallback("direct_query_access")
    if not _has_standard_qs_methods(qs, _GET_OR_CREATE_METHODS):
        return _fallback("custom_queryset_method")

    ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
        schema, getattr(qs, "_native_deferred", None)
    )
    if not ok_def:
        qs._for_write = True
        fb_qs = qs._clone()
        _ = fb_qs.query
        record_fallback_execution("direct_query_access")
        with suppress_nested_fallback_telemetry():
            return orig_get_or_create(fb_qs, defaults=defaults, **kwargs)

    ok_create, create_reason = can_native_create(schema)
    if not ok_create:
        return _fallback(create_reason or "custom_save_or_init")

    cls = qs.model
    has_custom_save = cls.save is not models.Model.save
    if has_custom_save and not model_save_patched:
        return _fallback("custom_save_or_init")

    qs._for_write = True
    db_alias = qs.db
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        return _fallback(connection_reason)

    select_cols = tuple(s.column for s in selected_specs) if is_deferred_active else schema.columns
    select_refs = (
        tuple((s.parent_join_key, s.column) for s in selected_specs)
        if is_deferred_active
        else schema.select_refs
    )
    hydrate_specs = selected_specs if is_deferred_active else None

    has_qs_ops = _has_non_defer_ops(qs, plan)
    for_update_spec = getattr(qs, "_native_for_update", None)
    lookup_is_empty = False
    used_fast_lookup = False
    is_pk_fast = False
    pk_fast_val: Any = None
    lookup_plan: Any = None
    filter_terms: tuple[tuple[str, bool], ...] | None = None
    filter_params: tuple[Any, ...] | None = None

    if not has_qs_ops and for_update_spec is None:
        ok_lookup, filter_terms, filter_params = _prepare_exact_lookup_kwargs(schema, kwargs)
        if ok_lookup and filter_terms is not None and filter_params is not None:
            used_fast_lookup = True
            if (
                not schema.is_composite_pk
                and len(filter_terms) == 1
                and filter_terms[0][0] == schema.pk_column
            ):
                is_pk_fast = True
                pk_fast_val = None if filter_terms[0][1] else filter_params[0]
            elif is_direct_driver_enabled():
                lookup_plan = _build_exact_lookup_plan(
                    plan,
                    schema,
                    filter_terms,
                    filter_params,
                    is_deferred_active=is_deferred_active,
                    select_refs=select_refs,
                    for_update=False,
                )

    if not used_fast_lookup:
        ok_plan, lookup_is_empty, lookup_plan, lookup_reason = _build_upsert_lookup_plan(
            qs,
            plan,
            schema,
            kwargs,
            conn,
            db_alias,
            force_for_update=False,
            select_refs=select_refs,
        )
        if not ok_plan:
            return _fallback(lookup_reason or "unsupported_filter_or_value")

    write_meta = _get_write_meta(schema)
    qs_fetch_mode = getattr(qs, "_fetch_mode", None) if HAS_FETCH_MODES else None
    if lookup_is_empty:
        hydrated: list[Any] = []
    else:
        hydrated = _execute_upsert_lookup(
            conn,
            schema,
            write_meta,
            db_alias,
            is_pk_fast=is_pk_fast,
            pk_val=pk_fast_val,
            lookup_plan=lookup_plan,
            used_fast_lookup=used_fast_lookup,
            select_cols=select_cols,
            filter_terms=filter_terms,
            filter_params=filter_params,
            use_for_update=False,
            hydrate_specs=hydrate_specs,
            fetch_mode=qs_fetch_mode,
        )

    if len(hydrated) == 1:
        _apply_known_related_objects(qs, hydrated)
        record_native_execution(empty_short_circuit=False)
        return hydrated[0], False
    if len(hydrated) > 1:
        _raise_multiple_objects(qs.model, len(hydrated))

    params = qs._extract_model_params(defaults, **kwargs)
    try:
        with transaction.atomic(using=db_alias):
            resolved = dict(resolve_callables(params))
            instance = _create_instance_for_upsert(
                qs,
                schema,
                resolved,
                db_alias,
                conn,
                orig_create,
                orig_model_save,
                has_custom_save=has_custom_save,
            )
            return instance, True
    except IntegrityError:
        if lookup_is_empty:
            raise
        retry_objs = _execute_upsert_lookup(
            conn,
            schema,
            write_meta,
            db_alias,
            is_pk_fast=is_pk_fast,
            pk_val=pk_fast_val,
            lookup_plan=lookup_plan,
            used_fast_lookup=used_fast_lookup,
            select_cols=select_cols,
            filter_terms=filter_terms,
            filter_params=filter_params,
            use_for_update=False,
            hydrate_specs=hydrate_specs,
            fetch_mode=qs_fetch_mode,
        )
        if len(retry_objs) == 1:
            _apply_known_related_objects(qs, retry_objs)
            record_native_execution(empty_short_circuit=False)
            return retry_objs[0], False
        if len(retry_objs) > 1:
            _raise_multiple_objects(qs.model, len(retry_objs))
        raise


def native_update_or_create(
    qs: QuerySet,
    defaults: dict[str, Any] | None,
    create_defaults: dict[str, Any] | None,
    orig_update_or_create: Any,
    orig_create: Any,
    orig_model_save: Any,
    kwargs: dict[str, Any],
    model_save_patched: bool = True,
) -> tuple[Any, bool]:
    update_defaults = defaults or {}
    effective_create_defaults = update_defaults if create_defaults is None else create_defaults

    if (
        getattr(qs, "_deferred_filter", None) is not None
        and getattr(qs, "_native_plan", None) is not None
        and drop_valid_tracked_query(qs)
    ):
        _neg, _f_args, _f_kwargs = qs._deferred_filter
        qs._deferred_filter = None
        qs._filter_or_exclude_inplace(_neg, _f_args, _f_kwargs)

    plan = getattr(qs, "_native_plan", None)
    schema = get_write_schema(getattr(qs, "_native_schema", None))

    def _fallback(reason: str) -> tuple[Any, bool]:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            return orig_update_or_create(
                qs, defaults=defaults, create_defaults=create_defaults, **kwargs
            )

    if (
        plan is None
        or schema is None
        or schema.is_mti
        or has_non_shadow_query(qs)
        or getattr(qs, "_native_combinator_plan", None) is not None
    ):
        return _fallback(
            "model_inheritance_or_proxy"
            if schema is not None and schema.is_mti
            else (getattr(qs, "_native_fallback_reason", None) or "direct_query_access")
        )

    if (
        getattr(qs, "_deferred_filter", None) is not None
        or plan.has_joins()
        or plan.has_group_by()
        or has_set_returning_default(qs)
        or plan.is_sliced()
        or plan.is_distinct()
        or plan.has_distinct_on()
        or getattr(qs, "_native_annotations", None)
        or getattr(qs, "_native_filtered_relations", None)
        or getattr(qs, "_native_has_outer_ref", False)
        or getattr(qs, "_native_select_related", ())
        or getattr(qs, "_prefetch_related_lookups", ())
        or qs._iterable_class is not ModelIterable
        or qs._fields is not None
    ):
        return _fallback("direct_query_access")
    if not _has_standard_qs_methods(qs, _UPDATE_OR_CREATE_METHODS):
        return _fallback("custom_queryset_method")

    ok_def, is_deferred_active, selected_specs = _resolve_upsert_deferred_specs(
        schema, getattr(qs, "_native_deferred", None)
    )
    if not ok_def:
        qs._for_write = True
        fb_qs = qs._clone()
        _ = fb_qs.query
        record_fallback_execution("direct_query_access")
        with suppress_nested_fallback_telemetry():
            return orig_update_or_create(
                fb_qs, defaults=defaults, create_defaults=create_defaults, **kwargs
            )

    ok_create, create_reason = can_native_create(schema)
    if not ok_create:
        return _fallback(create_reason or "custom_save_or_init")

    cls = qs.model
    concrete_cls = cls._meta.concrete_model if cls._meta.proxy else cls
    has_custom_save = cls.save is not models.Model.save
    if has_custom_save and not model_save_patched:
        return _fallback("custom_save_or_init")

    write_meta = _get_write_meta(schema)
    if (
        not has_standard_save_internals(cls)
        or not is_standard_base_manager(concrete_cls)
        or cls._meta.select_on_save
        or concrete_cls._meta.select_on_save
        or not write_meta.standard_returning_fields
    ):
        return _fallback("custom_save_or_init")

    concrete_non_pk_names = qs.model._meta._non_pk_concrete_field_names
    if update_defaults and not concrete_non_pk_names.issuperset(update_defaults):
        return _fallback("unsupported_write_option")

    qs._for_write = True
    db_alias = qs.db
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        return _fallback(connection_reason)

    select_cols = tuple(s.column for s in selected_specs) if is_deferred_active else schema.columns
    select_refs = (
        tuple((s.parent_join_key, s.column) for s in selected_specs)
        if is_deferred_active
        else schema.select_refs
    )
    hydrate_specs = selected_specs if is_deferred_active else None

    use_for_update = bool(conn.features.has_select_for_update)
    has_qs_ops = _has_non_defer_ops(qs, plan)
    lookup_is_empty = False
    used_fast_lookup = False
    is_pk_fast = False
    pk_fast_val: Any = None
    lookup_plan: Any = None
    filter_terms: tuple[tuple[str, bool], ...] | None = None
    filter_params: tuple[Any, ...] | None = None

    if not has_qs_ops:
        ok_lookup, filter_terms, filter_params = _prepare_exact_lookup_kwargs(schema, kwargs)
        if ok_lookup and filter_terms is not None and filter_params is not None:
            used_fast_lookup = True
            if (
                not schema.is_composite_pk
                and not use_for_update
                and len(filter_terms) == 1
                and filter_terms[0][0] == schema.pk_column
            ):
                is_pk_fast = True
                pk_fast_val = None if filter_terms[0][1] else filter_params[0]
            elif is_direct_driver_enabled():
                lookup_plan = _build_exact_lookup_plan(
                    plan,
                    schema,
                    filter_terms,
                    filter_params,
                    is_deferred_active=is_deferred_active,
                    select_refs=select_refs,
                    for_update=use_for_update,
                )

    if not used_fast_lookup:
        ok_plan, lookup_is_empty, lookup_plan, lookup_reason = _build_upsert_lookup_plan(
            qs,
            plan,
            schema,
            kwargs,
            conn,
            db_alias,
            force_for_update=use_for_update,
            select_refs=select_refs,
        )
        if not ok_plan:
            return _fallback(lookup_reason or "unsupported_filter_or_value")

    uoc_fetch_mode = getattr(qs, "_fetch_mode", None) if HAS_FETCH_MODES else None
    with transaction.atomic(using=db_alias):
        if lookup_is_empty:
            hydrated_uoc: list[Any] = []
        else:
            hydrated_uoc = _execute_upsert_lookup(
                conn,
                schema,
                write_meta,
                db_alias,
                is_pk_fast=is_pk_fast,
                pk_val=pk_fast_val,
                lookup_plan=lookup_plan,
                used_fast_lookup=used_fast_lookup,
                select_cols=select_cols,
                filter_terms=filter_terms,
                filter_params=filter_params,
                use_for_update=use_for_update,
                hydrate_specs=hydrate_specs,
                fetch_mode=uoc_fetch_mode,
            )

        obj = None
        if len(hydrated_uoc) == 1:
            _apply_known_related_objects(qs, hydrated_uoc)
            obj = hydrated_uoc[0]
        elif len(hydrated_uoc) > 1:
            _raise_multiple_objects(qs.model, len(hydrated_uoc))

        if obj is None:
            params = qs._extract_model_params(effective_create_defaults, **kwargs)
            try:
                with transaction.atomic(using=db_alias):
                    resolved = dict(resolve_callables(params))
                    instance = _create_instance_for_upsert(
                        qs,
                        schema,
                        resolved,
                        db_alias,
                        conn,
                        orig_create,
                        orig_model_save,
                        has_custom_save=has_custom_save,
                    )
                    return instance, True
            except IntegrityError:
                if lookup_is_empty:
                    raise
                retry_uoc_objs = _execute_upsert_lookup(
                    conn,
                    schema,
                    write_meta,
                    db_alias,
                    is_pk_fast=is_pk_fast,
                    pk_val=pk_fast_val,
                    lookup_plan=lookup_plan,
                    used_fast_lookup=used_fast_lookup,
                    select_cols=select_cols,
                    filter_terms=filter_terms,
                    filter_params=filter_params,
                    use_for_update=use_for_update,
                    hydrate_specs=hydrate_specs,
                    fetch_mode=uoc_fetch_mode,
                )
                if len(retry_uoc_objs) == 1:
                    _apply_known_related_objects(qs, retry_uoc_objs)
                    obj = retry_uoc_objs[0]
                elif len(retry_uoc_objs) > 1:
                    _raise_multiple_objects(qs.model, len(retry_uoc_objs))
                else:
                    raise

        send_signals = not concrete_cls._meta.auto_created
        need_save_delegation = has_custom_save or (
            send_signals and (pre_save.has_listeners(cls) or post_save.has_listeners(cls))
        )
        if need_save_delegation:
            for k, v in resolve_callables(update_defaults):
                setattr(obj, k, v)
            uoc_update_fields = set(update_defaults)
            if write_meta.extra_uoc_update_fields:
                uoc_update_fields.update(write_meta.extra_uoc_update_fields)
            if has_custom_save:
                obj.save(using=db_alias, update_fields=uoc_update_fields)
            else:
                native_model_save(
                    obj,
                    force_insert=False,
                    force_update=False,
                    using=db_alias,
                    update_fields=uoc_update_fields,
                    orig_save=orig_model_save,
                )
            return obj, False

        if not update_defaults and not write_meta.extra_uoc_specs:
            record_native_execution(empty_short_circuit=False)
            return obj, False

        for k, v in resolve_callables(update_defaults):
            setattr(obj, k, v)

        uoc_names = set(update_defaults)
        if write_meta.extra_uoc_update_fields:
            uoc_names.update(write_meta.extra_uoc_update_fields)
        update_specs: list[FieldSpec] = [
            s
            for s in write_meta.non_pk_fields
            if s.name in uoc_names or s.attname in uoc_names
        ]
        for spec in update_specs:
            if spec.auto_now:
                setattr(obj, spec.attname, compute_auto_now_value(spec))

        if not update_specs:
            record_native_execution(empty_short_circuit=False)
            return obj, False

        if (schema.has_foreign_keys or write_meta.has_private_relations) and obj._state.fields_cache:
            obj._prepare_related_fields_for_save(operation_name="save")

        if schema.file_fields:
            commit_uncommitted_file_fields(obj, update_specs, add=False)

        pk_count = len(schema.pk_specs)
        upd_specs_all = tuple(update_specs) + schema.pk_specs
        upd_attnames = tuple(s.attname for s in upd_specs_all)
        upd_tags = [s.fast_type_tag for s in upd_specs_all]
        pending_uoc_defaults: list[tuple[str, Any]] = []
        upd_params = _extract_instance_params_any(
            obj,
            upd_specs_all,
            upd_attnames,
            upd_tags,
            conn,
            all_fast=all(t != 0 for t in upd_tags),
            load_deferred=True,
            pending_defaults=pending_uoc_defaults,
        )
        if upd_params is None or any(p is None for p in upd_params[-pk_count:]):
            record_fallback_execution("unsupported_filter_or_value")
            with suppress_nested_fallback_telemetry():
                orig_model_save(obj, using=db_alias, update_fields=uoc_names)
            return obj, False

        gen_ret_specs: tuple[FieldSpec, ...] = ()
        if schema.generated_fields and conn.features.can_return_rows_from_update:
            upd_field_objs = frozenset(s.field for s in update_specs)
            gen_ret_specs = tuple(
                s
                for s in schema.generated_fields
                if s.field.referenced_fields.intersection(upd_field_objs)
            )
        upd_cols = tuple(s.column for s in update_specs)
        if schema.is_composite_pk or gen_ret_specs or schema.pg_write_casts:
            sql_upd = compile_multi_pk_update(
                schema.table,
                [s.column for s in schema.pk_specs],
                list(upd_cols),
                [s.column for s in gen_ret_specs],
                pg_casts=schema.pg_write_casts,
            )
        else:
            sql_upd = _get_pk_update_sql(schema.table, schema.pk_column, upd_cols)

        validate_pg_write_bindings(conn, update_specs, upd_params)
        gen_returned_vals: list[tuple[FieldSpec, Any]] = []
        if gen_ret_specs:
            wire_ok, wire_rows = try_execute_wire_write_returning(
                conn, schema, gen_ret_specs, sql_upd, upd_params
            )
            if wire_ok and wire_rows is not None:
                if not wire_rows:
                    raise obj.NotUpdated("Save with update_fields did not affect any rows.")
                gen_returned_vals = list(zip(gen_ret_specs, wire_rows[0]))
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_upd, upd_params)
                    ret_row = cursor.fetchone()
                if ret_row is None:
                    raise obj.NotUpdated("Save with update_fields did not affect any rows.")
                conv_vals = _convert_returning_row(schema, gen_ret_specs, ret_row, conn)
                gen_returned_vals = list(zip(gen_ret_specs, conv_vals))
        else:
            wire_ok, wire_res = try_execute_wire_write(
                conn, sql_upd, upd_params, returning_single=False
            )
            if wire_ok and wire_res is not None:
                if not (wire_res[0] and wire_res[0] > 0):
                    raise obj.NotUpdated("Save with update_fields did not affect any rows.")
            else:
                with conn.cursor() as cursor:
                    cursor.execute(sql_upd, upd_params)
                    if not (cursor.rowcount and cursor.rowcount > 0):
                        raise obj.NotUpdated("Save with update_fields did not affect any rows.")

        for att, val in pending_uoc_defaults:
            obj.__dict__[att] = val
        for rspec, rval in gen_returned_vals:
            obj.__dict__[rspec.attname] = rval
        if schema.generated_fields and not conn.features.can_return_rows_from_update:
            upd_field_objs_clear = frozenset(s.field for s in update_specs)
            for gspec in schema.generated_fields:
                if gspec.field.referenced_fields.intersection(upd_field_objs_clear):
                    obj.__dict__.pop(gspec.attname, None)
        obj._state.db = db_alias
        obj._state.adding = False
        record_native_execution(empty_short_circuit=False)
        return obj, False


def _raise_not_updated(instance: models.Model, using: str, force_update: bool) -> None:
    with transaction.mark_for_rollback_on_error(using=using):
        if force_update:
            raise instance.NotUpdated("Forced update did not affect any rows.")
        raise instance.NotUpdated("Save with update_fields did not affect any rows.")


def native_model_save(
    instance: models.Model,
    *,
    force_insert: Any,
    force_update: bool,
    using: str | None,
    update_fields: Any,
    orig_save: Any,
) -> None:
    if _is_nested_fallback():
        return orig_save(
            instance,
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    origin = instance.__class__
    concrete_cls = origin._meta.concrete_model if origin._meta.proxy else origin

    def _fallback(reason: str, *, resolved_update_fields: Any = update_fields) -> None:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            orig_save(
                instance,
                force_insert=force_insert,
                force_update=force_update,
                using=using,
                update_fields=resolved_update_fields,
            )

    schema = get_write_schema(get_native_schema(origin))
    if schema is None or schema.is_mti:
        return _fallback("model_inheritance_or_proxy")

    if not schema.standard_insert_fields:
        return _fallback("custom_field_presave_or_default")

    write_meta = _get_write_meta(schema)
    if not has_standard_save_internals(origin) or not write_meta.standard_returning_fields:
        return _fallback("custom_save_or_init")

    std_update_base_mgr = is_standard_base_manager(concrete_cls)
    if not std_update_base_mgr and not is_standard_insert_base_manager(concrete_cls):
        return _fallback("custom_save_or_init")

    if write_meta.select_on_save:
        return _fallback("unsupported_write_option")

    if type(force_insert) is not bool:
        return _fallback("unsupported_write_option")

    if (schema.has_foreign_keys or write_meta.has_private_relations) and instance._state.fields_cache:
        instance._prepare_related_fields_for_save(operation_name="save")

    if using:
        db_alias = using
    elif not router.routers:
        db_alias = instance._state.db or DEFAULT_DB_ALIAS
    else:
        db_alias = router.db_for_write(origin, instance=instance)
    if force_insert and (force_update or update_fields):
        raise ValueError("Cannot force both insert and updating in model saving.")

    pk_attname = schema.pk_spec.attname
    if update_fields is not None and not update_fields:
        record_native_execution(empty_short_circuit=True)
        return

    conn = connections[db_alias]
    vendor = conn.vendor
    if (connection_reason := native_connection_fallback(conn, write_schema=schema)) is not None:
        update_fields_set_fb: frozenset[str] | None = (
            frozenset(update_fields) if update_fields is not None else None
        )
        return _fallback(connection_reason, resolved_update_fields=update_fields_set_fb)

    send_signals = not write_meta.auto_created
    has_pre_save = bool(pre_save.receivers) and send_signals and pre_save.has_listeners(origin)
    has_post_save = bool(post_save.receivers) and send_signals and post_save.has_listeners(origin)
    fast_save_meta = get_fast_save_meta(schema) if not schema.file_fields else None

    if fast_save_meta is not None and not has_pre_save:
        if schema.has_tz_sensitive_field:
            wrapped = _OBJ_GETATTR(settings, "_wrapped")
            use_tz = bool(wrapped.USE_TZ) if wrapped is not _EMPTY_SETTING else bool(settings.USE_TZ)
        else:
            use_tz = False
        inst_dict = instance.__dict__
        pk_val = inst_dict.get(pk_attname)
        if pk_val is None and not (schema.pk_is_auto and not write_meta.pk_has_default):
            auto_pk = concrete_cls._meta.pk.get_pk_value_on_save(instance)
            if auto_pk is not None:
                setattr(instance, pk_attname, auto_pk)
                pk_val = inst_dict.get(pk_attname)
        pk_set = instance._is_pk_set() if isinstance(pk_val, DatabaseDefault) else pk_val is not None
        effective_force_insert = force_insert or (
            not force_update and instance._state.adding and write_meta.pk_has_default
        )

        if pk_set and not effective_force_insert and std_update_base_mgr:
            uf_ok = update_fields is None or type(update_fields) in (list, tuple, set, frozenset)
            if uf_ok:
                uf_post_set: frozenset[str] | None = (
                    frozenset(update_fields)
                    if (update_fields is not None and has_post_save)
                    else None
                )
                uf_arg = uf_post_set if uf_post_set is not None else update_fields
                try:
                    fast_upd = fast_save_meta.extract_save_update_params_fast(
                        instance,
                        uf_arg,
                        vendor,
                        timezone.now if schema.auto_now_fields else None,
                        datetime.date.today if schema.auto_now_fields else None,
                        _current_time if schema.auto_now_fields else None,
                        use_tz,
                        conn,
                    )
                    if fast_upd is not None:
                        sql_upd, upd_params, _ = fast_upd
                        wire_ok, wire_res = try_execute_wire_write(
                            conn, sql_upd, upd_params, returning_single=False
                        )
                        if wire_ok and wire_res is not None:
                            updated = bool(wire_res[0] and wire_res[0] > 0)
                        else:
                            with conn.cursor() as cursor:
                                cursor.execute(sql_upd, upd_params)
                                updated = bool(cursor.rowcount and cursor.rowcount > 0)
                except Exception as exc:
                    mark_write_error(conn, exc)
                    raise
                if fast_upd is not None:
                    if updated:
                        instance._state.db = db_alias
                        instance._state.adding = False
                        record_native_execution()
                        if has_post_save:
                            post_save.send(
                                sender=origin,
                                instance=instance,
                                created=False,
                                update_fields=uf_post_set,
                                raw=False,
                                using=db_alias,
                            )
                        return
                    if force_update or update_fields is not None:
                        _raise_not_updated(instance, db_alias, force_update)
                    effective_force_insert = force_insert = True

        if (not pk_set or effective_force_insert) and not force_update and update_fields is None:
            include_pk = pk_set or (not schema.pk_is_auto)
            returning_pk = (not include_pk) and schema.pk_is_auto
            try:
                fast_ins = fast_save_meta.extract_save_insert_params_fast(
                    instance,
                    include_pk,
                    vendor,
                    timezone.now if schema.auto_now_or_add_fields else None,
                    datetime.date.today if schema.auto_now_or_add_fields else None,
                    _current_time if schema.auto_now_or_add_fields else None,
                    use_tz,
                    conn,
                )
                if fast_ins is not None:
                    sql_ins, ins_params, _ = fast_ins
                    specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
                    if schema.allowed_db_returning_field_objs:
                        for spec, value in _execute_insert_returning(schema, conn, specs, ins_params):
                            setattr(instance, spec.attname, value)
                    else:
                        validate_pg_write_bindings(conn, specs, ins_params)
                        wire_ok, wire_res = try_execute_wire_write(
                            conn, sql_ins, ins_params, returning_single=returning_pk
                        )
                        if wire_ok and wire_res is not None:
                            if returning_pk:
                                _, ret_val = wire_res
                                if ret_val is None:
                                    raise RuntimeError(
                                        "INSERT RETURNING did not return generated primary key"
                                    )
                                inst_dict[pk_attname] = ret_val
                        else:
                            with conn.cursor() as cursor:
                                cursor.execute(sql_ins, ins_params)
                                if returning_pk:
                                    row = cursor.fetchone()
                                    if row is None:
                                        raise RuntimeError(
                                            "INSERT RETURNING did not return generated primary key"
                                        )
                                    inst_dict[pk_attname] = row[0]
            except Exception as exc:
                mark_write_error(conn, exc)
                raise
            if fast_ins is not None:
                instance._state.db = db_alias
                instance._state.adding = False
                record_native_execution()
                if has_post_save:
                    post_save.send(
                        sender=origin,
                        instance=instance,
                        created=True,
                        update_fields=None,
                        raw=False,
                        using=db_alias,
                    )
                return

    update_fields_set: frozenset[str] | None = None
    if update_fields is not None:
        update_fields_set = frozenset(update_fields)
        if not update_fields_set:
            raise AssertionError
        not_updatable = update_fields_set.difference(origin._meta._non_pk_concrete_field_names)
        if not_updatable:
            raise ValueError(
                "The following fields do not exist in this model, are m2m "
                "fields, primary keys, or are non-concrete fields: %s"
                % ", ".join(not_updatable)
            )
    else:
        inst_dict = instance.__dict__
        if not force_insert and db_alias == instance._state.db and instance._is_pk_set():
            deferred_fields = [s.attname for s in write_meta.non_pk_fields if s.attname not in inst_dict]
            if deferred_fields:
                deferred_set = set(deferred_fields)
                loaded_fields = [
                    s.attname for s in write_meta.non_pk_fields if s.attname not in deferred_set
                ]
                if loaded_fields:
                    update_fields_set = frozenset(loaded_fields)

    if not std_update_base_mgr:
        pre_pk_set = instance._is_pk_set()
        pre_eff_force_insert = force_insert or (
            not force_update and instance._state.adding and write_meta.pk_has_default
        )
        if pre_pk_set and not pre_eff_force_insert:
            return _fallback("custom_save_or_init", resolved_update_fields=update_fields_set)

    if has_pre_save:
        pre_save.send(
            sender=origin,
            instance=instance,
            raw=False,
            using=db_alias,
            update_fields=update_fields_set,
        )

    def _fallback_after_pre_save(reason: str) -> None:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            with transaction.mark_for_rollback_on_error(using=db_alias):
                fb_updated = instance._save_table(
                    False,
                    concrete_cls,
                    force_insert,
                    force_update,
                    db_alias,
                    update_fields_set,
                )
        instance._state.db = db_alias
        instance._state.adding = False
        if send_signals and post_save.has_listeners(origin):
            post_save.send(
                sender=origin,
                instance=instance,
                created=(not fb_updated),
                update_fields=update_fields_set,
                raw=False,
                using=db_alias,
            )

    pk_set = instance._is_pk_set()
    pk_field = concrete_cls._meta.pk
    if not pk_set and not isinstance(instance.__dict__.get(pk_field.attname), DatabaseDefault):
        auto_pk = pk_field.get_pk_value_on_save(instance)
        if auto_pk is not None:
            setattr(instance, pk_field.attname, auto_pk)
            pk_set = instance._is_pk_set()

    if not pk_set and (force_update or update_fields_set):
        with transaction.mark_for_rollback_on_error(using=db_alias):
            raise ValueError("Cannot force an update in save() with no primary key.")

    effective_force_insert = force_insert
    if (
        not effective_force_insert
        and not force_update
        and instance._state.adding
        and write_meta.pk_has_default
    ):
        effective_force_insert = True

    updated = False
    if pk_set and not effective_force_insert:
        if not std_update_base_mgr:
            return _fallback_after_pre_save("custom_save_or_init")
        pk_count = len(schema.pk_specs)
        gen_ret_specs: tuple[FieldSpec, ...] = ()
        if update_fields_set is not None:
            plan_cache = write_meta.update_fields_plan_cache
            cached_plan = None if (schema.generated_fields or schema.is_composite_pk) else plan_cache.get(update_fields_set)
            if cached_plan is not None:
                upd_specs, upd_attnames, upd_tags, sql_upd, upd_all_fast = cached_plan
                target_specs_t = upd_specs[:-pk_count]
            else:
                target_specs = [
                    s
                    for s in write_meta.non_pk_fields
                    if s.name in update_fields_set or s.attname in update_fields_set
                ]
                if not target_specs:
                    return _fallback_after_pre_save("unsupported_write_option")
                target_specs_t = tuple(target_specs)
                upd_specs = target_specs_t + schema.pk_specs
                upd_attnames = tuple(s.attname for s in upd_specs)
                upd_tags = [s.fast_type_tag for s in upd_specs]
                upd_all_fast = all(t != 0 for t in upd_tags)
                if schema.generated_fields and conn.features.can_return_rows_from_update:
                    upd_field_objs = frozenset(s.field for s in target_specs_t)
                    gen_ret_specs = tuple(
                        s
                        for s in schema.generated_fields
                        if s.field.referenced_fields.intersection(upd_field_objs)
                    )
                if schema.is_composite_pk or gen_ret_specs or schema.pg_write_casts:
                    sql_upd = compile_multi_pk_update(
                        schema.table,
                        [s.column for s in schema.pk_specs],
                        [s.column for s in target_specs_t],
                        [s.column for s in gen_ret_specs],
                        pg_casts=schema.pg_write_casts,
                    )
                else:
                    sql_upd = _get_pk_update_sql(
                        schema.table, schema.pk_column, tuple(s.column for s in target_specs_t)
                    )
                    if not schema.generated_fields and len(plan_cache) < 256:
                        plan_cache[update_fields_set] = (
                            upd_specs,
                            upd_attnames,
                            upd_tags,
                            sql_upd,
                            upd_all_fast,
                        )
            if schema.auto_now_fields:
                for spec in schema.auto_now_fields:
                    if spec.name in update_fields_set or spec.attname in update_fields_set:
                        setattr(instance, spec.attname, compute_auto_now_value(spec))
        else:
            if not write_meta.non_pk_fields:
                return _fallback_after_pre_save("unsupported_write_option")
            if schema.auto_now_fields:
                for spec in schema.auto_now_fields:
                    setattr(instance, spec.attname, compute_auto_now_value(spec))
            target_specs_t = write_meta.non_pk_fields
            upd_specs = write_meta.full_update_specs
            upd_attnames = write_meta.full_update_attnames
            upd_tags = list(write_meta.full_update_type_tags)
            upd_all_fast = write_meta.all_fields_fast
            if schema.generated_fields and conn.features.can_return_rows_from_update:
                upd_field_objs = frozenset(s.field for s in target_specs_t)
                gen_ret_specs = tuple(
                    s
                    for s in schema.generated_fields
                    if s.field.referenced_fields.intersection(upd_field_objs)
                )
            if gen_ret_specs:
                sql_upd = compile_multi_pk_update(
                    schema.table,
                    [s.column for s in schema.pk_specs],
                    [s.column for s in target_specs_t],
                    [s.column for s in gen_ret_specs],
                    pg_casts=schema.pg_write_casts,
                )
            else:
                sql_upd = write_meta.full_update_sql

        if schema.file_fields:
            with transaction.mark_for_rollback_on_error(using=db_alias):
                commit_uncommitted_file_fields(instance, upd_specs[:-pk_count], add=False)

        pending_upd_defaults: list[tuple[str, Any]] = []
        upd_params = _extract_instance_params_any(
            instance,
            upd_specs,
            upd_attnames,
            upd_tags,
            conn,
            all_fast=upd_all_fast,
            load_deferred=True,
            pending_defaults=pending_upd_defaults,
        )
        if (upd_params is None or gen_ret_specs) and _save_pk_needs_compiler(
            schema, instance.__dict__, conn
        ):
            return _fallback_after_pre_save("unsupported_filter_or_value")
        if upd_params is None or any(p is None for p in upd_params[-pk_count:]):
            if (
                upd_params is None
                and not schema.is_composite_pk
                and not schema.generated_fields
                and conn.features.can_return_rows_from_update
            ):
                pk_raw = instance.__dict__.get(pk_attname)
                if pk_raw is not None and not isinstance(
                    pk_raw, (BaseExpression, Combinable, DatabaseDefault)
                ):
                    ok_pk, pk_prepped, _ = _prep_write_scalar(
                        schema.pk_spec, pk_raw, for_queryset_update=True
                    )
                    if ok_pk and pk_prepped is not None:
                        expr_specs: list[FieldSpec] = []
                        upd_values_list: list[tuple[models.Field, Any, Any]] = []
                        expr_ok = True
                        inst_dict = instance.__dict__
                        for sp in upd_specs[:-1]:
                            if sp.attname not in inst_dict:
                                getattr(instance, sp.attname)
                            raw_v = inst_dict.get(sp.attname)
                            if isinstance(raw_v, (BaseExpression, Combinable)) and not isinstance(
                                raw_v, DatabaseDefault
                            ):
                                if sp.is_foreign_key:
                                    expr_ok = False
                                    break
                                expr_specs.append(sp)
                            upd_values_list.append((sp.field, None, raw_v))
                        if expr_ok and expr_specs:
                            expr_sub_dbs: set[str] = set()
                            expr_assigns, expr_reason = prepare_internal_update_assignments(
                                schema, upd_values_list, subquery_dbs=expr_sub_dbs
                            )
                            if (
                                expr_reason is None
                                and expr_assigns is not None
                                and not any(sdb != db_alias for sdb in expr_sub_dbs)
                            ):
                                upd_plan = NativeQueryPlan(schema.native_schema).with_filter(
                                    NativeFilter.atom(schema.pk_column, "exact", pk_prepped, None),
                                    False,
                                )
                                is_empty_e, sql_expr_upd, expr_params = upd_plan.compile_update(
                                    conn.vendor, expr_assigns
                                )
                                if not is_empty_e:
                                    qn_ret = conn.ops.quote_name
                                    ret_cols_sql = ", ".join(
                                        qn_ret(sp.column) for sp in expr_specs
                                    )
                                    sql_with_ret = f"{sql_expr_upd} RETURNING {ret_cols_sql}"
                                    with transaction.mark_for_rollback_on_error(using=db_alias):
                                        with conn.cursor() as cursor:
                                            cursor.execute(
                                                sql_with_ret,
                                                resolve_db_params(expr_params, conn),
                                            )
                                            ret_row = cursor.fetchone()
                                    if ret_row is not None:
                                        for r_idx, sp in enumerate(expr_specs):
                                            r_val = ret_row[r_idx]
                                            is_bool_c, conv_entry = resolve_field_converter(
                                                schema, sp.column, conn
                                            )
                                            if conv_entry is not None:
                                                col_expr, conv_fns = conv_entry
                                                for fn in conv_fns:
                                                    r_val = fn(r_val, col_expr, conn)
                                            elif is_bool_c and r_val in (1, 0):
                                                r_val = bool(r_val)
                                            setattr(instance, sp.attname, r_val)
                                        instance._state.db = db_alias
                                        instance._state.adding = False
                                        record_native_execution(empty_short_circuit=False)
                                        if send_signals and post_save.has_listeners(origin):
                                            post_save.send(
                                                sender=origin,
                                                instance=instance,
                                                created=False,
                                                update_fields=update_fields_set,
                                                raw=False,
                                                using=db_alias,
                                            )
                                        return
                                    if force_update or update_fields_set:
                                        _raise_not_updated(instance, db_alias, force_update)
            return _fallback_after_pre_save("unsupported_filter_or_value")

        gen_returned_vals: list[tuple[FieldSpec, Any]] = []
        with transaction.mark_for_rollback_on_error(using=db_alias):
            client_binding = prepare_pg_update_binding(
                schema, instance.__dict__, conn,
                save_fields=update_fields_set or origin._meta._non_pk_concrete_field_names,
            )
            if gen_ret_specs:
                wire_ok, wire_rows = False, None
                if not client_binding:
                    wire_ok, wire_rows = try_execute_wire_write_returning(
                        conn, schema, gen_ret_specs, sql_upd, upd_params
                    )
                if wire_ok and wire_rows is not None:
                    if wire_rows:
                        updated = True
                        gen_returned_vals = list(zip(gen_ret_specs, wire_rows[0]))
                    else:
                        updated = False
                else:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_upd, upd_params)
                        ret_row = cursor.fetchone()
                    if ret_row is not None:
                        updated = True
                        conv_vals = _convert_returning_row(schema, gen_ret_specs, ret_row, conn)
                        gen_returned_vals = list(zip(gen_ret_specs, conv_vals))
                    else:
                        updated = False
            else:
                wire_ok, wire_res = False, None
                if not client_binding:
                    wire_ok, wire_res = try_execute_wire_write(conn, sql_upd, upd_params)
                if wire_ok and wire_res is not None:
                    updated = bool(wire_res[0] and wire_res[0] > 0)
                else:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_upd, upd_params)
                        updated = bool(cursor.rowcount and cursor.rowcount > 0)

        if updated:
            for att, val in pending_upd_defaults:
                instance.__dict__[att] = val
            for rspec, rval in gen_returned_vals:
                instance.__dict__[rspec.attname] = rval
            if schema.generated_fields and not conn.features.can_return_rows_from_update:
                upd_field_objs_clear = frozenset(s.field for s in target_specs_t)
                for gspec in schema.generated_fields:
                    if gspec.field.referenced_fields.intersection(upd_field_objs_clear):
                        instance.__dict__.pop(gspec.attname, None)
            instance._state.db = db_alias
            instance._state.adding = False
            record_native_execution(empty_short_circuit=False)
            if send_signals and post_save.has_listeners(origin):
                post_save.send(
                    sender=origin,
                    instance=instance,
                    created=False,
                    update_fields=update_fields_set,
                    raw=False,
                    using=db_alias,
                )
            return
        if force_update or update_fields_set:
            _raise_not_updated(instance, db_alias, force_update)

    if not updated:
        if schema.auto_now_or_add_fields:
            for spec in schema.auto_now_or_add_fields:
                setattr(instance, spec.attname, compute_auto_now_value(spec))

        include_pk = pk_set or (not schema.pk_is_auto)
        insert_specs = schema.insert_fields_with_pk if include_pk else schema.insert_fields_without_pk
        returning_pk = (not include_pk) and schema.pk_is_auto

        if schema.file_fields:
            with transaction.mark_for_rollback_on_error(using=db_alias):
                commit_uncommitted_file_fields(instance, insert_specs, add=True)

        pending_ins_defaults: list[tuple[str, Any]] = []
        if schema.allowed_db_returning_field_objs:
            if not conn.features.can_return_columns_from_insert:
                return _fallback_after_pre_save("unsupported_vendor")
            prepared = prepare_save_insert(schema, instance, include_pk, conn, pending_ins_defaults)
            if prepared is None:
                return _fallback_after_pre_save("unsupported_filter_or_value")
            with transaction.mark_for_rollback_on_error(using=db_alias):
                returned = _execute_insert_returning(schema, conn, *prepared)
                for att, val in pending_ins_defaults:
                    instance.__dict__[att] = val
                for spec, value in returned:
                    setattr(instance, spec.attname, value)
        else:
            insert_attnames = (
                schema.insert_attnames_with_pk if include_pk else schema.insert_attnames_without_pk
            )
            insert_tags = (
                list(schema.insert_type_tags_with_pk)
                if include_pk
                else list(schema.insert_type_tags_without_pk)
            )
            ins_all_fast = (
                schema.all_fields_with_pk_fast if include_pk else schema.all_fields_without_pk_fast
            )
            ins_params = _extract_instance_params_any(
                instance,
                insert_specs,
                insert_attnames,
                insert_tags,
                conn,
                all_fast=ins_all_fast,
                load_deferred=True,
                pending_defaults=pending_ins_defaults,
            )
            if ins_params is None:
                return _fallback_after_pre_save("unsupported_filter_or_value")

            sql_ins = schema.insert_sql_with_pk if include_pk else schema.insert_sql_without_pk

            with transaction.mark_for_rollback_on_error(using=db_alias):
                validate_pg_write_bindings(conn, insert_specs, ins_params)
                wire_ok, wire_res = try_execute_wire_write(
                    conn, sql_ins, ins_params, returning_single=returning_pk
                )
                if wire_ok and wire_res is not None:
                    if returning_pk:
                        _, ret_val = wire_res
                        if ret_val is None:
                            raise RuntimeError(
                                "INSERT RETURNING did not return generated primary key"
                            )
                        instance.__dict__[pk_attname] = ret_val
                    elif schema.pk_is_auto and type(instance.__dict__.get(pk_attname)) is str:
                        instance.__dict__[pk_attname] = ins_params[schema.pk_index]
                    for att, val in pending_ins_defaults:
                        instance.__dict__[att] = val
                else:
                    with conn.cursor() as cursor:
                        cursor.execute(sql_ins, ins_params)
                        if returning_pk:
                            row = cursor.fetchone()
                            if row is None:
                                raise RuntimeError(
                                    "INSERT RETURNING did not return generated primary key"
                                )
                            instance.__dict__[pk_attname] = row[0]
                        elif schema.pk_is_auto and type(instance.__dict__.get(pk_attname)) is str:
                            instance.__dict__[pk_attname] = ins_params[schema.pk_index]
                        for att, val in pending_ins_defaults:
                            instance.__dict__[att] = val

        instance._state.db = db_alias
        instance._state.adding = False
        record_native_execution(empty_short_circuit=False)
        if send_signals and post_save.has_listeners(origin):
            post_save.send(
                sender=origin,
                instance=instance,
                created=True,
                update_fields=update_fields_set,
                raw=False,
                using=db_alias,
            )


def clear_refresh_caches(
    instance: models.Model,
    schema: ModelNativeSchema,
    target_specs: tuple[FieldSpec, ...],
    fields: set[str] | None,
) -> None:
    cache = instance._state.fields_cache
    if not cache:
        return
    if fields is None and target_specs == schema.concrete_fields:
        cache.clear()
        return
    for spec in target_specs:
        if spec.is_foreign_key:
            cache.pop(spec.name, None)
    for name in schema.forward_foreign_objects_by_name:
        cache.pop(name, None)
    for rel in instance._meta.related_objects:
        if (fields is None or rel.name in fields) and rel.is_cached(instance):
            rel.delete_cached_value(instance)
    for field in instance._meta.private_fields:
        if field.is_relation and (fields is None or field.name in fields) and field.is_cached(instance):
            field.delete_cached_value(instance)


def native_model_refresh_from_db(
    instance: models.Model,
    using: str | None,
    fields: Any,
    from_queryset: Any,
    orig_refresh: Any,
) -> None:
    if _is_nested_fallback():
        return orig_refresh(instance, using=using, fields=fields, from_queryset=from_queryset)

    def _fallback(reason: str) -> None:
        record_fallback_execution(reason)
        with suppress_nested_fallback_telemetry():
            orig_refresh(instance, using=using, fields=fields, from_queryset=from_queryset)

    if from_queryset is not None:
        return _fallback("unsupported_write_option")

    cls = instance.__class__

    schema = get_native_schema(cls)
    if schema is None or schema.is_mti:
        return _fallback("model_inheritance_or_proxy")

    if not is_standard_base_manager(cls):
        return _fallback("custom_save_or_init")

    write_meta = _get_write_meta(schema)
    use_fast_refresh = can_hydrate_model_natively(schema)

    pk_specs = schema.pk_specs
    prepped_pks: list[Any] = []
    for pks in pk_specs:
        raw_pk = instance.__dict__.get(pks.attname)
        if raw_pk is None:
            return _fallback("unsupported_filter_or_value")
        ok_pk, prepped_one, _ = _prep_write_scalar(pks, raw_pk)
        if not ok_pk:
            return _fallback("unsupported_filter_or_value")
        prepped_pks.append(prepped_one)
    prepped_pk = prepped_pks[0]

    db_alias = using or router.db_for_read(cls, instance=instance)
    conn = connections[db_alias]
    if (connection_reason := native_connection_fallback(conn)) is not None:
        return _fallback(connection_reason)

    inst_dict = instance.__dict__
    deferred_fields = [s.attname for s in schema.concrete_fields if s.attname not in inst_dict]

    if fields is None:
        instance._prefetched_objects_cache = {}
        if deferred_fields:
            deferred_set = set(deferred_fields)
            target_specs = tuple(
                s for s in schema.concrete_fields if s.attname not in deferred_set
            )
            if not target_specs:
                return _fallback("unsupported_write_option")
        else:
            target_specs = schema.concrete_fields
        fields_set: set[str] | None = None
    else:
        fields_list = list(fields)
        fields_set = set(fields_list)
        prefetched_cache = getattr(instance, "_prefetched_objects_cache", None)
        prefetched_hits: list[str] = []
        if prefetched_cache:
            for fld in list(fields_set):
                if fld in prefetched_cache:
                    prefetched_hits.append(fld)
                    fields_set.remove(fld)
        if not fields_set:
            if prefetched_cache:
                for fld in prefetched_hits:
                    prefetched_cache.pop(fld, None)
            record_native_execution(empty_short_circuit=True)
            return
        if any("__" in f for f in fields_set):
            if prefetched_cache:
                for fld in prefetched_hits:
                    prefetched_cache.pop(fld, None)
            raise ValueError(
                'Found "__" in fields argument. Relations and transforms '
                "are not allowed in fields."
            )
        wanted_attnames = {spec.attname for spec in pk_specs}
        for fname in fields_set:
            if (schema.is_composite_pk and fname == "pk") or fname in schema.forward_foreign_objects_by_name:
                continue
            spec = schema.fields_by_lookup_name.get(fname)
            if spec is None:
                record_fallback_execution("unsupported_write_option")
                with suppress_nested_fallback_telemetry():
                    orig_refresh(instance, using=using, fields=fields_list, from_queryset=from_queryset)
                return
            wanted_attnames.add(spec.attname)
        if prefetched_cache:
            for fld in prefetched_hits:
                prefetched_cache.pop(fld, None)
        target_specs = tuple(s for s in schema.concrete_fields if s.attname in wanted_attnames)

    is_full_refresh = fields is None and not deferred_fields
    target_attnames = schema.attnames if is_full_refresh else tuple(s.attname for s in target_specs)
    if schema.is_composite_pk:
        wire_ok, wire_rows = False, None
    else:
        wire_ok, wire_rows = try_execute_wire_get_pk_rows(
            conn, schema, target_specs, prepped_pk, is_full=is_full_refresh
        )
    if wire_ok and wire_rows is not None:
        rows = wire_rows
        bool_mask = [False] * len(target_attnames)
        converters: list[tuple[int, Any, list[Any]]] = []
    else:
        if is_full_refresh:
            sql_str = write_meta.full_refresh_sql
        else:
            target_cols = tuple(s.column for s in target_specs)
            pk_terms = tuple((s.column, False) for s in pk_specs)
            sql_str = _get_exact_lookup_sql(
                schema.table, target_cols, pk_terms, 2, False
            )
        exec_pk_params = resolve_db_params(tuple(prepped_pks), conn)
        wire_ok, wire_rows = try_execute_wire_rows(
            conn, schema, target_specs, sql_str, exec_pk_params, is_full=is_full_refresh
        )
        if wire_ok and wire_rows is not None:
            rows = wire_rows
            bool_mask = [False] * len(target_attnames)
            converters = []
        else:
            if is_full_refresh:
                if write_meta.all_fields_fast:
                    bool_mask = (
                        list(write_meta.sqlite_bool_mask)
                        if conn.vendor == "sqlite"
                        else list(write_meta.pg_bool_mask)
                    )
                    converters = []
                else:
                    bool_mask_t, converters = resolve_colref_converters(
                        schema, schema.select_refs, {}, conn
                    )
                    bool_mask = list(bool_mask_t)
            else:
                if all(s.fast_type_tag != 0 for s in target_specs):
                    bool_mask = (
                        [s.is_boolean for s in target_specs]
                        if conn.vendor == "sqlite"
                        else [False] * len(target_specs)
                    )
                    converters = []
                else:
                    refs = tuple((None, col) for col in target_cols)
                    bool_mask_t, converters = resolve_colref_converters(schema, refs, {}, conn)
                    bool_mask = list(bool_mask_t)
            with conn.cursor() as cursor:
                cursor.execute(sql_str, exec_pk_params)
                rows = cursor.fetchall()

    if not rows:
        raise cls.DoesNotExist(f"{cls._meta.object_name} matching query does not exist.")
    if len(rows) > 1:
        _raise_multiple_objects(cls, len(rows))

    row = rows[0]
    if converters:
        row = apply_row_converters([row], converters, conn)[0]

    if use_fast_refresh:
        apply_refresh_row(instance, target_attnames, bool_mask, row, db_alias)
    else:
        db_instance = hydrate_models_from_db(
            cls,
            db_alias,
            target_attnames,
            bool_mask,
            [row],
        )[0]
        non_loaded_fields = db_instance.get_deferred_fields()
        for spec in schema.concrete_fields:
            if spec.attname in non_loaded_fields:
                continue
            setattr(instance, spec.attname, getattr(db_instance, spec.attname))
            if spec.is_foreign_key:
                fk_field = spec.field
                if fk_field.is_cached(db_instance):
                    fk_field.set_cached_value(instance, fk_field.get_cached_value(db_instance))
                elif fk_field.is_cached(instance):
                    fk_field.delete_cached_value(instance)
        instance._state.db = db_instance._state.db

    clear_refresh_caches(instance, schema, target_specs if use_fast_refresh else (), fields_set)
    record_native_execution(empty_short_circuit=False)
