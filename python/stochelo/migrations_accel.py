"""High-throughput acceleration layer for Django's migration state engine.

Accelerates six hotspots observed in large Django schemas (100+ models,
hundreds of migrations) while preserving exact Django 6.0 semantics:

1. Per-instance O(1) ``Apps.get_swappable_settings_name`` and isolated
   ``StateApps.clear_cache`` so temporary migration registries never evict
   the global app registry's caches.
2. Lightweight ``StateApps.clone``, ``ModelState.clone``, and
   ``ProjectState.clone`` replacing ``copy.deepcopy`` and redundant
   validation loops with direct object allocation.
3. Direct zero-deconstruction ``Field.clone`` for standard built-in Django
   field classes (both bound and unbound), with isolated copies of mutable
   containers to prevent cross-clone aliasing.
4. Bounded LRU prefix-checkpoint cache with cached rendered ``StateApps``
   templates for ``MigrationGraph.make_state``,
   ``MigrationExecutor._create_project_state``,
   ``MigrationExecutor._migrate_all_backwards``, and
   ``MigrationExecutor._migrate_all_forwards``.
5. Surgical single-model rendering, no-op skipping, deferred metadata
   flushing, and connected-component incremental flushing inside
   ``Migration.apply``, ``Migration.unapply``, and
   ``ProjectState.clear_delayed_apps_cache`` (plus skipping dead post-final
   ``mutate_state`` in ``_migrate_all_backwards``).
6. Reverse-reference indexing for ``get_references`` and
   ``field_is_referenced`` (without populating ``ProjectState._relations``),
   plus skipping unused ``field_is_referenced`` scans in ``alter_field`` when
   ``apps`` is not materialized.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Iterator
import datetime
from decimal import Decimal
from functools import _CacheInfo, partial
import threading
import types
from typing import Any
import uuid
import weakref

from django.apps.registry import Apps, apps as global_apps
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import models, router
from django.db.migrations import (
    state as django_state,
    utils as django_utils,
)
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.migration import Migration
from django.db.migrations.operations.fields import (
    AddField,
    AlterField,
    RemoveField,
    RenameField,
)
from django.db.migrations.operations.models import (
    AddConstraint,
    AddIndex,
    AlterConstraint,
    AlterIndexTogether,
    AlterModelManagers,
    AlterModelOptions,
    AlterModelTable,
    AlterModelTableComment,
    AlterOrderWithRespectTo,
    AlterUniqueTogether,
    CreateModel,
    DeleteModel,
    RemoveConstraint,
    RemoveIndex,
    RenameIndex,
    RenameModel,
)
from django.db.migrations.operations.special import (
    RunPython,
    RunSQL,
    SeparateDatabaseAndState,
)
from django.db.migrations.state import (
    AppConfigStub,
    ModelState,
    ProjectState,
    StateApps,
)
from django.db.migrations.utils import (
    field_references as _django_field_references,
    resolve_relation as _django_resolve_relation,
)
from django.db.models import NOT_PROVIDED
from django.db.models.fields import Field
from django.db.models.fields.composite import CompositePrimaryKey
from django.db.models.fields.files import FileField, ImageField
from django.db.models.fields.json import JSONField
from django.db.models.fields.related import (
    ForeignKey,
    ForeignObject,
    ManyToManyField,
    OneToOneField,
    RECURSIVE_RELATIONSHIP_CONSTANT,
)
from django.db.models.utils import make_model_tuple
from django.db.migrations.writer import SettingsReference
from django.db.transaction import atomic
from django.utils.choices import CallableChoiceIterator

__all__ = [
    "clear_migrations_caches",
    "install_migrations_accel",
    "is_migrations_accel_installed",
    "uninstall_migrations_accel",
]

_OBJ_NEW = object.__new__
_DJANGO_LAZY_OPERATION = Apps.lazy_model_operation
_SENTINEL = object()
_EMPTY_STR = ""

_INSTALLED = False
_ORIG: dict[str, Any] = {}

_CHECKPOINT_MAX_SIZE = 128
_CHECKPOINT_STRIDE = 16
_CHECKPOINTS: OrderedDict[Any, _CheckpointEntry] = OrderedDict()
_CHECKPOINT_LENGTHS: dict[int, int] = defaultdict(int)
_CACHE_LOCK = threading.RLock()

_CACHE_GENERATION = 0
_GLOBAL_SWAPPABLE_GEN = 0


class _SurgicalThreadState(threading.local):
    def __init__(self) -> None:
        self.preserve_targets: StateApps | None = None
        self.in_forward_batch: bool = False


_SURGICAL_STATE = _SurgicalThreadState()


_PURE_LEAF_OP_TYPES = frozenset(
    {
        CreateModel,
        DeleteModel,
        RenameModel,
        AlterModelTable,
        AlterModelTableComment,
        AlterUniqueTogether,
        AlterIndexTogether,
        AlterOrderWithRespectTo,
        AlterModelOptions,
        AlterModelManagers,
        AddIndex,
        RemoveIndex,
        RenameIndex,
        AddConstraint,
        RemoveConstraint,
        AlterConstraint,
        AddField,
        RemoveField,
        AlterField,
        RenameField,
        RunPython,
    }
)

_DEFERRED_NOOP_OP_TYPES = frozenset(
    {
        AlterModelOptions,
        AlterModelManagers,
        AlterConstraint,
    }
)

_METADATA_SURGICAL_OP_TYPES = frozenset(
    {
        AddIndex,
        RemoveIndex,
        RenameIndex,
        AddConstraint,
        RemoveConstraint,
        AlterUniqueTogether,
        AlterIndexTogether,
        AlterModelTableComment,
    }
)

_STRUCTURAL_OPTION_KEYS = frozenset(
    {
        "db_table",
        "swappable",
        "proxy",
        "abstract",
        "order_with_respect_to",
        "default_related_name",
        "managed",
    }
)

_IMMUTABLE_EXACT_TYPES = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        str,
        bytes,
        Decimal,
        uuid.UUID,
        datetime.date,
        datetime.datetime,
        datetime.time,
        datetime.timedelta,
        type,
        types.FunctionType,
        types.BuiltinFunctionType,
        SettingsReference,
    }
)


# ---------------------------------------------------------------------------
# 1. Isolated per-instance Apps caches & O(1) swappable lookup
# ---------------------------------------------------------------------------


class _BoundGetModelsCache:
    __slots__ = ("_apps", "_cache", "_hits", "_misses")

    def __init__(self, apps_obj: Apps) -> None:
        self._apps = apps_obj
        self._cache: dict[tuple[bool, bool], list[type]] = {}
        self._hits = 0
        self._misses = 0

    def __call__(
        self, include_auto_created: bool = False, include_swapped: bool = False
    ) -> list[type]:
        key = (bool(include_auto_created), bool(include_swapped))
        cached = self._cache.get(key)
        if cached is not None:
            self._hits += 1
            return cached
        self._misses += 1
        apps_obj = self._apps
        apps_obj.check_models_ready()
        result: list[type] = []
        for app_config in apps_obj.app_configs.values():
            result.extend(app_config.get_models(include_auto_created, include_swapped))
        self._cache[key] = result
        return result

    def cache_clear(self) -> None:
        self._cache.clear()
        self._hits = 0
        self._misses = 0

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, None, len(self._cache))


class _PerInstanceGetModelsDescriptor:
    def __get__(self, instance: Apps | None, owner: type | None = None) -> Any:
        if instance is None:
            return _unbound_get_models
        cache = instance.__dict__.get("_stochelo_models_cache")
        if cache is None:
            cache = _BoundGetModelsCache(instance)
            instance.__dict__["_stochelo_models_cache"] = cache
        return cache


def _unbound_get_models(
    apps_inst: Apps, include_auto_created: bool = False, include_swapped: bool = False
) -> list[type]:
    return apps_inst.get_models(
        include_auto_created=include_auto_created, include_swapped=include_swapped
    )


class _BoundSwappableCache:
    __slots__ = (
        "_apps",
        "_queried",
        "_swappable_map",
        "_swappable_settings_snap",
        "_hits",
        "_misses",
    )

    def __init__(self, apps_obj: Apps) -> None:
        self._apps = apps_obj
        self._queried: dict[str, str | None] = {}
        self._swappable_map: dict[str, str | None] | None = None
        self._swappable_settings_snap: tuple[tuple[str, Any], ...] = ()
        self._hits = 0
        self._misses = 0

    def _settings_unchanged(self) -> bool:
        for setting_name, prev_val in self._swappable_settings_snap:
            if getattr(settings, setting_name, None) != prev_val:
                return False
        return True

    def _ensure_map(self) -> dict[str, str | None]:
        sw_map = self._swappable_map
        if sw_map is not None and self._settings_unchanged():
            return sw_map
        if sw_map is not None:
            self._queried.clear()
        new_map: dict[str, str | None] = {}
        snap_items: list[tuple[str, Any]] = []
        seen_settings: set[str] = set()
        self._apps.check_models_ready()
        for app_config in self._apps.app_configs.values():
            for model in app_config.get_models(include_swapped=True):
                opts = model._meta
                swappable = opts.swappable
                if not swappable and "swapped" not in opts.__dict__:
                    continue
                swapped = opts.swapped
                if swapped:
                    swapped_lower = swapped.lower()
                    if swapped_lower not in new_map:
                        new_map[swapped_lower] = swappable
                if swappable:
                    if swappable not in seen_settings:
                        seen_settings.add(swappable)
                        snap_items.append((swappable, getattr(settings, swappable, None)))
                    label_lower = opts.label_lower
                    if label_lower not in new_map:
                        new_map[label_lower] = swappable
        self._swappable_map = new_map
        self._swappable_settings_snap = tuple(snap_items)
        return new_map

    def __call__(self, to_string: str) -> str | None:
        if self._swappable_map is not None and self._settings_unchanged():
            cached = self._queried.get(to_string, _SENTINEL)
            if cached is not _SENTINEL:
                self._hits += 1
                return cached  # type: ignore[return-value]
        self._misses += 1
        sw_map = self._ensure_map()
        result = sw_map.get(to_string.lower())
        self._queried[to_string] = result
        return result

    def _clear_queried_only(self) -> None:
        self._queried.clear()
        self._hits = 0
        self._misses = 0

    def _invalidate_map(self) -> None:
        self._swappable_map = None
        self._swappable_settings_snap = ()
        self._queried.clear()
        self._hits = 0
        self._misses = 0

    def cache_clear(self) -> None:
        global _GLOBAL_SWAPPABLE_GEN
        self._invalidate_map()
        if self._apps is global_apps:
            _GLOBAL_SWAPPABLE_GEN += 1

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, None, len(self._queried))


class _PerInstanceSwappableDescriptor:
    def __get__(self, instance: Apps | None, owner: type | None = None) -> Any:
        if instance is None:
            return _unbound_get_swappable_settings_name
        cache = instance.__dict__.get("_stochelo_swappable_cache")
        if cache is None:
            cache = _BoundSwappableCache(instance)
            instance.__dict__["_stochelo_swappable_cache"] = cache
        return cache


def _unbound_get_swappable_settings_name(apps_inst: Apps, to_string: str) -> str | None:
    return apps_inst.get_swappable_settings_name(to_string)


def _global_swappable_signature() -> tuple[Any, ...]:
    if not global_apps.models_ready:
        return (_GLOBAL_SWAPPABLE_GEN, getattr(settings, "AUTH_USER_MODEL", None))
    sw_cache = global_apps.__dict__.get("_stochelo_swappable_cache")
    if sw_cache is None:
        sw_cache = _BoundSwappableCache(global_apps)
        global_apps.__dict__["_stochelo_swappable_cache"] = sw_cache
    sw_map = sw_cache._ensure_map()
    return (
        _GLOBAL_SWAPPABLE_GEN,
        sw_cache._swappable_settings_snap,
        tuple(sorted(sw_map.items())) if sw_map else (),
    )


def _patched_apps_clear_cache(self: Apps) -> None:
    global _GLOBAL_SWAPPABLE_GEN
    sw_cache = self.__dict__.get("_stochelo_swappable_cache")
    if sw_cache is not None:
        sw_cache._invalidate_map()
    if self is global_apps:
        _GLOBAL_SWAPPABLE_GEN += 1
    models_cache = self.__dict__.get("_stochelo_models_cache")
    if models_cache is not None:
        models_cache.cache_clear()
    if self.ready:
        for app_config in self.app_configs.values():
            for model in app_config.get_models(include_auto_created=True):
                model._meta._expire_cache()


def _patched_state_apps_clear_cache(self: StateApps) -> None:
    sw_cache = self.__dict__.get("_stochelo_swappable_cache")
    if sw_cache is not None:
        if self.__dict__.pop("_stochelo_swappable_dirty", False):
            sw_cache._invalidate_map()
        else:
            sw_cache._clear_queried_only()
    models_cache = self.__dict__.get("_stochelo_models_cache")
    if models_cache is not None:
        models_cache.cache_clear()
    if self.ready:
        for app_config in self.app_configs.values():
            for model in app_config.get_models(include_auto_created=True):
                model._meta._expire_cache()


class _PendingModelOperation:
    """Expose the pending function to Django's lazy reference checks without a cycle."""

    __slots__ = ("apps", "func", "remaining")

    def __init__(
        self, apps: StateApps, function: Any, remaining: tuple[tuple[str, str], ...]
    ) -> None:
        self.apps = apps
        self.func = function
        self.remaining = remaining

    def __call__(self, model: type) -> None:
        self.apps.lazy_model_operation(partial(self.func, model), *self.remaining)


