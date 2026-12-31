import copy
from dataclasses import dataclass, field
import datetime
from decimal import Decimal
from functools import lru_cache, partial
import keyword
import math
import sys
import threading
import time
from types import MethodType
from typing import Any, Iterator
import uuid
import weakref

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.db.backends.base.operations import BaseDatabaseOperations
try:
    from django.db.backends.sqlite3.base import DatabaseOperations as SQLiteOperations
except (ImportError, ImproperlyConfigured):
    SQLiteOperations = None
from django.db.backends.utils import format_number as _format_decimal_number
from django.db.models import lookups as django_lookups, sql
from django.db.models.base import ModelBase, ModelState
from django.db.models.deletion import DO_NOTHING, get_candidate_relations_to_delete
try:
    from django.db.models.deletion import SKIP_COLLECTION as DELETION_SKIP_COLLECTION
except ImportError:
    DELETION_SKIP_COLLECTION = frozenset({DO_NOTHING})
from django.db.models.expressions import BaseExpression, Combinable, DatabaseDefault, Value
try:
    from django.db.models.expressions import JSONNull as JSONNullCls
except ImportError:
    JSONNullCls = None
try:
    from django.db.models.fetch_modes import FETCH_ONE as DEFAULT_FETCH_MODE
    HAS_FETCH_MODES = True
except ImportError:
    DEFAULT_FETCH_MODE = None
    HAS_FETCH_MODES = False
try:
    from django.db.models.functions import UUID4 as UUID4Cls, UUID7 as UUID7Cls
except ImportError:
    UUID4Cls = None
    UUID7Cls = None
try:
    from django.db.models.aggregates import (
        BitAnd as BitAndCls,
        BitOr as BitOrCls,
        BitXor as BitXorCls,
    )
except ImportError:
    BitAndCls = None
    BitOrCls = None
    BitXorCls = None
from django.db.models.fields import related_lookups
from django.db.models.fields.related_descriptors import (
    ForeignKeyDeferredAttribute,
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
)
from django.db.models.fields.reverse_related import (
    ForeignObjectRel,
    ManyToManyRel,
    ManyToOneRel,
    OneToOneRel,
)
from django.db.models.functions import JSONObject, Now
from django.db.models.query import ModelIterable
try:
    from django.db.models.query import _get_from_db as _django_get_from_db
except ImportError:
    _django_get_from_db = None
from django.db.models.query_utils import DeferredAttribute, RegisterLookupMixin
from django.db.models.signals import (
    post_delete,
    post_init,
    post_save,
    pre_delete,
    pre_init,
    pre_save,
)
from django.dispatch.dispatcher import NO_RECEIVERS as _NO_RECEIVERS
from django.utils import timezone
from django.utils.connection import ConnectionProxy as _ConnectionProxy

from stochelo._native import (
    NativeFastCreateMeta,
    NativeFastSaveMeta,
    NativeQueryPlan,
    NativeSchema,
    RustSchemaMeta,
    compile_insert,
    is_valid_const_json as _is_valid_const_json,
    save_preparers_match,
)
from stochelo.oplog import _OPS_EMPTY

SUPPORTED_NATIVE_VENDORS = frozenset({"sqlite", "postgresql"})


def _sqlite_row_factory_fallback(conn: Any) -> str | None:
    raw = getattr(conn, "connection", None)
    if raw is not None:
        return "sqlite_row_factory" if getattr(raw, "row_factory", None) is not None else None
    options = getattr(conn, "settings_dict", {}).get("OPTIONS")
    if options and options.get("factory") is not None:
        return "sqlite_connection_factory"
    return "connection_created_hook" if _has_connection_hooks(conn) else None


def _has_connection_hooks(conn: Any) -> bool:
    from django.db.backends.signals import connection_created

    if not connection_created.receivers:
        return False
    if conn.vendor == "sqlite":
        from django.db.backends.sqlite3.base import DatabaseWrapper
    else:
        from django.db.backends.postgresql.base import DatabaseWrapper

    pg_signals = sys.modules.get("django.contrib.postgres.signals")
    register_pg_types = getattr(pg_signals, "register_type_handlers", None)
    senders = (type(conn),) if type(conn) is DatabaseWrapper else (type(conn), DatabaseWrapper)
    for sender in senders:
        sync, async_receivers = connection_created._live_receivers(sender)
        if async_receivers or any(receiver is not register_pg_types for receiver in sync):
            return True
    return False


def has_pg_factory_options(options: Any) -> bool:
    if not options:
        return False
    if "cursor_factory" in options:
        return True
    factory = options.get("row_factory")
    return factory is not None and factory is not getattr(
        sys.modules.get("psycopg.rows"), "tuple_row", None
    )


def pg_requires_cursor(conn: Any) -> bool:
    raw = getattr(conn, "connection", None)
    if raw is None:
        options = getattr(conn, "settings_dict", {}).get("OPTIONS")
        if has_pg_factory_options(options) or _has_connection_hooks(conn):
            return True
        pg = sys.modules.get("django.db.backends.postgresql.base")
        if not getattr(pg, "is_psycopg3", False):
            return False
        return any(pg_template_overrides(pg.get_adapters_template(settings.USE_TZ, conn.timezone)))
    factory = getattr(raw, "row_factory", None)
    if factory is not None and factory is not getattr(
        sys.modules.get("psycopg.rows"), "tuple_row", None
    ):
        return True
    cursor = getattr(raw, "cursor_factory", None)
    if hasattr(raw, "_default_cursor_factory"):
        return cursor is not raw._default_cursor_factory or raw.adapters.requires_cursor
    if cursor is None:
        return hasattr(raw, "cursor_factory")
    pg = sys.modules.get("django.db.backends.postgresql.base")
    if cursor is not getattr(pg, "Cursor", None) and cursor is not getattr(
        pg, "ServerBindingCursor", None
    ):
        return True
    return pg.is_psycopg3 and _has_custom_pg_adapters(conn, raw, pg)


def _registered_pg_dumpers(dumpers: dict) -> set[tuple[str, type]]:
    """Psycopg may cache a class alongside or in place of its qualified name."""
    return {
        (f"{key.__module__}.{key.__qualname__}" if isinstance(key, type) else key, value)
        for key, value in dumpers.items()
    }


@lru_cache
def _default_pg_adapters(for_django: bool):
    from django.db.backends.postgresql import psycopg_any as pg
    from psycopg import dbapi20, postgres
    from psycopg.adapt import AdaptersMap
    from psycopg.types.array import register_all_arrays

    defaults = AdaptersMap(types=postgres.types)
    postgres.register_default_adapters(defaults)
    dbapi20.register_dbapi20_adapters(defaults)
    register_all_arrays(defaults)
    if for_django:
        for name in ("jsonb", "inet", "cidr"):
            defaults.register_loader(name, pg.TextLoader)
        defaults.register_dumper(pg.Range, pg.DjangoRangeDumper)
    return defaults


def pg_template_overrides(template: Any) -> tuple[frozenset[type], frozenset[int]]:
    """Identify custom conversions inherited before connection-local registration."""
    cached = getattr(template, "_stochelo_overrides", None)
    if cached is not None and _same_pg_adapters(template, cached[0]):
        return cached[1]

    from django.db.backends.postgresql import psycopg_any as pg
    from psycopg import adapters
    from psycopg.adapt import AdaptersMap
    from psycopg.pq import Format

    snapshot = AdaptersMap(template)
    defaults = _default_pg_adapters(template is not adapters)
    dumpers = set()
    for fmt, live in snapshot._dumpers.items():
        diff = _registered_pg_dumpers(live) - _registered_pg_dumpers(defaults._dumpers[fmt])
        dumpers.update(value for _, value in diff)
    for fmt, live in enumerate(snapshot._dumpers_by_oid):
        expected = defaults._dumpers_by_oid[fmt]
        dumpers.update(value for oid, value in live.items() if expected.get(oid) is not value)
    expected = defaults._loaders[Format.TEXT]
    loaders = set()
    for oid, loader in snapshot._loaders[Format.TEXT].items():
        if expected.get(oid) is loader:
            continue
        if (
            oid == defaults.types["timestamptz"].oid
            and issubclass(loader, pg.BaseTzLoader)
            and getattr(pg, "orig_tz_loader_cls", expected[oid]) is expected[oid]
        ):
            continue
        loaders.add(oid)
    overrides = frozenset(dumpers), frozenset(loaders)
    template._stochelo_overrides = snapshot, overrides
    return overrides


def _same_pg_adapters(live: Any, expected: Any) -> bool:
    return (
        live._loaders == expected._loaders
        and live._dumpers_by_oid == expected._dumpers_by_oid
        and (
            live._dumpers == expected._dumpers
            or all(
                _registered_pg_dumpers(values) == _registered_pg_dumpers(expected._dumpers[fmt])
                for fmt, values in live._dumpers.items()
            )
        )
    )


def _has_custom_pg_adapters(conn: Any, raw: Any, pg: Any) -> bool:
    """Recheck the connection when psycopg replaces a copy-on-write adapter map."""
    live = raw.adapters
    cached = getattr(raw, "_stochelo_pg_adapters", None)
    if cached is not None and _same_pg_adapters(live, cached[0]):
        return cached[1]

    from psycopg.adapt import AdaptersMap

    snapshot = AdaptersMap(live)
    expected = pg.get_adapters_template(settings.USE_TZ, conn.timezone)
    if any(pg_template_overrides(expected)):
        raw._stochelo_pg_adapters = snapshot, True
        return True
    hstore = snapshot.types.get("hstore")
    citext = snapshot.types.get("citext")
    if hstore or citext:
        from psycopg.types import TypeInfo
        from psycopg.types.hstore import register_hstore

        expected = AdaptersMap(expected)
        if hstore:
            register_hstore(TypeInfo("hstore", hstore.oid, hstore.array_oid), expected)
        if citext:
            TypeInfo("citext", 0, citext.array_oid).register(expected)
    custom = not _same_pg_adapters(snapshot, expected)
    raw._stochelo_pg_adapters = snapshot, custom
    return custom


def native_connection_fallback(
    conn: Any, *, require_tuple_rows: bool = True, write_schema: "ModelNativeSchema | None" = None
) -> str | None:
    if type(conn) is _ConnectionProxy:
        conn = conn._connections[conn._alias]
    vendor = conn.vendor
    if vendor not in SUPPORTED_NATIVE_VENDORS:
        return "unsupported_vendor"
    if vendor != "postgresql" and write_schema is not None and write_schema.pg_write_casts:
        return "unsupported_vendor"
    if vendor == "postgresql" and require_tuple_rows and pg_requires_cursor(conn):
        return "unsupported_vendor"
    if vendor == "sqlite" and require_tuple_rows:
        reason = _sqlite_row_factory_fallback(conn)
        if reason is not None:
            return reason
    cls_vendor = getattr(type(conn), "vendor", None)
    if cls_vendor is not None and cls_vendor != vendor:
        return "unsupported_vendor"
    ops = getattr(conn, "ops", None)
    if ops is not None:
        ops_mod = type(ops).__module__
        if vendor == "postgresql" and ".sqlite3." in ops_mod:
            return "unsupported_vendor"
        if vendor == "sqlite" and ".postgresql." in ops_mod:
            return "unsupported_vendor"
    return None


def is_supported_native_vendor(
    conn: Any, *, require_tuple_rows: bool = True, write_schema: "ModelNativeSchema | None" = None
) -> bool:
    return native_connection_fallback(
        conn, require_tuple_rows=require_tuple_rows, write_schema=write_schema
    ) is None


try:
    from django.contrib.postgres.fields.array import ArrayField as _ImportedPgArrayField
except Exception:
    _ImportedPgArrayField = None

_PgArrayField = (
    _ImportedPgArrayField
    if (
        _ImportedPgArrayField is not None
        and getattr(_ImportedPgArrayField, "__module__", "") == "django.contrib.postgres.fields.array"
        and (
            hasattr(_ImportedPgArrayField, "get_placeholder")
            or hasattr(_ImportedPgArrayField, "get_placeholder_sql")
        )
    )
    else None
)

try:
    from django.contrib.postgres.fields.ranges import (
        BigIntegerRangeField as _PgBigIntegerRangeField,
        DateRangeField as _PgDateRangeField,
        DateTimeRangeField as _PgDateTimeRangeField,
        DecimalRangeField as _PgDecimalRangeField,
        IntegerRangeField as _PgIntegerRangeField,
        RangeField as _PgRangeField,
    )
except Exception:
    _PgRangeField = None
    _PgIntegerRangeField = None
    _PgBigIntegerRangeField = None
    _PgDecimalRangeField = None
    _PgDateRangeField = None
    _PgDateTimeRangeField = None

_PG_STANDARD_RANGE_FIELD_TYPES: tuple[type, ...] = tuple(
    t
    for t in (
        _PgIntegerRangeField,
        _PgBigIntegerRangeField,
        _PgDecimalRangeField,
        _PgDateRangeField,
        _PgDateTimeRangeField,
    )
    if t is not None
)

try:
    from django.contrib.postgres.fields.hstore import HStoreField as _PgHStoreField
except Exception:
    _PgHStoreField = None

try:
    from django.contrib.postgres.search import SearchVectorField as _PgSearchVectorField
except Exception:
    _PgSearchVectorField = None

try:
    from django.db.models.fields.composite import CompositePrimaryKey as _CompositePrimaryKey
except Exception:
    _CompositePrimaryKey = None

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
    "regex": django_lookups.Regex,
    "iregex": django_lookups.IRegex,
}

STANDARD_EXACT_LOOKUPS: frozenset[type] = frozenset(
    {
        django_lookups.Exact,
        django_lookups.IntegerFieldExact,
        related_lookups.RelatedExact,
    }
)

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

