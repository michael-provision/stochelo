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
    }
}

STOCHELO = {
    "ENABLED": True,
    "DIRECT_DRIVER": True,
}
```

With PostgreSQL, async queries run on a GIL-free `tokio-postgres` pool:

```python
import asyncio
import stochelo

async def load_dashboard():
    total, recent = await asyncio.gather(
        Article.objects.filter(published=True).acount(),
        stochelo.alist(Article.objects.select_related("author").order_by("-id")[:25]),
    )
    return total, recent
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

- **Reads, joins & relations**: `filter`, `exclude`, `Q`/`~Q` (compiled directly in Rust via `RustSchemaMeta` across multi-hop forward FKs, `TextChoices`/`IntegerChoices`, `UUIDField` / UUID strings, `ForeignKey` instances, nested `Q`/`~Q`/`|`/`&`, all 15 standard lookups, and arbitrary Python iterables and generators in `__in`), `FilteredRelation`, disjoint multi-valued reverse-FK/M2M joins across chained and sticky filters, `order_by` (including multi-valued reverse-FK/M2M ordering joins, joined `Meta.ordering` across forward FKs/O2Os, `Case`/`Coalesce` expressions, and `NULLS FIRST`/`NULLS LAST`), `reverse`, `distinct` / `DISTINCT ON` (including `distinct()` with selected annotations, reverse-FK `isnull=False`, and unselected `ORDER BY` columns, plus `distinct("field").count()` and `exists()`), slicing (including post-slice scalar annotations), `values` / `values_list` (including `flat=True`, `named=True`, alias-shadowed `values().annotate()`, debug-cursor `AS "rel__col"` aliases, and multi-hop M2M/reverse PK paths), `count`, `exists`, `get`, `first`, `last` (via direct `LIMIT 1`), `in_bulk`, `earliest`, `latest`, `contains`, `only`/`defer` (including multi-hop related-model `only("rel__field")` / `defer("rel__field")` with `select_related`), `iterator(chunk_size=...)`, `select_for_update`, multi-hop and recursive no-arg `select_related`, `prefetch_related` (evaluated, nested, and chained `Prefetch` with custom `only`/`defer`/`select_related`/`filter`/`annotate` querysets, `to_attr`, standalone `prefetch_related_objects`, custom managers, rich/UUID PKs), `QuerySet.__deepcopy__` and `Subquery.__deepcopy__`, extended import-time `sql.Query` recovery (including base `WhereNode`, `select_related`, and `order_by`), O(1) persistent op-log cloning, `RelatedManager` / `ManyRelatedManager`, explicit-through and auto-created M2M models, proxy models, concrete multi-table inheritance, and `union`/`intersection`/`difference`.
- **Expressions, aggregations & subqueries**: `F` (including transform chains and JSON path annotations), `Value` (including rich typed literals and `Value` annotations), arithmetic (`+`, `-`, `*`, `/`, `%`, `**`), `Case`/`When` (including `Exists` defaults and `order_by`), `Coalesce` (including UUID columns), `NullIf`, `Greatest`, `Least`, `Abs`, `Mod`, `Power`, `Lower`/`Upper`/`Length`/`Trim`/`LTrim`/`RTrim`/`Repeat`/`Reverse`/`StrIndex`/`Chr`/`Concat`/`Substr` (including over aggregates, subqueries, and `Coalesce`)/`Left`/`Right`/`Replace`/`Cast`, `JSONObject` (`JSON_OBJECT` / `JSONB_BUILD_OBJECT`, including inside correlated `Subquery`), `Now()`, `Extract*` / `Trunc*` (`TruncYear` through `TruncSecond`), chained transform lookups (`__year__gte`, `__date__range`, `__lower__in`, etc.), `ExpressionWrapper`, boolean `Q(...)` annotations, `annotate` / `alias` / `aggregate` (`Count`, `Sum`, `Min`, `Max`, `Avg` with arbitrary scalar expressions inside aggregates, scalar expressions referencing prior aggregate annotations, `distinct`, negated multi-valued `filter`, `default`, `GROUP BY` on columns and scalar expressions, negated/compound `HAVING`, and scalar expressions wrapping aggregates), `Window` functions (including filtered `Window` `QUALIFY` wrapping, post-`QUALIFY` scalar annotations, and prior-annotation ordering), nested `Subquery`, multi-level `OuterRef` (including `OuterRef` to prior outer annotations), `Exists`, and positive/negated/grouped `IN (SELECT ...)`.
- **Field types**: integers, floats, strings, booleans, `DecimalField` (including high-precision `max_digits > 38` on direct wire), `DateField`, `DateTimeField` (including `auto_now`, `auto_now_add`, `db_default=Now()`, UTC `USE_TZ`, and validated string/float coercion on writes and filters), `TimeField`, `DurationField` (including PostgreSQL binary `INTERVAL`), `UUIDField`, `JSONField` (including `KeyTransform`/`KeyTextTransform`/`KT` annotations, `JSONObject`, `Subquery`/`Coalesce`/`Case`/`Window` JSON key coercion, direct-wire `COERCE_JSON_KEY`, container `db_default=[]`/`{}`, nested path lookups, nested `has_key`/`has_keys`/`has_any_keys`, and custom encoders), PostgreSQL 1D `ArrayField` (direct-wire decoding and native writes across int/text/bool/float/UUID/JSON/JSONB element types), PostgreSQL `Enum` and `Domain` parameter binding, `BinaryField`, `FileField` and `ImageField` (including native uncommitted upload pre-save commits), `GenericIPAddressField` (including PostgreSQL binary `INET`/`CIDR`), `TextChoices`/`IntegerChoices`, custom `Field` subclasses, and literal/`None`/`Now()` `db_default`.
- **Writes, upserts, cascades & signals**: Rust fast-path `create` (bypassing Python `Model.__init__` when no custom `__init__`/`pre_init`/`post_init` hooks apply), direct-wire `create`, `Model.save()` (including deferred instances, `update_fields`, `db_default=Now()`, and models overriding `save()` via `super().save()`), `get_or_create` and `update_or_create` (including `only()`/`defer()`, filtered, and custom-manager QuerySets), `refresh_from_db`, direct-wire `bulk_create` (with PostgreSQL `UNNEST`, `ignore_conflicts`, `update_conflicts`, uncommitted `FileField`s, and FK instance caching), direct-wire `bulk_update` (including deferred instances, filtered, and custom-manager QuerySets), direct-wire `update` (including joined `QuerySet.update()`), direct-wire `Model.delete()` and multi-level cascade `delete()` (`CASCADE`, `SET_NULL`, `SET_DEFAULT`, `SET(...)`, `PROTECT`, `RESTRICT`, non-PK `to_field` FKs, and `GenericRelation`), custom `__init__`/`from_db` hydration, and `pre_save`/`post_save`/`pre_delete`/`post_delete`/`pre_init`/`post_init` signals.
- **Databases**: SQLite (with fused direct-plan execution, cached statement and `convert_query` tables, direct-wire reads/writes, and cached transaction/savepoint control) and PostgreSQL (with fused direct-plan execution, GIL-free sync/async Rust wire I/O, `psycopg 3`-compatible typed `prepare_typed` OIDs with transaction-safe untyped prepare retry, `Column` namedtuple `cursor.description`, full `psycopg.errors` subclasses and `Diagnostic` attributes, 1D binary array decoding and encoding, `BEGIN` + first-query TCP pipelining, and `SAVEPOINT` / `RELEASE SAVEPOINT` TCP pipelining with empty-savepoint elision).

