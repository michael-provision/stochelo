# stochelo

A drop-in strangler replacement for Django's ORM built in **Rust (PyO3)** and formally specified and verified in **Lean 4** (named after Stochelo Rosenberg, the virtuoso jazz guitarist carrying Django Reinhardt's tradition forward).

Instead of a big-bang rewrite, `stochelo` intercepts Django `QuerySet` chains incrementally (one slice at a time), compiles and hydrates eligible queries natively in Rust without instantiating Django's Python `sql.Query` or `SQLCompiler`, and transparently falls back to stock Django whenever a query uses a feature outside the current slice.

## Architecture Decisions

- **Language (Rust/PyO3 over Go/c-shared)**: Selected via head-to-head benchmarking ([ADR-001](docs/ADR-001-rust-vs-go.md)). Rust beat Go across every measured metric: `0.78 us` vs `2.08 us` (flat C ABI) / `9.96 us` (JSON) SQL compilation, `19.7 us` native CPython C-API hydration for 100 `Model` instances (which Go cannot do without a separate C extension), `+0.21 MB` RSS and `1` OS thread on import vs `+3.65 MB` and `7` OS threads for Go (`os.fork()` prefork safety).
- **Formal Verification (Lean 4.37.1)**: All 13 slices plus shadow/canary verification and upstream Django 3VL counterexample proofs (SQL 3-valued `NULL` negation, chained slicing, write transitions, PostgreSQL `UNNEST`, single-hop and multi-hop `INNER` vs `LEFT OUTER JOIN` promotion, post-left-join effective nullability, scalar expression nullability, `Coalesce` and `Concat` non-null optimization, `Case`/`When` first-match and empty-branch elimination, `NullIf` and string function null propagation, `Exists` 2-valuedness, empty-subquery identities, `NOT IN` nullable-subquery soundness, empty-set aggregate defaults, batched `prefetch_related` equivalence, rich-type encoding and `only`/`defer`/`select_for_update`/`DISTINCT ON` invariants, `bulk_update`/`ON CONFLICT` upsert/`get_or_create`/`update_or_create`/`Model.save()` state transitions, anti-join `NOT EXISTS` equivalence on 1-to-N reverse FKs, M2M through-table joins, proxy models, `UNION`/`INTERSECT`/`EXCEPT` set algebra, window function partition ordering and `Greatest`/`Least` null laws, DAG cascade/`SET_NULL`/`PROTECT` deletion integrity, direct Rust wire hydration and unified backend savepoint/async snapshot visibility guards, date/time extracts, JSON path associativity, linear multi-table inheritance inner joins, chunked `iterator()` streaming, `ExpressionWrapper(Q)` 3VL semantics, shadow/canary result selection invariants, universal OR-commutativity and De Morgan laws, parameter bijection, and strangler routing soundness) are machine-checked across 15 proof modules in `formal/Stochelo/*Proofs.lean` (**190 public theorems**, **zero `sorry`s**, and only standard axioms `propext`, `Classical.choice`, `Quot.sound`). The same Lean specification compiles to an executable reference oracle (`lake exe stochelo_oracle`) used in 3-way Hypothesis differential testing (`Lean 4 Oracle == Rust Native == Django 6.0.11`).
- **Slice 1 (Reads)**: Single-table QuerySet read/filter/select/hydrate pipeline (`filter`, `exclude`, nested `Q`/`~Q`, 15 built-in lookups, `order_by`, `reverse`, `distinct`, chained slicing, `values`, `values_list`, `count`, `exists`, `get`, `first`, `last`, `none`, `using`, `transaction.atomic()` compatibility, SQLite and PostgreSQL dialects). See [ADR-002](docs/ADR-002-slice-1-strangler.md).
- **Slice 2 (Writes)**: Single-table writes (`create`, `bulk_create` with PostgreSQL columnar `UNNEST`, `update`, and fast-path `delete`) with verified signal, override, cascade, and transaction-rollback routing guards. See [ADR-003](docs/ADR-003-slice-2-writes.md).
- **Slice 3 (Single-Hop FK Joins)**: Forward `ForeignKey` and `OneToOneField` joins (`select_related`, `fk__field` / `fk__field__lookup` filters and excludes, `values`/`values_list` over joined fields, `order_by("fk__field")` and `order_by("fk")` target-ordering expansion, self-joins, multi-FK aliasing, and single-pass C-API relation hydration). See [ADR-004](docs/ADR-004-slice-3-joins.md).
- **Slice 4 (Expressions & Aggregations)**: `F()`, `Value()`, numeric arithmetic (`+`, `-`, `*`, `/`), `Coalesce()`, expression comparisons in `filter()`/`exclude()`/`order_by()`/`update()`, `aggregate()` (`Count`/`Sum`/`Min`/`Max`/`Avg` with `distinct`, `filter=Q(...)`, `default`, and zero-query `EmptyResultSet`), scalar `annotate()` on `Model`/`values()`/`values_list()` (including single-pass `select_related` + `annotate`), and grouped `values(...).annotate(...)` with `GROUP BY` and `HAVING`. See [ADR-005](docs/ADR-005-slice-4-expressions-aggregations.md).
- **Slice 5 (Multi-Hop Joins, Reverse FKs & `prefetch_related`)**: Arbitrary-depth multi-hop joins (`select_related("a__b__c")`, multi-hop `filter`/`exclude`/`order_by`/`values`), reverse `OneToOneField`, reverse `ForeignKey` filters and Model-level `annotate(Count("books"), Sum("books__pages"))` with `GROUP BY`/`HAVING`, and native batched `prefetch_related` (reverse FK, forward FK/O2O, reverse O2O, M2M through tables, multi-hop chains, and `Prefetch(queryset=..., to_attr=...)`) with single-pass Rust `hydrate_and_group_by_key`. See [ADR-006](docs/ADR-006-slice-5-multihop-joins-prefetch.md).
- **Slice 6 (Advanced Expressions & Subqueries)**: `Case`/`When` (with empty-branch elimination, 3VL-guarded `When` conditions, non-nullability analysis, and `update()` support), `Lower`/`Upper`/`Length`/`NullIf`/`Concat` (with `ConcatPair` flattening and non-null `COALESCE(..., '')`), `ExpressionWrapper` with standard primitive `output_field` coercion, lazy `Subquery` + `OuterRef` (including self-correlated subqueries with collision-free `u0` aliasing), `Exists`/`~Exists` in `filter`/`exclude`/`Q`/`When`/`annotate`, `IN (SELECT ...)` with Lean-verified `NOT IN` nullability safety, and zero-query empty-subquery short-circuiting. See [ADR-007](docs/ADR-007-slice-6-advanced-expressions-subqueries.md).
- **Slice 7 (Rich Field Types, Locking, `only`/`defer` & Query Helpers)**: Native `DecimalField`, `DateField`, `DateTimeField`, `TimeField`, `UUIDField`, and `JSONField` (`exact`/`isnull`) across reads and writes, `only()`/`defer()` narrow projections with lazy reload, `in_bulk()`, `select_for_update()` (`NOWAIT`, `SKIP LOCKED`, `OF`, `NO KEY`), `earliest()`/`latest()`, `contains()`, `alias()`, `values_list(..., named=True)`, and PostgreSQL `DISTINCT ON`. See [ADR-008](docs/ADR-008-slice-7-rich-types-locking-defer.md).
- **Slice 8 (Upserts, `bulk_update` & Instance Writes)**: Native batched `bulk_update()`, `bulk_create(ignore_conflicts=True)` and `bulk_create(update_conflicts=True, update_fields=..., unique_fields=...)` (`ON CONFLICT` on SQLite and PostgreSQL), `get_or_create()`, `update_or_create()`, and instance-level `Model.save()` and `Model.refresh_from_db()`. See [ADR-009](docs/ADR-009-slice-8-upserts-instance-writes.md).
- **Slice 9 (M2M Joins, Anti-Join `NOT EXISTS`, Proxy Models & Combinators)**: Anti-join `NOT EXISTS` compilation for negated multi-valued reverse-FK `exclude()`, 2-hop auto-created `ManyToManyField` filtering and annotation plus M2M mutators, `Meta.proxy = True` model support, and SQL set combinators (`union`, `intersection`, `difference`). See [ADR-010](docs/ADR-010-slice-9-m2m-antijoin-combinators.md).
- **Slice 10 (Window Functions, Extended DB Functions & Native Cascade `delete()`)**: `Window` expressions (`RowNumber`, `Rank`, `DenseRank`, `Lag`, `Lead`, `FirstValue`, `LastValue`, windowed aggregates, `RowRange`/`ValueRange` frames, frame exclusion), extended DB functions (`Cast`, `Greatest`, `Least`, `Abs`, `Trim`/`LTrim`/`RTrim`, `Left`/`Right`/`Substr`/`Replace`), and dependency-graph native cascade `delete()` (`CASCADE`, `SET_NULL`, `SET_DEFAULT`, `PROTECT`, `RESTRICT`, M2M through rows). See [ADR-011](docs/ADR-011-slice-10-windows-funcs-cascade.md).
- **Slice 11 (Direct Rust Wire Execution Driver)**: Optional zero-tuple-allocation execution via `rusqlite` (file-backed SQLite) and `postgres` crate (PostgreSQL binary wire protocol) hydrating directly into CPython `Model`/`dict`/`tuple` objects with Lean-verified transaction (`in_atomic_block`/`autocommit`) and debug-cursor (`CaptureQueriesContext`) guards. See [ADR-012](docs/ADR-012-slice-11-direct-rust-wire-driver.md).
- **Slice 12 (Date/Time, JSONField, Regex, Concrete MTI, `iterator()`, `ExpressionWrapper(Q)` & Decimal `HAVING`)**: Native date/time lookup transforms (`__year`, `__month`, `__day`, `__hour`, `__minute`, `__second`, `__date`), `Extract*` and `TruncDate`, `JSONField` nested key/index path lookups (`__exact`, `__gt`/`__gte`/`__lt`/`__lte`, `__in`, `__isnull`, `__has_key`), `regex`/`iregex`, linear concrete multi-table inheritance (`INNER JOIN` parent-chain reads), chunked streaming `iterator(chunk_size=...)`, `ExpressionWrapper(Q(...), output_field=BooleanField())`, and SQLite `Decimal` `HAVING` comparisons. See [ADR-014](docs/ADR-014-slice-12-datetime-json-inheritance-iterator.md).
- **Slice 13 (Unified Rust DB Backends & Native Async `tokio-postgres` Wire)**: Drop-in Django database backends (`stochelo.backends.sqlite3` and `stochelo.backends.postgresql`) owning the active Rust session so `direct_driver()` runs inside `transaction.atomic()`, `savepoint()`, `ATOMIC_REQUESTS = True`, and `:memory:` SQLite with full uncommitted-write visibility, plus a GIL-free `tokio-postgres` connection pool powering native concurrent `aget()`, `acount()`, `aexists()`, `afirst()`, `alast()`, and `stochelo.alist()`. See [ADR-015](docs/ADR-015-slice-13-unified-rust-backends-async-wire.md).
- **Production Readiness (`StocheloConfig`, Shadow/Canary Verification & CI)**: Zero-boilerplate Django `INSTALLED_APPS` integration (`settings.STOCHELO`), sampled shadow/canary verification (`shadow_check()` / `enable_shadow_check()`) comparing Stochelo against stock Django on live read queries while returning stock results by default, live telemetry hooks, PostgreSQL official-suite test runner, and multi-job GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)). See [ADR-013](docs/ADR-013-production-readiness-shadow-mode-ci.md).
- **Upstream Django 6.0.11 3VL Bug Reports**: Lean 4 + Hypothesis differential testing uncovered two silent NULL-FK row-dropping bugs in stock Django 6.0.11 (`django/db/models/sql/query.py:1641-1647`) reproducing identically on SQLite and PostgreSQL 18.7, documented with standalone reproducers, a 1-line upstream fix, and 12 Lean 4 counterexample and universality proofs in [`docs/upstream-django-bugs/`](docs/upstream-django-bugs/README.md).

