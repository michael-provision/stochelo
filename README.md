# stochelo

A drop-in Rust engine for the Django ORM.

**Requires Python 3.12+ and Django 6.0+.**

`stochelo` compiles Django `QuerySet` operations to SQL and hydrates `Model` instances directly in Rust, without modifying your models or queries. Anything outside the native engine falls back transparently to stock Django, so you can adopt it incrementally on an existing codebase.

Named after Stochelo Rosenberg, carrying Django Reinhardt's tradition forward.

## Install

Prebuilt wheels are published for macOS (`arm64`), Linux glibc (`manylinux2014` `x86_64` and `aarch64`), and Alpine Linux (`musllinux_1_2` `x86_64` and `aarch64`):

```bash
pip install stochelo
```

For `stochelo.backends.postgresql`, use the PostgreSQL extra to install Psycopg 3 with a bundled copy of libpq.

```bash
pip install "stochelo[postgresql]"
```

If pip can't find a matching `psycopg-binary` wheel, install the PostgreSQL client library (`libpq`) with your system package manager. Then install Stochelo with the Python implementation of Psycopg.

```bash
pip install stochelo "psycopg>=3.1.12,<4"
```

The base package works for SQLite and for projects that already provide Psycopg 3.1.12 or later in the 3.x series.

## Quick Start

Add `stochelo` to `INSTALLED_APPS`:

```python
# settings.py
INSTALLED_APPS = [
    "stochelo",
    # ...
]
```

Or enable it explicitly in Python:

```python
import stochelo

stochelo.install()  # or `with stochelo.patch_django():`
articles = list(Article.objects.select_related("author").filter(published=True)[:50])
```

You can also opt in one model at a time with `StocheloManager`:

```python
from django.db import models
from stochelo import StocheloManager

class Article(models.Model):
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=True)

    objects = StocheloManager()
```

## Rust Database Backends & Async PostgreSQL

For lower database I/O overhead (including inside `transaction.atomic()` and `ATOMIC_REQUESTS = True`), swap in `stochelo`'s Rust database backends and enable the direct wire driver:

```python
# settings.py
DATABASES = {
    "default": {
        "ENGINE": "stochelo.backends.postgresql",  # or "stochelo.backends.sqlite3"
        "NAME": "app_db",
        "ATOMIC_REQUESTS": True,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "sslmode": "verify-full",
            "prepare_threshold": None,  # Disable named prepared statements for PgBouncer transaction pooling
            "pool": {                   # Bounded, fork-safe sync connection pool
                "min_size": 2,
                "max_size": 16,
                "timeout": 30.0,
                "max_lifetime": 3600.0,
                "max_idle": 600.0,
            },
        },
    }
}

STOCHELO = {
    "ENABLED": True,
    "DIRECT_DRIVER": True,
    "PG_MAX_PREPARED_STATEMENTS": 256,
    "FAIL_OPEN": True,
}
```

