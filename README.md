# stochelo

A faster, drop-in Rust engine for the Django ORM.

`stochelo` compiles Django `QuerySet` operations to SQL and hydrates Python `Model` instances directly in Rust, without touching your models or query code. Anything it does not support yet falls back transparently to stock Django, so you can adopt it safely on an existing codebase.

Named after Stochelo Rosenberg, carrying Django Reinhardt's tradition forward.

## Quick Start

Add `stochelo` to `INSTALLED_APPS`:

```python
# settings.py
INSTALLED_APPS = [
    "stochelo",
    # ...
]
```

Or enable it manually in Python:

```python
import stochelo

stochelo.install()  # or `with stochelo.patch_django():`
articles = list(Article.objects.select_related("author").filter(published=True)[:50])
```

You can also opt in one model at a time:

```python
from django.db import models
from stochelo import StocheloManager

class Article(models.Model):
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=True)

    objects = StocheloManager()
```

### Direct Rust Database Backends & Async PostgreSQL

For lower I/O overhead (including inside `transaction.atomic()` and `ATOMIC_REQUESTS = True`), swap in `stochelo`'s Rust database backends and enable the direct driver:

```python
# settings.py
DATABASES = {
    "default": {
        "ENGINE": "stochelo.backends.postgresql",  # or "stochelo.backends.sqlite3"
        "NAME": "app_db",
        "ATOMIC_REQUESTS": True,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "sslmode": "verify-full",     # disable | allow | prefer | require | verify-ca | verify-full
            "prepare_threshold": None,    # None disables named prepared statements (PgBouncer transaction pooling)
            "pool": {                     # Bounded fork-safe sync pool (Django OPTIONS["pool"] compatible)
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
    "FAIL_OPEN": True,                  # Read-only circuit breaker falls back to stock Django on native faults
    "FAIL_OPEN_THRESHOLD": 5,
    "FAIL_OPEN_COOLDOWN": 60.0,
    "ACCELERATE_MIGRATIONS": True,
    "ACCELERATE_POST_MIGRATE": True,
    "ASYNC_POOL_MAX_SIZE": 16,
    "ASYNC_POOL_IDLE_TIMEOUT": 300.0,
    "ASYNC_POOL_MAX_LIFETIME": 3600.0,
    "ASYNC_POOL_ACQUIRE_TIMEOUT": 30.0,
}
```

With PostgreSQL, async reads, iterators, `prefetch_related` (running independent lookups concurrently across the pool), `only()`/`defer()`, combinators (`union`/`intersection`/`difference`), linear MTI models, aggregates, and writes run on a fork-safe, GIL-free `tokio-postgres` pool (`alist`, `__aiter__` / `async for`, `aiterator`, `ain_bulk`, `aget`, `acount`, `aexists`, `afirst`, `alast`, `aearliest`, `alatest`, `acontains`, `aaggregate`, `acreate`, `aupdate`, `adelete`, `abulk_create`, `abulk_update`, `aget_or_create`, `aupdate_or_create`, `Model.asave`, `Model.adelete`, `Model.arefresh_from_db`; inspect pool metrics with `stochelo.get_pool_stats()`):

```python
import asyncio
import stochelo

async def load_dashboard():
    total, recent, summary = await asyncio.gather(
        Article.objects.filter(published=True).acount(),
        stochelo.alist(Article.objects.select_related("author").order_by("-id")[:25]),
        Article.objects.filter(published=True).aaggregate(avg_score=Avg("score")),
    )
    return total, recent, summary
```

### Safe Rollout, Kill-Switch & Fail-Open Circuit Breaker

Compare `stochelo` against stock Django on a sample of live traffic while still serving Django's results, and keep an instant runtime/env kill-switch (`STOCHELO_DISABLED=1` or `stochelo.set_enabled(False)`) plus an opt-in read circuit breaker (`FAIL_OPEN`) that falls back to stock Django on unexpected native read faults without ever retrying writes:

```python
# settings.py
STOCHELO = {
    "ENABLED": True,
    "SHADOW_SAMPLE_RATE": 0.05,     # Check 5% of read queries
    "SHADOW_ON_MISMATCH": "log",    # "log" | "raise" | callable
    "SHADOW_RETURN_NATIVE": False,  # Keep returning stock Django results while rolling out
    "FAIL_OPEN": True,              # Trip read fallback after consecutive native errors
    "FAIL_OPEN_THRESHOLD": 5,
    "FAIL_OPEN_COOLDOWN": 60.0,
}
```