## Benchmarks

Measured on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, Rust 1.99.1, PyO3 0.29.3, Go 1.27.4, SQLite 3.53.1, PostgreSQL 18.7).

### Rust (PyO3) vs Go (`c-shared`) vs Stock Django 6.0.11

| Metric | Stock Django 6.0.11 | Go `cgo` (JSON) | Go `cgo` (Flat C ABI) | Rust (PyO3) |
|---|---:|---:|---:|---:|
| SQL compile median | `120.71 us` | `9.96 us` | `2.08 us` | **`0.78 us`** (154.6x vs Django) |
| Hydrate 100 `Model` instances | `101.32 us` | Python fallback | Python fallback | **`19.70 us`** (5.14x vs Django) |
| E2E 100-row SQLite query | `352.79 us` | N/A | `189.49 us` | **`101.61 us`** (3.47x vs Django) |
| Import latency / RSS delta / OS threads | baseline (`16.12 MB`, 1 thr) | `2.66 ms` / `+3.65 MB` / `7` thr | `2.66 ms` / `+3.65 MB` / `7` thr | **`0.52 ms` / `+0.21 MB` / `1` thr** |

### End-to-End Slice 1 Read Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload (500 seeded rows) | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `filter().exclude().order_by()[:100]` (100 models) | `359.89 us` | `120.47 us` | **2.99x** | `698.25 us` | `207.29 us` | **3.37x** |
| `filter(Q \| Q).exclude(tag=None).values_list(..., flat=True)[:100]` | `161.38 us` | `45.12 us` | **3.58x** | `267.91 us` | `142.30 us` | **1.88x** |
| `Model.objects.get(pk=...)` | `72.07 us` | `18.99 us` | **3.80x** | `128.45 us` | `70.70 us` | **1.82x** |
| `filter().exclude().count()` | `144.25 us` | `29.92 us` | **4.82x** | `214.08 us` | `88.11 us` | **2.43x** |
| `filter().exists()` | `81.12 us` | `13.91 us` | **5.83x** | `133.12 us` | `58.65 us` | **2.27x** |
| `filter(tag__in=[])` (`EmptyResultSet` short-circuit) | `50.56 us` | `5.33 us` | **9.49x** | `48.09 us` | `5.20 us` | **9.25x** |