def _state_apps_lazy_model_operation(
    self: StateApps, function: Any, *model_keys: tuple[str, str]
) -> None:
    if (
        type(self) is not StateApps
        or Apps.lazy_model_operation is not _DJANGO_LAZY_OPERATION
    ):
        return super(StateApps, self).lazy_model_operation(function, *model_keys)
    for index, key in enumerate(model_keys):
        try:
            model = self.get_registered_model(*key)
        except LookupError:
            self._pending_operations[key].append(
                _PendingModelOperation(self, function, model_keys[index + 1 :])
            )
            return
        function = partial(function, model)
    function()


def _model_is_swappable_or_swapped(model: type) -> bool:
    opts = model._meta
    return bool(opts.swappable) or ("swapped" in opts.__dict__ and bool(opts.__dict__["swapped"]))


def _patched_state_apps_register_model(
    self: StateApps, app_label: str, model: type
) -> None:
    model_name = model._meta.model_name
    self.all_models[app_label][model_name] = model
    app_config = self.app_configs.get(app_label)
    if app_config is None:
        app_config = _OBJ_NEW(AppConfigStub)
        app_config.apps = self
        app_config.models = self.all_models[app_label]
        app_config.label = app_label
        app_config.name = app_label
        self.app_configs[app_label] = app_config
    else:
        app_config.models[model_name] = model
    if _model_is_swappable_or_swapped(model):
        self.__dict__["_stochelo_swappable_dirty"] = True
        sw_cache = self.__dict__.get("_stochelo_swappable_cache")
        if sw_cache is not None:
            sw_cache._invalidate_map()
    self.do_pending_operations(model)
    self.clear_cache()


def _patched_state_apps_unregister_model(
    self: StateApps, app_label: str, model_name: str
) -> None:
    removed = None
    try:
        removed = self.all_models[app_label].pop(model_name)
    except KeyError:
        pass
    try:
        del self.app_configs[app_label].models[model_name]
    except KeyError:
        pass
    if removed is not None and _model_is_swappable_or_swapped(removed):
        self.__dict__["_stochelo_swappable_dirty"] = True
        sw_cache = self.__dict__.get("_stochelo_swappable_cache")
        if sw_cache is not None:
            sw_cache._invalidate_map()


# ---------------------------------------------------------------------------
# 2. Ultra-fast StateApps.clone, ModelState.clone, ProjectState.clone
# ---------------------------------------------------------------------------


def _fast_state_apps_clone(self: StateApps) -> StateApps:
    if type(self) is not StateApps:
        return _ORIG["StateApps.clone"](self)
    clone = _OBJ_NEW(StateApps)
    all_models = defaultdict(dict)
    for app_label, models_dict in self.all_models.items():
        all_models[app_label] = models_dict.copy()
    app_configs: dict[str, AppConfigStub] = {}
    for app_label in self.app_configs:
        app_config = _OBJ_NEW(AppConfigStub)
        app_config.apps = clone
        app_config.models = all_models[app_label]
        app_config.label = app_label
        app_config.name = app_label
        app_configs[app_label] = app_config
    clone_dict: dict[str, Any] = {
        "real_models": self.real_models,
        "all_models": all_models,
        "app_configs": app_configs,
        "stored_app_configs": [],
        "apps_ready": True,
        "models_ready": True,
        "ready": True,
        "ready_event": None,
        "_lock": None,
        "loading": True,
        "_pending_operations": defaultdict(list),
    }
    sw_cache = self.__dict__.get("_stochelo_swappable_cache")
    if (
        sw_cache is not None
        and sw_cache._swappable_map is not None
        and not self.__dict__.get("_stochelo_swappable_dirty")
    ):
        clone_sw = _BoundSwappableCache(clone)
        clone_sw._swappable_map = sw_cache._swappable_map.copy()
        clone_sw._swappable_settings_snap = sw_cache._swappable_settings_snap
        clone_dict["_stochelo_swappable_cache"] = clone_sw
    real_by_key = self.__dict__.get("_stochelo_real_models_by_key")
    if real_by_key is not None:
        clone_dict["_stochelo_real_models_by_key"] = real_by_key
    clone.__dict__ = clone_dict
    return clone


def _fast_clone_model_state_dict(v: ModelState) -> ModelState:
    if type(v) is not ModelState:
        return v.clone()
    vd = v.__dict__
    opts = vd["options"].copy()
    if "indexes" not in opts:
        opts["indexes"] = []
    if "constraints" not in opts:
        opts["constraints"] = []
    ms = _OBJ_NEW(ModelState)
    ms.__dict__ = {
        "app_label": vd["app_label"],
        "name": vd["name"],
        "fields": vd["fields"].copy(),
        "options": opts,
        "bases": vd["bases"],
        "managers": list(vd["managers"]),
    }
    return ms


def _fast_model_state_clone(self: ModelState) -> ModelState:
    if type(self) is not ModelState:
        return _ORIG["ModelState.clone"](self)
    return _fast_clone_model_state_dict(self)


def _fast_project_state_clone(self: ProjectState) -> ProjectState:
    if type(self) is not ProjectState:
        return _ORIG["ProjectState.clone"](self)
    sd = self.__dict__
    new_models = {k: _fast_clone_model_state_dict(v) for k, v in sd["models"].items()}
    nd: dict[str, Any] = {
        "models": new_models,
        "real_apps": sd["real_apps"],
        "is_delayed": sd["is_delayed"],
        "_relations": None,
    }
    apps_obj = sd.get("apps")
    if apps_obj is not None:
        nd["apps"] = apps_obj.clone()
    else:
        cp_ref = sd.get("_stochelo_checkpoint_ref")
        if cp_ref is not None:
            nd["_stochelo_checkpoint_ref"] = cp_ref
    if sd.get("_stochelo_needs_full_flush"):
        nd["_stochelo_needs_full_flush"] = True
    if sd.get("_stochelo_flush_on_apps_access"):
        nd["_stochelo_flush_on_apps_access"] = True
    dirty = sd.get("_stochelo_dirty_models")
    if dirty is not None:
        nd["_stochelo_dirty_models"] = set(dirty) if dirty else set()
        if dirty and sd.get("_stochelo_django_reloads_only"):
            nd["_stochelo_django_reloads_only"] = True
    deferred = sd.get("_stochelo_deferred_models")
    if deferred:
        nd["_stochelo_deferred_models"] = set(deferred)
    rev_refs = sd.get("_stochelo_rev_refs")
    if rev_refs is not None:
        nd["_stochelo_rev_refs"] = rev_refs
        nd["_stochelo_rev_refs_nmodels"] = sd.get("_stochelo_rev_refs_nmodels")
        nd["_stochelo_rev_refs_shared"] = True
        sd["_stochelo_rev_refs_shared"] = True
    new_state = _OBJ_NEW(ProjectState)
    new_state.__dict__ = nd
    return new_state


# ---------------------------------------------------------------------------
# 3. Direct zero-deconstruction fast Field.clone()
# ---------------------------------------------------------------------------


def _copy_mutable_containers(val: Any) -> Any:
    t = type(val)
    if t in _IMMUTABLE_EXACT_TYPES or val is NOT_PROVIDED:
        return val
    if t is list:
        return [_copy_mutable_containers(item) for item in val]
    if t is dict:
        return {k: _copy_mutable_containers(v) for k, v in val.items()}
    if t is set:
        return {_copy_mutable_containers(item) for item in val}
    if t is tuple:
        return tuple(_copy_mutable_containers(item) for item in val)
    return val


def _build_base_field_kwargs(fdict: dict[str, Any]) -> dict[str, Any]:
    """Build Field.deconstruct() base kwargs directly from ``field.__dict__``."""
    kw: dict[str, Any] = {}
    v = fdict["_verbose_name"]
    if v is not None:
        kw["verbose_name"] = v
    v = fdict["primary_key"]
    if v is not False:
        kw["primary_key"] = v
    v = fdict["max_length"]
    if v is not None:
        kw["max_length"] = v
    v = fdict["_unique"]
    if v is not False:
        kw["unique"] = v
    v = fdict["blank"]
    if v is not False:
        kw["blank"] = v
    v = fdict["null"]
    if v is not False:
        kw["null"] = v
    v = fdict["db_index"]
    if v is not False:
        kw["db_index"] = v
    v = fdict["default"]
    if v is not NOT_PROVIDED:
        kw["default"] = v
    v = fdict["db_default"]
    if v is not NOT_PROVIDED:
        kw["db_default"] = v
    v = fdict["editable"]
    if v is not True:
        kw["editable"] = v
    v = fdict["serialize"]
    if v is not True:
        kw["serialize"] = v
    v = fdict["unique_for_date"]
    if v is not None:
        kw["unique_for_date"] = v
    v = fdict["unique_for_month"]
    if v is not None:
        kw["unique_for_month"] = v
    v = fdict["unique_for_year"]
    if v is not None:
        kw["unique_for_year"] = v
    v = fdict["_choices"]
    if v is not None:
        if isinstance(v, CallableChoiceIterator):
            kw["choices"] = v.func
        elif type(v) is list or type(v) is dict:
            kw["choices"] = _copy_mutable_containers(v)
        else:
            kw["choices"] = v
    v = fdict["help_text"]
    if v is not _EMPTY_STR:
        kw["help_text"] = v
    v = fdict["db_column"]
    if v is not None:
        kw["db_column"] = v
    v = fdict["db_comment"]
    if v is not None:
        kw["db_comment"] = v
    v = fdict["_db_tablespace"]
    if v is not None:
        kw["db_tablespace"] = v
    v = fdict["auto_created"]
    if v is not False:
        kw["auto_created"] = v
    v = fdict["_validators"]
    if v:
        kw["validators"] = list(v)
    v = fdict["_error_messages"]
    if v is not None:
        kw["error_messages"] = (
            _copy_mutable_containers(v) if type(v) is dict else v
        )
    return kw


def _clone_base_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    return cls(**_build_base_field_kwargs(fdict))


def _clone_auto_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    del kw["blank"]
    kw["primary_key"] = True
    return cls(**kw)


def _clone_char_or_text_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    db_collation = fdict["db_collation"]
    if db_collation:
        kw["db_collation"] = db_collation
    return cls(**kw)


def _clone_url_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    db_collation = fdict["db_collation"]
    if db_collation:
        kw["db_collation"] = db_collation
    if kw.get("max_length") == 200:
        del kw["max_length"]
    return cls(**kw)


def _clone_slug_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    db_collation = fdict["db_collation"]
    if db_collation:
        kw["db_collation"] = db_collation
    if kw.get("max_length") == 50:
        del kw["max_length"]
    if fdict["db_index"] is False:
        kw["db_index"] = False
    else:
        del kw["db_index"]
    allow_unicode = fdict["allow_unicode"]
    if allow_unicode is not False:
        kw["allow_unicode"] = allow_unicode
    return cls(**kw)


def _clone_decimal_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    max_digits = fdict["max_digits"]
    if max_digits is not None:
        kw["max_digits"] = max_digits
    decimal_places = fdict["decimal_places"]
    if decimal_places is not None:
        kw["decimal_places"] = decimal_places
    return cls(**kw)


def _clone_uuid_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    del kw["max_length"]
    return cls(**kw)


def _clone_date_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    auto_now = fdict["auto_now"]
    auto_now_add = fdict["auto_now_add"]
    if auto_now:
        kw["auto_now"] = True
    if auto_now_add:
        kw["auto_now_add"] = True
    if auto_now or auto_now_add:
        del kw["editable"]
        del kw["blank"]
    return cls(**kw)


def _clone_time_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    auto_now = fdict["auto_now"]
    auto_now_add = fdict["auto_now_add"]
    if auto_now is not False:
        kw["auto_now"] = auto_now
    if auto_now_add is not False:
        kw["auto_now_add"] = auto_now_add
    if auto_now or auto_now_add:
        del kw["blank"]
        del kw["editable"]
    return cls(**kw)


def _clone_binary_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    if fdict["editable"]:
        kw["editable"] = True
    else:
        del kw["editable"]
    return cls(**kw)


def _clone_generic_ip_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    unpack_ipv4 = fdict["unpack_ipv4"]
    if unpack_ipv4 is not False:
        kw["unpack_ipv4"] = unpack_ipv4
    protocol = fdict["protocol"]
    if protocol != "both":
        kw["protocol"] = protocol
    if kw.get("max_length") == fdict["max_length"]:
        del kw["max_length"]
    return cls(**kw)


def _clone_json_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    encoder = fdict["encoder"]
    if encoder is not None:
        kw["encoder"] = encoder
    decoder = fdict["decoder"]
    if decoder is not None:
        kw["decoder"] = decoder
    return cls(**kw)


def _clone_file_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    if kw.get("max_length") == 100:
        del kw["max_length"]
    kw["upload_to"] = fdict["upload_to"]
    storage = fdict.get("_storage_callable", fdict["storage"])
    if storage is not default_storage:
        kw["storage"] = storage
    return cls(**kw)


def _clone_image_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    if kw.get("max_length") == 100:
        del kw["max_length"]
    kw["upload_to"] = fdict["upload_to"]
    storage = fdict.get("_storage_callable", fdict["storage"])
    if storage is not default_storage:
        kw["storage"] = storage
    width_field = fdict["width_field"]
    if width_field:
        kw["width_field"] = width_field
    height_field = fdict["height_field"]
    if height_field:
        kw["height_field"] = height_field
    return cls(**kw)


