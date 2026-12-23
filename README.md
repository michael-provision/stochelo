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
        },
    }
}

STOCHELO = {
    "ENABLED": True,
    "DIRECT_DRIVER": True,
}
```

With PostgreSQL, async reads, aggregates, and writes run on a GIL-free `tokio-postgres` pool (`alist`, `aget`, `acount`, `aexists`, `afirst`, `alast`, `aaggregate`, `acreate`, `aupdate`, `adelete`, `abulk_create`, `abulk_update`, `aget_or_create`, `aupdate_or_create`, `Model.asave`, `Model.adelete`, `Model.arefresh_from_db`):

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

### Safe Rollout with Shadow Mode

Compare `stochelo` against stock Django on a sample of live traffic while still serving Django's results:

```python
# settings.py
STOCHELO = {
    "ENABLED": True,
    "SHADOW_SAMPLE_RATE": 0.05,     # Check 5% of read queries
    "SHADOW_ON_MISMATCH": "log",    # "log" | "raise" | callable
    "SHADOW_RETURN_NATIVE": False,  # Keep returning stock Django results while rolling out
}
```

Inspect runtime coverage at any time with `stochelo.get_telemetry()`.

## What It Supports

- **Reads, joins & relations**: `filter`, `exclude`, `Q`/`~Q` (compiled directly in Rust via `RustSchemaMeta` with a thread-local compiled SQL plan cache and Rust-side cached target-schema join hops across forward FKs, reverse FKs/O2Os, M2M 2-hop joins, `QuerySet` and `union`/`intersection`/`difference` combinators in `__in` subqueries including deferred `RelatedManager`/`ManyRelatedManager` subqueries, `Exists`/`~Exists`, `F()`/`OuterRef()` comparisons, `RelatedManager` deferred filters, annotated queryset field filters including rich and `UUID` annotations, `Aggregate(filter=Q(...))`, `TextChoices`/`IntegerChoices`, `UUIDField` / hyphenless UUID pattern lookups, `ForeignKey` instances, nested `Q`/`~Q`/`|`/`&`, all 15 standard lookups, and arbitrary Python iterables, dicts, and generators in `__in`), `FilteredRelation`, split overlapping and disjoint multi-valued reverse-FK/M2M joins across chained and sticky filters, `order_by` (including multi-valued reverse-FK/M2M ordering joins, joined `Meta.ordering` across forward FKs/O2Os, `Case`/`Coalesce` expressions, and `NULLS FIRST`/`NULLS LAST`), `reverse` (preserving `standard_ordering` across `order_by`), `distinct` / `DISTINCT ON`, slicing, fast local-column `values` / `values_list` (including `flat=True`, `named=True`, alias-shadowed `values().annotate()`, `union().values_list().order_by()`, debug-cursor `AS "rel__col"` aliases, and multi-hop M2M/reverse PK paths), `count`, `exists`, `get`, `first`, `last` (via direct `LIMIT 1`), `in_bulk`, `earliest`, `latest`, `contains`, `only`/`defer` (including MTI and proxy-over-MTI), `iterator(chunk_size=...)`, `select_for_update` (including `of=("self", ...)` with `values`/`values_list`/`exists`), multi-hop and recursive no-arg `select_related`, `prefetch_related` (single-connection PostgreSQL TCP pipelining for independent multi-lookup prefetches, evaluated, nested, and chained `Prefetch`, `to_attr`, standalone `prefetch_related_objects`, linear MTI targets, recursive M2M, custom managers, deferred `Prefetch`, rich/UUID PKs), non-poisoning read-only `qs.query` shadow inspection (with mutation & container-drift invalidation), `QuerySet.__deepcopy__` and `Subquery.__deepcopy__`, extended import-time `sql.Query` recovery (including clean custom `QuerySet` subclasses), O(1) persistent op-log and template-dict `QuerySet` cloning, `RelatedManager` / `ManyRelatedManager`, recursive/symmetrical self-M2M, explicit-through and auto-created M2M models, proxy models (including proxies over linear multi-table inheritance), concrete multi-table inheritance (including FK/O2O/M2M joins into concrete linear MTI targets, chained FK/O2O target unwrapping, and linear MTI `create()`), bitwise `|`/`&`/`^` QuerySet combinators (including `OR` join promotion and exact 3-valued `XOR`), and `union`/`intersection`/`difference`.
- **Expressions, aggregations & subqueries**: `F` (including transform chains, `F("name")[a:b]` `Sliced` expressions, and JSON path annotations), `Value` (including rich typed literals and `Value` annotations), arithmetic (`+`, `-`, `*`, `/`, `%`, `**`, plus `Date`/`DateTime`/`Time`/`Duration` temporal arithmetic and duration scaling in filters, annotations, and `update()`), `Case`/`When` (including `Exists` defaults and `order_by`), `Coalesce` (including UUID columns and Rust fast-path `Coalesce(Agg, Value)`), `NullIf`, `Greatest`, `Least`, `Abs`, `Mod`, `Power`, `Ceil`/`Floor`/`Round`/`Sqrt`/`Sign`/`Exp`/`Ln`/`Log`/`Radians`/`Degrees`/`Sin`/`Cos`/`Tan`/`ASin`/`ACos`/`ATan`/`ATan2`/`Cot`/`Pi`, `Lower`/`Upper`/`Length`/`Trim`/`LTrim`/`RTrim`/`LPad`/`RPad`/`Repeat`/`Reverse`/`StrIndex`/`Chr`/`Ord`/`MD5`/`SHA1`/`SHA224`/`SHA256`/`SHA384`/`SHA512`/`Concat`/`Substr` (including over aggregates, subqueries, `KT(...)` subqueries, and `Coalesce`)/`Left`/`Right`/`Replace`/`Cast`, `Collate`, allowlisted standard `Func` expressions, `JSONObject` (`JSON_OBJECT` / `JSONB_BUILD_OBJECT`, including inside correlated `Subquery`), `Now()`, `Extract*` / `Trunc*` (`TruncYear` through `TruncSecond`, including explicit `tzinfo` and dynamic `timezone.override`), chained transform lookups (`__year__gte`, `__date__range`, `__lower__in`, etc.), `ExpressionWrapper`, boolean `Q(...)` annotations, `annotate` / `alias` / `aggregate` (Rust fast-path `Count`, `Sum`, `Min`, `Max`, `Avg` with `filter=Q(...)`, `distinct`, `default`, reverse/M2M paths, and `Coalesce(Agg, Value)`, plus arbitrary scalar expressions inside aggregates, scalar expressions referencing prior aggregate annotations, negated multi-valued `filter`, `GROUP BY` on columns and scalar expressions, negated/compound `HAVING`, and scalar expressions wrapping aggregates), `Window` functions (including filtered `Window` `QUALIFY` wrapping, post-`QUALIFY` scalar annotations, and prior-annotation ordering), nested `Subquery` (including projecting inner `KT(...)`/`KeyTransform`/`KeyTextTransform` and scalar annotations, boolean subqueries, and expression-RHS lookups), multi-level `OuterRef` (including `OuterRef` to prior outer annotations), `Exists`, and positive/negated/grouped `IN (SELECT ...)` and `IN (SELECT ... UNION SELECT ...)`.
- **Field types**: integers, floats, strings, booleans, `DecimalField` (including high-precision `max_digits > 38` on direct wire), `DateField`, `DateTimeField` (including `auto_now`, `auto_now_add`, `db_default=Now()`, UTC `USE_TZ`, and validated string/float coercion on writes and filters), `TimeField`, `DurationField` (including PostgreSQL binary `INTERVAL`), `UUIDField`, `JSONField` (including PostgreSQL `@>`/`<@` `__contains`/`__contained_by`, nested `KeyTransform`/`KeyTextTransform`/`KT` annotations and text lookups, `JSONObject`, `Subquery`/`Coalesce`/`Case`/`Window` JSON key coercion, direct-wire `COERCE_JSON_KEY`, container `db_default=[]`/`{}`, nested path lookups, nested `has_key`/`has_keys`/`has_any_keys`, and custom encoders), PostgreSQL 1D `ArrayField` (direct-wire decoding, native writes across int/text/bool/float/UUID/JSON/JSONB element types, and `__contains`/`__contained_by`/`__overlap`/`__len` lookups), PostgreSQL `Enum` and `Domain` parameter binding, `BinaryField`, `FileField` and `ImageField` (including native uncommitted upload pre-save commits), `GenericIPAddressField` (including PostgreSQL binary `INET`/`CIDR`), `TextChoices`/`IntegerChoices`, custom `Field` subclasses, and literal/`None`/`Now()` `db_default`.
- **Writes, upserts, cascades & signals**: Rust fast-path `create` (bypassing Python `Model.__init__` when no custom `__init__`/`pre_init`/`post_init` hooks apply), direct-wire `create` (including linear MTI and proxy-over-MTI), Rust `fast_save` for `Model.save()` (including deferred instances, `update_fields`, `db_default=Now()`, and models overriding `save()` via `super().save()`), `get_or_create` and `update_or_create` (including `only()`/`defer()`, filtered, and custom-manager QuerySets), `refresh_from_db`, direct-wire `bulk_create` (with PostgreSQL `UNNEST`, `ignore_conflicts`, `update_conflicts`, uncommitted `FileField`s, and FK instance caching), direct-wire `bulk_update` (including deferred instances, filtered, and custom-manager QuerySets), Rust `fast_update` and direct-wire `update` (including joined `QuerySet.update()`), direct-wire `Model.delete()` and multi-level cascade `delete()` (`CASCADE`, `SET_NULL`, `SET_DEFAULT`, `SET(...)`, `PROTECT`, `RESTRICT`, non-PK `to_field` FKs, and `GenericRelation`), full async PostgreSQL ORM (`aaggregate`, `acreate`, `aupdate`, `adelete`, `abulk_create`, `abulk_update`, `aget_or_create`, `aupdate_or_create`, `Model.asave`, `Model.adelete`, `Model.arefresh_from_db`), custom `__init__`/`from_db` hydration, and `pre_save`/`post_save`/`pre_delete`/`post_delete`/`pre_init`/`post_init` signals.
- **Databases**: SQLite (with fused direct-plan reads and aggregates, zero-overhead UTC/naive timezone and item coercion caches, Rust JSON value validation, cached statement and `convert_query` tables, direct-wire writes, and cached transaction/savepoint control) and PostgreSQL (pure-Rust `rustls` TLS across all `sslmode` modes plus `sslrootcert`/`sslcert`/`sslkey`, PgBouncer transaction-pooling unnamed extended-protocol mode via `OPTIONS["prepare_threshold"] = None | N`, Unix domain sockets, production `OPTIONS` forwarding for `connect_timeout`/`application_name`/`options`/`keepalives*`/`target_session_attrs`/`tcp_user_timeout`/`channel_binding`, `CONN_HEALTH_CHECKS` via `is_usable()`, fused direct-plan reads and aggregates, GIL-free sync/async Rust wire I/O, `psycopg 3`-compatible typed `prepare_typed` OIDs with transaction-safe untyped prepare retry, `Column` namedtuple `cursor.description`, full `psycopg.errors` subclasses and `Diagnostic` attributes, 1D binary array decoding and encoding, `BEGIN` + first-query TCP pipelining, `SAVEPOINT` / `RELEASE SAVEPOINT` TCP pipelining with empty-savepoint elision, and multi-lookup `prefetch_related` TCP pipelining).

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
| `Model.save(update_fields=...)` | `59.5 us` | `15.2 us` | **3.93x** | `164.1 us` | `114.6 us` | **1.43x** |
| `Model.refresh_from_db()` | `82.9 us` | `9.8 us` | **8.47x** | `137.2 us` | `66.1 us` | **2.08x** |
| `bulk_update()` (200 rows, 2 fields) | `15,955.3 us` | `329.5 us` | **48.42x** | `21,034.2 us` | `5,304.0 us` | **3.97x** |
| Multi-level cascade `delete()` | `555.2 us` | `86.3 us` | **6.43x** | `1,255.3 us` | `567.9 us` | **2.21x** |
| `bulk_create()` (500 models) | `3,526.0 us` | `1,449.0 us` | **2.43x** | `5,225.2 us` | `3,881.6 us` | **1.35x** |
| 20 concurrent async `alist(select_related[:25])` | N/A | N/A | N/A | `13,741.2 us` | `2,827.5 us` | **4.86x** |

All benchmark scripts live in [`benchmarks/`](benchmarks/).

## Correctness & Verification

Because subtle SQL semantics bugs (3-valued `NULL` logic, outer-join nullability, cascade ordering, transaction visibility) are easy to introduce in an ORM rewrite, `stochelo` is verified at three layers:

1. **Official Django 6.0.11 ORM test suites**: Tested directly against 46 official Django ORM suites (**3,321 tests, 0 failures, 90.9% native**) on SQLite and 27 suites including `async` (**2,937 tests, 0 failures, 90.6% native**) on live PostgreSQL 18.7.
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