### End-to-End Slice 2 Write Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `create()` (single model + `RETURNING`) | `50.06 us` | `23.46 us` | **2.13x** | `177.07 us` | `122.73 us` | **1.44x** |
| `bulk_create()` (500 models + `RETURNING` / PG `UNNEST`) | `3,525.99 us` | `1,449.02 us` | **2.43x** | `5,225.22 us` | `3,881.61 us` | **1.35x** |
| `filter().exclude().update()` | `121.40 us` | `50.70 us` | **2.39x** | `861.03 us` | `691.88 us` | **1.24x** |
| `filter().exclude().delete()` | `131.76 us` | `53.83 us` | **2.45x** | `282.00 us` | `204.59 us` | **1.38x** |
| `filter(tag__in=[]).update()` short-circuit | `31.98 us` | `4.88 us` | **6.55x** | `32.99 us` | `4.92 us` | **6.71x** |
| `filter(tag__in=[]).delete()` short-circuit | `48.76 us` | `6.40 us` | **7.62x** | `48.15 us` | `6.54 us` | **7.36x** |

### End-to-End Slice 3 Single-Hop Join Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `select_related("author", "publisher")` x 100 rows (300 models) | `710.05 us` | `200.45 us` | **3.54x** | `1,382.95 us` | `778.80 us` | **1.78x** |
| `exclude(author__name=...).order_by("author__name")[:100]` | `400.53 us` | `136.35 us` | **2.94x** | `1,654.83 us` | `665.22 us` | **2.49x** |
| `select_related("author", "publisher").get(pk=...)` | `138.14 us` | `40.98 us` | **3.37x** | `236.87 us` | `138.64 us` | **1.71x** |
| `filter(publisher__active=True).values(...)[:100]` | `172.70 us` | `70.39 us` | **2.45x** | `339.07 us` | `220.05 us` | **1.54x** |
| `filter(author__country=...).exclude(publisher__active=False).count()` | `172.22 us` | `53.81 us` | **3.20x** | `346.65 us` | `196.67 us` | **1.76x** |
| `filter(author__country="NL").exists()` | `75.65 us` | `13.90 us` | **5.44x** | `163.28 us` | `73.06 us` | **2.23x** |

