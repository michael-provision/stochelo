from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, TypeVar
from weakref import WeakKeyDictionary, ref as _weakref_ref

from django.db.models import sql
from django.db.models.query import QuerySet
from django.db.models.sql.where import WhereNode

from stochelo.oplog import _OPS_EMPTY

_QS = TypeVar("_QS", bound=QuerySet)


class _QuerySetRef(_weakref_ref):
    """Track lifetime without calling a custom queryset's equality or hash methods."""

    __slots__ = ()
    __eq__ = object.__eq__
    __hash__ = object.__hash__


_LIVE_QUERYSETS: set[_QuerySetRef] = set()
_discard_queryset = _LIVE_QUERYSETS.discard


def track_queryset(qs: _QS) -> _QS:
    _LIVE_QUERYSETS.add(_QuerySetRef(qs, _discard_queryset))
    return qs


def new_native_queryset(cls: type[_QS]) -> _QS:
    return track_queryset(cls.__new__(cls))


def live_native_querysets() -> Iterator[QuerySet]:
    for reference in tuple(_LIVE_QUERYSETS):
        qs = reference()
        if qs is not None:
            yield qs


def drain_native_querysets() -> Iterator[QuerySet]:
    while _LIVE_QUERYSETS:
        qs = _LIVE_QUERYSETS.pop()()
        if qs is not None:
            yield qs


_SENTINEL = object()
_IGNORED_CACHE_DICT_KEYS = frozenset(
    {
        "base_table",
        "_annotation_select_cache",
        "_extra_select_cache",
    }
)

_MUTATING_QUERY_METHODS: tuple[str, ...] = (
    "add_q",
    "_add_q",
    "add_filter",
    "add_extra",
    "add_annotation",
    "add_filtered_relation",
    "add_select_related",
    "add_ordering",
    "add_distinct_fields",
    "add_fields",
    "add_select_col",
    "add_deferred_loading",
    "add_immediate_loading",
    "clear_ordering",
    "clear_select_fields",
    "clear_select_clause",
    "clear_limits",
    "clear_where",
    "clear_deferred_loading",
    "set_limits",
    "set_empty",
    "set_values",
    "set_select",
    "set_group_by",
    "set_annotation_mask",
    "append_annotation_mask",
    "set_extra_mask",
    "combine",
    "bump_prefix",
    "change_aliases",
    "demote_joins",
    "promote_joins",
    "reset_refcounts",
    "ref_alias",
    "unref_alias",
    "table_alias",
    "get_initial_alias",
    "join",
    "join_parent_model",
    "setup_joins",
    "trim_joins",
    "trim_start",
    "build_filter",
    "build_where",
    "split_exclude",
    "get_aggregation",
    "chain_clear_ordering",
)


@dataclass
class _QueryTracker:
    owner_ref: Any
    fingerprint: Any
    suppressed_depth: int = 0


_TRACKERS: WeakKeyDictionary[Any, _QueryTracker] = WeakKeyDictionary()


def _fp_value(val: Any) -> Any:
    vt = type(val)
    if vt is list:
        return (list, id(val), len(val), tuple(id(x) for x in val))
    if vt is set:
        return (set, id(val), len(val), frozenset(id(x) for x in val))
    if vt is dict:
        return (dict, id(val), tuple((k, id(v)) for k, v in val.items()))
    return (vt, id(val))


def _fp_where(node: Any) -> Any:
    if isinstance(node, WhereNode):
        return (
            type(node),
            node.connector,
            node.negated,
            tuple(_fp_where(c) for c in node.children),
        )
    lhs = getattr(node, "lhs", _SENTINEL)
    rhs = getattr(node, "rhs", _SENTINEL)
    return (
        type(node),
        id(node),
        id(lhs),
        _fp_value(rhs) if rhs is not _SENTINEL else _SENTINEL,
    )


def _fp_select_related(sr: Any) -> Any:
    if type(sr) is dict:
        return tuple(sorted((k, _fp_select_related(v)) for k, v in sr.items()))
    return sr


def _fp_mask(mask: Any) -> Any:
    if mask is None:
        return None
    if isinstance(mask, (set, frozenset)):
        return ("set", frozenset(mask))
    if isinstance(mask, (list, tuple)):
        return ("seq", tuple(mask))
    if isinstance(mask, dict):
        return ("dict", tuple(mask.keys()))
    return (type(mask), id(mask))