PG_ARRAY_INT_FIELD_TYPES = (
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
    models.FilePathField,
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
    fast_type_tag: int
    is_decimal: bool = False
    is_date: bool = False
    is_datetime: bool = False
    is_time: bool = False
    is_uuid: bool = False
    is_json: bool = False
    is_binary: bool = False
    is_ip: bool = False
    is_duration: bool = False
    is_file: bool = False
    is_pg_array: bool = False
    array_base_spec: "FieldSpec | None" = None
    array_ndim: int = 0
    is_pg_range: bool = False
    is_pg_hstore: bool = False
    is_pg_search_vector: bool = False
    is_generated: bool = False
    is_rich: bool = False
    is_custom_presave_ok: bool = False
    int_min: int | None = None
    int_max: int | None = None
    parent_join_key: str | None = None
    auto_now: bool = False
    auto_now_add: bool = False
    has_const_db_default: bool = False
    const_db_default: Any = None
    const_db_default_mutable: bool = False
    has_now_db_default: bool = False
    expr_db_default_kind: str | None = None
    field_class_lookups_fn: Any = None
    field_dict: dict[str, Any] | None = None
    has_custom_converter: bool = False
    has_dynamic_converter: bool = False

    @property
    def has_standard_exact_lookup(self) -> bool:
        fn = self.field_class_lookups_fn
        if fn is None:
            return self.field.get_lookup("exact") in STANDARD_EXACT_LOOKUPS
        fdict = self.field_dict
        if fdict is not None:
            inst = fdict.get("instance_lookups")
            if inst:
                exact_cls = inst.get("exact")
                if exact_cls is not None:
                    return exact_cls in STANDARD_EXACT_LOOKUPS
        return fn().get("exact") in STANDARD_EXACT_LOOKUPS


@dataclass(frozen=True)
class ForwardFkSpec:
    fk_name: str
    fk_attname: str
    fk_col: str
    nullable: bool
    is_one_to_one: bool
    reverse_cache_name: str | None
    target_model: type[models.Model]
    target_join_col: str
    target_attname: str
    parent_join_key: str | None = None
    is_parent_link: bool = False


@dataclass(frozen=True)
class ReverseRelSpec:
    query_name: str
    accessor_name: str
    cache_name: str
    is_one_to_one: bool
    source_col: str
    source_attname: str
    target_model: type[models.Model]
    target_fk_col: str
    target_fk_attname: str
    target_fk_name: str
    target_fk_field: models.ForeignKey
    source_join_key: str | None = None
    is_parent_link: bool = False


@dataclass(frozen=True)
class M2MRelSpec:
    query_name: str
    accessor_name: str
    cache_name: str
    reverse_query_name: str | None
    source_col: str
    source_attname: str
    target_model: type[models.Model]
    target_pk_col: str
    through_model: type[models.Model]
    through_table: str
    through_from_col: str
    through_to_col: str
    is_reverse: bool
    source_join_key: str | None = None
    is_auto_created: bool = True
    through_query_name: str | None = None


@dataclass(frozen=True)
class ForwardForeignObjectSpec:
    name: str
    field: models.ForeignObject
    target_model: type[models.Model]
    from_specs: tuple[FieldSpec, ...]
    to_cols: tuple[str, ...]
    to_attnames: tuple[str, ...]
    nullable: bool
    is_one_to_one: bool
    reverse_cache_name: str | None = None


@dataclass(frozen=True)
class ReverseForeignObjectSpec:
    query_name: str
    accessor_name: str
    cache_name: str
    is_one_to_one: bool
    target_model: type[models.Model]
    source_cols: tuple[str, ...]
    source_join_keys: tuple[str | None, ...]
    target_cols: tuple[str, ...]
    target_fo_field: models.ForeignObject


@dataclass(frozen=True)
class M2MForeignObjectSpec:
    query_name: str
    through_model: type[models.Model]
    target_model: type[models.Model]
    source_cols: tuple[str, ...]
    source_join_keys: tuple[str | None, ...]
    through_from_cols: tuple[str, ...]
    through_to_cols: tuple[str, ...]
    target_cols: tuple[str, ...]
    through_to_nullable: bool


@dataclass(frozen=True)
class JoinEdge:
    join_key: str
    parent_join_key: str | None
    left_col: str
    target_schema: "ModelNativeSchema"
    right_col: str
    nullable: bool
    is_multi_valued: bool
    cache_name: str
    reverse_cache_name: str | None
    is_mti_parent: bool = False
    is_parent_link_reverse: bool = False


@dataclass(frozen=True)
class MultiColJoinEdge(JoinEdge):
    extra_on: Any = None


def resolve_mti_join_key(
    base_join_key: str | None,
    field_parent_join_key: str | None,
) -> str | None:
    if field_parent_join_key is None:
        return base_join_key
    if base_join_key is None:
        return field_parent_join_key
    suffix = (
        field_parent_join_key[6:]
        if field_parent_join_key.startswith("__mti_")
        else field_parent_join_key
    )
    return f"{base_join_key}__ptr_{suffix}"


def logical_parent_join_key(
    parent_join_key: str | None,
    joins_by_key: dict[str, JoinEdge],
) -> str | None:
    cur = parent_join_key
    while cur is not None:
        edge = joins_by_key.get(cur)
        if edge is None or not edge.is_mti_parent:
            break
        cur = edge.parent_join_key
    return cur


def can_join_mti_target(target_schema: "ModelNativeSchema", join_col: str) -> bool:
    if not target_schema.is_mti:
        return True
    return bool(target_schema.parent_joins) and join_col in target_schema.local_fields_by_column


def build_mti_target_parent_edges(
    target_schema: "ModelNativeSchema",
    target_join_key: str,
    *,
    path_is_left: bool,
) -> list[JoinEdge]:
    if not target_schema.is_mti:
        return []
    out: list[JoinEdge] = []
    for p_edge in target_schema.parent_joins:
        ptr_key = resolve_mti_join_key(target_join_key, p_edge.join_key)
        parent_key = resolve_mti_join_key(target_join_key, p_edge.parent_join_key)
        assert ptr_key is not None
        out.append(
            JoinEdge(
                join_key=ptr_key,
                parent_join_key=parent_key,
                left_col=p_edge.left_col,
                target_schema=p_edge.target_schema,
                right_col=p_edge.right_col,
                nullable=path_is_left,
                is_multi_valued=False,
                cache_name=p_edge.cache_name,
                reverse_cache_name=None,
                is_mti_parent=True,
            )
        )
    return out


@dataclass(slots=True)
class _ConverterCache:
    ops: weakref.ReferenceType
    use_tz: bool
    columns: dict[str, tuple[bool, tuple[Any, list[Any]] | None]] = field(default_factory=dict)
    full: tuple[tuple[bool, ...], list[tuple[int, Any, list[Any]]]] | None = None


@dataclass
class ModelNativeSchema:
    model: type[models.Model]
    table: str
    pk_column: str
    pk_spec: FieldSpec
    pk_index: int
    pk_is_auto: bool
    has_foreign_keys: bool
    forward_fks_by_name: dict[str, ForwardFkSpec]
    concrete_fields: tuple[FieldSpec, ...]
    attnames: tuple[str, ...]
    columns: tuple[str, ...]
    bool_mask: tuple[bool, ...]
    fields_by_lookup_name: dict[str, FieldSpec]
    fields_by_column: dict[str, FieldSpec]
    default_ordering: tuple[tuple[str | None, str, bool], ...]
    has_unsupported_default_ordering: bool
    standard_model_methods: bool
    standard_save_methods: bool
    standard_insert_fields: bool
    insert_fields_without_pk: tuple[FieldSpec, ...]
    insert_columns_without_pk: tuple[str, ...]
    insert_attnames_without_pk: tuple[str, ...]
    insert_type_tags_without_pk: tuple[int, ...]
    insert_fields_with_pk: tuple[FieldSpec, ...]
    insert_columns_with_pk: tuple[str, ...]
    insert_attnames_with_pk: tuple[str, ...]
    insert_type_tags_with_pk: tuple[int, ...]
    insert_sql_without_pk: str
    insert_sql_with_pk: str
    pg_write_casts: dict[str, str] | None
    native_schema: NativeSchema
    is_mti: bool = False
    parent_joins: tuple[JoinEdge, ...] = ()
    select_refs: tuple[tuple[str | None, str], ...] = ()
    local_concrete_fields: tuple[FieldSpec, ...] = ()
    local_fields_by_column: dict[str, FieldSpec] = None  # type: ignore[assignment]
    col_index_by_column: dict[str, int] = None  # type: ignore[assignment]
    parent_join_key_by_model: dict[type[models.Model], str | None] = None  # type: ignore[assignment]
    default_select_items: tuple[tuple[str, Any], ...] = ()
    callable_default_attnames: tuple[str, ...] = ()
    auto_now_fields: tuple[FieldSpec, ...] = ()
    auto_now_or_add_fields: tuple[FieldSpec, ...] = ()
    const_db_default_fields: tuple[FieldSpec, ...] = ()
    const_db_default_field_objs: frozenset[Any] = frozenset()
    now_db_default_fields: tuple[FieldSpec, ...] = ()
    now_db_default_field_objs: frozenset[Any] = frozenset()
    file_fields: tuple[FieldSpec, ...] = ()
    generated_fields: tuple[FieldSpec, ...] = ()
    generated_field_objs: frozenset[Any] = frozenset()
    is_composite_pk: bool = False
    pk_specs: tuple[FieldSpec, ...] = ()
    pk_indices: tuple[int, ...] = ()
    allowed_db_returning_field_objs: frozenset[Any] = frozenset()
    has_custom_descriptor: bool = False
    has_sqlite_column_tags: bool = False
    custom_converter_columns: frozenset[str] = frozenset()
    has_dynamic_converters: bool = False
    json_fields: tuple[models.JSONField, ...] = ()
    all_fields_with_pk_fast: bool = False
    all_fields_without_pk_fast: bool = False
    all_fields_with_pk_rich_ok: bool = False
    all_fields_without_pk_rich_ok: bool = False
    has_tz_sensitive_field: bool = False
    default_ordering_edges: tuple[JoinEdge, ...] = ()
    has_multi_valued_default_ordering: bool = False
    order_by_expressions: dict[int, bool | None] = field(default_factory=dict)
    fixed_ordering: set[int] = field(default_factory=set)
    _ordering_deps: tuple[tuple[Any, Any], ...] = ()
    _save_states: tuple[dict[str, Any], ...] = field(default=(), repr=False)
    _save_types: tuple[tuple[type, Any], ...] = field(default=(), repr=False)
    _base_native_plan: Any = None
    _base_qs_dict: dict[str, Any] | None = None
    _join_target_cols: list[tuple[str, bool]] = field(default_factory=list)
    _local_single_col_proj: dict[
        str,
        tuple[
            tuple[str, ...],
            tuple[tuple[None, str], ...],
            tuple[tuple[str, tuple[None, str]], ...],
            str,
            bool,
        ],
    ] = field(default_factory=dict)
    _base_single_col_plans: dict[str, Any] = field(default_factory=dict)
    _attnames_valid_named: bool = False
    _local_projection_preserves_ordering: bool = False
    _flat_empty_proj: (
        tuple[
            tuple[str, ...],
            tuple[tuple[str | None, str], ...],
            tuple[tuple[str, Any], ...],
            list[tuple[str | None, str]],
        ]
        | None
    ) = None
    _model_weakref: Any = None
    _model_dict: Any = None
    _direct_model_subclass: bool = False
    _concrete_model: Any = None
    _concrete_is_auto_created: bool = False
    _can_fast_direct_create_static: bool = False
    _can_native_create_static_reason: str | None = None
    _rel_entry: Any = None
    _fo_rel_entry: Any = None
    forward_foreign_objects_by_name: dict[str, ForwardForeignObjectSpec] = field(
        default_factory=dict
    )
    _converter_cache: _ConverterCache | None = None
    _wire_meta_cache: dict[Any, tuple[bool, bytes, bool]] = field(default_factory=dict)
    _wire_meta_hybrid_cache: dict[
        Any, tuple[bool, bytes, bool, tuple[tuple[int, Any, list[Any]], ...]]
    ] = field(default_factory=dict)

    @property
    def can_group_by_pk(self) -> bool:
        return self.model._meta.concrete_model._meta.managed and not self.is_composite_pk


_BUILDING_TLS = threading.local()


def _get_building_schemas() -> dict[type[models.Model], ModelNativeSchema]:
    building = getattr(_BUILDING_TLS, "schemas", None)
    if building is None:
        building = {}
        _BUILDING_TLS.schemas = building
    return building


def _snapshot_ordering(cur_ord: Any) -> Any:
    if not cur_ord:
        return None
    t = type(cur_ord)
    if t is list:
        return list(cur_ord)
    if t is tuple:
        return cur_ord
    return tuple(cur_ord)


def _ordering_deps_valid(
    deps: tuple[tuple[Any, Any], ...],
) -> bool:
    for rel_meta, snap in deps:
        cur = rel_meta.ordering
        if snap is None:
            if cur:
                return False
        elif cur != snap:
            return False
    return True


def _chain_target_ordering(
    prefix_key: str,
    fk_edge: JoinEdge,
    target_schema: ModelNativeSchema,
    descending: bool,
    edges_by_key: dict[str, JoinEdge],
    out_ordering: list[tuple[str | None, str, bool]],
    *,
    owner: ModelNativeSchema | None = None,
    path_is_left: bool = False,
) -> None:
    eff_left = path_is_left or fk_edge.nullable
    if fk_edge.join_key not in edges_by_key:
        edges_by_key[fk_edge.join_key] = fk_edge
    if target_schema.is_mti:
        for p_edge in build_mti_target_parent_edges(
            target_schema, prefix_key, path_is_left=eff_left
        ):
            if p_edge.join_key not in edges_by_key:
                edges_by_key[p_edge.join_key] = p_edge
    for sub_edge in target_schema.default_ordering_edges:
        chained_jk = f"{prefix_key}__{sub_edge.join_key}"
        if sub_edge.parent_join_key is None or sub_edge.parent_join_key.startswith("__mti_"):
            chained_parent = resolve_mti_join_key(prefix_key, sub_edge.parent_join_key)
        else:
            chained_parent = f"{prefix_key}__{sub_edge.parent_join_key}"
        if chained_jk not in edges_by_key:
            edges_by_key[chained_jk] = JoinEdge(
                join_key=chained_jk,
                parent_join_key=chained_parent,
                left_col=sub_edge.left_col,
                target_schema=sub_edge.target_schema,
                right_col=sub_edge.right_col,
                nullable=(eff_left or sub_edge.nullable) if sub_edge.is_mti_parent else sub_edge.nullable,
                is_multi_valued=sub_edge.is_multi_valued,
                cache_name=sub_edge.cache_name,
                reverse_cache_name=sub_edge.reverse_cache_name,
                is_mti_parent=sub_edge.is_mti_parent,
            )
    for index, (t_jk, t_col, t_desc) in enumerate(target_schema.default_ordering):
        if t_jk is None or t_jk.startswith("__mti_"):
            eff_jk = resolve_mti_join_key(prefix_key, t_jk)
        else:
            eff_jk = f"{prefix_key}__{t_jk}"
        if index in target_schema.order_by_expressions:
            if owner is not None:
                owner.fixed_ordering.add(len(out_ordering))
                owner.order_by_expressions[len(out_ordering)] = target_schema.order_by_expressions[index]
        else:
            t_desc ^= descending
        out_ordering.append((eff_jk, t_col, t_desc))


def resolve_m2m_hop_edges(
    cur_schema: ModelNativeSchema,
    seg: str,
    cur_key: str | None,
    *,
    allow_multi_valued: bool,
    for_select_related: bool,
) -> tuple[list[JoinEdge] | None, ModelNativeSchema | None, str | None, str | None]:
    """Resolve a ManyToMany relation segment into 2-hop join edges
    (`base -> through -> target`), plus chained MTI ancestor edges when the target
    is a linear concrete MTI model. Returns `(None, None, None, None)` if `seg` is not an M2M."""
    m2m = get_m2m_rels_by_query_name(cur_schema).get(seg)
    if m2m is None:
        return None, None, None, None
    if for_select_related or not allow_multi_valued:
        return None, None, None, "has_joins_or_relations"
    building = _get_building_schemas()
    through_schema = building.get(m2m.through_model) or get_native_schema(m2m.through_model)
    target_schema = building.get(m2m.target_model) or get_native_schema(m2m.target_model)
    if (
        through_schema is None
        or target_schema is None
        or through_schema.is_mti
        or not can_join_mti_target(target_schema, m2m.target_pk_col)
    ):
        return None, None, None, "model_inheritance_or_proxy"

    next_key = seg if cur_key is None else f"{cur_key}__{seg}"
    through_key = f"{next_key}__through"
    if m2m.through_query_name is not None:
        through_key = m2m.through_query_name
        if cur_key is not None:
            through_key = f"{cur_key}__{through_key}"
    through_fk = through_schema.fields_by_column.get(m2m.through_to_col)
    if through_fk is None:
        return None, None, None, "has_joins_or_relations"
    next_key = f"{through_key}__{through_fk.name}"
    edge_parent_key = resolve_mti_join_key(cur_key, m2m.source_join_key)
    edge_through = JoinEdge(
        join_key=through_key,
        parent_join_key=edge_parent_key,
        left_col=m2m.source_col,
        target_schema=through_schema,
        right_col=m2m.through_from_col,
        nullable=True,
        is_multi_valued=True,
        cache_name=f"{next_key}__through",
        reverse_cache_name=None,
    )
    edge_target = JoinEdge(
        join_key=next_key,
        parent_join_key=through_key,
        left_col=m2m.through_to_col,
        target_schema=target_schema,
        right_col=m2m.target_pk_col,
        nullable=through_fk.nullable,
        is_multi_valued=False,
        cache_name=through_fk.name,
        reverse_cache_name=None,
    )
    out_edges: list[JoinEdge] = [edge_through, edge_target]
    if target_schema.is_mti:
        out_edges.extend(
            build_mti_target_parent_edges(target_schema, next_key, path_is_left=True)
        )
    return out_edges, target_schema, next_key, None


def reverse_join_edge(
    rel: ReverseRelSpec, key: str, parent: str | None, target: ModelNativeSchema
) -> JoinEdge:
    return JoinEdge(
        join_key=key,
        parent_join_key=resolve_mti_join_key(parent, rel.source_join_key),
        left_col=rel.source_col,
        target_schema=target,
        right_col=rel.target_fk_col,
        nullable=True,
        is_multi_valued=not rel.is_one_to_one,
        cache_name=rel.cache_name,
        reverse_cache_name=rel.target_fk_name if rel.is_one_to_one else None,
        is_parent_link_reverse=rel.is_parent_link,
    )


def _resolve_default_ordering(
    base_schema: ModelNativeSchema,
    meta: Any,
    building: dict[type[models.Model], ModelNativeSchema],
) -> tuple[
    list[tuple[str | None, str, bool]],
    list[JoinEdge],
    bool,
    list[tuple[Any, Any]],
]:
    default_ordering: list[tuple[str | None, str, bool]] = []
    edges_by_key: dict[str, JoinEdge] = {}
    ordering_deps: list[tuple[Any, Any]] = []
    seen_dep_ids: set[int] = set()

    def _record_ord_dep(target_model: type[models.Model], target_schema: ModelNativeSchema) -> None:
        t_meta = target_model._meta
        tid = id(t_meta)
        if tid not in seen_dep_ids:
            seen_dep_ids.add(tid)
            ordering_deps.append((t_meta, _snapshot_ordering(t_meta.ordering)))
        for dep_meta, dep_snap in target_schema._ordering_deps:
            dmid = id(dep_meta)
            if dmid not in seen_dep_ids:
                seen_dep_ids.add(dmid)
                ordering_deps.append((dep_meta, dep_snap))

    def _fail() -> tuple[
        list[tuple[str | None, str, bool]],
        list[JoinEdge],
        bool,
        list[tuple[Any, Any]],
    ]:
        return [], [], True, ordering_deps

    for item in meta.ordering or ():
        term = item.expression if type(item) is models.OrderBy else item
        if type(term) is models.F and type(term.name) is str:
            spec = base_schema.fields_by_lookup_name.get(term.name)
            if spec is None:
                return _fail()
            descending = False
            if type(item) is models.OrderBy:
                descending = item.descending
                base_schema.order_by_expressions[len(default_ordering)] = (
                    True if item.nulls_first else False if item.nulls_last else None
                )
            default_ordering.append((spec.parent_join_key, spec.column, descending))
            continue
        if not isinstance(item, str) or not item or item == "?":
            return _fail()
        descending = item.startswith("-")
        raw_name = item[1:] if descending else item
        if not raw_name:
            return _fail()

        if "__" not in raw_name:
            fk_spec = base_schema.forward_fks_by_name.get(raw_name)
            if fk_spec is not None:
                if fk_spec.target_model in building:
                    return _fail()
                target_schema = get_native_schema(fk_spec.target_model)
                if target_schema is None or not can_join_mti_target(
                    target_schema, fk_spec.target_join_col
                ):
                    return _fail()
                _record_ord_dep(fk_spec.target_model, target_schema)
                if target_schema.has_unsupported_default_ordering:
                    return _fail()
                if not target_schema.default_ordering:
                    default_ordering.append((fk_spec.parent_join_key, fk_spec.fk_col, descending))
                else:
                    fk_edge = JoinEdge(
                        join_key=fk_spec.fk_name,
                        parent_join_key=fk_spec.parent_join_key,
                        left_col=fk_spec.fk_col,
                        target_schema=target_schema,
                        right_col=fk_spec.target_join_col,
                        nullable=fk_spec.nullable,
                        is_multi_valued=False,
                        cache_name=fk_spec.fk_name,
                        reverse_cache_name=fk_spec.reverse_cache_name,
                    )
                    _chain_target_ordering(
                        fk_spec.fk_name,
                        fk_edge,
                        target_schema,
                        descending,
                        edges_by_key,
                        default_ordering,
                        owner=base_schema,
                    )
                continue

            if raw_name == "pk" and base_schema.is_composite_pk:
                for pspec in base_schema.pk_specs:
                    default_ordering.append((pspec.parent_join_key, pspec.column, descending))
                continue

            order_spec = base_schema.fields_by_lookup_name.get(raw_name)
            if order_spec is None:
                return _fail()
            default_ordering.append((order_spec.parent_join_key, order_spec.column, descending))
            continue

        parts = raw_name.split("__")
        if any(not p for p in parts):
            return _fail()

        cur_schema = base_schema
        cur_key: str | None = None
        hop_edges: list[JoinEdge] = []
        for seg in parts[:-1]:
            fk = cur_schema.forward_fks_by_name.get(seg)
            rev = None if fk else get_reverse_rels_by_query_name(cur_schema).get(seg)
            if fk is None:
                if rev is None:
                    edges, target, key, reason = resolve_m2m_hop_edges(
                        cur_schema, seg, cur_key, allow_multi_valued=True, for_select_related=False
                    )
                    if reason or not edges or target is None or key is None:
                        return _fail()
                    hop_edges.extend(edges)
                    cur_schema = target
                    cur_key = key
                    continue
                target_schema = building.get(rev.target_model)
                if target_schema is None:
                    target_schema = get_native_schema(rev.target_model)
                if target_schema is None or not can_join_mti_target(target_schema, rev.target_fk_col):
                    return _fail()
                next_key = seg if cur_key is None else f"{cur_key}__{seg}"
                hop_edges.append(reverse_join_edge(rev, next_key, cur_key, target_schema))
                if target_schema.is_mti:
                    hop_edges.extend(build_mti_target_parent_edges(target_schema, next_key, path_is_left=True))
                cur_schema = target_schema
                cur_key = next_key
                continue
            target_schema = building.get(fk.target_model)
            if target_schema is None:
                target_schema = get_native_schema(fk.target_model)
            if target_schema is None or not can_join_mti_target(target_schema, fk.target_join_col):
                return _fail()
            next_key = seg if cur_key is None else f"{cur_key}__{seg}"
            edge_parent_key = resolve_mti_join_key(cur_key, fk.parent_join_key)
            hop_edges.append(
                JoinEdge(
                    join_key=next_key,
                    parent_join_key=edge_parent_key,
                    left_col=fk.fk_col,
                    target_schema=target_schema,
                    right_col=fk.target_join_col,
                    nullable=fk.nullable,
                    is_multi_valued=False,
                    cache_name=fk.fk_name,
                    reverse_cache_name=fk.reverse_cache_name,
                )
            )
            if target_schema.is_mti:
                hop_edges.extend(
                    build_mti_target_parent_edges(
                        target_schema,
                        next_key,
                        path_is_left=any(e.nullable for e in hop_edges),
                    )
                )
            cur_schema = target_schema
            cur_key = next_key

        assert cur_key is not None and hop_edges
        leaf = parts[-1]
        leaf_fk = cur_schema.forward_fks_by_name.get(leaf)
        if leaf_fk is not None:
            if leaf_fk.target_model in building:
                return _fail()
            leaf_target = get_native_schema(leaf_fk.target_model)
            if leaf_target is None or not can_join_mti_target(
                leaf_target, leaf_fk.target_join_col
            ):
                return _fail()
            _record_ord_dep(leaf_fk.target_model, leaf_target)
            if leaf_target.has_unsupported_default_ordering:
                return _fail()
            for edge in hop_edges:
                if edge.join_key not in edges_by_key:
                    edges_by_key[edge.join_key] = edge
            leaf_fk_parent_jk = resolve_mti_join_key(cur_key, leaf_fk.parent_join_key)
            if not leaf_target.default_ordering:
                default_ordering.append((leaf_fk_parent_jk, leaf_fk.fk_col, descending))
            else:
                leaf_key = f"{cur_key}__{leaf_fk.fk_name}"
                leaf_edge = JoinEdge(
                    join_key=leaf_key,
                    parent_join_key=leaf_fk_parent_jk,
                    left_col=leaf_fk.fk_col,
                    target_schema=leaf_target,
                    right_col=leaf_fk.target_join_col,
                    nullable=leaf_fk.nullable,
                    is_multi_valued=False,
                    cache_name=leaf_fk.fk_name,
                    reverse_cache_name=leaf_fk.reverse_cache_name,
                )
                _chain_target_ordering(
                    leaf_key,
                    leaf_edge,
                    leaf_target,
                    descending,
                    edges_by_key,
                    default_ordering,
                    owner=base_schema,
                    path_is_left=any(e.nullable for e in hop_edges),
                )
            continue

        leaf_spec = cur_schema.fields_by_lookup_name.get(leaf)
        if leaf_spec is None:
            return _fail()
        if (
            rev is None
            and leaf_spec.parent_join_key is None
            and not hop_edges[-1].is_mti_parent
            and leaf_spec.column == hop_edges[-1].right_col
        ):
            for edge in hop_edges[:-1]:
                if edge.join_key not in edges_by_key:
                    edges_by_key[edge.join_key] = edge
            default_ordering.append(
                (hop_edges[-1].parent_join_key, hop_edges[-1].left_col, descending)
            )
            continue

        for edge in hop_edges:
            if edge.join_key not in edges_by_key:
                edges_by_key[edge.join_key] = edge
        default_ordering.append(
            (resolve_mti_join_key(cur_key, leaf_spec.parent_join_key), leaf_spec.column, descending)
        )

    return default_ordering, list(edges_by_key.values()), False, ordering_deps


def _is_supported_custom_key(spec: FieldSpec) -> bool:
    if not spec.is_custom_presave_ok:
        return False
    field = spec.field
    target = field.target_field if spec.is_foreign_key else field
    in_lookup = related_lookups.RelatedIn if spec.is_foreign_key else django_lookups.In
    exact = related_lookups.RelatedExact if spec.is_foreign_key else django_lookups.Exact
    return (
        isinstance(target, (models.CharField, models.BooleanField))
        and type(target).get_db_prep_value is models.Field.get_db_prep_value
        and field.get_lookup("in") is in_lookup
        and field.get_lookup("exact") is exact
    )


def _is_standard_field_class(field: models.Field) -> bool:
    return type(field).__module__.startswith("django.db.models.fields")


def _is_supported_pg_array_base_field(base_field: models.Field, depth: int = 0) -> bool:
    if depth >= 8:
        return False
    if _PgArrayField is not None and type(base_field) is _PgArrayField:
        return _is_standard_pg_array_field(base_field, depth + 1)
    if not _is_standard_field_class(base_field):
        return False
    if isinstance(base_field, (models.ForeignKey, models.AutoField)):
        return False
    if type(base_field) in (models.DateField, models.TimeField, models.DateTimeField):
        return True
    if type(base_field) is models.JSONField:
        return base_field.encoder is None and base_field.decoder is None
    if type(base_field).pre_save is not models.Field.pre_save:
        return False
    if hasattr(base_field, "from_db_value"):
        return False
    if _has_custom_placeholder(base_field):
        return False
    return isinstance(
        base_field,
        (
            *FAST_STR_FIELD_TYPES,
            *PG_ARRAY_INT_FIELD_TYPES,
            models.BooleanField,
            models.DecimalField,
            models.FloatField,
            models.UUIDField,
        ),
    )


def has_nested_datetime(field: models.Field) -> bool:
    if not hasattr(field, "base_field"):
        return False
    while hasattr(field, "base_field"):
        field = field.base_field
    return isinstance(field, models.DateTimeField)


def _is_standard_pg_array_field(field: models.Field, depth: int = 0) -> bool:
    if _PgArrayField is None or type(field) is not _PgArrayField:
        return False
    if hasattr(field, "from_db_value") and field.from_db_value != field._from_db_value:
        return False
    if type(field).pre_save is not models.Field.pre_save:
        return False
    base = getattr(field, "base_field", None)
    return isinstance(base, models.Field) and _is_supported_pg_array_base_field(base, depth)


def _is_standard_pg_range_field(field: models.Field) -> bool:
    if not _PG_STANDARD_RANGE_FIELD_TYPES or type(field) not in _PG_STANDARD_RANGE_FIELD_TYPES:
        return False
    if hasattr(field, "from_db_value"):
        return False
    return type(field).pre_save is models.Field.pre_save


def _is_standard_pg_hstore_field(field: models.Field) -> bool:
    if _PgHStoreField is None or type(field) is not _PgHStoreField:
        return False
    if hasattr(field, "from_db_value"):
        return False
    return type(field).pre_save is models.Field.pre_save


def _is_standard_pg_search_vector_field(field: models.Field) -> bool:
    if _PgSearchVectorField is None or type(field) is not _PgSearchVectorField:
        return False
    if hasattr(field, "from_db_value"):
        return False
    return type(field).pre_save is models.Field.pre_save


_SAVE_PREPARERS = {
    models.Field: models.Field.get_db_prep_save,
    models.AutoField: models.AutoField.get_db_prep_save,
    models.JSONField: models.JSONField.get_db_prep_save,
    models.ForeignKey: models.ForeignKey.get_db_prep_save,
}
if _PgArrayField is not None:
    _SAVE_PREPARERS[_PgArrayField] = _PgArrayField.get_db_prep_save


def _default_save_preparer(field: models.Field) -> Any:
    if isinstance(field, models.ForeignKey):
        return _SAVE_PREPARERS[models.ForeignKey]
    if isinstance(field, models.AutoField):
        return _SAVE_PREPARERS[models.AutoField]
    if isinstance(field, models.JSONField):
        return _SAVE_PREPARERS[models.JSONField]
    if _PgArrayField is not None and isinstance(field, _PgArrayField):
        return _SAVE_PREPARERS[_PgArrayField]
    return _SAVE_PREPARERS[models.Field]


def _save_fields(field: models.Field) -> Iterator[models.Field]:
    while True:
        yield field
        if isinstance(field, models.ForeignKey):
            field = field.target_field
        elif (
            _PgArrayField is not None
            and isinstance(field, _PgArrayField)
            and _SAVE_PREPARERS[_PgArrayField] is not _SAVE_PREPARERS[models.Field]
        ):
            field = field.base_field
        else:
            return


def has_custom_save_preparation(field: models.Field) -> bool:
    """Django passes the entire update expression through get_db_prep_save()."""
    return any(
        getattr(f.get_db_prep_save, "__func__", None) is not _default_save_preparer(f)
        for f in _save_fields(field)
    )


def _cache_save_preparers(schema: ModelNativeSchema) -> None:
    states = []
    methods = {}
    for spec in schema.concrete_fields:
        if spec.is_custom_presave_ok or spec.is_generated:
            continue
        for field in _save_fields(spec.field):
            if _is_standard_field_class(field) or spec.is_rich:
                states.append(field.__dict__)
                methods[type(field)] = _default_save_preparer(field)
    schema._save_states = tuple(states)
    schema._save_types = tuple(methods.items())


def get_write_schema(schema: ModelNativeSchema | None) -> ModelNativeSchema | None:
    """Keep temporary save hooks out of cached queries and read converters."""
    if schema is not None and not save_preparers_match(schema._save_states, schema._save_types):
        return _build_model_schema(schema.model, for_write=True)
    return schema


def _has_custom_placeholder(field: models.Field) -> bool:
    cls = type(field)
    for attr in ("get_placeholder_sql", "get_placeholder"):
        gp = getattr(cls, attr, None)
        if gp is None:
            continue
        pg_array_gp = (
            getattr(_PgArrayField, attr, None) if _PgArrayField is not None else None
        )
        if pg_array_gp is not None and gp is pg_array_gp:
            if not _is_standard_pg_array_field(field):
                return True
            continue
        pg_range_gp = (
            getattr(_PgRangeField, attr, None) if _PgRangeField is not None else None
        )
        if pg_range_gp is not None and gp is pg_range_gp:
            if not _is_standard_pg_range_field(field):
                return True
            continue
        bin_gp = getattr(models.BinaryField, attr, None)
        if bin_gp is not None and gp is bin_gp:
            continue
        return True
    return False


def _int_field_safe_bounds(ft: type[models.Field] | None) -> tuple[int | None, int | None]:
    if ft is None or ft is models.PositiveSmallIntegerField:
        return 0, 32767
    if ft is models.SmallIntegerField or ft is models.SmallAutoField:
        return -32768, 32767
    if ft is models.PositiveIntegerField:
        return 0, 2147483647
    if ft is models.IntegerField or ft is models.AutoField:
        return -2147483648, 2147483647
    if ft is models.PositiveBigIntegerField:
        return 0, None
    return None, None


def _normalize_const_json(value: Any) -> Any:
    if type(value) is tuple:
        return [_normalize_const_json(item) for item in value]
    if type(value) is list:
        return [_normalize_const_json(item) for item in value]
    if type(value) is dict:
        return {k: _normalize_const_json(v) for k, v in value.items()}
    return value


def _normalize_const_pg_array(base_field: models.Field, value: Any) -> tuple[bool, list[Any] | None]:
    if not isinstance(value, (list, tuple)):
        return False, None
    out: list[Any] = []
    if _PgArrayField is not None and type(base_field) is _PgArrayField:
        for el in value:
            if el is None:
                out.append(None)
            else:
                ok_sub, norm_sub = _normalize_const_pg_array(base_field.base_field, el)
                if not ok_sub or norm_sub is None:
                    return False, None
                out.append(norm_sub)
        return True, out
    if isinstance(base_field, models.BooleanField):
        for el in value:
            if el is None:
                out.append(None)
            elif type(el) is bool:
                out.append(el)
            else:
                return False, None
        return True, out
    if isinstance(base_field, PG_ARRAY_INT_FIELD_TYPES):
        lo, hi = _int_field_safe_bounds(type(base_field))
        for el in value:
            if el is None:
                out.append(None)
            elif type(el) is int:
                if (lo is not None and el < lo) or (hi is not None and el > hi):
                    return False, None
                out.append(el)
            else:
                return False, None
        return True, out
    if isinstance(base_field, FAST_STR_FIELD_TYPES):
        for el in value:
            if el is None:
                out.append(None)
            elif isinstance(el, str):
                out.append(str(el))
            else:
                return False, None
        return True, out
    if isinstance(base_field, models.FloatField):
        for el in value:
            if el is None:
                out.append(None)
            elif type(el) in (float, int) and math.isfinite(float(el)):
                out.append(float(el))
            else:
                return False, None
        return True, out
    if isinstance(base_field, models.UUIDField):
        for el in value:
            if el is None:
                out.append(None)
            elif isinstance(el, uuid.UUID):
                out.append(el)
            elif isinstance(el, str):
                try:
                    out.append(uuid.UUID(el))
                except (ValueError, AttributeError):
                    return False, None
            else:
                return False, None
        return True, out
    return False, None


def is_json_null(val: Any) -> bool:
    if JSONNullCls is not None and isinstance(val, JSONNullCls):
        return True
    if type(val) is Value and val.value is None:
        out_f = getattr(val, "_output_field_or_none", None)
        return isinstance(out_f, models.JSONField)
    return False


def _extract_const_db_default(field: models.Field) -> tuple[bool, Any, bool]:
    db_def = getattr(field, "db_default", models.NOT_PROVIDED)
    if db_def is models.NOT_PROVIDED:
        return False, None, False
    if is_json_null(db_def):
        return False, None, False
    is_pg_arr = _is_standard_pg_array_field(field)
    if isinstance(field, models.AutoField) or (not _is_standard_field_class(field) and not is_pg_arr):
        return False, None, False
    if type(db_def) is Value and db_def.value is None:
        db_def = None
    if db_def is None:
        if isinstance(field, models.FileField):
            return False, None, False
        return (bool(field.null), None, False)
    if isinstance(field, models.ForeignKey):
        target = getattr(field, "target_field", None)
        if target is None or not _is_standard_field_class(target):
            return False, None, False
        field = target
    if isinstance(db_def, (BaseExpression, Combinable)):
        if (
            type(db_def) is JSONObject
            and isinstance(field, models.JSONField)
            and not getattr(db_def, "source_expressions", ())
        ):
            db_def = {}
        elif type(db_def) is Value:
            ctor = getattr(db_def, "_constructor_args", None)
            explicit_of = (
                ctor[1].get("output_field")
                if isinstance(ctor, tuple) and len(ctor) == 2 and isinstance(ctor[1], dict)
                else None
            )
            if explicit_of is not None:
                compatible_json_of = (
                    isinstance(field, models.JSONField)
                    and type(explicit_of) is models.JSONField
                    and getattr(explicit_of, "encoder", None) is None
                    and getattr(explicit_of, "decoder", None) is None
                )
                compatible_arr_of = (
                    is_pg_arr
                    and _is_standard_pg_array_field(explicit_of)
                    and type(explicit_of.base_field) is type(field.base_field)
                )
                if not compatible_json_of and not compatible_arr_of:
                    return False, None, False
            db_def = db_def.value
        else:
            return False, None, False
    if is_pg_arr:
        ok_arr, norm_arr = _normalize_const_pg_array(field.base_field, db_def)
        if ok_arr and norm_arr is not None:
            return (True, norm_arr, True)
        return (False, None, False)
    if isinstance(field, models.BooleanField):
        return (type(db_def) is bool, db_def, False)
    if isinstance(field, FAST_INT_FIELD_TYPES):
        return (type(db_def) is int, db_def, False)
    if isinstance(field, FAST_STR_FIELD_TYPES):
        if isinstance(db_def, str):
            return (True, str(db_def), False)
        return (False, None, False)
    if isinstance(field, models.FileField):
        if isinstance(db_def, str):
            return (True, str(db_def), False)
        return (False, None, False)
    if isinstance(field, models.FloatField):
        if type(db_def) in (float, int) and math.isfinite(float(db_def)):
            return (True, float(db_def), False)
        return (False, None, False)
    if isinstance(field, models.DecimalField):
        if isinstance(db_def, Decimal) and db_def.is_finite():
            return (True, db_def, False)
        if type(db_def) is int:
            return (True, Decimal(db_def), False)
        return (False, None, False)
    if isinstance(field, models.DateTimeField):
        if type(db_def) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(db_def):
                return (False, None, False)
            return (True, db_def, False)
        return (False, None, False)
    if isinstance(field, models.DateField):
        return (type(db_def) is datetime.date, db_def, False)
    if isinstance(field, models.TimeField):
        return (type(db_def) is datetime.time and db_def.tzinfo is None, db_def, False)
    if isinstance(field, models.UUIDField):
        if isinstance(db_def, uuid.UUID):
            return (True, db_def, False)
        if isinstance(db_def, str):
            try:
                return (True, uuid.UUID(db_def), False)
            except (ValueError, AttributeError):
                return (False, None, False)
        return (False, None, False)
    if isinstance(field, models.JSONField):
        if getattr(field, "decoder", None) is not None:
            return (False, None, False)
        if _is_valid_const_json(db_def):
            norm = _normalize_const_json(db_def)
            return (True, norm, isinstance(norm, (dict, list)))
        return (False, None, False)
    if isinstance(field, models.BinaryField):
        if isinstance(db_def, (bytes, bytearray, memoryview)):
            return (True, bytes(db_def), False)
        return (False, None, False)
    if isinstance(field, models.GenericIPAddressField):
        if isinstance(db_def, str):
            return (True, str(db_def), False)
        return (False, None, False)
    if isinstance(field, models.DurationField):
        if isinstance(db_def, datetime.timedelta):
            return (True, db_def, False)
        return (False, None, False)
    return (False, None, False)


def _expr_db_default_kind(field: models.Field) -> str | None:
    if isinstance(field, models.ForeignKey):
        return None
    if not _is_standard_field_class(field):
        return None
    db_def = getattr(field, "db_default", models.NOT_PROVIDED)
    if db_def is models.NOT_PROVIDED:
        return None
    if isinstance(field, (models.DateTimeField, models.DateField)):
        if not field.primary_key and type(db_def) is Now:
            return "now"
        return None
    if isinstance(field, models.UUIDField):
        if (
            UUID4Cls is not None
            and type(db_def) is UUID4Cls
            and not getattr(db_def, "extra", None)
            and not getattr(db_def, "source_expressions", None)
        ):
            return "uuid4"
        if (
            UUID7Cls is not None
            and type(db_def) is UUID7Cls
            and not getattr(db_def, "extra", None)
            and not getattr(db_def, "source_expressions", None)
        ):
            return "uuid7"
        return None
    if isinstance(field, models.JSONField):
        if (
            not field.primary_key
            and is_json_null(db_def)
            and getattr(field, "decoder", None) is None
        ):
            return "json_null"
        return None
    return None


def _is_now_db_default_field(field: models.Field) -> bool:
    return _expr_db_default_kind(field) is not None


def _has_now_db_default(field: models.Field) -> bool:
    if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
        return False
    return _is_now_db_default_field(field)


_ORIG_TIMEZONE_NOW = timezone.now
_ORIG_DATETIME_CLS = datetime.datetime
_FROZEN_CLOCK_PROBE_NS = 50_000


def compute_auto_now_value(spec: FieldSpec) -> Any:
    if spec.is_datetime:
        return timezone.now()
    if spec.is_date:
        return datetime.date.today()
    return datetime.datetime.now().time()


def apply_bulk_auto_now_fields(
    objs_list: list[Any],
    auto_fields: tuple[FieldSpec, ...],
) -> None:
    if not auto_fields or not objs_list:
        return
    enforce_dt_monotonic = (
        len(objs_list) > 1
        and timezone.now is _ORIG_TIMEZONE_NOW
        and any(spec.is_datetime for spec in auto_fields)
    )
    prev_dt: datetime.datetime | None = None
    clock_frozen = False
    for obj in objs_list:
        obj_dt: datetime.datetime | None = None
        for spec in auto_fields:
            val = compute_auto_now_value(spec)
            if (
                enforce_dt_monotonic
                and not clock_frozen
                and spec.is_datetime
                and type(val) is _ORIG_DATETIME_CLS
            ):
                if prev_dt is not None and val <= prev_dt:
                    probe_start = time.monotonic_ns()
                    while val <= prev_dt:
                        val = compute_auto_now_value(spec)
                        if type(val) is not _ORIG_DATETIME_CLS:
                            clock_frozen = True
                            break
                        if val > prev_dt:
                            break
                        if time.monotonic_ns() - probe_start >= _FROZEN_CLOCK_PROBE_NS:
                            clock_frozen = True
                            break
                if obj_dt is None or val > obj_dt:
                    obj_dt = val
            setattr(obj, spec.attname, val)
        if obj_dt is not None:
            prev_dt = obj_dt


def resolve_const_db_default(spec: FieldSpec) -> Any:
    if spec.const_db_default_mutable:
        return copy.deepcopy(spec.const_db_default)
    return spec.const_db_default


def _build_field_spec(
    field: models.Field,
    *,
    json_fields: list[models.JSONField],
    parent_join_key: str | None = None,
    for_write: bool = False,
) -> FieldSpec:
    is_fk = isinstance(field, models.ForeignKey)
    target = field
    fk_chain_std = True
    while isinstance(target, models.ForeignKey):
        if not _is_standard_field_class(target):
            fk_chain_std = False
        target = target.target_field
    is_generated = bool(getattr(field, "generated", False))
    if is_generated:
        gen_out = getattr(field, "output_field", None)
        if isinstance(gen_out, models.Field):
            target = gen_out
    std = _is_standard_field_class(target) and fk_chain_std
    is_bool = isinstance(target, models.BooleanField)
    is_fast_int = not is_bool and isinstance(target, FAST_INT_FIELD_TYPES) and std
    is_fast_str = isinstance(target, FAST_STR_FIELD_TYPES) and std
    is_fast_float = isinstance(target, models.FloatField) and std
    is_decimal = isinstance(target, models.DecimalField) and std
    is_datetime = isinstance(target, models.DateTimeField) and std
    is_date = isinstance(target, models.DateField) and not is_datetime and std
    is_time = isinstance(target, models.TimeField) and std
    is_uuid = isinstance(target, models.UUIDField) and std
    is_json = isinstance(target, models.JSONField) and std
    if type(target) is models.JSONField:
        json_fields.append(target)
    is_binary = isinstance(target, models.BinaryField) and std
    is_ip = isinstance(target, models.GenericIPAddressField) and std
    is_duration = isinstance(target, models.DurationField) and std
    is_file = type(target) in (models.FileField, models.ImageField) and (
        not is_fk or _is_standard_field_class(field)
    )
    is_pg_array = (not is_fk) and _is_standard_pg_array_field(target)
    array_base_spec = _build_field_spec(target.base_field, json_fields=json_fields) if is_pg_array else None
    array_ndim = (1 + array_base_spec.array_ndim) if (is_pg_array and array_base_spec is not None) else (1 if is_pg_array else 0)
    is_pg_range = (not is_fk) and _is_standard_pg_range_field(target)
    is_pg_hstore = (not is_fk) and _is_standard_pg_hstore_field(target)
    is_pg_search_vector = (not is_fk) and _is_standard_pg_search_vector_field(target)
    is_rich = (
        is_decimal
        or is_date
        or is_datetime
        or is_time
        or is_uuid
        or is_json
        or is_binary
        or is_ip
        or is_duration
        or is_file
        or is_pg_array
        or is_pg_range
        or is_pg_hstore
        or is_pg_search_vector
    )
    custom_save = for_write and (std or is_rich) and not is_generated and has_custom_save_preparation(field)
    is_custom_presave_ok = custom_save or (
        not std
        and not is_file
        and not is_pg_array
        and not is_pg_range
        and not is_pg_hstore
        and not is_pg_search_vector
        and not isinstance(field, models.FileField)
        and not isinstance(target, models.FileField)
        and not isinstance(field, models.AutoField)
        and not isinstance(target, models.AutoField)
        and not is_generated
        and not _has_custom_placeholder(field)
        and not _has_custom_placeholder(target)
        and type(field).pre_save is models.Field.pre_save
        and (not is_fk or type(target).pre_save is models.Field.pre_save)
    )
    int_min, int_max = _int_field_safe_bounds(type(target)) if is_fast_int else (None, None)
    auto_now = (not is_fk) and (is_date or is_datetime or is_time) and bool(getattr(field, "auto_now", False))
    auto_now_add = (not is_fk) and (is_date or is_datetime or is_time) and bool(getattr(field, "auto_now_add", False))
    has_const_db_default, const_db_default, const_db_default_mutable = _extract_const_db_default(field)
    expr_db_default_kind = (
        None if (auto_now or auto_now_add) else _expr_db_default_kind(field)
    )
    has_now_db_default = expr_db_default_kind is not None
    if is_custom_presave_ok:
        fast_type_tag = 0
    elif is_fast_int:
        fast_type_tag = 1
    elif is_fast_str:
        fast_type_tag = 2
    elif is_bool and std:
        fast_type_tag = 3
    elif is_fast_float:
        fast_type_tag = 4
    else:
        fast_type_tag = 0
    field_cls = type(field)
    field_class_lookups_fn = (
        field_cls.get_class_lookups
        if field_cls.get_lookup is RegisterLookupMixin.get_lookup
        else None
    )
    has_dynamic_converter = (
        (hasattr(target, "from_db_value") and not is_pg_array and type(target) is not models.JSONField)
        or type(target).get_db_converters not in (
            models.Field.get_db_converters,
            models.DurationField.get_db_converters,
        )
        or (is_fk and type(field).get_db_converters is not models.ForeignKey.get_db_converters)
    )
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
        fast_type_tag=fast_type_tag,
        is_decimal=is_decimal,
        is_date=is_date,
        is_datetime=is_datetime,
        is_time=is_time,
        is_uuid=is_uuid,
        is_json=is_json,
        is_binary=is_binary,
        is_ip=is_ip,
        is_duration=is_duration,
        is_file=is_file,
        is_pg_array=is_pg_array,
        array_base_spec=array_base_spec,
        array_ndim=array_ndim,
        is_pg_range=is_pg_range,
        is_pg_hstore=is_pg_hstore,
        is_pg_search_vector=is_pg_search_vector,
        is_generated=is_generated,
        is_rich=is_rich,
        is_custom_presave_ok=is_custom_presave_ok,
        has_dynamic_converter=has_dynamic_converter,
        has_custom_converter=(
            has_dynamic_converter
            or (type(target) is models.JSONField and target.decoder is not None)
        ),
        int_min=int_min,
        int_max=int_max,
        parent_join_key=parent_join_key,
        auto_now=auto_now,
        auto_now_add=auto_now_add,
        has_const_db_default=has_const_db_default,
        const_db_default=const_db_default,
        const_db_default_mutable=const_db_default_mutable,
        has_now_db_default=has_now_db_default,
        expr_db_default_kind=expr_db_default_kind,
        field_class_lookups_fn=field_class_lookups_fn,
        field_dict=field.__dict__,
    )