def _populate_related_base_kwargs(
    kw: dict[str, Any], fdict: dict[str, Any], rf: Any
) -> Any:
    lct = fdict["_limit_choices_to"]
    if lct:
        kw["limit_choices_to"] = (
            _copy_mutable_containers(lct) if type(lct) is dict else lct
        )
    rn = fdict["_related_name"]
    if rn is not None:
        kw["related_name"] = rn
    rqn = fdict["_related_query_name"]
    if rqn is not None:
        kw["related_query_name"] = rqn

    rf_model = rf.model
    if isinstance(rf_model, str):
        if "." in rf_model:
            app_label, model_name = rf_model.split(".")
            to_val: Any = f"{app_label}.{model_name.lower()}"
        else:
            to_val = rf_model.lower()
        to_str = rf_model
    else:
        to_meta = rf_model._meta
        to_val = to_meta.label_lower
        to_str = to_meta.label

    if fdict.get("swappable", True):
        sw_setting = global_apps.get_swappable_settings_name(to_str)
        if sw_setting is not None:
            if hasattr(to_val, "setting_name") and to_val.setting_name != sw_setting:
                return _SENTINEL
            to_val = SettingsReference(to_val, sw_setting)
    kw["to"] = to_val
    return rf_model


def _clone_foreign_key(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    rf = fdict["remote_field"]
    rf_model = _populate_related_base_kwargs(kw, fdict, rf)
    if rf_model is _SENTINEL:
        return _ORIG["Field.clone"](self)
    kw["on_delete"] = rf.on_delete
    if rf.parent_link:
        kw["parent_link"] = rf.parent_link
    if fdict["db_index"]:
        del kw["db_index"]
    else:
        kw["db_index"] = False
    db_constraint = fdict["db_constraint"]
    if db_constraint is not True:
        kw["db_constraint"] = db_constraint
    to_meta = getattr(rf_model, "_meta", None)
    rf_fn = rf.field_name
    if rf_fn and (not to_meta or (to_meta.pk and rf_fn != to_meta.pk.name)):
        kw["to_field"] = rf_fn
    if cls is OneToOneField:
        kw.pop("unique", None)
    return cls(**kw)


def _clone_foreign_object(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    rf = fdict["remote_field"]
    rf_model = _populate_related_base_kwargs(kw, fdict, rf)
    if rf_model is _SENTINEL:
        return _ORIG["Field.clone"](self)
    kw["on_delete"] = rf.on_delete
    kw["from_fields"] = fdict["from_fields"]
    kw["to_fields"] = fdict["to_fields"]
    if rf.parent_link:
        kw["parent_link"] = rf.parent_link
    return cls(**kw)


def _clone_m2m_field(self: Field, cls: type, fdict: dict[str, Any]) -> Field:
    kw = _build_base_field_kwargs(fdict)
    rf = fdict["remote_field"]
    rf_model = _populate_related_base_kwargs(kw, fdict, rf)
    if rf_model is _SENTINEL:
        return _ORIG["Field.clone"](self)
    db_table = fdict["db_table"]
    if db_table is not None:
        kw["db_table"] = db_table
    if rf.db_constraint is not True:
        kw["db_constraint"] = rf.db_constraint
    through = getattr(rf, "through", None)
    if through is not None:
        if isinstance(through, str):
            kw["through"] = through
        elif not through._meta.auto_created:
            kw["through"] = through._meta.label
    through_fields = getattr(rf, "through_fields", None)
    if through_fields:
        kw["through_fields"] = through_fields
    return cls(**kw)


_DIRECT_CLONE_HANDLERS: dict[type, Any] = {
    models.AutoField: _clone_auto_field,
    models.BigAutoField: _clone_auto_field,
    models.SmallAutoField: _clone_auto_field,
    models.IntegerField: _clone_base_field,
    models.BigIntegerField: _clone_base_field,
    models.SmallIntegerField: _clone_base_field,
    models.PositiveIntegerField: _clone_base_field,
    models.PositiveSmallIntegerField: _clone_base_field,
    models.PositiveBigIntegerField: _clone_base_field,
    models.FloatField: _clone_base_field,
    models.BooleanField: _clone_base_field,
    models.DurationField: _clone_base_field,
    models.DecimalField: _clone_decimal_field,
    models.CharField: _clone_char_or_text_field,
    models.TextField: _clone_char_or_text_field,
    models.EmailField: _clone_char_or_text_field,
    models.URLField: _clone_url_field,
    models.SlugField: _clone_slug_field,
    models.UUIDField: _clone_uuid_field,
    models.DateField: _clone_date_field,
    models.DateTimeField: _clone_date_field,
    models.TimeField: _clone_time_field,
    models.BinaryField: _clone_binary_field,
    models.GenericIPAddressField: _clone_generic_ip_field,
    JSONField: _clone_json_field,
    FileField: _clone_file_field,
    ImageField: _clone_image_field,
    ForeignKey: _clone_foreign_key,
    OneToOneField: _clone_foreign_key,
    ForeignObject: _clone_foreign_object,
    ManyToManyField: _clone_m2m_field,
}


def _fast_field_clone(self: Field) -> Field:
    cls = type(self)
    handler = _DIRECT_CLONE_HANDLERS.get(cls)
    if handler is None:
        return _ORIG["Field.clone"](self)
    try:
        return handler(self, cls, self.__dict__)
    except KeyError:
        return _ORIG["Field.clone"](self)


# ---------------------------------------------------------------------------
# 4. Reverse-reference index for get_references / field_is_referenced
#    (never touches ProjectState._relations)
# ---------------------------------------------------------------------------


def _rev_refs_add_field(
    rev_refs: dict[tuple[str, str], dict[tuple[str, str], dict[str, Field]]],
    src_key: tuple[str, str],
    fname: str,
    field: Field,
) -> None:
    rf = getattr(field, "remote_field", None)
    if not rf:
        return
    target_key = _django_resolve_relation(rf.model, *src_key)
    by_target = rev_refs.get(target_key)
    if by_target is None:
        by_target = {}
        rev_refs[target_key] = by_target
    by_src = by_target.get(src_key)
    if by_src is None:
        by_src = {}
        by_target[src_key] = by_src
    by_src[fname] = field

    through = getattr(rf, "through", None)
    if through:
        through_key = _django_resolve_relation(through, *src_key)
        by_through = rev_refs.get(through_key)
        if by_through is None:
            by_through = {}
            rev_refs[through_key] = by_through
        by_src_t = by_through.get(src_key)
        if by_src_t is None:
            by_src_t = {}
            by_through[src_key] = by_src_t
        by_src_t[fname] = field


def _rev_refs_remove_field(
    rev_refs: dict[tuple[str, str], dict[tuple[str, str], dict[str, Field]]],
    src_key: tuple[str, str],
    fname: str,
    field: Field,
) -> None:
    rf = getattr(field, "remote_field", None)
    if not rf:
        return
    target_key = _django_resolve_relation(rf.model, *src_key)
    by_target = rev_refs.get(target_key)
    if by_target is not None:
        by_src = by_target.get(src_key)
        if by_src is not None:
            by_src.pop(fname, None)
            if not by_src:
                del by_target[src_key]
        if not by_target:
            del rev_refs[target_key]

    through = getattr(rf, "through", None)
    if through:
        through_key = _django_resolve_relation(through, *src_key)
        by_through = rev_refs.get(through_key)
        if by_through is not None:
            by_src_t = by_through.get(src_key)
            if by_src_t is not None:
                by_src_t.pop(fname, None)
                if not by_src_t:
                    del by_through[src_key]
            if not by_through:
                del rev_refs[through_key]


def _rev_refs_remove_model(
    rev_refs: dict[tuple[str, str], dict[tuple[str, str], dict[str, Field]]],
    model_key: tuple[str, str],
    model_state: ModelState,
) -> None:
    for fname, field in model_state.fields.items():
        if getattr(field, "remote_field", None):
            _rev_refs_remove_field(rev_refs, model_key, fname, field)


def _get_mutable_rev_refs(
    state: ProjectState,
) -> dict[tuple[str, str], dict[tuple[str, str], dict[str, Field]]] | None:
    sd = state.__dict__
    rev_refs = sd.get("_stochelo_rev_refs")
    if rev_refs is None:
        return None
    if sd.get("_stochelo_rev_refs_shared"):
        rev_refs = {
            target_key: {
                src_key: field_map.copy() for src_key, field_map in by_src.items()
            }
            for target_key, by_src in rev_refs.items()
        }
        sd["_stochelo_rev_refs"] = rev_refs
        sd["_stochelo_rev_refs_shared"] = False
    return rev_refs


def _get_or_build_rev_refs(
    state: ProjectState,
) -> dict[tuple[str, str], dict[tuple[str, str], dict[str, Field]]]:
    sd = state.__dict__
    rev_refs = sd.get("_stochelo_rev_refs")
    if rev_refs is not None and sd.get("_stochelo_rev_refs_nmodels") == len(state.models):
        return rev_refs
    rev_refs = {}
    for src_key, ms in state.models.items():
        for fname, field in ms.fields.items():
            if getattr(field, "remote_field", None):
                _rev_refs_add_field(rev_refs, src_key, fname, field)
    sd["_stochelo_rev_refs"] = rev_refs
    sd["_stochelo_rev_refs_nmodels"] = len(state.models)
    sd["_stochelo_rev_refs_shared"] = False
    return rev_refs


def _fast_get_references(state: Any, model_tuple: tuple[str, str], field_tuple: tuple[Any, ...] = ()):
    if not isinstance(state, ProjectState):
        yield from _ORIG["utils.get_references"](state, model_tuple, field_tuple)
        return
    rev_refs = _get_or_build_rev_refs(state)
    incoming = rev_refs.get(model_tuple)
    if not incoming:
        return
    # Snapshot candidates because callers such as rename_model mutate fields during iteration.
    candidates: list[tuple[tuple[str, str], str, Field]] = []
    for src_key, field_map in list(incoming.items()):
        for fname, field in list(field_map.items()):
            candidates.append((src_key, fname, field))
    models_dict = state.models
    for src_key, fname, field in candidates:
        model_state = models_dict.get(src_key)
        if model_state is None:
            continue
        cur_field = model_state.fields.get(fname)
        if cur_field is None:
            continue
        reference = _django_field_references(
            src_key, cur_field, model_tuple, *field_tuple
        )
        if reference:
            yield model_state, fname, cur_field, reference


def _fast_field_is_referenced(
    state: Any, model_tuple: tuple[str, str], field_tuple: tuple[Any, ...]
) -> bool:
    return next(_fast_get_references(state, model_tuple, field_tuple), None) is not None


def _model_has_incoming_refs(state: ProjectState, model_key: tuple[str, str]) -> bool:
    rev_refs = _get_or_build_rev_refs(state)
    incoming = rev_refs.get(model_key)
    if not incoming:
        return False
    for src_key, field_map in incoming.items():
        if src_key != model_key and field_map:
            return True
    return False


# ---------------------------------------------------------------------------
# 5. Deterministic ProjectState Prefix-Checkpoint Cache & Lazy StateApps
# ---------------------------------------------------------------------------


class _CheckpointEntry:
    __slots__ = (
        "key",
        "prefix_len",
        "env_key",
        "real_apps",
        "models_template",
        "template_apps",
        "strong_refs",
        "weak_models",
    )

    def __init__(
        self,
        key: Any,
        prefix_len: int,
        env_key: Any,
        real_apps: frozenset[str],
        models_template: dict[tuple[str, str], ModelState],
        strong_refs: tuple[Any, ...],
        weak_models: tuple[weakref.ref[Any], ...],
        template_apps: StateApps | None = None,
    ) -> None:
        self.key = key
        self.prefix_len = prefix_len
        self.env_key = env_key
        self.real_apps = real_apps
        self.models_template = models_template
        self.template_apps = template_apps
        self.strong_refs = strong_refs
        self.weak_models = weak_models

    def weak_refs_alive(self) -> bool:
        for ref in self.weak_models:
            if ref() is None:
                return False
        return True


def _is_pure_operation(op: Any) -> bool:
    op_type = type(op)
    if op_type in _PURE_LEAF_OP_TYPES:
        return True
    if op_type is RunSQL or op_type is SeparateDatabaseAndState:
        state_ops = op.state_operations
        if not isinstance(state_ops, (list, tuple)):
            return False
        return all(_is_pure_operation(sub_op) for sub_op in state_ops)
    return False


def _migration_step_key(migration: Any) -> tuple[Any, Any]:
    mig_cls = type(migration)
    orig_mutate = _ORIG.get("Migration.mutate_state", Migration.mutate_state)
    if mig_cls.mutate_state is not orig_mutate:
        return None, None
    ops = migration.operations
    if not isinstance(ops, (list, tuple)):
        return None, None
    op_ids: list[int] = []
    for op in ops:
        if not _is_pure_operation(op):
            return None, None
        op_ids.append(id(op))
    step_key = (migration.app_label, migration.name, id(mig_cls), tuple(op_ids))
    strong_ref = (mig_cls, tuple(ops))
    return step_key, strong_ref


def _build_env_key(
    real_apps: set[str] | frozenset[str] | None,
) -> tuple[Any, tuple[weakref.ref[Any], ...]] | None:
    real_apps_sorted = tuple(sorted(real_apps)) if real_apps else ()
    real_models_sig: list[tuple[str, tuple[tuple[str, int], ...]]] = []
    weak_refs: list[weakref.ref[Any]] = []
    for app_label in real_apps_sorted:
        app_config = global_apps.app_configs.get(app_label)
        if app_config is None:
            return None
        models_list = list(app_config.get_models())
        real_models_sig.append(
            (app_label, tuple((m._meta.label_lower, id(m)) for m in models_list))
        )
        for m in models_list:
            weak_refs.append(weakref.ref(m))
    env_key = (
        _CACHE_GENERATION,
        real_apps_sorted,
        tuple(real_models_sig),
        getattr(settings, "AUTH_USER_MODEL", None),
        getattr(settings, "DEFAULT_AUTO_FIELD", None),
        _global_swappable_signature(),
    )
    return env_key, tuple(weak_refs)


def _checkpoint_put(entry: _CheckpointEntry) -> None:
    with _CACHE_LOCK:
        key = entry.key
        if key in _CHECKPOINTS:
            old = _CHECKPOINTS.pop(key)
            _CHECKPOINT_LENGTHS[old.prefix_len] -= 1
            if _CHECKPOINT_LENGTHS[old.prefix_len] <= 0:
                _CHECKPOINT_LENGTHS.pop(old.prefix_len, None)
        _CHECKPOINTS[key] = entry
        _CHECKPOINT_LENGTHS[entry.prefix_len] += 1
        while len(_CHECKPOINTS) > _CHECKPOINT_MAX_SIZE:
            _, evicted = _CHECKPOINTS.popitem(last=False)
            _CHECKPOINT_LENGTHS[evicted.prefix_len] -= 1
            if _CHECKPOINT_LENGTHS[evicted.prefix_len] <= 0:
                _CHECKPOINT_LENGTHS.pop(evicted.prefix_len, None)


def _checkpoint_get(key: Any) -> _CheckpointEntry | None:
    with _CACHE_LOCK:
        entry = _CHECKPOINTS.get(key)
        if entry is None:
            return None
        if not entry.weak_refs_alive():
            _CHECKPOINTS.pop(key, None)
            _CHECKPOINT_LENGTHS[entry.prefix_len] -= 1
            if _CHECKPOINT_LENGTHS[entry.prefix_len] <= 0:
                _CHECKPOINT_LENGTHS.pop(entry.prefix_len, None)
            return None
        _CHECKPOINTS.move_to_end(key)
        return entry


def _clone_state_from_checkpoint(entry: _CheckpointEntry) -> ProjectState:
    new_models = {
        k: _fast_clone_model_state_dict(v) for k, v in entry.models_template.items()
    }
    state = _OBJ_NEW(ProjectState)
    state.__dict__ = {
        "models": new_models,
        "real_apps": set(entry.real_apps),
        "is_delayed": False,
        "_relations": None,
        "_stochelo_checkpoint_ref": entry,
    }
    return state


def _make_models_template(models_dict: dict[tuple[str, str], ModelState]) -> dict[tuple[str, str], ModelState]:
    return {k: _fast_clone_model_state_dict(v) for k, v in models_dict.items()}


def _state_matches_checkpoint(state: ProjectState, entry: _CheckpointEntry) -> bool:
    if state.real_apps != entry.real_apps:
        return False
    cur_models = state.models
    tmpl_models = entry.models_template
    if len(cur_models) != len(tmpl_models):
        return False
    for k, tmpl_ms in tmpl_models.items():
        cur_ms = cur_models.get(k)
        if cur_ms is None:
            return False
        if cur_ms.name != tmpl_ms.name or cur_ms.app_label != tmpl_ms.app_label:
            return False
        if cur_ms.bases != tmpl_ms.bases or cur_ms.managers != tmpl_ms.managers:
            return False
        cur_fields = cur_ms.fields
        tmpl_fields = tmpl_ms.fields
        if len(cur_fields) != len(tmpl_fields):
            return False
        if cur_fields.keys() != tmpl_fields.keys():
            return False
        for fk, f_tmpl in tmpl_fields.items():
            if cur_fields[fk] is not f_tmpl:
                return False
        if cur_ms.options != tmpl_ms.options:
            return False
    return True


def _replay_migrations_with_checkpoints(
    migrations_seq: list[Migration],
    real_apps: set[str] | frozenset[str] | None,
) -> ProjectState:
    real_apps_set = set(real_apps) if real_apps else set()
    if not migrations_seq:
        return ProjectState(real_apps=real_apps_set)

    env_res = _build_env_key(real_apps_set)
    if env_res is None:
        state = ProjectState(real_apps=real_apps_set)
        for mig in migrations_seq:
            state = mig.mutate_state(state, preserve=False)
        return state

    env_key, weak_models = env_res
    step_keys: list[Any] = []
    strong_refs: list[Any] = []
    for mig in migrations_seq:
        sk, sr = _migration_step_key(mig)
        if sk is None:
            break
        step_keys.append(sk)
        strong_refs.append(sr)

    pure_len = len(step_keys)
    start_idx = 0
    state: ProjectState | None = None
    matched_entry: _CheckpointEntry | None = None

    if pure_len > 0:
        full_prefix = tuple(step_keys)
        with _CACHE_LOCK:
            candidate_lens = sorted(
                (L for L in _CHECKPOINT_LENGTHS if L <= pure_len), reverse=True
            )
        for cand_len in candidate_lens:
            prefix_slice = full_prefix if cand_len == pure_len else full_prefix[:cand_len]
            entry = _checkpoint_get((env_key, prefix_slice))
            if entry is not None:
                matched_entry = entry
                start_idx = cand_len
                state = _clone_state_from_checkpoint(entry)
                break

    if state is None:
        state = ProjectState(real_apps=real_apps_set)

    # Replay remaining pure prefix, saving immutable templates at stride + final pure target.
    if start_idx < pure_len:
        state.__dict__.pop("_stochelo_checkpoint_ref", None)
        full_prefix = tuple(step_keys)
        real_apps_frozen = frozenset(real_apps_set)
        final_entry: _CheckpointEntry | None = None
        for idx in range(start_idx, pure_len):
            state = migrations_seq[idx].mutate_state(state, preserve=False)
            step_num = idx + 1
            if step_num == pure_len or (step_num % _CHECKPOINT_STRIDE == 0):
                prefix_slice = (
                    full_prefix if step_num == pure_len else full_prefix[:step_num]
                )
                entry = _CheckpointEntry(
                    key=(env_key, prefix_slice),
                    prefix_len=step_num,
                    env_key=env_key,
                    real_apps=real_apps_frozen,
                    models_template=_make_models_template(state.models),
                    strong_refs=tuple(strong_refs[:step_num]),
                    weak_models=weak_models,
                    template_apps=None,
                )
                _checkpoint_put(entry)
                if step_num == pure_len:
                    final_entry = entry
        if final_entry is not None and pure_len == len(migrations_seq):
            state.__dict__["_stochelo_checkpoint_ref"] = final_entry
    elif matched_entry is not None and pure_len < len(migrations_seq):
        state.__dict__.pop("_stochelo_checkpoint_ref", None)

    # Replay any trailing impure migrations without caching.
    for idx in range(pure_len, len(migrations_seq)):
        state = migrations_seq[idx].mutate_state(state, preserve=False)

    return state


class _CachedProjectStateApps:
    """Drop-in replacement for ProjectState.apps cached_property with checkpoint reuse."""

    def __get__(self, instance: ProjectState | None, owner: type | None = None) -> Any:
        if instance is None:
            return self
        sd = instance.__dict__
        existing = sd.get("apps")
        if existing is not None:
            if "_stochelo_flush_on_apps_access" in sd:
                sd.pop("_stochelo_flush_on_apps_access", None)
                _flush_surgical_state(instance, render_now=True)
                return sd["apps"]
            return existing

        if "_stochelo_cleared_apps" in sd:
            sd["apps"] = sd.pop("_stochelo_cleared_apps")
            _flush_surgical_state(instance, render_now=True)
            return sd["apps"]

        cp_entry: _CheckpointEntry | None = sd.get("_stochelo_checkpoint_ref")
        if cp_entry is not None:
            env_res = _build_env_key(instance.real_apps)
            if (
                env_res is not None
                and env_res[0] == cp_entry.env_key
                and cp_entry.weak_refs_alive()
                and _state_matches_checkpoint(instance, cp_entry)
            ):
                tmpl_apps = cp_entry.template_apps
                if tmpl_apps is not None:
                    apps_obj = tmpl_apps.clone()
                    sd["apps"] = apps_obj
                    instance.is_delayed = False
                    sd["_stochelo_dirty_models"] = set()
                    sd.pop("_stochelo_deferred_models", None)
                    sd.pop("_stochelo_needs_full_flush", None)
                    return apps_obj
                apps_obj = StateApps(instance.real_apps, instance.models)
                cp_entry.template_apps = apps_obj.clone()
                sd["apps"] = apps_obj
                instance.is_delayed = False
                sd["_stochelo_dirty_models"] = set()
                sd.pop("_stochelo_deferred_models", None)
                sd.pop("_stochelo_needs_full_flush", None)
                return apps_obj
            sd.pop("_stochelo_checkpoint_ref", None)

        apps_obj = StateApps(instance.real_apps, instance.models)
        sd["apps"] = apps_obj
        instance.is_delayed = False
        sd["_stochelo_dirty_models"] = set()
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)
        return apps_obj

    def __set__(self, instance: ProjectState, value: Any) -> None:
        sd = instance.__dict__
        sd["apps"] = value
        sd.pop("_stochelo_cleared_apps", None)
        sd.pop("_stochelo_flush_on_apps_access", None)
        sd.pop("_stochelo_dirty_models", None)
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)

    def __delete__(self, instance: ProjectState) -> None:
        sd = instance.__dict__
        if "apps" not in sd:
            raise AttributeError(
                f"'{type(instance).__name__}' object has no attribute 'apps'"
            )
        del sd["apps"]
        sd.pop("_stochelo_flush_on_apps_access", None)
        sd.pop("_stochelo_dirty_models", None)
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)