### End-to-End Slice 4 Expression & Aggregation Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload (600 seeded rows) | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `aggregate(Count*, Count(distinct), Count(filter=Q), Sum, Avg, Min, Max)` | `343.39 us` | `105.82 us` | **3.25x** | `939.24 us` | `341.49 us` | **2.75x** |
| `values("tag").annotate(Count, Sum, Avg).filter(n__gt=20).order_by("-total")` | `297.71 us` | `159.93 us` | **1.86x** | `359.64 us` | `178.79 us` | **2.01x** |
| `annotate(F+F, Coalesce).filter(...).order_by(...)[:100]` (100 models) | `499.89 us` | `198.53 us` | **2.52x** | `554.71 us` | `257.14 us` | **2.16x** |
| `exclude(score=F("bonus")).order_by("id")[:100]` (100 models) | `334.89 us` | `98.68 us` | **3.39x** | `358.65 us` | `139.68 us` | **2.57x** |
| `filter(tag="t0").update(base=F("base") + 1)` (60 rows) | `92.17 us` | `36.31 us` | **2.54x** | `173.02 us` | `111.17 us` | **1.56x** |
| `none().aggregate(Count, Sum(default=0), Avg)` (0-query short-circuit) | `133.28 us` | `14.76 us` | **9.03x** | `133.54 us` | `15.01 us` | **8.90x** |

### End-to-End Slice 5 Multi-Hop Join & `prefetch_related` Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `select_related("writer__house__country")[:100]` (400 models) | `849.01 us` | `327.60 us` | **2.59x** | `1,445.41 us` | `845.69 us` | **1.71x** |
| `exclude(writer__house__country__code="C0")[:100]` | `352.93 us` | `109.22 us` | **3.23x** | `991.87 us` | `301.68 us` | **3.29x** |
| `select_related("bio")` (reverse O2O x 60 rows) | `323.79 us` | `127.05 us` | **2.55x** | `487.73 us` | `295.87 us` | **1.65x** |
| `annotate(Count("novels"), Sum("novels__pages")).filter(n__gte=1)` | `396.85 us` | `188.05 us` | **2.11x** | `840.42 us` | `518.64 us` | **1.62x** |
| `prefetch_related("novels")` (60 parents, 540 children) | `2,940.71 us` | `1,241.26 us` | **2.37x** | `4,209.94 us` | `1,629.31 us` | **2.58x** |
| `prefetch_related("topics")` (M2M: 100 novels, 300 topics) | `2,763.99 us` | `1,319.04 us` | **2.10x** | `3,847.15 us` | `1,946.24 us` | **1.98x** |
| `prefetch_related(Prefetch("novels", ..., to_attr="pub_novels"))` | `1,776.53 us` | `688.87 us` | **2.58x** | `2,466.21 us` | `949.18 us` | **2.60x** |

