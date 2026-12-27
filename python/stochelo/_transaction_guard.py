from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING, Any

from django.db import NotSupportedError
from django.db.transaction import TransactionManagementError

if TYPE_CHECKING:
    from stochelo.async_wire import _AsyncTxState


_ACTIVE_ASYNC_TX: contextvars.ContextVar[dict[str, _AsyncTxState] | None] = (
    contextvars.ContextVar("stochelo_active_async_tx", default=None)
)


_SYNC_WORKER_TRANSACTIONS: dict[tuple[str, int], _AsyncTxState] = {}


def worker_owns_connection(conn: Any) -> bool:
    return any(
        owner.sync_connection is conn and owner.sync_atomic_stack
        for owner in tuple(_SYNC_WORKER_TRANSACTIONS.values())
    )


def guard_sync_query(conn: Any) -> None:
    active = _ACTIVE_ASYNC_TX.get()
    if not active and not _SYNC_WORKER_TRANSACTIONS:
        return
    state = active.get(conn.alias) if active else None
    if state is None:
        if worker_owns_connection(conn):
            raise TransactionManagementError(
                "Cannot query a worker connection owned by another aatomic() block."
            )
    elif state.tx is not None:
        raise NotSupportedError(
            f"Synchronous queries on {conn.alias!r} cannot use the native aatomic() transaction. "
            "Use the async ORM on this alias."
        )
    elif state.sync_connection is not conn:
        raise TransactionManagementError(
            "Cannot query a different worker from the current aatomic() block."
        )
    elif state.local_scope.get() is not state.active_scope and (
        not state.sync_atomic_stack or state.local_scope.get() is not state.sync_atomic_stack[-1].scope
    ):
        raise TransactionManagementError(
            "Cannot use this transaction from outside its current aatomic() block."
        )