def _patched_make_state(
    self: MigrationGraph,
    nodes: Any = None,
    at_end: bool = True,
    real_apps: set[str] | None = None,
) -> ProjectState:
    if nodes is None:
        nodes = list(self.leaf_nodes())
    if not nodes:
        return ProjectState()
    if not isinstance(nodes[0], tuple):
        nodes = [nodes]
    plan = self._generate_plan(nodes, at_end)
    migrations_seq = [self.nodes[node] for node in plan]
    return _replay_migrations_with_checkpoints(migrations_seq, real_apps)


def _patched_create_project_state(
    self: MigrationExecutor, with_applied_migrations: bool = False
) -> ProjectState:
    if not with_applied_migrations:
        return ProjectState(real_apps=self.loader.unmigrated_apps)
    full_plan = self.migration_plan(
        self.loader.graph.leaf_nodes(), clean_start=True
    )
    applied_migrations = {
        self.loader.graph.nodes[key]
        for key in self.loader.applied_migrations
        if key in self.loader.graph.nodes
    }
    applied_seq = [
        migration for migration, _ in full_plan if migration in applied_migrations
    ]
    return _replay_migrations_with_checkpoints(applied_seq, self.loader.unmigrated_apps)


# ---------------------------------------------------------------------------
# 6. ProjectState mutator wrappers (checkpoint invalidation + rev_refs sync
#    + skip unused field_is_referenced when apps is unrendered)
# ---------------------------------------------------------------------------


def _invalidate_state_checkpoint(state: ProjectState) -> None:
    state.__dict__.pop("_stochelo_checkpoint_ref", None)
    state.__dict__.pop("_stochelo_cleared_apps", None)


def _patched_ps_add_model(self: ProjectState, model_state: ModelState) -> None:
    _invalidate_state_checkpoint(self)
    has_rev_refs = "_stochelo_rev_refs" in self.__dict__
    _ORIG["ProjectState.add_model"](self, model_state)
    if has_rev_refs:
        model_key = (model_state.app_label, model_state.name_lower)
        rel_fields = [
            (fname, field)
            for fname, field in model_state.fields.items()
            if getattr(field, "remote_field", None)
        ]
        if rel_fields:
            rev_refs = _get_mutable_rev_refs(self)
            assert rev_refs is not None
            for fname, field in rel_fields:
                _rev_refs_add_field(rev_refs, model_key, fname, field)
        self.__dict__["_stochelo_rev_refs_nmodels"] = len(self.models)


def _mark_dirty_model(
    state: ProjectState, model_key: tuple[str, str], *, django_reload: bool = False
) -> None:
    """Only Django's own delayed reloads can safely span further field operations."""
    sd = state.__dict__
    dirty = sd.get("_stochelo_dirty_models")
    if dirty is None:
        dirty = set()
        sd["_stochelo_dirty_models"] = dirty
    if not dirty or not django_reload:
        sd["_stochelo_django_reloads_only"] = django_reload
    dirty.add(model_key)


