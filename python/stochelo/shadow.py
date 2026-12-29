from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import math
import os
import random
import threading
from typing import Any, Callable, Iterator

from django.db import connections, models, transaction

from stochelo.telemetry import get_telemetry_hook, suppress_telemetry

logger = logging.getLogger("stochelo.shadow")

_DEFAULT_MAX_MISMATCH_SAMPLES = 50


class ShadowMismatchError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        operation: str,
        model: str,
        stock_result: Any = None,
        native_result: Any = None,
        native_error: BaseException | None = None,
        stock_error: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.model = model
        self.stock_result = stock_result
        self.native_result = native_result
        self.native_error = native_error
        self.stock_error = stock_error


@dataclass(frozen=True)
class ShadowTelemetrySnapshot:
    checked: int
    matched: int
    mismatched: int
    native_errors: int
    total_stock_us: float
    total_native_us: float
    recent_mismatches: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def mismatch_rate(self) -> float:
        return self.mismatched / self.checked if self.checked else 0.0

    @property
    def avg_stock_us(self) -> float:
        return self.total_stock_us / self.checked if self.checked else 0.0

    @property
    def avg_native_us(self) -> float:
        return self.total_native_us / self.checked if self.checked else 0.0


@dataclass(frozen=True)
class _ShadowConfig:
    sample_rate: float = 1.0
    on_mismatch: str | Callable[[dict[str, Any]], Any] = "log"
    return_native: bool = False
    telemetry_hook: Callable[[dict[str, Any]], Any] | None = None
    max_mismatch_samples: int = _DEFAULT_MAX_MISMATCH_SAMPLES


