from __future__ import annotations

import copy
from typing import Any

_OPS_EMPTY: Any = None


def _push_op(ops: Any, op_kind: str, payload: Any) -> tuple[Any, str, Any]:
    return (ops, op_kind, payload)


def _has_ops(ops: Any) -> bool:
    return ops is not None and ops != ()


def _iter_ops(ops: Any, *, stop_at: str | None = None) -> tuple[tuple[str, Any], ...]:
    if ops is None:
        return ()
    rev: list[tuple[str, Any]] = []
    node = ops
    while node is not None:
        rev.append((node[1], node[2]))
        if node[1] == stop_at:
            break
        node = node[0]
    rev.reverse()
    return tuple(rev)


def _has_op_kind(ops: Any, kinds: tuple[str, ...] | frozenset[str]) -> bool:
    node = ops
    while node is not None:
        if node[1] in kinds:
            return True
        node = node[0]
    return False


def _has_op_not_in(ops: Any, excluded: tuple[str, ...] | frozenset[str]) -> bool:
    node = ops
    while node is not None:
        if node[1] not in excluded:
            return True
        node = node[0]
    return False


def _deepcopy_ops(ops: Any, memo: dict[int, Any]) -> Any:
    if ops is None:
        return None
    obj_id = id(ops)
    if obj_id in memo:
        return memo[obj_id]
    entries: list[tuple[str, Any]] = []
    node = ops
    while node is not None:
        entries.append((node[1], node[2]))
        node = node[0]
    out: Any = None
    for i in range(len(entries) - 1, -1, -1):
        op_kind, payload = entries[i]
        out = (out, op_kind, copy.deepcopy(payload, memo))
    memo[obj_id] = out
    return out