Inspect runtime coverage, fail-open breaker counters, and sync/async pool metrics with `stochelo.get_telemetry()`, `stochelo.get_sync_pool_stats()`, and `stochelo.get_pool_stats()`. Prebuilt wheels ship for macOS (`arm64`), Linux glibc (`manylinux2014` `x86_64` and `aarch64`), and Alpine Linux (`musllinux_1_2` `x86_64` and `aarch64`).

## What It Supports

- **Reads, joins & relations**: `filter`, `exclude`, `Q`/`~Q` (compiled directly in Rust via `RustSchemaMeta` with a thread-local compiled SQL plan cache and Rust-side cached target-schema join hops across forward FKs, reverse FKs/O2Os, M2M 2-hop joins, `QuerySet` and `union`/`intersection`/`difference` combinators in `__in` subqueries including deferred `RelatedManager`/`ManyRelatedManager` subqueries, `Exists`/`~Exists`, `F()`/`OuterRef()` comparisons, `RelatedManager` deferred filters, annotated queryset field filters including rich and `UUID` annotations, `Aggregate(filter=Q(...))`, `TextChoices`/`IntegerChoices`, `UUIDField` / hyphenless UUID pattern lookups, `ForeignKey` instances, nested `Q`/`~Q`/`|`/`&`, all 15 standard lookups, and arbitrary Python iterables, dicts, and generators in `__in`), `FilteredRelation`, split overlapping and disjoint multi-valued reverse-FK/M2M joins across chained and sticky filters, `order_by` (including multi-valued reverse-FK/M2M ordering joins, joined `Meta.ordering` across forward FKs/O2Os, `Case`/`Coalesce` expressions, and `NULLS FIRST`/`NULLS LAST`), `reverse` (preserving `standard_ordering` across `order_by`), `distinct` / `DISTINCT ON`, slicing, fast local-column `values` / `values_list` (including `flat=True`, `named=True`, alias-shadowed `values().annotate()`, `union().values_list().order_by()`, debug-cursor `AS "rel__col"` aliases, and multi-hop M2M/reverse PK paths), `count`, `exists`, `get`, `first`, `last` (via direct `LIMIT 1`), `in_bulk`, `earliest`, `latest`, `contains`, `explain` (including `format` and backend options), `only`/`defer` (including MTI and proxy-over-MTI), `iterator(chunk_size=...)` (with named PostgreSQL server-side streaming cursors), `select_for_update` (including `of=("self", ...)` with `values`/`values_list`/`exists`), multi-hop and recursive no-arg `select_related`, `prefetch_related` (Rust-side bucketing and relation attachment, single-connection PostgreSQL TCP pipelining for independent multi-lookup prefetches and multi-`ContentType` `GenericForeignKey` / `GenericPrefetch` batches, concurrent `asyncio.gather` async prefetching on `tokio-postgres`, evaluated, nested, and chained `Prefetch`, `to_attr`, standalone `prefetch_related_objects`, linear MTI targets, recursive M2M, custom managers, deferred `Prefetch`, rich/UUID PKs), non-poisoning read-only `qs.query` shadow inspection (with mutation & container-drift invalidation), `QuerySet.__deepcopy__` and `Subquery.__deepcopy__`, extended import-time `sql.Query` recovery (including clean custom `QuerySet` subclasses), O(1) persistent op-log and template-dict `QuerySet` cloning, `RelatedManager` / `ManyRelatedManager`, recursive/symmetrical self-M2M, explicit-through and auto-created M2M models, proxy models (including proxies over linear multi-table inheritance), concrete multi-table inheritance (including FK/O2O/M2M joins into concrete linear MTI targets, chained FK/O2O target unwrapping, and linear MTI `create()`), `CompositePrimaryKey` (tuple PK lookups, `get`, `in_bulk`, `save`, `delete`, `refresh_from_db`, `order_by("pk")`, `Count("pk")`), bitwise `|`/`&`/`^` QuerySet combinators (including `OR` join promotion and exact 3-valued `XOR`), and `union`/`intersection`/`difference`.
- **Expressions, aggregations & subqueries**: `F` (including transform chains, `F("name")[a:b]` `Sliced` expressions, and JSON path annotations), `Value` (including rich typed literals and `Value` annotations), arithmetic (`+`, `-`, `*`, `/`, `%`, `**`, plus `Date`/`DateTime`/`Time`/`Duration` temporal arithmetic and duration scaling in filters, annotations, and `update()`), `Case`/`When` (including `Exists` defaults and `order_by`), `Coalesce` (including UUID columns and Rust fast-path `Coalesce(Agg, Value)`), `NullIf`, `Greatest`, `Least`, `Abs`, `Mod`, `Power`, `Ceil`/`Floor`/`Round`/`Sqrt`/`Sign`/`Exp`/`Ln`/`Log`/`Radians`/`Degrees`/`Sin`/`Cos`/`Tan`/`ASin`/`ACos`/`ATan`/`ATan2`/`Cot`/`Pi`, `Lower`/`Upper`/`Length`/`Trim`/`LTrim`/`RTrim`/`LPad`/`RPad`/`Repeat`/`Reverse`/`StrIndex`/`Chr`/`Ord`/`MD5`/`SHA1`/`SHA224`/`SHA256`/`SHA384`/`SHA512`/`Concat`/`Substr` (including over aggregates, subqueries, `KT(...)` subqueries, and `Coalesce`)/`Left`/`Right`/`Replace`/`Cast`, `Collate`, allowlisted standard `Func` expressions, `JSONObject` (`JSON_OBJECT` / `JSONB_BUILD_OBJECT`, including inside correlated `Subquery`), `Now()`, `Extract*` / `Trunc*` (`TruncYear` through `TruncSecond`, including explicit `tzinfo` and dynamic `timezone.override`), chained transform lookups (`__year__gte`, `__date__range`, `__lower__in`, etc.), `ExpressionWrapper`, boolean `Q(...)` annotations, `annotate` / `alias` / `aggregate` (Rust fast-path `Count`, `Sum`, `Min`, `Max`, `Avg`, plus PostgreSQL `StringAgg`, `ArrayAgg`, `JSONBAgg`, `BoolAnd`, `BoolOr` with `filter=Q(...)`, `distinct`, `order_by`, `default`, reverse/M2M paths, and `Coalesce(Agg, Value)`, plus arbitrary scalar expressions inside aggregates, scalar expressions referencing prior aggregate annotations, negated multi-valued `filter`, `GROUP BY` on columns and scalar expressions, negated/compound `HAVING`, and scalar expressions wrapping aggregates), PostgreSQL full-text search (`SearchVector`, `SearchQuery` across `plain`/`phrase`/`raw`/`websearch` and `&`/`|`/`~`, `SearchRank`, `TrigramSimilarity`, `TrigramWordSimilarity`, `__search` and trigram lookups), `Window` functions (including filtered `Window` `QUALIFY` wrapping, post-`QUALIFY` scalar annotations, and prior-annotation ordering), nested `Subquery` (including projecting inner `KT(...)`/`KeyTransform`/`KeyTextTransform` and scalar annotations, boolean subqueries, and expression-RHS lookups), multi-level `OuterRef` (including `OuterRef` to prior outer annotations), `Exists`, and positive/negated/grouped `IN (SELECT ...)` and `IN (SELECT ... UNION SELECT ...)`.
- **Field types**: integers, floats, strings, booleans, `DecimalField` (including high-precision `max_digits > 38` on direct wire), `DateField`, `DateTimeField` (including `auto_now`, `auto_now_add`, `db_default=Now()`, UTC `USE_TZ`, and validated string/float coercion on writes and filters), `TimeField`, `DurationField` (including PostgreSQL binary `INTERVAL`), `UUIDField`, `JSONField` (including PostgreSQL `@>`/`<@` `__contains`/`__contained_by`, nested `KeyTransform`/`KeyTextTransform`/`KT` annotations and text lookups, `JSONObject`, `Subquery`/`Coalesce`/`Case`/`Window` JSON key coercion, direct-wire `COERCE_JSON_KEY`, container `db_default=[]`/`{}`, nested path lookups, nested `has_key`/`has_keys`/`has_any_keys`, and custom encoders), PostgreSQL 1D and multi-dimensional `ArrayField` (direct-wire decoding and encoding across int/text/bool/float/UUID/JSON/JSONB element types, plus `__contains`/`__contained_by`/`__overlap`/`__len` lookups), PostgreSQL `RangeField` (`IntegerRangeField`, `BigIntegerRangeField`, `DecimalRangeField`, `DateRangeField`, `DateTimeRangeField` with direct-wire codec and full range lookups), PostgreSQL `HStoreField` (direct-wire codec and `__contains`/`__contained_by`/`__has_key`/`__has_keys`/`__has_any_keys`/`__keys`/`__values`/key lookups), PostgreSQL `SearchVectorField`, `Enum`, and `Domain` parameter binding, `GeneratedField` (stored and virtual, omitted on writes and populated via `RETURNING`), `CompositePrimaryKey`, `BinaryField`, `FileField` and `ImageField` (including native uncommitted upload pre-save commits), `GenericIPAddressField` (including PostgreSQL binary `INET`/`CIDR`), `TextChoices`/`IntegerChoices`, custom `Field` subclasses, and literal/`None`/`Now()` `db_default`.
- **Writes, upserts, cascades & signals**: Rust fast-path `create` (bypassing Python `Model.__init__` when no custom `__init__`/`pre_init`/`post_init` hooks apply), direct-wire `create` (including linear MTI, proxy-over-MTI, `GeneratedField` `RETURNING`, and `CompositePrimaryKey`), Rust `fast_save` for `Model.save()` (including deferred instances, `update_fields`, `db_default=Now()`, and models overriding `save()` via `super().save()`), `get_or_create` and `update_or_create` (including `only()`/`defer()`, filtered, and custom-manager QuerySets), `refresh_from_db`, direct-wire `bulk_create` (with PostgreSQL binary `COPY FROM STDIN`, Rust-encoded binary `UNNEST ... RETURNING`, `ignore_conflicts`, `update_conflicts`, uncommitted `FileField`s, and FK instance caching), direct-wire `bulk_update` (including deferred instances, filtered, and custom-manager QuerySets), Rust `fast_update` and direct-wire `update` (including joined `QuerySet.update()`), direct-wire `Model.delete()` and multi-level cascade `delete()` (`CASCADE`, `SET_NULL`, `SET_DEFAULT`, `SET(...)`, `PROTECT`, `RESTRICT`, non-PK `to_field` FKs, and `GenericRelation`), complete async PostgreSQL ORM (`__aiter__`, `aiterator`, `ain_bulk`, `aearliest`, `alatest`, `acontains`, `aaggregate`, `acreate`, `aupdate`, `adelete`, `abulk_create`, `abulk_update`, `aget_or_create`, `aupdate_or_create`, `Model.asave`, `Model.adelete`, `Model.arefresh_from_db`), custom `__init__`/`from_db` hydration, and `pre_save`/`post_save`/`pre_delete`/`post_delete`/`pre_init`/`post_init` signals.
- **Databases**: SQLite (with prefork `os.fork()` safety, native `connection.execute_wrappers` and monkey-patched `CursorWrapper.execute` APM/Sentry/OpenTelemetry span pass-through on direct wire including `sqlcommenter` SQL mutations, shared-memory URI interop bridging stdlib `sqlite3` snapshots into `cache=shared` connections, automatic stdlib delegation for custom `OPTIONS["factory"]` connection subclasses, online `backup()` across `stochelo` and stdlib `sqlite3` targets, `set_progress_handler()` callback and `SQLITE_INTERRUPT` propagation on direct wire, `set_authorizer()` callback support with prepared-statement expiry and `SQLITE_DENY`/`SQLITE_IGNORE` semantics on direct wire, single-lock `execute_sql_flush` batching (honoring monkey-patches on parent Django `DatabaseOperations.execute_sql_flush`), parent-sender `connection_created` signal forwarding, fused direct-plan reads and aggregates, zero-overhead UTC/naive timezone and item coercion caches, Rust JSON value validation, cached statement and `convert_query` tables, direct-wire writes, and cached transaction/savepoint control) and PostgreSQL (Django `OPTIONS["pool"]`-compatible fork-safe bounded sync connection pool with `min_size`/`max_size`/`timeout`/`max_lifetime`/`max_idle`/`max_waiting`, clean `DatabaseWrapper` subclassing, and `get_sync_pool_stats()`, bounded O(1) LRU prepared-statement cache with eager wire `DEALLOCATE` via `PG_MAX_PREPARED_STATEMENTS` / `OPTIONS["max_prepared_statements"]`, safe text-format pass-through and decoding for custom domains, enums, composites, and PostgreSQL extension types such as `pgvector`/`ltree`/`citext`/`cube`/`point`/`macaddr`/`money`, hardened disconnect and timeout recovery with exact `psycopg.errors` subclasses for `57014`/`55P03`/`25P03`/`57P01`, prefork `os.fork()` isolation via PID-keyed runtime/pool/session reset and `os.register_at_fork`, native `connection.execute_wrappers` and monkey-patched `CursorWrapper.execute` APM/Sentry/OpenTelemetry span pass-through on direct wire including `sqlcommenter` SQL mutations, pure-Rust `rustls` TLS across all `sslmode` modes plus `sslrootcert`/`sslcert`/`sslkey`, PgBouncer transaction-pooling unnamed extended-protocol mode via `OPTIONS["prepare_threshold"] = None | N`, Rust client-side parameter binding for DDL/utility/dollar-quoted/multi-statement SQL when `server_side_binding` is off, pipelined `batch_execute` DDL/flush execution with prepared-statement cache preservation across non-DDL flushes and `ALTER SEQUENCE ... RESTART`, smart non-empty-table safe `DELETE` flush optimization including selective `RESTART IDENTITY` sequence resets via `pg_get_sequence_data` (while honoring monkey-patches on parent Django `DatabaseOperations.execute_sql_flush` and forwarding parent-sender `connection_created` signals), pipelined Rust catalog introspection for `get_constraints`/`table_names`, direct-wire database error propagation inside `transaction.atomic()` preserving exact SQLSTATE codes such as `55P03` without masking behind `25P02`, Unix domain sockets, production `OPTIONS` forwarding for `connect_timeout`/`application_name`/`options`/`keepalives*`/`target_session_attrs`/`tcp_user_timeout`/`channel_binding`, `CONN_HEALTH_CHECKS` via `is_usable()`, configurable async pool size/idle/lifetime/acquire timeouts and `get_pool_stats()`, named server-side streaming cursors (`DECLARE`/`FETCH`/`CLOSE` honoring `DISABLE_SERVER_SIDE_CURSORS`), binary `COPY FROM STDIN` and Rust-encoded binary `UNNEST` bulk inserts, fused direct-plan reads and aggregates, GIL-free sync/async Rust wire I/O, `psycopg 3`-compatible typed `prepare_typed` OIDs with transaction-safe untyped prepare retry, `Column` namedtuple `cursor.description`, full `psycopg.errors` subclasses and `Diagnostic` attributes, N-D binary array / range / hstore / tsvector codecs, `BEGIN` + first-query TCP pipelining, `SAVEPOINT` / `RELEASE SAVEPOINT` TCP pipelining with empty-savepoint elision, and multi-lookup / multi-`ContentType` `prefetch_related` TCP pipelining).
- **Migrations & test teardown**: Isolated O(1) `StateApps`/`Apps` swappable-setting lookup caches, shallow `StateApps`/`ModelState`/`ProjectState` cloning, direct zero-deconstruction `Field.clone()` across standard built-in Django fields, deterministic bounded-LRU `ProjectState` prefix-checkpoint and rendered `StateApps` template caching, copy-on-write reverse-reference indexing for `get_references`/`field_is_referenced`, connected-component incremental `StateApps` flushing and surgical single-model reloading across consecutive built-in schema operations in `Migration.apply()`/`unapply()`, and direct-wire batched `emit_post_migrate_signal` (`ContentType` + `Permission` sync in 4 batched wire calls while preserving all custom receivers).