_DJANGO_MODEL = models.Model
_MODEL_INIT = _DJANGO_MODEL.__init__
_MODEL_FROM_DB_FUNC = getattr(_DJANGO_MODEL.from_db, "__func__", None)
_MODEL_SAVE_BASE = _DJANGO_MODEL.save_base
_MODEL_BASE = ModelBase
_MODEL_DICT = _DJANGO_MODEL.__dict__
_MODEL_FROM_DB_DESC = _MODEL_DICT["from_db"]
_STD_MANAGER_CLS = models.Manager
_WEAK_KEY_DICT_CLS = weakref.WeakKeyDictionary
_CAN_NATIVE_CREATE_OK: tuple[bool, None] = (True, None)


def _has_standard_model_methods(model: type[models.Model]) -> bool:
    if model.__init__ is not _MODEL_INIT:
        return False
    return getattr(model.from_db, "__func__", None) is _MODEL_FROM_DB_FUNC


def _has_standard_save_methods(model: type[models.Model]) -> bool:
    return model.save is models.Model.save and model.save_base is _MODEL_SAVE_BASE


def has_standard_save_internals(model: type[models.Model]) -> bool:
    return (
        model.save_base is models.Model.save_base
        and model._save_table is models.Model._save_table
        and model._do_update is models.Model._do_update
        and model._do_insert is models.Model._do_insert
    )