### End-to-End Slice 6 Advanced Expression & Subquery Speedups (`with stochelo.patch_django():` vs Stock Django 6.0.11)

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `annotate(Case(When(...)))[:100]` | `457.10 us` | `144.14 us` | **3.17x** | `636.07 us` | `400.68 us` | **1.59x** |
| `annotate(Concat, Upper, Lower, Length, NullIf)[:100]` | `542.23 us` | `175.19 us` | **3.10x** | `1,013.67 us` | `368.88 us` | **2.75x** |
| `annotate(Subquery(...OuterRef...))[:100]` | `537.10 us` | `218.55 us` | **2.46x** | `949.11 us` | `667.13 us` | **1.42x** |
| `filter(Exists(...OuterRef...))[:100]` | `511.36 us` | `177.88 us` | **2.87x** | `1,109.70 us` | `549.60 us` | **2.02x** |
| `filter(id__in=QuerySet.values(...))[:100]` | `437.90 us` | `159.68 us` | **2.74x** | `782.66 us` | `425.68 us` | **1.84x** |
| `filter(Exists(Model.objects.none()))` (0-query short-circuit) | `122.34 us` | `13.42 us` | **9.12x** | `184.62 us` | `13.85 us` | **13.33x** |
| `update(points=Case(When(...)))` (300 rows) | `148.88 us` | `57.78 us` | **2.58x** | `674.14 us` | `599.38 us` | **1.12x** |

### End-to-End Slice 7 Rich Types, Locking & `only`/`defer` Speedups

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Rich-type filter + order (`Decimal`, `Date`, `UUID` x 100) | `260.98 us` | `148.43 us` | **1.76x** | `571.92 us` | `234.73 us` | **2.44x** |
| `aggregate(Sum(Decimal), Min/Max(Date))` | `250.98 us` | `74.58 us` | **3.37x** | `271.71 us` | `117.34 us` | **2.32x** |
| `only("label")[:100]` narrow projection | `409.96 us` | `154.10 us` | **2.66x** | `352.34 us` | `147.89 us` | **2.38x** |
| `in_bulk()` (100 rows) | `810.57 us` | `451.02 us` | **1.80x** | `976.74 us` | `805.60 us` | **1.21x** |
| `contains()` + `latest()` | `330.55 us` | `164.59 us` | **2.01x** | `371.68 us` | `238.73 us` | **1.56x** |
| `select_for_update(nowait=True)[:50]` (PostgreSQL) | N/A | N/A | N/A | `586.71 us` | `386.17 us` | **1.52x** |
| `distinct("bucket")` (`DISTINCT ON`, PostgreSQL) | N/A | N/A | N/A | `583.28 us` | `483.70 us` | **1.21x** |

### End-to-End Slice 8 Upserts, `bulk_update` & Instance Write Speedups

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `bulk_update()` (200 rows x 2 fields) | `18,530.58 us` | `349.27 us` | **53.06x** | `22,599.95 us` | `4,190.60 us` | **5.39x** |
| `bulk_create(ignore_conflicts=True)` (200 rows) | `1,496.38 us` | `585.89 us` | **2.55x** | `3,876.09 us` | `3,100.51 us` | **1.25x** |
| `bulk_create(update_conflicts=True)` (200 rows) | `1,541.42 us` | `655.20 us` | **2.35x** | `5,365.12 us` | `4,900.43 us` | **1.09x** |
| `get_or_create()` (existing hit) | `82.12 us` | `15.85 us` | **5.18x** | `158.88 us` | `82.64 us` | **1.92x** |
| `update_or_create()` (existing update) | `199.95 us` | `45.54 us` | **4.39x** | `550.01 us` | `334.79 us` | **1.64x** |
| `Model.save(update_fields=[...])` | `63.85 us` | `16.79 us` | **3.80x** | `219.56 us` | `140.21 us` | **1.57x** |
| `Model.refresh_from_db()` | `85.51 us` | `10.62 us` | **8.05x** | `179.31 us` | `101.87 us` | **1.76x** |

### End-to-End Slice 9 M2M, Anti-Join, Proxy & Combinator Speedups

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Anti-join `exclude(rev_fk__...)[:100]` | `565.39 us` | `156.77 us` | **3.61x** | `959.59 us` | `257.40 us` | **3.73x** |
| `filter(m2m__slug=...).distinct()[:100]` | `188.05 us` | `70.39 us` | **2.67x** | `319.60 us` | `192.92 us` | **1.66x** |
| `annotate(Count("m2m"))[:100]` | `382.18 us` | `182.45 us` | **2.09x** | `412.59 us` | `213.25 us` | **1.93x** |
| Proxy model `filter()` + hydration (100 rows) | `285.96 us` | `106.24 us` | **2.69x** | `325.55 us` | `150.06 us` | **2.17x** |
| `qs1.union(qs2).order_by(...)[:80]` | `319.81 us` | `113.91 us` | **2.81x** | `452.73 us` | `216.04 us` | **2.10x** |
| `qs1.intersection(qs2).count()` | `206.74 us` | `63.14 us` | **3.27x** | `319.92 us` | `151.03 us` | **2.12x** |
| Combinator empty short-circuit (0 SQL) | `105.01 us` | `14.64 us` | **7.17x** | `105.63 us` | `14.34 us` | **7.37x** |

