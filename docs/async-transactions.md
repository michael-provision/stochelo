# Async transactions

Use `async with stochelo.aatomic()` to commit a group of Django async ORM operations together. It works on PostgreSQL and SQLite. For synchronous code, keep using Django's `transaction.atomic()`.

## Publish an article once

This PostgreSQL example assumes an `Article` model with a boolean `published` field. Add Stochelo to [`INSTALLED_APPS`](../README.md#get-started) first. In a standalone Django script, you can call `stochelo.install()` after `django.setup()` instead.

```python
import stochelo
from blog.models import Article

async def publish_article(article_id):
    async with stochelo.aatomic():
        article = await Article.objects.select_for_update().aget(pk=article_id)
        if article.published:
            return False
        await Article.objects.filter(pk=article_id).aupdate(published=True)
        return True
```

PostgreSQL locks the selected row until the transaction ends. If another caller tries to publish the same article, it waits, sees the new state and returns `False`. SQLite does not provide the same row locking behavior.

`aatomic(using="default", savepoint=True, durable=False)` also works as a decorator. With multiple databases, use the same alias for the block, the queryset's `.using()` and any commit callbacks.

## Keep operations on one connection

Inside a native PostgreSQL transaction, use Django's async ORM methods on that alias. These include `aget()`, `acount()`, `aexists()`, `aaggregate()`, `acreate()`, `aupdate()`, `adelete()`, `abulk_create()`, `abulk_update()` and `asave()`. For lists, use `await stochelo.alist(queryset)` or an async comprehension. Use `aiterator()` to stream rows.

A synchronous database call through `sync_to_async()` or `asyncio.to_thread()` would use another connection. It could miss pending writes or commit a change that survives rollback. Stochelo raises `django.db.NotSupportedError` for these calls and for Django fallbacks that would leave the transaction. Independent database aliases keep their own behavior.

- Standard many-to-many managers can add, remove, clear and replace links and create or update related objects using automatically generated join tables. Custom through models, nonempty `through_defaults` and `m2m_changed` listeners need Django's fallback.
- Standard reverse foreign-key managers can write through the active transaction, including individual saves with `bulk=False`. Custom managers, overridden saves and save signals can require a fallback.

## Run callbacks after commit

Register a synchronous callback with `transaction.on_commit(func, using=alias)` inside the async block. Stochelo runs it on Django's thread-sensitive worker after PostgreSQL confirms a native commit. A savepoint rollback discards callbacks registered inside that savepoint.

A failing callback cannot undo a commit. Use `robust=True` if Django should log the exception and continue with later callbacks.

When Django owns the connection, Stochelo queues registration on its worker. If registration fails, the block rolls back and raises the error on exit. You can also use `await sync_to_async(transaction.on_commit)(func, using=alias)` on the owning worker.

## Nest blocks and tasks

Finish nested blocks in reverse order. Await a child savepoint before reusing its parent. A sibling task that accesses the parent during a child savepoint gets `TransactionManagementError`. Leaving the parent first rolls back the transaction.

Tasks started inside the block inherit its transaction. Await their writes before exiting. If a write is still running on the native connection when a block or savepoint exits, Stochelo rolls back the transaction and raises `TransactionManagementError` on normal exit. A pending write on a Django worker rolls back its block.

Reads can run concurrently within a block. Independent outer transactions on separate Django workers can overlap. Transactions sharing a worker and alias take turns.

## Mix synchronous and async code

When calling async code inside a synchronous transaction, use `asgiref.sync.async_to_sync()`. It lets a nested `aatomic()` on the same alias share the caller's connection and savepoints. Entering that block with `asyncio.run()` raises `NotSupportedError`.

With the direct driver, SQLite also supports `aget_or_create()` and ordinary `async for` queryset iteration through `asyncio.run()` inside a single Django `atomic()` transaction without database routers. These operations and subsequent thread-sensitive calls in the same task use the caller's connection. A cancelled operation that has started on the worker marks the transaction for rollback. Other fallbacks can still raise `NotSupportedError` if they would leave the transaction.

A new PostgreSQL `aatomic()` uses a Django worker when shadow mode is active, acceleration is disabled or the circuit breaker is open. Turning on shadow mode during a native transaction leaves the current connection in place. Comparisons start with the next outer block.

On a Django worker, `await sync_to_async(rows.create)(...)` can share its transaction. Enter `asgiref.sync.ThreadSensitiveContext` before `aatomic()` if you use it. Switching workers or accessing the connection from an unrelated task raises `TransactionManagementError`.

SQLite also supports standalone `aatomic()` blocks without installing the global integration. Stochelo temporarily guards async queries and prefetches, then restores the original methods after the last block exits unless the full integration is installed.

## Handle cancellation

- A cancelled read waiting for a connection leaves the transaction usable. If cancelling a running read forces Stochelo to discard the connection, the transaction loses its writes and callbacks. A normal outer exit raises `TransactionManagementError`. An exception already leaving the block propagates unchanged.
- Cancelling a native PostgreSQL write after dispatch rolls back its savepoint or transaction, even when your code catches `CancelledError`. Callbacks in the rolled-back scope are discarded. Cancelling a write that has started on a Django worker marks the block for rollback.
- An async write borrowing a synchronous PostgreSQL session waits for a running database write to finish before rollback. A blocked query can delay cancellation. A queued write can be cancelled before it starts.
- Stochelo checks for cancellation before commit or savepoint release. Cancellation during savepoint release can force the enclosing block to roll back. **Once the outer commit starts, the write may persist even if the caller receives `CancelledError`.** Check the outcome before retrying.