def is_standard_insert_base_manager(model: type[models.Model]) -> bool:
    mgr = getattr(model, "_base_manager", None)
    if mgr is None:
        return False
    mgr_cls = type(mgr)
    if mgr_cls is models.Manager:
        return True
    if mgr_cls.__name__ == "StocheloManager" and mgr_cls.__module__ == "stochelo.queryset":
        return True
    qs_cls = getattr(mgr_cls, "_queryset_class", None)
    if qs_cls is None or getattr(qs_cls, "_insert", None) is not models.QuerySet._insert:
        return False
    mgr_insert = getattr(mgr_cls, "_insert", None)
    return mgr_insert is not None and getattr(mgr_insert, "__wrapped__", None) is models.QuerySet._insert


def is_standard_base_manager(model: type[models.Model]) -> bool:
    mgr = getattr(model, "_base_manager", None)
    if mgr is None:
        return False
    mgr_cls = type(mgr)
    if mgr_cls is models.Manager:
        return True
    if mgr_cls.__name__ == "StocheloManager" and mgr_cls.__module__ == "stochelo.queryset":
        return True
    if mgr_cls.get_queryset is not models.Manager.get_queryset:
        return False
    qs_cls = getattr(mgr_cls, "_queryset_class", None)
    if qs_cls is None:
        return False
    if (
        getattr(qs_cls, "_update", None) is not models.QuerySet._update
        or getattr(qs_cls, "_insert", None) is not models.QuerySet._insert
        or getattr(qs_cls, "filter", None) is not models.QuerySet.filter
        or getattr(qs_cls, "__init__", None) is not models.QuerySet.__init__
    ):
        return False
    mgr_insert = getattr(mgr_cls, "_insert", None)
    if mgr_insert is None or getattr(mgr_insert, "__wrapped__", None) is not models.QuerySet._insert:
        return False
    mgr_using = getattr(mgr_cls, "using", None)
    if mgr_using is None or getattr(mgr_using, "__wrapped__", None) is not models.QuerySet.using:
        return False
    return True


def resolve_model_from_db(model_cls: type[models.Model], fetch_mode: Any = None) -> Any:
    if not HAS_FETCH_MODES:
        return model_cls.from_db
    eff_mode = DEFAULT_FETCH_MODE if fetch_mode is None else fetch_mode
    if _django_get_from_db is not None:
        return _django_get_from_db(model_cls, eff_mode)
    return partial(model_cls.from_db, fetch_mode=eff_mode)


def apply_fetch_mode_to_models(
    objs: list[Any],
    fetch_mode: Any,
    rel_chain: list[tuple[str, int | None]] | tuple[tuple[str, int | None], ...] | None = None,
    *,
    base_peers: list[Any] | None = None,
    rel_peers: list[list[Any]] | None = None,
) -> None:
    if not HAS_FETCH_MODES or fetch_mode is None or fetch_mode is DEFAULT_FETCH_MODE or not objs:
        return
    track_peers = bool(getattr(fetch_mode, "track_peers", False))
    peers = base_peers if (track_peers and base_peers is not None) else ([] if track_peers else None)
    r_peers: list[list[Any]] | None = None
    if track_peers and rel_chain:
        r_peers = rel_peers if rel_peers is not None else [[] for _ in rel_chain]
    wref = weakref.ref
    if not rel_chain:
        if track_peers and peers is not None:
            for obj in objs:
                st = obj._state
                st.fetch_mode = fetch_mode
                peers.append(wref(obj))
                st.peers = peers
        else:
            for obj in objs:
                obj._state.fetch_mode = fetch_mode
        return
    for obj in objs:
        apply_fetch_mode_to_model(obj, fetch_mode, rel_chain, peers, r_peers)


def apply_fetch_mode_to_model(
    obj: Any,
    fetch_mode: Any,
    rel_chain: list[tuple[str, int | None]] | tuple[tuple[str, int | None], ...],
    peers: list[Any] | None,
    rel_peers: list[list[Any]] | None,
) -> None:
    st = obj._state
    st.fetch_mode = fetch_mode
    if peers is not None:
        peers.append(weakref.ref(obj))
        st.peers = peers
    if not rel_chain:
        return
    hydrated_rels: list[Any] = []
    for idx, (cache_name, parent_rel_idx) in enumerate(rel_chain):
        parent_obj = obj if parent_rel_idx is None else hydrated_rels[parent_rel_idx]
        if parent_obj is None:
            hydrated_rels.append(None)
            continue
        rel_obj = parent_obj._state.fields_cache.get(cache_name)
        hydrated_rels.append(rel_obj)
        if rel_obj is not None:
            rst = rel_obj._state
            rst.fetch_mode = fetch_mode
            if rel_peers is not None:
                rp = rel_peers[idx]
                rp.append(weakref.ref(rel_obj))
                rst.peers = rp


def hydrate_models_from_db(
    model_cls: type[models.Model],
    db_alias: str,
    field_attnames: tuple[str, ...],
    bool_mask: list[bool],
    rows: list[tuple[Any, ...]],
    *,
    ann_aliases: tuple[str, ...] = (),
    rel_payload: list[
        tuple[
            str,
            type[models.Model],
            tuple[str, ...],
            list[bool],
            int,
            int,
            str | None,
            int | None,
        ]
    ]
    | None = None,
    fetch_mode: Any = None,
    base_peers: list[Any] | None = None,
    rel_peers: list[list[Any]] | None = None,
) -> list[Any]:
    if not rows:
        return []

    n_fields = len(field_attnames)
    field_names_list = list(field_attnames)
    eff_fetch_mode = (
        (DEFAULT_FETCH_MODE if fetch_mode is None else fetch_mode) if HAS_FETCH_MODES else None
    )
    track_peers = bool(
        HAS_FETCH_MODES and eff_fetch_mode is not None and getattr(eff_fetch_mode, "track_peers", False)
    )
    peers = base_peers if (track_peers and base_peers is not None) else ([] if track_peers else None)
    from_db = resolve_model_from_db(model_cls, eff_fetch_mode)
    base_bool_indices = tuple(i for i in range(n_fields) if bool_mask[i])

    ann_entries: tuple[tuple[int, str, bool], ...] = (
        tuple(
            (n_fields + i, alias, bool_mask[n_fields + i])
            for i, alias in enumerate(ann_aliases) if alias != "pk"
        )
        if ann_aliases
        else ()
    )

    prepared_rels: list[
        tuple[str, Any, list[str], int, int, int, str | None, int | None, tuple[int, ...], list[Any] | None]
    ] = []
    if rel_payload:
        for rel_i, (
            cache_name,
            rel_cls,
            rel_attnames,
            rel_bool,
            col_start,
            pk_col_offset,
            rev_cache_name,
            parent_rel_idx,
        ) in enumerate(rel_payload):
            rel_len = len(rel_attnames)
            rel_bool_indices = tuple(i for i in range(rel_len) if rel_bool[i])
            rp = (
                (rel_peers[rel_i] if (rel_peers is not None and rel_i < len(rel_peers)) else [])
                if track_peers
                else None
            )
            prepared_rels.append(
                (
                    cache_name,
                    resolve_model_from_db(rel_cls, eff_fetch_mode),
                    list(rel_attnames),
                    col_start,
                    col_start + rel_len,
                    pk_col_offset,
                    rev_cache_name,
                    parent_rel_idx,
                    rel_bool_indices,
                    rp,
                )
            )

    wref = weakref.ref
    out: list[Any] = []
    for row in rows:
        if base_bool_indices:
            vals_l = list(row[:n_fields])
            for bi in base_bool_indices:
                v = vals_l[bi]
                if v in (1, 0):
                    vals_l[bi] = bool(v)
            base_vals: Any = tuple(vals_l)
        else:
            base_vals = row[:n_fields]

        obj = from_db(db_alias, field_names_list, base_vals)
        if track_peers and peers is not None:
            peers.append(wref(obj))
            obj._state.peers = peers

        if prepared_rels:
            hydrated_rels: list[Any] = []
            for (
                cache_name,
                rel_from_db,
                rel_field_names,
                col_start,
                col_end,
                pk_offset,
                rev_cache_name,
                parent_rel_idx,
                rel_bool_indices,
                rp,
            ) in prepared_rels:
                parent_obj = obj if parent_rel_idx is None else hydrated_rels[parent_rel_idx]
                if parent_obj is None:
                    hydrated_rels.append(None)
                    continue
                if row[pk_offset] is None:
                    parent_obj._state.fields_cache[cache_name] = None
                    hydrated_rels.append(None)
                    continue
                if rel_bool_indices:
                    rvals_l = list(row[col_start:col_end])
                    for bi in rel_bool_indices:
                        v = rvals_l[bi]
                        if v in (1, 0):
                            rvals_l[bi] = bool(v)
                    rel_vals: Any = tuple(rvals_l)
                else:
                    rel_vals = row[col_start:col_end]
                rel_obj = rel_from_db(db_alias, rel_field_names, rel_vals)
                if track_peers and rp is not None:
                    rp.append(wref(rel_obj))
                    rel_obj._state.peers = rp
                parent_obj._state.fields_cache[cache_name] = rel_obj
                if rev_cache_name is not None:
                    rel_obj._state.fields_cache[rev_cache_name] = parent_obj
                hydrated_rels.append(rel_obj)

        if ann_entries:
            for col_idx, alias, is_bool in ann_entries:
                val = row[col_idx]
                if is_bool and val in (1, 0):
                    val = bool(val)
                setattr(obj, alias, val)

        out.append(obj)

    return out


