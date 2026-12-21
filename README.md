# stochelo

A drop-in strangler replacement for Django's ORM built in **Rust (PyO3)** and formally specified and verified in **Lean 4** (named after Stochelo Rosenberg, the virtuoso jazz guitarist carrying Django Reinhardt's tradition forward).

Instead of a big-bang rewrite, `stochelo` intercepts Django `QuerySet` chains incrementally (one slice at a time), compiles and hydrates eligible queries natively in Rust without instantiating Django's Python `sql.Query` or `SQLCompiler`, and transparently falls back to stock Django whenever a query uses a feature outside the current slice.

## Architecture Decisions

- **Language (Rust/PyO3 over Go/c-shared)**: Selected via head-to-head benchmarking ([ADR-001](docs/ADR-001-rust-vs-go.md)). Rust beat Go across every measured metric: `0.78 us` vs `2.08 us` (flat C ABI) / `9.96 us` (JSON) SQL compilation, `19.7 us` native CPython C-API hydration for 100 `Model` instances (which Go cannot do without a separate C extension), `+0.21 MB` RSS and `1` OS thread on import vs `+3.65 MB` and `7` OS threads for Go (`os.fork()` prefork safety).
- **Formal Verification (Lean 4.37.1)**: Core Slices 1 through 6 semantics (SQL 3-valued `NULL` negation, chained slicing, write transitions, PostgreSQL `UNNEST`, single-hop and multi-hop `INNER` vs `LEFT OUTER JOIN` promotion, post-left-join effective nullability, scalar expression nullability, `Coalesce` and `Concat` non-null optimization, `Case`/`When` first-match and empty-branch elimination, `NullIf` and string function null propagation, `Exists` 2-valuedness, empty-subquery identities, `NOT IN` nullable-subquery soundness, empty-set aggregate defaults, batched `prefetch_related` equivalence, multi-valued reverse-FK exclusion soundness, parameter bijection, and strangler routing soundness) are machine-checked across [`Proofs.lean`](formal/Stochelo/Proofs.lean), [`WriteProofs.lean`](formal/Stochelo/WriteProofs.lean), [`JoinProofs.lean`](formal/Stochelo/JoinProofs.lean), [`ExprProofs.lean`](formal/Stochelo/ExprProofs.lean), [`MultiHopProofs.lean`](formal/Stochelo/MultiHopProofs.lean), and [`AdvancedExprProofs.lean`](formal/Stochelo/AdvancedExprProofs.lean) with **zero `sorry`s** and only standard axioms (`propext`, `Classical.choice`, `Quot.sound`). The same Lean specification compiles to an executable reference oracle (`lake exe stochelo_oracle`) used in 3-way Hypothesis differential testing (`Lean 4 Oracle == Rust Native == Django 6.0.11`).
- **Slice 1 (Reads)**: Single-table QuerySet read/filter/select/hydrate pipeline (`filter`, `exclude`, nested `Q`/`~Q`, 15 built-in lookups, `order_by`, `reverse`, `distinct`, chained slicing, `values`, `values_list`, `count`, `exists`, `get`, `first`, `last`, `none`, `using`, `transaction.atomic()` compatibility, SQLite and PostgreSQL dialects). See [ADR-002](docs/ADR-002-slice-1-strangler.md).
- **Slice 2 (Writes)**: Single-table writes (`create`, `bulk_create` with PostgreSQL columnar `UNNEST`, `update`, and fast-path `delete`) with verified signal, override, cascade, and transaction-rollback routing guards. See [ADR-003](docs/ADR-003-slice-2-writes.md).
- **Slice 3 (Single-Hop FK Joins)**: Forward `ForeignKey` and `OneToOneField` joins (`select_related`, `fk__field` / `fk__field__lookup` filters and excludes, `values`/`values_list` over joined fields, `order_by("fk__field")` and `order_by("fk")` target-ordering expansion, self-joins, multi-FK aliasing, and single-pass C-API relation hydration). See [ADR-004](docs/ADR-004-slice-3-joins.md).
- **Slice 4 (Expressions & Aggregations)**: `F()`, `Value()`, numeric arithmetic (`+`, `-`, `*`, `/`), `Coalesce()`, expression comparisons in `filter()`/`exclude()`/`order_by()`/`update()`, `aggregate()` (`Count`/`Sum`/`Min`/`Max`/`Avg` with `distinct`, `filter=Q(...)`, `default`, and zero-query `EmptyResultSet`), scalar `annotate()` on `Model`/`values()`/`values_list()` (including single-pass `select_related` + `annotate`), and grouped `values(...).annotate(...)` with `GROUP BY` and `HAVING`. See [ADR-005](docs/ADR-005-slice-4-expressions-aggregations.md).
- **Slice 5 (Multi-Hop Joins, Reverse FKs & `prefetch_related`)**: Arbitrary-depth multi-hop joins (`select_related("a__b__c")`, multi-hop `filter`/`exclude`/`order_by`/`values`), reverse `OneToOneField`, reverse `ForeignKey` filters and Model-level `annotate(Count("books"), Sum("books__pages"))` with `GROUP BY`/`HAVING`, and native batched `prefetch_related` (reverse FK, forward FK/O2O, reverse O2O, M2M through tables, multi-hop chains, and `Prefetch(queryset=..., to_attr=...)`) with single-pass Rust `hydrate_and_group_by_key`. See [ADR-006](docs/ADR-006-slice-5-multihop-joins-prefetch.md).
- **Slice 6 (Advanced Expressions & Subqueries)**: `Case`/`When` (with empty-branch elimination, 3VL-guarded `When` conditions, non-nullability analysis, and `update()` support), `Lower`/`Upper`/`Length`/`NullIf`/`Concat` (with `ConcatPair` flattening and non-null `COALESCE(..., '')`), `ExpressionWrapper` with standard primitive `output_field` coercion, lazy `Subquery` + `OuterRef` (including self-correlated subqueries with collision-free `u0` aliasing), `Exists`/`~Exists` in `filter`/`exclude`/`Q`/`When`/`annotate`, `IN (SELECT ...)` with Lean-verified `NOT IN` nullability safety, and zero-query empty-subquery short-circuiting. See [ADR-007](docs/ADR-007-slice-6-advanced-expressions-subqueries.md).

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

