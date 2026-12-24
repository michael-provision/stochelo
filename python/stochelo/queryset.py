from typing import Any

from django.db.models.manager import BaseManager
from django.db.models.query import QuerySet

from stochelo import patch
from stochelo.schema import HAS_FETCH_MODES


class StocheloQuerySet(QuerySet):
    """Per-model opt-in QuerySet using the Rust/PyO3 native engine."""

    locals().update(patch._QUERYSET_CLASS_DEFAULTS)

    def __init__(self, model=None, query=None, using=None, hints=None) -> None:
        if patch.is_installed():
            super().__init__(model=model, query=query, using=using, hints=hints)
        else:
            patch._ORIG_METHODS.setdefault("__init__", QuerySet.__init__)
            patch._ORIG_METHODS.setdefault("__getstate__", QuerySet.__getstate__)
            patch._ORIG_METHODS.setdefault("__deepcopy__", QuerySet.__deepcopy__)
            patch._ORIG_METHODS.setdefault("query", QuerySet.__dict__["query"])
            patch._ORIG_METHODS.setdefault("_chain", QuerySet._chain)
            patch._ORIG_METHODS.setdefault("_clone", QuerySet._clone)
            patch._ORIG_METHODS.setdefault(
                "_not_support_combined_queries", QuerySet._not_support_combined_queries
            )
            patch._ORIG_METHODS.setdefault("ordered", QuerySet.__dict__["ordered"])
            patch._ORIG_METHODS.setdefault("_filter_or_exclude", QuerySet._filter_or_exclude)
            patch._ORIG_METHODS.setdefault(
                "_filter_or_exclude_inplace", QuerySet._filter_or_exclude_inplace
            )
            patch._ORIG_METHODS.setdefault("filter", QuerySet.filter)
            patch._ORIG_METHODS.setdefault("exclude", QuerySet.exclude)
            patch._ORIG_METHODS.setdefault("annotate", QuerySet.annotate)
            patch._ORIG_METHODS.setdefault("alias", QuerySet.alias)
            patch._ORIG_METHODS.setdefault("aggregate", QuerySet.aggregate)
            patch._ORIG_METHODS.setdefault("order_by", QuerySet.order_by)
            patch._ORIG_METHODS.setdefault("select_related", QuerySet.select_related)
            patch._ORIG_METHODS.setdefault("prefetch_related", QuerySet.prefetch_related)
            patch._ORIG_METHODS.setdefault("defer", QuerySet.defer)
            patch._ORIG_METHODS.setdefault("only", QuerySet.only)
            patch._ORIG_METHODS.setdefault("select_for_update", QuerySet.select_for_update)
            patch._ORIG_METHODS.setdefault("reverse", QuerySet.reverse)
            patch._ORIG_METHODS.setdefault("distinct", QuerySet.distinct)
            patch._ORIG_METHODS.setdefault("none", QuerySet.none)
            patch._ORIG_METHODS.setdefault("values", QuerySet.values)
            patch._ORIG_METHODS.setdefault("values_list", QuerySet.values_list)
            patch._ORIG_METHODS.setdefault("__getitem__", QuerySet.__getitem__)
            patch._ORIG_METHODS.setdefault("_fetch_all", QuerySet._fetch_all)
            patch._ORIG_METHODS.setdefault(
                "_prefetch_related_objects", QuerySet._prefetch_related_objects
            )
            patch._ORIG_METHODS.setdefault("iterator", QuerySet.iterator)
            patch._ORIG_METHODS.setdefault("count", QuerySet.count)
            patch._ORIG_METHODS.setdefault("exists", QuerySet.exists)
            patch._ORIG_METHODS.setdefault("contains", QuerySet.contains)
            patch._ORIG_METHODS.setdefault("in_bulk", QuerySet.in_bulk)
            patch._ORIG_METHODS.setdefault("get", QuerySet.get)
            patch._ORIG_METHODS.setdefault("first", QuerySet.first)
            patch._ORIG_METHODS.setdefault("last", QuerySet.last)
            patch._ORIG_METHODS.setdefault("earliest", QuerySet.earliest)
            patch._ORIG_METHODS.setdefault("latest", QuerySet.latest)
            patch._ORIG_METHODS.setdefault("create", QuerySet.create)
            patch._ORIG_METHODS.setdefault("bulk_create", QuerySet.bulk_create)
            patch._ORIG_METHODS.setdefault("bulk_update", QuerySet.bulk_update)
            patch._ORIG_METHODS.setdefault("get_or_create", QuerySet.get_or_create)
            patch._ORIG_METHODS.setdefault("update_or_create", QuerySet.update_or_create)
            patch._ORIG_METHODS.setdefault("update", QuerySet.update)
            patch._ORIG_METHODS.setdefault("_update", QuerySet._update)
            patch._ORIG_METHODS.setdefault("delete", QuerySet.delete)
            patch._ORIG_METHODS.setdefault("_raw_delete", QuerySet._raw_delete)
            patch._ORIG_METHODS.setdefault("union", QuerySet.union)
            patch._ORIG_METHODS.setdefault("intersection", QuerySet.intersection)
            patch._ORIG_METHODS.setdefault("difference", QuerySet.difference)
            if HAS_FETCH_MODES and hasattr(QuerySet, "fetch_mode"):
                patch._ORIG_METHODS.setdefault("fetch_mode", QuerySet.fetch_mode)
            patch._patched_init(self, model=model, query=query, using=using, hints=hints)

    @property
    def query(self):
        return patch._patched_query_get(self)

    @query.setter
    def query(self, value) -> None:
        patch._patched_query_set(self, value)

    @property
    def ordered(self) -> bool:
        return patch._patched_ordered_get(self)

    def __getstate__(self):
        return patch._patched_getstate(self)

    def __deepcopy__(self, memo):
        return patch._patched_deepcopy(self, memo)

    def _chain(self):
        return patch._patched_chain(self)

    def _clone(self):
        return patch._patched_clone(self)

    def _filter_or_exclude(self, negate, args, kwargs):
        return patch._patched_filter_or_exclude(self, negate, args, kwargs)

    def _filter_or_exclude_inplace(self, negate, args, kwargs):
        return patch._patched_filter_or_exclude_inplace(self, negate, args, kwargs)

    def filter(self, *args, **kwargs):
        return patch._patched_filter(self, *args, **kwargs)

    def exclude(self, *args, **kwargs):
        return patch._patched_exclude(self, *args, **kwargs)

    def annotate(self, *args, **kwargs):
        return patch._patched_annotate(self, *args, **kwargs)

    def alias(self, *args, **kwargs):
        return patch._patched_alias(self, *args, **kwargs)

    def aggregate(self, *args, **kwargs):
        return patch._patched_aggregate(self, *args, **kwargs)

    def order_by(self, *field_names):
        return patch._patched_order_by(self, *field_names)

    def select_related(self, *fields):
        return patch._patched_select_related(self, *fields)

    def prefetch_related(self, *lookups):
        return patch._patched_prefetch_related(self, *lookups)

    def defer(self, *fields):
        return patch._patched_defer(self, *fields)

    def only(self, *fields):
        return patch._patched_only(self, *fields)

    def select_for_update(self, nowait=False, skip_locked=False, of=(), no_key=False):
        return patch._patched_select_for_update(
            self, nowait=nowait, skip_locked=skip_locked, of=of, no_key=no_key
        )

    def reverse(self):
        return patch._patched_reverse(self)

    def distinct(self, *field_names):
        return patch._patched_distinct(self, *field_names)

    def none(self):
        return patch._patched_none(self)

    def values(self, *fields, **expressions):
        return patch._patched_values(self, *fields, **expressions)

    def values_list(self, *fields, flat: bool = False, named: bool = False):
        return patch._patched_values_list(self, *fields, flat=flat, named=named)

    def __getitem__(self, k: Any):
        return patch._patched_getitem(self, k)

    def _fetch_all(self) -> None:
        patch._patched_fetch_all(self)

    def _prefetch_related_objects(self) -> None:
        patch._patched_prefetch_related_objects(self)

    def iterator(self, chunk_size=None):
        return patch._patched_iterator(self, chunk_size=chunk_size)

    def count(self) -> int:
        return patch._patched_count(self)

    def exists(self) -> bool:
        return patch._patched_exists(self)

    def contains(self, obj: Any) -> bool:
        return patch._patched_contains(self, obj)

    def in_bulk(self, id_list: Any = None, *, field_name: str = "pk"):
        return patch._patched_in_bulk(self, id_list=id_list, field_name=field_name)

    def get(self, *args, **kwargs):
        return patch._patched_get(self, *args, **kwargs)

    def first(self):
        return patch._patched_first(self)

    def last(self):
        return patch._patched_last(self)

    def earliest(self, *fields):
        return patch._patched_earliest(self, *fields)

    def latest(self, *fields):
        return patch._patched_latest(self, *fields)

    def create(self, **kwargs):
        return patch._patched_create(self, **kwargs)

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields=None,
        unique_fields=None,
    ):
        return patch._patched_bulk_create(
            self,
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    def bulk_update(self, objs, fields, batch_size=None) -> int:
        return patch._patched_bulk_update(self, objs, fields, batch_size=batch_size)

    def get_or_create(self, defaults=None, **kwargs):
        return patch._patched_get_or_create(self, defaults=defaults, **kwargs)

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        return patch._patched_update_or_create(
            self, defaults=defaults, create_defaults=create_defaults, **kwargs
        )

    def update(self, **kwargs) -> int:
        return patch._patched_update(self, **kwargs)

    def _update(self, values, returning_fields=None):
        return patch._patched_update_internal(self, values, returning_fields=returning_fields)

    _update.alters_data = True
    _update.queryset_only = False

    def delete(self):
        return patch._patched_delete(self)

    def _raw_delete(self, using):
        return patch._patched_raw_delete(self, using)

    _raw_delete.alters_data = True

    def union(self, *other_qs, all: bool = False):
        return patch._patched_union(self, *other_qs, all=all)

    def intersection(self, *other_qs):
        return patch._patched_intersection(self, *other_qs)

    def difference(self, *other_qs):
        return patch._patched_difference(self, *other_qs)

    if HAS_FETCH_MODES and hasattr(QuerySet, "fetch_mode"):
        def fetch_mode(self, fetch_mode):
            return patch._patched_fetch_mode(self, fetch_mode)


class StocheloManager(BaseManager.from_queryset(StocheloQuerySet)):
    """Per-model drop-in Django Manager backed by StocheloQuerySet."""