def _patched_ps_remove_model(
    self: ProjectState, app_label: str, model_name: str
) -> None:
    _invalidate_state_checkpoint(self)
    sd = self.__dict__
    has_rev_refs = "_stochelo_rev_refs" in sd
    has_apps = "apps" in sd
    model_key = (app_label, model_name)
    old_ms = self.models.get(model_key) if (has_rev_refs or has_apps) else None
    _ORIG["ProjectState.remove_model"](self, app_label, model_name)
    if old_ms is not None:
        if has_apps:
            for field in old_ms.fields.values():
                rf = getattr(field, "remote_field", None)
                if rf is not None:
                    rel_model = rf.model
                    if rel_model != RECURSIVE_RELATIONSHIP_CONSTANT:
                        tkey = _django_resolve_relation(rel_model, app_label, model_name)
                        if tkey != model_key:
                            _mark_dirty_model(self, tkey)
                    through = getattr(rf, "through", None)
                    if through and through != RECURSIVE_RELATIONSHIP_CONSTANT:
                        thkey = _django_resolve_relation(through, app_label, model_name)
                        if thkey != model_key:
                            _mark_dirty_model(self, thkey)
        if has_rev_refs:
            if any(getattr(f, "remote_field", None) for f in old_ms.fields.values()):
                rev_refs = _get_mutable_rev_refs(self)
                assert rev_refs is not None
                _rev_refs_remove_model(rev_refs, model_key, old_ms)
            sd["_stochelo_rev_refs_nmodels"] = len(self.models)


def _patched_ps_rename_model(
    self: ProjectState, app_label: str, old_name: str, new_name: str
) -> None:
    _invalidate_state_checkpoint(self)
    _ORIG["ProjectState.rename_model"](self, app_label, old_name, new_name)
    self.__dict__.pop("_stochelo_rev_refs", None)
    self.__dict__.pop("_stochelo_rev_refs_shared", None)


def _patched_ps_add_field(
    self: ProjectState,
    app_label: str,
    model_name: str,
    name: str,
    field: Field,
    preserve_default: bool,
) -> None:
    _invalidate_state_checkpoint(self)
    has_rev_refs = "_stochelo_rev_refs" in self.__dict__
    _ORIG["ProjectState.add_field"](
        self, app_label, model_name, name, field, preserve_default
    )
    if has_rev_refs:
        model_key = (app_label, model_name)
        stored_field = self.models[model_key].fields[name]
        if getattr(stored_field, "remote_field", None):
            rev_refs = _get_mutable_rev_refs(self)
            assert rev_refs is not None
            _rev_refs_add_field(rev_refs, model_key, name, stored_field)


def _patched_ps_remove_field(
    self: ProjectState, app_label: str, model_name: str, name: str
) -> None:
    _invalidate_state_checkpoint(self)
    has_rev_refs = "_stochelo_rev_refs" in self.__dict__
    model_key = (app_label, model_name)
    old_field = (
        self.models[model_key].fields.get(name)
        if has_rev_refs and model_key in self.models
        else None
    )
    _ORIG["ProjectState.remove_field"](self, app_label, model_name, name)
    if has_rev_refs and old_field is not None:
        if getattr(old_field, "remote_field", None):
            rev_refs = _get_mutable_rev_refs(self)
            assert rev_refs is not None
            _rev_refs_remove_field(rev_refs, model_key, name, old_field)


def _patched_ps_alter_field(
    self: ProjectState,
    app_label: str,
    model_name: str,
    name: str,
    field: Field,
    preserve_default: bool,
) -> None:
    _invalidate_state_checkpoint(self)
    if not preserve_default:
        field = field.clone()
        field.default = NOT_PROVIDED
    model_key = (app_label, model_name)
    fields = self.models[model_key].fields
    has_rev_refs = "_stochelo_rev_refs" in self.__dict__
    old_field = fields[name] if (has_rev_refs or self._relations is not None) else None
    if self._relations is not None:
        old_field = fields.pop(name)
        if old_field.is_relation:
            self.resolve_model_field_relations(model_key, name, old_field)
        fields[name] = field
        if field.is_relation:
            self.resolve_model_field_relations(model_key, name, field)
    else:
        fields[name] = field
    if has_rev_refs:
        old_is_rel = old_field is not None and getattr(old_field, "remote_field", None)
        new_is_rel = getattr(field, "remote_field", None)
        if old_is_rel or new_is_rel:
            rev_refs = _get_mutable_rev_refs(self)
            assert rev_refs is not None
            if old_is_rel:
                assert old_field is not None
                _rev_refs_remove_field(rev_refs, model_key, name, old_field)
            if new_is_rel:
                _rev_refs_add_field(rev_refs, model_key, name, field)
    # Only compute field_is_referenced when apps is materialized; reload_model is a no-op otherwise.
    if "apps" in self.__dict__:
        delay = not field.is_relation and not _fast_field_is_referenced(
            self, model_key, (name, field)
        )
        self.reload_model(*model_key, delay=delay)


def _patched_ps_rename_field(
    self: ProjectState,
    app_label: str,
    model_name: str,
    old_name: str,
    new_name: str,
) -> None:
    _invalidate_state_checkpoint(self)
    _ORIG["ProjectState.rename_field"](self, app_label, model_name, old_name, new_name)
    self.__dict__.pop("_stochelo_rev_refs", None)
    self.__dict__.pop("_stochelo_rev_refs_shared", None)


def _patched_ps_reload_model(
    self: ProjectState, app_label: str, model_name: str, delay: bool = False
) -> None:
    self.__dict__.pop("_stochelo_cleared_apps", None)
    if "apps" in self.__dict__:
        if delay:
            _mark_dirty_model(self, (app_label, model_name), django_reload=True)
        _ORIG["ProjectState.reload_model"](self, app_label, model_name, delay=delay)


def _track_delayed_reloads(
    state: ProjectState, models: Iterable[tuple[str, str]]
) -> Iterator[tuple[str, str]]:
    for app_label, model_name in models:
        key = (app_label, model_name)
        _mark_dirty_model(state, key, django_reload=True)
        yield key


def _patched_ps_reload_models(
    self: ProjectState, models: Iterable[tuple[str, str]], delay: bool = True
) -> None:
    self.__dict__.pop("_stochelo_cleared_apps", None)
    if "apps" in self.__dict__:
        if delay:
            models = _track_delayed_reloads(self, models)
        _ORIG["ProjectState.reload_models"](self, models, delay=delay)


def _patched_ps_clear_delayed_apps_cache(self: ProjectState) -> None:
    """Keep the cleared registry available only for an immediate read.

    SQLite orders rebuilt columns by field creation time. A state mutation or
    clone before the next read must see an unrendered registry, as in Django.
    """
    sd = self.__dict__
    if self.is_delayed and "apps" in sd:
        sd["_stochelo_cleared_apps"] = sd.pop("apps")
        sd.pop("_stochelo_flush_on_apps_access", None)
        return
    if "_stochelo_cleared_apps" in sd:
        return
    if "apps" not in sd:
        sd.pop("_stochelo_dirty_models", None)
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)
        return
    if (
        sd.get("_stochelo_dirty_models")
        or sd.get("_stochelo_deferred_models")
        or sd.get("_stochelo_needs_full_flush")
    ):
        _flush_surgical_state(self, render_now=True)


def _make_checkpoint_invalidating_wrapper(orig_key: str):
    def _wrapped(self: ProjectState, *args: Any, **kwargs: Any) -> Any:
        _invalidate_state_checkpoint(self)
        return _ORIG[orig_key](self, *args, **kwargs)

    return _wrapped


# ---------------------------------------------------------------------------
# 7. Surgical single-model rendering + Migration.apply / unapply / executor
# ---------------------------------------------------------------------------


def _patched_foreign_object_contribute_to_related_class(
    self: ForeignObject, cls: type, related: Any
) -> None:
    preserve = _SURGICAL_STATE.preserve_targets
    if (
        preserve is not None
        and cls is not self.model
        and getattr(self.model._meta, "apps", None) is preserve
    ):
        return
    _ORIG["ForeignObject.contribute_to_related_class"](self, cls, related)


def _patched_m2m_contribute_to_related_class(
    self: ManyToManyField, cls: type, related: Any
) -> None:
    preserve = _SURGICAL_STATE.preserve_targets
    if (
        preserve is not None
        and cls is not self.model
        and getattr(self.model._meta, "apps", None) is preserve
    ):
        self.m2m_column_name = partial(self._get_m2m_attr, related, "column")
        self.m2m_reverse_name = partial(self._get_m2m_reverse_attr, related, "column")
        self.m2m_field_name = partial(self._get_m2m_attr, related, "name")
        self.m2m_reverse_field_name = partial(
            self._get_m2m_reverse_attr, related, "name"
        )
        get_m2m_rel = partial(self._get_m2m_attr, related, "remote_field")
        self.m2m_target_field_name = lambda: get_m2m_rel().field_name
        get_m2m_reverse_rel = partial(
            self._get_m2m_reverse_attr, related, "remote_field"
        )
        self.m2m_reverse_target_field_name = lambda: get_m2m_reverse_rel().field_name
        return
    _ORIG["ManyToManyField.contribute_to_related_class"](self, cls, related)


def _is_standard_postgres_editor(schema_editor: Any) -> bool:
    if getattr(getattr(schema_editor, "connection", None), "vendor", None) != "postgresql":
        return False

    from django.db.backends.postgresql.schema import DatabaseSchemaEditor

    return type(schema_editor) is DatabaseSchemaEditor and vars(schema_editor).keys().isdisjoint(
        ("add_field", "alter_field", "remove_field")
    )


def _is_builtin_scalar(field: Field | None) -> bool:
    return field is not None and type(field) in _DIRECT_CLONE_HANDLERS and not field.is_relation


def _old_model_eligible_for_surgical_render(
    old_model: type, *, allow_auto_through: bool = False
) -> bool:
    """PostgreSQL can edit scalar columns without rebuilding the table or its join tables."""
    opts = old_model._meta
    if opts.proxy or opts.abstract or opts.swappable or opts.swapped:
        return False
    if old_model.__subclasses__():
        return False
    for m2m in opts.local_many_to_many:
        through = getattr(m2m.remote_field, "through", None)
        if through is not None and not isinstance(through, str) and through._meta.auto_created:
            if not allow_auto_through or type(m2m) is not ManyToManyField or router.routers:
                return False
            if through._meta.auto_created is not old_model:
                return False
    return True


def _surgical_render_single_model(
    state: ProjectState, model_key: tuple[str, str]
) -> bool:
    """Re-render only ``model_key`` in ``state.apps`` without touching unrelated models.

    Returns ``True`` on success, or ``False`` if unexpected pending lazy
    references appeared (in which case callers should perform a full flush).
    """
    state_apps: StateApps = state.__dict__["apps"]
    app_label, model_name = model_key
    model_state = state.models[model_key]

    state_apps.unregister_model(app_label, model_name)
    if app_label not in state_apps.app_configs:
        app_config = _OBJ_NEW(AppConfigStub)
        app_config.apps = state_apps
        app_config.models = state_apps.all_models[app_label]
        app_config.label = app_label
        app_config.name = app_label
        state_apps.app_configs[app_label] = app_config

    ready = state_apps.ready
    state_apps.ready = False
    prev_preserve = _SURGICAL_STATE.preserve_targets
    _SURGICAL_STATE.preserve_targets = state_apps
    try:
        model_state.render(state_apps)
    finally:
        _SURGICAL_STATE.preserve_targets = prev_preserve
        state_apps.ready = ready

    models_cache = state_apps.__dict__.get("_stochelo_models_cache")
    if models_cache is not None:
        models_cache.cache_clear()

    if state_apps._pending_operations:
        return False
    state.is_delayed = True
    _mark_dirty_model(state, model_key)
    return True


def _get_real_models_by_key(state_apps: StateApps) -> dict[tuple[str, str], ModelState]:
    sd = state_apps.__dict__
    by_key = sd.get("_stochelo_real_models_by_key")
    if by_key is None:
        by_key = {
            (ms.app_label, ms.name_lower): ms for ms in state_apps.real_models
        }
        sd["_stochelo_real_models_by_key"] = by_key
    return by_key


def _resolve_base_key(base: Any, app_label: str) -> tuple[str, str] | None:
    if isinstance(base, str):
        if "." in base:
            b_app, b_name = base.split(".", 1)
            return b_app, b_name.lower()
        return app_label, base.lower()
    if isinstance(base, type) and issubclass(base, models.Model) and base is not models.Model:
        return base._meta.app_label, base._meta.model_name
    return None