### End-to-End Slice 10 Window Functions, Extended Functions & Cascade `delete()` Speedups

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `Window(RowNumber, Rank, Lag)` (100 rows) | `1,057.59 us` | `628.39 us` | **1.68x** | `1,327.39 us` | `605.41 us` | **2.19x** |
| `Window(Sum, Avg)` with `RowRange` frame (100 rows) | `1,208.38 us` | `883.19 us` | **1.37x** | `975.03 us` | `600.55 us` | **1.62x** |
| `Cast`, `Greatest`, `Least` (100 rows) | `513.42 us` | `202.44 us` | **2.54x** | `575.86 us` | `273.40 us` | **2.11x** |
| `Trim`, `Substr`, `Replace` (100 rows) | `548.04 us` | `227.39 us` | **2.41x** | `589.41 us` | `273.57 us` | **2.15x** |
| Multi-level cascade `delete()` (`CASCADE` + `SET_NULL` + M2M) | `555.18 us` | `86.29 us` | **6.43x** | `1,255.30 us` | `567.95 us` | **2.21x** |
| Cascade `delete()` empty short-circuit | `68.23 us` | `12.05 us` | **5.66x** | `69.06 us` | `12.07 us` | **5.72x** |

### End-to-End Slice 11 Direct Rust Wire Driver (3-Way: Stock Django vs DB-API vs Direct Wire)

| Workload | File SQLite Stock | SQLite DB-API | SQLite Direct Wire | Wire vs Stock | PG 18.7 Stock | PG DB-API | PG Direct Wire | Wire vs Stock |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `select` 100 `Model` rows | `410.61 us` | `132.68 us` | `74.66 us` | **5.50x** | `425.25 us` | `237.27 us` | `168.75 us` | **2.52x** |
| `select` 500 `Model` rows | `1,347.57 us` | `452.09 us` | `255.05 us` | **5.28x** | `1,819.65 us` | `859.91 us` | `744.45 us` | **2.44x** |
| `select_related` 100 rows (300 models) | `951.74 us` | `334.65 us` | `219.75 us` | **4.33x** | `1,720.67 us` | `861.40 us` | `648.70 us` | **2.65x** |
| `values_list(..., flat=True)[:100]` | `137.18 us` | `57.05 us` | `33.43 us` | **4.10x** | `178.68 us` | `104.48 us` | `94.43 us` | **1.89x** |
| `get(pk=...)` | `99.19 us` | `43.29 us` | `23.06 us` | **4.30x** | `183.21 us` | `102.58 us` | `74.11 us` | **2.47x** |
| `count()` | `141.01 us` | `41.39 us` | `32.55 us` | **4.33x** | `219.52 us` | `114.19 us` | `101.42 us` | **2.16x** |
| `exists()` | `92.44 us` | `23.05 us` | `16.61 us` | **5.57x** | `153.81 us` | `77.01 us` | `62.49 us` | **2.46x** |
| `aggregate()` multi-metric | `280.27 us` | `81.17 us` | `69.19 us` | **4.05x** | `333.65 us` | `147.48 us` | `122.84 us` | **2.72x** |

### End-to-End Slice 12 Date/Time, JSONField, Regex, Concrete MTI, `iterator()` & Decimal `HAVING` Speedups

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Date/time `__year` filter + `Extract*`/`TruncDate` (100 rows) | `1,029.54 us` | `758.69 us` | **1.36x** | `1,327.20 us` | `1,005.06 us` | **1.32x** |
| `regex` / `iregex` filter (100 rows) | `608.14 us` | `424.76 us` | **1.43x** | `1,123.19 us` | `1,020.79 us` | **1.10x** |
| `JSONField` nested path + `has_key` filter (100 rows) | `684.31 us` | `459.71 us` | **1.49x** | `1,079.18 us` | `810.50 us` | **1.33x** |
| Concrete MTI child filter + hydrate (100 rows) | `271.89 us` | `88.04 us` | **3.09x** | `588.47 us` | `214.28 us` | **2.75x** |
| `iterator(chunk_size=50)` over 400 rows | `1,738.50 us` | `1,215.64 us` | **1.43x** | `3,243.26 us` | `2,934.06 us` | **1.11x** |
| `ExpressionWrapper(Q(...), BooleanField)` annotate (100 rows) | `589.62 us` | `337.91 us` | **1.74x** | `945.76 us` | `664.77 us` | **1.42x** |
| `Decimal` `GROUP BY` + `HAVING` | `183.43 us` | `96.41 us` | **1.90x** | `379.76 us` | `151.66 us` | **2.50x** |

### End-to-End Slice 13 Unified Rust DB Backends (In-Transaction & `:memory:`) and Native Async `tokio-postgres`

| In-Transaction / `:memory:` Workload | SQLite Stock | SQLite Unified Rust | SQLite Speedup | PG 18.7 Stock | PG 18.7 Unified Rust | PG Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `:memory:` SQLite `select` 100 `Model` rows | `376.04 us` | `62.37 us` | **6.03x** | N/A | N/A | N/A |
| Inside `atomic()`: `select` 100 `Model` rows | `386.61 us` | `84.53 us` | **4.57x** | `442.49 us` | `223.06 us` | **1.98x** |
| Inside `atomic()`: `select_related` 100 rows (300 models) | `882.24 us` | `227.98 us` | **3.87x** | `1,087.86 us` | `450.75 us` | **2.41x** |
| Inside `atomic()`: 5-query request batch | `1,066.51 us` | `283.32 us` | **3.76x** | `1,640.89 us` | `670.04 us` | **2.45x** |
| Inside `atomic()`: read + write cycle | `806.41 us` | `446.08 us` | **1.81x** | `944.42 us` | `512.51 us` | **1.84x** |
| Inside `atomic()`: `aggregate()` multi-metric | `252.97 us` | `77.66 us` | **3.26x** | `369.72 us` | `208.41 us` | **1.77x** |