def _query_fingerprint(q: sql.Query) -> Any:
    q_dict = q.__dict__
    model = q.model
    deferred = q.deferred_loading
    deferred_fp = (
        (frozenset(deferred[0]), deferred[1])
        if isinstance(deferred, tuple) and len(deferred) == 2
        else deferred
    )
    group_by = q.group_by
    group_by_fp = (
        tuple(id(x) for x in group_by)
        if isinstance(group_by, (list, tuple))
        else group_by
    )
    selected = q.selected
    selected_fp = (
        tuple(selected.items())
        if isinstance(selected, dict)
        else selected
    )
    ann_cache = q._annotation_select_cache
    ann_cache_fp = (
        None
        if ann_cache is None
        else tuple((k, id(v)) for k, v in ann_cache.items())
    )
    extra_cache = q._extra_select_cache
    extra_cache_fp = (
        None
        if extra_cache is None
        else tuple((k, id(v)) for k, v in extra_cache.items())
    )
    combined_fp = (
        tuple(_query_fingerprint(cq) for cq in q.combined_queries)
        if q.combined_queries
        else ()
    )
    return (
        frozenset(q_dict.keys()) - _IGNORED_CACHE_DICT_KEYS,
        _weakref_ref(model) if isinstance(model, type) else model,
        _fp_where(q.where),
        tuple((k, id(v)) for k, v in q.annotations.items()),
        _fp_mask(q.annotation_select_mask),
        ann_cache_fp,
        tuple((k, id(v), v[0] if isinstance(v, tuple) and v else None) for k, v in q.extra.items()),
        _fp_mask(q.extra_select_mask),
        extra_cache_fp,
        tuple((k, id(v)) for k, v in q._filtered_relations.items()),
        tuple((k, id(v), getattr(v, "join_type", None)) for k, v in q.alias_map.items()),
        tuple(q.alias_refcount.items()),
        tuple((k, tuple(v)) for k, v in q.table_map.items()),
        tuple(q.external_aliases.items()),
        frozenset(q.used_aliases),
        _fp_select_related(q.select_related),
        selected_fp,
        group_by_fp,
        deferred_fp,
        combined_fp,
        q.low_mark,
        q.high_mark,
        q.order_by,
        q.default_ordering,
        q.standard_ordering,
        q.default_cols,
        q.distinct,
        q.distinct_fields,
        q.values_select,
        tuple(id(x) for x in q.select) if q.select else (),
        q.select_for_update,
        q.select_for_update_nowait,
        q.select_for_update_skip_locked,
        q.select_for_update_of,
        q.select_for_no_key_update,
        q.combinator,
        q.combinator_all,
        q.extra_tables,
        q.extra_order_by,
        q.explain_info,
        q.filter_is_sticky,
        q.subquery,
        q.contains_subquery,
        q.alias_prefix,
        q.alias_cols,
        q.compiler,
        q.max_depth,
        q.subq_aliases,
    )


def _clear_owner_native_state(owner: Any) -> None:
    owner._native_plan = None
    owner._native_ops = _OPS_EMPTY
    owner._native_combinator_plan = None
    owner._native_combinator_op = None
    owner._native_combinator_all = False
    owner._native_combinator_branches = ()
    owner._native_combinator_ops = ()
    owner._native_combinator_visible_cols = None
    if owner._native_fallback_reason is None:
        owner._native_fallback_reason = "direct_query_access"


def invalidate_tracked_query(q: Any) -> None:
    tracker = _TRACKERS.pop(q, None)
    if type(q) is _TrackedSqlQuery:
        object.__setattr__(q, "__class__", sql.Query)
    if tracker is not None:
        owner = tracker.owner_ref()
        if owner is not None and getattr(owner, "_query", None) is q:
            _clear_owner_native_state(owner)


def detach_tracked_query(q: Any) -> sql.Query:
    _TRACKERS.pop(q, None)
    if type(q) is _TrackedSqlQuery:
        object.__setattr__(q, "__class__", sql.Query)
    return q


def detach_all_tracked_queries() -> None:
    for q in list(_TRACKERS.keys()):
        detach_tracked_query(q)


def is_tracked_query(q: Any) -> bool:
    return type(q) is _TrackedSqlQuery


def wrap_tracked_query(owner: Any, q: sql.Query) -> sql.Query:
    if type(q) is not sql.Query:
        return q
    fp = _query_fingerprint(q)
    tracker = _QueryTracker(owner_ref=_weakref_ref(owner), fingerprint=fp)
    object.__setattr__(q, "__class__", _TrackedSqlQuery)
    _TRACKERS[q] = tracker
    return q


def validate_tracked_query(owner: Any, q: Any) -> bool:
    if type(q) is not _TrackedSqlQuery:
        return False
    tracker = _TRACKERS.get(q)
    if tracker is None or tracker.owner_ref() is not owner:
        invalidate_tracked_query(q)
        return False
    if _query_fingerprint(q) != tracker.fingerprint:
        invalidate_tracked_query(q)
        return False
    return True


def sync_tracked_query_initial_alias(owner: Any, q: Any) -> None:
    if type(q) is not _TrackedSqlQuery or owner._result_cache is None or q.alias_map:
        return
    tracker = _TRACKERS.get(q)
    if tracker is None or tracker.owner_ref() is not owner:
        return
    if _query_fingerprint(q) != tracker.fingerprint:
        invalidate_tracked_query(q)
        return
    tracker.suppressed_depth += 1
    try:
        sql.Query.get_initial_alias(q)
        tracker.fingerprint = _query_fingerprint(q)
    finally:
        tracker.suppressed_depth -= 1


