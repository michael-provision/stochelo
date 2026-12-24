from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import os
import random
import threading
import time
from typing import Any, NoReturn

from django.core.exceptions import ImproperlyConfigured

from stochelo._native import RustPgSession

DEFAULT_POOL_MIN_SIZE = 4
DEFAULT_POOL_MAX_SIZE = 16
DEFAULT_POOL_TIMEOUT = 30.0
DEFAULT_POOL_MAX_LIFETIME = 3600.0
DEFAULT_POOL_MAX_IDLE = 600.0
DEFAULT_POOL_MAX_WAITING = 0
DEFAULT_MAX_PREPARED_STATEMENTS = 256

_IGNORED_POOL_OPTIONS = frozenset(
    {"num_workers", "open", "name", "reconnect_timeout"}
)
_SUPPORTED_POOL_OPTIONS = frozenset(
    {
        "min_size",
        "max_size",
        "timeout",
        "max_lifetime",
        "max_idle",
        "max_waiting",
        "max_prepared_statements",
    }
    | _IGNORED_POOL_OPTIONS
)


def _raise_pool_operational_error(msg: str) -> NoReturn:
    try:
        import psycopg

        raise psycopg.OperationalError(msg)
    except ImportError:
        raise RuntimeError(msg) from None


def _raise_pool_timeout(msg: str) -> NoReturn:
    try:
        from psycopg_pool import PoolTimeout
    except ImportError:
        _raise_pool_operational_error(msg)
    raise PoolTimeout(msg)


