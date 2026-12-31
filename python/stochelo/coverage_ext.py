from collections.abc import Iterable, KeysView, ValuesView
from decimal import Decimal
import datetime
import json
import math
import re
import threading
from typing import Any, Iterator, Literal
import uuid

from django.conf import settings
from django.db import NotSupportedError, connections, models, transaction
from django.db.models.sql import compiler as django_sql_compiler
from django.db.transaction import TransactionManagementError
from django.db.models import Q
from django.db.models.aggregates import Aggregate, AggregateFilter, StdDev, Variance
try:
    from django.db.models.aggregates import AnyValue as _DjangoAnyValue
except ImportError:
    _DjangoAnyValue = None
from django.db.models.base import ModelState
from django.db.models.expressions import (
    BaseExpression,
    Combinable,
    DatabaseDefault,
    F,
    Func,
    RawSQL,
    Subquery,
    Value,
    Window,
)
from django.db.models.fields.json import (
    ContainedBy,
    DataContains,
    HasAnyKeys,
    HasKey,
    HasKeys,
    JSONExact,
    KeyTransform,
    KeyTransformEndsWith,
    KeyTransformExact,
    KeyTransformFactory,
    KeyTransformGt,
    KeyTransformGte,
    KeyTransformIn,
    KeyTransformIsNull,
    KeyTransformLt,
    KeyTransformLte,
    KeyTransformIContains,
    KeyTransformIEndsWith,
    KeyTransformIExact,
    KeyTransformIRegex,
    KeyTransformIStartsWith,
    KeyTransformRegex,
    KeyTransformStartsWith,
)
from django.db.models import lookups as _django_lookups
from django.db.models.lookups import Lookup
try:
    from django.db.models.fields.json import JSONIn as _JSONIn
except ImportError:
    _JSONIn = _django_lookups.In
try:
    from django.db.models.fields.tuple_lookups import (
        Tuple as _DjangoTuple,
        TupleExact as _TupleExact,
        TupleGreaterThan as _TupleGreaterThan,
        TupleGreaterThanOrEqual as _TupleGreaterThanOrEqual,
        TupleIn as _TupleIn,
        TupleIsNull as _TupleIsNull,
        TupleLessThan as _TupleLessThan,
        TupleLessThanOrEqual as _TupleLessThanOrEqual,
    )
except ImportError:
    _DjangoTuple = None
    _TupleExact = None
    _TupleGreaterThan = None
    _TupleGreaterThanOrEqual = None
    _TupleIn = None
    _TupleIsNull = None
    _TupleLessThan = None
    _TupleLessThanOrEqual = None
try:
    from django.db.models.functions import JSONArray as _DjangoJSONArray
except ImportError:
    _DjangoJSONArray = None
from django.db.models.functions import (
    ACos,
    ASin,
    ATan,
    ATan2,
    Abs,
    Cast,
    Ceil,
    Chr,
    Collate,
    Cos,
    Cot,
    Degrees,
    Exp,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractIsoWeekDay,
    ExtractIsoYear,
    ExtractMinute,
    ExtractMonth,
    ExtractQuarter,
    ExtractSecond,
    ExtractWeek,
    ExtractWeekDay,
    ExtractYear,
    Floor,
    LPad,
    LTrim,
    Length,
    Ln,
    Log,
    Lower,
    MD5,
    Mod,
    Now,
    Ord,
    Pi,
    Power,
    RPad,
    RTrim,
    Radians,
    Random,
    Repeat,
    Reverse,
    Round,
    SHA1,
    SHA224,
    SHA256,
    SHA384,
    SHA512,
    Sign,
    Sin,
    Sqrt,
    StrIndex,
    Tan,
    Trim,
    Trunc,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncQuarter,
    TruncSecond,
    TruncTime,
    TruncWeek,
    TruncYear,
    Upper,
)
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
    create_namedtuple_class,
)
from django.db.models.signals import post_save, pre_save
from django.utils import timezone

try:
    from django.contrib.postgres.fields.array import (
        ArrayContainedBy as _ArrayContainedBy,
        ArrayContains as _ArrayContains,
        ArrayField as _ArrayField,
        ArrayLenTransform as _ArrayLenTransform,
        ArrayOverlap as _ArrayOverlap,
    )
    from django.contrib.postgres.fields.hstore import (
        HStoreField as _HStoreField,
        KeyTransform as _HStoreKeyTransform,
        KeyTransformFactory as _HStoreKeyTransformFactory,
        KeysTransform as _HStoreKeysTransform,
        ValuesTransform as _HStoreValuesTransform,
    )
    from django.contrib.postgres.fields.ranges import (
        AdjacentToLookup as _RangeAdjacentTo,
        BigIntegerRangeField as _BigIntegerRangeField,
        DateRangeField as _DateRangeField,
        DateTimeRangeContains as _DateTimeRangeContains,
        DateTimeRangeField as _DateTimeRangeField,
        DecimalRangeField as _DecimalRangeField,
        FullGreaterThan as _RangeFullyGt,
        FullyLessThan as _RangeFullyLt,
        IntegerRangeField as _IntegerRangeField,
        IsEmpty as _RangeIsEmpty,
        LowerInclusive as _RangeLowerInc,
        LowerInfinite as _RangeLowerInf,
        NotGreaterThan as _RangeNotGt,
        NotLessThan as _RangeNotLt,
        RangeContainedBy as _RangeContainedBy,
        RangeContains as _RangeContains,
        RangeEndsWith as _RangeEndsWith,
        RangeField as _RangeField,
        RangeStartsWith as _RangeStartsWith,
        UpperInclusive as _RangeUpperInc,
        UpperInfinite as _RangeUpperInf,
    )
    from django.contrib.postgres.lookups import (
        ContainedBy as _PgContainedBy,
        DataContains as _PgDataContains,
        HasAnyKeys as _PgHasAnyKeys,
        HasKey as _PgHasKey,
        HasKeys as _PgHasKeys,
        Overlap as _PgOverlap,
        SearchLookup as _PgSearchLookup,
        TrigramSimilar as _PgTrigramSimilar,
        TrigramStrictWordSimilar as _PgTrigramStrictWordSimilar,
        TrigramWordSimilar as _PgTrigramWordSimilar,
    )
    from django.contrib.postgres.search import (
        CombinedSearchQuery as _CombinedSearchQuery,
        CombinedSearchVector as _CombinedSearchVector,
        SearchConfig as _SearchConfig,
        SearchQuery as _SearchQuery,
        SearchRank as _SearchRank,
        SearchVector as _SearchVector,
        SearchVectorExact as _SearchVectorExact,
        SearchVectorField as _SearchVectorField,
        TrigramDistance as _TrigramDistance,
        TrigramSimilarity as _TrigramSimilarity,
        TrigramStrictWordDistance as _TrigramStrictWordDistance,
        TrigramStrictWordSimilarity as _TrigramStrictWordSimilarity,
        TrigramWordDistance as _TrigramWordDistance,
        TrigramWordSimilarity as _TrigramWordSimilarity,
    )
    from django.db.backends.postgresql.psycopg_any import Range as _PgRange
    from django.db.models.functions import Cast as _DjangoCast
except Exception:
    _ArrayContainedBy = None
    _ArrayContains = None
    _ArrayField = None
    _ArrayLenTransform = None
    _ArrayOverlap = None
    _HStoreField = None
    _HStoreKeyTransform = None
    _HStoreKeyTransformFactory = None
    _HStoreKeysTransform = None
    _HStoreValuesTransform = None
    _RangeAdjacentTo = None
    _BigIntegerRangeField = None
    _DateRangeField = None
    _DateTimeRangeField = None
    _DecimalRangeField = None
    _RangeFullyGt = None
    _RangeFullyLt = None
    _IntegerRangeField = None
    _RangeIsEmpty = None
    _RangeLowerInc = None
    _RangeLowerInf = None
    _RangeNotGt = None
    _RangeNotLt = None
    _RangeContainedBy = None
    _RangeContains = None
    _RangeEndsWith = None
    _RangeField = None
    _RangeStartsWith = None
    _RangeUpperInc = None
    _RangeUpperInf = None
    _PgContainedBy = None
    _PgDataContains = None
    _PgHasAnyKeys = None
    _PgHasKey = None
    _PgHasKeys = None
    _PgOverlap = None
    _PgSearchLookup = None
    _PgTrigramSimilar = None
    _PgTrigramStrictWordSimilar = None
    _PgTrigramWordSimilar = None
    _CombinedSearchQuery = None
    _CombinedSearchVector = None
    _SearchConfig = None
    _SearchQuery = None
    _SearchRank = None
    _SearchVector = None
    _SearchVectorExact = None
    _SearchVectorField = None
    _TrigramDistance = None
    _TrigramSimilarity = None
    _TrigramStrictWordDistance = None
    _TrigramStrictWordSimilarity = None
    _TrigramWordDistance = None
    _TrigramWordSimilarity = None
    _PgRange = None
    _DjangoCast = None

from stochelo._native import (
    NativeExpr,
    NativeFilter,
    NativeQueryPlan,
    compile_insert,
    hydrate_models,
    hydrate_models_with_relations,
    hydrate_named_values_list,
    hydrate_values,
    hydrate_values_list,
    pg_needs_client_side_binding,
)
from stochelo.schema import (
    HAS_FETCH_MODES,
    UUID4Cls as _UUID4,
    UUID7Cls as _UUID7,
    apply_fetch_mode_to_model,
    apply_fetch_mode_to_models,
    is_json_null as _is_json_null,
)
from stochelo.telemetry import record_fallback_execution, record_native_execution

DATE_TRANSFORM_PARTS = frozenset(
    {"year", "iso_year", "quarter", "month", "week", "day", "week_day", "iso_week_day"}
)
DATETIME_TRANSFORM_PARTS = frozenset(
    {
        "year",
        "iso_year",
        "quarter",
        "month",
        "week",
        "day",
        "week_day",
        "iso_week_day",
        "hour",
        "minute",
        "second",
        "date",
        "time",
    }
)
TIME_TRANSFORM_PARTS = frozenset({"hour", "minute", "second"})
DURATION_TRANSFORM_PARTS = frozenset({"day", "hour", "minute", "second"})
EXTRACT_FUNC_MAP: dict[type, str] = {
    ExtractYear: "year",
    ExtractIsoYear: "iso_year",
    ExtractQuarter: "quarter",
    ExtractMonth: "month",
    ExtractWeek: "week",
    ExtractDay: "day",
    ExtractWeekDay: "week_day",
    ExtractIsoWeekDay: "iso_week_day",
    ExtractHour: "hour",
    ExtractMinute: "minute",
    ExtractSecond: "second",
}
TRUNC_FUNC_MAP: dict[type, str] = {
    TruncYear: "year",
    TruncQuarter: "quarter",
    TruncMonth: "month",
    TruncWeek: "week",
    TruncDay: "day",
    TruncHour: "hour",
    TruncMinute: "minute",
    TruncSecond: "second",
}
DATE_TRUNC_KINDS = frozenset({"year", "quarter", "month", "week", "day"})
DATETIME_TRUNC_KINDS = frozenset(
    {"year", "quarter", "month", "week", "day", "hour", "minute", "second"}
)
TIME_TRUNC_KINDS = frozenset({"hour", "minute", "second"})
_UNARY_NUMERIC_MATH_MAP: dict[type, tuple[str, bool]] = {
    ACos: ("acos", True),
    ASin: ("asin", True),
    ATan: ("atan", False),
    Cos: ("cos", False),
    Cot: ("cot", True),
    Degrees: ("degrees", False),
    Exp: ("exp", False),
    Ln: ("ln", True),
    Radians: ("radians", False),
    Sin: ("sin", False),
    Sqrt: ("sqrt", True),
    Tan: ("tan", False),
}
_UNARY_PRESERVE_MATH_MAP: dict[type, str] = {
    Ceil: "ceil",
    Floor: "floor",
    Sign: "sign",
}
_UNARY_HASH_TEXT_MAP: dict[type, str] = {
    MD5: "md5",
    SHA1: "sha1",
    SHA224: "sha224",
    SHA256: "sha256",
    SHA384: "sha384",
    SHA512: "sha512",
}
_JSON_KEY_TEXT_LOOKUP_CLASSES: dict[str, type] = {
    "iexact": KeyTransformIExact,
    "icontains": KeyTransformIContains,
    "startswith": KeyTransformStartsWith,
    "istartswith": KeyTransformIStartsWith,
    "endswith": KeyTransformEndsWith,
    "iendswith": KeyTransformIEndsWith,
    "regex": KeyTransformRegex,
    "iregex": KeyTransformIRegex,
}
_JSON_KEY_LOOKUPS = {
    **_JSON_KEY_TEXT_LOOKUP_CLASSES,
    "exact": KeyTransformExact,
    "gt": KeyTransformGt,
    "gte": KeyTransformGte,
    "in": KeyTransformIn,
    "isnull": KeyTransformIsNull,
    "lt": KeyTransformLt,
    "lte": KeyTransformLte,
}
_VALID_SQL_FUNC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALID_COLLATION_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PG_TRIGRAM_EXPR_MAP: dict[type, str] = {
    cls: name
    for cls, name in (
        (_TrigramSimilarity, "similarity"),
        (_TrigramWordSimilarity, "word_similarity"),
        (_TrigramStrictWordSimilarity, "strict_word_similarity"),
        (_TrigramDistance, "distance"),
        (_TrigramWordDistance, "word_distance"),
        (_TrigramStrictWordDistance, "strict_word_distance"),
    )
    if cls is not None
}
_PG_SEARCH_QUERY_FUNC_MAP: dict[str, str] = {
    "plainto_tsquery": "plain",
    "phraseto_tsquery": "phrase",
    "to_tsquery": "raw",
    "websearch_to_tsquery": "websearch",
}
_PG_RANGE_BOOL_TRANSFORM_MAP: dict[type, str] = {
    cls: name
    for cls, name in (
        (_RangeIsEmpty, "isempty"),
        (_RangeLowerInc, "lower_inc"),
        (_RangeLowerInf, "lower_inf"),
        (_RangeUpperInc, "upper_inc"),
        (_RangeUpperInf, "upper_inf"),
    )
    if cls is not None
}
_PG_RANGE_BOUND_TRANSFORM_MAP: dict[type, str] = {
    cls: name
    for cls, name in (
        (_RangeStartsWith, "startswith"),
        (_RangeEndsWith, "endswith"),
    )
    if cls is not None
}
_PG_CONTRIB_EXPR_TYPES = tuple(
    cls
    for cls in (
        _ArrayLenTransform,
        _SearchVector,
        _CombinedSearchVector,
        _SearchQuery,
        _CombinedSearchQuery,
        _SearchRank,
        *_PG_TRIGRAM_EXPR_MAP.keys(),
        *_PG_RANGE_BOOL_TRANSFORM_MAP.keys(),
        *_PG_RANGE_BOUND_TRANSFORM_MAP.keys(),
        _HStoreKeyTransform,
        _HStoreKeysTransform,
        _HStoreValuesTransform,
    )
    if cls is not None
)
_EXT_SCALAR_EXPR_TYPES = (
    *EXTRACT_FUNC_MAP.keys(),
    Extract,
    *TRUNC_FUNC_MAP.keys(),
    Trunc,
    TruncDate,
    TruncTime,
    Now,
    *(t for t in (_UUID4, _UUID7) if t is not None),
    Repeat,
    Reverse,
    StrIndex,
    Chr,
    Mod,
    Power,
    *_UNARY_NUMERIC_MATH_MAP.keys(),
    *_UNARY_PRESERVE_MATH_MAP.keys(),
    Pi,
    Random,
    ATan2,
    Log,
    Round,
    LPad,
    RPad,
    Ord,
    *_UNARY_HASH_TEXT_MAP.keys(),
    Collate,
    RawSQL,
    StdDev,
    Variance,
    *((_DjangoAnyValue,) if _DjangoAnyValue is not None else ()),
    *((_DjangoJSONArray,) if _DjangoJSONArray is not None else ()),
    *_PG_CONTRIB_EXPR_TYPES,
)
_RAW_SQL_FUNC_PREFIX = "\x1f__stochelo_raw_sql__:"
_EXT_AGG_FUNC_PREFIX = "\x1f__stochelo_ext_agg__:"
_EXT_AGG_FILTERED_FUNC_PREFIX = "\x1f__stochelo_ext_agg_filtered__:"
_JSON_ARRAY_FUNC_NAME = "__stochelo_json_array__"
_JSON_EXPR_EXTRACT_FUNC_NAME = "__stochelo_json_extract__"
_RANDOM_FUNC_NAME = "__stochelo_random__"
_ANY_VALUE_SCALAR_KINDS = frozenset(
    {
        "int",
        "float",
        "str",
        "bool",
        "decimal",
        "date",
        "datetime",
        "time",
        "uuid",
        "duration",
        "json",
    }
)
_TUPLE_CMP_LOOKUP_MAP: dict[type, str] = {
    cls: name
    for cls, name in (
        (_TupleExact, "exact"),
        (_TupleGreaterThan, "gt"),
        (_TupleGreaterThanOrEqual, "gte"),
        (_TupleLessThan, "lt"),
        (_TupleLessThanOrEqual, "lte"),
    )
    if cls is not None
}
_STD_EXPR_CMP_LOOKUP_MAP: dict[type, str] = {
    _django_lookups.Exact: "exact",
    _django_lookups.GreaterThan: "gt",
    _django_lookups.GreaterThanOrEqual: "gte",
    _django_lookups.LessThan: "lt",
    _django_lookups.LessThanOrEqual: "lte",
}
_STD_EXPR_TEXT_LOOKUP_MAP: dict[type, str] = {
    _django_lookups.IExact: "iexact",
    _django_lookups.Contains: "contains",
    _django_lookups.IContains: "icontains",
    _django_lookups.StartsWith: "startswith",
    _django_lookups.IStartsWith: "istartswith",
    _django_lookups.EndsWith: "endswith",
    _django_lookups.IEndsWith: "iendswith",
    _django_lookups.Regex: "regex",
    _django_lookups.IRegex: "iregex",
}
_SUPPORTED_STD_TRANSFORMS = frozenset(
    {
        *EXTRACT_FUNC_MAP.keys(),
        TruncDate,
        TruncTime,
        Lower,
        Upper,
        Length,
        Trim,
        LTrim,
        RTrim,
        Reverse,
        Abs,
        Chr,
        *_UNARY_NUMERIC_MATH_MAP.keys(),
        *_UNARY_PRESERVE_MATH_MAP.keys(),
        Round,
        Ord,
        *_UNARY_HASH_TEXT_MAP.keys(),
        *((_ArrayLenTransform,) if _ArrayLenTransform is not None else ()),
    }
)
_TERMINAL_LOOKUPS = frozenset(
    {
        "exact",
        "iexact",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "range",
        "isnull",
        "contains",
        "icontains",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
        "regex",
        "iregex",
    }
)
_SYNTH_RAW_FIELD = models.Field()
_SYNTH_INT_FIELD = models.IntegerField()
_SYNTH_CHAR_FIELD = models.CharField()
_SYNTH_DATE_FIELD = models.DateField()
_SYNTH_TIME_FIELD = models.TimeField()
_SYNTH_DATETIME_FIELD = models.DateTimeField()
_SYNTH_FLOAT_FIELD = models.FloatField()
_SYNTH_DECIMAL_FIELD = models.DecimalField()
_SQLITE_JSON_DATATYPE_VALUES = frozenset({"null", "false", "true"})
_UNSUPPORTED_JSON_TERMINAL_LOOKUPS = frozenset(
    {
        "contains",
        "icontains",
        "contained_by",
        "iexact",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
        "regex",
        "iregex",
        "range",
    }
)
_SQLITE_WIRE_UNSAFE_MARKERS = (
    "django_date_extract(",
    "django_datetime_extract(",
    "django_time_extract(",
    "django_date_trunc(",
    "django_datetime_trunc(",
    "django_time_trunc(",
    "django_datetime_cast_date(",
    "django_datetime_cast_time(",
    "django_format_dtdelta(",
    "django_timestamp_diff(",
    "django_time_diff(",
    " REGEXP ",
    "REPEAT(",
    "REVERSE(",
    "MOD(",
    "POWER(",
    "COT(",
    "SIGN(",
    "LPAD(",
    "RPAD(",
    "MD5(",
    "SHA1(",
    "SHA224(",
    "SHA256(",
    "SHA384(",
    "SHA512(",
    "ACOS(",
    "ASIN(",
    "ATAN(",
    "ATAN2(",
    "CEILING(",
    "COS(",
    "DEGREES(",
    "EXP(",
    "FLOOR(",
    "LN(",
    "LOG(",
    "PI(",
    "RADIANS(",
    "SIN(",
    "SQRT(",
    "TAN(",
    "STDDEV_POP(",
    "STDDEV_SAMP(",
    "VAR_POP(",
    "VAR_SAMP(",
    "ANY_VALUE(",
    "RAND(",
)
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1


def _make_tz_params(tzinfo: Any) -> tuple[Any, Any, Any] | None:
    if not settings.USE_TZ:
        return None
    from stochelo.bridge import DeferredTzParam

    return (
        DeferredTzParam(tzinfo, "sqlite_tz"),
        DeferredTzParam(tzinfo, "sqlite_conn_tz"),
        DeferredTzParam(tzinfo, "pg_tz"),
    )


def _is_generic_standard_func(expr: Any) -> bool:
    if not isinstance(expr, Func) or isinstance(expr, (Aggregate, Window)):
        return False
    if (
        getattr(expr, "set_returning", False)
        or getattr(expr, "contains_aggregate", False)
        or getattr(expr, "contains_over_clause", False)
    ):
        return False
    cls = type(expr)
    if (
        cls.as_sql is not Func.as_sql
        or cls.as_sqlite is not Func.as_sqlite
        or getattr(cls, "as_postgresql", None) is not None
        or cls.resolve_expression is not Func.resolve_expression
        or cls.copy is not Func.copy
    ):
        return False
    inst_dict = getattr(expr, "__dict__", {})
    if (
        "as_sql" in inst_dict
        or "as_sqlite" in inst_dict
        or "as_postgresql" in inst_dict
        or "resolve_expression" in inst_dict
    ):
        return False
    if getattr(expr, "template", None) != "%(function)s(%(expressions)s)":
        return False
    if getattr(expr, "arg_joiner", None) != ", ":
        return False
    extra = getattr(expr, "extra", None) or {}
    if not isinstance(extra, dict) or any(k != "function" for k in extra):
        return False
    fn_name = extra.get("function", getattr(expr, "function", None))
    return isinstance(fn_name, str) and bool(_VALID_SQL_FUNC_RE.match(fn_name))


def _is_generic_standard_agg_func(expr: Any) -> bool:
    if type(expr) is not Func:
        return False
    if (
        not getattr(expr, "contains_aggregate", False)
        or getattr(expr, "set_returning", False)
        or getattr(expr, "contains_over_clause", False)
    ):
        return False
    inst_dict = getattr(expr, "__dict__", {})
    if (
        "as_sql" in inst_dict
        or "as_sqlite" in inst_dict
        or "as_postgresql" in inst_dict
        or "resolve_expression" in inst_dict
    ):
        return False
    if getattr(expr, "template", None) != "%(function)s(%(expressions)s)":
        return False
    if getattr(expr, "arg_joiner", None) != ", ":
        return False
    extra = getattr(expr, "extra", None) or {}
    if not isinstance(extra, dict) or any(k != "function" for k in extra):
        return False
    fn_name = extra.get("function", getattr(expr, "function", None))
    return isinstance(fn_name, str) and bool(_VALID_SQL_FUNC_RE.match(fn_name))