For SQLite, Stochelo uses Python's SQLite library (3.49.1 or newer with extension loading enabled) when compatible so that Django and Rust connections coordinate file locks. At import, it loads the existing Stochelo module through a private in-memory connection. Application connections keep their extension settings. If Python's SQLite is too old or blocks extensions, the Rust backend uses bundled SQLite for its own databases. Configure all aliases before opening the database. Files shared with Django's SQLite backend or a custom connection factory use the Python driver in this fallback mode. Keep other SQLite clients on the same library when opening a file in the same process, as described in [SQLite's guidance on multiple copies](https://www.sqlite.org/howtocorrupt.html#multiple_copies_of_sqlite_linked_into_the_same_application).

PostgreSQL cursors support `executemany(..., returning=True)`. Use `nextset()` or `results()` to read each input's result, including an empty result when `ON CONFLICT DO NOTHING` skips a row. With autocommit enabled, the native driver rolls back its batch if the input iterator raises. Psycopg can commit earlier rows in that situation. Results already received describe the statements that ran and do not guarantee a commit.

With PostgreSQL server-side binding, some older Psycopg binary dumpers can silently change the sign of an out-of-range smallint or integer. Stochelo rejects those values before sending them to PostgreSQL. This also covers Django's standard server-binding cursor while Stochelo is installed. Custom cursor factories control their own parameter binding.

For PostgreSQL connections with an explicit `OPTIONS["cursor_factory"]` or a custom `OPTIONS["row_factory"]`, Stochelo uses Django's psycopg driver to preserve cursor callbacks and row conversion. Pooling on these aliases uses Django's pool options and requires `psycopg_pool`. Async ORM calls on these aliases run on Django's thread-sensitive worker, including inside `aatomic()`.

On an open Rust PostgreSQL connection you can assign a cursor subclass to `cursor_factory` to override methods such as `execute()` or `fetchone()`. It keeps the current session and transaction. For cursor extensions that need a libpq connection or explicit binary or prepared query modes, configure the factory in `OPTIONS` before opening the connection.

On PostgreSQL, async ORM queries (`alist`, `async for`, `aiterator`, `aget`, `acount`, `aexists`, `aaggregate`, `acreate`, `aupdate`, `adelete`, `abulk_create`, `abulk_update`, `Model.asave`, `Model.adelete`, `select_for_update`, and concurrent `prefetch_related`) run on a fork-safe, GIL-free `tokio-postgres` pool. Native async transactions via `async with stochelo.aatomic():` work across both PostgreSQL and SQLite, and async queries inside sync `transaction.atomic()` also stay on the Rust wire when using `stochelo.backends.postgresql`:

```python
import asyncio
import stochelo
from django.db.models import Avg

async def load_dashboard():
    total, recent, summary = await asyncio.gather(
        Article.objects.filter(published=True).acount(),
        stochelo.alist(Article.objects.select_related("author").order_by("-id")[:25]),
        Article.objects.filter(published=True).aaggregate(avg_score=Avg("score")),
    )
    return total, recent, summary

async def publish_article(article_id: int):
    async with stochelo.aatomic():
        article = await Article.objects.select_for_update().aget(pk=article_id)
        await Article.objects.filter(pk=article.pk).aupdate(published=True)
```

Call `stochelo.install()` before using `aatomic()` on PostgreSQL. Inside a native PostgreSQL transaction, use async ORM methods on that alias. A fallback to Django or a synchronous query through `sync_to_async()` or `asyncio.to_thread()` raises `django.db.NotSupportedError`. Those queries would use a separate connection and could miss pending writes or commit changes that survive a rollback. Other aliases keep their usual behavior.

`patch_django()` scopes may overlap. If a scope installs the patch, Stochelo waits for all scopes, native PostgreSQL transactions and running async ORM operations to finish before restoring Django. Calling `uninstall()` during that time returns immediately and defers restoration. An async call first awaited after restoration uses Django. If you stop reading an async iterator early, use `contextlib.aclosing()` to release its patch promptly.

With Stochelo installed, `transaction.on_commit(func, using=alias)` inside a native PostgreSQL `aatomic()` block runs the synchronous callback on Django's thread-sensitive worker after PostgreSQL confirms the commit. Rolling back a savepoint drops callbacks registered inside it. If a callback fails after commit, the database changes are already permanent. Use `robust=True` to log the exception and continue with later callbacks.

Inside a PostgreSQL `aatomic()` block, many-to-many managers can add, remove, clear and replace links and create or update related objects on the transaction's connection. This path supports Django's standard manager and automatically generated join tables. Custom through models, nonempty `through_defaults` and `m2m_changed` listeners still require Django's fallback and are guarded inside a native transaction.

Standard reverse foreign-key managers can also write through the active PostgreSQL transaction, including individual saves with `bulk=False`. Custom managers, overridden save methods and save signals retain the connection guard.

Inside a synchronous transaction, use `asgiref.sync.async_to_sync()` to call async code that may fall back to Django. With the direct driver enabled, `asyncio.run()` can reuse a supported Rust session, but Django's synchronous fallback would use a different connection. Stochelo raises `NotSupportedError` for that fallback so writes cannot escape a rollback and reads cannot miss pending changes.

When an async write borrows a direct PostgreSQL session inside Django's `transaction.atomic()`, cancellation waits for any running database write to finish before rolling back its scope. A blocked query can therefore delay cancellation. A write still queued for a worker can be cancelled before it starts.

When you enter `aatomic()` from a synchronous transaction on the same alias, `async_to_sync()` lets the block share the caller's connection and savepoints. Entering via `asyncio.run()` raises `NotSupportedError` because the block cannot reach that connection. An independent database alias still gets its own transaction.

If you use `asgiref.sync.ThreadSensitiveContext`, enter it before `aatomic()`. When a transaction uses a synchronous Django connection, switching to a different worker inside the block raises `TransactionManagementError` on the transaction's alias.

When shadow mode is enabled, the runtime switch is off, or the circuit breaker is open, a new PostgreSQL `aatomic()` block uses Django's thread-sensitive worker. Enabling shadow mode during a native transaction leaves that transaction on its existing connection. Shadow comparisons start with the next outer block.

Inside `aatomic()` you can call `transaction.on_commit(func, using=alias)` directly from the event loop on either transaction path. For a transaction on a Django worker, Stochelo queues registration on the owning connection. If registration fails, the block rolls back and raises the error on exit. Registration with `await sync_to_async(transaction.on_commit)(func, using=alias)` still works. Using another worker or an unrelated task to access the open transaction raises `TransactionManagementError`.

On Django workers, cancelling an async ORM write that has started marks its `aatomic()` block for rollback. Await child writes before leaving the block. Exiting normally with a write still pending rolls back that block and raises `TransactionManagementError`.

SQLite also supports `aatomic()` without `install()`. While a standalone block is active, Stochelo temporarily guards Django's async ORM calls and prefetch reads. It restores the original methods after the last block exits unless the full patch is installed.

When `aatomic()` uses a Django worker, `await sync_to_async(rows.create)(...)` can share its transaction on the owning worker. Unrelated tasks trying to use that worker connection raise `TransactionManagementError`. Tasks spawned inside the block inherit the transaction and must finish their queries before the block exits.

Await child tasks that write through a native PostgreSQL transaction before exiting the block. If a write is still in progress when a block or savepoint exits, Stochelo rolls back the transaction and raises `TransactionManagementError` on normal exit.

Nested `aatomic()` blocks on one connection must finish in order. Await a nested block before using its parent transaction again. A sibling task trying to use the parent while a savepoint is active gets `TransactionManagementError`. If the parent exits first, the transaction rolls back. Tasks can still run concurrent reads within the same block or open independent outer transactions. Outer blocks on separate Django workers can overlap on the same database alias. Blocks sharing a worker and alias take turns.

Cancelling a read while it waits for the transaction's connection leaves the transaction usable. If cancellation interrupts a running query and the connection must be discarded, all writes and commit callbacks in the transaction are lost. A normal exit from the outermost `aatomic()` then raises `TransactionManagementError`. An exception already leaving the block, including `CancelledError`, propagates unchanged.

If a native PostgreSQL write is cancelled after dispatch, Stochelo rolls back to the enclosing savepoint or rolls back the transaction. This applies even when the caller catches `CancelledError`. Commit callbacks registered in the rolled-back scope are discarded.

`aatomic()` checks for pending cancellation before starting a commit or releasing a savepoint. Cancellation during savepoint release can force the enclosing block to roll back. Once the outer commit has started, the write may persist even if the caller receives `CancelledError`. Check the outcome before retrying a write.

## Safe Production Rollout

`stochelo` includes built-in controls for gradual adoption and instant rollback:

- **Shadow mode**: Run `stochelo` alongside stock Django on a sample of reads, log any mismatches, and keep returning Django's results until you are ready to flip.
- **Fail-open read circuit breaker**: On unexpected native read faults, transparently serve the query through stock Django and trip a cooldown breaker (writes are never retried, and normal database/Django exceptions always propagate).
- **Kill-switch**: Set `STOCHELO_DISABLED=1` in the environment to bypass patching at startup, or toggle `stochelo.set_enabled(False)` at runtime.
- **Observability**: Sync and async direct-wire execution honors `DEBUG = True` / `CaptureQueriesContext` / `assertNumQueries`, `connection.execute_wrappers`, and monkey-patched `CursorWrapper.execute` hooks (Sentry, OpenTelemetry, `sqlcommenter`) with full span and `queries_log` parity.

```python
STOCHELO = {
    "ENABLED": True,
    "SHADOW_SAMPLE_RATE": 0.05,     # Verify 5% of reads against stock Django
    "SHADOW_ON_MISMATCH": "log",    # "log" | "raise" | callable
    "SHADOW_RETURN_NATIVE": False,  # Keep serving stock Django results during rollout
    "FAIL_OPEN": True,
    "FAIL_OPEN_THRESHOLD": 5,
    "FAIL_OPEN_COOLDOWN": 60.0,
}
```

Reads containing `Random()`, `order_by("?")`, `Now()`, `UUID4()` or `UUID7()` can produce different values each time they run. When a comparison or a fail-open retry would repeat one of these reads, Stochelo evaluates it once through Django.

Shadow comparisons and fail-open retries can run a read twice. When either feature could repeat a model's `pre_init`, `post_init`, custom `__init__()` or `from_db()`, Stochelo runs the query once through Django. This includes related objects. Stochelo also uses a single Django read when a prefetch target cannot be determined or uses a custom manager, or when a query contains `RawSQL`. A database function can have side effects even if it returns the same value each time.

Stochelo also reads model instances through Django once if the model or a loaded relation has custom field converters. For `values()` and `values_list()`, it checks the projected columns. This prevents repeated calls to application code in `from_db_value()` or a custom `get_db_converters()` chain.

A synchronous `iterator()` stream and a direct `prefetch_related_objects()` call run once. When shadow mode is active with `return_native=False`, Django serves the rows. An iterator selects the policy on its first read and keeps it for subsequent prefetch batches.

These reads do not increment the shadow comparison or fail-open recovery counts. Projections of ordinary fields and scalar reads such as `count()` remain eligible when their expressions are safe to repeat.

Inspect live coverage, circuit-breaker state, and pool metrics with `stochelo.get_telemetry()`, `stochelo.get_sync_pool_stats()`, and `stochelo.get_pool_stats()`.

## What's Supported

- **Reads & relations**: Filtering (`Q`/`~Q`, nested lookups, `Exists`, `Subquery`, `OuterRef`), `select_related`, pipelined & async `prefetch_related` (including `Prefetch`, `to_attr`, and `GenericForeignKey`), `values` / `values_list`, `only` / `defer`, `distinct` / `DISTINCT ON`, slicing, `select_for_update`, `iterator(chunk_size=...)`, `union` / `intersection` / `difference`, bitwise `|`/`&`/`^` combinators, concrete multi-table inheritance, proxy models, `CompositePrimaryKey`, and `fetch_mode()` (`FETCH_ONE`, `FETCH_PEERS`, `FETCH_RAISE`).
- **Expressions & aggregates**: Arithmetic and temporal math, `F`, `Value`, `RawSQL`, `Case`/`When`, `Coalesce`, `NullIf`, `Greatest`/`Least`, `Random`, math/string/hash/date/duration `Func` expressions, `JSONObject`, `JSONArray`, `JSONNull`, `UUID4`/`UUID7`, `Window` functions, `annotate` / `alias` / `aggregate` (`Count`, `Sum`, `Min`, `Max`, `Avg`, `StdDev`, `Variance`, `AnyValue`, `BitAnd`/`BitOr`/`BitXor`, PostgreSQL `StringAgg`/`ArrayAgg`/`JSONBAgg`/`BoolAnd`/`BoolOr`), and PostgreSQL full-text search & trigram lookups.
- **Writes & cascades**: `create`, `Model.save()`, `refresh_from_db`, `get_or_create`, `update_or_create`, `update`, `bulk_create` (with PostgreSQL binary `COPY` / `UNNEST` and conflict handling), `bulk_update`, multi-level cascade `delete()` (including `DB_CASCADE` / `DB_SET_NULL` / `DB_SET_DEFAULT`), and Django model signals.
- **Field types**: Standard numeric, text, boolean, temporal, `DecimalField`, `UUIDField`, `JSONField`, `BinaryField`, `FileField`/`ImageField`, `GenericIPAddressField`, `GeneratedField`, custom `Field.from_db_value` converters, PostgreSQL `ArrayField`, `RangeField`, `HStoreField`, `SearchVectorField`, plus safe text pass-through for custom domains, enums, composites, and extensions (`pgvector`, `ltree`, `citext`, etc.).
- **PostgreSQL & SQLite Rust backends**: Fork-safe bounded sync & async pools (with `psycopg_pool`-compatible `open`/`getconn`/`putconn`/`get_stats`), bounded LRU prepared-statement cache with `DEALLOCATE`, pure-Rust `rustls` TLS, PgBouncer transaction pooling (`prepare_threshold=None`), TCP pipelining for transactions/savepoints/prefetches, `psycopg.errors` parity, SQLite shared-memory/backup/authorizer/progress-handler support, and accelerated Django migrations & `post_migrate` sync.

## Benchmarks

Measured on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, SQLite 3.53.1, PostgreSQL 18.7). Benchmark scripts live in [`benchmarks/`](https://github.com/michael-provision/stochelo/tree/main/benchmarks).

| Workload | SQLite Stock | SQLite Stochelo | SQLite Speedup | Postgres Stock | Postgres Stochelo | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Select 100 `Model` rows | `354.0 us` | `64.0 us` | **5.53x** | `419.1 us` | `172.7 us` | **2.43x** |
| Select 500 `Model` rows | `1,347.6 us` | `255.1 us` | **5.28x** | `1,819.7 us` | `744.5 us` | **2.44x** |
| `select_related` 100 rows (300 models) | `842.3 us` | `191.0 us` | **4.41x** | `977.0 us` | `377.8 us` | **2.59x** |
| `Model.objects.get(pk=...)` | `99.2 us` | `23.1 us` | **4.30x** | `183.2 us` | `74.1 us` | **2.47x** |
| `filter().count()` / `exists()` | `141.0 us` | `32.6 us` | **4.33x** | `219.5 us` | `101.4 us` | **2.16x** |
| `prefetch_related` (100 parents x 5 children) | `4,575.6 us` | `633.8 us` | **7.22x** | `5,558.1 us` | `1,212.2 us` | **4.59x** |
| Inside `atomic()` (5-query batch) | `1,064.7 us` | `212.6 us` | **5.01x** | `1,477.2 us` | `581.0 us` | **2.54x** |
| Active Sentry-style APM instrumentation | `47.0 ms` | `11.1 ms` | **4.23x** | `39.2 ms` | `18.5 ms` | **2.12x** |
| `DEBUG = True` mixed ORM workload (direct wire) | `220.2 ms` | `103.4 ms` | **2.13x** | `130.5 ms` | `43.0 ms` | **3.04x** |
| `Model.refresh_from_db()` | `85.1 us` | `10.2 us` | **8.31x** | `137.2 us` | `66.1 us` | **2.08x** |
| `bulk_create()` (500 models) | `3,526.0 us` | `1,449.0 us` | **2.43x** | `4,659.5 us` | `2,277.4 us` | **2.05x** |
| `bulk_update()` (200 rows, 2 fields) | `16,200.4 us` | `332.6 us` | **48.71x** | `22,325.3 us` | `3,973.0 us` | **5.62x** |
| 200 sequential `CONN_MAX_AGE=0` PG requests (`OPTIONS["pool"]`) | N/A | N/A | N/A | `473.7 ms` | `20.0 ms` | **23.66x** |
| 20 concurrent async `alist(select_related[:25])` | N/A | N/A | N/A | `16.1 ms` | `3.1 ms` | **5.27x** |
| 20 concurrent async transactions (`stochelo.aatomic` + `select_for_update`) | N/A | N/A | N/A | `14.5 ms` | `4.0 ms` | **3.63x** |
| 16 concurrent async tasks under `DEBUG = True` | N/A | N/A | N/A | `20.0 ms` | `8.4 ms` | **2.39x** |

## Correctness & Verification

`stochelo` is verified at three layers:

1. **Official Django ORM test suites**: Run directly against Django's own ORM, migration, schema, and `contrib.postgres` test suites on both SQLite and live PostgreSQL 18 (over 4,800 official Django tests passing with 0 failures).
2. **Formal verification in Lean 4**: Core query, join, 3-valued `NULL` logic, expression, write, cascade, pool, and fail-open invariants are machine-checked in [`formal/Stochelo/`](https://github.com/michael-provision/stochelo/tree/main/formal/Stochelo) (zero `sorry`s, standard axioms only) and compiled into an executable reference oracle for 3-way Hypothesis fuzzing (`Lean 4 == Rust == Django`).
3. **Architecture notes & upstream bugs**: Design notes and two upstream Django 3-valued logic bugs uncovered by differential testing are documented in [`docs/`](https://github.com/michael-provision/stochelo/tree/main/docs).

## Development

```bash
# Build Lean 4 proofs and oracle
(cd formal && lake build)

# Create virtualenv and build the Rust extension
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python "django>=6.0" pytest hypothesis maturin "psycopg[binary]"
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --release

# Run Rust tests, Clippy, and Python test suites
cargo test --no-default-features
cargo clippy --no-default-features -- -D warnings
for f in tests/test_*.py; do .venv/bin/python -m pytest -q "$f"; done
```

PostgreSQL tests and benchmarks create and drop tables in their own `stochelo_test` database and refuse to run when `PGDATABASE` does not start with `stochelo`. Set `PGHOST` and `PGPORT` to use a dedicated PostgreSQL instance. The defaults are `localhost` and `5432`.

## License

MIT. See [LICENSE](https://github.com/michael-provision/stochelo/blob/main/LICENSE).