def _compute_dirty_closure(
    state: ProjectState,
    state_apps: StateApps,
    seeds: set[tuple[str, str]],
) -> set[tuple[str, str]] | None:
    """Compute the full connected component of models related to ``seeds``.

    Traverses both the currently rendered ``state_apps`` graph and the target
    ``state.models`` graph across forward/reverse relations, M2M through models,
    inheritance bases/subclasses, proxy concrete models, and swapped targets.
    Returns ``None`` to request a full ``StateApps`` rebuild if an unsupported
    edge is encountered.
    """
    rev_refs = _get_or_build_rev_refs(state)
    all_models = state_apps.all_models
    state_models = state.models

    # Index concrete/proxy inheritance edges (usually a small fraction of models).
    base_to_children: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for mkey, ms in state_models.items():
        bases = ms.bases
        if bases == (models.Model,):
            continue
        for base in bases:
            bkey = _resolve_base_key(base, mkey[0])
            if bkey is not None:
                children = base_to_children.get(bkey)
                if children is None:
                    base_to_children[bkey] = [mkey]
                else:
                    children.append(mkey)
    for ms in state_apps.real_models:
        bases = ms.bases
        if bases == (models.Model,):
            continue
        mkey = (ms.app_label, ms.name_lower)
        for base in bases:
            bkey = _resolve_base_key(base, mkey[0])
            if bkey is not None:
                children = base_to_children.get(bkey)
                if children is None:
                    base_to_children[bkey] = [mkey]
                else:
                    children.append(mkey)

    seen: set[tuple[str, str]] = set(seeds)
    queue: list[tuple[str, str]] = list(seeds)

    def _enqueue(key: tuple[str, str]) -> None:
        if key not in seen:
            seen.add(key)
            queue.append(key)

    while queue:
        mkey = queue.pop()
        app_label, model_name = mkey

        # 1. Edges from the currently rendered model class in state_apps.
        app_dict = all_models.get(app_label)
        old_model = app_dict.get(model_name) if app_dict is not None else None
        if old_model is not None:
            opts = old_model._meta
            for sub in old_model.__subclasses__():
                if (
                    issubclass(sub, models.Model)
                    and getattr(sub._meta, "apps", None) is state_apps
                ):
                    _enqueue((sub._meta.app_label, sub._meta.model_name))
            for parent in opts.parents:
                _enqueue((parent._meta.app_label, parent._meta.model_name))
            if opts.proxy:
                cm = opts.concrete_model
                if cm is not None and cm is not old_model:
                    _enqueue((cm._meta.app_label, cm._meta.model_name))
            swapped = opts.swapped
            if swapped:
                _enqueue(make_model_tuple(swapped))
            for f in opts.local_fields:
                if f.is_relation:
                    rm = f.related_model
                    if rm is not None and not isinstance(rm, str):
                        _enqueue((rm._meta.app_label, rm._meta.model_name))
            for f in opts.local_many_to_many:
                rm = f.related_model
                if rm is not None and not isinstance(rm, str):
                    _enqueue((rm._meta.app_label, rm._meta.model_name))
                through = getattr(f.remote_field, "through", None)
                if through is not None and not isinstance(through, str):
                    _enqueue((through._meta.app_label, through._meta.model_name))
            for f in opts.private_fields:
                if getattr(f, "is_relation", False):
                    rm = getattr(f, "related_model", None)
                    if rm is not None and not isinstance(rm, str):
                        _enqueue((rm._meta.app_label, rm._meta.model_name))

        # 2. Edges from the target ModelState in state.models.
        ms = state_models.get(mkey)
        if ms is not None:
            bases = ms.bases
            if bases != (models.Model,):
                for base in bases:
                    bkey = _resolve_base_key(base, app_label)
                    if bkey is not None:
                        _enqueue(bkey)
            for field in ms.fields.values():
                rf = getattr(field, "remote_field", None)
                if rf is None:
                    continue
                rel_model = rf.model
                if rel_model != RECURSIVE_RELATIONSHIP_CONSTANT:
                    if not (isinstance(rel_model, str) or hasattr(rel_model, "_meta")):
                        return None
                    _enqueue(_django_resolve_relation(rel_model, app_label, model_name))
                through = getattr(rf, "through", None)
                if through and through != RECURSIVE_RELATIONSHIP_CONSTANT:
                    if not (isinstance(through, str) or hasattr(through, "_meta")):
                        return None
                    _enqueue(_django_resolve_relation(through, app_label, model_name))

        # 3. Incoming relations from state.models via reverse-reference index.
        incoming = rev_refs.get(mkey)
        if incoming:
            for src_key in incoming:
                _enqueue(src_key)

        # 4. Subclasses in state.models and state_apps.real_models.
        children = base_to_children.get(mkey)
        if children:
            for child_key in children:
                _enqueue(child_key)

    return seen


def _flush_full_rebuild(state: ProjectState, *, render_now: bool) -> None:
    sd = state.__dict__
    sd.pop("apps", None)
    sd.pop("_stochelo_checkpoint_ref", None)
    sd.pop("_stochelo_dirty_models", None)
    sd.pop("_stochelo_deferred_models", None)
    sd.pop("_stochelo_needs_full_flush", None)
    sd.pop("_stochelo_flush_on_apps_access", None)
    if render_now:
        _ = state.apps


def _flush_surgical_state(state: ProjectState, *, render_now: bool = True) -> None:
    """Incrementally reconcile any surgical, deferred, or delayed models in ``state.apps``.

    When ``state.apps`` is already materialized and the dirty set is known,
    only the connected component of dirty models is unregistered and re-rendered
    instead of reconstructing the entire ``StateApps`` registry from scratch.
    """
    sd = state.__dict__
    sd.pop("_stochelo_flush_on_apps_access", None)
    if "apps" not in sd:
        sd.pop("_stochelo_dirty_models", None)
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)
        return

    needs_full = sd.pop("_stochelo_needs_full_flush", False)
    dirty = sd.get("_stochelo_dirty_models")
    deferred = sd.get("_stochelo_deferred_models")

    if needs_full:
        _flush_full_rebuild(state, render_now=render_now)
        return

    has_dirty = bool(dirty)
    has_deferred = bool(deferred)
    if not has_dirty and not has_deferred:
        if state.is_delayed:
            # Delay was set outside tracked mutators: fall back safely.
            _flush_full_rebuild(state, render_now=render_now)
        return

    seeds: set[tuple[str, str]] = set()
    if has_dirty:
        assert dirty is not None
        seeds.update(dirty)
    if has_deferred:
        assert deferred is not None
        seeds.update(deferred)

    state_apps: StateApps = sd["apps"]
    closure = _compute_dirty_closure(state, state_apps, seeds)
    if closure is None:
        _flush_full_rebuild(state, render_now=render_now)
        return

    states_to_render: list[ModelState] = []
    if state_apps.real_models:
        real_by_key = _get_real_models_by_key(state_apps)
        for mkey in closure:
            rms = real_by_key.get(mkey)
            if rms is not None:
                states_to_render.append(rms)
    state_models = state.models
    for mkey in closure:
        ms = state_models.get(mkey)
        if ms is not None:
            states_to_render.append(ms)

    with state_apps.bulk_update():
        for rel_app_label, rel_model_name in closure:
            state_apps.unregister_model(rel_app_label, rel_model_name)
        state_apps.render_multiple(states_to_render)

    if state_apps._pending_operations:
        _flush_full_rebuild(state, render_now=render_now)
        return

    state.is_delayed = False
    sd["_stochelo_dirty_models"] = set()
    sd.pop("_stochelo_deferred_models", None)


def _mark_flush_on_apps_access_if_dirty(state: ProjectState) -> None:
    sd = state.__dict__
    if "apps" not in sd:
        sd.pop("_stochelo_dirty_models", None)
        sd.pop("_stochelo_deferred_models", None)
        sd.pop("_stochelo_needs_full_flush", None)
        sd.pop("_stochelo_flush_on_apps_access", None)
        return
    if (
        sd.get("_stochelo_dirty_models")
        or sd.get("_stochelo_deferred_models")
        or sd.get("_stochelo_needs_full_flush")
    ):
        sd["_stochelo_flush_on_apps_access"] = True


def _flush_deferred_model_if_needed(
    state: ProjectState, model_key: tuple[str, str]
) -> None:
    sd = state.__dict__
    if sd.get("_stochelo_needs_full_flush"):
        _flush_surgical_state(state, render_now=True)
        return
    deferred: set[tuple[str, str]] | None = sd.get("_stochelo_deferred_models")
    if not deferred or model_key not in deferred:
        return
    old_model = state.__dict__["apps"].all_models[model_key[0]].get(model_key[1])
    if old_model is None or not _old_model_eligible_for_surgical_render(old_model):
        _flush_surgical_state(state, render_now=True)
        return
    deferred.discard(model_key)
    if not deferred:
        sd.pop("_stochelo_deferred_models", None)
    if not _surgical_render_single_model(state, model_key):
        _flush_surgical_state(state, render_now=True)


def _apply_deferred_noop_state(
    op: Any, app_label: str, state: ProjectState
) -> tuple[str, str]:
    _invalidate_state_checkpoint(state)
    op_type = type(op)
    if op_type is AlterModelOptions:
        model_key = (app_label, op.name_lower)
        ms = state.models[model_key]
        old_opts = ms.options
        new_opts = {**old_opts, **op.options}
        structural_changed = False
        for key in _STRUCTURAL_OPTION_KEYS:
            if key in op.options and old_opts.get(key) != op.options[key]:
                structural_changed = True
                break
        for key in op.ALTER_OPTION_KEYS:
            if key not in op.options:
                if key in old_opts and key in _STRUCTURAL_OPTION_KEYS:
                    structural_changed = True
                new_opts.pop(key, False)
        ms.options = new_opts
        if structural_changed:
            state.__dict__["_stochelo_needs_full_flush"] = True
    elif op_type is AlterModelManagers:
        model_key = (app_label, op.name_lower)
        state.models[model_key].managers = list(op.managers)
    else:
        # AlterConstraint
        model_key = (app_label, op.model_name_lower)
        ms = state.models[model_key]
        ms.options["constraints"] = [
            obj if obj.name != op.name else op.constraint
            for obj in ms.options["constraints"]
        ]
    state.is_delayed = True
    _mark_dirty_model(state, model_key)
    deferred = state.__dict__.get("_stochelo_deferred_models")
    if deferred is None:
        deferred = set()
        state.__dict__["_stochelo_deferred_models"] = deferred
    deferred.add(model_key)
    return model_key


def _relation_target_key_if_ready(
    field: Field, model_key: tuple[str, str], state_apps: StateApps
) -> tuple[bool, tuple[str, str] | None]:
    """Check whether a non-M2M relation field's target is already in ``state_apps``."""
    if field.many_to_many:
        return False, None
    rf = getattr(field, "remote_field", None)
    if rf is None or getattr(rf, "parent_link", False):
        return False, None
    rel_model = rf.model
    if rel_model == RECURSIVE_RELATIONSHIP_CONSTANT:
        return True, model_key
    target_key = _django_resolve_relation(rel_model, *model_key)
    if target_key == model_key:
        return True, model_key
    if target_key[1] not in state_apps.all_models.get(target_key[0], ()):
        return False, None
    return True, target_key


def _classify_surgical_op(
    op: Any, app_label: str, state: ProjectState, *, schema_editor: Any = None
) -> tuple[str, tuple[str, str] | None]:
    """Classify an operation for surgical execution when ``state.apps`` is present.

    Returns ``(kind, model_key)`` where ``kind`` is one of:
      - ``"runsql_noop"``: RunSQL with empty state_operations
      - ``"deferred_noop"``: AlterModelOptions / AlterModelManagers / AlterConstraint
      - ``"surgical_meta"``: model-local index/constraint/together/comment op
      - ``"surgical_field"``: non-M2M, non-PK, unreferenced Add/Alter/RemoveField
      - ``"surgical_create"``: standalone leaf CreateModel with already-present targets
      - ``"full"``: anything else (incrementally flush dirty models and run stock path)
    """
    op_type = type(op)
    if op_type is RunSQL and not op.state_operations:
        return "runsql_noop", None

    if "apps" not in state.__dict__:
        return "full", None
    state_apps: StateApps = state.__dict__["apps"]

    if op_type in _DEFERRED_NOOP_OP_TYPES:
        model_key = (
            (app_label, op.model_name_lower)
            if op_type is AlterConstraint
            else (app_label, op.name_lower)
        )
        if model_key in state.models:
            return "deferred_noop", model_key
        return "full", None

    if op_type in _METADATA_SURGICAL_OP_TYPES:
        model_key = (
            (app_label, op.name_lower)
            if op_type in (AlterUniqueTogether, AlterIndexTogether, AlterModelTableComment)
            else (app_label, op.model_name_lower)
        )
        if model_key not in state.models:
            return "full", None
        old_model = state_apps.all_models[app_label].get(model_key[1])
        if old_model is None or not _old_model_eligible_for_surgical_render(old_model):
            return "full", None
        return "surgical_meta", model_key

    if op_type in (AddField, AlterField, RemoveField):
        model_key = (app_label, op.model_name_lower)
        ms = state.models.get(model_key)
        if ms is None:
            return "full", None
        old_model = state_apps.all_models[app_label].get(model_key[1])
        allow_auto_through = (
            _is_standard_postgres_editor(schema_editor)
            and "allow_migrate_model" not in vars(op)
            and "state_forwards" not in vars(op)
            and "database_forwards" not in vars(op)
            and (op_type is RemoveField or _is_builtin_scalar(op.field))
            and (op_type is AddField or _is_builtin_scalar(ms.fields.get(op.name)))
        )
        if old_model is None or not _old_model_eligible_for_surgical_render(
            old_model, allow_auto_through=allow_auto_through
        ):
            return "full", None
        if isinstance(old_model._meta.pk, CompositePrimaryKey):
            return "full", None
        if op_type is AddField:
            f = op.field
            if f.primary_key or getattr(f, "generated", False):
                return "full", None
            if f.is_relation:
                ready, _ = _relation_target_key_if_ready(f, model_key, state_apps)
                if not ready:
                    return "full", None
            return "surgical_field", model_key
        old_f = ms.fields.get(op.name)
        if old_f is None or old_f.primary_key or old_f.many_to_many:
            return "full", None
        if old_f.is_relation and getattr(old_f.remote_field, "parent_link", False):
            return "full", None
        if ms.options.get("order_with_respect_to") == op.name:
            return "full", None
        if _fast_field_is_referenced(state, model_key, (op.name, old_f)):
            return "full", None
        if op_type is AlterField:
            new_f = op.field
            if new_f.primary_key or new_f.many_to_many or getattr(new_f, "generated", False):
                return "full", None
            if new_f.is_relation:
                ready, _ = _relation_target_key_if_ready(new_f, model_key, state_apps)
                if not ready:
                    return "full", None
                if old_f.unique and new_f.unique:
                    return "full", None
            elif old_f.is_relation and old_f.unique and new_f.unique:
                return "full", None
            if _fast_field_is_referenced(state, model_key, (op.name, new_f)):
                return "full", None
        return "surgical_field", model_key

    if op_type is CreateModel:
        model_key = (app_label, op.name_lower)
        if op.bases != (models.Model,):
            return "full", None
        opts = op.options
        if opts.get("proxy") or opts.get("abstract") or opts.get("swappable"):
            return "full", None
        if model_key in state.models:
            return "full", None
        if _model_has_incoming_refs(state, model_key):
            return "full", None
        for _, f in op.fields:
            if f.many_to_many:
                return "full", None
            if f.is_relation:
                ready, _ = _relation_target_key_if_ready(f, model_key, state_apps)
                if not ready:
                    return "full", None
        return "surgical_create", model_key

    return "full", None


