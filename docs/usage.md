# Using Stochelo with Django

The [quick start](../README.md#get-started) enables Stochelo across the project. You can try it on a smaller scale first. Keep your existing database engine while you compare results.

## Try a query in a shell

Before adding Stochelo to `INSTALLED_APPS`, open `python manage.py shell`. This example uses Django's built-in `contenttypes` app after its migrations have run.

```python
import stochelo
from django.contrib.contenttypes.models import ContentType

def model_names():
    return list(ContentType.objects.order_by("pk").values_list("model", flat=True))

expected = model_names()
with stochelo.patch_django():
    actual = model_names()

assert actual == expected
```

Build and evaluate the query inside the block. Otherwise you might measure a cached result or a query that runs after the block exits.

The patch affects the whole Python process. It can affect other requests running at the same time. Use the shell or a test process for this comparison. If you enable it with `stochelo.install()` in a script, call that after `django.setup()`.

Overlapping `patch_django()` blocks share one patch. When a block installs the patch, Stochelo restores Django after the last block, active native PostgreSQL transactions and running async operations finish. `uninstall()` defers restoration while these are active. An async call first awaited after restoration uses Django. Use `contextlib.aclosing()` when you stop consuming an async iterator early.

## Try one model

Leave Stochelo out of `INSTALLED_APPS` and give one model a second manager. Keep the default manager first so existing callers continue to use it.

```python
from django.db import models
from stochelo import StocheloManager

class Article(models.Model):
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=False)

    objects = models.Manager()
    accelerated = StocheloManager()
```

Compare `Article.objects.filter(published=True)` and `Article.accelerated.filter(published=True)`. Use an explicit ordering when comparing lists.

## Keep a model's primary key when using aliases

When you fetch a model, Stochelo keeps its stored primary key. For example, `Article.objects.annotate(pk=F("id") + 1).get(id=1)` still returns article 1 with `article.pk == 1`. Otherwise, saving the returned object could change article 2. This also applies to extra columns that share a name with part of a composite key.

Filters and explicit projections still use the expression. Use `.values("pk")` to read the calculated value or give it a name such as `next_id` to access both values on a model.

## Count rows when ordering by related fields

[Ordering by a field with multiple related values](https://docs.djangoproject.com/en/6.0/ref/models/querysets/#order-by) can return the same object several times. Suppose you add a many-to-many field called `tags` to `Article` and each tag has a name. An article with two tags appears twice in `Article.accelerated.order_by("tags__name")`.

Stochelo uses those rows for counts, aggregates and page existence checks, including when the order comes from `Meta.ordering`. This can differ from Django when it drops the ordering join. Clear the ordering with `.order_by()` to remove that join when only the sort needs it. If a filter also joins the tags, use `.order_by().values("pk").distinct().count()` to count unique articles.

## Check whether a group exists

If you select more columns after an aggregate, each combination of values can form a separate group. For example, this query counts reviews by book and score.

```python
from django.db.models import Count

scores = Book.objects.annotate(n=Count("reviews")).values("pk", "reviews__score", "n")
```

A book with two different scores contributes two rows. If each score occurs once, neither row matches `scores.filter(n__gt=1)`. Stochelo keeps the score in the grouping for `exists()`, `aexists()` and `Exists()`. Some Django versions drop it, which can change the result of a page check or the rows matched by a write. To count all reviews for each book, leave the score out of `values()`.

## Count distinct values

[Django includes ordering columns when it decides which rows are distinct](https://docs.djangoproject.com/en/6.0/ref/models/querysets/#distinct). A model's default ordering also applies. If two articles share a title and the query orders by primary key, `values("title").distinct()` can return that title twice.

Stochelo includes explicit ordering in distinct counts and aggregates. This can give a different result from Django's uncached `count()`. When only the model's default ordering applies, unsliced distinct counts and aggregates follow Django and ignore that ordering. Loading the query first can change the count because Django uses the cached rows.

To count unique titles alone, clear ordering first.

```python
unique_titles = Article.accelerated.order_by().values("title").distinct()
total = unique_titles.count()
```

## Choose columns after combining queries

For a union, intersection or difference, the columns used to sort rows can affect which rows are distinct. Stochelo keeps those columns in the query and returns one value per field requested by [`values_list()`](https://docs.djangoproject.com/en/6.0/ref/models/querysets/#values-list). Some Django versions also return the sort columns.

For example, `first.union(second).order_by("id").values_list("title")` returns one-element tuples. To include the ID, ask for `values_list("title", "id")`. Two rows with the same title and different IDs can still appear in either result.

## Compare reads before rollout

Add Stochelo to `INSTALLED_APPS` and set these options in `settings.py` to sample 5% of eligible reads. Stochelo runs those reads through both engines and logs differences. Django supplies the read results to your application.

```python
STOCHELO = {
    "SHADOW_SAMPLE_RATE": 0.05,
    "SHADOW_ON_MISMATCH": "log",
    "SHADOW_RETURN_NATIVE": False,
}
```

Sampling adds database work. Start in staging and check `stochelo.get_shadow_telemetry()` for `checked`, `matched`, `mismatched` and `native_errors`. Concurrent writes can change rows between the two reads. Set `SHADOW_ON_MISMATCH` to `"raise"` in tests or pass a callable to record differences.

**Shadow mode compares reads only. Writes still run.** With `SHADOW_RETURN_NATIVE=False`, Django applies the queryset filters for `update()`, `bulk_update()`, `delete()`, `get_or_create()` and `update_or_create()`, even when a read isn't sampled. Stochelo never replays a write for comparison.

Remove the shadow settings and restart when you're ready for Stochelo to serve reads.

### Which reads can run twice?

Stochelo runs a read once through Django when comparison or recovery could repeat a side effect or produce different values. Examples include the following.

- Random ordering, `Random()`, `Now()`, `UUID4()`, `UUID7()` and `RawSQL`.
- Model construction that calls `pre_init`, `post_init`, custom `__init__()` or `from_db()`, including on related objects.
- Custom field conversion through `from_db_value()` or `get_db_converters()`. For `values()` and `values_list()`, the selected columns determine eligibility.
- Prefetches with a custom manager or a target that Stochelo cannot identify.

These reads don't increment the comparison or recovery counts. Ordinary field projections and scalar reads such as `count()` can still qualify.

A synchronous `iterator()` stream and a direct call to `prefetch_related_objects()` run once. Django serves these reads when shadow mode uses `SHADOW_RETURN_NATIVE=False`. The iterator chooses its policy on the first read and keeps it for later prefetch batches.

### Recover from an unexpected read failure

By default, `FAIL_OPEN` is off. To let Django retry eligible reads after an unexpected native fault, add these entries to your existing `STOCHELO` dictionary.

```python
STOCHELO.update({
    "FAIL_OPEN": True,
    "FAIL_OPEN_THRESHOLD": 5,
    "FAIL_OPEN_COOLDOWN": 60.0,
})
```

The threshold and cooldown control when Stochelo temporarily routes work to Django and how long it waits before trying again. Normal Django and database exceptions still reach your code. Stochelo never retries writes through this mechanism.

Use `stochelo.get_telemetry()` to see native executions, fallback reasons, recoveries and circuit breaker state. `stochelo.set_enabled(False)` disables acceleration in the current process. To disable the app integration across workers, set `STOCHELO_DISABLED=1` and restart them. Changing the database driver requires restoring the previous `DATABASES` settings too.

## Optional database backends

The standard Django backends work for the [quick start](../README.md#get-started). Stochelo also provides database drivers written in Rust. Test the driver change separately from the ORM change, especially if you use transactions, custom cursors or pooling.

### PostgreSQL

On Django 6.0 with PostgreSQL 18 or newer, Stochelo follows Django 6.1 when inspecting constraints. `get_constraints()` omits [column `NOT NULL` entries](https://www.postgresql.org/docs/18/catalog-pg-constraint.html). Use `get_table_description()` and each field’s `null_ok` to check which columns accept nulls. This applies to both PostgreSQL backends while Stochelo is enabled.

With Stochelo in `INSTALLED_APPS`, keep the existing connection details and change the engine. The direct driver lets supported queries use the Rust connection, including inside `transaction.atomic()` and requests wrapped by `ATOMIC_REQUESTS`.

```python
DATABASES["default"]["ENGINE"] = "stochelo.backends.postgresql"
STOCHELO = {"DIRECT_DRIVER": True}
```

If you already have a `STOCHELO` dictionary, add the setting to it. Preserve your existing host, port, credentials and TLS options.

To reuse connections across synchronous requests, configure a pool. Set its size according to the connection budget for **each worker process**. Account for the async pool separately.

```python
db = DATABASES["default"]
db["CONN_MAX_AGE"] = 0
db.setdefault("OPTIONS", {})["pool"] = {
    "min_size": 2,
    "max_size": 16,
    "timeout": 30.0,
    "max_lifetime": 3600.0,
    "max_idle": 600.0,
}
```

The async pool uses `ASYNC_POOL_MAX_SIZE`, `ASYNC_POOL_IDLE_TIMEOUT`, `ASYNC_POOL_MAX_LIFETIME` and `ASYNC_POOL_ACQUIRE_TIMEOUT` in `STOCHELO`. Timeouts are in seconds. Check usage with `stochelo.get_sync_pool_stats()` and `stochelo.get_pool_stats()`.

For PgBouncer transaction pooling, set `DATABASES["default"]["OPTIONS"]["prepare_threshold"] = None` to turn off named prepared statements. Otherwise, `STOCHELO["PG_MAX_PREPARED_STATEMENTS"]` limits the prepared statement cache and defaults to 256.

#### Installing with system libpq

The PostgreSQL extra installs Psycopg 3 with its bundled client library. A compatible `psycopg-binary` wheel may be unavailable, for example on older ARM64 Linux systems with Python 3.15. Install PostgreSQL's client library (`libpq`) with your system package manager, then use the Python implementation of Psycopg.

```bash
python -m pip install stochelo "psycopg>=3.1.12,<4"
```

#### PostgreSQL cursor behavior

- With `executemany(..., returning=True)`, call `nextset()` or `results()` to read each input's result. A row skipped by `ON CONFLICT DO NOTHING` produces an empty result. If the input iterator raises during autocommit, the native driver rolls back its batch. Psycopg may have committed earlier rows. Receiving a result does not confirm a commit.
- Some older Psycopg binary adapters change the sign of an out-of-range integer with server-side binding. Stochelo rejects these values before sending them. This also covers Django's standard server-binding cursor while Stochelo is installed. Custom cursor factories control their own binding.
- Setting `cursor_factory` or a custom `row_factory` in `OPTIONS` selects Django's Psycopg driver to preserve callbacks and conversions. Pooling then requires `psycopg_pool`. Async ORM calls on this alias run on Django's thread-sensitive worker, including inside `aatomic()`.
- Assigning a cursor subclass to `cursor_factory` on an open Rust connection preserves its session and transaction. For extensions that need a libpq connection, binary mode or explicit prepared queries, configure the factory in `OPTIONS` before connecting.

### SQLite

Keep the same database name and change the engine in `settings.py`.

```python
DATABASES["default"]["ENGINE"] = "stochelo.backends.sqlite3"
STOCHELO = {"DIRECT_DRIVER": True}
```

Configure all aliases before opening the database. When Python's SQLite is at least 3.49.1 and allows extension loading, Stochelo uses the same SQLite library to coordinate file locks. It loads the module through a private in-memory connection at import time. Application connections retain their extension settings.

If the library is older or blocks extensions, the Rust backend uses bundled SQLite for its own databases. In that case, files shared with Django's SQLite backend or a custom connection factory use the Python driver. Keep other clients in the process on the same SQLite library when they use the same file. See [SQLite's guidance on using multiple copies](https://www.sqlite.org/howtocorrupt.html#multiple_copies_of_sqlite_linked_into_the_same_application).

## Supported operations

The following are examples of supported Django features. The exact query, database and Django version determine which parts run in Rust. When a fallback would leave a native PostgreSQL transaction, [the transaction rules](async-transactions.md) apply.

| Area | Examples |
| --- | --- |
| Reading rows | Filters, `Q`, nested lookups, `values()`, `values_list()`, `only()`, `defer()`, slicing, distinct rows, iterators and row locking |
| Relationships | `select_related()`, `prefetch_related()`, `Prefetch`, generic foreign keys, multi-table inheritance, proxy models, composite primary keys and fetch modes |
| Combining queries | `Exists`, `Subquery`, `OuterRef`, unions, intersections, differences and boolean combinations |
| Expressions | `F`, `Case`, casts, arithmetic, date and text functions, JSON, annotations, window functions and aggregates |
| Writes | Model saves, refreshes, updates, bulk operations, conflict handling, cascade deletion and signals |
| Fields | Numbers, decimals, dates, durations, UUIDs, JSON, binary data, files, images, IP addresses, generated columns and custom converters |
| PostgreSQL | Arrays, ranges, hstore, full-text search, trigrams, JSON and array aggregates, and text representations of extension types |
| SQLite | Shared memory, backups, authorizers and progress handlers |

The direct drivers work with Django query logging, `CaptureQueriesContext`, `assertNumQueries` and execution wrappers. Use `stochelo.get_wire_telemetry()` and `stochelo.get_async_wire_telemetry()` to inspect driver activity.
