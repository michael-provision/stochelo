from collections import Counter
from dataclasses import dataclass, field
import threading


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


def record_native_execution(*, empty_short_circuit: bool = False) -> None:
    _STORE.record_native(empty_short_circuit=empty_short_circuit)


def record_fallback_execution(reason: str) -> None:
    _STORE.record_fallback(reason)


def get_telemetry() -> TelemetrySnapshot:
    return _STORE.snapshot()


def reset_telemetry() -> None:
    _STORE.reset()
