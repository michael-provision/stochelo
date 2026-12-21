# manouche

A drop-in strangler replacement for Django's ORM built in **Rust (PyO3)** and formally specified and verified in **Lean 4** (named after *jazz manouche*, the genre Django Reinhardt pioneered).

Instead of a big-bang rewrite, `manouche` intercepts Django `QuerySet` chains incrementally (one slice at a time), compiles and hydrates eligible queries natively in Rust without instantiating Django's Python `sql.Query` or `SQLCompiler`, and transparently falls back to stock Django whenever a query uses a feature outside the current slice.

## Architecture Decisions

- **Language (Rust/PyO3 over Go/c-shared)**: Selected via head-to-head benchmarking ([ADR-001](docs/ADR-001-rust-vs-go.md)). Rust beat Go across every measured metric: `0.78 us` vs `2.08 us` (flat C ABI) / `9.96 us` (JSON) SQL compilation, `19.7 us` native CPython C-API hydration for 100 `Model` instances (which Go cannot do without a separate C extension), `+0.21 MB` RSS and `1` OS thread on import vs `+3.65 MB` and `7` OS threads for Go (`os.fork()` prefork safety).
- **Formal Verification (Lean 4.37.1)**: Core Slice 1 semantics, SQL 3-valued logic (`NULL` handling under `exclude()` and `~Q()`), chained slicing algebra, parameter bijection, and strangler routing soundness are machine-checked in [`formal/Manouche/Proofs.lean`](formal/Manouche/Proofs.lean) with **zero `sorry`s** and only standard axioms (`propext`, `Classical.choice`, `Quot.sound`). The same Lean specification compiles to an executable reference oracle (`lake exe manouche_oracle`) used in 3-way Hypothesis differential testing (`Lean 4 Oracle == Rust Native == Django 6.0.11`).
- **Slice 1 Scope**: Single-table QuerySet read/filter/select/hydrate pipeline (`filter`, `exclude`, nested `Q`/`~Q`, 15 built-in lookups, `order_by`, `reverse`, `distinct`, chained slicing, `values`, `values_list`, `count`, `exists`, `get`, `first`, `last`, `none`, `using`, `transaction.atomic()` compatibility, SQLite and PostgreSQL dialects). See [ADR-002](docs/ADR-002-slice-1-strangler.md) for the strangler boundary and multi-slice roadmap.

## Benchmarks

Measured on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, Rust 1.99.1, PyO3 0.29.3, Go 1.27.4, SQLite 3.53.1, PostgreSQL 18.7).

### Rust (PyO3) vs Go (`c-shared`) vs Stock Django 6.0.11

| Metric | Stock Django 6.0.11 | Go `cgo` (JSON) | Go `cgo` (Flat C ABI) | Rust (PyO3) |
|---|---:|---:|---:|---:|
| SQL compile median | `120.71 us` | `9.96 us` | `2.08 us` | **`0.78 us`** (154.6x vs Django) |
| Hydrate 100 `Model` instances | `101.32 us` | Python fallback | Python fallback | **`19.70 us`** (5.14x vs Django) |
| E2E 100-row SQLite query | `352.79 us` | N/A | `189.49 us` | **`101.61 us`** (3.47x vs Django) |
| Import latency / RSS delta / OS threads | baseline (`16.12 MB`, 1 thr) | `2.66 ms` / `+3.65 MB` / `7` thr | `2.66 ms` / `+3.65 MB` / `7` thr | **`0.52 ms` / `+0.21 MB` / `1` thr** |

### End-to-End Drop-In Speedups (`with patch_django():` vs Stock Django 6.0.11)

| Workload (500 seeded rows) | SQLite Stock | SQLite Native | SQLite Speedup | PostgreSQL 18.7 Stock | PostgreSQL 18.7 Native | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| `filter().exclude().order_by()[:100]` (100 models) | `359.89 us` | `120.47 us` | **2.99x** | `698.25 us` | `207.29 us` | **3.37x** |
| `filter(Q \| Q).exclude(tag=None).values_list(..., flat=True)[:100]` | `161.38 us` | `45.12 us` | **3.58x** | `267.91 us` | `142.30 us` | **1.88x** |
| `Model.objects.get(pk=...)` | `72.07 us` | `18.99 us` | **3.80x** | `128.45 us` | `70.70 us` | **1.82x** |
| `filter().exclude().count()` | `144.25 us` | `29.92 us` | **4.82x** | `214.08 us` | `88.11 us` | **2.43x** |
| `filter().exists()` | `81.12 us` | `13.91 us` | **5.83x** | `133.12 us` | `58.65 us` | **2.27x** |
| `filter(tag__in=[])` (`EmptyResultSet` short-circuit) | `50.56 us` | `5.33 us` | **9.49x** | `48.09 us` | `5.20 us` | **9.25x** |

## Usage

### Global drop-in mode

```python
import manouche

manouche.install()  # or use `with manouche.patch_django():`
articles = list(Article.objects.filter(published=True).exclude(tag="draft").order_by("-id")[:50])
print(manouche.get_telemetry())
```

### Per-model incremental opt-in

```python
from django.db import models
from manouche import ManoucheManager

class Article(models.Model):
    title = models.CharField(max_length=200)
    published = models.BooleanField(default=True)
    objects = ManoucheManager()
```

## Verification Summary

| Verification Layer | Command | Result |
|---|---|---|
| Lean 4 machine-checked proofs (0 `sorry`, standard axioms only) | `cd formal && lake build` | 11 core theorems verified |
| Rust core unit tests | `cargo test --no-default-features` | 6/6 passed |
| SQLite Slice 1 equivalence suite | `pytest tests/test_slice1_equivalence.py` | 53/53 passed |
| 3-way differential & Hypothesis fuzzing (`Lean 4 == Rust == Django`) | `pytest tests/test_differential_lean_oracle.py` | 80 random ASTs + edge cases passed |
| Live PostgreSQL 18.7 equivalence suite | `pytest tests/test_postgres_equivalence.py` | 21/21 passed |
| Official Django 6.0.11 ORM test suites (11 suites) | `python tests/run_django_official_tests.py basic ordering null_queries or_lookups lookup queries empty get_earliest_or_latest get_object_or_404 pagination transactions` | **867/867 passed, 0 failures** (`559` native Rust executions, `38.55%` coverage) |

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
.venv/bin/pytest -q tests/test_differential_lean_oracle.py
.venv/bin/pytest -q tests/test_postgres_equivalence.py

# 4. Clone Django 6.0.11 tests and run the official suites
git clone --depth 1 --branch 6.0.11 --filter=blob:none --sparse https://github.com/django/django.git vendor/django
git -C vendor/django sparse-checkout set tests django
.venv/bin/python tests/run_django_official_tests.py basic ordering null_queries or_lookups lookup queries empty get_earliest_or_latest get_object_or_404 pagination transactions

# 5. Reproduce benchmarks
.venv/bin/python benchmarks/slice1_before_after.py sqlite
.venv/bin/python benchmarks/slice1_before_after.py postgres
```