def has_standard_manager(model: type[models.Model]) -> bool:
    for attr in ("_default_manager", "_base_manager"):
        mgr = getattr(model, attr, None)
        if mgr is None:
            return False
        mgr_cls = type(mgr)
        if mgr_cls is models.Manager:
            continue
        if mgr_cls.__name__ == "StocheloManager" and mgr_cls.__module__ == "stochelo.queryset":
            continue
        return False
    return True


def _field_supports_native_insert(field: models.Field) -> bool:
    if getattr(field, "generated", False):
        return True
    if _has_custom_placeholder(field):
        return False
    if getattr(field, "db_default", models.NOT_PROVIDED) is not models.NOT_PROVIDED:
        ok_const, _, _ = _extract_const_db_default(field)
        if not ok_const and not _is_now_db_default_field(field):
            return False
    if isinstance(field, models.FileField):
        if type(field) is models.FileField:
            return True
        if type(field) is models.ImageField:
            return not field.width_field and not field.height_field
        return False
    if isinstance(field, models.AutoField):
        return _is_standard_field_class(field)
    if isinstance(field, models.ForeignKey):
        target = getattr(field, "target_field", None)
        if target is None or not _field_supports_native_insert(target):
            return False
        return type(field).pre_save is models.Field.pre_save
    if type(field).pre_save is models.Field.pre_save:
        return True
    if isinstance(field, (models.DateField, models.DateTimeField, models.TimeField)):
        return _is_standard_field_class(field)
    return False


def _build_mti_parent_tree(
    model: type[models.Model],
) -> tuple[tuple[JoinEdge, ...], dict[type[models.Model], str | None]] | None:
    meta = model._meta
    if not meta.parents or meta.proxy or meta.abstract:
        return None
    if getattr(meta, "is_composite_pk", False):
        return None
    pk = meta.pk
    if pk is None or getattr(pk, "model", None) is not model:
        return None

    parent_joins: list[JoinEdge] = []
    join_key_by_model: dict[type[models.Model], str | None] = {model: None}
    visiting: set[type[models.Model]] = {model}

    def _visit(cur_model: type[models.Model], cur_jk: str | None) -> bool:
        for parent_model, ptr_field in cur_model._meta.parents.items():
            if parent_model in visiting:
                return False
            if parent_model._meta.abstract or parent_model._meta.proxy:
                return False
            if (
                ptr_field is None
                or not isinstance(ptr_field, models.OneToOneField)
                or bool(ptr_field.null)
                or getattr(ptr_field, "column", None) is None
            ):
                return False
            target_field = getattr(ptr_field, "target_field", None)
            if target_field is None or getattr(target_field, "column", None) is None:
                return False
            if parent_model in join_key_by_model:
                continue
            parent_schema = get_native_schema(parent_model)
            if (
                parent_schema is None
                or target_field.column not in parent_schema.local_fields_by_column
            ):
                return False
            join_key = f"__mti_{len(parent_joins)}"
            parent_joins.append(
                JoinEdge(
                    join_key=join_key,
                    parent_join_key=cur_jk,
                    left_col=ptr_field.column,
                    target_schema=parent_schema,
                    right_col=target_field.column,
                    nullable=False,
                    is_multi_valued=False,
                    cache_name=ptr_field.name,
                    reverse_cache_name=None,
                    is_mti_parent=True,
                )
            )
            join_key_by_model[parent_model] = join_key
            visiting.add(parent_model)
            ok = _visit(parent_model, join_key)
            visiting.remove(parent_model)
            if not ok:
                return False
        return True

    if not _visit(model, None) or not parent_joins:
        return None
    return tuple(parent_joins), join_key_by_model


def _pg_write_casts(specs: tuple[FieldSpec, ...]) -> dict[str, str] | None:
    """Keep the PostgreSQL placeholder type with the column, even for NULL values."""
    casts = {}
    for spec in specs:
        if spec.is_pg_array:
            from stochelo.coverage_ext import _pg_array_cast_type

            cast = _pg_array_cast_type(spec.field.base_field)
            if cast is None:
                leaf = spec
                while leaf.array_base_spec is not None:
                    leaf = leaf.array_base_spec
                if leaf.is_json:
                    cast = "jsonb" + "[]" * spec.array_ndim
        elif spec.is_pg_range:
            from stochelo.coverage_ext import _pg_range_db_type

            cast = _pg_range_db_type(spec.field)
        elif spec.is_pg_hstore:
            cast = "hstore"
        else:
            continue
        if cast is not None:
            casts[spec.column] = cast
    return casts or None


def _build_model_schema(
    model: type[models.Model], *, for_write: bool = False
) -> ModelNativeSchema | None:
    meta = model._meta
    if meta.abstract:
        return None
    is_mti = False
    parent_joins: tuple[JoinEdge, ...] = ()
    parent_join_key_by_model: dict[type[models.Model], str | None] = {model: None}
    if meta.proxy:
        concrete = meta.concrete_model
        if concrete is None or concrete._meta.abstract:
            return None
        if concrete._meta.parents:
            mti_info = _build_mti_parent_tree(concrete)
            if mti_info is None:
                return None
            parent_joins, concrete_jk_map = mti_info
            parent_join_key_by_model = {model: None, **concrete_jk_map}
            is_mti = True
        else:
            parent_join_key_by_model[concrete] = None
    elif meta.parents:
        mti_info = _build_mti_parent_tree(model)
        if mti_info is None:
            return None
        parent_joins, parent_join_key_by_model = mti_info
        is_mti = True
    pk = meta.pk
    if pk is None:
        return None
    is_composite_pk = bool(getattr(meta, "is_composite_pk", False))
    if is_composite_pk:
        if is_mti:
            return None
        pk_fields_meta = getattr(meta, "pk_fields", None)
        if not pk_fields_meta or len(pk_fields_meta) < 2:
            return None
    elif getattr(pk, "column", None) is None:
        return None

    specs: list[FieldSpec] = []
    json_fields: list[models.JSONField] = []
    local_specs: list[FieldSpec] = []
    by_lookup: dict[str, FieldSpec] = {}
    by_column: dict[str, FieldSpec] = {}
    local_by_column: dict[str, FieldSpec] = {}
    forward_fks_by_name: dict[str, ForwardFkSpec] = {}

    for field in meta.concrete_fields:
        if getattr(field, "column", None) is None:
            return None
        if is_mti:
            if field.model not in parent_join_key_by_model:
                return None
            if field.column in by_column:
                return None
            p_jk = parent_join_key_by_model[field.model]
        else:
            p_jk = None
        spec = _build_field_spec(
            field, json_fields=json_fields, parent_join_key=p_jk, for_write=for_write
        )
        specs.append(spec)
        by_lookup[field.name] = spec
        by_lookup[field.attname] = spec
        by_column[field.column] = spec
        if p_jk is None:
            local_specs.append(spec)
            local_by_column[field.column] = spec
        if isinstance(field, models.ForeignKey) and getattr(field, "related_model", None) is not None:
            target_field = getattr(field, "target_field", None)
            if target_field is not None and getattr(target_field, "column", None) is not None:
                is_o2o = isinstance(field, models.OneToOneField)
                rev_cache = field.remote_field.cache_name if is_o2o else None
                is_plink = bool(getattr(field.remote_field, "parent_link", False))
                forward_fks_by_name[field.name] = ForwardFkSpec(
                    fk_name=field.name,
                    fk_attname=field.attname,
                    fk_col=field.column,
                    nullable=bool(field.null),
                    is_one_to_one=is_o2o,
                    reverse_cache_name=rev_cache,
                    target_model=field.related_model,
                    target_join_col=target_field.column,
                    target_attname=target_field.attname,
                    parent_join_key=p_jk,
                    is_parent_link=is_plink,
                )

    forward_foreign_objects_by_name: dict[str, ForwardForeignObjectSpec] = {}
    for field in meta.fields:
        if not _is_safe_standard_foreign_object(field):
            continue
        rel_model = getattr(field, "related_model", None)
        if not isinstance(rel_model, type) or not issubclass(rel_model, models.Model):
            continue
        try:
            joining = field.get_joining_fields()
        except Exception:
            continue
        if not joining:
            continue
        f_specs: list[FieldSpec] = []
        t_cols: list[str] = []
        t_atts: list[str] = []
        valid_fo = True
        for from_f, to_f in joining:
            f_col = getattr(from_f, "column", None)
            t_col = getattr(to_f, "column", None)
            t_att = getattr(to_f, "attname", None)
            if f_col is None or t_col is None or t_att is None:
                valid_fo = False
                break
            from_spec = by_column.get(f_col)
            if from_spec is None:
                valid_fo = False
                break
            f_specs.append(from_spec)
            t_cols.append(t_col)
            t_atts.append(t_att)
        if not valid_fo:
            continue
        is_o2o_fo = bool(getattr(field, "one_to_one", False))
        rev_cache_fo = (
            field.remote_field.cache_name
            if is_o2o_fo and getattr(field, "remote_field", None) is not None
            else None
        )
        forward_foreign_objects_by_name[field.name] = ForwardForeignObjectSpec(
            name=field.name,
            field=field,
            target_model=rel_model,
            from_specs=tuple(f_specs),
            to_cols=tuple(t_cols),
            to_attnames=tuple(t_atts),
            nullable=bool(field.null),
            is_one_to_one=is_o2o_fo,
            reverse_cache_name=rev_cache_fo,
        )

    if is_composite_pk:
        pk_specs_list: list[FieldSpec] = []
        pk_indices_list: list[int] = []
        for pk_f in meta.pk_fields:
            ps = by_lookup.get(pk_f.name)
            if ps is None or ps.parent_join_key is not None:
                return None
            pk_specs_list.append(ps)
            pk_indices_list.append(next(i for i, s in enumerate(specs) if s.attname == ps.attname))
        pk_specs = tuple(pk_specs_list)
        pk_indices = tuple(pk_indices_list)
        pk_spec = pk_specs[0]
        pk_index = pk_indices[0]
        pk_is_auto = False
    else:
        pk_spec = by_lookup.get(pk.name)
        if pk_spec is None or pk_spec.parent_join_key is not None:
            return None
        pk_index = next(i for i, s in enumerate(specs) if s.attname == pk_spec.attname)
        pk_specs = (pk_spec,)
        pk_indices = (pk_index,)
        by_lookup["pk"] = pk_spec
        pk_is_auto = isinstance(pk, models.AutoField)

    generated_fields = tuple(spec for spec in specs if spec.is_generated)
    generated_field_objs = frozenset(spec.field for spec in generated_fields)
    standard_insert_fields = (not is_mti) and meta.order_with_respect_to is None and all(
        _field_supports_native_insert(spec.field) for spec in specs
    )
    insert_fields_with_pk = tuple(spec for spec in specs if not spec.is_generated)
    insert_fields_without_pk = tuple(
        spec
        for spec in specs
        if not spec.is_generated and not (pk_is_auto and spec.column == pk_spec.column)
    )
    insert_columns_with_pk = tuple(spec.column for spec in insert_fields_with_pk)
    insert_columns_without_pk = tuple(spec.column for spec in insert_fields_without_pk)

    pg_write_casts = _pg_write_casts(insert_fields_with_pk)
    if is_mti:
        insert_sql_without_pk = ""
        insert_sql_with_pk = ""
    else:
        insert_sql_without_pk = compile_insert(
            meta.db_table,
            list(insert_columns_without_pk),
            1,
            pk_spec.column if pk_is_auto else None,
            pg_casts=pg_write_casts,
        )
        insert_sql_with_pk = compile_insert(
            meta.db_table,
            list(insert_columns_with_pk),
            1,
            None,
            pg_casts=pg_write_casts,
        )

    select_refs = tuple((spec.parent_join_key, spec.column) for spec in specs)
    default_select_items = tuple(("col", ref) for ref in select_refs)
    auto_now_fields = tuple(spec for spec in specs if spec.auto_now)
    auto_now_or_add_fields = tuple(spec for spec in specs if spec.auto_now or spec.auto_now_add)
    const_db_default_fields = tuple(spec for spec in specs if spec.has_const_db_default)
    const_db_default_field_objs = frozenset(spec.field for spec in const_db_default_fields)
    now_db_default_fields = tuple(spec for spec in specs if spec.has_now_db_default)
    now_db_default_field_objs = frozenset(spec.field for spec in now_db_default_fields)
    file_fields = tuple(
        spec
        for spec in specs
        if spec.is_file
        and not spec.is_foreign_key
        and type(spec.field).pre_save is models.FileField.pre_save
    )
    allowed_db_returning_field_objs = (
        const_db_default_field_objs
        | now_db_default_field_objs
        | generated_field_objs
        | frozenset(
            spec.field
            for spec in specs
            if (spec.auto_now or spec.auto_now_add) and _is_now_db_default_field(spec.field)
        )
    )
    has_custom_descriptor = (
        (
            not is_composite_pk
            and type(pk).get_pk_value_on_save is not models.Field.get_pk_value_on_save
        )
        or any(
            spec.is_custom_presave_ok
            and not spec.is_file
            and (desc := getattr(model, spec.attname, None)) is not None
            and type(desc) not in (DeferredAttribute, ForeignKeyDeferredAttribute)
            for spec in specs
        )
    )
    all_fields_with_pk_fast = all(spec.fast_type_tag != 0 for spec in insert_fields_with_pk)
    all_fields_without_pk_fast = all(spec.fast_type_tag != 0 for spec in insert_fields_without_pk)
    all_fields_with_pk_rich_ok = all(
        spec.fast_type_tag != 0 or spec.is_rich or spec.is_custom_presave_ok
        for spec in insert_fields_with_pk
    )
    all_fields_without_pk_rich_ok = all(
        spec.fast_type_tag != 0 or spec.is_rich or spec.is_custom_presave_ok
        for spec in insert_fields_without_pk
    )
    has_tz_sensitive_field = any(
        spec.is_datetime
        or has_nested_datetime(spec.field)
        or (
            not _is_standard_field_class(spec.field)
            and not spec.is_pg_array
            and not spec.is_pg_range
            and not spec.is_pg_hstore
            and not spec.is_pg_search_vector
            and not spec.is_generated
        )
        or (spec.is_foreign_key and not _is_standard_field_class(spec.field.target_field))
        for spec in specs
    )
    schema = ModelNativeSchema(
        model=model,
        table=meta.db_table,
        pk_column=pk_spec.column,
        pk_spec=pk_spec,
        pk_index=pk_index,
        pk_is_auto=pk_is_auto,
        has_foreign_keys=any(spec.is_foreign_key for spec in specs),
        forward_fks_by_name=forward_fks_by_name,
        forward_foreign_objects_by_name=forward_foreign_objects_by_name,
        concrete_fields=tuple(specs),
        callable_default_attnames=tuple(
            spec.attname for spec in specs if spec.field.has_default() and callable(spec.field.default)
        ),
        attnames=tuple(spec.attname for spec in specs),
        columns=tuple(spec.column for spec in specs),
        bool_mask=tuple(spec.is_boolean for spec in specs),
        fields_by_lookup_name=by_lookup,
        fields_by_column=by_column,
        default_ordering=(),
        has_unsupported_default_ordering=False,
        standard_model_methods=_has_standard_model_methods(model),
        standard_save_methods=_has_standard_save_methods(model),
        standard_insert_fields=standard_insert_fields,
        insert_fields_without_pk=insert_fields_without_pk,
        insert_columns_without_pk=insert_columns_without_pk,
        insert_attnames_without_pk=tuple(spec.attname for spec in insert_fields_without_pk),
        insert_type_tags_without_pk=tuple(spec.fast_type_tag for spec in insert_fields_without_pk),
        insert_fields_with_pk=insert_fields_with_pk,
        insert_columns_with_pk=insert_columns_with_pk,
        insert_attnames_with_pk=tuple(spec.attname for spec in insert_fields_with_pk),
        insert_type_tags_with_pk=tuple(spec.fast_type_tag for spec in insert_fields_with_pk),
        insert_sql_without_pk=insert_sql_without_pk,
        insert_sql_with_pk=insert_sql_with_pk,
        pg_write_casts=pg_write_casts,
        native_schema=None,  # type: ignore[arg-type]
        is_mti=is_mti,
        parent_joins=parent_joins,
        select_refs=select_refs,
        local_concrete_fields=tuple(local_specs),
        local_fields_by_column=local_by_column,
        col_index_by_column={spec.column: idx for idx, spec in enumerate(specs)},
        parent_join_key_by_model=parent_join_key_by_model,
        default_select_items=default_select_items,
        auto_now_fields=auto_now_fields,
        auto_now_or_add_fields=auto_now_or_add_fields,
        const_db_default_fields=const_db_default_fields,
        const_db_default_field_objs=const_db_default_field_objs,
        now_db_default_fields=now_db_default_fields,
        now_db_default_field_objs=now_db_default_field_objs,
        file_fields=file_fields,
        generated_fields=generated_fields,
        generated_field_objs=generated_field_objs,
        is_composite_pk=is_composite_pk,
        pk_specs=pk_specs,
        pk_indices=pk_indices,
        allowed_db_returning_field_objs=allowed_db_returning_field_objs,
        has_custom_descriptor=has_custom_descriptor,
        has_sqlite_column_tags=any("[" in col and "]" in col for col in by_column),
        custom_converter_columns=frozenset(spec.column for spec in specs if spec.has_custom_converter),
        has_dynamic_converters=any(spec.has_dynamic_converter for spec in specs),
        json_fields=tuple(json_fields),
        all_fields_with_pk_fast=all_fields_with_pk_fast,
        all_fields_without_pk_fast=all_fields_without_pk_fast,
        all_fields_with_pk_rich_ok=all_fields_with_pk_rich_ok,
        all_fields_without_pk_rich_ok=all_fields_without_pk_rich_ok,
        has_tz_sensitive_field=has_tz_sensitive_field,
    )
    building = _get_building_schemas()
    building[model] = schema
    try:
        (
            default_ordering,
            default_ordering_edges,
            has_unsupported_default_ordering,
            ordering_deps,
        ) = _resolve_default_ordering(schema, meta, building)
    finally:
        building.pop(model, None)

    schema.default_ordering = tuple(default_ordering)
    schema.default_ordering_edges = tuple(default_ordering_edges)
    schema.has_multi_valued_default_ordering = any(edge.is_multi_valued for edge in default_ordering_edges)
    schema.has_unsupported_default_ordering = has_unsupported_default_ordering
    schema._ordering_deps = tuple(ordering_deps)
    local_col_pairs = [(spec.column, spec.nullable) for spec in local_specs]
    schema._join_target_cols = local_col_pairs
    schema.native_schema = NativeSchema(
        meta.db_table,
        local_col_pairs,
        default_ordering,
        pk_spec.column,
        group_by_pk=schema.can_group_by_pk,
        default_nulls=schema.order_by_expressions or None,
        fixed_ordering=schema.fixed_ordering or None,
    )
    concrete_model = meta.concrete_model if meta.proxy else model
    concrete_opts = concrete_model._meta
    has_disallowed_db_ret = bool(
        concrete_opts.db_returning_fields
        and any(
            f != concrete_opts.pk and f not in allowed_db_returning_field_objs
            for f in concrete_opts.db_returning_fields
        )
    )
    schema._model_weakref = weakref.ref(model)
    schema._model_dict = model.__dict__
    schema._direct_model_subclass = model.__bases__ == (models.Model,)
    schema._concrete_model = concrete_model
    schema._concrete_is_auto_created = bool(concrete_opts.auto_created)
    schema._can_fast_direct_create_static = (
        (not has_custom_descriptor) and schema.standard_model_methods and schema.standard_save_methods
    )
    if is_mti:
        schema._can_native_create_static_reason = "model_inheritance_or_proxy"
    elif not standard_insert_fields or has_disallowed_db_ret:
        schema._can_native_create_static_reason = "custom_field_presave_or_default"
    else:
        schema._can_native_create_static_reason = None

    if not is_mti:
        base_plan = NativeQueryPlan(schema.native_schema)
        schema._base_native_plan = base_plan
        schema._base_qs_dict = {
            "model": model,
            "_db": None,
            "_hints": None,
            "_query": None,
            "_result_cache": None,
            "_sticky_filter": False,
            "_for_write": False,
            "_prefetch_related_lookups": (),
            "_prefetch_done": False,
            "_known_related_objects": None,
            "_iterable_class": ModelIterable,
            "_fields": None,
            "_defer_next_filter": False,
            "_deferred_filter": None,
            **(
                {"_fetch_mode": DEFAULT_FETCH_MODE, "_cloning_enabled": True}
                if HAS_FETCH_MODES
                else {}
            ),
            "_native_plan": base_plan,
            "_native_ops": _OPS_EMPTY,
            "_native_schema": schema,
            "_native_select_keys": schema.attnames,
            "_native_select_refs": select_refs,
            "_native_select_items": default_select_items,
        }
        single_proj: dict[
            str,
            tuple[
                tuple[str, ...],
                tuple[tuple[None, str], ...],
                tuple[tuple[str, tuple[None, str]], ...],
                str,
                bool,
            ],
        ] = {}
        for lkp_name, fspec in by_lookup.items():
            ref = (None, fspec.column)
            valid_named = (
                lkp_name.isidentifier()
                and not keyword.iskeyword(lkp_name)
                and not lkp_name.startswith("_")
            )
            single_proj[lkp_name] = (
                (lkp_name,),
                (ref,),
                (("col", ref),),
                fspec.column,
                valid_named,
            )
        schema._local_single_col_proj = single_proj
        schema._local_projection_preserves_ordering = not forward_fks_by_name and all(
            "__" not in name for name in by_lookup
        )
        schema._attnames_valid_named = len(set(schema.attnames)) == len(schema.attnames) and all(
            k.isidentifier() and not keyword.iskeyword(k) and not k.startswith("_")
            for k in schema.attnames
        )
        if specs:
            first_ref = select_refs[0]
            schema._flat_empty_proj = (
                (specs[0].attname,),
                (first_ref,),
                (("col", first_ref),),
                [first_ref],
            )
    if not for_write:
        _cache_save_preparers(schema)
    return schema


