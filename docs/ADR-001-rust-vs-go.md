# ADR-001: Native Engine Language Selection (Rust/PyO3 vs Go/c-shared)

## Context

We are building a drop-in strangler replacement for Django's ORM (`django==6.0.11`). Because Django models, QuerySets, Managers, transactions (`transaction.atomic()`), and test suites run inside a CPython process, every strangled ORM call crosses the Python-to-native boundary and must materialize Python `Model` instances (or `dict`/`tuple` rows) without breaking CPython's runtime model (including Gunicorn/uWSGI `os.fork()` prefork workers).

We benchmarked three implementations executing the exact same Django ORM workload on Apple Silicon (`darwin/arm64`, CPython 3.14.5, Django 6.0.11, Rust 1.99.1, PyO3 0.29.3, Go 1.27.4):

1. **Stock Django 6.0.11 (Python)**
2. **Go (`go build -buildmode=c-shared`, called via `ctypes`)** tested with both JSON serialization and a flat zero-JSON C ABI
3. **Rust (PyO3 native CPython extension compiled with `--release`, LTO)**

Reproducible harness: [`benchmarks/rust_vs_go/run_benchmark.py`](../benchmarks/rust_vs_go/run_benchmark.py) and raw output in [`benchmarks/rust_vs_go/results.json`](../benchmarks/rust_vs_go/results.json).

## Measured Results

| Metric | Stock Django 6.0.11 | Go `cgo` (JSON) | Go `cgo` (Flat C ABI) | Rust (PyO3) | Rust vs Django | Rust vs Go |
|---|---:|---:|---:|---:|---:|---:|
| SQL compile median (3 filters, 2 order-by, slice) | `120.71 us` (8.3k ops/s) | `9.96 us` (100k ops/s) | `2.08 us` (482k ops/s) | **`0.78 us`** (1.28M ops/s) | **154.6x faster** | **2.66x** (flat) / **12.75x** (JSON) |
| Hydrate 100 Django `Model` instances | `101.32 us` (9.9k/s) | N/A (Python fallback) | N/A (Python fallback) | **`19.70 us`** (50.8k/s) | **5.14x faster** | Native C-API only in Rust |
| End-to-end 100-row SQLite query (compile + execute + hydrate) | `352.79 us` (2.83k qps) | N/A | `189.49 us` (5.28k qps) | **`101.61 us`** (9.84k qps) | **3.47x faster** | **1.86x faster** |
| Library import / load latency | N/A | `2.66 ms` | `2.66 ms` | **`0.52 ms`** | N/A | **5.1x faster** |
| Process RSS delta on import (baseline `16.12 MB`) | `0.00 MB` | `+3.65 MB` | `+3.65 MB` | **`+0.21 MB`** | N/A | **17.4x less RAM** |
| OS threads after import | `1` | `7` | `7` | **`1`** | Same as Python | Single-threaded (`fork()`-safe) |
| Compiled shared library size | N/A | `2,625 KB` | `2,625 KB` | **`459 KB`** | N/A | **5.7x smaller** |

## Analysis

1. **Boundary and hydration dominance**: Compiling SQL is only half of Django ORM CPU overhead; instantiating Django `Model` objects via `Model.from_db` -> `Model.__init__` is the other half (`101.3 us` per 100 rows). Rust/PyO3 directly constructs Python `Model` instances and `ModelState` dicts through the CPython C-API in `19.7 us` (5.14x faster). Go `c-shared` cannot safely manipulate `PyObject*` across Go's GC and stack-splitting runtime without writing a separate C extension layer, forcing row hydration back into Python and capping its end-to-end gain at 1.86x vs Rust's 3.47x.
2. **Process model compatibility**: Loading a Go `c-shared` library immediately spawns 7 OS threads (Go scheduler, `sysmon`, GC workers) inside the Python process. Django deployments routinely run under prefork workers (`gunicorn`, `uWSGI`, `celery --pool=prefork`), where calling non-async-signal-safe runtime code after `os.fork()` in a multi-threaded process risks deadlocks once Go GC triggers. Rust adds zero background threads (`1` OS thread total) and `+0.21 MB` RSS.
3. **Formal verification alignment**: Rust algebraic `enum` types (`QueryIr`, `FilterNode`, `Lookup`, `SqlValue`, `RouteDecision`) map 1-to-1 onto Lean 4 `inductive` types without sentinel values or untyped `interface{}` / `any` casts, making the Lean 4 specification and executable differential oracle directly isomorphic to the implementation.

## Decision

Select **Rust (PyO3)** for the native ORM core and Python bindings, paired with **Lean 4** for formal specification, machine-checked proofs, and executable differential oracle testing.