def is_ext_scalar_expr(expr: Any) -> bool:
    return (
        type(expr) in _EXT_SCALAR_EXPR_TYPES
        or _is_generic_standard_func(expr)
        or _is_generic_standard_agg_func(expr)
    )


def sql_uses_sqlite_custom_udf(sql_str: str) -> bool:
    return any(marker in sql_str for marker in _SQLITE_WIRE_UNSAFE_MARKERS)


def build_mti_parent_chain(
    model: type[models.Model],
    get_native_schema_fn: Any,
    join_edge_cls: type,
) -> tuple[tuple[Any, ...], dict[type[models.Model], str | None]] | None:
    """Resolve a linear concrete Multi-Table Inheritance chain (`Child -> Parent -> ...`)
    into ordered non-nullable `INNER JOIN` edges and a `model -> join_key` map.
    Returns `None` for multiple/diamond inheritance, abstract/proxy links, or non-local PKs."""
    meta = model._meta
    if not meta.parents or meta.proxy or meta.abstract:
        return None
    pk = meta.pk
    if pk is None or getattr(pk, "model", None) is not model:
        return None

    parent_joins: list[Any] = []
    join_key_by_model: dict[type[models.Model], str | None] = {model: None}
    seen: set[type[models.Model]] = {model}

    cur_model = model
    prev_key: str | None = None
    depth = 0
    while cur_model._meta.parents:
        parents_dict = cur_model._meta.parents
        if len(parents_dict) != 1:
            return None
        parent_model, ptr_field = next(iter(parents_dict.items()))
        if parent_model in seen or parent_model._meta.abstract or parent_model._meta.proxy:
            return None
        if (
            ptr_field is None
            or not isinstance(ptr_field, models.OneToOneField)
            or bool(ptr_field.null)
            or getattr(ptr_field, "column", None) is None
        ):
            return None
        target_field = getattr(ptr_field, "target_field", None)
        if target_field is None or getattr(target_field, "column", None) is None:
            return None
        parent_schema = get_native_schema_fn(parent_model)
        if parent_schema is None:
            return None

        join_key = f"__mti_{depth}"
        parent_joins.append(
            join_edge_cls(
                join_key=join_key,
                parent_join_key=prev_key,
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
        seen.add(parent_model)
        cur_model = parent_model
        prev_key = join_key
        depth += 1

    return tuple(parent_joins), join_key_by_model


def make_initial_plan(schema: Any) -> tuple[NativeQueryPlan, dict[str, Any]]:
    """Construct the initial `NativeQueryPlan` and join map for `schema`, automatically
    attaching linear MTI auto-parent `INNER JOIN` edges when `schema.is_mti` is True."""
    plan = NativeQueryPlan(schema.native_schema)
    if not schema.is_mti:
        return plan, {}
    joins: dict[str, Any] = {}
    for edge in schema.parent_joins:
        joins[edge.join_key] = edge
        plan = plan.with_join(
            edge.join_key,
            edge.left_col,
            edge.target_schema.table,
            edge.right_col,
            False,
            [(s.column, s.nullable) for s in edge.target_schema.local_concrete_fields],
            edge.parent_join_key,
        )
    plan = plan.with_select_columns(list(schema.select_refs))
    return plan, joins


_RAW_SQL_TLS = threading.local()


def get_raw_sql_seq() -> int:
    return getattr(_RAW_SQL_TLS, "seq", 0)


def get_raw_sqls_since(seq_before: int) -> tuple[str, ...]:
    cur_seq = getattr(_RAW_SQL_TLS, "seq", 0)
    if cur_seq == seq_before:
        return ()
    buf = getattr(_RAW_SQL_TLS, "buf", None)
    if not buf:
        return ()
    delta = cur_seq - seq_before
    return tuple(buf[-delta:])


def _record_lowered_raw_sql(raw_sql: str) -> None:
    buf = getattr(_RAW_SQL_TLS, "buf", None)
    if buf is None:
        buf = []
        _RAW_SQL_TLS.buf = buf
    buf.append(raw_sql.lower())
    if len(buf) > 64:
        del buf[:-32]
    _RAW_SQL_TLS.seq = getattr(_RAW_SQL_TLS, "seq", 0) + 1


def _count_raw_sql_placeholders(sql: str) -> tuple[bool, int]:
    """Count Django `%s` placeholders matching `rewrite_django_sql`, rejecting ambiguous `%`."""
    n = len(sql)
    i = 0
    count = 0
    while i < n:
        ch = sql[i]
        if ch == "'" or ch == '"':
            quote = ch
            i += 1
            closed = False
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                elif sql[i] == "%":
                    if i + 1 < n and sql[i + 1] == "%":
                        i += 2
                    else:
                        return False, 0
                else:
                    i += 1
            if not closed:
                return False, 0
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end < 0:
                return False, 0
            i = end + 2
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
        elif ch == "%":
            if i + 1 >= n:
                return False, 0
            nxt = sql[i + 1]
            if nxt == "%":
                i += 2
            elif nxt == "s":
                count += 1
                i += 2
            else:
                return False, 0
        else:
            i += 1
    return True, count


def is_negative_number(value: Any) -> bool:
    return (
        (isinstance(value, int) and value < 0)
        or (type(value) is float and math.copysign(1.0, value) < 0)
        or (type(value) is Decimal and value.is_signed())
    )


def _prep_raw_sql_param(bridge: Any, val: Any, *, check_sign: bool = False) -> tuple[bool, Any]:
    if isinstance(val, (BaseExpression, Combinable, QuerySet, Q)):
        return False, None
    if val is None or type(val) is bool or type(val) is str or type(val) is bytes:
        return True, val
    if (
        (type(val) is int and bridge.I64_MIN <= val <= bridge.I64_MAX)
        or (type(val) is float and math.isfinite(val))
        or (isinstance(val, Decimal) and val.is_finite())
    ):
        if check_sign and is_negative_number(val):
            return True, bridge.DeferredDbPrep(_SYNTH_RAW_FIELD, val, "client_raw_sql")
        field = bridge._SYNTH_DECIMAL_FIELD if isinstance(val, Decimal) else _SYNTH_RAW_FIELD
        return True, bridge.DeferredDbPrep(field, val, "lit")
    if type(val) is bytearray:
        return True, bridge.DeferredDbPrep(_SYNTH_RAW_FIELD, val, "lit")
    if type(val) in (datetime.datetime, datetime.date, datetime.timedelta, uuid.UUID) or (
        type(val) is datetime.time and val.tzinfo is None
    ):
        return True, bridge.DeferredDbPrep(_SYNTH_RAW_FIELD, val, "lit")
    return False, None


def build_json_expr_extract_meta(
    bridge: Any,
    target_meta: Any,
    path_segments: list[str] | tuple[str, ...],
) -> Any:
    args = [target_meta.native_expr] + [NativeExpr.lit(str(seg)) for seg in path_segments]
    return bridge.ScalarExprMeta(
        native_expr=NativeExpr.generic_func(_JSON_EXPR_EXTRACT_FUNC_NAME, args),
        value_kind="json",
        is_col=False,
        nullable=True,
        coerce_kind="json_key",
        contains_window=target_meta.contains_window,
        has_frame_exclusion=target_meta.has_frame_exclusion,
        has_bounded_value_range=target_meta.has_bounded_value_range,
        contains_agg=target_meta.contains_agg,
        ungrouped_col_refs=target_meta.ungrouped_col_refs,
    )


def _build_ext_aggregate_expr(
    bridge: Any,
    schema: Any,
    expr: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    *,
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
    allow_aggregates: bool | Literal["annotation"],
) -> tuple[Any, str | None]:
    if not allow_aggregates:
        return None, "has_annotations_or_expressions"
    expr_type = type(expr)
    is_any_value = _DjangoAnyValue is not None and expr_type is _DjangoAnyValue
    is_stddev = expr_type is StdDev
    is_variance = expr_type is Variance
    if not (is_any_value or is_stddev or is_variance):
        return None, "has_annotations_or_expressions"
    if (
        getattr(expr, "extra", None)
        or expr.template != expr_type.template
        or bool(getattr(expr, "distinct", False))
        or getattr(expr, "order_by", None) is not None
    ):
        return None, "has_annotations_or_expressions"
    fn_name = getattr(expr, "function", None)
    if is_stddev and fn_name not in ("STDDEV_POP", "STDDEV_SAMP"):
        return None, "has_annotations_or_expressions"
    if is_variance and fn_name not in ("VAR_POP", "VAR_SAMP"):
        return None, "has_annotations_or_expressions"
    if is_any_value and fn_name != "ANY_VALUE":
        return None, "has_annotations_or_expressions"

    src_exprs = getattr(expr, "source_expressions", None)
    if not src_exprs or len(src_exprs) != 1:
        return None, "has_annotations_or_expressions"

    explicit_out = bridge._get_explicit_output_field(expr)
    explicit_kind: str | None = None
    if explicit_out is not None:
        if isinstance(explicit_out, models.DecimalField) and explicit_out.decimal_places is not None:
            return None, "has_annotations_or_expressions"
        explicit_kind = bridge._output_field_value_kind(explicit_out)
        if explicit_kind is None:
            return None, "has_annotations_or_expressions"

    local_joins: dict[str, Any] = {}
    src_meta, src_reason = bridge.build_native_scalar_expr(
        schema,
        src_exprs[0],
        annotations,
        local_joins,
        allow_other_col=is_any_value,
        allow_multi_valued=True,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
        allow_aggregates=False,
        filter_annotations=annotations,
    )
    if (
        src_reason is not None
        or src_meta is None
        or src_meta.contains_window
        or src_meta.contains_agg
    ):
        return None, src_reason or "has_annotations_or_expressions"

    if is_any_value:
        src_kind = src_meta.value_kind
        src_coerce = src_meta.coerce_kind
        if src_kind == "other" and src_meta.is_col and src_meta.col_ref is not None:
            c_jk, c_col = src_meta.col_ref
            if c_jk is None:
                c_spec = schema.fields_by_column.get(c_col)
            elif c_jk in local_joins:
                c_spec = local_joins[c_jk].target_schema.fields_by_column.get(c_col)
            elif c_jk in required_joins:
                c_spec = required_joins[c_jk].target_schema.fields_by_column.get(c_col)
            else:
                c_spec = None
            if c_spec is not None and bridge._is_standard_json_field(c_spec):
                src_kind = "json"
                src_coerce = "json"
        if src_kind not in _ANY_VALUE_SCALAR_KINDS:
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if explicit_kind == src_kind or (
                explicit_kind in ("int", "float", "decimal")
                and src_kind in ("int", "float", "decimal")
            ):
                target_kind = explicit_kind
            else:
                return None, "has_annotations_or_expressions"
        else:
            target_kind = src_kind
        if target_kind == "bool":
            coerce_kind: Any = "bool_sqlite"
        elif target_kind == "json":
            coerce_kind = src_coerce or "json"
        elif target_kind in ("int", "float", "str") or target_kind in bridge.RICH_VALUE_KINDS:
            coerce_kind = target_kind
        else:
            coerce_kind = None
    else:
        if src_meta.value_kind not in ("int", "float", "decimal"):
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if explicit_kind not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            target_kind = explicit_kind
        else:
            target_kind = "decimal" if src_meta.value_kind == "decimal" else "float"
        coerce_kind = target_kind

    native_agg_filter: NativeFilter | None = None
    raw_filter = getattr(expr, "filter", None)
    if raw_filter is not None:
        if (
            not isinstance(raw_filter, AggregateFilter)
            or len(raw_filter.source_expressions) != 1
        ):
            return None, "has_annotations_or_expressions"
        cond_expr = raw_filter.source_expressions[0]
        wf, hf, flt_joins, flt_reason, flt_empty = bridge.build_native_filter(
            schema,
            (cond_expr,),
            {},
            annotations=annotations,
            under_negation=False,
            existing_multi_valued_joins=frozenset(),
            outer_ctx=outer_ctx,
            allow_antijoin=False,
            subquery_dbs=subquery_dbs,
            for_join_on=True,
        )
        if flt_reason is not None or hf is not None:
            return None, flt_reason or "has_annotations_or_expressions"
        if not flt_empty and wf is not None:
            native_agg_filter = wf
            bridge._record_edges(local_joins, list(flt_joins.values()))

    if native_agg_filter is not None:
        agg_native = NativeExpr.generic_func(
            f"{_EXT_AGG_FILTERED_FUNC_PREFIX}{fn_name}",
            [src_meta.native_expr, NativeExpr.bool_filter(native_agg_filter)],
        )
    else:
        agg_native = NativeExpr.generic_func(
            f"{_EXT_AGG_FUNC_PREFIX}{fn_name}",
            [src_meta.native_expr],
        )

    result_native = agg_native
    res_nullable = True
    res_ungrouped: tuple[Any, ...] = ()

    raw_default = getattr(expr, "default", None)
    if raw_default is not None:
        if isinstance(raw_default, DatabaseDefault):
            return None, "has_annotations_or_expressions"
        if isinstance(raw_default, (BaseExpression, Combinable, QuerySet, Q)):
            def_meta, def_reason = bridge.build_native_scalar_expr(
                schema,
                raw_default,
                annotations,
                local_joins,
                allow_other_col=False,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=True,
                filter_annotations=annotations,
            )
            if def_reason is not None or def_meta is None or def_meta.contains_window:
                return None, def_reason or "has_annotations_or_expressions"
            if def_meta.value_kind != "null":
                compatible = def_meta.value_kind == target_kind or (
                    target_kind in ("int", "float", "decimal")
                    and def_meta.value_kind in ("int", "float", "decimal")
                )
                if not compatible:
                    return None, "has_annotations_or_expressions"
            result_native = NativeExpr.coalesce([agg_native, def_meta.native_expr])
            res_nullable = def_meta.nullable
            res_ungrouped = def_meta.ungrouped_col_refs
        else:
            if target_kind == "int" and type(raw_default) is not int:
                return None, "has_annotations_or_expressions"
            if target_kind == "str" and not isinstance(raw_default, str):
                return None, "has_annotations_or_expressions"
            if target_kind == "json":
                if not bridge._is_valid_json_value(raw_default):
                    return None, "has_annotations_or_expressions"
                def_lit_expr = NativeExpr.pg_type_cast(
                    NativeExpr.lit(json.dumps(raw_default)), "jsonb"
                )
            elif (
                target_kind == "float"
                and isinstance(raw_default, Decimal)
                and raw_default.is_finite()
            ):
                fv = float(raw_default)
                if not math.isfinite(fv):
                    return None, "has_annotations_or_expressions"
                def_lit_expr = NativeExpr.lit(fv)
            elif (
                target_kind == "decimal"
                and type(raw_default) is float
                and math.isfinite(raw_default)
            ):
                ok_def, prepped_def = bridge._prep_kind_value(
                    "decimal", raw_default, allow_str=True
                )
                if not ok_def:
                    return None, "has_annotations_or_expressions"
                def_lit_expr = NativeExpr.lit(prepped_def)
            else:
                ok_def, prepped_def = bridge._prep_kind_value(
                    target_kind, raw_default, allow_str=False
                )
                if not ok_def:
                    return None, "has_annotations_or_expressions"
                def_lit_expr = NativeExpr.lit(prepped_def)
            result_native = NativeExpr.coalesce([agg_native, def_lit_expr])
            res_nullable = False

    bridge._record_edges(required_joins, list(local_joins.values()))
    return (
        bridge.ScalarExprMeta(
            native_expr=result_native,
            output_type=(
                type(explicit_out)
                if explicit_out is not None
                else src_meta.output_type if is_any_value else None
            ),
            value_kind=target_kind,
            is_col=False,
            nullable=res_nullable,
            coerce_kind=coerce_kind,
            contains_agg=True,
            ungrouped_col_refs=res_ungrouped,
        ),
        None,
    )


def build_ext_scalar_expr(
    bridge: Any,
    schema: Any,
    expr: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    *,
    allow_multi_valued: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
    allow_aggregates: bool | Literal["annotation"] = False,
) -> tuple[Any, str | None]:
    expr_type = type(expr)

    if expr_type in (StdDev, Variance) or (
        _DjangoAnyValue is not None and expr_type is _DjangoAnyValue
    ):
        return _build_ext_aggregate_expr(
            bridge,
            schema,
            expr,
            annotations,
            required_joins,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )

    if expr_type is Random:
        if (
            getattr(expr, "extra", None)
            or expr.template != Random.template
            or expr.function != Random.function
            or getattr(expr, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "float":
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.generic_func(_RANDOM_FUNC_NAME, []),
                value_kind="float",
                is_col=False,
                nullable=False,
                coerce_kind="float",
            ),
            None,
        )

    if expr_type is RawSQL:
        raw_sql = getattr(expr, "sql", None)
        raw_params = getattr(expr, "params", None)
        if not isinstance(raw_sql, str) or not raw_sql.strip():
            return None, "has_annotations_or_expressions"
        if not isinstance(raw_params, (tuple, list)):
            return None, "has_annotations_or_expressions"
        ok_ph, ph_count = _count_raw_sql_placeholders(raw_sql)
        if not ok_ph or ph_count != len(raw_params):
            return None, "has_annotations_or_expressions"
        param_exprs: list[NativeExpr] = []
        check_sign = "::" in raw_sql or "-" in raw_sql
        bind_untyped = any(p is None or type(p) is str for p in raw_params) and pg_needs_client_side_binding(
            raw_sql, True
        )
        for p in raw_params:
            if type(p) is list:
                prepped = bridge.DeferredDbPrep(_SYNTH_RAW_FIELD, p, "raw_sql_array")
            elif bind_untyped and (p is None or type(p) is str):
                prepped = bridge.DeferredDbPrep(_SYNTH_RAW_FIELD, p, "client_raw_sql")
            else:
                ok_p, prepped = _prep_raw_sql_param(bridge, p, check_sign=check_sign)
                if not ok_p:
                    return None, "has_annotations_or_expressions"
            param_exprs.append(NativeExpr.lit(prepped))
        out_field = getattr(expr, "_output_field_or_none", None)
        if out_field is None or type(out_field) in (models.Field, models.BinaryField):
            res_kind = "raw"
            coerce_kind = None
        else:
            if (
                isinstance(out_field, models.JSONField)
                and getattr(out_field, "decoder", None) is not None
            ):
                return None, "has_annotations_or_expressions"
            res_kind = bridge._output_field_value_kind(out_field)
            if res_kind is None:
                return None, "has_annotations_or_expressions"
            if (
                getattr(type(out_field), "from_db_value", None) is not None
                and res_kind not in ("json", "uuid", "decimal", "date", "datetime", "time", "duration")
            ):
                return None, "has_annotations_or_expressions"
            coerce_kind = res_kind if res_kind in ("int", "float") else ("raw_sql", expr)
        _record_lowered_raw_sql(raw_sql)
        return (
            bridge.ScalarExprMeta(
                output_type=type(out_field),
                native_expr=NativeExpr.generic_func(
                    f"{_RAW_SQL_FUNC_PREFIX}{raw_sql}", param_exprs
                ),
                value_kind=res_kind,
                is_col=False,
                nullable=True,
                coerce_kind=coerce_kind,
                is_raw_sql=True,
                raw_sql_needs_cursor=res_kind in ("int", "float") and not (
                    all(type(p) in (int, float, Decimal) for p in raw_params)
                    and all(ch in "0123456789.()+-*/ \t\r\n" for ch in raw_sql.replace("%s", ""))
                ),
            ),
            None,
        )

    if _DjangoJSONArray is not None and expr_type is _DjangoJSONArray:
        if (
            getattr(expr, "extra", None)
            or expr.template != _DjangoJSONArray.template
            or expr.function != _DjangoJSONArray.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "json":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if src_exprs is None:
            return None, "has_annotations_or_expressions"
        lowered_args: list[NativeExpr] = []
        parsed_vals: list[Any] = []
        json_joins: dict[str, Any] = {}
        for sub_expr in src_exprs:
            v_meta, v_reason = bridge.build_native_scalar_expr(
                schema,
                sub_expr,
                annotations,
                json_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if v_reason is not None or v_meta is None:
                return None, v_reason or "has_annotations_or_expressions"
            if v_meta.value_kind == "other":
                is_std_json = False
                if v_meta.is_col and v_meta.col_ref is not None:
                    c_jk, c_col = v_meta.col_ref
                    if c_jk is None:
                        c_spec = schema.fields_by_column.get(c_col)
                    elif c_jk in json_joins:
                        c_spec = json_joins[c_jk].target_schema.fields_by_column.get(c_col)
                    elif c_jk in required_joins:
                        c_spec = required_joins[c_jk].target_schema.fields_by_column.get(c_col)
                    else:
                        c_spec = None
                    is_std_json = bool(c_spec is not None and bridge._is_standard_json_field(c_spec))
                if not is_std_json:
                    return None, "has_annotations_or_expressions"
            v_native = v_meta.native_expr
            if type(sub_expr) is F and sub_expr.name in annotations:
                return None, "has_annotations_or_expressions"
            if type(sub_expr) not in (Cast, F):
                field = bridge._get_explicit_output_field(sub_expr)
                if (
                    type(sub_expr) is RawSQL
                    or isinstance(field, (models.SmallIntegerField, models.DecimalField))
                    or (isinstance(field, models.CharField) and field.max_length is not None)
                    or (v_meta.value_kind == "decimal" and not v_meta.is_col)
                    or (type(sub_expr) is Value and sub_expr._output_field_or_none is None)
                ):
                    return None, "has_annotations_or_expressions"
                if not v_meta.is_col:
                    if v_meta.value_kind == "str":
                        v_native = NativeExpr.pg_type_cast(v_native, "text")
                    elif v_meta.value_kind == "int":
                        wide = v_meta.output_type in (models.BigIntegerField, models.PositiveBigIntegerField)
                        v_native = NativeExpr.pg_type_cast(v_native, "bigint" if wide else "integer")
                    elif v_meta.value_kind == "float":
                        v_native = NativeExpr.pg_type_cast(v_native, "double precision")
            lowered_args.append(v_native)
            parsed_vals.append(v_meta)
        has_agg = any(m.contains_agg for m in parsed_vals)
        hw, he, hb = bridge._merge_win_flags(*parsed_vals) if parsed_vals else (False, False, False)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        bridge._record_edges(required_joins, list(json_joins.values()))
        merged_ungrouped: list[tuple[str | None, str]] = []
        for m in parsed_vals:
            for r in m.ungrouped_col_refs:
                if r not in merged_ungrouped:
                    merged_ungrouped.append(r)
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.generic_func(_JSON_ARRAY_FUNC_NAME, lowered_args),
                value_kind="json",
                is_col=False,
                nullable=False,
                coerce_kind="json",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(merged_ungrouped),
            ),
            None,
        )

    if expr_type is Now:
        if (
            getattr(expr, "extra", None)
            or expr.template != Now.template
            or getattr(expr, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "datetime":
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.now(),
                value_kind="datetime",
                is_col=False,
                nullable=False,
                coerce_kind="datetime",
            ),
            None,
        )

    if _UUID4 is not None and expr_type is _UUID4:
        if (
            getattr(expr, "extra", None)
            or expr.template != _UUID4.template
            or getattr(expr, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "uuid":
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.uuid4(),
                value_kind="uuid",
                is_col=False,
                nullable=False,
                coerce_kind="uuid",
            ),
            None,
        )

    if _UUID7 is not None and expr_type is _UUID7:
        if getattr(expr, "extra", None) or expr.template != _UUID7.template:
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "uuid":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None) or []
        if len(src_exprs) > 1:
            return None, "has_annotations_or_expressions"
        if len(src_exprs) == 1:
            shift_meta, shift_reason = bridge.build_native_scalar_expr(
                schema,
                src_exprs[0],
                annotations,
                required_joins,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if (
                shift_reason is not None
                or shift_meta is None
                or shift_meta.contains_window
                or shift_meta.value_kind not in ("duration", "null")
            ):
                return None, shift_reason or "has_annotations_or_expressions"
            return (
                bridge.ScalarExprMeta(
                    native_expr=NativeExpr.uuid7(shift_meta.native_expr),
                    value_kind="uuid",
                    is_col=False,
                    nullable=shift_meta.nullable,
                    coerce_kind="uuid",
                    contains_agg=shift_meta.contains_agg,
                    ungrouped_col_refs=shift_meta.ungrouped_col_refs,
                ),
                None,
            )
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.uuid7(None),
                value_kind="uuid",
                is_col=False,
                nullable=False,
                coerce_kind="uuid",
            ),
            None,
        )

    if expr_type in EXTRACT_FUNC_MAP or expr_type is Extract:
        part = (
            EXTRACT_FUNC_MAP[expr_type]
            if expr_type in EXTRACT_FUNC_MAP
            else getattr(expr, "lookup_name", None)
        )
        if part not in (
            "year",
            "iso_year",
            "quarter",
            "month",
            "week",
            "day",
            "week_day",
            "iso_week_day",
            "hour",
            "minute",
            "second",
        ):
            return None, "has_annotations_or_expressions"
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or getattr(expr, "lookup_name", None) != part
        ):
            return None, "has_annotations_or_expressions"
        expr_tzinfo = getattr(expr, "tzinfo", None)
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind != "datetime" and expr_tzinfo is not None:
            return None, "has_annotations_or_expressions"
        if arg_meta.value_kind == "date":
            if part not in DATE_TRANSFORM_PARTS:
                return None, "has_annotations_or_expressions"
            source_kind = "date"
        elif arg_meta.value_kind == "datetime":
            source_kind = "datetime"
        elif arg_meta.value_kind == "time":
            if part not in TIME_TRANSFORM_PARTS:
                return None, "has_annotations_or_expressions"
            source_kind = "time"
        elif arg_meta.value_kind == "duration":
            if part not in DURATION_TRANSFORM_PARTS:
                return None, "has_annotations_or_expressions"
            source_kind = "duration"
        else:
            return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        tz_params = _make_tz_params(expr_tzinfo) if source_kind == "datetime" else None
        is_year_lookup = expr_type in (ExtractYear, ExtractIsoYear)
        year_lookup_explicit_tz = (
            is_year_lookup and source_kind == "datetime" and expr_tzinfo is not None and settings.USE_TZ
        )
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.date_extract(
                    part, source_kind, arg_meta.native_expr, False, tz_params
                ),
                value_kind="int",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
                is_year_lookup=is_year_lookup,
                year_lookup_explicit_tz=year_lookup_explicit_tz,
            ),
            None,
        )

    if expr_type in (TruncDate, TruncTime):
        expected_out = "date" if expr_type is TruncDate else "time"
        if getattr(expr, "extra", None) or expr.template != expr_type.template:
            return None, "has_annotations_or_expressions"
        expr_tzinfo = getattr(expr, "tzinfo", None)
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != expected_out:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind != "datetime":
            return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        tz_params = _make_tz_params(expr_tzinfo)
        native = (
            NativeExpr.trunc_date(arg_meta.native_expr, False, tz_params)
            if expr_type is TruncDate
            else NativeExpr.trunc_time(arg_meta.native_expr, False, tz_params)
        )
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=expected_out,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=expected_out,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in TRUNC_FUNC_MAP or expr_type is Trunc:
        kind = (
            TRUNC_FUNC_MAP[expr_type]
            if expr_type in TRUNC_FUNC_MAP
            else getattr(expr, "kind", None)
        )
        if kind not in DATETIME_TRUNC_KINDS:
            return None, "has_annotations_or_expressions"
        if getattr(expr, "extra", None) or expr.template != expr_type.template:
            return None, "has_annotations_or_expressions"
        expr_tzinfo = getattr(expr, "tzinfo", None)
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        source_kind = arg_meta.value_kind
        if source_kind not in ("date", "datetime", "time"):
            return None, "has_annotations_or_expressions"
        if source_kind != "datetime" and expr_tzinfo is not None:
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is None:
            output_kind = source_kind
        else:
            output_kind = bridge._output_field_value_kind(explicit_out)
            if output_kind not in ("date", "datetime", "time"):
                return None, "has_annotations_or_expressions"
        if source_kind == "date" and (output_kind != "date" or kind not in DATE_TRUNC_KINDS):
            return None, "has_annotations_or_expressions"
        if source_kind == "time" and (output_kind != "time" or kind not in TIME_TRUNC_KINDS):
            return None, "has_annotations_or_expressions"
        if source_kind == "datetime":
            if output_kind == "date" and kind not in DATE_TRUNC_KINDS:
                return None, "has_annotations_or_expressions"
            if output_kind == "time" and kind not in TIME_TRUNC_KINDS:
                return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        tz_params = _make_tz_params(expr_tzinfo) if source_kind == "datetime" else None
        out_coerce: Any = output_kind
        if output_kind == "date":
            out_coerce = ("trunc_date", None)
        elif output_kind == "datetime" and settings.USE_TZ:
            out_coerce = ("trunc_datetime", expr_tzinfo)
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.date_trunc(
                    kind, source_kind, output_kind, arg_meta.native_expr, False, tz_params
                ),
                value_kind=output_kind,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=out_coerce,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Repeat:
        if (
            getattr(expr, "extra", None)
            or expr.template != Repeat.template
            or expr.function != Repeat.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind not in ("str", "null"):
            return None, s_reason or "has_annotations_or_expressions"
        n_meta, n_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if n_reason is not None or n_meta is None or n_meta.value_kind not in ("int", "null"):
            return None, n_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or n_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(s_meta, n_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.CharField,
                native_expr=NativeExpr.repeat(s_meta.native_expr, n_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=s_meta.nullable or n_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=s_meta.ungrouped_col_refs + n_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Reverse:
        if (
            getattr(expr, "extra", None)
            or expr.template != Reverse.template
            or expr.function != Reverse.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("str", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=NativeExpr.reverse(arg_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is StrIndex:
        if (
            getattr(expr, "extra", None)
            or expr.template != StrIndex.template
            or expr.function != StrIndex.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind not in ("str", "null"):
            return None, s_reason or "has_annotations_or_expressions"
        sub_meta, sub_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if sub_reason is not None or sub_meta is None or sub_meta.value_kind not in ("str", "null"):
            return None, sub_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or sub_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(s_meta, sub_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.IntegerField,
                native_expr=NativeExpr.str_index(s_meta.native_expr, sub_meta.native_expr),
                value_kind="int",
                is_col=False,
                nullable=s_meta.nullable or sub_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=s_meta.ungrouped_col_refs + sub_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Chr:
        if (
            getattr(expr, "extra", None)
            or expr.template != Chr.template
            or expr.function != Chr.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("int", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.CharField,
                native_expr=NativeExpr.chr_func(arg_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="str",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (Mod, Power):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        a_meta, a_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if a_reason is not None or a_meta is None:
            return None, a_reason or "has_annotations_or_expressions"
        b_meta, b_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if b_reason is not None or b_meta is None:
            return None, b_reason or "has_annotations_or_expressions"
        allowed_num = ("int", "float", "decimal", "null")
        if a_meta.value_kind not in allowed_num or b_meta.value_kind not in allowed_num:
            return None, "has_annotations_or_expressions"
        non_null_kinds = {a_meta.value_kind, b_meta.value_kind} - {"null"}
        if expr_type is Power and "decimal" in non_null_kinds and "float" in non_null_kinds:
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            if not non_null_kinds:
                return None, "has_annotations_or_expressions"
            res_kind = "decimal" if "decimal" in non_null_kinds else "float"
        has_agg = a_meta.contains_agg or b_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(a_meta, b_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        if expr_type is Mod:
            native = NativeExpr.math_mod(
                a_meta.native_expr,
                b_meta.native_expr,
                a_meta.value_kind == "float",
                b_meta.value_kind == "float",
            )
        else:
            native = NativeExpr.math_power(a_meta.native_expr, b_meta.native_expr)
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=True,
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=a_meta.ungrouped_col_refs + b_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Pi:
        if (
            getattr(expr, "extra", None)
            or expr.template != Pi.template
            or expr.function != Pi.function
            or getattr(expr, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            res_kind = "float"
        native = NativeExpr.math_func("pi", [], 0, False)
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=False,
                coerce_kind=res_kind,
            ),
            None,
        )

    if expr_type in _UNARY_NUMERIC_MATH_MAP:
        fn_kind, domain_nullable = _UNARY_NUMERIC_MATH_MAP[expr_type]
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind not in ("int", "float", "decimal", "null"):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            res_kind = "decimal" if arg_meta.value_kind == "decimal" else "float"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        native = NativeExpr.math_func(fn_kind, [arg_meta.native_expr], 0, False)
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=(True if domain_nullable else arg_meta.nullable),
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in _UNARY_PRESERVE_MATH_MAP:
        fn_kind = _UNARY_PRESERVE_MATH_MAP[expr_type]
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind not in ("int", "float", "decimal", "null"):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            if arg_meta.value_kind == "null":
                return None, "has_annotations_or_expressions"
            res_kind = arg_meta.value_kind
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        native = NativeExpr.math_func(fn_kind, [arg_meta.native_expr], 0, False)
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (ATan2, Log):
        fn_kind = "atan2" if expr_type is ATan2 else "log"
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        a_meta, a_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if a_reason is not None or a_meta is None:
            return None, a_reason or "has_annotations_or_expressions"
        b_meta, b_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if b_reason is not None or b_meta is None:
            return None, b_reason or "has_annotations_or_expressions"
        allowed_num = ("int", "float", "decimal", "null")
        if a_meta.value_kind not in allowed_num or b_meta.value_kind not in allowed_num:
            return None, "has_annotations_or_expressions"
        non_null_kinds = {a_meta.value_kind, b_meta.value_kind} - {"null"}
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            if not non_null_kinds:
                return None, "has_annotations_or_expressions"
            res_kind = "decimal" if "decimal" in non_null_kinds else "float"
        has_agg = a_meta.contains_agg or b_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(a_meta, b_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        pg_mask = 0
        if expr_type is Log:
            if a_meta.value_kind == "float":
                pg_mask |= 1
            if b_meta.value_kind == "float":
                pg_mask |= 2
        native = NativeExpr.math_func(
            fn_kind, [a_meta.native_expr, b_meta.native_expr], pg_mask, False
        )
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=True,
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=a_meta.ungrouped_col_refs + b_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Round:
        if (
            getattr(expr, "extra", None)
            or expr.template != Round.template
            or expr.function != Round.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        a_meta, a_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if a_reason is not None or a_meta is None:
            return None, a_reason or "has_annotations_or_expressions"
        if a_meta.value_kind not in ("int", "float", "decimal", "null"):
            return None, "has_annotations_or_expressions"
        p_meta, p_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if p_reason is not None or p_meta is None:
            return None, p_reason or "has_annotations_or_expressions"
        if p_meta.value_kind not in ("int", "null"):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if ek not in ("int", "float", "decimal"):
                return None, "has_annotations_or_expressions"
            res_kind = ek
        else:
            if a_meta.value_kind == "null":
                return None, "has_annotations_or_expressions"
            res_kind = a_meta.value_kind
        has_agg = a_meta.contains_agg or p_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(a_meta, p_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        prec_raw = src_exprs[1]
        sqlite_neg_round = (
            type(prec_raw) is Value
            and isinstance(prec_raw.value, int)
            and not isinstance(prec_raw.value, bool)
            and prec_raw.value < 0
        )
        pg_mask = 1 if a_meta.value_kind == "float" else 0
        native = NativeExpr.math_func(
            "round", [a_meta.native_expr, p_meta.native_expr], pg_mask, sqlite_neg_round
        )
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else a_meta.output_type,
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=a_meta.nullable or p_meta.nullable,
                coerce_kind=res_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=a_meta.ungrouped_col_refs + p_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (LPad, RPad):
        fn_kind = "lpad" if expr_type is LPad else "rpad"
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 3:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind not in ("str", "null"):
            return None, s_reason or "has_annotations_or_expressions"
        l_meta, l_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if l_reason is not None or l_meta is None or l_meta.value_kind not in ("int", "null"):
            return None, l_reason or "has_annotations_or_expressions"
        f_meta, f_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[2],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if f_reason is not None or f_meta is None or f_meta.value_kind not in ("str", "null"):
            return None, f_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or l_meta.contains_agg or f_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(s_meta, l_meta, f_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.CharField,
                native_expr=NativeExpr.text_func(
                    fn_kind, [s_meta.native_expr, l_meta.native_expr, f_meta.native_expr]
                ),
                value_kind="str",
                is_col=False,
                nullable=s_meta.nullable or l_meta.nullable or f_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=(
                    s_meta.ungrouped_col_refs
                    + l_meta.ungrouped_col_refs
                    + f_meta.ungrouped_col_refs
                ),
            ),
            None,
        )

    if expr_type is Ord:
        if (
            getattr(expr, "extra", None)
            or expr.template != Ord.template
            or expr.function != Ord.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("str", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.IntegerField,
                native_expr=NativeExpr.text_func("ord", [arg_meta.native_expr]),
                value_kind="int",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in _UNARY_HASH_TEXT_MAP:
        fn_kind = _UNARY_HASH_TEXT_MAP[expr_type]
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("str", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=NativeExpr.text_func(fn_kind, [arg_meta.native_expr]),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Collate:
        collation = getattr(expr, "collation", None)
        if (
            not isinstance(collation, str)
            or not _VALID_COLLATION_RE.match(collation)
            or getattr(expr, "extra", None)
            or expr.template != Collate.template
            or expr.function != Collate.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind not in ("str", "null"):
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=NativeExpr.collate(arg_meta.native_expr, collation),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if _ArrayLenTransform is not None and expr_type is _ArrayLenTransform:
        if getattr(expr, "extra", None):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "int":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "pg_array":
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.array_len(arg_meta.native_expr),
                value_kind="int",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="int",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if _SearchVector is not None and expr_type is _SearchVector:
        if (
            getattr(expr, "extra", None)
            or expr.template != _SearchVector.template
            or expr.function != _SearchVector.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs:
            return None, "has_annotations_or_expressions"
        vec_items: list[tuple[NativeExpr, bool]] = []
        sub_metas: list[Any] = []
        for sub_e in src_exprs:
            sm, sr = bridge.build_native_scalar_expr(
                schema,
                sub_e,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if sr is not None or sm is None:
                return None, sr or "has_annotations_or_expressions"
            cast_text = sm.value_kind != "str"
            vec_items.append((sm.native_expr, cast_text))
            sub_metas.append(sm)
        cfg_native: NativeExpr | None = None
        raw_cfg = getattr(expr, "config", None)
        if raw_cfg is not None:
            cfg_inner = raw_cfg.config if (_SearchConfig is not None and isinstance(raw_cfg, _SearchConfig)) else raw_cfg
            cfg_meta, cfg_reason = bridge.build_native_scalar_expr(
                schema,
                cfg_inner,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if cfg_reason is not None or cfg_meta is None or cfg_meta.value_kind != "str":
                return None, cfg_reason or "has_annotations_or_expressions"
            cfg_native = cfg_meta.native_expr
            sub_metas.append(cfg_meta)
        wt_native: NativeExpr | None = None
        raw_wt = getattr(expr, "weight", None)
        if raw_wt is not None:
            wt_meta, wt_reason = bridge.build_native_scalar_expr(
                schema,
                raw_wt,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if wt_reason is not None or wt_meta is None or wt_meta.value_kind != "str":
                return None, wt_reason or "has_annotations_or_expressions"
            wt_native = wt_meta.native_expr
            sub_metas.append(wt_meta)
        has_agg = any(m.contains_agg for m in sub_metas)
        hw, he, hb = bridge._merge_win_flags(*sub_metas)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        ungrouped_sv: tuple[Any, ...] = ()
        for m in sub_metas:
            ungrouped_sv = ungrouped_sv + m.ungrouped_col_refs
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_search_vector(vec_items, cfg_native, wt_native),
                value_kind="search_vector",
                is_col=False,
                nullable=False,
                coerce_kind=None,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=ungrouped_sv,
                pg_search_config=raw_cfg,
            ),
            None,
        )

    if _CombinedSearchVector is not None and expr_type is _CombinedSearchVector:
        if getattr(expr, "connector", None) != _CombinedSearchVector.ADD:
            return None, "has_annotations_or_expressions"
        l_meta, l_r = bridge.build_native_scalar_expr(
            schema,
            expr.lhs,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if l_r is not None or l_meta is None or l_meta.value_kind != "search_vector":
            return None, l_r or "has_annotations_or_expressions"
        r_meta, r_r = bridge.build_native_scalar_expr(
            schema,
            expr.rhs,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if r_r is not None or r_meta is None or r_meta.value_kind != "search_vector":
            return None, r_r or "has_annotations_or_expressions"
        has_agg = l_meta.contains_agg or r_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(l_meta, r_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_search_vector_concat(l_meta.native_expr, r_meta.native_expr),
                value_kind="search_vector",
                is_col=False,
                nullable=l_meta.nullable or r_meta.nullable,
                coerce_kind=None,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=l_meta.ungrouped_col_refs + r_meta.ungrouped_col_refs,
                pg_search_config=getattr(expr, "config", None),
            ),
            None,
        )

    if _SearchQuery is not None and expr_type is _SearchQuery:
        if getattr(expr, "extra", None) or expr.template != _SearchQuery.template:
            return None, "has_annotations_or_expressions"
        search_type = _PG_SEARCH_QUERY_FUNC_MAP.get(getattr(expr, "function", ""))
        if search_type is None:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs:
            return None, "has_annotations_or_expressions"
        raw_cfg = getattr(expr, "config", None)
        cfg_native = None
        sub_metas = []
        if raw_cfg is not None:
            if len(src_exprs) != 2:
                return None, "has_annotations_or_expressions"
            cfg_inner = src_exprs[0].config if (_SearchConfig is not None and isinstance(src_exprs[0], _SearchConfig)) else src_exprs[0]
            cfg_meta, cfg_r = bridge.build_native_scalar_expr(
                schema,
                cfg_inner,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if cfg_r is not None or cfg_meta is None or cfg_meta.value_kind != "str":
                return None, cfg_r or "has_annotations_or_expressions"
            cfg_native = cfg_meta.native_expr
            sub_metas.append(cfg_meta)
            val_raw = src_exprs[1]
        else:
            if len(src_exprs) != 1:
                return None, "has_annotations_or_expressions"
            val_raw = src_exprs[0]
        val_meta, val_r = bridge.build_native_scalar_expr(
            schema,
            val_raw,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if val_r is not None or val_meta is None or val_meta.value_kind != "str":
            return None, val_r or "has_annotations_or_expressions"
        sub_metas.append(val_meta)
        has_agg = any(m.contains_agg for m in sub_metas)
        hw, he, hb = bridge._merge_win_flags(*sub_metas)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        ungrouped_sq: tuple[Any, ...] = ()
        for m in sub_metas:
            ungrouped_sq = ungrouped_sq + m.ungrouped_col_refs
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_search_query(
                    val_meta.native_expr, search_type, cfg_native, bool(getattr(expr, "invert", False))
                ),
                value_kind="search_query",
                is_col=False,
                nullable=val_meta.nullable,
                coerce_kind=None,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=ungrouped_sq,
                pg_search_config=raw_cfg,
            ),
            None,
        )

    if _CombinedSearchQuery is not None and expr_type is _CombinedSearchQuery:
        conn_op = getattr(expr, "connector", None)
        if conn_op == _CombinedSearchQuery.BITAND:
            op_name = "and"
        elif conn_op == _CombinedSearchQuery.BITOR:
            op_name = "or"
        else:
            return None, "has_annotations_or_expressions"
        l_meta, l_r = bridge.build_native_scalar_expr(
            schema,
            expr.lhs,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if l_r is not None or l_meta is None or l_meta.value_kind != "search_query":
            return None, l_r or "has_annotations_or_expressions"
        r_meta, r_r = bridge.build_native_scalar_expr(
            schema,
            expr.rhs,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if r_r is not None or r_meta is None or r_meta.value_kind != "search_query":
            return None, r_r or "has_annotations_or_expressions"
        has_agg = l_meta.contains_agg or r_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(l_meta, r_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_search_query_combine(
                    l_meta.native_expr, op_name, r_meta.native_expr
                ),
                value_kind="search_query",
                is_col=False,
                nullable=l_meta.nullable or r_meta.nullable,
                coerce_kind=None,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=l_meta.ungrouped_col_refs + r_meta.ungrouped_col_refs,
                pg_search_config=getattr(expr, "config", None),
            ),
            None,
        )

    if _SearchRank is not None and expr_type is _SearchRank:
        if getattr(expr, "extra", None) or expr.template != _SearchRank.template:
            return None, "has_annotations_or_expressions"
        fn = getattr(expr, "function", None)
        if fn == "ts_rank":
            cover_density = False
        elif fn == "ts_rank_cd":
            cover_density = True
        else:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) < 2 or len(src_exprs) > 4:
            return None, "has_annotations_or_expressions"
        weights_list: list[float] | None = None
        idx = 0
        if (
            _DjangoCast is not None
            and _ArrayField is not None
            and type(src_exprs[0]) is _DjangoCast
            and isinstance(getattr(src_exprs[0], "output_field", None), _ArrayField)
        ):
            w_srcs = getattr(src_exprs[0], "source_expressions", None)
            if not w_srcs or len(w_srcs) != 1 or type(w_srcs[0]) is not Value:
                return None, "has_annotations_or_expressions"
            raw_ws = w_srcs[0].value
            if not isinstance(raw_ws, (list, tuple)) or len(raw_ws) != 4:
                return None, "has_annotations_or_expressions"
            parsed_ws: list[float] = []
            for w_el in raw_ws:
                if type(w_el) is bool or not isinstance(w_el, (int, float)):
                    return None, "has_annotations_or_expressions"
                fw = float(w_el)
                if not math.isfinite(fw):
                    return None, "has_annotations_or_expressions"
                parsed_ws.append(fw)
            weights_list = parsed_ws
            idx = 1
        if len(src_exprs) - idx not in (2, 3):
            return None, "has_annotations_or_expressions"
        vec_meta, vec_r = bridge.build_native_scalar_expr(
            schema,
            src_exprs[idx],
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if vec_r is not None or vec_meta is None or vec_meta.value_kind != "search_vector":
            return None, vec_r or "has_annotations_or_expressions"
        qry_meta, qry_r = bridge.build_native_scalar_expr(
            schema,
            src_exprs[idx + 1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if qry_r is not None or qry_meta is None or qry_meta.value_kind != "search_query":
            return None, qry_r or "has_annotations_or_expressions"
        sub_metas = [vec_meta, qry_meta]
        norm_native: NativeExpr | None = None
        if len(src_exprs) - idx == 3:
            norm_meta, norm_r = bridge.build_native_scalar_expr(
                schema,
                src_exprs[idx + 2],
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if norm_r is not None or norm_meta is None or norm_meta.value_kind != "int":
                return None, norm_r or "has_annotations_or_expressions"
            norm_native = norm_meta.native_expr
            sub_metas.append(norm_meta)
        has_agg = any(m.contains_agg for m in sub_metas)
        hw, he, hb = bridge._merge_win_flags(*sub_metas)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        ungrouped_rk: tuple[Any, ...] = ()
        for m in sub_metas:
            ungrouped_rk = ungrouped_rk + m.ungrouped_col_refs
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_search_rank(
                    vec_meta.native_expr,
                    qry_meta.native_expr,
                    weights_list,
                    norm_native,
                    cover_density,
                ),
                value_kind="float",
                is_col=False,
                nullable=True,
                coerce_kind="float",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=ungrouped_rk,
            ),
            None,
        )

    if expr_type in _PG_TRIGRAM_EXPR_MAP:
        tri_kind = _PG_TRIGRAM_EXPR_MAP[expr_type]
        if getattr(expr, "extra", None) or expr.template != expr_type.template:
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        l_meta, l_r = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if l_r is not None or l_meta is None or l_meta.value_kind not in ("str", "null"):
            return None, l_r or "has_annotations_or_expressions"
        r_meta, r_r = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if r_r is not None or r_meta is None or r_meta.value_kind not in ("str", "null"):
            return None, r_r or "has_annotations_or_expressions"
        has_agg = l_meta.contains_agg or r_meta.contains_agg
        hw, he, hb = bridge._merge_win_flags(l_meta, r_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_trigram(tri_kind, l_meta.native_expr, r_meta.native_expr),
                value_kind="float",
                is_col=False,
                nullable=True,
                coerce_kind="float",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=l_meta.ungrouped_col_refs + r_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in _PG_RANGE_BOOL_TRANSFORM_MAP:
        rf_kind = _PG_RANGE_BOOL_TRANSFORM_MAP[expr_type]
        if getattr(expr, "extra", None):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "pg_range":
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_range_func(rf_kind, arg_meta.native_expr),
                value_kind="bool",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="bool",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in _PG_RANGE_BOUND_TRANSFORM_MAP:
        rf_kind = _PG_RANGE_BOUND_TRANSFORM_MAP[expr_type]
        if getattr(expr, "extra", None):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "pg_range":
            return None, reason or "has_annotations_or_expressions"
        base_kind = _range_base_kind_from_meta(schema, arg_meta, required_joins)
        if base_kind is None:
            return None, "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_range_func(rf_kind, arg_meta.native_expr),
                value_kind=base_kind,
                is_col=False,
                nullable=True,
                coerce_kind=base_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if _HStoreKeyTransform is not None and expr_type is _HStoreKeyTransform:
        if getattr(expr, "extra", None):
            return None, "has_annotations_or_expressions"
        key_name = getattr(expr, "key_name", None)
        if not isinstance(key_name, str):
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            expr.lhs,
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "pg_hstore":
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_hstore_key(arg_meta.native_expr, key_name),
                value_kind="str",
                is_col=False,
                nullable=True,
                coerce_kind=None,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if (
        (_HStoreKeysTransform is not None and expr_type is _HStoreKeysTransform)
        or (_HStoreValuesTransform is not None and expr_type is _HStoreValuesTransform)
    ):
        hs_kind = "keys" if expr_type is _HStoreKeysTransform else "values"
        if getattr(expr, "extra", None):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=True,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "pg_hstore":
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = bridge._merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.pg_hstore_func(hs_kind, arg_meta.native_expr),
                value_kind="pg_array",
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind="array",
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if _is_generic_standard_agg_func(expr):
        if not allow_aggregates or allow_multi_valued:
            return None, "has_annotations_or_expressions"
        extra = getattr(expr, "extra", None) or {}
        fn_name = extra.get("function", getattr(expr, "function", None))
        if not isinstance(fn_name, str) or not _VALID_SQL_FUNC_RE.match(fn_name):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs:
            return None, "has_annotations_or_expressions"
        local_joins: dict[str, Any] = {}
        arg_metas: list[Any] = []
        for sub_expr in src_exprs:
            am, a_reason = bridge.build_native_scalar_expr(
                schema,
                sub_expr,
                annotations,
                local_joins,
                allow_other_col=True,
                allow_multi_valued=True,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=False,
                filter_annotations=annotations,
            )
            if (
                a_reason is not None
                or am is None
                or am.contains_window
                or am.contains_agg
            ):
                return None, a_reason or "has_annotations_or_expressions"
            arg_metas.append(am)
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None:
            if (
                isinstance(explicit_out, models.DecimalField)
                and explicit_out.decimal_places is not None
            ):
                return None, "has_annotations_or_expressions"
            res_kind = bridge._output_field_value_kind(explicit_out)
            if res_kind is None:
                return None, "has_annotations_or_expressions"
        elif fn_name.upper() == "COUNT":
            res_kind = "int"
        else:
            non_null_kinds = {
                m.value_kind
                for m in arg_metas
                if m.value_kind not in ("null", "other", "pg_array")
            }
            if len(non_null_kinds) != 1 or any(
                m.value_kind in ("other", "pg_array") for m in arg_metas
            ):
                return None, "has_annotations_or_expressions"
            res_kind = next(iter(non_null_kinds))
        native = NativeExpr.generic_func(
            f"{_EXT_AGG_FUNC_PREFIX}{fn_name}",
            [m.native_expr for m in arg_metas],
        )
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        bridge._record_edges(required_joins, list(local_joins.values()))
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=(fn_name.upper() != "COUNT"),
                coerce_kind=(
                    "count"
                    if fn_name.upper() == "COUNT" and res_kind == "int"
                    else (
                        res_kind
                        if res_kind
                        in (
                            "int",
                            "float",
                            "str",
                            "bool",
                            "decimal",
                            "date",
                            "datetime",
                            "time",
                            "uuid",
                            "json",
                        )
                        else None
                    )
                ),
                contains_agg=True,
                ungrouped_col_refs=(),
            ),
            None,
        )

    if _is_generic_standard_func(expr):
        extra = getattr(expr, "extra", None) or {}
        fn_name = extra.get("function", getattr(expr, "function", None))
        if not isinstance(fn_name, str) or not _VALID_SQL_FUNC_RE.match(fn_name):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if src_exprs is None:
            return None, "has_annotations_or_expressions"
        arg_metas: list[Any] = []
        for sub_expr in src_exprs:
            am, a_reason = bridge.build_native_scalar_expr(
                schema,
                sub_expr,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if a_reason is not None or am is None:
                return None, a_reason or "has_annotations_or_expressions"
            arg_metas.append(am)
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is None:
            cls_out = None
            for base in type(expr).__mro__:
                if "output_field" in base.__dict__:
                    cand = base.__dict__["output_field"]
                    if isinstance(cand, models.Field):
                        cls_out = cand
                    break
            explicit_out = cls_out
        if explicit_out is not None:
            res_kind = bridge._output_field_value_kind(explicit_out)
            if res_kind is None:
                return None, "has_annotations_or_expressions"
        else:
            if type(expr)._resolve_output_field is not Func._resolve_output_field:
                return None, "has_annotations_or_expressions"
            non_null_kinds = {
                m.value_kind for m in arg_metas if m.value_kind not in ("null", "other", "pg_array")
            }
            if len(non_null_kinds) != 1 or any(
                m.value_kind in ("other", "pg_array") for m in arg_metas
            ):
                return None, "has_annotations_or_expressions"
            res_kind = next(iter(non_null_kinds))
        has_agg = any(m.contains_agg for m in arg_metas)
        hw, he, hb = bridge._merge_win_flags(*arg_metas) if arg_metas else (False, False, False)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        native = NativeExpr.generic_func(fn_name, [m.native_expr for m in arg_metas])
        if res_kind == "decimal":
            native = NativeExpr.cast_numeric(native)
        ungrouped: tuple[Any, ...] = ()
        for m in arg_metas:
            ungrouped = ungrouped + m.ungrouped_col_refs
        return (
            bridge.ScalarExprMeta(
                native_expr=native,
                value_kind=res_kind,
                is_col=False,
                nullable=True,
                coerce_kind=(res_kind if res_kind in (
                    "int", "float", "str", "bool", "decimal", "date", "datetime", "time", "uuid", "json"
                ) else None),
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=ungrouped,
            ),
            None,
        )

    return None, "has_annotations_or_expressions"


def build_expr_wrapper_q(
    bridge: Any,
    schema: Any,
    q_expr: Q,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    *,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[Any, str | None]:
    if type(q_expr) is not Q:
        return None, "has_annotations_or_expressions"
    cond_wf, cond_hf, cond_joins, cond_reason, cond_empty = bridge.build_native_filter(
        schema,
        (q_expr,),
        {},
        annotations=annotations,
        under_negation=False,
        existing_multi_valued_joins=frozenset(),
        outer_ctx=outer_ctx,
        allow_antijoin=False,
        subquery_dbs=subquery_dbs,
    )
    if cond_reason is not None or cond_hf is not None:
        return None, cond_reason or "has_annotations_or_expressions"
    if any(edge.is_multi_valued for edge in cond_joins.values()):
        return None, "has_joins_or_relations"
    bridge._record_edges(required_joins, list(cond_joins.values()))
    if cond_empty or cond_wf is None:
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.bool_filter(NativeFilter.always_true()),
                value_kind="bool",
                is_col=False,
                nullable=False,
                coerce_kind="bool",
            ),
            None,
        )
    return (
        bridge.ScalarExprMeta(
            native_expr=NativeExpr.bool_filter(cond_wf),
            value_kind="bool",
            is_col=False,
            nullable=(not bool(q_expr.negated)),
            coerce_kind="bool",
        ),
        None,
    )


def _synth_field_for_kind(val_kind: str) -> models.Field | None:
    if val_kind == "int":
        return _SYNTH_INT_FIELD
    if val_kind == "str":
        return _SYNTH_CHAR_FIELD
    if val_kind == "date":
        return _SYNTH_DATE_FIELD
    if val_kind == "time":
        return _SYNTH_TIME_FIELD
    if val_kind == "datetime":
        return _SYNTH_DATETIME_FIELD
    if val_kind == "float":
        return _SYNTH_FLOAT_FIELD
    if val_kind == "decimal":
        return _SYNTH_DECIMAL_FIELD
    return None


def _is_standard_transform_class(field: models.Field, transform_name: str) -> type | None:
    tf = field.get_transform(transform_name)
    if tf is None:
        return None
    if tf in _SUPPORTED_STD_TRANSFORMS:
        return tf
    return None


def has_supported_transform(field: models.Field, transform_name: str) -> bool:
    return _is_standard_transform_class(field, transform_name) is not None


def _prep_transform_scalar(
    val_kind: str, value: Any, lookup_name: str, bridge: Any
) -> tuple[bool, Any]:
    if isinstance(value, (BaseExpression, Combinable, QuerySet)):
        return False, None
    if val_kind == "int":
        if (type(value) is int or (isinstance(value, int) and not isinstance(value, bool))) and (
            _I64_MIN <= int(value) <= _I64_MAX
        ):
            return True, int(value)
        return False, None
    if val_kind == "float":
        if (type(value) in (float, int) or (isinstance(value, int) and not isinstance(value, bool))) and math.isfinite(float(value)):
            return True, float(value)
        return False, None
    if val_kind == "str":
        if type(value) is str:
            return True, value
        if isinstance(value, str):
            return True, str(value)
        if isinstance(value, uuid.UUID) or type(value) is int:
            return True, str(value)
        return False, None
    if val_kind == "date":
        if type(value) is datetime.date:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DATE_FIELD, value, lookup_name)
        return False, None
    if val_kind == "time":
        if type(value) is datetime.time and value.tzinfo is None:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_TIME_FIELD, value, lookup_name)
        return False, None
    if val_kind == "decimal":
        if isinstance(value, Decimal) and value.is_finite():
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DECIMAL_FIELD, value, lookup_name)
        if type(value) is int and _I64_MIN <= value <= _I64_MAX:
            return True, bridge.DeferredDbPrep(bridge._SYNTH_DECIMAL_FIELD, Decimal(value), lookup_name)
        return False, None
    return False, None


def apply_transform_chain_to_expr(
    initial_expr: NativeExpr,
    initial_kind: str,
    initial_field: models.Field,
    segments: list[str],
    *,
    allow_chr_under_negation_nullable: bool = True,
) -> tuple[NativeExpr, str, models.Field, list[tuple[type, str]], str | None] | None:
    if not segments:
        return None
    cur_expr = initial_expr
    cur_kind = initial_kind
    cur_field = initial_field
    cur_coerce: str | None = None
    tf_chain: list[tuple[type, str]] = []

    for seg in segments:
        tf = None
        if tf_chain:
            prev_tf = tf_chain[-1][0]
            found_prev = prev_tf.get_lookups().get(seg)
            if found_prev is not None:
                if found_prev in _SUPPORTED_STD_TRANSFORMS:
                    tf = found_prev
                else:
                    return None
        if tf is None:
            tf = _is_standard_transform_class(cur_field, seg)
        if tf is None:
            return None
        if tf in EXTRACT_FUNC_MAP:
            part = EXTRACT_FUNC_MAP[tf]
            if cur_kind == "date":
                if part not in DATE_TRANSFORM_PARTS:
                    return None
                src_kind = "date"
            elif cur_kind == "datetime":
                src_kind = "datetime"
            elif cur_kind == "time":
                if part not in TIME_TRANSFORM_PARTS:
                    return None
                src_kind = "time"
            else:
                return None
            tz_params = _make_tz_params(None) if src_kind == "datetime" else None
            cur_expr = NativeExpr.date_extract(part, src_kind, cur_expr, False, tz_params)
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf is TruncDate:
            if cur_kind != "datetime":
                return None
            cur_expr = NativeExpr.trunc_date(cur_expr, False, _make_tz_params(None))
            cur_kind = "date"
            cur_field = _SYNTH_DATE_FIELD
            cur_coerce = "date"
        elif tf is TruncTime:
            if cur_kind != "datetime":
                return None
            cur_expr = NativeExpr.trunc_time(cur_expr, False, _make_tz_params(None))
            cur_kind = "time"
            cur_field = _SYNTH_TIME_FIELD
            cur_coerce = "time"
        elif tf in (Lower, Upper):
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.func("lower" if tf is Lower else "upper", cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Length:
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.func("length", cur_expr)
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf in (Trim, LTrim, RTrim):
            if cur_kind != "str":
                return None
            fn_name = "trim" if tf is Trim else ("ltrim" if tf is LTrim else "rtrim")
            cur_expr = NativeExpr.ext_unary(fn_name, cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Reverse:
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.reverse(cur_expr)
            cur_kind = "str"
            cur_coerce = None
        elif tf is Abs:
            if cur_kind not in ("int", "float", "decimal"):
                return None
            cur_expr = NativeExpr.ext_unary("abs", cur_expr)
            if cur_kind == "decimal":
                cur_expr = NativeExpr.cast_numeric(cur_expr)
                cur_coerce = "decimal"
            else:
                cur_coerce = None
        elif tf is Chr:
            if cur_kind != "int" or not allow_chr_under_negation_nullable:
                return None
            cur_expr = NativeExpr.chr_func(cur_expr)
            cur_kind = "str"
            cur_field = _SYNTH_CHAR_FIELD
            cur_coerce = None
        elif _ArrayLenTransform is not None and tf is _ArrayLenTransform:
            if cur_kind != "pg_array":
                return None
            cur_expr = NativeExpr.array_len(cur_expr)
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf in _UNARY_NUMERIC_MATH_MAP:
            if cur_kind not in ("int", "float", "decimal"):
                return None
            fn_kind, _ = _UNARY_NUMERIC_MATH_MAP[tf]
            cur_expr = NativeExpr.math_func(fn_kind, [cur_expr], 0, False)
            if cur_kind == "decimal":
                cur_expr = NativeExpr.cast_numeric(cur_expr)
                cur_kind = "decimal"
                cur_field = _SYNTH_DECIMAL_FIELD
                cur_coerce = "decimal"
            else:
                cur_kind = "float"
                cur_field = _SYNTH_FLOAT_FIELD
                cur_coerce = "float"
        elif tf in _UNARY_PRESERVE_MATH_MAP:
            if cur_kind not in ("int", "float", "decimal"):
                return None
            fn_kind = _UNARY_PRESERVE_MATH_MAP[tf]
            cur_expr = NativeExpr.math_func(fn_kind, [cur_expr], 0, False)
            if cur_kind == "decimal":
                cur_expr = NativeExpr.cast_numeric(cur_expr)
            cur_coerce = cur_kind
        elif tf is Round:
            if cur_kind not in ("int", "float", "decimal"):
                return None
            pg_mask = 1 if cur_kind == "float" else 0
            cur_expr = NativeExpr.math_func("round", [cur_expr, NativeExpr.lit(0)], pg_mask, False)
            if cur_kind == "decimal":
                cur_expr = NativeExpr.cast_numeric(cur_expr)
            cur_coerce = cur_kind
        elif tf is Ord:
            if cur_kind != "str":
                return None
            cur_expr = NativeExpr.text_func("ord", [cur_expr])
            cur_kind = "int"
            cur_field = _SYNTH_INT_FIELD
            cur_coerce = "int"
        elif tf in _UNARY_HASH_TEXT_MAP:
            if cur_kind != "str":
                return None
            fn_kind = _UNARY_HASH_TEXT_MAP[tf]
            cur_expr = NativeExpr.text_func(fn_kind, [cur_expr])
            cur_kind = "str"
            cur_coerce = None
        else:
            return None
        tf_chain.append((tf, seg))

    return cur_expr, cur_kind, cur_field, tf_chain, cur_coerce


def build_transform_chain_filter(
    bridge: Any,
    schema: Any,
    spec: Any | None,
    initial_expr: NativeExpr,
    initial_kind: str,
    initial_field: models.Field,
    initial_nullable: bool,
    segments: list[str],
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    under_negation: bool,
    outer_ctx: Any,
    *,
    guard_lhs_null: bool = True,
    current_negated: bool = False,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if not segments:
        return None, "has_unsupported_lookup"

    if len(segments) >= 2 and segments[-1] in _TERMINAL_LOOKUPS:
        tf_segments = segments[:-1]
        terminal_lookup = segments[-1]
    else:
        tf_segments = segments
        terminal_lookup = "exact"

    applied = apply_transform_chain_to_expr(
        initial_expr,
        initial_kind,
        initial_field,
        tf_segments,
        allow_chr_under_negation_nullable=not (under_negation and initial_nullable),
    )
    if applied is None:
        return None, "has_unsupported_lookup"
    cur_expr, cur_kind, cur_field, tf_chain, _ = applied

    last_tf = tf_chain[-1][0]
    tf_lookup_cls = last_tf.get_lookups().get(terminal_lookup)
    if tf_lookup_cls is not None:
        if not issubclass(tf_lookup_cls, Lookup) or getattr(tf_lookup_cls, "__module__", "") != "django.db.models.lookups":
            return None, "has_unsupported_lookup"
    elif not bridge._lookup_class_is_standard(cur_field, terminal_lookup):
        return None, "has_unsupported_lookup"

    # Match Django's index-friendly YearLookup bounds optimization for direct integer comparisons
    # on DateField / DateTimeField `year` and `iso_year` transforms.
    if (
        spec is not None
        and (spec.is_date or spec.is_datetime)
        and len(tf_chain) == 1
        and last_tf in (ExtractYear, ExtractIsoYear)
        and terminal_lookup in ("exact", "gt", "gte", "lt", "lte")
        and type(value) is int
    ):
        is_iso = last_tf is ExtractIsoYear
        max_year = 9998 if is_iso else 9999
        if not (1 <= value <= max_year):
            return None, "has_unsupported_lookup"
        if spec.is_date:
            target = spec.field.target_field if spec.is_foreign_key else spec.field
            if is_iso:
                start_d = datetime.date.fromisocalendar(value, 1, 1)
                finish_d = datetime.date.fromisocalendar(value + 1, 1, 1) - datetime.timedelta(days=1)
            else:
                start_d = datetime.date(value, 1, 1)
                finish_d = datetime.date(value, 12, 31)
            start_v = bridge.DeferredDbPrep(target, start_d, terminal_lookup)
            finish_v = bridge.DeferredDbPrep(target, finish_d, terminal_lookup)
        else:
            start_v = bridge.DeferredYearBound(value, is_iso, 0)
            finish_v = bridge.DeferredYearBound(value, is_iso, 1)
        if terminal_lookup == "exact":
            return NativeFilter.atom(spec.column, "range", (start_v, finish_v), join_key), None
        if terminal_lookup == "gt":
            return NativeFilter.atom(spec.column, "gt", finish_v, join_key), None
        if terminal_lookup == "gte":
            return NativeFilter.atom(spec.column, "gte", start_v, join_key), None
        if terminal_lookup == "lt":
            return NativeFilter.atom(spec.column, "lt", start_v, join_key), None
        return NativeFilter.atom(spec.column, "lte", finish_v, join_key), None

    if terminal_lookup == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        op = "isnull_true" if value else "isnull_false"
        return (
            NativeFilter.expr_cmp(
                cur_expr, op, None, guard_lhs_null=False, guard_rhs_null=False
            ),
            None,
        )

    if terminal_lookup == "exact" and value is None:
        return (
            NativeFilter.expr_cmp(
                cur_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
            ),
            None,
        )

    if terminal_lookup == "in" and isinstance(value, (QuerySet, Subquery)):
        sub_plan, column, reason = bridge.build_native_subquery_plan(
            value,
            schema,
            annotations,
            required_joins,
            for_exists=False,
            for_in=True,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or sub_plan is None or column is None:
            return None, reason or "has_annotations_or_expressions"
        if not bridge._kinds_comparable(cur_kind, column.value_kind):
            return None, "has_annotations_or_expressions"
        if under_negation and column.nullable:
            return None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_in_subquery(cur_expr, sub_plan, guard_lhs_null=guard_lhs_null),
            None,
        )

    if isinstance(value, QuerySet):
        return None, "has_annotations_or_expressions"

    if isinstance(value, (BaseExpression, Combinable)):
        if terminal_lookup not in bridge.EXPR_CMP_LOOKUPS:
            return None, "has_annotations_or_expressions"
        rhs_meta, reason = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or rhs_meta is None or rhs_meta.requires_lookup_fallback(terminal_lookup):
            return None, reason or "has_annotations_or_expressions"
        if rhs_meta.value_kind == "null":
            return None, "has_annotations_or_expressions"
        if not bridge._kinds_comparable(cur_kind, rhs_meta.value_kind):
            return None, "has_annotations_or_expressions"
        return (
            NativeFilter.expr_cmp(
                cur_expr,
                terminal_lookup,
                rhs_meta.native_expr,
                guard_lhs_null=guard_lhs_null,
                guard_rhs_null=spec is not None and bridge._rhs_needs_null_guard(rhs_meta),
            ),
            None,
        )

    if terminal_lookup in bridge.EXPR_CMP_LOOKUPS:
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = _prep_transform_scalar(cur_kind, value, terminal_lookup, bridge)
        if not ok:
            return None, "has_unsupported_lookup"
        rhs_lit = NativeExpr.lit(prepped)
        if cur_kind == "decimal":
            rhs_lit = NativeExpr.cast_numeric(rhs_lit)
        return (
            NativeFilter.expr_cmp(
                cur_expr,
                terminal_lookup,
                rhs_lit,
                guard_lhs_null=guard_lhs_null,
                guard_rhs_null=False,
            ),
            None,
        )

    if terminal_lookup == "in":
        if cur_kind == "decimal":
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        prepped_items: list[Any] = []
        has_null = False
        for item in value:
            if item is None:
                has_null = True
                continue
            ok, prepped = _prep_transform_scalar(cur_kind, item, "in", bridge)
            if not ok:
                return None, "has_unsupported_lookup"
            prepped_items.append(prepped)
        if (
            bridge._DJANGO_61
            and current_negated
            and spec is not None
            and (initial_nullable or join_key is not None)
            and has_null
        ):
            return NativeFilter.combine_or(
                NativeFilter.expr_in_list(cur_expr, prepped_items, guard_lhs_null=False),
                NativeFilter.atom(spec.column, "isnull", True, join_key),
            ), None
        return NativeFilter.expr_in_list(cur_expr, prepped_items, guard_lhs_null=guard_lhs_null), None

    if terminal_lookup == "range":
        if cur_kind == "decimal":
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if lo_raw is None or hi_raw is None:
            return None, "has_unsupported_lookup"
        ok_lo, lo = _prep_transform_scalar(cur_kind, lo_raw, "range", bridge)
        ok_hi, hi = _prep_transform_scalar(cur_kind, hi_raw, "range", bridge)
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.expr_range(cur_expr, lo, hi, guard_lhs_null=guard_lhs_null), None

    if terminal_lookup in bridge.TEXT_LOOKUPS:
        if cur_kind != "str":
            return None, "has_unsupported_lookup"
        if type(value) is str:
            val_str = value
        elif isinstance(value, str):
            val_str = str(value)
        elif isinstance(value, uuid.UUID) or type(value) is int:
            if terminal_lookup == "iexact":
                return bridge._build_typed_iexact(
                    cur_expr, value, guard_lhs_null=guard_lhs_null
                ), None
            val_str = str(value)
        else:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_text_lookup(
                cur_expr, terminal_lookup, val_str, guard_lhs_null=guard_lhs_null
            ),
            None,
        )

    return None, "has_unsupported_lookup"


def build_datetime_transform_filter(
    bridge: Any,
    schema: Any,
    spec: Any,
    transform_name: str,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    under_negation: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    segments = [transform_name] if lookup_name == "exact" else [transform_name, lookup_name]
    return build_transform_chain_filter(
        bridge,
        schema,
        spec,
        NativeExpr.col(spec.column, join_key),
        bridge._field_value_kind(spec),
        spec.field,
        spec.nullable,
        segments,
        value,
        join_key,
        annotations,
        required_joins,
        under_negation,
        outer_ctx,
        guard_lhs_null=True,
        subquery_dbs=subquery_dbs,
    )


def is_json_key_path(field: Any, path: Iterable[str], *, nested: bool = False) -> bool:
    for segment in path:
        if nested and segment in KeyTransform.get_class_lookups():
            return False
        transform = field.get_transform(segment)
        if type(transform) is not KeyTransformFactory or transform.key_name != segment:
            return False
        nested = True
    return True


def is_standard_json_key_lookup(name: str) -> bool:
    return KeyTransform.get_class_lookups().get(name) is _JSON_KEY_LOOKUPS.get(name)


def supports_json_has_key(field: Any, path: list[str]) -> bool:
    return (
        field.get_lookup("exact") is JSONExact
        and field.get_lookup("has_key") is HasKey
        and (not path or is_standard_json_key_lookup("has_key"))
        and is_json_key_path(field, path)
    )


def build_json_path_filter(
    bridge: Any,
    spec: Any,
    segments: list[str],
    value: Any,
    join_key: str | None,
    *,
    schema: Any = None,
    annotations: dict[str, Any] | None = None,
    required_joins: dict[str, Any] | None = None,
    under_negation: bool = False,
    outer_ctx: Any = None,
    subquery_dbs: set[str] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    if not segments or not spec.is_json:
        return None, "has_unsupported_lookup"
    if isinstance(value, QuerySet):
        return None, "has_annotations_or_expressions"
    last = segments[-1]
    is_nested = len(segments) >= 2
    if last == "has_key":
        if not supports_json_has_key(spec.field, segments[:-1]):
            return None, "has_unsupported_lookup"
    elif (
        spec.field.get_lookup("exact") is not JSONExact
        or (is_nested and not is_standard_json_key_lookup(last))
        or not is_json_key_path(spec.field, segments[:-1])
    ):
        return None, "has_unsupported_lookup"

    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field

    if last in ("contains", "contained_by"):
        expected_cls = DataContains if last == "contains" else ContainedBy
        if spec.field.get_lookup(last) is not expected_cls:
            return None, "has_unsupported_lookup"
        if value is None:
            raise ValueError("Cannot use None as a query value")
        path = segments[:-1]
        if isinstance(value, (BaseExpression, Combinable)):
            if _is_json_null(value):
                pg_val: Any = (
                    bridge.DeferredDbPrep(target, None, last)
                    if getattr(target, "encoder", None) is not None
                    else "null"
                )
                ctor = (
                    NativeFilter.json_contains
                    if last == "contains"
                    else NativeFilter.json_contained_by
                )
                return ctor(spec.column, path, pg_val, join_key), None
            if type(value) is Value:
                explicit_of = bridge._get_explicit_output_field(value)
                inner_val = value.value
                if inner_val is None:
                    if explicit_of is None or not isinstance(explicit_of, models.JSONField):
                        return None, "has_annotations_or_expressions"
                    pg_val = (
                        bridge.DeferredDbPrep(target, None, last)
                        if getattr(target, "encoder", None) is not None
                        else "null"
                    )
                    ctor = (
                        NativeFilter.json_contains
                        if last == "contains"
                        else NativeFilter.json_contained_by
                    )
                    return ctor(spec.column, path, pg_val, join_key), None
                if getattr(target, "encoder", None) is not None:
                    pg_val = bridge.DeferredDbPrep(target, inner_val, last)
                elif bridge._is_valid_json_value(inner_val):
                    pg_val = json.dumps(inner_val)
                else:
                    return None, "has_annotations_or_expressions"
                ctor = (
                    NativeFilter.json_contains
                    if last == "contains"
                    else NativeFilter.json_contained_by
                )
                return ctor(spec.column, path, pg_val, join_key), None
            if schema is None or annotations is None or required_joins is None:
                return None, "has_annotations_or_expressions"
            rhs_meta, rhs_reason = bridge.build_native_scalar_expr(
                schema,
                value,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if rhs_reason is not None or rhs_meta is None or rhs_meta.contains_window:
                return None, rhs_reason or "has_annotations_or_expressions"
            is_json_rhs = rhs_meta.value_kind == "json"
            if not is_json_rhs and rhs_meta.is_col and rhs_meta.col_ref is not None:
                r_jk, r_col = rhs_meta.col_ref
                r_spec = (
                    schema.fields_by_column.get(r_col)
                    if r_jk is None
                    else (
                        required_joins[r_jk].target_schema.fields_by_column.get(r_col)
                        if r_jk in required_joins
                        else None
                    )
                )
                is_json_rhs = bool(r_spec is not None and r_spec.is_json)
            if not is_json_rhs:
                return None, "has_annotations_or_expressions"
            expr_ctor = (
                NativeFilter.json_contains_expr
                if last == "contains"
                else NativeFilter.json_contained_by_expr
            )
            return expr_ctor(spec.column, path, rhs_meta.native_expr, join_key), None
        if getattr(target, "encoder", None) is not None:
            pg_val = bridge.DeferredDbPrep(target, value, last)
        else:
            if not bridge._is_valid_json_value(value):
                return None, "has_unsupported_lookup"
            pg_val = json.dumps(value)
        ctor = NativeFilter.json_contains if last == "contains" else NativeFilter.json_contained_by
        return ctor(spec.column, path, pg_val, join_key), None

    guard_col_null = value is not None
    if isinstance(value, (BaseExpression, Combinable)):
        if (
            _is_json_null(value)
            and last not in ("has_key", "has_keys", "has_any_keys", "isnull", "gt", "gte", "lt", "lte", "in")
            and last not in _JSON_KEY_TEXT_LOOKUP_CLASSES
            and last not in _UNSUPPORTED_JSON_TERMINAL_LOOKUPS
        ):
            value = None
        else:
            return None, "has_annotations_or_expressions"

    if last == "has_key":
        if not isinstance(value, str):
            return None, "has_unsupported_lookup"
        key_str = value if type(value) is str else str.__str__(value)
        return NativeFilter.json_has_key(spec.column, segments[:-1], key_str, join_key), None

    if last in ("has_keys", "has_any_keys"):
        expected_cls = HasKeys if last == "has_keys" else HasAnyKeys
        if spec.field.get_lookup(last) is not expected_cls:
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple, set, frozenset, dict, KeysView, ValuesView)):
            return None, "has_unsupported_lookup"
        prepped_keys: list[str] = []
        for item in value:
            if isinstance(item, (BaseExpression, Combinable, QuerySet)):
                return None, "has_annotations_or_expressions"
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                return None, "has_unsupported_lookup"
            prepped_keys.append(str(item))
        if not prepped_keys:
            return None, "has_unsupported_lookup"
        ctor = NativeFilter.json_has_keys if last == "has_keys" else NativeFilter.json_has_any_keys
        return ctor(spec.column, segments[:-1], prepped_keys, join_key), None

    if last == "isnull" and is_nested:
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return NativeFilter.json_isnull(spec.column, segments[:-1], value, join_key), None

    if is_nested and last in _JSON_KEY_TEXT_LOOKUP_CLASSES:
        if type(value) is str:
            val_str = value
        elif isinstance(value, str):
            if last == "iexact":
                lhs = NativeExpr.json_extract(spec.column, segments[:-1], True, join_key)
                predicate = bridge._build_typed_iexact(lhs, value, guard_lhs_null=False)
                if under_negation:
                    predicate = NativeFilter.combine_and(
                        predicate, NativeFilter.atom(spec.column, "isnull", False, join_key)
                    )
                return predicate, None
            val_str = str(value)
        elif isinstance(value, uuid.UUID) or type(value) is int:
            if last == "iexact":
                return None, "has_unsupported_lookup"
            val_str = str(value)
        else:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.json_text_lookup(spec.column, segments[:-1], last, val_str, join_key),
            None,
        )

    if getattr(target, "encoder", None) is not None:
        return None, "has_unsupported_lookup"

    if last in ("gt", "gte", "lt", "lte"):
        if not is_nested:
            if not bridge._lookup_class_is_standard(spec.field, last):
                return None, "has_unsupported_lookup"
            if value is None:
                raise ValueError("Cannot use None as a query value")
            if not bridge._is_valid_json_value(value):
                return None, "has_unsupported_lookup"
            param = bridge.DeferredDbPrep(target, value, last)
            return NativeFilter.atom(spec.column, last, param, join_key), None
        t = type(value)
        if t is int and _I64_MIN <= value <= _I64_MAX:
            sqlite_val = value
        elif t is float and math.isfinite(value):
            sqlite_val = value
        elif t is str:
            sqlite_val = value
        else:
            return None, "has_unsupported_lookup"
        pg_val = bridge.DeferredDbPrep(target, value, last)
        return NativeFilter.json_cmp(spec.column, segments[:-1], last, sqlite_val, pg_val, join_key), None

    if last == "in":
        if not is_nested and spec.field.get_lookup("in") is not _JSONIn:
            return None, "has_unsupported_lookup"
        if not isinstance(value, (list, tuple, set, frozenset)):
            return None, "has_unsupported_lookup"
        if bridge._DJANGO_61 and any(item is None for item in value):
            return None, "has_unsupported_lookup"
        sqlite_items: list[tuple[str, bool]] = []
        pg_vals: list[Any] = []
        for item in bridge._json_in_items(value):
            if item is None:
                continue
            if not bridge._is_valid_json_value(item):
                return None, "has_unsupported_lookup"
            jstr = json.dumps(item)
            sqlite_items.append((jstr, jstr in _SQLITE_JSON_DATATYPE_VALUES))
            pg_vals.append(bridge.DeferredDbPrep(target, item, "in"))
        if not is_nested and _JSONIn is _django_lookups.In:
            return NativeFilter.atom(spec.column, "in", pg_vals, join_key), None
        return NativeFilter.json_in_list(spec.column, segments[:-1], sqlite_items, pg_vals, join_key), None

    if last in _UNSUPPORTED_JSON_TERMINAL_LOOKUPS:
        return None, "has_unsupported_lookup"

    if last == "exact" and len(segments) >= 2:
        path = segments[:-1]
    else:
        if (
            spec.field.get_lookup(last) is not None
            or not is_standard_json_key_lookup("exact")
            or not is_json_key_path(spec.field, [last], nested=is_nested)
        ):
            return None, "has_unsupported_lookup"
        path = segments

    if not bridge._is_valid_json_value(value):
        return None, "has_unsupported_lookup"
    jstr = json.dumps(value)
    is_dt = jstr in _SQLITE_JSON_DATATYPE_VALUES
    pg_val = bridge.DeferredDbPrep(target, value, "exact")
    return NativeFilter.json_exact(
        spec.column, path, jstr, is_dt, pg_val, join_key, guard_col_null=guard_col_null
    ), None


def _pg_array_cast_type(base_field: models.Field, _depth: int = 0) -> str | None:
    if _depth > 7:
        return None
    if _ArrayField is not None and isinstance(base_field, _ArrayField):
        inner = _pg_array_cast_type(base_field.base_field, _depth + 1)
        return f"{inner}[]" if inner is not None else None
    ft = type(base_field)
    if ft in (models.SmallIntegerField, models.PositiveSmallIntegerField):
        return "smallint[]"
    if ft in (models.IntegerField, models.PositiveIntegerField):
        return "integer[]"
    if ft in (models.BigIntegerField, models.PositiveBigIntegerField):
        return "bigint[]"
    if ft is models.BooleanField:
        return "boolean[]"
    if ft is models.FloatField:
        return "double precision[]"
    if ft is models.DecimalField:
        digits = base_field.max_digits
        places = base_field.decimal_places
        if digits is None and places is None:
            return "numeric[]"
        if type(digits) is int and type(places) is int and 0 <= places <= digits and 1 <= digits <= 1000:
            return f"numeric({digits},{places})[]"
        return None
    if ft is models.TextField:
        return "text[]"
    if ft is models.UUIDField:
        return "uuid[]"
    if ft is models.DateField:
        return "date[]"
    if ft is models.DateTimeField:
        return "timestamp with time zone[]"
    if ft is models.TimeField:
        return "time[]"
    if isinstance(
        base_field,
        (
            models.CharField,
            models.SlugField,
            models.EmailField,
            models.URLField,
            models.FilePathField,
        ),
    ):
        ml = getattr(base_field, "max_length", None)
        if type(ml) is int and ml > 0:
            return f"varchar({ml})[]"
        return "text[]"
    return None


def prep_pg_array_value(
    base_spec: Any,
    value: Any,
    *,
    uuid_as_str: bool = False,
    for_lookup: bool = False,
    _depth: int = 0,
) -> tuple[bool, list[Any] | None]:
    if _depth > 8 or not isinstance(value, (list, tuple)) or base_spec.is_json:
        return False, None
    elems: list[Any] = []
    if base_spec.is_pg_array:
        inner_base = base_spec.array_base_spec
        if inner_base is None:
            return False, None
        expected_len: int | None = None
        for el in value:
            if el is None or (for_lookup and not isinstance(el, list)):
                return False, None
            ok_sub, sub_elems = prep_pg_array_value(
                inner_base, el, uuid_as_str=uuid_as_str, for_lookup=for_lookup, _depth=_depth + 1
            )
            if not ok_sub or sub_elems is None:
                return False, None
            if expected_len is None:
                expected_len = len(sub_elems)
            elif len(sub_elems) != expected_len:
                return False, None
            elems.append(sub_elems)
        return True, elems

    for el in value:
        if el is None:
            elems.append(None)
            continue
        if isinstance(el, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
            return False, None
        if base_spec.is_fast_int:
            iv: int | None = None
            if type(el) is int or (isinstance(el, int) and not isinstance(el, bool)):
                iv = int(el)
            elif isinstance(el, str):
                try:
                    iv = int(el)
                except ValueError:
                    return False, None
            else:
                return False, None
            if not (_I64_MIN <= iv <= _I64_MAX):
                return False, None
            if base_spec.int_min is not None and iv < base_spec.int_min:
                return False, None
            if base_spec.int_max is not None and iv > base_spec.int_max:
                return False, None
            elems.append(iv)
        elif base_spec.is_fast_str:
            if type(el) is str:
                elems.append(el)
            elif isinstance(el, str):
                elems.append(str(el))
            elif isinstance(el, uuid.UUID) or type(el) is int:
                elems.append(str(el))
            else:
                return False, None
        elif base_spec.is_boolean:
            if type(el) is not bool:
                return False, None
            elems.append(el)
        elif base_spec.is_decimal:
            if for_lookup and _depth and (type(el) is not Decimal or not el.is_finite()):
                return False, None
            elems.append(base_spec.field.get_prep_value(el))
        elif base_spec.is_fast_float:
            if type(el) is float and math.isfinite(el):
                elems.append(el)
            elif (
                type(el) is int or (isinstance(el, int) and not isinstance(el, bool))
            ) and math.isfinite(float(el)):
                elems.append(float(el))
            else:
                return False, None
        elif base_spec.is_datetime or base_spec.is_time or base_spec.is_date:
            if for_lookup and _depth:
                return False, None
            prepared = base_spec.field.get_prep_value(el)
            if base_spec.is_time and prepared is not None and prepared.tzinfo is not None:
                prepared = prepared.replace(tzinfo=None)
            elems.append(prepared)
        elif base_spec.is_uuid:
            if isinstance(el, uuid.UUID):
                elems.append(str(el) if uuid_as_str else el)
            elif isinstance(el, str):
                try:
                    u = uuid.UUID(el)
                except (ValueError, AttributeError):
                    return False, None
                elems.append(str(u) if uuid_as_str else u)
            else:
                return False, None
        else:
            return False, None
        if for_lookup and _depth and type(elems[-1]) is not type(el):
            return False, None
    return True, elems


def build_pg_array_filter(
    spec: Any,
    lookup_name: str,
    value: Any,
    join_key: str | None,
) -> tuple[NativeFilter | None, str | None]:
    if not spec.is_pg_array:
        return None, "has_unsupported_lookup"
    if lookup_name == "exact":
        if value is None:
            return NativeFilter.atom(spec.column, "exact", None, join_key), None
        base_spec = spec.array_base_spec
        if base_spec is None:
            return None, "has_unsupported_lookup"
        pg_array_type = _pg_array_cast_type(spec.field.base_field)
        if pg_array_type is None:
            return None, "has_unsupported_lookup"
        ok_arr, elems = prep_pg_array_value(base_spec, value, for_lookup=True)
        if not ok_arr or elems is None:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_cmp(
                NativeExpr.col(spec.column, join_key),
                "exact",
                NativeExpr.pg_cast_expr(NativeExpr.lit(elems), pg_array_type),
                guard_lhs_null=True,
                guard_rhs_null=False,
            ),
            None,
        )
    if lookup_name not in ("contains", "contained_by", "overlap"):
        return None, "has_unsupported_lookup"
    expected_map = {
        "contains": _ArrayContains,
        "contained_by": _ArrayContainedBy,
        "overlap": _ArrayOverlap,
    }
    expected_cls = expected_map.get(lookup_name)
    if expected_cls is None or spec.field.get_lookup(lookup_name) is not expected_cls:
        return None, "has_unsupported_lookup"
    if not isinstance(value, (list, tuple)):
        return None, "has_unsupported_lookup"
    base_spec = spec.array_base_spec
    if base_spec is None:
        return None, "has_unsupported_lookup"
    pg_array_type = _pg_array_cast_type(spec.field.base_field)
    if pg_array_type is None:
        return None, "has_unsupported_lookup"
    if getattr(spec, "array_ndim", 1) >= 2:
        ok_arr, elems = prep_pg_array_value(base_spec, value, for_lookup=True)
        if not ok_arr or elems is None:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.pg_binary_op(
                NativeExpr.col(spec.column, join_key),
                lookup_name,
                NativeExpr.lit(elems),
                pg_array_type,
                True,
            ),
            None,
        )
    ok_arr, elems = prep_pg_array_value(base_spec, value, uuid_as_str=True)
    if not ok_arr or elems is None:
        return None, "has_unsupported_lookup"
    return (
        NativeFilter.pg_array_lookup(spec.column, lookup_name, elems, pg_array_type, join_key),
        None,
    )


def _range_base_kind_from_meta(
    schema: Any,
    arg_meta: Any,
    required_joins: dict[str, Any],
) -> str | None:
    if not arg_meta.is_col or arg_meta.col_ref is None:
        return None
    jk, col = arg_meta.col_ref
    if jk is None:
        spec = schema.fields_by_column.get(col)
    elif jk in required_joins:
        spec = required_joins[jk].target_schema.fields_by_column.get(col)
    else:
        spec = None
    if spec is None or not spec.is_pg_range:
        return None
    return _pg_range_base_kind(spec.field)


def _pg_range_db_type(field: models.Field) -> str | None:
    ft = type(field)
    if ft is _IntegerRangeField:
        return "int4range"
    if ft is _BigIntegerRangeField:
        return "int8range"
    if ft is _DecimalRangeField:
        return "numrange"
    if ft is _DateRangeField:
        return "daterange"
    if ft is _DateTimeRangeField:
        return "tstzrange"
    return None


def _pg_range_base_cast_type(field: models.Field) -> str | None:
    ft = type(field)
    if ft is _IntegerRangeField:
        return "integer"
    if ft is _BigIntegerRangeField:
        return "bigint"
    if ft is _DecimalRangeField:
        return "numeric"
    if ft is _DateRangeField:
        return "date"
    if ft is _DateTimeRangeField:
        return "timestamp with time zone"
    return None


def _pg_range_base_kind(field: models.Field) -> str | None:
    ft = type(field)
    if ft in (_IntegerRangeField, _BigIntegerRangeField):
        return "int"
    if ft is _DecimalRangeField:
        return "decimal"
    if ft is _DateRangeField:
        return "date"
    if ft is _DateTimeRangeField:
        return "datetime"
    return None


def _validate_range_bound(field: models.Field, val: Any) -> tuple[bool, Any]:
    if val is None:
        return True, None
    if isinstance(val, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False, None
    ft = type(field)
    if ft in (_IntegerRangeField, _BigIntegerRangeField):
        if type(val) is int or (isinstance(val, int) and not isinstance(val, bool)):
            iv = int(val)
            if ft is _IntegerRangeField and not (-(1 << 31) <= iv <= (1 << 31) - 1):
                return False, None
            if not (_I64_MIN <= iv <= _I64_MAX):
                return False, None
            return True, iv
        return False, None
    if ft is _DecimalRangeField:
        if isinstance(val, Decimal) and val.is_finite():
            return True, val
        if type(val) is int and _I64_MIN <= val <= _I64_MAX:
            return True, Decimal(val)
        if type(val) is float and math.isfinite(val):
            return True, Decimal(str(val))
        return False, None
    if ft is _DateRangeField:
        if type(val) is datetime.date:
            return True, val
        return False, None
    if ft is _DateTimeRangeField:
        if type(val) is datetime.datetime:
            if settings.USE_TZ and timezone.is_naive(val):
                return False, None
            if not settings.USE_TZ and timezone.is_aware(val):
                return False, None
            return True, val
        return False, None
    return False, None


def prep_pg_range_value(field: models.Field, value: Any) -> tuple[bool, Any]:
    if _PgRange is None or _RangeField is None:
        return False, None
    if isinstance(value, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False, None
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            return False, None
        rng = field.get_prep_value(value)
    elif isinstance(value, _PgRange):
        rng = value
    else:
        return False, None
    if not isinstance(rng, _PgRange):
        return False, None
    if rng.isempty:
        return True, rng
    ok_lo, lo_v = _validate_range_bound(field, rng.lower)
    ok_hi, hi_v = _validate_range_bound(field, rng.upper)
    if not (ok_lo and ok_hi):
        return False, None
    if lo_v is rng.lower and hi_v is rng.upper:
        return True, rng
    return True, _PgRange(lo_v, hi_v, bounds=rng._bounds)


def prep_pg_hstore_value(value: Any) -> tuple[bool, dict[str, str | None] | None]:
    if not isinstance(value, dict):
        return False, None
    out: dict[str, str | None] = {}
    for k, v in value.items():
        if isinstance(k, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
            return False, None
        if isinstance(v, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
            return False, None
        if v is not None and not isinstance(v, (str, int, float, bool, Decimal, uuid.UUID)):
            return False, None
        out[str(k)] = None if v is None else str(v)
    return True, out


def _build_pg_search_config_expr(
    bridge: Any,
    schema: Any,
    raw_cfg: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeExpr | None, str | None]:
    if raw_cfg is None:
        return None, None
    cfg_inner = (
        raw_cfg.config
        if (_SearchConfig is not None and isinstance(raw_cfg, _SearchConfig))
        else raw_cfg
    )
    if isinstance(cfg_inner, str):
        return NativeExpr.lit(cfg_inner), None
    cfg_meta, cfg_r = bridge.build_native_scalar_expr(
        schema,
        cfg_inner,
        annotations,
        required_joins,
        allow_other_col=False,
        allow_multi_valued=False,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
    )
    if cfg_r is not None or cfg_meta is None or cfg_meta.value_kind != "str":
        return None, cfg_r or "has_annotations_or_expressions"
    return cfg_meta.native_expr, None


def build_pg_search_lookup(
    bridge: Any,
    schema: Any,
    lhs_expr: NativeExpr,
    lhs_kind: str,
    lhs_config: Any,
    lookup_name: str,
    value: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
    *,
    field: models.Field | None = None,
    guard_lhs_null: bool = True,
) -> tuple[NativeFilter | None, str | None]:
    if _SearchQuery is None:
        return None, "has_unsupported_lookup"
    if lookup_name == "search":
        if lhs_kind == "str":
            if field is None or field.get_lookup("search") is not _PgSearchLookup:
                return None, "has_unsupported_lookup"
            rhs_cfg = getattr(value, "config", None)
            cfg_expr, cfg_r = _build_pg_search_config_expr(
                bridge, schema, rhs_cfg, annotations, required_joins, outer_ctx, subquery_dbs
            )
            if cfg_r is not None:
                return None, cfg_r
            vec_expr = NativeExpr.pg_search_vector([(lhs_expr, False)], cfg_expr, None)
            eff_lhs_cfg = rhs_cfg
        elif lhs_kind == "search_vector":
            vec_expr = lhs_expr
            eff_lhs_cfg = lhs_config
        else:
            return None, "has_unsupported_lookup"
    elif lookup_name == "exact" and lhs_kind == "search_vector":
        if value is None:
            return (
                NativeFilter.expr_cmp(
                    lhs_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
                ),
                None,
            )
        vec_expr = lhs_expr
        eff_lhs_cfg = lhs_config
    else:
        return None, "has_unsupported_lookup"

    if isinstance(value, (_SearchQuery, _CombinedSearchQuery)):
        qry_meta, qry_r = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if qry_r is not None or qry_meta is None or qry_meta.value_kind != "search_query":
            return None, qry_r or "has_annotations_or_expressions"
        qry_expr = qry_meta.native_expr
    elif isinstance(value, str):
        cfg_expr, cfg_r = _build_pg_search_config_expr(
            bridge, schema, eff_lhs_cfg, annotations, required_joins, outer_ctx, subquery_dbs
        )
        if cfg_r is not None:
            return None, cfg_r
        qry_expr = NativeExpr.pg_search_query(NativeExpr.lit(str(value)), "plain", cfg_expr, False)
    elif isinstance(value, (BaseExpression, Combinable)):
        rhs_meta, rhs_r = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if rhs_r is not None or rhs_meta is None:
            return None, rhs_r or "has_annotations_or_expressions"
        if rhs_meta.value_kind == "search_query":
            qry_expr = rhs_meta.native_expr
        elif rhs_meta.value_kind == "str":
            cfg_expr, cfg_r = _build_pg_search_config_expr(
                bridge, schema, eff_lhs_cfg, annotations, required_joins, outer_ctx, subquery_dbs
            )
            if cfg_r is not None:
                return None, cfg_r
            qry_expr = NativeExpr.pg_search_query(rhs_meta.native_expr, "plain", cfg_expr, False)
        else:
            return None, "has_annotations_or_expressions"
    else:
        return None, "has_unsupported_lookup"

    return NativeFilter.pg_search_match(vec_expr, qry_expr, guard_lhs_null=guard_lhs_null), None


def build_pg_trigram_lookup(
    bridge: Any,
    schema: Any,
    spec: Any,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    expected_map = {
        "trigram_similar": _PgTrigramSimilar,
        "trigram_word_similar": _PgTrigramWordSimilar,
        "trigram_strict_word_similar": _PgTrigramStrictWordSimilar,
    }
    expected_cls = expected_map.get(lookup_name)
    if expected_cls is None or spec.field.get_lookup(lookup_name) is not expected_cls:
        return None, "has_unsupported_lookup"
    guard_rhs_null = False
    if isinstance(value, str):
        rhs_expr = NativeExpr.lit(str(value))
    elif isinstance(value, (BaseExpression, Combinable)):
        rhs_meta, rhs_r = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if rhs_r is not None or rhs_meta is None or rhs_meta.value_kind != "str":
            return None, rhs_r or "has_annotations_or_expressions"
        rhs_expr = rhs_meta.native_expr
        guard_rhs_null = bridge._rhs_needs_null_guard(rhs_meta)
    else:
        return None, "has_unsupported_lookup"
    return (
        NativeFilter.pg_binary_op(
            NativeExpr.col(spec.column, join_key), lookup_name, rhs_expr, guard_rhs_null=guard_rhs_null
        ),
        None,
    )


def build_pg_range_filter(
    bridge: Any,
    schema: Any,
    spec: Any,
    segments: list[str],
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    current_negated: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if not spec.is_pg_range or not segments:
        return None, "has_unsupported_lookup"
    field = spec.field
    range_db_type = _pg_range_db_type(field)
    base_cast_type = _pg_range_base_cast_type(field)
    base_kind = _pg_range_base_kind(field)
    if range_db_type is None or base_cast_type is None or base_kind is None:
        return None, "has_unsupported_lookup"

    col_expr = NativeExpr.col(spec.column, join_key)
    first = segments[0]

    if len(segments) == 1:
        if first == "isnull":
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            return NativeFilter.atom(spec.column, "isnull", value, join_key), None
        if first == "exact":
            if value is None:
                return NativeFilter.atom(spec.column, "exact", None, join_key), None
            if isinstance(value, (BaseExpression, Combinable)):
                rhs_meta, rhs_r = bridge.build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_other_col=True,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if (
                    rhs_r is not None
                    or rhs_meta is None
                    or rhs_meta.value_kind != "pg_range"
                    or rhs_meta.requires_lookup_fallback(first)
                ):
                    return None, rhs_r or "has_annotations_or_expressions"
                return (
                    NativeFilter.expr_cmp(
                        col_expr,
                        "exact",
                        rhs_meta.native_expr,
                        guard_lhs_null=True,
                        guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                    ),
                    None,
                )
            ok_r, prepped_r = prep_pg_range_value(field, value)
            if not ok_r:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.expr_cmp(
                    col_expr,
                    "exact",
                    NativeExpr.pg_cast_expr(NativeExpr.lit(prepped_r), range_db_type),
                    guard_lhs_null=True,
                    guard_rhs_null=False,
                ),
                None,
            )
        if first == "contains":
            if field.get_lookup("contains") not in (_RangeContains, _DateTimeRangeContains):
                return None, "has_unsupported_lookup"
            if isinstance(value, (BaseExpression, Combinable)):
                rhs_meta, rhs_r = bridge.build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_other_col=True,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if rhs_r is not None or rhs_meta is None:
                    return None, rhs_r or "has_annotations_or_expressions"
                if rhs_meta.value_kind == "pg_range":
                    return (
                        NativeFilter.pg_binary_op(
                            col_expr, "contains", rhs_meta.native_expr,
                            guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                        ),
                        None,
                    )
                if bridge._kinds_comparable(base_kind, rhs_meta.value_kind):
                    return (
                        NativeFilter.pg_binary_op(
                            col_expr, "contains", rhs_meta.native_expr, base_cast_type,
                            guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                        ),
                        None,
                    )
                return None, "has_annotations_or_expressions"
            if isinstance(value, (list, tuple, _PgRange)):
                ok_r, prepped_r = prep_pg_range_value(field, value)
                if not ok_r:
                    return None, "has_unsupported_lookup"
                return (
                    NativeFilter.pg_binary_op(
                        col_expr, "contains", NativeExpr.lit(prepped_r), range_db_type, True
                    ),
                    None,
                )
            ok_s, prepped_s = bridge._prep_kind_value(base_kind, value)
            if not ok_s:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.pg_binary_op(
                    col_expr, "contains", NativeExpr.lit(prepped_s), base_cast_type, True
                ),
                None,
            )
        range_op_classes = {
            "contained_by": _PgContainedBy,
            "overlap": _PgOverlap,
            "fully_lt": _RangeFullyLt,
            "fully_gt": _RangeFullyGt,
            "not_lt": _RangeNotLt,
            "not_gt": _RangeNotGt,
            "adjacent_to": _RangeAdjacentTo,
        }
        if first in range_op_classes:
            if field.get_lookup(first) is not range_op_classes[first]:
                return None, "has_unsupported_lookup"
            if isinstance(value, (BaseExpression, Combinable)):
                rhs_meta, rhs_r = bridge.build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_other_col=True,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if rhs_r is not None or rhs_meta is None or rhs_meta.value_kind != "pg_range":
                    return None, rhs_r or "has_annotations_or_expressions"
                return (
                    NativeFilter.pg_binary_op(
                        col_expr, first, rhs_meta.native_expr,
                        guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                    ),
                    None,
                )
            ok_r, prepped_r = prep_pg_range_value(field, value)
            if not ok_r:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.pg_binary_op(
                    col_expr, first, NativeExpr.lit(prepped_r), range_db_type, True
                ),
                None,
            )

    if first in ("isempty", "lower_inc", "upper_inc", "lower_inf", "upper_inf"):
        term = segments[1] if len(segments) == 2 else ("exact" if len(segments) == 1 else None)
        if term is None:
            return None, "has_unsupported_lookup"
        fn_expr = NativeExpr.pg_range_func(first, col_expr)
        if term == "isnull":
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.expr_cmp(
                    fn_expr,
                    "isnull_true" if value else "isnull_false",
                    None,
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                ),
                None,
            )
        if term == "exact":
            if value is None:
                return (
                    NativeFilter.expr_cmp(
                        fn_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
                    ),
                    None,
                )
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.expr_cmp(
                    fn_expr,
                    "exact",
                    NativeExpr.pg_type_cast(NativeExpr.lit(value), "boolean"),
                    guard_lhs_null=True,
                    guard_rhs_null=False,
                ),
                None,
            )
        return None, "has_unsupported_lookup"

    if first in ("startswith", "endswith"):
        return _build_pg_transform_filter(
            bridge, schema, spec, NativeExpr.pg_range_func(first, col_expr),
            base_kind, field.base_field, segments[1:], value, join_key, annotations,
            required_joins, current_negated, outer_ctx, subquery_dbs,
        )

    return None, "has_unsupported_lookup"


def build_pg_scalar_range_contained_by(
    spec: Any,
    value: Any,
    join_key: str | None,
) -> tuple[NativeFilter | None, str | None]:
    if _RangeContainedBy is None or _RangeField is None:
        return None, "has_unsupported_lookup"
    if spec.field.get_lookup("contained_by") is not _RangeContainedBy:
        return None, "has_unsupported_lookup"
    target = spec.field
    while isinstance(target, models.ForeignKey):
        target = target.target_field
    if getattr(target, "generated", False):
        target = getattr(target, "output_field", target)
    ft = type(target)
    if ft in (models.SmallIntegerField, models.PositiveSmallIntegerField):
        lhs_cast, rhs_cast, synth_rf = "integer", "int4range", _IntegerRangeField()
    elif ft in (models.IntegerField, models.PositiveIntegerField):
        lhs_cast, rhs_cast, synth_rf = None, "int4range", _IntegerRangeField()
    elif ft in (models.BigIntegerField, models.PositiveBigIntegerField):
        lhs_cast, rhs_cast, synth_rf = None, "int8range", _BigIntegerRangeField()
    elif ft is models.FloatField:
        lhs_cast, rhs_cast, synth_rf = "numeric", "numrange", _DecimalRangeField()
    elif ft is models.DecimalField:
        lhs_cast, rhs_cast, synth_rf = None, "numrange", _DecimalRangeField()
    elif ft is models.DateField:
        lhs_cast, rhs_cast, synth_rf = None, "daterange", _DateRangeField()
    elif ft is models.DateTimeField:
        lhs_cast, rhs_cast, synth_rf = None, "tstzrange", _DateTimeRangeField()
    else:
        return None, "has_unsupported_lookup"
    ok_r, prepped_r = prep_pg_range_value(synth_rf, value)
    if not ok_r:
        return None, "has_unsupported_lookup"
    lhs_expr = NativeExpr.col(spec.column, join_key)
    if lhs_cast is not None:
        lhs_expr = NativeExpr.pg_cast_expr(lhs_expr, lhs_cast)
    return (
        NativeFilter.pg_binary_op(
            lhs_expr, "contained_by", NativeExpr.lit(prepped_r), rhs_cast, True
        ),
        None,
    )


def _build_pg_transform_filter(
    bridge: Any,
    schema: Any,
    spec: Any,
    expr: NativeExpr,
    kind: str,
    field: models.Field,
    tail: list[str],
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    current_negated: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    lookup = tail[-1] if tail and tail[-1] in _TERMINAL_LOOKUPS else "exact"
    if not tail or (len(tail) == 1 and tail[0] in _TERMINAL_LOOKUPS):
        node, reason = _build_expr_terminal_filter(
            bridge, schema, expr, kind, lookup, value, annotations, required_joins,
            outer_ctx, subquery_dbs,
        )
    else:
        node, reason = build_transform_chain_filter(
            bridge, schema, spec, expr, kind, field, True, tail, value, join_key,
            annotations, required_joins, current_negated, outer_ctx,
            guard_lhs_null=False, subquery_dbs=subquery_dbs,
        )
    if (
        node is None
        or not current_negated
        or lookup == "isnull"
        or value is None
        or not (spec.nullable or join_key is not None)
    ):
        return node, reason
    if lookup == "in" and bridge._DJANGO_61 and any(item is None for item in value):
        return NativeFilter.combine_or(
            node, NativeFilter.atom(spec.column, "isnull", True, join_key)
        ), None
    return NativeFilter.combine_and(
        node, NativeFilter.atom(spec.column, "isnull", False, join_key)
    ), None


def _build_expr_terminal_filter(
    bridge: Any,
    schema: Any,
    lhs_expr: NativeExpr,
    cur_kind: str,
    terminal_lookup: str,
    value: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if terminal_lookup == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_cmp(
                lhs_expr,
                "isnull_true" if value else "isnull_false",
                None,
                guard_lhs_null=False,
                guard_rhs_null=False,
            ),
            None,
        )
    if terminal_lookup == "exact" and value is None:
        return (
            NativeFilter.expr_cmp(
                lhs_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
            ),
            None,
        )
    if isinstance(value, (BaseExpression, Combinable)):
        if terminal_lookup not in bridge.EXPR_CMP_LOOKUPS or isinstance(value, QuerySet):
            return None, "has_annotations_or_expressions"
        rhs_meta, rhs_r = bridge.build_native_scalar_expr(
            schema,
            value,
            annotations,
            required_joins,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if (
            rhs_r is not None
            or rhs_meta is None
            or rhs_meta.requires_lookup_fallback(terminal_lookup)
            or rhs_meta.value_kind == "null"
            or not bridge._kinds_comparable(cur_kind, rhs_meta.value_kind)
        ):
            return None, rhs_r or "has_annotations_or_expressions"
        return (
            NativeFilter.expr_cmp(
                lhs_expr,
                terminal_lookup,
                rhs_meta.native_expr,
                guard_lhs_null=False,
                guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
            ),
            None,
        )
    if terminal_lookup in bridge.EXPR_CMP_LOOKUPS:
        if value is None:
            return None, "has_unsupported_lookup"
        ok, prepped = bridge._prep_kind_value(cur_kind, value)
        if not ok:
            return None, "has_unsupported_lookup"
        rhs_lit = NativeExpr.lit(prepped)
        if cur_kind == "decimal":
            rhs_lit = NativeExpr.cast_numeric(rhs_lit)
        return (
            NativeFilter.expr_cmp(
                lhs_expr,
                terminal_lookup,
                rhs_lit,
                guard_lhs_null=False,
                guard_rhs_null=False,
            ),
            None,
        )
    if terminal_lookup == "in":
        if cur_kind == "decimal" or not bridge.is_supported_in_iterable(value):
            return None, "has_unsupported_lookup"
        items: list[Any] = []
        for el in value:
            if el is None:
                items.append(None)
                continue
            ok, prepped = bridge._prep_kind_value(cur_kind, el)
            if not ok:
                return None, "has_unsupported_lookup"
            items.append(prepped)
        return NativeFilter.expr_in_list(lhs_expr, items, guard_lhs_null=False), None
    if terminal_lookup == "range":
        if cur_kind == "decimal" or not isinstance(value, (list, tuple)) or len(value) != 2:
            return None, "has_unsupported_lookup"
        lo_raw, hi_raw = value
        if lo_raw is None or hi_raw is None:
            return None, "has_unsupported_lookup"
        ok_lo, lo = bridge._prep_kind_value(cur_kind, lo_raw)
        ok_hi, hi = bridge._prep_kind_value(cur_kind, hi_raw)
        if not (ok_lo and ok_hi):
            return None, "has_unsupported_lookup"
        return NativeFilter.expr_range(lhs_expr, lo, hi, guard_lhs_null=False), None
    if terminal_lookup in bridge.TEXT_LOOKUPS:
        if cur_kind != "str":
            return None, "has_unsupported_lookup"
        if type(value) is str:
            val_str = value
        elif isinstance(value, str):
            val_str = str(value)
        elif isinstance(value, uuid.UUID) or type(value) is int:
            if terminal_lookup == "iexact":
                return bridge._build_typed_iexact(
                    lhs_expr, value, guard_lhs_null=False
                ), None
            val_str = str(value)
        else:
            return None, "has_unsupported_lookup"
        return (
            NativeFilter.expr_text_lookup(
                lhs_expr, terminal_lookup, val_str, guard_lhs_null=False
            ),
            None,
        )
    return None, "has_unsupported_lookup"


def build_pg_hstore_filter(
    bridge: Any,
    schema: Any,
    spec: Any,
    segments: list[str],
    value: Any,
    join_key: str | None,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    current_negated: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None,
) -> tuple[NativeFilter | None, str | None]:
    if not spec.is_pg_hstore or not segments:
        return None, "has_unsupported_lookup"
    field = spec.field
    col_expr = NativeExpr.col(spec.column, join_key)
    first = segments[0]

    if len(segments) == 1:
        if first == "isnull":
            if type(value) is not bool:
                return None, "has_unsupported_lookup"
            return NativeFilter.atom(spec.column, "isnull", value, join_key), None
        if first == "exact":
            if value is None:
                return NativeFilter.atom(spec.column, "exact", None, join_key), None
            if isinstance(value, (BaseExpression, Combinable)):
                rhs_meta, rhs_r = bridge.build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_other_col=True,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if (
                    rhs_r is not None
                    or rhs_meta is None
                    or rhs_meta.value_kind != "pg_hstore"
                    or rhs_meta.requires_lookup_fallback(first)
                ):
                    return None, rhs_r or "has_annotations_or_expressions"
                return (
                    NativeFilter.expr_cmp(
                        col_expr,
                        "exact",
                        rhs_meta.native_expr,
                        guard_lhs_null=True,
                        guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                    ),
                    None,
                )
            ok_h, prepped_h = prep_pg_hstore_value(value)
            if not ok_h:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.expr_cmp(
                    col_expr,
                    "exact",
                    NativeExpr.pg_cast_expr(NativeExpr.lit(prepped_h), "hstore"),
                    guard_lhs_null=True,
                    guard_rhs_null=False,
                ),
                None,
            )
        if first in ("contains", "contained_by"):
            expected_cls = _PgDataContains if first == "contains" else _PgContainedBy
            if field.get_lookup(first) is not expected_cls:
                return None, "has_unsupported_lookup"
            if isinstance(value, (BaseExpression, Combinable)):
                rhs_meta, rhs_r = bridge.build_native_scalar_expr(
                    schema,
                    value,
                    annotations,
                    required_joins,
                    allow_other_col=True,
                    allow_multi_valued=False,
                    outer_ctx=outer_ctx,
                    subquery_dbs=subquery_dbs,
                )
                if rhs_r is not None or rhs_meta is None or rhs_meta.value_kind != "pg_hstore":
                    return None, rhs_r or "has_annotations_or_expressions"
                return (
                    NativeFilter.pg_binary_op(
                        col_expr, first, rhs_meta.native_expr,
                        guard_rhs_null=bridge._rhs_needs_null_guard(rhs_meta),
                    ),
                    None,
                )
            ok_h, prepped_h = prep_pg_hstore_value(value)
            if not ok_h:
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.pg_binary_op(
                    col_expr, first, NativeExpr.lit(prepped_h), "hstore", True
                ),
                None,
            )
        if first == "has_key":
            if field.get_lookup("has_key") is not _PgHasKey or not isinstance(value, str):
                return None, "has_unsupported_lookup"
            return (
                NativeFilter.pg_binary_op(
                    col_expr, "has_key", NativeExpr.lit(str(value)), None, True
                ),
                None,
            )
        if first in ("has_keys", "has_any_keys"):
            expected_cls = _PgHasKeys if first == "has_keys" else _PgHasAnyKeys
            if field.get_lookup(first) is not expected_cls:
                return None, "has_unsupported_lookup"
            if not isinstance(value, (list, tuple, set, frozenset, KeysView, ValuesView)):
                return None, "has_unsupported_lookup"
            keys_list: list[str] = []
            for item in value:
                if isinstance(item, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
                    return None, "has_annotations_or_expressions"
                keys_list.append(str(item))
            return (
                NativeFilter.pg_binary_op(
                    col_expr, first, NativeExpr.lit(keys_list), "text[]", True
                ),
                None,
            )

    if first in ("keys", "values"):
        expected_tf = _HStoreKeysTransform if first == "keys" else _HStoreValuesTransform
        if field.get_transform(first) is not expected_tf:
            return None, "has_unsupported_lookup"
        arr_expr = NativeExpr.pg_hstore_func(first, col_expr)
        tail = segments[1:]
        if not tail:
            tail = ["exact"]
        if len(tail) == 1:
            term = tail[0]
            if term == "isnull":
                if type(value) is not bool:
                    return None, "has_unsupported_lookup"
                return (
                    NativeFilter.expr_cmp(
                        arr_expr,
                        "isnull_true" if value else "isnull_false",
                        None,
                        guard_lhs_null=False,
                        guard_rhs_null=False,
                    ),
                    None,
                )
            if term == "exact":
                if value is None:
                    return (
                        NativeFilter.expr_cmp(
                            arr_expr, "isnull_true", None, guard_lhs_null=False, guard_rhs_null=False
                        ),
                        None,
                    )
                if not isinstance(value, (list, tuple)):
                    return None, "has_unsupported_lookup"
                str_elems = [None if el is None else str(el) for el in value]
                return (
                    NativeFilter.expr_cmp(
                        arr_expr,
                        "exact",
                        NativeExpr.pg_cast_expr(NativeExpr.lit(str_elems), "text[]"),
                        guard_lhs_null=True,
                        guard_rhs_null=False,
                    ),
                    None,
                )
            if term in ("contains", "contained_by", "overlap"):
                if not isinstance(value, (list, tuple)):
                    return None, "has_unsupported_lookup"
                str_elems = [None if el is None else str(el) for el in value]
                return (
                    NativeFilter.pg_array_expr_lookup(
                        arr_expr, term, str_elems, "text[]", guard_lhs_null=True
                    ),
                    None,
                )
        if _ArrayField is not None:
            return _build_pg_transform_filter(
                bridge, schema, spec, arr_expr, "pg_array", _ArrayField(models.TextField()),
                tail, value, join_key, annotations, required_joins, current_negated,
                outer_ctx, subquery_dbs,
            )
        return None, "has_unsupported_lookup"

    # Key access transform: data__foo="bar", data__foo__icontains="ba", data__foo__isnull=True
    tf = field.get_transform(first)
    if _HStoreKeyTransformFactory is None or not isinstance(tf, _HStoreKeyTransformFactory):
        return None, "has_unsupported_lookup"
    key_expr = NativeExpr.pg_hstore_key(col_expr, first)
    return _build_pg_transform_filter(
        bridge, schema, spec, key_expr, "str", _HStoreKeyTransform.output_field,
        segments[1:], value, join_key, annotations, required_joins, current_negated, outer_ctx,
        subquery_dbs,
    )


def build_composite_pk_filter(
    bridge: Any,
    schema: Any,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    under_negation: bool,
) -> tuple[NativeFilter | None, str | None]:
    if not schema.is_composite_pk or not schema.pk_specs:
        return None, "has_unsupported_lookup"
    from stochelo.schema import resolve_mti_join_key

    pk_specs = schema.pk_specs
    cols = [(resolve_mti_join_key(join_key, s.parent_join_key), s.column) for s in pk_specs]

    if lookup_name == "isnull":
        if isinstance(value, (tuple, list)) and len(value) == 1:
            value = value[0]
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        atoms = [NativeFilter.atom(col, "isnull", value, jk) for jk, col in cols]
        combined = atoms[0]
        for atom in atoms[1:]:
            combined = (
                NativeFilter.combine_or(combined, atom)
                if value
                else NativeFilter.combine_and(combined, atom)
            )
        return combined, None

    if lookup_name in ("exact", "gt", "gte", "lt", "lte"):
        if not isinstance(value, (tuple, list)) or len(value) != len(pk_specs):
            return None, "has_unsupported_lookup"
        prepped_vals: list[Any] = []
        for sp, raw_v in zip(pk_specs, value):
            if raw_v is None:
                prepped_vals.append(None)
                continue
            ok_v, pv = bridge._prep_scalar_value(sp, raw_v, lookup_name, tuple_component=True)
            if not ok_v:
                return None, "has_unsupported_lookup"
            prepped_vals.append(pv)
        return NativeFilter.tuple_cmp(cols, lookup_name, prepped_vals, guard_null=True), None

    if lookup_name == "in":
        if isinstance(value, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if not isinstance(value, (tuple, list)):
            return None, "has_unsupported_lookup"
        prepped_rows: list[list[Any]] = []
        arity = len(pk_specs)
        for row in value:
            if not isinstance(row, (tuple, list)) or len(row) != arity:
                return None, "has_unsupported_lookup"
            p_row: list[Any] = []
            for sp, raw_v in zip(pk_specs, row):
                if raw_v is None:
                    p_row.append(None)
                    continue
                ok_v, pv = bridge._prep_scalar_value(sp, raw_v, "in", tuple_component=True)
                if not ok_v:
                    return None, "has_unsupported_lookup"
                p_row.append(pv)
            prepped_rows.append(p_row)
        return NativeFilter.tuple_in(cols, prepped_rows, guard_null=True), None

    return None, "has_unsupported_lookup"


def build_foreign_object_filter(
    bridge: Any,
    fo_spec: Any,
    lookup_name: str,
    value: Any,
    join_key: str | None,
    under_negation: bool,
) -> tuple[NativeFilter | None, str | None]:
    from stochelo.schema import resolve_mti_join_key

    from_specs = fo_spec.from_specs
    arity = len(from_specs)
    cols = [(resolve_mti_join_key(join_key, s.parent_join_key), s.column) for s in from_specs]

    if lookup_name == "isnull":
        if type(value) is not bool:
            return None, "has_unsupported_lookup"
        atoms = [NativeFilter.atom(col, "isnull", value, jk) for jk, col in cols]
        combined = atoms[0]
        for atom in atoms[1:]:
            combined = (
                NativeFilter.combine_or(combined, atom)
                if value
                else NativeFilter.combine_and(combined, atom)
            )
        return combined, None

    if lookup_name in ("exact", "gt", "gte", "lt", "lte"):
        if isinstance(value, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if value is None and lookup_name == "exact":
            atoms = [NativeFilter.atom(col, "isnull", True, jk) for jk, col in cols]
            combined = atoms[0]
            for atom in atoms[1:]:
                combined = NativeFilter.combine_or(combined, atom)
            return combined, None
        if isinstance(value, fo_spec.target_model):
            raw_vals = tuple(getattr(value, att) for att in fo_spec.to_attnames)
        elif isinstance(value, (tuple, list)) and len(value) == arity:
            raw_vals = tuple(value)
        elif arity == 1:
            raw_vals = (value,)
        else:
            return None, "has_joins_or_relations"
        if arity == 1:
            if raw_vals[0] is None:
                if lookup_name == "exact":
                    return NativeFilter.atom(cols[0][1], "isnull", True, cols[0][0]), None
                return None, "has_joins_or_relations"
            ok_v, pv = bridge._prep_scalar_value(from_specs[0], raw_vals[0], lookup_name)
            if not ok_v:
                return None, "has_joins_or_relations"
            return NativeFilter.atom(cols[0][1], lookup_name, pv, cols[0][0]), None
        prepped_vals: list[Any] = []
        for sp, raw_v in zip(from_specs, raw_vals):
            if raw_v is None:
                prepped_vals.append(None)
                continue
            ok_v, pv = bridge._prep_scalar_value(sp, raw_v, lookup_name)
            if not ok_v:
                return None, "has_joins_or_relations"
            prepped_vals.append(pv)
        return NativeFilter.tuple_cmp(cols, lookup_name, prepped_vals, guard_null=True), None

    if lookup_name == "in":
        if isinstance(value, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if not bridge.is_supported_in_iterable(value):
            return None, "has_joins_or_relations"
        if arity == 1:
            prepped_single: list[Any] = []
            for item in value:
                if item is None:
                    prepped_single.append(None)
                    continue
                raw_v = getattr(item, fo_spec.to_attnames[0]) if isinstance(item, fo_spec.target_model) else item
                if raw_v is None:
                    prepped_single.append(None)
                    continue
                ok_v, pv = bridge._prep_scalar_value(from_specs[0], raw_v, "in")
                if not ok_v:
                    return None, "has_joins_or_relations"
                prepped_single.append(pv)
            return NativeFilter.atom(cols[0][1], "in", prepped_single, cols[0][0]), None
        prepped_rows: list[list[Any]] = []
        for item in value:
            if isinstance(item, fo_spec.target_model):
                row_raw = tuple(getattr(item, att) for att in fo_spec.to_attnames)
            elif isinstance(item, (tuple, list)) and len(item) == arity:
                row_raw = tuple(item)
            else:
                return None, "has_joins_or_relations"
            p_row: list[Any] = []
            for sp, raw_v in zip(from_specs, row_raw):
                if raw_v is None:
                    p_row.append(None)
                    continue
                ok_v, pv = bridge._prep_scalar_value(sp, raw_v, "in")
                if not ok_v:
                    return None, "has_joins_or_relations"
                p_row.append(pv)
            prepped_rows.append(p_row)
        return NativeFilter.tuple_in(cols, prepped_rows, guard_null=True), None

    return None, "has_joins_or_relations"


def build_tuple_lookup_filter(
    bridge: Any,
    schema: Any,
    lookup_obj: Any,
    required_joins: dict[str, Any],
    under_negation: bool,
    *,
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[NativeFilter | None, str | None]:
    from stochelo.schema import resolve_mti_join_key

    lkp_type = type(lookup_obj)
    lhs = getattr(lookup_obj, "lhs", None)
    rhs = getattr(lookup_obj, "rhs", None)
    if _DjangoTuple is None or type(lhs) is not _DjangoTuple:
        return None, "has_annotations_or_expressions"
    lhs_exprs = lhs.get_source_expressions()
    if not lhs_exprs:
        return None, "has_annotations_or_expressions"
    cols: list[tuple[str | None, str]] = []
    specs: list[Any] = []
    local_joins: dict[str, Any] = {}
    for item in lhs_exprs:
        if type(item) is not F or not isinstance(item.name, str) or not item.name:
            return None, "has_annotations_or_expressions"
        if "__" in item.name:
            parts = item.name.split("__")
            edges, t_schema, jk, _, reason = bridge.resolve_join_path(
                schema,
                parts[:-1],
                allow_multi_valued=False,
                for_select_related=False,
                filtered_relations=filtered_relations or {},
            )
            if reason is not None or not edges or t_schema is None or jk is None:
                return None, "has_annotations_or_expressions"
            sp = t_schema.fields_by_lookup_name.get(parts[-1])
            if sp is None:
                return None, "has_annotations_or_expressions"
            bridge._record_edges(local_joins, edges)
            cols.append((resolve_mti_join_key(jk, sp.parent_join_key), sp.column))
            specs.append(sp)
        else:
            sp = schema.fields_by_lookup_name.get(item.name)
            if sp is None:
                return None, "has_annotations_or_expressions"
            cols.append((sp.parent_join_key, sp.column))
            specs.append(sp)

    arity = len(specs)
    if lkp_type is _TupleIsNull:
        if type(rhs) is not bool:
            return None, "has_annotations_or_expressions"
        bridge._record_edges(required_joins, list(local_joins.values()))
        atoms = [NativeFilter.atom(col, "isnull", rhs, jk) for jk, col in cols]
        combined = atoms[0]
        for atom in atoms[1:]:
            combined = (
                NativeFilter.combine_or(combined, atom)
                if rhs
                else NativeFilter.combine_and(combined, atom)
            )
        return combined, None

    if lkp_type in _TUPLE_CMP_LOOKUP_MAP:
        op_name = _TUPLE_CMP_LOOKUP_MAP[lkp_type]
        if isinstance(rhs, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if not isinstance(rhs, (tuple, list)) or len(rhs) != arity:
            return None, "has_annotations_or_expressions"
        prepped_vals: list[Any] = []
        for sp, raw_v in zip(specs, rhs):
            if raw_v is None:
                prepped_vals.append(None)
                continue
            ok_v, pv = bridge._prep_scalar_value(sp, raw_v, op_name)
            if not ok_v:
                return None, "has_annotations_or_expressions"
            prepped_vals.append(pv)
        bridge._record_edges(required_joins, list(local_joins.values()))
        return NativeFilter.tuple_cmp(cols, op_name, prepped_vals, guard_null=True), None

    if lkp_type is _TupleIn:
        if isinstance(rhs, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if not bridge.is_supported_in_iterable(rhs):
            return None, "has_annotations_or_expressions"
        prepped_rows: list[list[Any]] = []
        for row in rhs:
            if not isinstance(row, (tuple, list)) or len(row) != arity:
                return None, "has_annotations_or_expressions"
            p_row: list[Any] = []
            for sp, raw_v in zip(specs, row):
                if raw_v is None:
                    p_row.append(None)
                    continue
                ok_v, pv = bridge._prep_scalar_value(sp, raw_v, "in")
                if not ok_v:
                    return None, "has_annotations_or_expressions"
                p_row.append(pv)
            prepped_rows.append(p_row)
        bridge._record_edges(required_joins, list(local_joins.values()))
        return NativeFilter.tuple_in(cols, prepped_rows, guard_null=True), None

    return None, "has_annotations_or_expressions"


def build_standard_lookup_filter(
    bridge: Any,
    schema: Any,
    lookup_obj: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    under_negation: bool,
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
    *,
    allow_multi_valued: bool = True,
) -> tuple[NativeFilter | None, str | None]:
    lkp_type = type(lookup_obj)
    if (
        lkp_type not in _STD_EXPR_CMP_LOOKUP_MAP
        and lkp_type not in _STD_EXPR_TEXT_LOOKUP_MAP
        and lkp_type is not _django_lookups.IsNull
        and lkp_type is not _django_lookups.In
    ):
        return None, "has_annotations_or_expressions"
    lhs = getattr(lookup_obj, "lhs", None)
    rhs = getattr(lookup_obj, "rhs", None)
    if lhs is None or isinstance(lhs, (QuerySet, Value)):
        return None, "has_annotations_or_expressions"
    local_joins: dict[str, Any] = {}
    lhs_meta, lhs_reason = bridge.build_native_scalar_expr(
        schema,
        lhs,
        annotations,
        local_joins,
        allow_other_col=False,
        allow_multi_valued=allow_multi_valued,
        outer_ctx=outer_ctx,
        subquery_dbs=subquery_dbs,
        allow_aggregates=False,
        filter_annotations=annotations,
    )
    if (
        lhs_reason is not None
        or lhs_meta is None
        or lhs_meta.contains_window
        or lhs_meta.contains_agg
        or lhs_meta.value_kind == "null"
    ):
        return None, lhs_reason or "has_annotations_or_expressions"

    if lkp_type is _django_lookups.IsNull:
        if type(rhs) is not bool:
            return None, "has_annotations_or_expressions"
        bridge._record_edges(required_joins, list(local_joins.values()))
        op = "isnull_true" if rhs else "isnull_false"
        return NativeFilter.expr_cmp(lhs_meta.native_expr, op, None, False, False), None

    if lkp_type is _django_lookups.In:
        if isinstance(rhs, (QuerySet, Subquery, BaseExpression, Combinable)):
            return None, "has_annotations_or_expressions"
        if not bridge.is_supported_in_iterable(rhs):
            return None, "has_annotations_or_expressions"
        prepped_items: list[Any] = []
        for item in rhs:
            if item is None:
                prepped_items.append(None)
                continue
            ok, pv = bridge._prep_kind_value(lhs_meta.value_kind, item)
            if not ok:
                return None, "has_annotations_or_expressions"
            prepped_items.append(pv)
        bridge._record_edges(required_joins, list(local_joins.values()))
        return NativeFilter.expr_in_list(lhs_meta.native_expr, prepped_items, guard_lhs_null=False), None

    if lkp_type in _STD_EXPR_TEXT_LOOKUP_MAP:
        txt_op = _STD_EXPR_TEXT_LOOKUP_MAP[lkp_type]
        if lhs_meta.value_kind not in ("str", "raw"):
            return None, "has_annotations_or_expressions"
        if isinstance(rhs, (BaseExpression, Combinable)):
            if isinstance(rhs, QuerySet):
                return None, "has_annotations_or_expressions"
            rhs_meta, rhs_reason = bridge.build_native_scalar_expr(
                schema,
                rhs,
                annotations,
                local_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=False,
                filter_annotations=annotations,
            )
            if (
                rhs_reason is not None
                or rhs_meta is None
                or rhs_meta.contains_window
                or rhs_meta.contains_agg
                or rhs_meta.value_kind not in ("str", "raw")
            ):
                return None, rhs_reason or "has_annotations_or_expressions"
            bridge._record_edges(required_joins, list(local_joins.values()))
            return (
                NativeFilter.expr_text_lookup_expr(
                    lhs_meta.native_expr,
                    txt_op,
                    rhs_meta.native_expr,
                    guard_lhs_null=False,
                    guard_rhs_null=False,
                ),
                None,
            )
        if not isinstance(rhs, str):
            return None, "has_annotations_or_expressions"
        bridge._record_edges(required_joins, list(local_joins.values()))
        return (
            NativeFilter.expr_text_lookup(
                lhs_meta.native_expr,
                txt_op,
                str(rhs),
                guard_lhs_null=False,
            ),
            None,
        )

    cmp_op = _STD_EXPR_CMP_LOOKUP_MAP[lkp_type]
    if cmp_op == "exact" and rhs is None:
        bridge._record_edges(required_joins, list(local_joins.values()))
        return NativeFilter.expr_cmp(lhs_meta.native_expr, "isnull_true", None, False, False), None
    if isinstance(rhs, (BaseExpression, Combinable)):
        if isinstance(rhs, QuerySet):
            return None, "has_annotations_or_expressions"
        rhs_meta, rhs_reason = bridge.build_native_scalar_expr(
            schema,
            rhs,
            annotations,
            local_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=False,
            filter_annotations=annotations,
        )
        if (
            rhs_reason is not None
            or rhs_meta is None
            or rhs_meta.contains_window
            or rhs_meta.contains_agg
            or rhs_meta.value_kind == "null"
            or not bridge._kinds_comparable(lhs_meta.value_kind, rhs_meta.value_kind)
        ):
            return None, rhs_reason or "has_annotations_or_expressions"
        bridge._record_edges(required_joins, list(local_joins.values()))
        return (
            NativeFilter.expr_cmp(
                lhs_meta.native_expr,
                cmp_op,
                rhs_meta.native_expr,
                guard_lhs_null=False,
                guard_rhs_null=False,
            ),
            None,
        )
    if rhs is None:
        return None, "has_annotations_or_expressions"
    ok_r, prepped_r = bridge._prep_kind_value(lhs_meta.value_kind, rhs)
    if not ok_r:
        return None, "has_annotations_or_expressions"
    rhs_lit = NativeExpr.lit(prepped_r)
    if lhs_meta.value_kind == "decimal":
        rhs_lit = NativeExpr.cast_numeric(rhs_lit)
    bridge._record_edges(required_joins, list(local_joins.values()))
    return (
        NativeFilter.expr_cmp(
            lhs_meta.native_expr,
            cmp_op,
            rhs_lit,
            guard_lhs_null=False,
            guard_rhs_null=False,
        ),
        None,
    )


def _mti_level_supports_native_create(
    level_schema: Any,
    schema_mod: Any,
    *,
    is_root: bool,
) -> bool:
    model = level_schema.model
    meta = model._meta
    if meta.order_with_respect_to is not None:
        return False
    if level_schema.has_custom_descriptor or level_schema.file_fields:
        return False
    if level_schema.const_db_default_fields or level_schema.now_db_default_fields:
        return False
    if not schema_mod.has_standard_save_internals(model):
        return False
    if model._save_parents is not models.Model._save_parents:
        return False
    if not schema_mod.is_standard_insert_base_manager(model):
        return False
    if is_root and not level_schema.pk_is_auto:
        return False
    if meta.db_returning_fields and any(f != meta.pk for f in meta.db_returning_fields):
        return False
    return all(
        schema_mod._field_supports_native_insert(s.field)
        for s in level_schema.local_concrete_fields
    )


def native_mti_create(
    qs: QuerySet,
    schema: Any,
    kwargs: dict[str, Any],
    patch_mod: Any,
) -> tuple[bool, Any]:
    """Execute linear Multi-Table Inheritance `QuerySet.create(**kwargs)` natively
    across SQLite and PostgreSQL when all ancestor tables support native inserts
    and no explicit ancestor PK / parent pointer override is supplied."""
    if not schema.is_mti or not schema.parent_joins:
        return False, None

    import stochelo.bridge as bridge_mod
    import stochelo.schema as schema_mod

    cls = schema.model
    concrete_cls = schema._concrete_model
    if not schema.standard_save_methods or not schema_mod.has_standard_save_internals(cls):
        return False, None
    if cls._save_parents is not models.Model._save_parents:
        return False, None
    if not schema_mod.is_standard_insert_base_manager(concrete_cls):
        return False, None
    if cls.save is not models.Model.save:
        return False, None
    if pre_save.receivers and schema_mod._signal_has_listeners(
        pre_save, cls, schema._model_weakref
    ):
        return False, None

    # Build ancestor chain from leaf concrete model up to root concrete model.
    # `schema.parent_joins` is ordered child -> parent -> ... -> root.
    concrete_schema = (
        schema if concrete_cls is cls else schema_mod.get_native_schema(concrete_cls)
    )
    if concrete_schema is None:
        return False, None

    chain_leaf_to_root: list[tuple[Any, models.OneToOneField | None]] = []
    cur_model = concrete_cls
    cur_schema = concrete_schema
    for edge in schema.parent_joins:
        parents_dict = cur_model._meta.parents
        if len(parents_dict) != 1:
            return False, None
        parent_model, ptr_field = next(iter(parents_dict.items()))
        if not isinstance(ptr_field, models.OneToOneField):
            return False, None
        chain_leaf_to_root.append((cur_schema, ptr_field))
        cur_model = parent_model
        cur_schema = edge.target_schema
    chain_leaf_to_root.append((cur_schema, None))

    # Order root -> ... -> leaf concrete model.
    chain_root_to_leaf = list(reversed(chain_leaf_to_root))
    root_schema = chain_root_to_leaf[0][0]
    for idx, (lvl_schema, _) in enumerate(chain_root_to_leaf):
        if not _mti_level_supports_native_create(lvl_schema, schema_mod, is_root=(idx == 0)):
            return False, None
    for lvl_schema, ptr_field in chain_root_to_leaf[1:]:
        if ptr_field is None or lvl_schema.pk_spec.attname != ptr_field.attname:
            return False, None

    # Reject explicit PK / parent-link keys or expression kwargs before instantiating `cls`.
    forbidden_keys: set[str] = {
        "pk",
        root_schema.pk_spec.name,
        root_schema.pk_spec.attname,
    }
    for _, ptr_field in chain_root_to_leaf[1:]:
        if ptr_field is not None:
            forbidden_keys.add(ptr_field.name)
            forbidden_keys.add(ptr_field.attname)
    for k, v in kwargs.items():
        if k in forbidden_keys:
            return False, None
        if isinstance(v, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
            return False, None

    qs._for_write = True
    db_alias = patch_mod._resolve_qs_db(qs, for_write=True)
    conn = connections[db_alias]
    if not patch_mod.is_supported_native_vendor(conn):
        return False, None

    # Instantiate using Django's own constructor for exact default/descriptor/init semantics.
    obj = cls(**kwargs)

    # Confirm root PK and all parent pointers remain None before any DB write.
    if getattr(obj, root_schema.pk_spec.attname, None) is not None:
        return False, None
    for _, ptr_field in chain_root_to_leaf[1:]:
        if ptr_field is not None and getattr(obj, ptr_field.attname, None) is not None:
            return False, None

    # Pre-validate and prepare all non-pointer local field values before opening a transaction.
    level_plans: list[tuple[Any, models.OneToOneField | None, str, list[Any], int | None]] = []
    for idx, (lvl_schema, ptr_field) in enumerate(chain_root_to_leaf):
        is_root = idx == 0
        local_fields = lvl_schema.local_concrete_fields
        insert_specs = (
            tuple(s for s in local_fields if s.column != lvl_schema.pk_spec.column)
            if is_root
            else local_fields
        )
        cols = [s.column for s in insert_specs]
        sql_str = compile_insert(
            lvl_schema.table,
            cols,
            1,
            lvl_schema.pk_spec.column if is_root else None,
        )
        params_list: list[Any] = []
        ptr_param_idx: int | None = None
        for p_idx, fspec in enumerate(insert_specs):
            if ptr_field is not None and fspec.attname == ptr_field.attname:
                ptr_param_idx = p_idx
                params_list.append(None)
                continue
            if fspec.auto_now or fspec.auto_now_add:
                val = schema_mod.compute_auto_now_value(fspec)
                setattr(obj, fspec.attname, val)
            else:
                val = getattr(obj, fspec.attname)
            ok_p, db_p, _ = bridge_mod._prep_write_scalar(fspec, val)
            if not ok_p:
                return False, None
            params_list.append(db_p)
        level_plans.append((lvl_schema, ptr_field, sql_str, params_list, ptr_param_idx))

    with transaction.atomic(using=db_alias, savepoint=False):
        parent_pk_val: Any = None
        for idx, (lvl_schema, ptr_field, sql_str, params_list, ptr_param_idx) in enumerate(
            level_plans
        ):
            is_root = idx == 0
            if not is_root and ptr_field is not None:
                setattr(obj, ptr_field.attname, parent_pk_val)
                if ptr_field.is_cached(obj):
                    ptr_field.delete_cached_value(obj)
                if ptr_param_idx is not None:
                    params_list[ptr_param_idx] = parent_pk_val
            with conn.cursor() as cursor:
                cursor.execute(sql_str, bridge_mod.resolve_db_params(params_list, conn))
                if is_root:
                    row = cursor.fetchone()
                    if row is None:
                        raise RuntimeError(
                            "INSERT RETURNING did not return generated primary key"
                        )
                    parent_pk_val = row[0]
                    setattr(obj, lvl_schema.pk_spec.attname, parent_pk_val)
                else:
                    parent_pk_val = getattr(obj, lvl_schema.pk_spec.attname)

    obj._state.db = db_alias
    obj._state.adding = False
    record_native_execution()
    if (
        post_save.receivers
        and not concrete_cls._meta.auto_created
        and post_save.has_listeners(cls)
    ):
        post_save.send(
            sender=cls,
            instance=obj,
            created=True,
            update_fields=None,
            raw=False,
            using=db_alias,
        )
    return True, obj


def _resolve_iterator_for_update(
    for_update: tuple[bool, bool, tuple[str, ...], bool] | None,
    conn: Any,
    iterable_cls: Any,
    plan: NativeQueryPlan,
    select_related_keys: tuple[str, ...],
) -> tuple[bool, tuple[bool, bool, bool, list[str | None]] | None, str | None]:
    if for_update is None or not conn.features.has_select_for_update:
        return True, None, None
    if plan.has_group_by() or plan.is_distinct():
        return False, None, "has_annotations_or_expressions"
    nowait, skip_locked, of, no_key = for_update
    of_join_keys: list[str | None] = []
    if of:
        if iterable_cls is not ModelIterable:
            return False, None, "has_annotations_or_expressions"
        sr_set = set(select_related_keys)
        for name in of:
            if name == "self":
                of_join_keys.append(None)
            elif name in sr_set:
                of_join_keys.append(name)
            else:
                return False, None, "has_joins_or_relations"
    return True, (nowait, skip_locked, no_key, of_join_keys), None


def _resolve_iterator_deferred_projection(
    schema: Any,
    deferred: tuple[frozenset[str], bool],
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, Any],
    *,
    select_related_restricted: bool = True,
    filtered_relations: dict[str, Any] | None = None,
) -> tuple[bool, tuple[Any, ...] | None, dict[str, tuple[Any, ...]] | None]:
    from stochelo.related_defer import resolve_deferred_projection

    return resolve_deferred_projection(
        schema,
        deferred,
        select_related_keys,
        joins_by_key,
        select_related_restricted=select_related_restricted,
        filtered_relations=filtered_relations,
    )


def native_queryset_iterator(
    qs: QuerySet,
    chunk_size: int | None,
    orig_iterator: Any,
    patch_mod: Any,
) -> Iterator[Any]:
    if getattr(qs, "_native_combinator_plan", None) is not None:
        record_fallback_execution("has_annotations_or_expressions")
        return orig_iterator(qs, chunk_size=chunk_size)

    ok, reason, conn = patch_mod._can_execute_plan(qs)
    select_related_keys: tuple[str, ...] = getattr(qs, "_native_select_related", ())
    joins_by_key: dict[str, Any] = getattr(qs, "_native_joins", {})
    annotations: dict[str, Any] = getattr(qs, "_native_annotations", {})
    selected_annotations = {k: v for k, v in annotations.items() if v.selected}
    has_expr_order: bool = getattr(qs, "_native_has_expr_order", False)
    deferred: tuple[frozenset[str], bool] = getattr(qs, "_native_deferred", (frozenset(), True))
    for_update = getattr(qs, "_native_for_update", None)

    base_specs: tuple[Any, ...] | None = None
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None = None
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None = None

    if ok:
        plan_check: NativeQueryPlan = qs._native_plan
        if select_related_keys:
            plan_check, joins_by_key = patch_mod.attach_select_related_joins(qs, plan_check, joins_by_key)
        iterable_cls = qs._iterable_class
        schema = qs._native_schema
        if qs._prefetch_related_lookups and iterable_cls is not ModelIterable:
            ok = False
            reason = "has_joins_or_relations"
        if ok and plan_check.has_distinct_on():
            patch_mod.validate_distinct_projection(qs)
            if conn.features.can_distinct_on_fields and (
                plan_check.has_group_by() or getattr(qs, "_native_has_agg_annotations", False)
            ):
                ok = False
                reason = "distinct_on_fields"
        if ok:
            ok_fu, for_update_args, fu_reason = _resolve_iterator_for_update(
                for_update, conn, iterable_cls, plan_check, select_related_keys
            )
            if not ok_fu:
                ok = False
                reason = fu_reason
        if ok and iterable_cls is ModelIterable:
            ok_def, base_specs, rel_specs_by_key = _resolve_iterator_deferred_projection(
                schema,
                deferred,
                select_related_keys,
                joins_by_key,
                select_related_restricted=bool(
                    getattr(qs, "_native_select_related_restricted", True)
                ),
                filtered_relations=getattr(qs, "_native_filtered_relations", None),
            )
            if not ok_def:
                ok = False
                reason = "has_unsupported_lookup"
        elif ok and iterable_cls not in (
            ModelIterable,
            ValuesIterable,
            ValuesListIterable,
            FlatValuesListIterable,
            NamedValuesListIterable,
        ):
            ok = False
            reason = "has_custom_init_or_signals"

    if not ok:
        record_fallback_execution(reason or "direct_query_access")
        return orig_iterator(qs, chunk_size=chunk_size)

    return _stream_native_iterator(
        qs,
        plan_check,
        conn,
        chunk_size,
        select_related_keys,
        joins_by_key,
        selected_annotations,
        deferred,
        base_specs,
        rel_specs_by_key,
        for_update_args,
        patch_mod,
    )


def _stream_native_iterator(
    qs: QuerySet,
    plan: NativeQueryPlan,
    conn: Any,
    chunk_size: int | None,
    select_related_keys: tuple[str, ...],
    joins_by_key: dict[str, Any],
    selected_annotations: dict[str, Any],
    deferred: tuple[frozenset[str], bool],
    base_specs: tuple[Any, ...] | None,
    rel_specs_by_key: dict[str, tuple[Any, ...]] | None,
    for_update_args: tuple[bool, bool, bool, list[str | None]] | None,
    patch_mod: Any,
) -> Iterator[Any]:
    schema = qs._native_schema
    iterable_cls = qs._iterable_class
    is_sqlite = conn.vendor == "sqlite"
    is_deferred_active = bool(deferred[0])

    rel_offsets: list[tuple[str, Any, int, int | None, tuple[Any, ...]]] = []
    ann_aliases: tuple[str, ...] = ()

    if iterable_cls is ModelIterable:
        assert base_specs is not None and rel_specs_by_key is not None
        if selected_annotations or select_related_keys or is_deferred_active:
            model_items: list[tuple[str, Any]] = [
                ("col", (spec.parent_join_key, spec.column)) for spec in base_specs
            ]
            ann_names_list: list[str] = []
            for alias, ann in selected_annotations.items():
                ann_names_list.append(alias)
                if ann.is_agg and ann.agg is not None:
                    model_items.append(("agg", ann.agg))
                else:
                    model_items.append(("expr", (alias, ann.scalar)))
            ann_aliases = tuple(ann_names_list)

            from stochelo.schema import logical_parent_join_key, resolve_mti_join_key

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
                    if plan.has_group_by():
                        extra_group_cols.append((eff_col_jk, t_spec.column))
            exec_items = tuple(model_items)
            exec_plan = plan.with_select_items(patch_mod._to_rust_select_items(exec_items))
            if plan.has_group_by() and (extra_group_cols or is_deferred_active):
                cur_gb = getattr(qs, "_native_group_by", ())
                has_expr_gb = any(k == "expr" for k, _ in cur_gb)
                if has_expr_gb:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
                        mti_keys = frozenset(s.parent_join_key for s in schema.concrete_fields)
                        rel_key_set = (
                            frozenset(rel_specs_by_key) if rel_specs_by_key else frozenset()
                        )
                        full_group_items: list[tuple[str, Any]] = [
                            ("col", ref) for ref in selected_base
                        ]
                        seen_g_cols = set(selected_base)
                        for k, p in cur_gb:
                            if k == "expr":
                                full_group_items.append((k, p))
                            elif (
                                k == "col"
                                and p[0] not in mti_keys
                                and p[0] not in rel_key_set
                                and p not in seen_g_cols
                            ):
                                seen_g_cols.add(p)
                                full_group_items.append(("col", p))
                    else:
                        full_group_items = list(cur_gb)
                        seen_g_cols = {p for k, p in cur_gb if k == "col"}
                    for g_col in extra_group_cols:
                        if g_col not in seen_g_cols:
                            seen_g_cols.add(g_col)
                            full_group_items.append(("col", g_col))
                    exec_plan = exec_plan.with_group_by_items(
                        patch_mod._group_by_items_to_rust(full_group_items)
                    )
                else:
                    if is_deferred_active:
                        selected_base = [(spec.parent_join_key, spec.column) for spec in base_specs]
                        mti_keys = frozenset(s.parent_join_key for s in schema.concrete_fields)
                        rel_key_set = (
                            frozenset(rel_specs_by_key) if rel_specs_by_key else frozenset()
                        )
                        full_group = list(selected_base)
                        for k, p in cur_gb:
                            if (
                                k == "col"
                                and p[0] not in mti_keys
                                and p[0] not in rel_key_set
                                and p not in full_group
                            ):
                                full_group.append(p)
                    else:
                        full_group = [
                            p for k, p in cur_gb if k == "col"
                        ] or [(spec.parent_join_key, spec.column) for spec in base_specs]
                    for g_col in extra_group_cols:
                        if g_col not in full_group:
                            full_group.append(g_col)
                    exec_plan = exec_plan.with_group_by(full_group)
        else:
            exec_items = ()
            exec_plan = plan
    else:
        exec_items = qs._native_select_items
        exec_plan = plan

    exec_plan, joins_by_key = patch_mod.attach_default_ordering_joins(
        exec_plan,
        schema,
        joins_by_key,
        bool(getattr(qs, "_native_order_explicit", False)),
        getattr(qs, "_native_order_joins", None),
    )

    if for_update_args is not None:
        exec_plan = exec_plan.with_for_update(*for_update_args)

    exec_plan = patch_mod._prepare_function_plan(exec_plan, conn)
    is_empty, sql_str, params = exec_plan.compile_select(conn.vendor)
    if is_empty:
        record_native_execution(empty_short_circuit=True)
        return

    if exec_plan.has_distinct_on() and not conn.features.can_distinct_on_fields:
        raise NotSupportedError(
            "DISTINCT ON fields is not supported by this database backend"
        )

    if for_update_args is not None and conn.get_autocommit():
        raise TransactionManagementError(
            "select_for_update cannot be used outside of a transaction."
        )

    if (
        iterable_cls is ModelIterable
        and not selected_annotations
        and not select_related_keys
        and not is_deferred_active
    ):
        bool_mask_t, converters = patch_mod.resolve_colref_converters(
            schema, qs._native_select_refs, joins_by_key, conn
        )
        bool_mask = list(bool_mask_t)
        coercions: list[tuple[int, str]] = []
    else:
        bool_mask, converters, coercions = patch_mod._resolve_items_converters(
            schema, exec_items, joins_by_key, conn
        )

    base_field_attnames: tuple[str, ...] = ()
    base_attnames: tuple[str, ...] = ()
    rel_payload: list[Any] = []
    base_bool: list[bool] = bool_mask
    named_tuple_cls = None
    use_rust_hydrate = True

    if iterable_cls is ModelIterable:
        assert base_specs is not None
        use_rust_hydrate = patch_mod.can_hydrate_model_natively(schema) and all(
            patch_mod.can_hydrate_model_natively(joins_by_key[jk].target_schema)
            for jk in select_related_keys
        )
        base_field_attnames = (
            tuple(s.attname for s in base_specs) if is_deferred_active else schema.attnames
        )
        base_attnames = base_field_attnames + ann_aliases if ann_aliases else base_field_attnames
        if rel_offsets:
            base_len = len(base_attnames)
            base_bool = bool_mask[:base_len]
            for _join_key, edge, col_start, parent_rel_idx, t_specs in rel_offsets:
                target_schema = edge.target_schema
                t_len = len(t_specs)
                t_bool = bool_mask[col_start : col_start + t_len]
                t_attnames = tuple(s.attname for s in t_specs)
                t_pk_idx = next(
                    i for i, s in enumerate(t_specs) if s.attname == target_schema.pk_spec.attname
                )
                rel_payload.append(
                    (
                        edge.cache_name,
                        target_schema.model,
                        t_attnames,
                        t_bool,
                        col_start,
                        col_start + t_pk_idx,
                        edge.reverse_cache_name,
                        parent_rel_idx,
                    )
                )
    elif iterable_cls is NamedValuesListIterable:
        named_tuple_cls = create_namedtuple_class(*qs._native_select_keys)

    db_alias = qs.db
    model_cls = qs.model
    select_keys = qs._native_select_keys
    prefetch_lookups = tuple(qs._prefetch_related_lookups) if qs._prefetch_related_lookups else ()
    fetch_mode = getattr(qs, "_fetch_mode", None) if HAS_FETCH_MODES else None
    track_peers = bool(fetch_mode is not None and getattr(fetch_mode, "track_peers", False))
    iter_base_peers: list[Any] | None = [] if track_peers else None
    iter_rel_chain: tuple[tuple[str, int | None], ...] = (
        tuple((edge.cache_name, parent_rel_idx) for _jk, edge, _cs, parent_rel_idx, _ts in rel_offsets)
        if rel_offsets
        else ()
    )
    iter_rel_peers: list[list[Any]] | None = (
        [[] for _ in iter_rel_chain] if (track_peers and iter_rel_chain) else None
    )

    incremental_peers = track_peers and not prefetch_lookups and iterable_cls is ModelIterable

    def _yield_peers(batch: list[Any]) -> Iterator[Any]:
        batch.reverse()
        while batch:
            obj = batch.pop()
            apply_fetch_mode_to_model(
                obj, fetch_mode, iter_rel_chain, iter_base_peers, iter_rel_peers
            )
            if qs._known_related_objects:
                patch_mod._apply_known_related_objects(qs, [obj])
            yield obj

    def _prepare_models(batch: list[Any]) -> Iterable[Any]:
        if incremental_peers and use_rust_hydrate:
            return _yield_peers(batch)
        if use_rust_hydrate and fetch_mode is not None:
            apply_fetch_mode_to_models(
                batch,
                fetch_mode,
                iter_rel_chain,
                base_peers=iter_base_peers,
                rel_peers=iter_rel_peers,
            )
        if qs._known_related_objects:
            patch_mod._apply_known_related_objects(qs, batch)
        if prefetch_lookups:
            patch_mod.run_native_prefetch_related(batch, prefetch_lookups, db_alias)
        return batch

    def _hydrate_batch(rows: list[tuple[Any, ...]]) -> Iterable[Any]:
        if converters:
            rows = patch_mod.apply_row_converters(rows, converters, conn)
        if coercions:
            rows = patch_mod.apply_row_coercions(rows, coercions, is_sqlite, conn=conn)
        if iterable_cls is ModelIterable:
            if not use_rust_hydrate:
                batch = patch_mod.hydrate_models_from_db(
                    model_cls,
                    db_alias,
                    base_field_attnames,
                    bool_mask,
                    rows,
                    ann_aliases=ann_aliases,
                    rel_payload=rel_payload if rel_payload else None,
                    fetch_mode=fetch_mode,
                    base_peers=iter_base_peers,
                    rel_peers=iter_rel_peers,
                )
            elif rel_payload:
                batch = hydrate_models_with_relations(
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    base_bool,
                    rel_payload,
                    rows,
                )
            else:
                batch = hydrate_models(
                    model_cls,
                    ModelState,
                    db_alias,
                    base_attnames,
                    bool_mask,
                    rows,
                )
            return _prepare_models(batch)
        if iterable_cls is ValuesIterable:
            return hydrate_values(select_keys, bool_mask, rows)
        if iterable_cls is FlatValuesListIterable:
            return hydrate_values_list(bool_mask, True, rows)
        if iterable_cls is NamedValuesListIterable:
            return hydrate_named_values_list(named_tuple_cls, bool_mask, rows)
        return hydrate_values_list(bool_mask, False, rows)

    effective_chunk_size = 2000 if chunk_size is None else chunk_size
    use_chunked_fetch = not conn.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")

    if (
        use_chunked_fetch
        and conn.vendor == "postgresql"
        and conn.features.can_use_chunked_reads
        and not coercions
        and iterable_cls is not NamedValuesListIterable
    ):
        from stochelo import wire as _wire

        if _wire.is_direct_driver_enabled() and _wire._is_unified_conn(conn):
            session = _wire._get_unified_session_fast(conn)
            if session is not None:
                wire_params = _wire._resolve_wire_params(params, conn)
                if wire_params is not None:
                    direct_mode: str | None = None
                    direct_coercions_b: bytes | None = None
                    direct_use_inline = False
                    direct_rel_payload: list[Any] | None = None
                    direct_base_attnames: tuple[str, ...] = base_attnames

                    if (
                        iterable_cls is ModelIterable
                        and not selected_annotations
                        and not select_related_keys
                        and not is_deferred_active
                        and use_rust_hydrate
                    ):
                        eligible, c_b, u_inl, c_convs = _wire._get_model_wire_meta_hybrid(
                            schema, conn
                        )
                        if eligible and not c_convs:
                            direct_mode = "models"
                            direct_coercions_b = c_b
                            direct_use_inline = u_inl
                            direct_base_attnames = schema.attnames
                    elif (
                        iterable_cls is ModelIterable
                        and rel_offsets
                        and not ann_aliases
                        and not is_deferred_active
                        and use_rust_hydrate
                    ):
                        sr_meta = _wire._get_select_related_wire_meta(schema, rel_offsets, conn)
                        if sr_meta is not None:
                            (
                                sr_eligible,
                                _all_c_b,
                                b_c_b,
                                b_u_inl,
                                rel_templates,
                                sr_convs,
                            ) = sr_meta
                            if sr_eligible and not sr_convs:
                                direct_mode = "models_rel"
                                direct_coercions_b = b_c_b
                                direct_use_inline = b_u_inl
                                direct_base_attnames = schema.attnames
                                direct_rel_payload = [
                                    (
                                        cache_name,
                                        rel_offsets[idx][1].target_schema.model,
                                        t_attnames,
                                        t_coercions_b,
                                        col_start,
                                        pk_col_offset,
                                        reverse_cache_name,
                                        parent_rel_idx,
                                        t_use_inline,
                                    )
                                    for idx, (
                                        cache_name,
                                        t_attnames,
                                        t_coercions_b,
                                        col_start,
                                        pk_col_offset,
                                        reverse_cache_name,
                                        parent_rel_idx,
                                        t_use_inline,
                                    ) in enumerate(rel_templates)
                                ]
                    elif (
                        iterable_cls in (ValuesIterable, ValuesListIterable, FlatValuesListIterable)
                        and exec_items
                    ):
                        v_eligible, v_c_b, v_convs = _wire._get_items_wire_coercions_hybrid(
                            schema, exec_items, joins_by_key, conn
                        )
                        if v_eligible and not v_convs:
                            direct_coercions_b = v_c_b
                            if iterable_cls is ValuesIterable:
                                direct_mode = "values"
                            elif iterable_cls is FlatValuesListIterable:
                                direct_mode = "values_list_flat"
                            else:
                                direct_mode = "values_list"

                    if direct_mode is not None and direct_coercions_b is not None:
                        conn._named_cursor_idx += 1
                        curs_name = (
                            f"_django_curs_{threading.get_ident()}_sync_{conn._named_cursor_idx}"
                        )
                        with_hold = bool(session.autocommit)
                        with conn.wrap_database_errors:
                            session.declare_server_cursor(
                                curs_name,
                                sql_str,
                                wire_params,
                                None,
                                None,
                                with_hold=with_hold,
                                scrollable=False,
                            )
                        record_native_execution(empty_short_circuit=False)
                        _wire.record_external_wire_execution()
                        try:
                            while True:
                                with conn.wrap_database_errors:
                                    if direct_mode == "models":
                                        batch = session.fetch_server_cursor_models(
                                            curs_name,
                                            effective_chunk_size,
                                            model_cls,
                                            ModelState,
                                            db_alias,
                                            direct_base_attnames,
                                            direct_coercions_b,
                                            direct_use_inline,
                                        )
                                    elif direct_mode == "models_rel":
                                        assert direct_rel_payload is not None
                                        batch = session.fetch_server_cursor_models_with_relations(
                                            curs_name,
                                            effective_chunk_size,
                                            model_cls,
                                            ModelState,
                                            db_alias,
                                            direct_base_attnames,
                                            direct_coercions_b,
                                            direct_use_inline,
                                            direct_rel_payload,
                                        )
                                    elif direct_mode == "values":
                                        batch = session.fetch_server_cursor_values(
                                            curs_name,
                                            effective_chunk_size,
                                            select_keys,
                                            direct_coercions_b,
                                        )
                                    elif direct_mode == "values_list_flat":
                                        batch = session.fetch_server_cursor_values_list(
                                            curs_name,
                                            effective_chunk_size,
                                            direct_coercions_b,
                                            True,
                                        )
                                    else:
                                        batch = session.fetch_server_cursor_values_list(
                                            curs_name,
                                            effective_chunk_size,
                                            direct_coercions_b,
                                            False,
                                        )
                                _wire.record_server_side_cursor_fetch()
                                if not batch:
                                    break
                                last_batch = len(batch) < effective_chunk_size
                                if iterable_cls is ModelIterable:
                                    yield from _prepare_models(batch)
                                else:
                                    yield from batch
                                if last_batch:
                                    break
                        finally:
                            try:
                                with conn.wrap_database_errors:
                                    session.close_server_cursor(curs_name, with_hold=with_hold)
                            except Exception:
                                pass
                        return

    cursor = conn.chunked_cursor() if use_chunked_fetch else conn.cursor()
    try:
        cursor.execute(sql_str, patch_mod.resolve_db_params(params, conn))
    except Exception:
        cursor.close()
        raise

    record_native_execution(empty_short_circuit=False)
    sentinel = conn.features.empty_fetchmany_value
    chunks = django_sql_compiler.cursor_iter(cursor, sentinel, None, effective_chunk_size)

    def _emit_chunks(chunk_iter: Iterator[list[tuple[Any, ...]]]) -> Iterator[Any]:
        if not prefetch_lookups:
            for rows in chunk_iter:
                if incremental_peers and not use_rust_hydrate:
                    for row in rows:
                        yield from _hydrate_batch([row])
                else:
                    yield from _hydrate_batch(rows)
            return
        buf: list[tuple[Any, ...]] = []
        for rows in chunk_iter:
            if not buf and len(rows) == effective_chunk_size:
                yield from _hydrate_batch(rows)
                continue
            buf.extend(rows)
            while len(buf) >= effective_chunk_size:
                yield from _hydrate_batch(buf[:effective_chunk_size])
                del buf[:effective_chunk_size]
        if buf:
            yield from _hydrate_batch(buf)

    if not use_chunked_fetch or not conn.features.can_use_chunked_reads:
        try:
            materialized = list(chunks)
        finally:
            chunks.close()
        yield from _emit_chunks(iter(materialized))
        return

    try:
        yield from _emit_chunks(chunks)
    finally:
        chunks.close()