def get_native_schema(model: type[models.Model] | None) -> ModelNativeSchema | None:
    try:
        entry = model.__dict__["_stochelo_schema_entry"]  # type: ignore[union-attr]
    except (AttributeError, KeyError):
        if not isinstance(model, type) or not issubclass(model, models.Model):
            return None
    else:
        if type(model) is _MODEL_BASE or isinstance(model, type):
            cur_ord = entry[1].ordering
            snap = entry[2]
            if not cur_ord if snap is None else cur_ord == snap:
                deps = entry[3]
                if not deps or _ordering_deps_valid(deps):
                    return entry[0]
        else:
            return None
        if not issubclass(model, models.Model):
            return None
    meta = model._meta
    ord_snap = _snapshot_ordering(meta.ordering)
    schema = _build_model_schema(model)
    ord_deps = schema._ordering_deps if schema is not None else ()
    setattr(model, "_stochelo_schema_entry", (schema, meta, ord_snap, ord_deps))
    return schema


def default_ordering_may_join(query: sql.Query) -> bool:
    if query.order_by or query.extra_order_by or not query.default_ordering or not query.model:
        return False
    if not query.get_meta().ordering:
        return False
    schema = get_native_schema(query.model)
    return schema is None or schema.has_unsupported_default_ordering or schema.has_multi_valued_default_ordering


def _get_single_column_target(field: Any) -> Any:
    if getattr(field, "column", None) is None:
        return None
    return getattr(field, "target_field", None)


def _through_query_name(through: type[models.Model], field: models.ForeignKey) -> str | None:
    if through._meta.auto_created or field.remote_field.hidden:
        return None
    return field.related_query_name()


def _get_relation_maps(
    schema: ModelNativeSchema,
) -> tuple[
    dict[str, ReverseRelSpec],
    dict[str, ReverseRelSpec],
    dict[str, M2MRelSpec],
    dict[str, M2MRelSpec],
]:
    model = schema.model
    meta = model._meta
    rel_objs = meta.related_objects
    m2m_fields = meta.many_to_many
    cached = schema._rel_entry
    if cached is not None and cached[0] is rel_objs and cached[1] is m2m_fields:
        return cached[2]
    model_cached = model.__dict__.get("_stochelo_rel_entry")
    if model_cached is not None and model_cached[0] is rel_objs and model_cached[1] is m2m_fields:
        schema._rel_entry = model_cached
        return model_cached[2]

    by_query_name: dict[str, ReverseRelSpec] = {}
    by_accessor: dict[str, ReverseRelSpec] = {}
    m2m_by_accessor: dict[str, M2MRelSpec] = {}
    m2m_by_query_name: dict[str, M2MRelSpec] = {}

    for rel in rel_objs:
        if isinstance(rel, ManyToOneRel):
            fk_field = rel.field
            if not isinstance(fk_field, models.ForeignKey):
                continue
            target_field = getattr(fk_field, "target_field", None)
            if target_field is None or getattr(target_field, "column", None) is None:
                continue
            if getattr(fk_field, "column", None) is None:
                continue
            related_model = rel.related_model
            if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
                continue
            is_o2o = isinstance(rel, OneToOneRel)
            qname = rel.name
            accessor = rel.get_accessor_name()
            cache_name = rel.cache_name
            if not qname or not accessor or accessor.endswith("+"):
                continue
            src_jk = schema.parent_join_key_by_model.get(target_field.model) if schema.is_mti else None
            if schema.is_mti and target_field.model not in schema.parent_join_key_by_model:
                continue
            spec = ReverseRelSpec(
                query_name=qname,
                accessor_name=accessor,
                cache_name=cache_name,
                is_one_to_one=is_o2o,
                source_col=target_field.column,
                source_attname=target_field.attname,
                target_model=related_model,
                target_fk_col=fk_field.column,
                target_fk_attname=fk_field.attname,
                target_fk_name=fk_field.name,
                target_fk_field=fk_field,
                source_join_key=src_jk,
                is_parent_link=bool(getattr(fk_field.remote_field, "parent_link", False)),
            )
            by_query_name[qname] = spec
            by_accessor[accessor] = spec
        elif isinstance(rel, ManyToManyRel):
            m2m_field = rel.field
            through = getattr(rel, "through", None)
            if through is None or through._meta.proxy or through._meta.concrete_model is not through:
                continue
            is_hidden = bool(rel.hidden)
            accessor = None if is_hidden else rel.get_accessor_name()
            if not is_hidden and (not accessor or accessor.endswith("+")):
                continue
            qname = rel.name
            if is_hidden and (not isinstance(qname, str) or not qname or qname == "+"):
                continue
            related_model = rel.related_model
            if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
                continue
            try:
                from_field = through._meta.get_field(m2m_field.m2m_reverse_field_name())
                to_field = through._meta.get_field(m2m_field.m2m_field_name())
            except Exception:
                continue
            if from_field == to_field:
                continue
            from_target = _get_single_column_target(from_field)
            to_target = _get_single_column_target(to_field)
            if (
                getattr(from_field, "column", None) is None
                or getattr(to_field, "column", None) is None
                or getattr(from_field, "null", False)
                or getattr(to_field, "null", False)
                or from_target is None
                or to_target is None
                or getattr(from_target, "column", None) is None
                or getattr(to_target, "column", None) is None
            ):
                continue
            src_jk_m2m_r = (
                schema.parent_join_key_by_model.get(from_target.model) if schema.is_mti else None
            )
            if schema.is_mti and from_target.model not in schema.parent_join_key_by_model:
                continue
            eff_qname = qname or accessor
            assert eff_qname is not None
            spec = M2MRelSpec(
                query_name=eff_qname,
                accessor_name=accessor or "",
                cache_name=rel.cache_name if not is_hidden and rel.cache_name else eff_qname,
                reverse_query_name=m2m_field.name,
                source_col=from_target.column,
                source_attname=from_target.attname,
                target_model=related_model,
                target_pk_col=to_target.column,
                through_model=through,
                through_table=through._meta.db_table,
                through_from_col=from_field.column,
                through_to_col=to_field.column,
                is_reverse=True,
                source_join_key=src_jk_m2m_r,
                through_query_name=_through_query_name(through, from_field),
                is_auto_created=bool(through._meta.auto_created),
            )
            if not is_hidden and accessor:
                m2m_by_accessor[accessor] = spec
            if qname and (is_hidden or not qname.endswith("+")):
                m2m_by_query_name[qname] = spec

    for m2m_field in m2m_fields:
        remote = getattr(m2m_field, "remote_field", None)
        through = getattr(remote, "through", None) if remote is not None else None
        if through is None or through._meta.proxy or through._meta.concrete_model is not through:
            continue
        related_model = m2m_field.related_model
        if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
            continue
        try:
            from_field = through._meta.get_field(m2m_field.m2m_field_name())
            to_field = through._meta.get_field(m2m_field.m2m_reverse_field_name())
        except Exception:
            continue
        if from_field == to_field:
            continue
        from_target = _get_single_column_target(from_field)
        to_target = _get_single_column_target(to_field)
        if (
            getattr(from_field, "column", None) is None
            or getattr(to_field, "column", None) is None
            or getattr(from_field, "null", False)
            or getattr(to_field, "null", False)
            or from_target is None
            or to_target is None
            or getattr(from_target, "column", None) is None
            or getattr(to_target, "column", None) is None
        ):
            continue
        rev_qname = m2m_field.related_query_name()
        if not rev_qname or rev_qname == "+":
            rev_qname = None
        src_jk_m2m_f = (
            schema.parent_join_key_by_model.get(from_target.model) if schema.is_mti else None
        )
        if schema.is_mti and from_target.model not in schema.parent_join_key_by_model:
            continue
        spec = M2MRelSpec(
            query_name=m2m_field.name,
            accessor_name=m2m_field.name,
            cache_name=m2m_field.name,
            reverse_query_name=rev_qname,
            source_col=from_target.column,
            source_attname=from_target.attname,
            target_model=related_model,
            target_pk_col=to_target.column,
            through_model=through,
            through_table=through._meta.db_table,
            through_from_col=from_field.column,
            through_to_col=to_field.column,
            is_reverse=False,
            source_join_key=src_jk_m2m_f,
            through_query_name=_through_query_name(through, from_field),
            is_auto_created=bool(through._meta.auto_created),
        )
        m2m_by_accessor[m2m_field.name] = spec
        m2m_by_query_name[m2m_field.name] = spec

    maps = (by_query_name, by_accessor, m2m_by_accessor, m2m_by_query_name)
    rel_entry = (rel_objs, m2m_fields, maps)
    schema._rel_entry = rel_entry
    setattr(model, "_stochelo_rel_entry", rel_entry)
    return maps


def _is_safe_standard_foreign_object(field: Any) -> bool:
    if not isinstance(field, models.ForeignObject) or isinstance(field, models.ForeignKey):
        return False
    cls = type(field)
    if (
        cls.get_extra_restriction is not models.ForeignObject.get_extra_restriction
        or cls.get_extra_descriptor_filter is not models.ForeignObject.get_extra_descriptor_filter
        or cls.get_joining_fields is not models.ForeignObject.get_joining_fields
    ):
        return False
    rel_model = getattr(field, "related_model", None)
    return isinstance(rel_model, type) and issubclass(rel_model, models.Model)


def _extract_through_joining_fields(field: Any) -> tuple[bool, list[tuple[Any, Any]] | None]:
    if isinstance(field, models.ForeignKey):
        t_f = getattr(field, "target_field", None)
        if (
            getattr(field, "column", None) is None
            or t_f is None
            or getattr(t_f, "column", None) is None
        ):
            return False, None
        return False, [(field, t_f)]
    if _is_safe_standard_foreign_object(field):
        try:
            joining = list(field.get_joining_fields())
        except Exception:
            return False, None
        if not joining:
            return False, None
        for from_f, to_f in joining:
            if getattr(from_f, "column", None) is None or getattr(to_f, "column", None) is None:
                return False, None
        return True, joining
    return False, None