def has_non_shadow_query(qs: Any) -> bool:
    q = getattr(qs, "_query", None)
    if q is None:
        return False
    if type(q) is _TrackedSqlQuery:
        return not validate_tracked_query(qs, q)
    return True


def drop_valid_tracked_query(qs: Any) -> bool:
    q = getattr(qs, "_query", None)
    if q is None:
        return True
    if type(q) is _TrackedSqlQuery:
        if validate_tracked_query(qs, q):
            detach_tracked_query(q)
            qs._query = None
            return True
        return False
    return False


def _make_mutator_wrapper(method_name: str, _orig_method: Any) -> Any:
    def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        tracker = _TRACKERS.get(self)
        if tracker is not None and tracker.suppressed_depth > 0:
            return getattr(sql.Query, method_name).__get__(self, sql.Query)(
                *args, **kwargs
            )
        invalidate_tracked_query(self)
        return getattr(self, method_name)(*args, **kwargs)

    _wrapped.__name__ = method_name
    return _wrapped


def _reconstruct_plain_query() -> sql.Query:
    return sql.Query.__new__(sql.Query)


class _TrackedSqlQuery(sql.Query):
    def __setattr__(self, name: str, value: Any) -> None:
        tracker = _TRACKERS.get(self)
        if tracker is None:
            object.__setattr__(self, "__class__", sql.Query)
            object.__setattr__(self, name, value)
            return
        if tracker.suppressed_depth > 0:
            object.__setattr__(self, name, value)
            return
        invalidate_tracked_query(self)
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        tracker = _TRACKERS.get(self)
        if tracker is None:
            object.__setattr__(self, "__class__", sql.Query)
            object.__delattr__(self, name)
            return
        if tracker.suppressed_depth > 0:
            object.__delattr__(self, name)
            return
        invalidate_tracked_query(self)
        object.__delattr__(self, name)

    def clone(self) -> sql.Query:
        cloned = sql.Query.clone(self)
        if type(cloned) is _TrackedSqlQuery:
            object.__setattr__(cloned, "__class__", sql.Query)
        for table, aliases in cloned.table_map.items():
            if type(aliases) is list:
                cloned.table_map[table] = aliases.copy()
        return cloned

    def chain(self, klass: Any = None) -> sql.Query:
        return self.clone().chain(klass=klass)

    def __deepcopy__(self, memo: dict[int, Any]) -> sql.Query:
        result = self.clone()
        memo[id(self)] = result
        return result

    def __reduce_ex__(self, protocol: Any) -> Any:
        return (_reconstruct_plain_query, (), self.clone().__dict__)

    def __reduce__(self) -> Any:
        return (_reconstruct_plain_query, (), self.clone().__dict__)

    def get_compiler(
        self,
        using: Any = None,
        connection: Any = None,
        elide_empty: bool = True,
    ) -> Any:
        return self.clone().get_compiler(
            using=using,
            connection=connection,
            elide_empty=elide_empty,
        )

    @property
    def annotation_select(self) -> dict[str, Any]:
        tracker = _TRACKERS.get(self)
        if tracker is None or tracker.suppressed_depth > 0:
            return sql.Query.annotation_select.fget(self)
        if self._annotation_select_cache is None and self.annotations and self.annotation_select_mask is not None:
            if _query_fingerprint(self) != tracker.fingerprint:
                invalidate_tracked_query(self)
                return sql.Query.annotation_select.fget(self)
            tracker.suppressed_depth += 1
            try:
                res = sql.Query.annotation_select.fget(self)
                tracker.fingerprint = _query_fingerprint(self)
                return res
            finally:
                tracker.suppressed_depth -= 1
        return sql.Query.annotation_select.fget(self)

    @property
    def extra_select(self) -> dict[str, Any]:
        tracker = _TRACKERS.get(self)
        if tracker is None or tracker.suppressed_depth > 0:
            return sql.Query.extra_select.fget(self)
        if self._extra_select_cache is None and self.extra and self.extra_select_mask is not None:
            if _query_fingerprint(self) != tracker.fingerprint:
                invalidate_tracked_query(self)
                return sql.Query.extra_select.fget(self)
            tracker.suppressed_depth += 1
            try:
                res = sql.Query.extra_select.fget(self)
                tracker.fingerprint = _query_fingerprint(self)
                return res
            finally:
                tracker.suppressed_depth -= 1
        return sql.Query.extra_select.fget(self)


for _m_name in _MUTATING_QUERY_METHODS:
    _orig_fn = getattr(sql.Query, _m_name, None)
    if _orig_fn is not None and callable(_orig_fn):
        setattr(_TrackedSqlQuery, _m_name, _make_mutator_wrapper(_m_name, _orig_fn))