## Benchmarks

Measured on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, SQLite 3.53.1, PostgreSQL 18.7).

| Workload | SQLite Stock | SQLite Stochelo | SQLite Speedup | Postgres Stock | Postgres Stochelo | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Select 100 `Model` rows (direct wire) | `354.0 us` | `64.0 us` | **5.53x** | `419.1 us` | `172.7 us` | **2.43x** |
| Select 500 `Model` rows (direct wire) | `1,347.6 us` | `255.1 us` | **5.28x** | `1,819.7 us` | `744.5 us` | **2.44x** |
| `select_related` 100 rows (300 models) | `842.3 us` | `191.0 us` | **4.41x** | `977.0 us` | `377.8 us` | **2.59x** |
| `Model.objects.get(pk=...)` | `99.2 us` | `23.1 us` | **4.30x** | `183.2 us` | `74.1 us` | **2.47x** |
| `filter().count()` | `141.0 us` | `32.6 us` | **4.33x** | `219.5 us` | `101.4 us` | **2.16x** |
| `filter().exists()` | `92.4 us` | `16.6 us` | **5.57x** | `153.8 us` | `62.5 us` | **2.46x** |
| `aggregate()` multi-metric | `253.5 us` | `54.7 us` | **4.63x** | `372.1 us` | `155.8 us` | **2.39x** |
| Inside `atomic()`: 5-query batch | `1,064.7 us` | `212.6 us` | **5.01x** | `1,477.2 us` | `581.0 us` | **2.54x** |
| `prefetch_related` 100 parents x 5 children | `4,575.6 us` | `633.8 us` | **7.22x** | `5,558.1 us` | `1,212.2 us` | **4.59x** |
| `GenericForeignKey` `prefetch_related` (150 rows x 3 CTs) | `1,794.2 us` | `523.2 us` | **3.43x** | `2,484.2 us` | `1,059.1 us` | **2.35x** |
| Active APM `execute_wrapper` mixed ORM workload | `48.1 ms` | `8.9 ms` | **5.43x** | `42.3 ms` | `15.0 ms` | **2.82x** |
| Active Sentry-style `CursorWrapper.execute` APM (direct wire) | `47.0 ms` | `11.1 ms` | **4.23x** | `39.2 ms` | `18.5 ms` | **2.12x** |
| 200 sequential `CONN_MAX_AGE=0` PG requests (unpooled vs `OPTIONS["pool"]`) | N/A | N/A | N/A | `473.7 ms` | `20.0 ms` | **23.66x** |
| `Model.save(update_fields=...)` | `60.2 us` | `15.4 us` | **3.91x** | `164.1 us` | `114.6 us` | **1.43x** |
| `Model.refresh_from_db()` | `85.1 us` | `10.2 us` | **8.31x** | `137.2 us` | `66.1 us` | **2.08x** |
| `bulk_update()` (200 rows, 2 fields) | `16,200.4 us` | `332.6 us` | **48.71x** | `22,325.3 us` | `3,973.0 us` | **5.62x** |
| Multi-level cascade `delete()` | `555.2 us` | `86.3 us` | **6.43x** | `1,255.3 us` | `567.9 us` | **2.21x** |
| `bulk_create()` (500 models, binary `COPY` / `UNNEST`) | `3,526.0 us` | `1,449.0 us` | **2.43x** | `4,659.5 us` | `2,277.4 us` | **2.05x** |
| 20 concurrent async `alist(select_related[:25])` | N/A | N/A | N/A | `16,113.2 us` | `3,057.5 us` | **5.27x** |
| 10 concurrent async 4-lookup `prefetch_related` | N/A | N/A | N/A | `56.4 ms` | `9.0 ms` | **6.26x** |

