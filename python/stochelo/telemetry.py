from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import itertools
import threading
from typing import Any, Callable, Iterator


def _read_counter(counter: itertools.count) -> int:
    return int(repr(counter)[6:-1])


@dataclass
class TelemetrySnapshot:
    native_executions: int
    native_empty_short_circuits: int
    fallback_executions: int
    fallback_reasons: dict[str, int] = field(default_factory=dict)

    @property
    def total_executions(self) -> int:
        return self.native_executions + self.fallback_executions

    @property
    def native_ratio(self) -> float:
        total = self.total_executions
        return self.native_executions / total if total else 0.0


class _TelemetryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._native_counter = itertools.count()
        self._native_empty_counter = itertools.count()
        self._fallback_executions = 0
        self._fallback_reasons: Counter[str] = Counter()

    def record_native(self, *, empty_short_circuit: bool = False) -> None:
        _NATIVE_EXEC_INC()
        if empty_short_circuit:
            _NATIVE_EMPTY_INC()

    def record_fallback(self, reason: str) -> None:
        with self._lock:
            self._fallback_executions += 1
            self._fallback_reasons[reason] += 1

    def snapshot(self) -> TelemetrySnapshot:
        with self._lock:
            return TelemetrySnapshot(
                native_executions=_read_counter(self._native_counter),
                native_empty_short_circuits=_read_counter(self._native_empty_counter),
                fallback_executions=self._fallback_executions,
                fallback_reasons=dict(self._fallback_reasons),
            )

    def reset(self) -> None:
        global _NATIVE_EXEC_INC, _NATIVE_EMPTY_INC
        with self._lock:
            self._native_counter = itertools.count()
            self._native_empty_counter = itertools.count()
            _NATIVE_EXEC_INC = self._native_counter.__next__
            _NATIVE_EMPTY_INC = self._native_empty_counter.__next__
            self._fallback_executions = 0
            self._fallback_reasons.clear()


_STORE = _TelemetryStore()
_NATIVE_EXEC_INC = _STORE._native_counter.__next__
_NATIVE_EMPTY_INC = _STORE._native_empty_counter.__next__
_TELEMETRY_LOCAL = threading.local()
_STATE_LOCK = threading.Lock()
_SUPPRESS_ACTIVE_THREADS = 0
_TELEMETRY_HOOK: Callable[[dict[str, Any]], Any] | None = None
_TELEMETRY_SLOW_PATH: bool = False


def set_telemetry_hook(hook: Callable[[dict[str, Any]], Any] | None) -> None:
    global _TELEMETRY_HOOK, _TELEMETRY_SLOW_PATH
    if hook is not None and not callable(hook):
        raise ValueError("telemetry_hook must be callable or None.")
    with _STATE_LOCK:
        _TELEMETRY_HOOK = hook
        _TELEMETRY_SLOW_PATH = (_TELEMETRY_HOOK is not None) or (_SUPPRESS_ACTIVE_THREADS > 0)


def get_telemetry_hook() -> Callable[[dict[str, Any]], Any] | None:
    return _TELEMETRY_HOOK


def is_telemetry_suppressed() -> bool:
    if _SUPPRESS_ACTIVE_THREADS == 0:
        return False
    return getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0


@contextmanager
def suppress_telemetry() -> Iterator[None]:
    global _SUPPRESS_ACTIVE_THREADS, _TELEMETRY_SLOW_PATH
    depth = getattr(_TELEMETRY_LOCAL, "suppress_depth", 0)
    if depth == 0:
        with _STATE_LOCK:
            _SUPPRESS_ACTIVE_THREADS += 1
            _TELEMETRY_SLOW_PATH = True
    _TELEMETRY_LOCAL.suppress_depth = depth + 1
    try:
        yield
    finally:
        _TELEMETRY_LOCAL.suppress_depth = depth
        if depth == 0:
            with _STATE_LOCK:
                _SUPPRESS_ACTIVE_THREADS -= 1
                _TELEMETRY_SLOW_PATH = (_TELEMETRY_HOOK is not None) or (
                    _SUPPRESS_ACTIVE_THREADS > 0
                )


def record_native_execution(*, empty_short_circuit: bool = False) -> None:
    if not _TELEMETRY_SLOW_PATH:
        _NATIVE_EXEC_INC()
        if empty_short_circuit:
            _NATIVE_EMPTY_INC()
        return
    if _SUPPRESS_ACTIVE_THREADS and getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0:
        return
    _NATIVE_EXEC_INC()
    if empty_short_circuit:
        _NATIVE_EMPTY_INC()
    hook = _TELEMETRY_HOOK
    if hook is not None:
        hook(
            {
                "event": "native_execution",
                "empty_short_circuit": empty_short_circuit,
            }
        )


def record_fallback_execution(reason: str) -> None:
    if _SUPPRESS_ACTIVE_THREADS and getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0:
        return
    _STORE.record_fallback(reason)
    hook = _TELEMETRY_HOOK
    if hook is not None:
        hook(
            {
                "event": "fallback_execution",
                "reason": reason,
            }
        )


def get_telemetry() -> TelemetrySnapshot:
    return _STORE.snapshot()


def reset_telemetry() -> None:
    _STORE.reset()