def _parse_non_negative_int(name: str, val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ImproperlyConfigured(
            f"Invalid pool option {name!r}={val!r}: expected a non-negative integer."
        )
    return val


def _parse_positive_int(name: str, val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ImproperlyConfigured(
            f"Invalid pool option {name!r}={val!r}: expected an integer >= 1."
        )
    return val


def _parse_positive_float(name: str, val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ImproperlyConfigured(
            f"Invalid pool option {name!r}={val!r}: expected a positive number."
        )
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ImproperlyConfigured(
            f"Invalid pool option {name!r}={val!r}: expected a positive finite number."
        )
    return fval


def parse_max_prepared_statements(val: Any) -> int:
    if val is None:
        return DEFAULT_MAX_PREPARED_STATEMENTS
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ImproperlyConfigured(
            f"Invalid max_prepared_statements {val!r} specified. "
            "Use None or a non-negative integer."
        )
    return val


@dataclass(frozen=True)
class SyncPoolConfig:
    min_size: int = DEFAULT_POOL_MIN_SIZE
    max_size: int = DEFAULT_POOL_MAX_SIZE
    timeout: float = DEFAULT_POOL_TIMEOUT
    max_lifetime: float | None = DEFAULT_POOL_MAX_LIFETIME
    max_idle: float | None = DEFAULT_POOL_MAX_IDLE
    max_waiting: int = DEFAULT_POOL_MAX_WAITING
    max_prepared_statements: int = DEFAULT_MAX_PREPARED_STATEMENTS

    def cache_key(self) -> tuple[Any, ...]:
        return (
            self.min_size,
            self.max_size,
            self.timeout,
            self.max_lifetime,
            self.max_idle,
            self.max_waiting,
            self.max_prepared_statements,
        )


def parse_sync_pool_config(
    raw_pool: Any,
    *,
    default_max_prepared_statements: int = DEFAULT_MAX_PREPARED_STATEMENTS,
) -> SyncPoolConfig | None:
    if raw_pool is None or raw_pool is False:
        return None
    if raw_pool is True:
        return SyncPoolConfig(max_prepared_statements=default_max_prepared_statements)
    if not isinstance(raw_pool, Mapping):
        raise ImproperlyConfigured(
            f"Invalid OPTIONS['pool'] value {raw_pool!r}: expected bool or dict."
        )

    unknown = sorted(k for k in raw_pool if k not in _SUPPORTED_POOL_OPTIONS)
    if unknown:
        raise ImproperlyConfigured(
            f"Unsupported OPTIONS['pool'] key(s): {', '.join(unknown)}."
        )

    has_min = "min_size" in raw_pool and raw_pool["min_size"] is not None
    has_max = "max_size" in raw_pool and raw_pool["max_size"] is not None

    if has_min and has_max:
        min_size = _parse_non_negative_int("min_size", raw_pool["min_size"])
        max_size = _parse_positive_int("max_size", raw_pool["max_size"])
    elif has_max:
        max_size = _parse_positive_int("max_size", raw_pool["max_size"])
        min_size = min(DEFAULT_POOL_MIN_SIZE, max_size)
    elif has_min:
        min_size = _parse_non_negative_int("min_size", raw_pool["min_size"])
        max_size = max(min_size, DEFAULT_POOL_MAX_SIZE)
    else:
        min_size = DEFAULT_POOL_MIN_SIZE
        max_size = DEFAULT_POOL_MAX_SIZE

    if min_size > max_size:
        raise ImproperlyConfigured(
            f"Invalid pool options: min_size ({min_size}) cannot exceed max_size ({max_size})."
        )

    timeout = (
        _parse_positive_float("timeout", raw_pool["timeout"])
        if "timeout" in raw_pool and raw_pool["timeout"] is not None
        else DEFAULT_POOL_TIMEOUT
    )

    if "max_lifetime" in raw_pool:
        raw_lt = raw_pool["max_lifetime"]
        max_lifetime = None if raw_lt is None else _parse_positive_float("max_lifetime", raw_lt)
    else:
        max_lifetime = DEFAULT_POOL_MAX_LIFETIME

    if "max_idle" in raw_pool:
        raw_idle = raw_pool["max_idle"]
        max_idle = None if raw_idle is None else _parse_positive_float("max_idle", raw_idle)
    else:
        max_idle = DEFAULT_POOL_MAX_IDLE

    if "max_waiting" in raw_pool:
        raw_mw = raw_pool["max_waiting"]
        max_waiting = 0 if raw_mw is None else _parse_non_negative_int("max_waiting", raw_mw)
    else:
        max_waiting = DEFAULT_POOL_MAX_WAITING

    if "max_prepared_statements" in raw_pool:
        max_prepared = parse_max_prepared_statements(raw_pool["max_prepared_statements"])
    else:
        max_prepared = default_max_prepared_statements

    return SyncPoolConfig(
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_lifetime=max_lifetime,
        max_idle=max_idle,
        max_waiting=max_waiting,
        max_prepared_statements=max_prepared,
    )


@dataclass
class _PooledEntry:
    session: RustPgSession
    created_at: float
    expires_at: float | None
    last_used_at: float


class SyncPgPool:
    def __init__(
        self,
        *,
        alias: str,
        dsn: str,
        isolation_level: str | None,
        prepare_threshold: int | None,
        config: SyncPoolConfig,
        check: Callable[[RustPgSession], bool] | None = None,
    ) -> None:
        self.alias = alias
        self.dsn = dsn
        self.isolation_level = isolation_level
        self.prepare_threshold = prepare_threshold
        self.config = config
        self._check = check
        self._owner_pid = os.getpid()
        self._cond = threading.Condition(threading.Lock())
        self._idle: deque[_PooledEntry] = deque()
        self._in_use: dict[int, _PooledEntry] = {}
        self._active = 0
        self._waiters = 0
        self._closed = False
        self._acquires = 0
        self._releases = 0
        self._creates = 0
        self._discards = 0
        self._timeouts = 0

    @property
    def min_size(self) -> int:
        return self.config.min_size

    @property
    def max_size(self) -> int:
        return self.config.max_size

    @property
    def closed(self) -> bool:
        return self._closed

    def open(self) -> None:
        with self._cond:
            if self._closed:
                _raise_pool_operational_error("connection pool is closed")

    def _compute_expires_at(self, now: float) -> float | None:
        if self.config.max_lifetime is None:
            return None
        jittered = self.config.max_lifetime * random.uniform(0.9, 1.0)
        return now + jittered

    def _is_entry_expired(self, entry: _PooledEntry, now: float) -> bool:
        if entry.expires_at is not None and now >= entry.expires_at:
            return True
        if self.config.max_idle is not None and (now - entry.last_used_at) >= self.config.max_idle:
            return True
        return False

    def _create_session(self) -> RustPgSession:
        return RustPgSession(
            self.dsn,
            isolation_level=self.isolation_level,
            prepare_threshold=self.prepare_threshold,
            max_prepared_statements=self.config.max_prepared_statements,
        )

    @staticmethod
    def is_session_usable(session: RustPgSession) -> bool:
        return not session.is_closed() and session.is_usable()

    @staticmethod
    def _close_sessions_safely(sessions: list[RustPgSession], owner_pid: int) -> None:
        cur_pid = os.getpid()
        for sess in sessions:
            try:
                if cur_pid != owner_pid:
                    sess.discard_after_fork()
                else:
                    sess.close()
            except Exception:
                pass

    def _discard_active(self, session: RustPgSession) -> None:
        try:
            self._close_sessions_safely([session], self._owner_pid)
        finally:
            with self._cond:
                self._active -= 1
                self._discards += 1
                self._cond.notify()

    def acquire(self, timeout: float | None = None) -> RustPgSession:
        if os.getpid() != self._owner_pid:
            _raise_pool_operational_error(
                f"SyncPgPool created in PID {self._owner_pid} cannot be used in PID {os.getpid()}"
            )
        eff_timeout = self.config.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + eff_timeout

        while True:
            candidate: _PooledEntry | None = None
            should_create = False
            to_close: list[RustPgSession] = []

            with self._cond:
                if self._closed:
                    _raise_pool_operational_error("connection pool is closed")

                now = time.monotonic()
                while self._idle:
                    entry = self._idle.pop()
                    if self._is_entry_expired(entry, now):
                        to_close.append(entry.session)
                        self._discards += 1
                        continue
                    candidate = entry
                    self._active += 1
                    break

                if candidate is None:
                    if self._active < self.config.max_size:
                        self._active += 1
                        should_create = True
                    else:
                        if (
                            self.config.max_waiting > 0
                            and self._waiters >= self.config.max_waiting
                        ):
                            self._timeouts += 1
                            _raise_pool_operational_error(
                                "connection pool wait queue full "
                                f"(max_waiting={self.config.max_waiting})"
                            )
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.0:
                            self._timeouts += 1
                            _raise_pool_timeout(
                                f"connection pool acquire timed out after {eff_timeout:.3f}s "
                                f"(max_size={self.config.max_size})"
                            )
                        self._waiters += 1
                        try:
                            self._cond.wait(timeout=remaining)
                        finally:
                            self._waiters -= 1
                        continue

            if to_close:
                self._close_sessions_safely(to_close, self._owner_pid)

            if candidate is not None:
                alive = False
                try:
                    alive = (self._check or self.is_session_usable)(candidate.session)
                except Exception:
                    alive = False
                except BaseException:
                    self._discard_active(candidate.session)
                    raise

                if alive:
                    close_after = False
                    with self._cond:
                        if self._closed:
                            self._active -= 1
                            self._discards += 1
                            self._cond.notify_all()
                            close_after = True
                        else:
                            candidate.last_used_at = time.monotonic()
                            self._in_use[id(candidate.session)] = candidate
                            self._acquires += 1
                    if close_after:
                        self._close_sessions_safely([candidate.session], self._owner_pid)
                        _raise_pool_operational_error("connection pool is closed")
                    return candidate.session

                self._discard_active(candidate.session)
                continue

            if should_create:
                try:
                    session = self._create_session()
                except BaseException:
                    with self._cond:
                        self._active -= 1
                        self._cond.notify()
                    raise

                now = time.monotonic()
                entry = _PooledEntry(
                    session=session,
                    created_at=now,
                    expires_at=self._compute_expires_at(now),
                    last_used_at=now,
                )
                close_after = False
                with self._cond:
                    if self._closed:
                        self._active -= 1
                        self._discards += 1
                        self._cond.notify_all()
                        close_after = True
                    else:
                        self._in_use[id(session)] = entry
                        self._creates += 1
                        self._acquires += 1
                if close_after:
                    self._close_sessions_safely([session], self._owner_pid)
                    _raise_pool_operational_error("connection pool is closed")
                return session

    def release(self, session: RustPgSession, *, discard: bool = False) -> None:
        if os.getpid() != self._owner_pid:
            try:
                session.discard_after_fork()
            except Exception:
                pass
            return

        with self._cond:
            entry = self._in_use.pop(id(session), None)
            if entry is None:
                return
            pool_closed = self._closed

        now = time.monotonic()
        keep = not discard and not pool_closed
        if keep and entry.expires_at is not None and now >= entry.expires_at:
            keep = False
        if keep:
            try:
                keep = bool(session.reset_for_pool())
            except Exception:
                keep = False
            except BaseException:
                self._discard_active(session)
                raise

        if not keep:
            self._close_sessions_safely([session], self._owner_pid)
            with self._cond:
                self._active -= 1
                self._releases += 1
                self._discards += 1
                self._cond.notify()
            return

        close_after = False
        with self._cond:
            if self._closed:
                self._active -= 1
                self._releases += 1
                self._discards += 1
                self._cond.notify_all()
                close_after = True
            else:
                entry.last_used_at = time.monotonic()
                self._idle.append(entry)
                self._active -= 1
                self._releases += 1
                self._cond.notify()

        if close_after:
            self._close_sessions_safely([session], self._owner_pid)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            to_close = [entry.session for entry in self._idle]
            self._idle.clear()
            self._cond.notify_all()
        if to_close:
            self._close_sessions_safely(to_close, self._owner_pid)

    def _discard_after_fork(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._closed = True
        sessions = [e.session for e in self._idle] + [e.session for e in self._in_use.values()]
        self._idle.clear()
        self._in_use.clear()
        self._active = 0
        self._waiters = 0
        for sess in sessions:
            try:
                sess.discard_after_fork()
            except Exception:
                pass

    def get_stats(self) -> dict[str, int]:
        with self._cond:
            active = self._active
            idle = len(self._idle)
            return {
                "active": active,
                "idle": idle,
                "total": active + idle,
                "acquires": self._acquires,
                "releases": self._releases,
                "creates": self._creates,
                "discards": self._discards,
                "timeouts": self._timeouts,
                "waiters": self._waiters,
                "pid": os.getpid(),
            }


_REGISTRY_LOCK = threading.Lock()
_POOLS: dict[tuple[int, tuple[Any, ...]], SyncPgPool] = {}
_ARCHIVED_STATS: dict[tuple[int, str], dict[str, int]] = {}
_FORK_REGISTERED = False


def _empty_archived() -> dict[str, int]:
    return {
        "acquires": 0,
        "releases": 0,
        "creates": 0,
        "discards": 0,
        "timeouts": 0,
    }


def _archive_pool_stats(pid: int, pool: SyncPgPool) -> None:
    snap = pool.get_stats()
    bucket = _ARCHIVED_STATS.setdefault((pid, pool.alias), _empty_archived())
    for k in ("acquires", "releases", "creates", "discards", "timeouts"):
        bucket[k] += snap[k]


def _reset_sync_pools_after_fork() -> None:
    global _REGISTRY_LOCK
    _REGISTRY_LOCK = threading.Lock()
    inherited = list(_POOLS.values())
    _POOLS.clear()
    _ARCHIVED_STATS.clear()
    for pool in inherited:
        try:
            pool._discard_after_fork()
        except Exception:
            pass


def _ensure_fork_hook() -> None:
    global _FORK_REGISTERED
    if _FORK_REGISTERED:
        return
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=_reset_sync_pools_after_fork)
    _FORK_REGISTERED = True


_ensure_fork_hook()


def get_or_create_sync_pool(
    *,
    alias: str,
    dsn: str,
    isolation_level: str | None,
    prepare_threshold: int | None,
    config: SyncPoolConfig,
    check: Callable[[RustPgSession], bool] | None = None,
) -> SyncPgPool:
    pid = os.getpid()
    pool_key = (
        alias,
        dsn,
        isolation_level,
        prepare_threshold,
        config.cache_key(),
        check,
    )
    full_key = (pid, pool_key)
    with _REGISTRY_LOCK:
        pool = _POOLS.get(full_key)
        if pool is not None and not pool.closed:
            return pool
        pool = SyncPgPool(
            alias=alias,
            dsn=dsn,
            isolation_level=isolation_level,
            prepare_threshold=prepare_threshold,
            config=config,
            check=check,
        )
        _POOLS[full_key] = pool
        return pool


def close_sync_pools(alias: str | None = None) -> None:
    pid = os.getpid()
    to_close: list[SyncPgPool] = []
    with _REGISTRY_LOCK:
        stale_keys = [
            key
            for key, pool in _POOLS.items()
            if key[0] == pid and (alias is None or pool.alias == alias)
        ]
        for key in stale_keys:
            pool = _POOLS.pop(key)
            to_close.append(pool)
    for pool in to_close:
        try:
            pool.close()
        finally:
            with _REGISTRY_LOCK:
                _archive_pool_stats(pid, pool)


def get_sync_pool_stats(alias: str | None = None) -> dict[str, int]:
    pid = os.getpid()
    totals = {
        "active": 0,
        "idle": 0,
        "total": 0,
        "acquires": 0,
        "releases": 0,
        "creates": 0,
        "discards": 0,
        "timeouts": 0,
        "waiters": 0,
        "pid": pid,
    }
    with _REGISTRY_LOCK:
        live_pools = [
            pool
            for key, pool in _POOLS.items()
            if key[0] == pid and (alias is None or pool.alias == alias)
        ]
        archived = [
            bucket
            for (b_pid, b_alias), bucket in _ARCHIVED_STATS.items()
            if b_pid == pid and (alias is None or b_alias == alias)
        ]
        for bucket in archived:
            for k in ("acquires", "releases", "creates", "discards", "timeouts"):
                totals[k] += bucket[k]

    for pool in live_pools:
        snap = pool.get_stats()
        for k in (
            "active",
            "idle",
            "total",
            "acquires",
            "releases",
            "creates",
            "discards",
            "timeouts",
            "waiters",
        ):
            totals[k] += snap[k]
    return totals


def reset_sync_pool_stats() -> None:
    pid = os.getpid()
    with _REGISTRY_LOCK:
        for key in [k for k in _ARCHIVED_STATS if k[0] == pid]:
            del _ARCHIVED_STATS[key]
        pools = [pool for key, pool in _POOLS.items() if key[0] == pid]
    for pool in pools:
        with pool._cond:
            pool._acquires = 0
            pool._releases = 0
            pool._creates = 0
            pool._discards = 0
            pool._timeouts = 0


atexit.register(close_sync_pools)