def _get_foreign_object_relation_maps(
    schema: ModelNativeSchema,
) -> tuple[
    dict[str, ReverseForeignObjectSpec],
    dict[str, M2MForeignObjectSpec],
]:
    model = schema.model
    meta = model._meta
    rel_objs = meta.related_objects
    m2m_fields = meta.many_to_many
    cached = schema._fo_rel_entry
    if cached is not None and cached[0] is rel_objs and cached[1] is m2m_fields:
        return cached[2]
    model_cached = model.__dict__.get("_stochelo_fo_rel_entry")
    if model_cached is not None and model_cached[0] is rel_objs and model_cached[1] is m2m_fields:
        schema._fo_rel_entry = model_cached
        return model_cached[2]

    rev_by_qname: dict[str, ReverseForeignObjectSpec] = {}
    m2m_by_qname: dict[str, M2MForeignObjectSpec] = {}

    for rel in rel_objs:
        if isinstance(rel, ForeignObjectRel) and not isinstance(rel, ManyToManyRel):
            fo_field = rel.field
            if not _is_safe_standard_foreign_object(fo_field):
                continue
            related_model = rel.related_model
            if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
                continue
            qname = rel.name
            accessor = rel.get_accessor_name()
            cache_name = rel.cache_name
            if not qname or not accessor or qname.endswith("+") or accessor.endswith("+"):
                continue
            try:
                joining = fo_field.get_joining_fields()
            except Exception:
                continue
            if not joining:
                continue
            src_cols: list[str] = []
            src_jks: list[str | None] = []
            tgt_cols: list[str] = []
            valid = True
            for from_f, to_f in joining:
                f_col = getattr(from_f, "column", None)
                t_col = getattr(to_f, "column", None)
                if f_col is None or t_col is None:
                    valid = False
                    break
                if schema.is_mti:
                    if to_f.model not in schema.parent_join_key_by_model:
                        valid = False
                        break
                    s_jk = schema.parent_join_key_by_model[to_f.model]
                else:
                    s_jk = None
                src_cols.append(t_col)
                src_jks.append(s_jk)
                tgt_cols.append(f_col)
            if not valid:
                continue
            rev_by_qname[qname] = ReverseForeignObjectSpec(
                query_name=qname,
                accessor_name=accessor,
                cache_name=cache_name,
                is_one_to_one=isinstance(rel, OneToOneRel),
                target_model=related_model,
                source_cols=tuple(src_cols),
                source_join_keys=tuple(src_jks),
                target_cols=tuple(tgt_cols),
                target_fo_field=fo_field,
            )
        elif isinstance(rel, ManyToManyRel):
            m2m_field = rel.field
            through = getattr(rel, "through", None)
            if through is None or through._meta.proxy or through._meta.concrete_model is not through:
                continue
            is_hidden = bool(rel.hidden)
            accessor = None if is_hidden else rel.get_accessor_name()
            if not is_hidden and (not accessor or accessor.endswith("+")):
                continue
            qname = rel.name
            if not isinstance(qname, str) or not qname or qname == "+" or (not is_hidden and qname.endswith("+")):
                continue
            related_model = rel.related_model
            if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
                continue
            try:
                from_field = through._meta.get_field(m2m_field.m2m_reverse_field_name())
                to_field = through._meta.get_field(m2m_field.m2m_field_name())
            except Exception:
                continue
            if from_field == to_field:
                continue
            from_is_fo, from_joining = _extract_through_joining_fields(from_field)
            to_is_fo, to_joining = _extract_through_joining_fields(to_field)
            if not (from_is_fo or to_is_fo) or from_joining is None or to_joining is None:
                continue
            src_cols = []
            src_jks = []
            th_from_cols = []
            valid = True
            for th_f, self_f in from_joining:
                if schema.is_mti:
                    if self_f.model not in schema.parent_join_key_by_model:
                        valid = False
                        break
                    s_jk = schema.parent_join_key_by_model[self_f.model]
                else:
                    s_jk = None
                src_cols.append(self_f.column)
                src_jks.append(s_jk)
                th_from_cols.append(th_f.column)
            if not valid:
                continue
            th_to_cols = [th_f.column for th_f, _ in to_joining]
            tgt_cols = [tgt_f.column for _, tgt_f in to_joining]
            m2m_by_qname[qname] = M2MForeignObjectSpec(
                query_name=qname,
                through_model=through,
                target_model=related_model,
                source_cols=tuple(src_cols),
                source_join_keys=tuple(src_jks),
                through_from_cols=tuple(th_from_cols),
                through_to_cols=tuple(th_to_cols),
                target_cols=tuple(tgt_cols),
                through_to_nullable=bool(to_field.null),
            )

    for m2m_field in m2m_fields:
        remote = getattr(m2m_field, "remote_field", None)
        through = getattr(remote, "through", None) if remote is not None else None
        if through is None or through._meta.proxy or through._meta.concrete_model is not through:
            continue
        related_model = m2m_field.related_model
        if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
            continue
        try:
            from_field = through._meta.get_field(m2m_field.m2m_field_name())
            to_field = through._meta.get_field(m2m_field.m2m_reverse_field_name())
        except Exception:
            continue
        if from_field == to_field:
            continue
        from_is_fo, from_joining = _extract_through_joining_fields(from_field)
        to_is_fo, to_joining = _extract_through_joining_fields(to_field)
        if not (from_is_fo or to_is_fo) or from_joining is None or to_joining is None:
            continue
        src_cols = []
        src_jks = []
        th_from_cols = []
        valid = True
        for th_f, self_f in from_joining:
            if schema.is_mti:
                if self_f.model not in schema.parent_join_key_by_model:
                    valid = False
                    break
                s_jk = schema.parent_join_key_by_model[self_f.model]
            else:
                s_jk = None
            src_cols.append(self_f.column)
            src_jks.append(s_jk)
            th_from_cols.append(th_f.column)
        if not valid:
            continue
        th_to_cols = [th_f.column for th_f, _ in to_joining]
        tgt_cols = [tgt_f.column for _, tgt_f in to_joining]
        m2m_by_qname[m2m_field.name] = M2MForeignObjectSpec(
            query_name=m2m_field.name,
            through_model=through,
            target_model=related_model,
            source_cols=tuple(src_cols),
            source_join_keys=tuple(src_jks),
            through_from_cols=tuple(th_from_cols),
            through_to_cols=tuple(th_to_cols),
            target_cols=tuple(tgt_cols),
            through_to_nullable=bool(to_field.null),
        )

    maps = (rev_by_qname, m2m_by_qname)
    fo_entry = (rel_objs, m2m_fields, maps)
    schema._fo_rel_entry = fo_entry
    setattr(model, "_stochelo_fo_rel_entry", fo_entry)
    return maps


def get_reverse_foreign_objects_by_query_name(
    schema: ModelNativeSchema,
) -> dict[str, ReverseForeignObjectSpec]:
    return _get_foreign_object_relation_maps(schema)[0]


def get_m2m_foreign_objects_by_query_name(
    schema: ModelNativeSchema,
) -> dict[str, M2MForeignObjectSpec]:
    return _get_foreign_object_relation_maps(schema)[1]


def get_reverse_rels_by_query_name(schema: ModelNativeSchema) -> dict[str, ReverseRelSpec]:
    return _get_relation_maps(schema)[0]


def get_reverse_rels_by_accessor(schema: ModelNativeSchema) -> dict[str, ReverseRelSpec]:
    return _get_relation_maps(schema)[1]


def get_m2m_rels_by_accessor(schema: ModelNativeSchema) -> dict[str, M2MRelSpec]:
    return _get_relation_maps(schema)[2]


def get_m2m_rels_by_query_name(schema: ModelNativeSchema) -> dict[str, M2MRelSpec]:
    return _get_relation_maps(schema)[3]


def _signal_has_listeners(sig: Any, model: type[models.Model], model_wref: Any) -> bool:
    if not sig.receivers:
        return False
    if sig.use_caching and not sig._dead_receivers:
        cache = sig.sender_receivers_cache
        if type(cache) is _WEAK_KEY_DICT_CLS:
            if cache.data.get(model_wref) is _NO_RECEIVERS:
                return False
        elif cache.get(model) is _NO_RECEIVERS:
            return False
    return sig.has_listeners(model)


def can_hydrate_model_natively(schema: ModelNativeSchema) -> bool:
    if not schema.standard_model_methods:
        return False
    model = schema.model
    if schema._direct_model_subclass:
        md = schema._model_dict
        if (
            "__init__" in md
            or "from_db" in md
            or _DJANGO_MODEL.__init__ is not _MODEL_INIT
            or _MODEL_DICT["from_db"] is not _MODEL_FROM_DB_DESC
        ):
            if (
                model.__init__ is not _MODEL_INIT
                or getattr(model.from_db, "__func__", None) is not _MODEL_FROM_DB_FUNC
            ):
                return False
    elif (
        model.__init__ is not _MODEL_INIT
        or getattr(model.from_db, "__func__", None) is not _MODEL_FROM_DB_FUNC
    ):
        return False
    if pre_init.receivers and _signal_has_listeners(pre_init, model, schema._model_weakref):
        return False
    if post_init.receivers and _signal_has_listeners(post_init, model, schema._model_weakref):
        return False
    return True


def can_fast_direct_create(schema: ModelNativeSchema) -> bool:
    if not schema._can_fast_direct_create_static:
        return False
    model = schema.model
    if schema._direct_model_subclass:
        md = schema._model_dict
        if (
            "__init__" in md
            or "from_db" in md
            or "save" in md
            or "save_base" in md
            or _DJANGO_MODEL.__init__ is not _MODEL_INIT
            or _MODEL_DICT["from_db"] is not _MODEL_FROM_DB_DESC
            or _DJANGO_MODEL.save_base is not _MODEL_SAVE_BASE
        ):
            if (
                model.__init__ is not _MODEL_INIT
                or getattr(model.from_db, "__func__", None) is not _MODEL_FROM_DB_FUNC
                or model.save is not _DJANGO_MODEL.save
                or model.save_base is not _MODEL_SAVE_BASE
            ):
                return False
    elif (
        model.__init__ is not _MODEL_INIT
        or getattr(model.from_db, "__func__", None) is not _MODEL_FROM_DB_FUNC
        or model.save is not _DJANGO_MODEL.save
        or model.save_base is not _MODEL_SAVE_BASE
    ):
        return False
    if pre_init.receivers and _signal_has_listeners(pre_init, model, schema._model_weakref):
        return False
    if post_init.receivers and _signal_has_listeners(post_init, model, schema._model_weakref):
        return False
    if (
        not schema._concrete_is_auto_created
        and pre_save.receivers
        and _signal_has_listeners(pre_save, model, schema._model_weakref)
    ):
        return False
    return True


def can_native_create(schema: ModelNativeSchema) -> tuple[bool, str | None]:
    static_reason = schema._can_native_create_static_reason
    if static_reason is not None:
        return False, static_reason
    model = schema.model
    if schema._direct_model_subclass:
        md = schema._model_dict
        if (
            "save_base" in md
            or "_save_table" in md
            or "_do_update" in md
            or "_do_insert" in md
        ) and not has_standard_save_internals(model):
            return False, "custom_save_or_init"
    elif not has_standard_save_internals(model):
        return False, "custom_save_or_init"
    concrete = schema._concrete_model
    try:
        mgr = concrete._base_manager
    except AttributeError:
        return False, "custom_save_or_init"
    if type(mgr) is not _STD_MANAGER_CLS and not is_standard_insert_base_manager(concrete):
        return False, "custom_save_or_init"
    return _CAN_NATIVE_CREATE_OK


def can_native_bulk_create(schema: ModelNativeSchema) -> tuple[bool, str | None]:
    static_reason = schema._can_native_create_static_reason
    if static_reason is not None:
        return False, static_reason
    return _CAN_NATIVE_CREATE_OK


def can_native_delete(schema: ModelNativeSchema) -> tuple[bool, str | None]:
    if schema.is_mti:
        return False, "model_inheritance_or_proxy"
    model = schema.model
    wref = schema._model_weakref
    if (pre_delete.receivers and _signal_has_listeners(pre_delete, model, wref)) or (
        post_delete.receivers and _signal_has_listeners(post_delete, model, wref)
    ):
        return False, "has_signals"
    opts = model._meta
    if opts.many_to_many:
        return False, "has_cascade_or_private_relations"
    if any(hasattr(field, "bulk_related_objects") for field in opts.private_fields):
        return False, "has_cascade_or_private_relations"
    if any(
        rel.field.remote_field.on_delete not in DELETION_SKIP_COLLECTION
        for rel in get_candidate_relations_to_delete(opts)
    ):
        return False, "has_cascade_or_private_relations"
    return True, None


_STANDARD_JSON_DECODER = models.JSONField.from_db_value
_STANDARD_CONVERTERS = (BaseDatabaseOperations.get_db_converters,)
if SQLiteOperations is not None:
    _STANDARD_CONVERTERS += (SQLiteOperations.get_db_converters,)


def uses_standard_json_decoder(field: models.JSONField) -> bool:
    return type(field).from_db_value is _STANDARD_JSON_DECODER and "from_db_value" not in field.__dict__


def has_custom_json_decoder(schema: ModelNativeSchema) -> bool:
    if models.JSONField.from_db_value is not _STANDARD_JSON_DECODER:
        return True
    for field in schema.json_fields:
        if field.decoder is not None or "from_db_value" in field.__dict__:
            return True
    return False


def query_uses_custom_json_decoder(
    schema: ModelNativeSchema, joins: dict[str, JoinEdge]
) -> bool:
    if schema.json_fields and has_custom_json_decoder(schema):
        return True
    for edge in joins.values():
        target = edge.target_schema
        if target.json_fields and has_custom_json_decoder(target):
            return True
    return False


def uses_standard_db_converters(ops: Any) -> bool:
    return getattr(ops.get_db_converters, "__func__", None) in _STANDARD_CONVERTERS


def get_converter_cache(schema: ModelNativeSchema, connection: Any) -> _ConverterCache | None:
    ops = connection.ops
    if not uses_standard_db_converters(ops) or (schema.json_fields and has_custom_json_decoder(schema)):
        return None
    use_tz = bool(settings.USE_TZ)
    cache = schema._converter_cache
    if cache is not None and cache.ops() is ops and cache.use_tz == use_tz:
        return cache
    cache = _ConverterCache(weakref.ref(ops), use_tz)
    schema._converter_cache = cache
    return cache


def resolve_field_converter(
    target_schema: ModelNativeSchema,
    column: str,
    connection: Any,
    cache: _ConverterCache | None = None,
) -> tuple[bool, tuple[Any, list[Any]] | None]:
    if cache is None:
        cache = get_converter_cache(target_schema, connection)
    if cache is not None:
        cached = cache.columns.get(column)
        if cached is not None:
            return cached

    spec = target_schema.local_fields_by_column[column]
    if cache is not None and connection.vendor == "sqlite" and spec.fast_type_tag == 3:
        res: tuple[bool, tuple[Any, list[Any]] | None] = (True, None)
    else:
        col_expr = spec.field.get_col(target_schema.table)
        ops = connection.ops
        combined = ops.get_db_converters(col_expr) + col_expr.get_db_converters(connection)
        if combined and cache is not None and not spec.has_dynamic_converter:
            combined = [
                MethodType(fn.__func__, weakref.proxy(ops))
                if isinstance(fn, MethodType) and fn.__self__ is ops
                else fn
                for fn in combined
            ]
        res = (False, (col_expr, combined) if combined else None)
    if cache is not None and not spec.has_dynamic_converter:
        cache.columns[column] = res
    return res


def resolve_colref_converters(
    base_schema: ModelNativeSchema,
    col_refs: tuple[tuple[str | None, str], ...],
    joins_by_key: dict[str, JoinEdge],
    connection: Any,
) -> tuple[tuple[bool, ...], list[tuple[int, Any, list[Any]]]]:
    cache = get_converter_cache(base_schema, connection)
    if cache is not None and col_refs is base_schema.select_refs and cache.full is not None:
        return cache.full

    bool_mask: list[bool] = []
    converters: list[tuple[int, Any, list[Any]]] = []

    for idx, (join_key, column) in enumerate(col_refs):
        target_schema = base_schema if join_key is None else joins_by_key[join_key].target_schema
        is_bool, conv_entry = resolve_field_converter(
            target_schema, column, connection, cache if join_key is None else None
        )
        bool_mask.append(is_bool)
        if conv_entry is not None:
            col_expr, combined = conv_entry
            converters.append((idx, col_expr, combined))

    result = (tuple(bool_mask), converters)
    if (
        cache is not None
        and col_refs is base_schema.select_refs
        and not base_schema.has_dynamic_converters
    ):
        cache.full = result
    return result


def resolve_column_converters(
    schema: ModelNativeSchema,
    columns: tuple[str, ...],
    connection: Any,
) -> tuple[tuple[bool, ...], list[tuple[int, Any, list[Any]]]]:
    refs = tuple((None, col) for col in columns)
    return resolve_colref_converters(schema, refs, {}, connection)


_RUST_STD_LOOKUPS: tuple[tuple[str, int, type], ...] = (
    ("exact", 1 << 0, django_lookups.Exact),
    ("isnull", 1 << 1, django_lookups.IsNull),
    ("in", 1 << 2, django_lookups.In),
    ("gt", 1 << 3, django_lookups.GreaterThan),
    ("gte", 1 << 4, django_lookups.GreaterThanOrEqual),
    ("lt", 1 << 5, django_lookups.LessThan),
    ("lte", 1 << 6, django_lookups.LessThanOrEqual),
    ("range", 1 << 7, django_lookups.Range),
    ("iexact", 1 << 8, django_lookups.IExact),
    ("contains", 1 << 9, django_lookups.Contains),
    ("icontains", 1 << 10, django_lookups.IContains),
    ("startswith", 1 << 11, django_lookups.StartsWith),
    ("istartswith", 1 << 12, django_lookups.IStartsWith),
    ("endswith", 1 << 13, django_lookups.EndsWith),
    ("iendswith", 1 << 14, django_lookups.IEndsWith),
)

_RUST_STD_LOOKUP_MASK_CACHE: dict[type, tuple[dict[str, Any], int]] = {}


def _compute_std_lookup_mask(field_cls: type, class_lookups: dict[str, Any]) -> int:
    cached = _RUST_STD_LOOKUP_MASK_CACHE.get(field_cls)
    if cached is not None and cached[0] is class_lookups:
        return cached[1]
    mask = 0
    for name, bit, expected in _RUST_STD_LOOKUPS:
        actual = class_lookups.get(name)
        if actual is None:
            continue
        if actual is expected or (
            isinstance(actual, type)
            and issubclass(actual, expected)
            and actual.__module__
            in ("django.db.models.lookups", "django.db.models.fields.related_lookups")
        ):
            mask |= bit
    if len(_RUST_STD_LOOKUP_MASK_CACHE) >= 512:
        _RUST_STD_LOOKUP_MASK_CACHE.clear()
    _RUST_STD_LOOKUP_MASK_CACHE[field_cls] = (class_lookups, mask)
    return mask


def _collect_related_field_names(related_model: type[models.Model]) -> list[str]:
    names: list[str] = ["pk"]
    for rf in related_model._meta.get_fields():
        rname = getattr(rf, "name", None)
        if isinstance(rname, str) and rname:
            names.append(rname)
        ratt = getattr(rf, "attname", None)
        if isinstance(ratt, str) and ratt and ratt != rname:
            names.append(ratt)
    return names


def get_target_rust_schema(
    model: type[models.Model],
) -> tuple[ModelNativeSchema, RustSchemaMeta] | None:
    target_schema = get_native_schema(model)
    if target_schema is None:
        return None
    if target_schema.is_mti and not target_schema.parent_joins:
        return None
    return target_schema, get_rust_schema_meta(target_schema)