def _flush_deferred_targets_for_surgical_op(
    op: Any, kind: str, model_key: tuple[str, str], state: ProjectState
) -> None:
    deferred: set[tuple[str, str]] | None = state.__dict__.get("_stochelo_deferred_models")
    if not deferred:
        return
    if kind == "surgical_create":
        for _, f in op.fields:
            if f.is_relation and not f.many_to_many:
                rel_model = f.remote_field.model
                if rel_model != RECURSIVE_RELATIONSHIP_CONSTANT:
                    tkey = _django_resolve_relation(rel_model, *model_key)
                    if tkey in deferred:
                        _flush_deferred_model_if_needed(state, tkey)
    elif kind == "surgical_field" and type(op) in (AddField, AlterField):
        f = op.field
        if f.is_relation and not f.many_to_many:
            rel_model = f.remote_field.model
            if rel_model != RECURSIVE_RELATIONSHIP_CONSTANT:
                tkey = _django_resolve_relation(rel_model, *model_key)
                if tkey in deferred:
                    _flush_deferred_model_if_needed(state, tkey)


def _apply_surgical_state_forwards(
    op: Any, kind: str, model_key: tuple[str, str], app_label: str, state: ProjectState
) -> bool:
    """Mutate ``state.models`` (and ``_relations`` / ``_stochelo_rev_refs``) and
    surgically render only ``model_key`` in ``state.apps``.
    """
    _invalidate_state_checkpoint(state)
    # Record any old relation target before mutation so future incremental
    # flushes remove stale reverse descriptors from the old target model.
    if kind == "surgical_field" and type(op) in (AlterField, RemoveField):
        old_ms = state.models.get(model_key)
        if old_ms is not None:
            old_f = old_ms.fields.get(op.name)
            if old_f is not None and getattr(old_f, "remote_field", None) is not None:
                rel_model = old_f.remote_field.model
                if rel_model != RECURSIVE_RELATIONSHIP_CONSTANT:
                    old_tkey = _django_resolve_relation(rel_model, *model_key)
                    if old_tkey != model_key:
                        _mark_dirty_model(state, old_tkey)

    # Temporarily detach apps while mutating ProjectState.models so stock
    # state_forwards updates models + _relations without triggering a full reload.
    saved_apps = state.__dict__.pop("apps")
    try:
        op.state_forwards(app_label, state)
    finally:
        state.__dict__["apps"] = saved_apps
    # Clear any deferred flag for model_key since we are about to render it fresh.
    deferred = state.__dict__.get("_stochelo_deferred_models")
    if deferred is not None:
        deferred.discard(model_key)
        if not deferred:
            state.__dict__.pop("_stochelo_deferred_models", None)
    return _surgical_render_single_model(state, model_key)


def _run_db_op(
    migration: Migration,
    operation: Any,
    schema_editor: Any,
    from_state: ProjectState,
    to_state: ProjectState,
    *,
    backwards: bool,
) -> None:
    atomic_operation = operation.atomic or (
        migration.atomic and operation.atomic is not False
    )
    if not schema_editor.atomic_migration and atomic_operation:
        with atomic(schema_editor.connection.alias):
            if backwards:
                operation.database_backwards(
                    migration.app_label, schema_editor, from_state, to_state
                )
            else:
                operation.database_forwards(
                    migration.app_label, schema_editor, from_state, to_state
                )
    else:
        if backwards:
            operation.database_backwards(
                migration.app_label, schema_editor, from_state, to_state
            )
        else:
            operation.database_forwards(
                migration.app_label, schema_editor, from_state, to_state
            )


def _patched_migration_apply(
    self: Migration,
    project_state: ProjectState,
    schema_editor: Any,
    collect_sql: bool = False,
) -> ProjectState:
    project_state.__dict__.pop("_stochelo_flush_on_apps_access", None)
    for operation in self.operations:
        if collect_sql:
            schema_editor.collected_sql.append("--")
            schema_editor.collected_sql.append("-- %s" % operation.describe())
            schema_editor.collected_sql.append("--")
            if not operation.reduces_to_sql:
                schema_editor.collected_sql.append(
                    "-- THIS OPERATION CANNOT BE WRITTEN AS SQL"
                )
                continue
            collected_sql_before = len(schema_editor.collected_sql)

        kind, model_key = _classify_surgical_op(
            operation, self.app_label, project_state, schema_editor=schema_editor
        )

        if kind == "runsql_noop":
            _run_db_op(
                self,
                operation,
                schema_editor,
                project_state,
                project_state,
                backwards=False,
            )
        elif kind == "deferred_noop":
            _apply_deferred_noop_state(operation, self.app_label, project_state)
            _run_db_op(
                self,
                operation,
                schema_editor,
                project_state,
                project_state,
                backwards=False,
            )
        elif kind in ("surgical_meta", "surgical_field", "surgical_create"):
            assert model_key is not None
            _flush_deferred_model_if_needed(project_state, model_key)
            _flush_deferred_targets_for_surgical_op(
                operation, kind, model_key, project_state
            )
            old_state = project_state.clone()
            ok = _apply_surgical_state_forwards(
                operation, kind, model_key, self.app_label, project_state
            )
            if not ok:
                _flush_surgical_state(project_state, render_now=True)
            _run_db_op(
                self,
                operation,
                schema_editor,
                old_state,
                project_state,
                backwards=False,
            )
        else:
            sd = project_state.__dict__
            dirty = sd.get("_stochelo_dirty_models")
            keep_delayed = (
                bool(dirty)
                and sd.get("_stochelo_django_reloads_only")
                and type(operation) in (AddField, AlterField)
            )
            if "apps" in sd and (
                ((project_state.is_delayed or dirty) and not keep_delayed)
                or sd.get("_stochelo_deferred_models")
                or sd.get("_stochelo_needs_full_flush")
            ):
                _flush_surgical_state(project_state, render_now=True)
            old_state = project_state.clone()
            if type(operation) is not RunPython:
                operation.state_forwards(self.app_label, project_state)
            _run_db_op(
                self,
                operation,
                schema_editor,
                old_state,
                project_state,
                backwards=False,
            )

        if collect_sql and collected_sql_before == len(schema_editor.collected_sql):
            schema_editor.collected_sql.append("-- (no-op)")

    # Never leak a surgically-dirty StateApps outside a forward batch, while
    # avoiding eager flushes when callers never access the returned state.apps.
    if not _SURGICAL_STATE.in_forward_batch:
        _mark_flush_on_apps_access_if_dirty(project_state)
    return project_state


def _patched_migration_unapply(
    self: Migration,
    project_state: ProjectState,
    schema_editor: Any,
    collect_sql: bool = False,
) -> ProjectState:
    for operation in self.operations:
        if not operation.reversible:
            raise IrreversibleError(
                "Operation %s in %s is not reversible" % (operation, self)
            )

    if not self.operations:
        return project_state

    # Phase 1: build intermediate states (oldest -> newest), then run Phase 2 in reverse.
    to_run: list[tuple[Any, ProjectState, ProjectState]] = []
    cur_state = project_state.clone()
    has_apps = "apps" in cur_state.__dict__

    # If apps is not yet materialized (e.g. collect_sql) but a cached template_apps
    # is attached via checkpoint ref and multiple operations exist, attach it cheaply
    # so Phase 1 can use surgical 1-model renders instead of full renders in Phase 2.
    if not has_apps and len(self.operations) > 1:
        cp_entry: _CheckpointEntry | None = cur_state.__dict__.get(
            "_stochelo_checkpoint_ref"
        )
        if cp_entry is not None and cp_entry.template_apps is not None:
            _ = cur_state.apps
            has_apps = True

    for operation in self.operations:
        kind, model_key = _classify_surgical_op(operation, self.app_label, cur_state)

        if kind == "runsql_noop":
            to_run.append((operation, cur_state, cur_state))
        elif kind == "deferred_noop":
            old_state = cur_state
            next_state = cur_state.clone()
            _apply_deferred_noop_state(operation, self.app_label, next_state)
            to_run.append((operation, old_state, next_state))
            cur_state = next_state
        elif kind in ("surgical_meta", "surgical_field", "surgical_create"):
            assert model_key is not None
            _flush_deferred_model_if_needed(cur_state, model_key)
            _flush_deferred_targets_for_surgical_op(
                operation, kind, model_key, cur_state
            )
            old_state = cur_state
            next_state = cur_state.clone()
            ok = _apply_surgical_state_forwards(
                operation, kind, model_key, self.app_label, next_state
            )
            if not ok:
                _flush_surgical_state(next_state, render_now=True)
            to_run.append((operation, old_state, next_state))
            cur_state = next_state
        else:
            csd = cur_state.__dict__
            if has_apps and (
                cur_state.is_delayed
                or csd.get("_stochelo_dirty_models")
                or csd.get("_stochelo_deferred_models")
                or csd.get("_stochelo_needs_full_flush")
            ):
                _flush_surgical_state(cur_state, render_now=True)
            old_state = cur_state.clone()
            next_state = cur_state.clone()
            operation.state_forwards(self.app_label, next_state)
            to_run.append((operation, old_state, next_state))
            cur_state = next_state

    # Phase 2: execute operations in reverse order.
    for operation, to_state, from_state in reversed(to_run):
        if collect_sql:
            schema_editor.collected_sql.append("--")
            schema_editor.collected_sql.append("-- %s" % operation.describe())
            schema_editor.collected_sql.append("--")
            if not operation.reduces_to_sql:
                schema_editor.collected_sql.append(
                    "-- THIS OPERATION CANNOT BE WRITTEN AS SQL"
                )
                continue
            collected_sql_before = len(schema_editor.collected_sql)

        _run_db_op(
            self,
            operation,
            schema_editor,
            from_state,
            to_state,
            backwards=True,
        )

        if collect_sql and collected_sql_before == len(schema_editor.collected_sql):
            schema_editor.collected_sql.append("-- (no-op)")

    return project_state


def _patched_migrate_all_forwards(
    self: MigrationExecutor,
    state: ProjectState,
    plan: list[tuple[Migration, bool]],
    full_plan: list[tuple[Migration, bool]],
    fake: bool,
    fake_initial: bool,
) -> ProjectState:
    migrations_to_run = {m[0] for m in plan}
    prev_in_batch = _SURGICAL_STATE.in_forward_batch
    _SURGICAL_STATE.in_forward_batch = True
    try:
        for migration, _ in full_plan:
            if not migrations_to_run:
                break
            if migration in migrations_to_run:
                if "apps" not in state.__dict__:
                    if self.progress_callback:
                        self.progress_callback("render_start")
                    _ = state.apps
                    if self.progress_callback:
                        self.progress_callback("render_success")
                state = self.apply_migration(
                    state, migration, fake=fake, fake_initial=fake_initial
                )
                migrations_to_run.remove(migration)
    finally:
        _SURGICAL_STATE.in_forward_batch = prev_in_batch
    if not prev_in_batch:
        _mark_flush_on_apps_access_if_dirty(state)
    return state


def _patched_migrate_all_backwards(
    self: MigrationExecutor,
    plan: list[tuple[Migration, bool]],
    full_plan: list[tuple[Migration, bool]],
    fake: bool,
) -> ProjectState:
    migrations_to_run = {m[0] for m in plan}
    states: dict[Migration, ProjectState] = {}
    applied_migrations = {
        self.loader.graph.nodes[key]
        for key in self.loader.applied_migrations
        if key in self.loader.graph.nodes
    }

    if self.progress_callback:
        self.progress_callback("render_start")

    # Find first migration in full_plan that needs to be unapplied and jump directly
    # to the prefix checkpoint for all applied migrations before it.
    first_target_idx = len(full_plan)
    for idx, (migration, _) in enumerate(full_plan):
        if migration in migrations_to_run:
            first_target_idx = idx
            break

    prefix_migs = [
        migration
        for migration, _ in full_plan[:first_target_idx]
        if migration in applied_migrations
    ]
    state = _replay_migrations_with_checkpoints(prefix_migs, self.loader.unmigrated_apps)

    for migration, _ in full_plan[first_target_idx:]:
        if not migrations_to_run:
            break
        if migration in migrations_to_run:
            if "apps" not in state.__dict__:
                _ = state.apps
            states[migration] = state
            migrations_to_run.remove(migration)
            # Only advance state if additional migrations still need their pre-states.
            if migrations_to_run:
                state = migration.mutate_state(state, preserve=True)
        elif migration in applied_migrations:
            migration.mutate_state(state, preserve=False)

    if self.progress_callback:
        self.progress_callback("render_success")

    for migration, _ in plan:
        self.unapply_migration(states[migration], migration, fake=fake)
        applied_migrations.remove(migration)

    last_unapplied_migration = plan[-1][0]
    state = states[last_unapplied_migration]
    del state.apps
    state.__dict__.pop("_stochelo_checkpoint_ref", None)
    for index, (migration, _) in enumerate(full_plan):
        if migration == last_unapplied_migration:
            for migration, _ in full_plan[index:]:
                if migration in applied_migrations:
                    migration.mutate_state(state, preserve=False)
            break

    return state


