from __future__ import annotations

import copy
from typing import Any

_OPS_EMPTY: Any = None


def _push_op(ops: Any, op_kind: str, payload: Any) -> tuple[Any, str, Any]:
    return (ops, op_kind, payload)


def _with_validated_query(ops: Any, query: Any, saw_values: bool) -> tuple[Any, str, Any]:
    """Keep one prepared Django query alongside the operations needed for native replay."""
    pending = []
    node = ops
    while node is not None and node[1] != "validated":
        pending.append(node)
        node = node[0]
    if node is not None:
        ops = node[0]
        for _, kind, payload in reversed(pending):
            ops = _push_op(ops, kind, payload)
    return _push_op(ops, "validated", (query, saw_values))


def _has_ops(ops: Any) -> bool:
    return ops is not None and ops != ()


def _iter_ops(
    ops: Any, *, stop_at: str | None = None, include_validated: bool = False
) -> tuple[tuple[str, Any], ...]:
    if ops is None:
        return ()
    rev: list[tuple[str, Any]] = []
    node = ops
    while node is not None:
        if node[1] == "validated" and not include_validated:
            if stop_at == "resolved":
                rev.append(("resolved", node[2]))
                break
            node = node[0]
            continue
        rev.append((node[1], node[2]))
        if node[1] == stop_at:
            break
        node = node[0]
    rev.reverse()
    return tuple(rev)


def _ordering_terms(ops: Any) -> tuple[Any, ...]:
    """Follow the branch whose explicit ordering Django's Query.combine() keeps."""
    while ops is not None:
        ops, kind, payload = ops
        if kind == "order_by":
            return payload
        if kind == "combine":
            rhs = payload[1]
            if rhs._native_plan is not None and rhs._native_plan.has_explicit_nonempty_ordering():
                ops = rhs._native_ops
    return ()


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