class _ShadowTelemetryStore:
    def __init__(self, maxlen: int = _DEFAULT_MAX_MISMATCH_SAMPLES) -> None:
        self._lock = threading.Lock()
        self._checked = 0
        self._matched = 0
        self._mismatched = 0
        self._native_errors = 0
        self._total_stock_us = 0.0
        self._total_native_us = 0.0
        self._recent_mismatches: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def set_maxlen(self, maxlen: int) -> None:
        with self._lock:
            if self._recent_mismatches.maxlen != maxlen:
                self._recent_mismatches = deque(self._recent_mismatches, maxlen=maxlen)

    def record(
        self,
        *,
        matched: bool,
        native_error: bool,
        stock_us: float,
        native_us: float,
        mismatch_record: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._checked += 1
            if matched:
                self._matched += 1
            else:
                self._mismatched += 1
                if mismatch_record is not None:
                    self._recent_mismatches.append(mismatch_record)
            if native_error:
                self._native_errors += 1
            self._total_stock_us += stock_us
            self._total_native_us += native_us

    def snapshot(self) -> ShadowTelemetrySnapshot:
        with self._lock:
            return ShadowTelemetrySnapshot(
                checked=self._checked,
                matched=self._matched,
                mismatched=self._mismatched,
                native_errors=self._native_errors,
                total_stock_us=self._total_stock_us,
                total_native_us=self._total_native_us,
                recent_mismatches=tuple(self._recent_mismatches),
            )

    def reset(self) -> None:
        with self._lock:
            self._checked = 0
            self._matched = 0
            self._mismatched = 0
            self._native_errors = 0
            self._total_stock_us = 0.0
            self._total_native_us = 0.0
            self._recent_mismatches.clear()


@dataclass(eq=False)
class _ShadowScope:
    previous_enabled: bool
    previous_config: _ShadowConfig


class _ShadowLocal(threading.local):
    force_stock_depth = 0


_SHADOW_ENABLED = False
_CONFIG = _ShadowConfig()
_STORE = _ShadowTelemetryStore()
_SHADOW_LOCAL = _ShadowLocal()
_CONFIG_LOCK = threading.RLock()
_SCOPES: list[_ShadowScope] = []


def _reset_after_fork() -> None:
    global _CONFIG_LOCK
    _CONFIG_LOCK = threading.RLock()
    _STORE._lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def validate_sample_rate(sample_rate: Any) -> float:
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, (int, float)):
        raise ValueError(
            f"SHADOW_SAMPLE_RATE must be a float in [0.0, 1.0], got {sample_rate!r}."
        )
    rate = float(sample_rate)
    if math.isnan(rate) or math.isinf(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError(
            f"SHADOW_SAMPLE_RATE must be between 0.0 and 1.0 inclusive, got {sample_rate!r}."
        )
    return rate


def validate_on_mismatch(on_mismatch: Any) -> str | Callable[[dict[str, Any]], Any]:
    if on_mismatch in ("log", "raise") or callable(on_mismatch):
        return on_mismatch
    raise ValueError(
        "SHADOW_ON_MISMATCH must be 'log', 'raise', or a callable, "
        f"got {on_mismatch!r}."
    )


def enable_shadow_check(
    sample_rate: float = 1.0,
    on_mismatch: str | Callable[[dict[str, Any]], Any] = "log",
    return_native: bool = False,
    *,
    telemetry_hook: Callable[[dict[str, Any]], Any] | None = None,
    max_mismatch_samples: int = _DEFAULT_MAX_MISMATCH_SAMPLES,
) -> None:
    global _SHADOW_ENABLED, _CONFIG
    rate = validate_sample_rate(sample_rate)
    handler = validate_on_mismatch(on_mismatch)
    if not isinstance(return_native, bool):
        raise ValueError(f"return_native must be a bool, got {return_native!r}.")
    if telemetry_hook is not None and not callable(telemetry_hook):
        raise ValueError("telemetry_hook must be callable or None.")
    if isinstance(max_mismatch_samples, bool) or not isinstance(max_mismatch_samples, int) or max_mismatch_samples < 0:
        raise ValueError("max_mismatch_samples must be a non-negative integer.")

    config = _ShadowConfig(
        sample_rate=rate,
        on_mismatch=handler,
        return_native=return_native,
        telemetry_hook=telemetry_hook,
        max_mismatch_samples=max_mismatch_samples,
    )
    with _CONFIG_LOCK:
        _STORE.set_maxlen(max_mismatch_samples)
        _CONFIG = config
        _SHADOW_ENABLED = True


def disable_shadow_check() -> None:
    global _SHADOW_ENABLED
    with _CONFIG_LOCK:
        _SHADOW_ENABLED = False


def is_shadow_enabled() -> bool:
    return _SHADOW_ENABLED


@contextmanager
def shadow_check(
    sample_rate: float = 1.0,
    on_mismatch: str | Callable[[dict[str, Any]], Any] = "log",
    return_native: bool = False,
    *,
    telemetry_hook: Callable[[dict[str, Any]], Any] | None = None,
    max_mismatch_samples: int = _DEFAULT_MAX_MISMATCH_SAMPLES,
) -> Iterator[None]:
    global _SHADOW_ENABLED, _CONFIG
    with _CONFIG_LOCK:
        scope = _ShadowScope(_SHADOW_ENABLED, _CONFIG)
        enable_shadow_check(
            sample_rate=sample_rate,
            on_mismatch=on_mismatch,
            return_native=return_native,
            telemetry_hook=telemetry_hook,
            max_mismatch_samples=max_mismatch_samples,
        )
        _SCOPES.append(scope)
    try:
        yield
    finally:
        with _CONFIG_LOCK:
            index = _SCOPES.index(scope)
            _SCOPES.pop(index)
            if index < len(_SCOPES):
                _SCOPES[index].previous_config = scope.previous_config
                _SCOPES[index].previous_enabled = scope.previous_enabled
            else:
                _CONFIG = scope.previous_config
                _STORE.set_maxlen(_CONFIG.max_mismatch_samples)
                _SHADOW_ENABLED = scope.previous_enabled


def get_shadow_telemetry() -> ShadowTelemetrySnapshot:
    return _STORE.snapshot()


def reset_shadow_telemetry() -> None:
    _STORE.reset()


def is_in_shadow_stock_eval() -> bool:
    return _SHADOW_LOCAL.force_stock_depth > 0


def is_in_shadow() -> bool:
    return getattr(_SHADOW_LOCAL, "in_shadow_depth", 0) > 0


@contextmanager
def enter_shadow_context() -> Iterator[None]:
    depth = getattr(_SHADOW_LOCAL, "in_shadow_depth", 0)
    _SHADOW_LOCAL.in_shadow_depth = depth + 1
    try:
        yield
    finally:
        _SHADOW_LOCAL.in_shadow_depth = depth


@contextmanager
def isolate_native_read(db_alias: str) -> Iterator[None]:
    """Keep a failed native read from aborting the caller's PostgreSQL transaction."""
    conn = connections[db_alias]
    if conn.vendor != "postgresql" or conn.get_autocommit():
        yield
        return
    with transaction.atomic(using=db_alias):
        yield


@contextmanager
def force_stock_context() -> Iterator[None]:
    depth = _SHADOW_LOCAL.force_stock_depth
    _SHADOW_LOCAL.force_stock_depth = depth + 1
    with suppress_telemetry():
        try:
            yield
        finally:
            _SHADOW_LOCAL.force_stock_depth = depth


def use_stock_by_default() -> bool:
    return _SHADOW_ENABLED and not _CONFIG.return_native


def use_stock_for_single_read() -> bool:
    return is_in_shadow_stock_eval() or (use_stock_by_default() and not is_in_shadow())


def decide_shadow_action() -> str | _ShadowConfig:
    if not _SHADOW_ENABLED:
        return "native_only"
    if getattr(_SHADOW_LOCAL, "in_shadow_depth", 0) > 0:
        return "native_only"
    cfg = _CONFIG
    if cfg.sample_rate >= 1.0 or (cfg.sample_rate > 0.0 and random.random() < cfg.sample_rate):
        return cfg
    return "native_only" if cfg.return_native else "stock_only"


def _normalize_model(obj: models.Model, seen: frozenset[int]) -> tuple[Any, ...]:
    obj_id = id(obj)
    cls = type(obj)
    opts = cls._meta
    pk_attname = opts.pk.attname
    obj_dict = obj.__dict__
    pk_val = _normalize_value(obj_dict.get(pk_attname), seen)

    if obj_id in seen:
        return ("__cycle__", cls, pk_val)

    next_seen = seen | {obj_id}
    deferred = obj.get_deferred_fields()
    concrete_attnames: set[str] = set()
    field_values: list[tuple[str, Any]] = []
    for f in opts.concrete_fields:
        attname = f.attname
        concrete_attnames.add(attname)
        if attname not in deferred:
            field_values.append((attname, _normalize_value(obj_dict.get(attname), next_seen)))

    annotations: list[tuple[str, Any]] = []
    for key, val in obj_dict.items():
        if key in concrete_attnames or key == "_state" or key == "_prefetched_objects_cache":
            continue
        annotations.append((key, _normalize_value(val, next_seen)))
    annotations.sort(key=lambda item: item[0])

    fields_cache = getattr(obj._state, "fields_cache", None) or {}
    cache_keys = tuple(sorted(fields_cache.keys()))
    cache_entries = tuple((k, _normalize_value(fields_cache[k], next_seen)) for k in cache_keys)

    prefetched = obj_dict.get("_prefetched_objects_cache")
    if prefetched:
        prefetch_entries = tuple(
            sorted(
                (k, _normalize_value(list(v), next_seen))
                for k, v in prefetched.items()
            )
        )
    else:
        prefetch_entries = ()

    return (
        cls,
        pk_val,
        tuple(field_values),
        tuple(sorted(deferred)),
        tuple(annotations),
        cache_keys,
        cache_entries,
        prefetch_entries,
    )


def _normalize_value(val: Any, seen: frozenset[int] = frozenset()) -> Any:
    if isinstance(val, models.Model):
        return ("model", _normalize_model(val, seen))
    val_type = type(val)
    if val_type is list:
        return ("list", [_normalize_value(x, seen) for x in val])
    if val_type is dict:
        return ("dict", tuple(sorted((k, _normalize_value(v, seen)) for k, v in val.items())))
    if isinstance(val, tuple):
        fields = getattr(val_type, "_fields", None)
        if fields is not None:
            return ("namedtuple", fields, tuple(_normalize_value(x, seen) for x in val))
        return ("tuple", tuple(_normalize_value(x, seen) for x in val))
    if val_type is float:
        if math.isnan(val):
            return (float, "__nan__")
        return (float, val)
    return (val_type, val)


def normalize_result(result: Any) -> Any:
    return _normalize_value(result)


def _safe_preview(val: Any, limit: int = 240) -> str:
    try:
        rendered = repr(val)
    except Exception:
        rendered = f"<unreprable {type(val).__name__}>"
    if len(rendered) > limit:
        return rendered[:limit] + "..."
    return rendered


def record_and_select_result(
    *,
    cfg: _ShadowConfig,
    operation: str,
    model_label: str,
    stock_result: Any,
    stock_error: BaseException | None,
    native_result: Any,
    native_error: BaseException | None,
    stock_us: float,
    native_us: float,
) -> tuple[Any, bool]:
    if stock_error is not None:
        matched = native_error is not None and type(native_error) is type(stock_error)
        mismatch_record = None
        if not matched:
            mismatch_record = {
                "operation": operation,
                "model": model_label,
                "stock_error": f"{type(stock_error).__name__}: {stock_error}",
                "native_error": (
                    f"{type(native_error).__name__}: {native_error}"
                    if native_error is not None
                    else None
                ),
                "native_preview": _safe_preview(native_result) if native_error is None else None,
                "stock_us": stock_us,
                "native_us": native_us,
            }
        _STORE.record(
            matched=matched,
            native_error=native_error is not None,
            stock_us=stock_us,
            native_us=native_us,
            mismatch_record=mismatch_record,
        )
        _emit_telemetry_hook(
            cfg,
            operation=operation,
            model_label=model_label,
            matched=matched,
            native_error=native_error is not None,
            stock_us=stock_us,
            native_us=native_us,
        )
        if not matched and mismatch_record is not None:
            _handle_mismatch(
                cfg,
                mismatch_record,
                stock_result=stock_result,
                native_result=native_result,
                native_error=native_error,
                stock_error=stock_error,
            )
        raise stock_error

    if native_error is not None:
        matched = False
        mismatch_record = {
            "operation": operation,
            "model": model_label,
            "stock_preview": _safe_preview(stock_result),
            "native_error": f"{type(native_error).__name__}: {native_error}",
            "stock_us": stock_us,
            "native_us": native_us,
        }
    else:
        norm_stock = normalize_result(stock_result)
        norm_native = normalize_result(native_result)
        matched = norm_stock == norm_native
        mismatch_record = None
        if not matched:
            mismatch_record = {
                "operation": operation,
                "model": model_label,
                "stock_preview": _safe_preview(stock_result),
                "native_preview": _safe_preview(native_result),
                "stock_us": stock_us,
                "native_us": native_us,
            }

    _STORE.record(
        matched=matched,
        native_error=native_error is not None,
        stock_us=stock_us,
        native_us=native_us,
        mismatch_record=mismatch_record,
    )
    _emit_telemetry_hook(
        cfg,
        operation=operation,
        model_label=model_label,
        matched=matched,
        native_error=native_error is not None,
        stock_us=stock_us,
        native_us=native_us,
    )

    if not matched and mismatch_record is not None:
        _handle_mismatch(
            cfg,
            mismatch_record,
            stock_result=stock_result,
            native_result=native_result,
            native_error=native_error,
            stock_error=None,
        )

    if cfg.return_native and native_error is None:
        return native_result, True
    return stock_result, False


def _emit_telemetry_hook(
    cfg: _ShadowConfig,
    *,
    operation: str,
    model_label: str,
    matched: bool,
    native_error: bool,
    stock_us: float,
    native_us: float,
) -> None:
    hook = cfg.telemetry_hook
    global_hook = get_telemetry_hook()
    if hook is None and global_hook is None:
        return
    event = {
        "event": "shadow_check",
        "operation": operation,
        "model": model_label,
        "matched": matched,
        "native_error": native_error,
        "stock_us": stock_us,
        "native_us": native_us,
        "return_native": cfg.return_native,
    }
    if hook is not None:
        hook(event)
    if global_hook is not None and global_hook is not hook:
        global_hook(event)


def _handle_mismatch(
    cfg: _ShadowConfig,
    mismatch_record: dict[str, Any],
    *,
    stock_result: Any,
    native_result: Any,
    native_error: BaseException | None,
    stock_error: BaseException | None,
) -> None:
    operation = mismatch_record["operation"]
    model_label = mismatch_record["model"]
    if native_error is not None:
        msg = (
            f"Stochelo shadow mismatch on {model_label}.{operation}: "
            f"native raised {type(native_error).__name__}: {native_error}"
        )
    elif stock_error is not None:
        msg = (
            f"Stochelo shadow mismatch on {model_label}.{operation}: "
            f"stock raised {type(stock_error).__name__}: {stock_error}"
        )
    else:
        msg = (
            f"Stochelo shadow mismatch on {model_label}.{operation}: "
            f"stock={mismatch_record.get('stock_preview')} "
            f"native={mismatch_record.get('native_preview')}"
        )

    logger.warning(msg, extra={"stochelo_shadow_mismatch": mismatch_record})

    handler = cfg.on_mismatch
    if callable(handler):
        handler(mismatch_record)
    elif handler == "raise":
        raise ShadowMismatchError(
            msg,
            operation=operation,
            model=model_label,
            stock_result=stock_result,
            native_result=native_result,
            native_error=native_error,
            stock_error=stock_error,
        )