| Concurrent Async PostgreSQL 18.7 Workload (`asyncio.gather` x 20) | Stock Django Async (`sync_to_async`) | Stochelo `tokio-postgres` Pool | Speedup |
|---|---:|---:|---:|
| 20 concurrent `aget(pk=...)` | `3,723.38 us` | `1,439.13 us` | **2.59x** |
| 20 concurrent `acount()` | `4,880.81 us` | `1,418.37 us` | **3.44x** |
| 20 concurrent `aexists()` | `4,296.08 us` | `1,299.53 us` | **3.31x** |
| 20 concurrent `alist(qs.select_related(...)[:25])` | `15,697.17 us` | `3,194.88 us` | **4.91x** |

## Usage

### Django `INSTALLED_APPS` + shadow/canary rollout

```python
# settings.py
INSTALLED_APPS = [
    "stochelo",
    # ...
]

STOCHELO = {
    "ENABLED": True,
    "DIRECT_DRIVER": False,         # True enables direct Rust wire reads
    "SHADOW_SAMPLE_RATE": 0.05,     # Compare 5% of read queries against stock Django
    "SHADOW_ON_MISMATCH": "log",    # "log" | "raise" | callable
    "SHADOW_RETURN_NATIVE": False,  # False always returns stock Django during shadow rollout
}
```

### Unified Rust database backends + native async PostgreSQL

```python
# settings.py
DATABASES = {
    "default": {
        "ENGINE": "stochelo.backends.postgresql",  # or "stochelo.backends.sqlite3"
        "NAME": "app_db",
        "ATOMIC_REQUESTS": True,
    }
}
```

```python
import asyncio
import stochelo

stochelo.install()
stochelo.enable_direct_driver()

# Runs directly over the unified Rust session inside transaction.atomic(),
# or concurrently on a GIL-free tokio-postgres pool for async reads:
async def load_dashboard():
    total, recent = await asyncio.gather(
        Article.objects.filter(published=True).acount(),
        stochelo.alist(Article.objects.select_related("author").order_by("-id")[:25]),
    )
    return total, recent
```

### Global drop-in mode (with optional direct Rust wire driver)

```python
import stochelo

stochelo.install()  # or use `with stochelo.patch_django():`
# Optional: enable zero-tuple-allocation Rust SQLite/PostgreSQL wire reads outside atomic blocks
stochelo.enable_direct_driver()  # or `with stochelo.direct_driver():`
articles = list(Article.objects.filter(published=True).exclude(tag="draft").order_by("-id")[:50])
print(stochelo.get_telemetry())
```

### Per-model incremental opt-in

```python
from django.db import models
from stochelo import StocheloManager

class Article(models.Model):
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=True)
    objects = StocheloManager()
```

## Verification Summary

| Verification Layer | Command | Result |
|---|---|---|
| Lean 4 machine-checked proofs (0 `sorry`, standard axioms only) | `cd formal && lake build` | **190 public theorems** verified across 15 proof modules (Slices 1 through 13, shadow mode, and upstream Django 3VL counterexamples) |
| Rust core unit tests & Clippy lint gate | `cargo test --no-default-features && cargo clippy --no-default-features -- -D warnings` | **44/44 passed**, **0 warnings** |
| SQLite + Lean 4 oracle + production readiness suites (Slices 1 through 10 & 12) | `pytest tests/test_slice1..10 tests/test_slice12_coverage_ext.py tests/test_differential_lean_oracle.py tests/test_production_readiness.py` | **165/165 passed** (**975+** 3-way Lean 4 oracle Hypothesis fuzz cases) |
| Direct wire v1/v2, unified backends & async `tokio-postgres`, upstream Django bugs, and live PostgreSQL 18.7 suites | `pytest` across all 9 wire / async / bug / PostgreSQL test files | **77/77 passed** (**242/242** total pytest tests) |
| Official Django 6.0.11 ORM test suites on SQLite (**47 suites**) | `python tests/run_django_official_tests.py ...` (47 suites) | **3,346/3,346 passed, 0 failures** (`9,532` native Rust executions, `65.64%` native coverage) |
| Official Django 6.0.11 ORM test suites on live PostgreSQL 18.7 (**47 suites**) | `python tests/run_django_official_tests_postgres.py ...` (47 suites) | **3,346/3,346 passed, 0 failures** (`9,652` native Rust executions, `65.65%` native coverage; 23-suite core run `68.61%` native in `7.103s` vs `7.416s` stock) |
| Official Django 6.0.11 `transactions` suite on unified `stochelo.backends.sqlite3` + `direct_driver()` | Verified via `test_slice13_wire_v2_backends_async.py` + `runtests.py transactions` | **87/87 passed, 0 failures** |