def _build_rust_schema_meta(schema: ModelNativeSchema) -> RustSchemaMeta:
    local_cols = [(s.column, s.nullable) for s in schema.local_concrete_fields]
    spec_to_idx: dict[int, int] = {}
    field_specs_payload: list[tuple[Any, ...]] = []
    field_indices: dict[str, int] = {}

    for lookup_name, spec in schema.fields_by_lookup_name.items():
        sid = id(spec)
        idx = spec_to_idx.get(sid)
        if idx is None:
            idx = len(field_specs_payload)
            spec_to_idx[sid] = idx
            flags = (
                (1 if spec.nullable else 0)
                | (2 if spec.is_uuid else 0)
                | (4 if spec.is_foreign_key else 0)
                | (8 if spec.is_file else 0)
                | (16 if spec.is_date else 0)
                | (32 if spec.is_datetime else 0)
                | (64 if spec.is_decimal else 0)
                | (128 if spec.is_json else 0)
                | (256 if spec.is_pg_array else 0)
                | (512 if spec.is_binary else 0)
                | (1024 if spec.is_time else 0)
            )
            if spec.is_foreign_key:
                fk = spec.field
                fk_rel_model = fk.related_model._meta.concrete_model
                rel_pk = fk.related_model._meta.pk
                fk_target_att = (
                    None
                    if rel_pk is not None and fk.target_field == rel_pk
                    else fk.target_field.attname
                )
                fk_target_col = fk.target_field.column
                target_field = fk
                while isinstance(target_field, models.ForeignKey):
                    target_field = target_field.target_field
                fk_rel_names = _collect_related_field_names(fk.related_model)
            else:
                fk_rel_model = None
                fk_target_att = None
                fk_target_col = None
                target_field = spec.field
                fk_rel_names = []
            cl_fn = spec.field_class_lookups_fn
            if cl_fn is not None:
                expected_cl = cl_fn()
                std_mask = _compute_std_lookup_mask(type(spec.field), expected_cl)
            else:
                expected_cl = None
                std_mask = 0
            fdict = spec.field_dict if spec.field_dict is not None else spec.field.__dict__
            field_specs_payload.append(
                (
                    spec.name,
                    spec.column,
                    spec.parent_join_key,
                    spec.fast_type_tag,
                    spec.int_min,
                    spec.int_max,
                    flags,
                    fk_rel_model,
                    fk_target_att,
                    fk_rel_names,
                    target_field,
                    fdict,
                    cl_fn,
                    expected_cl,
                    std_mask,
                    fk_target_col,
                )
            )
        field_indices[lookup_name] = idx

    forward_fk_payload: list[tuple[Any, ...]] = []
    for fk_spec in schema.forward_fks_by_name.values():
        if fk_spec.is_parent_link:
            continue
        t_model = fk_spec.target_model
        t_meta = t_model._meta
        if t_meta.abstract:
            continue
        forward_fk_payload.append(
            (
                fk_spec.fk_name,
                fk_spec.fk_col,
                t_meta.db_table,
                fk_spec.target_join_col,
                fk_spec.nullable,
                fk_spec.parent_join_key,
                fk_spec.reverse_cache_name,
                t_model,
                t_model.__dict__,
                t_meta,
                _collect_related_field_names(t_model),
            )
        )

    rev_by_qname, _, _, m2m_by_qname = _get_relation_maps(schema)
    model_meta = schema.model._meta
    rel_objs = model_meta.related_objects
    m2m_fields = model_meta.many_to_many

    reverse_fk_payload: list[tuple[Any, ...]] = []
    for rev in rev_by_qname.values():
        t_model = rev.target_model
        t_meta = t_model._meta
        if t_meta.abstract:
            continue
        reverse_fk_payload.append(
            (
                rev.query_name,
                rev.cache_name,
                rev.source_col,
                rev.source_join_key,
                t_meta.db_table,
                rev.target_fk_col,
                rev.is_one_to_one,
                rev.target_fk_name if rev.is_one_to_one else None,
                t_model,
                t_model.__dict__,
                t_meta,
                _collect_related_field_names(t_model),
            )
        )

    m2m_rel_payload: list[tuple[Any, ...]] = []
    for m2m in m2m_by_qname.values():
        th_model = m2m.through_model
        th_meta = th_model._meta
        t_model = m2m.target_model
        t_meta = t_model._meta
        if (
            th_meta.abstract
            or (not th_meta.proxy and th_meta.parents)
            or t_meta.abstract
        ):
            continue
        m2m_rel_payload.append(
            (
                m2m.query_name,
                m2m.cache_name,
                m2m.source_col,
                m2m.source_join_key,
                m2m.through_table,
                m2m.through_from_col,
                m2m.through_to_col,
                th_model,
                th_model.__dict__,
                th_meta,
                t_meta.db_table,
                m2m.target_pk_col,
                t_model,
                t_model.__dict__,
                t_meta,
                _collect_related_field_names(t_model),
                m2m.through_query_name,
            )
        )

    mti_parent_payload: list[tuple[Any, ...]] = []
    if schema.is_mti and schema.parent_joins:
        is_linear_mti = all(
            p_edge.parent_join_key
            == (None if depth == 0 else schema.parent_joins[depth - 1].join_key)
            for depth, p_edge in enumerate(schema.parent_joins)
        )
        if is_linear_mti:
            for depth, p_edge in enumerate(schema.parent_joins):
                p_model = p_edge.target_schema.model
                mti_parent_payload.append(
                    (
                        depth,
                        p_edge.left_col,
                        p_edge.right_col,
                        p_edge.target_schema.table,
                        p_edge.cache_name,
                        p_model,
                        p_model.__dict__,
                        p_model._meta,
                    )
                )

    return RustSchemaMeta(
        schema.table,
        schema.is_mti,
        local_cols,
        field_specs_payload,
        field_indices,
        forward_fk_payload,
        reverse_fk_payload,
        m2m_rel_payload,
        schema.model,
        model_meta.__dict__,
        rel_objs,
        m2m_fields,
        schema.pk_spec.attname,
        JoinEdge,
        get_target_rust_schema,
        settings,
        mti_parent_payload,
    )


def get_rust_schema_meta(schema: ModelNativeSchema) -> RustSchemaMeta:
    meta = schema.__dict__.get("_rust_schema_meta")
    if meta is not None and not meta.is_stale():
        return meta
    meta = _build_rust_schema_meta(schema)
    schema.__dict__["_rust_schema_meta"] = meta
    return meta


_FAST_CREATE_UNSET = object()
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1


def _fast_create_kind_tag(spec: FieldSpec) -> int:
    if spec.is_custom_presave_ok:
        return 0
    if spec.is_fast_int:
        return 1
    if spec.is_fast_str:
        return 2
    if spec.is_boolean and spec.fast_type_tag == 3:
        return 3
    if spec.is_fast_float:
        return 4
    if spec.is_uuid:
        return 5
    if spec.is_date:
        return 6
    if spec.is_datetime:
        return 7
    if spec.is_time:
        return 8
    if spec.is_decimal:
        return 9
    if spec.is_json:
        return 10
    if spec.is_binary:
        return 11
    if spec.is_duration:
        return 12
    if spec.is_ip:
        return 13
    return 0


def _static_default_matches_kind(kind_tag: int, val: Any, json_custom_enc: bool) -> bool:
    if val is None:
        return True
    if kind_tag == 1:
        return isinstance(val, int) and not isinstance(val, bool) and _I64_MIN <= int(val) <= _I64_MAX
    if kind_tag == 2:
        return isinstance(val, str)
    if kind_tag == 3:
        return type(val) is bool
    if kind_tag == 4:
        return (type(val) is float and math.isfinite(val)) or (
            type(val) is int and math.isfinite(float(val))
        )
    if kind_tag == 5:
        return isinstance(val, uuid.UUID)
    if kind_tag == 6:
        return type(val) is datetime.date
    if kind_tag == 7:
        return type(val) is datetime.datetime
    if kind_tag == 8:
        return type(val) is datetime.time and val.tzinfo is None
    if kind_tag == 9:
        return isinstance(val, Decimal) and val.is_finite()
    if kind_tag == 10:
        return json_custom_enc or _is_valid_const_json(val)
    if kind_tag == 11:
        return isinstance(val, (bytes, bytearray, memoryview))
    if kind_tag == 12:
        return type(val) is datetime.timedelta
    if kind_tag == 13:
        return type(val) is str
    return False


def _make_deepcopy_callable(template: Any) -> Any:
    def _clone() -> Any:
        return copy.deepcopy(template)

    return _clone


def _build_fast_create_meta(schema: ModelNativeSchema) -> NativeFastCreateMeta | None:
    if (
        schema.is_mti
        or schema.is_composite_pk
        or schema.generated_fields
        or not schema.standard_model_methods
        or not schema.standard_insert_fields
        or schema.has_custom_descriptor
        or schema.file_fields
    ):
        return None

    model = schema.model
    opts = model._meta
    if any(getattr(f, "is_relation", False) for f in opts.private_fields):
        return None

    fields = schema.concrete_fields
    n = len(fields)
    pk_idx = schema.pk_index
    if len(schema.insert_fields_with_pk) != n:
        return None
    if schema.pk_is_auto:
        if (
            len(schema.insert_fields_without_pk) != n - 1
            or tuple(s.attname for s in schema.insert_fields_without_pk)
            != schema.attnames[:pk_idx] + schema.attnames[pk_idx + 1 :]
        ):
            return None
    if tuple(s.attname for s in schema.insert_fields_with_pk) != schema.attnames:
        return None

    for spec in fields:
        att_desc = getattr(model, spec.attname, None)
        if (
            att_desc is not None
            and type(att_desc) not in (DeferredAttribute, ForeignKeyDeferredAttribute)
            and hasattr(att_desc, "__set__")
        ):
            return None
        if spec.is_foreign_key:
            fk_desc = getattr(model, spec.name, None)
            if type(fk_desc) not in (ForwardManyToOneDescriptor, ForwardOneToOneDescriptor):
                return None
        elif spec.name != spec.attname:
            name_desc = getattr(model, spec.name, None)
            if name_desc is not None and hasattr(name_desc, "__set__"):
                return None

    has_any_db_default = False
    field_entries: list[tuple[Any, ...]] = []
    kwarg_entries: list[tuple[str, int, bool]] = []
    seen_kw: set[str] = set()

    for idx, spec in enumerate(fields):
        kind_tag = _fast_create_kind_tag(spec)
        if kind_tag == 0:
            return None

        field_obj = spec.field
        target_field = field_obj.target_field if spec.is_foreign_key else field_obj
        if getattr(field_obj, "db_default", models.NOT_PROVIDED) is not models.NOT_PROVIDED:
            has_any_db_default = True

        fk_rel_model = None
        fk_target_pk_att = None
        fk_target_att = None
        fk_rev_cache = None
        if spec.is_foreign_key:
            fk_spec = schema.forward_fks_by_name.get(spec.name)
            if fk_spec is None:
                return None
            fk_rel_model = fk_spec.target_model
            rel_pk = getattr(fk_rel_model._meta, "pk", None)
            if rel_pk is None:
                return None
            fk_target_pk_att = rel_pk.attname
            fk_target_att = fk_spec.target_attname
            fk_rev_cache = fk_spec.reverse_cache_name

        json_custom_enc = bool(spec.is_json and getattr(target_field, "encoder", None) is not None)
        needs_prep_field = kind_tag in (7, 9, 10, 11, 13)
        db_prep_field = target_field if needs_prep_field else None

        def_obj: Any = None
        if spec.auto_now or spec.auto_now_add:
            if spec.is_datetime:
                def_tag = 3
            elif spec.is_date:
                def_tag = 4
            elif spec.is_time:
                def_tag = 5
            else:
                def_tag = 7
        elif field_obj.default is not models.NOT_PROVIDED:
            raw_d = field_obj.default
            if callable(raw_d):
                if spec.is_foreign_key:
                    def_tag = 7
                else:
                    def_tag = 2
                    def_obj = raw_d
            elif raw_d is None:
                def_tag = 0
            elif isinstance(raw_d, (models.Model, BaseExpression, Combinable, DatabaseDefault)):
                def_tag = 7
            elif _static_default_matches_kind(kind_tag, raw_d, json_custom_enc):
                def_tag = 1
                def_obj = raw_d
            else:
                def_tag = 7
        elif spec.has_now_db_default:
            def_tag = 6
        elif spec.has_const_db_default:
            if spec.const_db_default_mutable:
                def_tag = 2
                def_obj = _make_deepcopy_callable(spec.const_db_default)
            elif spec.const_db_default is None:
                def_tag = 0
            elif _static_default_matches_kind(kind_tag, spec.const_db_default, json_custom_enc):
                def_tag = 1
                def_obj = spec.const_db_default
            else:
                def_tag = 7
        else:
            raw_d = field_obj.get_default()
            if raw_d is None:
                def_tag = 0
            elif isinstance(raw_d, DatabaseDefault):
                def_tag = 7
            elif _static_default_matches_kind(kind_tag, raw_d, json_custom_enc):
                def_tag = 1
                def_obj = raw_d
            else:
                def_tag = 7

        default_sqlite_db: Any = None
        if def_tag == 1 and def_obj is not None:
            if kind_tag == 1 and type(def_obj) is int:
                default_sqlite_db = def_obj
            elif kind_tag == 2 and type(def_obj) is str:
                default_sqlite_db = def_obj
            elif kind_tag == 3 and type(def_obj) is bool:
                default_sqlite_db = def_obj
            elif kind_tag == 4 and type(def_obj) is float:
                default_sqlite_db = def_obj
            elif kind_tag == 5 and isinstance(def_obj, uuid.UUID):
                default_sqlite_db = f"{def_obj.int:032x}"
            elif kind_tag == 6 and type(def_obj) is datetime.date:
                default_sqlite_db = def_obj.isoformat()
            elif kind_tag == 8 and type(def_obj) is datetime.time and def_obj.tzinfo is None:
                default_sqlite_db = def_obj.isoformat()
            elif kind_tag == 9 and isinstance(def_obj, Decimal):
                default_sqlite_db = _format_decimal_number(
                    def_obj, getattr(target_field, "max_digits", None), getattr(target_field, "decimal_places", None)
                )
            elif kind_tag == 12 and type(def_obj) is datetime.timedelta:
                default_sqlite_db = (
                    def_obj.days * 86_400_000_000
                    + def_obj.seconds * 1_000_000
                    + def_obj.microseconds
                )

        field_entries.append(
            (
                spec.attname,
                spec.name,
                kind_tag,
                spec.nullable,
                idx == pk_idx,
                fk_rel_model,
                fk_target_pk_att,
                fk_target_att,
                fk_rev_cache,
                def_tag,
                def_obj,
                db_prep_field,
                json_custom_enc,
                default_sqlite_db,
            )
        )

        if spec.attname not in seen_kw:
            seen_kw.add(spec.attname)
            kwarg_entries.append((spec.attname, idx, False))
        if spec.is_foreign_key:
            if spec.name not in seen_kw:
                seen_kw.add(spec.name)
                kwarg_entries.append((spec.name, idx, True))
        elif spec.name != spec.attname and spec.name not in seen_kw:
            seen_kw.add(spec.name)
            kwarg_entries.append((spec.name, idx, False))

    if "pk" not in seen_kw:
        kwarg_entries.append(("pk", pk_idx, False))

    pk_has_default = bool(opts.pk.has_default() or opts.pk.has_db_default() or opts.pk.empty_strings_allowed)
    return NativeFastCreateMeta(
        model,
        ModelState,
        pk_idx,
        schema.pk_is_auto,
        pk_has_default,
        has_any_db_default,
        field_entries,
        kwarg_entries,
    )


def get_fast_create_meta(schema: ModelNativeSchema) -> NativeFastCreateMeta | None:
    cached = schema.__dict__.get("_fast_create_meta", _FAST_CREATE_UNSET)
    if cached is not _FAST_CREATE_UNSET:
        return cached
    meta = _build_fast_create_meta(schema)
    schema.__dict__["_fast_create_meta"] = meta
    return meta


_FAST_SAVE_UNSET = object()


def _build_fast_save_meta(schema: ModelNativeSchema) -> NativeFastSaveMeta | None:
    if (
        schema.is_mti
        or schema.is_composite_pk
        or schema.generated_fields
        or not schema.standard_insert_fields
        or schema.has_custom_descriptor
        or schema.file_fields
    ):
        return None

    fields = schema.concrete_fields
    n = len(fields)
    if n == 0:
        return None
    pk_idx = schema.pk_index
    if len(schema.insert_fields_with_pk) != n:
        return None
    if tuple(s.attname for s in schema.insert_fields_with_pk) != schema.attnames:
        return None
    if schema.pk_is_auto:
        if (
            len(schema.insert_fields_without_pk) != n - 1
            or tuple(s.attname for s in schema.insert_fields_without_pk)
            != schema.attnames[:pk_idx] + schema.attnames[pk_idx + 1 :]
        ):
            return None

    field_entries: list[tuple[Any, ...]] = []
    kwarg_entries: list[tuple[str, int, bool]] = []
    seen_kw: set[str] = set()

    for idx, spec in enumerate(fields):
        kind_tag = _fast_create_kind_tag(spec)
        if kind_tag == 0:
            return None

        field_obj = spec.field
        target_field = field_obj.target_field if spec.is_foreign_key else field_obj
        fk_rel_model = None
        fk_target_pk_att = None
        fk_target_att = None
        if spec.is_foreign_key:
            fk_spec = schema.forward_fks_by_name.get(spec.name)
            if fk_spec is None:
                return None
            fk_rel_model = fk_spec.target_model._meta.concrete_model
            rel_pk = getattr(fk_rel_model._meta, "pk", None)
            if rel_pk is None:
                return None
            fk_target_pk_att = rel_pk.attname
            fk_target_att = fk_spec.target_attname

        json_custom_enc = bool(spec.is_json and getattr(target_field, "encoder", None) is not None)
        needs_prep_field = kind_tag in (7, 9, 10, 11, 13)
        db_prep_field = target_field if needs_prep_field else None
        pg_update_limit = spec.int_max
        if spec.is_fast_str:
            pg_update_limit = target_field.max_length
        elif spec.is_decimal:
            if target_field.max_digits is not None and target_field.decimal_places is not None:
                pg_update_limit = target_field.max_digits - target_field.decimal_places

        field_entries.append(
            (
                spec.attname,
                spec.name,
                spec.column,
                kind_tag,
                idx == pk_idx,
                spec.auto_now,
                spec.auto_now_add,
                fk_rel_model,
                fk_target_pk_att,
                fk_target_att,
                db_prep_field,
                json_custom_enc,
                pg_update_limit,
            )
        )

        if spec.attname not in seen_kw:
            seen_kw.add(spec.attname)
            kwarg_entries.append((spec.attname, idx, False))
        if spec.is_foreign_key:
            if spec.name not in seen_kw:
                seen_kw.add(spec.name)
                kwarg_entries.append((spec.name, idx, True))
        elif spec.name != spec.attname and spec.name not in seen_kw:
            seen_kw.add(spec.name)
            kwarg_entries.append((spec.name, idx, False))

    if "pk" not in seen_kw:
        kwarg_entries.append(("pk", pk_idx, False))

    return NativeFastSaveMeta(
        schema.table,
        schema.pk_column,
        pk_idx,
        schema.pk_is_auto,
        field_entries,
        kwarg_entries,
    )


def get_fast_save_meta(schema: ModelNativeSchema) -> NativeFastSaveMeta | None:
    cached = schema.__dict__.get("_fast_save_meta", _FAST_SAVE_UNSET)
    if cached is not _FAST_SAVE_UNSET:
        return cached
    meta = _build_fast_save_meta(schema)
    schema.__dict__["_fast_save_meta"] = meta
    return meta
