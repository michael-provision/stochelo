from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
from typing import Any, Callable, Iterator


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
        self._native_executions = 0
        self._native_empty_short_circuits = 0
        self._fallback_executions = 0
        self._fallback_reasons: Counter[str] = Counter()

    def record_native(self, *, empty_short_circuit: bool = False) -> None:
        with self._lock:
            self._native_executions += 1
            if empty_short_circuit:
                self._native_empty_short_circuits += 1

    def record_fallback(self, reason: str) -> None:
        with self._lock:
            self._fallback_executions += 1
            self._fallback_reasons[reason] += 1

    def snapshot(self) -> TelemetrySnapshot:
        with self._lock:
            return TelemetrySnapshot(
                native_executions=self._native_executions,
                native_empty_short_circuits=self._native_empty_short_circuits,
                fallback_executions=self._fallback_executions,
                fallback_reasons=dict(self._fallback_reasons),
            )

    def reset(self) -> None:
        with self._lock:
            self._native_executions = 0
            self._native_empty_short_circuits = 0
            self._fallback_executions = 0
            self._fallback_reasons.clear()


_STORE = _TelemetryStore()
_TELEMETRY_LOCAL = threading.local()
_TELEMETRY_HOOK: Callable[[dict[str, Any]], Any] | None = None


def set_telemetry_hook(hook: Callable[[dict[str, Any]], Any] | None) -> None:
    global _TELEMETRY_HOOK
    if hook is not None and not callable(hook):
        raise ValueError("telemetry_hook must be callable or None.")
    _TELEMETRY_HOOK = hook


def get_telemetry_hook() -> Callable[[dict[str, Any]], Any] | None:
    return _TELEMETRY_HOOK


def is_telemetry_suppressed() -> bool:
    return getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0


@contextmanager
def suppress_telemetry() -> Iterator[None]:
    depth = getattr(_TELEMETRY_LOCAL, "suppress_depth", 0)
    _TELEMETRY_LOCAL.suppress_depth = depth + 1
    try:
        yield
    finally:
        _TELEMETRY_LOCAL.suppress_depth = depth


def record_native_execution(*, empty_short_circuit: bool = False) -> None:
    if getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0:
        return
    _STORE.record_native(empty_short_circuit=empty_short_circuit)
    hook = _TELEMETRY_HOOK
    if hook is not None:
        hook(
            {
                "event": "native_execution",
                "empty_short_circuit": empty_short_circuit,
            }
        )


def record_fallback_execution(reason: str) -> None:
    if getattr(_TELEMETRY_LOCAL, "suppress_depth", 0) > 0:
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