All benchmark scripts live in [`benchmarks/`](benchmarks/).

## Correctness & Verification

Because subtle SQL semantics bugs (3-valued `NULL` logic, outer-join nullability, cascade ordering, transaction visibility) are easy to introduce in an ORM rewrite, `stochelo` is verified at three layers:

1. **Official Django 6.0.11 ORM test suites**: Tested directly against 48 official Django ORM suites including `composite_pk` and `contenttypes_tests` (**3,592 tests, 0 failures, 90.3% native**) on SQLite and 31 suites including `async`, `composite_pk`, `contenttypes_tests`, `model_fields`, and `queries` (**3,288 tests, 0 failures, 90.1% native**) on live PostgreSQL 18.7.
2. **Formal specification in Lean 4**: Core query, join, expression, write, cascade, and routing invariants are machine-checked in [`formal/Stochelo/`](formal/Stochelo/) (zero `sorry`s, standard axioms only), and compiled into an executable reference oracle used for 3-way Hypothesis fuzzing (`Lean 4 == Rust == Django`).
3. **Architecture notes & upstream findings**: Design decisions live in [`docs/`](docs/), including two upstream Django 6.0.11 3-valued logic bugs uncovered during differential testing in [`docs/upstream-django-bugs/`](docs/upstream-django-bugs/README.md).

## Development

```bash
# Build Lean 4 proofs and oracle
(cd formal && lake build)

# Create virtualenv and build the Rust extension
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python "django==6.0.11" pytest hypothesis maturin "psycopg[binary]"
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --release

# Run Rust tests, Clippy, and Python test suites
cargo test --no-default-features
cargo clippy --no-default-features -- -D warnings
for f in tests/test_*.py; do .venv/bin/python -m pytest -q "$f"; done
```

PostgreSQL tests and benchmarks create and drop tables in their own `stochelo_test` database. They refuse to run when `PGDATABASE` names a database that does not start with `stochelo`.