## Usage

### Global drop-in mode

```python
import stochelo

stochelo.install()  # or use `with stochelo.patch_django():`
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
| Lean 4 machine-checked proofs (0 `sorry`, standard axioms only) | `cd formal && lake build` | 72 core theorems verified (Slices 1 through 6) |
| Rust core unit tests | `cargo test --no-default-features` | 13/13 passed |
| SQLite Slice 1 through 6 equivalence suites | `pytest tests/test_slice1_equivalence.py tests/test_slice2_writes.py tests/test_slice3_joins.py tests/test_slice4_expressions_aggregations.py tests/test_slice5_multihop_prefetch.py tests/test_slice6_advanced_exprs_subqueries.py` | 108/108 passed |
| 3-way differential & Hypothesis fuzzing (`SELECT`, `UPDATE`, `DELETE`, `JOIN`, `EXPR + AGG`, `MULTI-HOP`, `PREFETCH`, `ADV EXPR + SUBQUERY`) | `pytest tests/test_differential_lean_oracle.py` | 440 random ASTs + edge cases passed |
| Live PostgreSQL 18.7 equivalence suite (Slices 1 through 6) | `pytest tests/test_postgres_equivalence.py` | 26/26 passed |
| Official Django 6.0.11 ORM test suites (30 suites) | `python tests/run_django_official_tests.py select_related select_related_onetoone select_related_regress bulk_create update delete delete_regress signals basic ordering null_queries or_lookups lookup queries empty get_earliest_or_latest get_object_or_404 pagination transactions aggregation aggregation_regress annotations expressions expressions_case db_functions prefetch_related many_to_one many_to_one_null one_to_one reverse_lookup` | **2,329/2,329 passed, 0 failures** (`6,655` native Rust executions, `3.596s` vs `3.967s` stock) |

## Quickstart

```bash
# 1. Build Lean 4 proofs and executable reference oracle
(cd formal && lake build)

# 2. Create Python environment and build the Rust/PyO3 extension
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python "django==6.0.11" pytest hypothesis maturin "psycopg[binary]"
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --release

# 3. Run all verification suites
cargo test --no-default-features
.venv/bin/pytest -q tests/test_slice1_equivalence.py
.venv/bin/pytest -q tests/test_slice2_writes.py
.venv/bin/pytest -q tests/test_slice3_joins.py
.venv/bin/pytest -q tests/test_slice4_expressions_aggregations.py
.venv/bin/pytest -q tests/test_slice5_multihop_prefetch.py
.venv/bin/pytest -q tests/test_slice6_advanced_exprs_subqueries.py
.venv/bin/pytest -q tests/test_differential_lean_oracle.py
.venv/bin/pytest -q tests/test_postgres_equivalence.py

# 4. Clone Django 6.0.11 tests and run the official suites
git clone --depth 1 --branch 6.0.11 --filter=blob:none --sparse https://github.com/django/django.git vendor/django
git -C vendor/django sparse-checkout set tests django
.venv/bin/python tests/run_django_official_tests.py select_related select_related_onetoone select_related_regress bulk_create update delete delete_regress signals basic ordering null_queries or_lookups lookup queries empty get_earliest_or_latest get_object_or_404 pagination transactions aggregation aggregation_regress annotations expressions expressions_case db_functions prefetch_related many_to_one many_to_one_null one_to_one reverse_lookup

# 5. Reproduce benchmarks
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
```