## Quickstart

```bash
# 1. Build Lean 4 proofs and executable reference oracle
(cd formal && lake build)

# 2. Create Python environment and build the Rust/PyO3 extension
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python "django==6.0.11" pytest hypothesis maturin "psycopg[binary]"
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --release

# 3. Run Rust, Clippy, SQLite, Lean oracle, production, wire, async, upstream-bug, and PostgreSQL suites
cargo clippy --no-default-features -- -D warnings
cargo test --no-default-features
.venv/bin/pytest -q \
  tests/test_slice1_equivalence.py \
  tests/test_slice2_writes.py \
  tests/test_slice3_joins.py \
  tests/test_slice4_expressions_aggregations.py \
  tests/test_slice5_multihop_prefetch.py \
  tests/test_slice6_advanced_exprs_subqueries.py \
  tests/test_slice7_rich_types_locking_defer.py \
  tests/test_slice8_upserts_instance_writes.py \
  tests/test_slice9_m2m_antijoin_combinators.py \
  tests/test_slice10_windows_funcs_cascade.py \
  tests/test_slice12_coverage_ext.py \
  tests/test_differential_lean_oracle.py \
  tests/test_production_readiness.py
for f in \
  tests/test_slice11_direct_wire_driver.py \
  tests/test_slice13_wire_v2_backends_async.py \
  tests/test_upstream_django_bugs.py \
  tests/test_postgres_equivalence.py \
  tests/test_slice7_postgres.py \
  tests/test_slice8_postgres.py \
  tests/test_slice9_postgres.py \
  tests/test_slice10_postgres.py \
  tests/test_slice12_postgres.py; do
  .venv/bin/pytest -q "$f"
done

# 4. Clone Django 6.0.11 tests and run all 47 official suites on SQLite and live PostgreSQL
git clone --depth 1 --branch 6.0.11 --filter=blob:none --sparse https://github.com/django/django.git vendor/django
git -C vendor/django sparse-checkout set tests django
SUITES="select_related select_related_onetoone select_related_regress bulk_create update update_only_fields get_or_create delete delete_regress signals basic ordering null_queries or_lookups lookup queries empty get_earliest_or_latest get_object_or_404 pagination transactions aggregation aggregation_regress annotations expressions expressions_case expressions_window db_functions prefetch_related many_to_one many_to_one_null one_to_one reverse_lookup defer defer_regress select_for_update distinct_on_fields model_fields many_to_many m2m_regress m2m_recursive m2m_through m2m_intermediary proxy_models proxy_model_inheritance model_inheritance model_inheritance_regress"
.venv/bin/python tests/run_django_official_tests.py $SUITES
.venv/bin/python tests/run_django_official_tests_postgres.py $SUITES

# 5. Reproduce benchmarks (Slices 1 through 13)
.venv/bin/python benchmarks/slice1_before_after.py sqlite
.venv/bin/python benchmarks/slice1_before_after.py postgres
.venv/bin/python benchmarks/slice2_writes_before_after.py sqlite
.venv/bin/python benchmarks/slice2_writes_before_after.py postgres
.venv/bin/python benchmarks/slice3_joins_before_after.py sqlite
.venv/bin/python benchmarks/slice3_joins_before_after.py postgres
.venv/bin/python benchmarks/slice4_expressions_before_after.py sqlite
.venv/bin/python benchmarks/slice4_expressions_before_after.py postgres
.venv/bin/python benchmarks/slice5_multihop_prefetch_before_after.py sqlite
.venv/bin/python benchmarks/slice5_multihop_prefetch_before_after.py postgres
.venv/bin/python benchmarks/slice6_adv_exprs_subqueries_before_after.py sqlite
.venv/bin/python benchmarks/slice6_adv_exprs_subqueries_before_after.py postgres
.venv/bin/python benchmarks/slice7_rich_types_before_after.py sqlite
.venv/bin/python benchmarks/slice7_rich_types_before_after.py postgres
.venv/bin/python benchmarks/slice8_upserts_writes_before_after.py sqlite
.venv/bin/python benchmarks/slice8_upserts_writes_before_after.py postgres
.venv/bin/python benchmarks/slice9_rel_combinators_before_after.py sqlite
.venv/bin/python benchmarks/slice9_rel_combinators_before_after.py postgres
.venv/bin/python benchmarks/slice10_windows_cascade_before_after.py sqlite
.venv/bin/python benchmarks/slice10_windows_cascade_before_after.py postgres
.venv/bin/python benchmarks/slice11_wire_driver_before_after.py sqlite
.venv/bin/python benchmarks/slice11_wire_driver_before_after.py postgres
.venv/bin/python benchmarks/slice12_coverage_ext_before_after.py sqlite
.venv/bin/python benchmarks/slice12_coverage_ext_before_after.py postgres
.venv/bin/python benchmarks/slice13_wire_v2_before_after.py sqlite
.venv/bin/python benchmarks/slice13_wire_v2_before_after.py postgres
```
