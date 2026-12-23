import asyncio
from typing import Any
import weakref

from asgiref.sync import async_to_sync
from django.db.backends.signals import connection_created
from django.dispatch.dispatcher import _make_id as _make_signal_id


def send_parent_connection_created(connection: Any, parent_sender: type) -> None:
    if connection.__class__ is parent_sender or not connection_created.receivers:
        return
    senderkey = _make_signal_id(parent_sender)
    matched: list[tuple[Any, Any, bool]] = []
    with connection_created.lock:
        connection_created._clear_dead_receivers()
        for entry in connection_created.receivers:
            if len(entry) == 4:
                (_receiverkey, r_senderkey), receiver, sender_ref, is_async = entry
            else:
                (_receiverkey, r_senderkey), receiver, is_async = entry
                sender_ref = None
            if r_senderkey == senderkey:
                matched.append((receiver, sender_ref, is_async))
    if not matched:
        return

    sync_receivers: list[Any] = []
    async_receivers: list[Any] = []
    for receiver, sender_ref, is_async in matched:
        if isinstance(receiver, weakref.ReferenceType):
            receiver = receiver()
            if receiver is None:
                continue
        if sender_ref is not None and sender_ref() is None:
            continue
        if is_async:
            async_receivers.append(receiver)
        else:
            sync_receivers.append(receiver)

    for receiver in sync_receivers:
        receiver(signal=connection_created, sender=parent_sender, connection=connection)
    if async_receivers:
        async def _asend() -> None:
            await asyncio.gather(
                *(
                    receiver(
                        signal=connection_created,
                        sender=parent_sender,
                        connection=connection,
                    )
                    for receiver in async_receivers
                )
            )

        async_to_sync(_asend)()