## Benchmarks

Measured on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, SQLite 3.53.1, PostgreSQL 18.7).

| Workload | SQLite Stock | SQLite Stochelo | SQLite Speedup | Postgres Stock | Postgres Stochelo | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Select 100 `Model` rows (direct wire) | `410.6 us` | `74.7 us` | **5.50x** | `425.3 us` | `168.8 us` | **2.52x** |
| Select 500 `Model` rows (direct wire) | `1,347.6 us` | `255.1 us` | **5.28x** | `1,819.7 us` | `744.5 us` | **2.44x** |
| `select_related` 100 rows (300 models) | `951.7 us` | `219.8 us` | **4.33x** | `1,720.7 us` | `648.7 us` | **2.65x** |
| `Model.objects.get(pk=...)` | `99.2 us` | `23.1 us` | **4.30x** | `183.2 us` | `74.1 us` | **2.47x** |
| `filter().count()` | `141.0 us` | `32.6 us` | **4.33x** | `219.5 us` | `101.4 us` | **2.16x** |
| `filter().exists()` | `92.4 us` | `16.6 us` | **5.57x** | `153.8 us` | `62.5 us` | **2.46x** |
| `aggregate()` multi-metric | `280.3 us` | `69.2 us` | **4.05x** | `333.7 us` | `122.8 us` | **2.72x** |
| Inside `atomic()`: 5-query batch | `1,066.5 us` | `283.3 us` | **3.76x** | `1,640.9 us` | `670.0 us` | **2.45x** |
| Multi-level cascade `delete()` | `555.2 us` | `86.3 us` | **6.43x** | `1,255.3 us` | `567.9 us` | **2.21x** |
| `bulk_create()` (500 models) | `3,526.0 us` | `1,449.0 us` | **2.43x** | `5,225.2 us` | `3,881.6 us` | **1.35x** |
| 20 concurrent async `alist(select_related[:25])` | N/A | N/A | N/A | `15,697.2 us` | `3,194.9 us` | **4.91x** |

All benchmark scripts live in [`benchmarks/`](benchmarks/).

## Correctness & Verification

Because subtle SQL semantics bugs (3-valued `NULL` logic, outer-join nullability, cascade ordering, transaction visibility) are easy to introduce in an ORM rewrite, `stochelo` is verified at three layers:

1. **Official Django 6.0.11 ORM test suites**: Tested directly against 46 official Django ORM suites (**3,321 tests, 0 failures, 83.4% native**) on SQLite and 26 suites (**1,910 tests, 0 failures, 83.5% native**) on live PostgreSQL 18.7.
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