# ---------------------------------------------------------------------------
# 8. Public lifecycle API
# ---------------------------------------------------------------------------


def clear_migrations_caches() -> None:
    """Clear all migration prefix checkpoints and rendered templates."""
    global _CACHE_GENERATION, _GLOBAL_SWAPPABLE_GEN
    with _CACHE_LOCK:
        _CHECKPOINTS.clear()
        _CHECKPOINT_LENGTHS.clear()
        _CACHE_GENERATION += 1
        _GLOBAL_SWAPPABLE_GEN += 1
    sw_cache = global_apps.__dict__.get("_stochelo_swappable_cache")
    if sw_cache is not None:
        sw_cache._invalidate_map()
    models_cache = global_apps.__dict__.get("_stochelo_models_cache")
    if models_cache is not None:
        models_cache.cache_clear()


def is_migrations_accel_installed() -> bool:
    """Return True if the Django migration engine accelerator is currently installed."""
    return _INSTALLED


def install_migrations_accel() -> None:
    """Install all Django migration engine monkeypatches idempotently."""
    global _INSTALLED
    if _INSTALLED:
        return

    _ORIG.clear()
    _ORIG["Apps.get_swappable_settings_name"] = Apps.__dict__["get_swappable_settings_name"]
    _ORIG["Apps.get_models"] = Apps.__dict__["get_models"]
    _ORIG["Apps.clear_cache"] = Apps.__dict__["clear_cache"]

    _ORIG["StateApps.clone"] = StateApps.__dict__["clone"]
    _ORIG["StateApps.register_model"] = StateApps.__dict__["register_model"]
    _ORIG["StateApps.unregister_model"] = StateApps.__dict__["unregister_model"]
    _ORIG["StateApps.clear_cache"] = StateApps.__dict__.get("clear_cache")

    _ORIG["ModelState.clone"] = ModelState.__dict__["clone"]

    _ORIG["ProjectState.clone"] = ProjectState.__dict__["clone"]
    _ORIG["ProjectState.apps"] = ProjectState.__dict__["apps"]
    _ORIG["ProjectState.clear_delayed_apps_cache"] = ProjectState.__dict__[
        "clear_delayed_apps_cache"
    ]
    _ORIG["ProjectState.reload_model"] = ProjectState.__dict__["reload_model"]
    _ORIG["ProjectState.reload_models"] = ProjectState.__dict__["reload_models"]
    _ORIG["ProjectState.add_model"] = ProjectState.__dict__["add_model"]
    _ORIG["ProjectState.remove_model"] = ProjectState.__dict__["remove_model"]
    _ORIG["ProjectState.rename_model"] = ProjectState.__dict__["rename_model"]
    _ORIG["ProjectState.add_field"] = ProjectState.__dict__["add_field"]
    _ORIG["ProjectState.remove_field"] = ProjectState.__dict__["remove_field"]
    _ORIG["ProjectState.alter_field"] = ProjectState.__dict__["alter_field"]
    _ORIG["ProjectState.rename_field"] = ProjectState.__dict__["rename_field"]
    for attr in (
        "alter_model_options",
        "remove_model_options",
        "alter_model_managers",
        "_append_option",
        "_remove_option",
        "_alter_option",
        "rename_index",
    ):
        _ORIG[f"ProjectState.{attr}"] = ProjectState.__dict__[attr]

    _ORIG["utils.get_references"] = django_utils.get_references
    _ORIG["utils.field_is_referenced"] = django_utils.field_is_referenced
    _ORIG["state.get_references"] = django_state.get_references
    _ORIG["state.field_is_referenced"] = django_state.field_is_referenced

    _ORIG["Field.clone"] = Field.__dict__["clone"]
    _ORIG["ForeignObject.contribute_to_related_class"] = ForeignObject.__dict__[
        "contribute_to_related_class"
    ]
    _ORIG["ManyToManyField.contribute_to_related_class"] = ManyToManyField.__dict__[
        "contribute_to_related_class"
    ]

    _ORIG["MigrationGraph.make_state"] = MigrationGraph.__dict__["make_state"]
    _ORIG["Migration.mutate_state"] = Migration.__dict__["mutate_state"]
    _ORIG["Migration.apply"] = Migration.__dict__["apply"]
    _ORIG["Migration.unapply"] = Migration.__dict__["unapply"]
    _ORIG["MigrationExecutor._create_project_state"] = MigrationExecutor.__dict__[
        "_create_project_state"
    ]
    _ORIG["MigrationExecutor._migrate_all_forwards"] = MigrationExecutor.__dict__[
        "_migrate_all_forwards"
    ]
    _ORIG["MigrationExecutor._migrate_all_backwards"] = MigrationExecutor.__dict__[
        "_migrate_all_backwards"
    ]

    # Apply patches
    Apps.get_swappable_settings_name = _PerInstanceSwappableDescriptor()  # type: ignore[assignment]
    Apps.get_models = _PerInstanceGetModelsDescriptor()  # type: ignore[assignment]
    Apps.clear_cache = _patched_apps_clear_cache  # type: ignore[assignment]

    StateApps.clone = _fast_state_apps_clone  # type: ignore[assignment]
    StateApps.register_model = _patched_state_apps_register_model  # type: ignore[assignment]
    StateApps.unregister_model = _patched_state_apps_unregister_model  # type: ignore[assignment]
    StateApps.clear_cache = _patched_state_apps_clear_cache  # type: ignore[assignment]
    if (
        "lazy_model_operation" not in StateApps.__dict__
        and Apps.lazy_model_operation is _DJANGO_LAZY_OPERATION
        and getattr(_DJANGO_LAZY_OPERATION, "__module__", None) == Apps.__module__
        and getattr(_DJANGO_LAZY_OPERATION, "__qualname__", None)
        == "Apps.lazy_model_operation"
        and not hasattr(_DJANGO_LAZY_OPERATION, "__wrapped__")
    ):
        StateApps.lazy_model_operation = _state_apps_lazy_model_operation  # type: ignore[assignment]

    ModelState.clone = _fast_model_state_clone  # type: ignore[assignment]

    ProjectState.clone = _fast_project_state_clone  # type: ignore[assignment]
    ProjectState.apps = _CachedProjectStateApps()  # type: ignore[assignment]
    ProjectState.clear_delayed_apps_cache = _patched_ps_clear_delayed_apps_cache  # type: ignore[assignment]
    ProjectState.reload_model = _patched_ps_reload_model  # type: ignore[assignment]
    ProjectState.reload_models = _patched_ps_reload_models  # type: ignore[assignment]
    ProjectState.add_model = _patched_ps_add_model  # type: ignore[assignment]
    ProjectState.remove_model = _patched_ps_remove_model  # type: ignore[assignment]
    ProjectState.rename_model = _patched_ps_rename_model  # type: ignore[assignment]
    ProjectState.add_field = _patched_ps_add_field  # type: ignore[assignment]
    ProjectState.remove_field = _patched_ps_remove_field  # type: ignore[assignment]
    ProjectState.alter_field = _patched_ps_alter_field  # type: ignore[assignment]
    ProjectState.rename_field = _patched_ps_rename_field  # type: ignore[assignment]
    for attr in (
        "alter_model_options",
        "remove_model_options",
        "alter_model_managers",
        "_append_option",
        "_remove_option",
        "_alter_option",
        "rename_index",
    ):
        setattr(
            ProjectState,
            attr,
            _make_checkpoint_invalidating_wrapper(f"ProjectState.{attr}"),
        )

    django_utils.get_references = _fast_get_references
    django_utils.field_is_referenced = _fast_field_is_referenced
    django_state.get_references = _fast_get_references
    django_state.field_is_referenced = _fast_field_is_referenced

    Field.clone = _fast_field_clone  # type: ignore[assignment]
    ForeignObject.contribute_to_related_class = (  # type: ignore[assignment]
        _patched_foreign_object_contribute_to_related_class
    )
    ManyToManyField.contribute_to_related_class = (  # type: ignore[assignment]
        _patched_m2m_contribute_to_related_class
    )

    MigrationGraph.make_state = _patched_make_state  # type: ignore[assignment]
    Migration.apply = _patched_migration_apply  # type: ignore[assignment]
    Migration.unapply = _patched_migration_unapply  # type: ignore[assignment]
    MigrationExecutor._create_project_state = _patched_create_project_state  # type: ignore[assignment]
    MigrationExecutor._migrate_all_forwards = _patched_migrate_all_forwards  # type: ignore[assignment]
    MigrationExecutor._migrate_all_backwards = _patched_migrate_all_backwards  # type: ignore[assignment]

    clear_migrations_caches()
    _INSTALLED = True


def uninstall_migrations_accel() -> None:
    """Restore all original Django migration engine methods and clear caches."""
    global _INSTALLED
    if not _INSTALLED:
        return

    clear_migrations_caches()

    # Remove per-instance bound cache objects from global_apps
    global_apps.__dict__.pop("_stochelo_swappable_cache", None)
    global_apps.__dict__.pop("_stochelo_models_cache", None)

    Apps.get_swappable_settings_name = _ORIG["Apps.get_swappable_settings_name"]
    Apps.get_models = _ORIG["Apps.get_models"]
    Apps.clear_cache = _ORIG["Apps.clear_cache"]

    StateApps.clone = _ORIG["StateApps.clone"]
    StateApps.register_model = _ORIG["StateApps.register_model"]
    StateApps.unregister_model = _ORIG["StateApps.unregister_model"]
    if StateApps.__dict__.get("lazy_model_operation") is _state_apps_lazy_model_operation:
        delattr(StateApps, "lazy_model_operation")
    if _ORIG["StateApps.clear_cache"] is None:
        if "clear_cache" in StateApps.__dict__:
            delattr(StateApps, "clear_cache")
    else:
        StateApps.clear_cache = _ORIG["StateApps.clear_cache"]

    ModelState.clone = _ORIG["ModelState.clone"]

    ProjectState.clone = _ORIG["ProjectState.clone"]
    ProjectState.apps = _ORIG["ProjectState.apps"]
    ProjectState.clear_delayed_apps_cache = _ORIG["ProjectState.clear_delayed_apps_cache"]
    ProjectState.reload_model = _ORIG["ProjectState.reload_model"]
    ProjectState.reload_models = _ORIG["ProjectState.reload_models"]
    ProjectState.add_model = _ORIG["ProjectState.add_model"]
    ProjectState.remove_model = _ORIG["ProjectState.remove_model"]
    ProjectState.rename_model = _ORIG["ProjectState.rename_model"]
    ProjectState.add_field = _ORIG["ProjectState.add_field"]
    ProjectState.remove_field = _ORIG["ProjectState.remove_field"]
    ProjectState.alter_field = _ORIG["ProjectState.alter_field"]
    ProjectState.rename_field = _ORIG["ProjectState.rename_field"]
    for attr in (
        "alter_model_options",
        "remove_model_options",
        "alter_model_managers",
        "_append_option",
        "_remove_option",
        "_alter_option",
        "rename_index",
    ):
        setattr(ProjectState, attr, _ORIG[f"ProjectState.{attr}"])

    django_utils.get_references = _ORIG["utils.get_references"]
    django_utils.field_is_referenced = _ORIG["utils.field_is_referenced"]
    django_state.get_references = _ORIG["state.get_references"]
    django_state.field_is_referenced = _ORIG["state.field_is_referenced"]

    Field.clone = _ORIG["Field.clone"]
    ForeignObject.contribute_to_related_class = _ORIG[
        "ForeignObject.contribute_to_related_class"
    ]
    ManyToManyField.contribute_to_related_class = _ORIG[
        "ManyToManyField.contribute_to_related_class"
    ]

    MigrationGraph.make_state = _ORIG["MigrationGraph.make_state"]
    Migration.apply = _ORIG["Migration.apply"]
    Migration.unapply = _ORIG["Migration.unapply"]
    MigrationExecutor._create_project_state = _ORIG[
        "MigrationExecutor._create_project_state"
    ]
    MigrationExecutor._migrate_all_forwards = _ORIG[
        "MigrationExecutor._migrate_all_forwards"
    ]
    MigrationExecutor._migrate_all_backwards = _ORIG[
        "MigrationExecutor._migrate_all_backwards"
    ]

    _ORIG.clear()
    _INSTALLED = False

    # Ensure Django's stock global_apps lru caches start clean after uninstall
    global_apps.get_swappable_settings_name.cache_clear()
    global_apps.get_models.cache_clear()
