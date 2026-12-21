# ADR-012: Slice 11 Direct Rust Wire Execution Engine (`rusqlite` & `postgres`)

## Context & Problem

Slices 1 through 6 eliminated Django's `sql.Query` AST construction, Python SQL compilation, and Python-level row hydration loops, yet read queries still crossed Python DB-API drivers (`sqlite3` and `psycopg`). Every `cursor.fetchall()` call allocated an intermediate Python tuple per row and marshaled every cell through DB-API before Rust's `hydrate_*` functions unpacked those tuples into Django `Model` instances, `values()` dicts, or `values_list()` outputs.

Slice 11 introduces an opt-in direct Rust wire execution engine (`src/wire_exec.rs` + `python/stochelo/wire.py`) that executes compiled read queries straight from Rust using bundled `rusqlite` (SQLite) and native `postgres` (PostgreSQL) and hydrates CPython objects directly from native wire buffers with zero intermediate Python row tuples and zero Python DB-API cursor round-trips.

## Architecture & Design

- **Direct Rust SQLite Wire Engine (`src/wire_exec.rs`)**:
  - Maintains a mutex-guarded connection pool keyed by SQLite database file path, opening connections with `SQLITE_OPEN_NO_MUTEX`, a 5-second `busy_timeout`, and `PRAGMA query_only = ON`.
  - Caches rewritten `?` SQL strings (bounded at 512 entries) and uses `rusqlite::Connection::prepare_cached` to reuse compiled SQLite bytecode statements across calls.
  - Streams rows directly from `rusqlite::Rows` via `ValueRef` into CPython `Model` instances, nested `select_related` model graphs, `values()` dicts, `values_list()` tuples or flat lists, `count()` integers, `exists()` booleans, and `aggregate()` dicts without allocating intermediate row tuples or row vectors.
- **Direct Rust PostgreSQL Wire Engine (`src/wire_exec.rs`)**:
  - Maintains a persistent `postgres::Client` pool keyed by canonical libpq DSN with a bounded prepared-statement cache (`HashMap<String, (postgres::Statement, usize)>`) keyed on the original Django SQL string, avoiding both SQL rewriting and server-side re-parsing on cache hits.
  - Rewrites Django `%s` placeholders to `$1, $2, ...` on cache miss using a lexical scanner that preserves single-quoted SQL literals (`'...'` with `''` escapes, including `ESCAPE '\'`) and double-quoted identifiers (`"..."` with `""` escapes) verbatim while unescaping `%%` to `%`.
  - Inspects `stmt.params()` OIDs returned by PostgreSQL `Describe` to bind exact typed `ToSql` parameters (`INT2`, `INT4`, `INT8`, `FLOAT4`, `FLOAT8`, `BOOL`, `TEXT`/`VARCHAR`/`BPCHAR`/`UNKNOWN`, and typed SQL `NULL`).
  - Decodes PostgreSQL binary wire columns (`BOOL`, `INT2`/`INT4`/`INT8`, `FLOAT4`/`FLOAT8`, `TEXT`/`VARCHAR`/`BPCHAR`/`NAME`, plus a zero-dependency binary `NUMERIC` decoder for coerced aggregates such as `AVG` and `SUM` over `BIGINT`) directly into pre-sized CPython lists and objects.
  - Automatically detects closed connections and invalidated prepared-statement plans (such as `DROP TABLE` / `CREATE TABLE` DDL changes) and reconnects once before falling back to DB-API.
- **CPython Allocation & Reference Safety (`src/wire_exec.rs`)**:
  - Uses RAII `OwnedPyPtr` wrappers around CPython C-API calls (`PyObject_CallOneArg`, `PyObject_GenericSetAttr`, `PyObject_GenericGetDict`, `PyDict_SetItem`, `PyList_New`, `PyList_SET_ITEM`, `PyTuple_New`, `PyTuple_SET_ITEM`) so error paths cannot leak references.
  - Uses `PyObject_GenericSetAttr` for `ModelState` and for models whose selected attributes have no data descriptors (`__set__`), writing straight into CPython 3.14 inline managed dicts, while using `PyObject_GenericGetDict` + `PyDict_SetItem` whenever a model carries `ForeignKeyDeferredAttribute` descriptors.
  - Passes column coercion bitmasks as zero-copy `bytes` slices (`&[u8]`) cached per `(model, vendor)`.
- **Public API & Mandatory Safety Guards (`python/stochelo/wire.py`, `python/stochelo/__init__.py`)**:
  - Opt-in controls: `stochelo.enable_direct_driver()`, `stochelo.disable_direct_driver()`, `stochelo.is_direct_driver_enabled()`, `with stochelo.direct_driver():`, `stochelo.close_direct_connections()`, `stochelo.get_wire_telemetry()`, and `stochelo.reset_wire_telemetry()`.
  - Default is disabled (`False`), adding only a single boolean check when off.
  - Enforces all formally proved guards before routing to direct wire:
    1. `is_direct_driver_enabled()` is `True`,
    2. vendor is `sqlite` or `postgresql`,
    3. `not conn.in_atomic_block` and autocommit is enabled (protecting transaction snapshot visibility),
    4. `not conn.force_debug_cursor`, `not conn.queries_logged`, and no `conn.execute_wrappers` (preserving `CaptureQueriesContext` and `assertNumQueries`),
    5. SQLite `NAME` is a file path (excluding `:memory:`, `mode=memory`, and `file:` URIs),
    6. all selected columns and expressions are standard primitive types (`int`, `float`, `str`, `bool`) with no custom field converters,
    7. any unsupported parameter type, OID, or execution error falls back cleanly to the Slice 1 through 6 DB-API native path (preserving exact Django exception classes).

## Formal Proofs in Lean 4 (`formal/Stochelo/WireExec.lean`, `WireExecProofs.lean`)

10 new machine-checked theorems (**82 total** in this branch, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `directWireHydrate_eq_dbapiHydrate`: Proves direct wire-buffer-to-object hydration produces identical outputs to DB-API tuple hydration across all rows and supported scalar types (`Int`, IEEE-754 `Float` bits, `Str`, `Bool`, `Null`).
- `directWireHydrateFlat_eq_dbapiHydrateFlat`: Proves direct wire `values_list(flat=True)` hydration matches DB-API flat hydration.
- `coerceWireCell_preserves_null`: Proves SQLite boolean cell coercion always preserves SQL `NULL`.
- `snapshotVisibility_sound_outside_atomic`: Proves a separate Rust connection observes identical committed state to Django's connection whenever `in_atomic_block = false`, `autocommit = true`, and the transaction state is well-formed.
- `snapshotVisibility_write_outside_atomic_sound`: Proves writes committed outside `transaction.atomic()` are immediately visible to a separate Rust wire connection.
- `snapshotVisibility_unsound_inside_atomic`: Constructive counterexample proving a separate Rust connection misses uncommitted writes inside an active Django `transaction.atomic()` block, justifying the mandatory `in_atomic_block` guard.
- `snapshotVisibility_after_commit_sound`: Proves snapshot visibility agrees again once an active Django transaction commits.
- `placeholderRewrite_preserves_params`: Proves rewriting structured Django `%s` placeholders to SQLite `?` or PostgreSQL `$1, $2, ...` preserves exact parameter count and establishes an exact `1..N` positional bijection.
- `placeholderRewrite_ignores_stringLit`: Proves single-quoted SQL string literals (including those containing `%s`) are preserved verbatim and emit zero bind parameters.
- `routeSlice11DirectWire_sound`: Bidirectional soundness proof for direct wire routing across all 10 boolean guard preconditions.

Extended `stochelo_oracle` (`formal/Stochelo/OracleMain.lean`) with `"op": "wire_exec"` to cross-check Rust SQL rewriting, Python guard routing, hydration parity, and transaction visibility against the Lean 4 specification.

## Validation & Benchmark Summary

- **Lean 4**: 10 new theorems (82 total), 0 `sorry`s, standard axioms only; `lake build` succeeded cleanly with `"op": "wire_exec"`.
- **Rust**: 17/17 core unit tests passed (including SQL placeholder rewriting, PostgreSQL binary `NUMERIC` decoding, PostgreSQL OID parameter binding, and live file-backed SQLite pooling) with 0 compiler warnings in both debug and `--release` builds.
- **Python & Live PostgreSQL 18.7**:
  - 11/11 Slice 11 direct wire tests passed across file-backed SQLite, live PostgreSQL 18.7, `transaction.atomic()` commit/rollback isolation, `autocommit=False`, `CaptureQueriesContext`, `:memory:` SQLite, non-primitive/custom-converter models, PostgreSQL schema-recreate auto-recovery, and Lean 4 oracle differential checks.
  - 128/128 combined pytest tests (Slices 1 through 6 + Lean 4 oracle + Slice 11) and 26/26 live PostgreSQL equivalence tests passed.
  - 758/758 official Django 6.0.11 ORM tests passed across `basic`, `lookup`, `queries`, and `transactions` with 0 regressions (`0.815s` strangler vs `0.834s` stock).

### 3-Way Benchmark Results (Interleaved 9-Round Median Latency)

#### File-Backed SQLite (`benchmarks/slice11_results_sqlite.json`)

| Workload | Stock Django (us) | Stochelo DB-API (us) | Stochelo Direct Wire (us) | Wire vs Stock | Wire vs DB-API |
| --- | ---: | ---: | ---: | ---: | ---: |
| `select_models_100_rows` | 410.61 | 132.68 | 74.66 | 5.50x | 1.78x |
| `select_models_500_rows` | 1347.57 | 452.09 | 255.05 | 5.28x | 1.77x |
| `select_related_100_rows_300_models` | 951.74 | 334.65 | 219.75 | 4.33x | 1.52x |
| `values_list_flat_100_rows` | 137.18 | 57.05 | 33.43 | 4.10x | 1.71x |
| `get_by_pk` | 99.19 | 43.29 | 23.06 | 4.30x | 1.88x |
| `count_filtered` | 141.01 | 41.39 | 32.55 | 4.33x | 1.27x |
| `exists_filtered` | 92.44 | 23.05 | 16.61 | 5.57x | 1.39x |
| `aggregate_multi` | 280.27 | 81.17 | 69.19 | 4.05x | 1.17x |

#### Live PostgreSQL 18.7 (`benchmarks/slice11_results_postgres.json`)

| Workload | Stock Django (us) | Stochelo DB-API (us) | Stochelo Direct Wire (us) | Wire vs Stock | Wire vs DB-API |
| --- | ---: | ---: | ---: | ---: | ---: |
| `select_models_100_rows` | 425.25 | 237.27 | 168.75 | 2.52x | 1.41x |
| `select_models_500_rows` | 1819.65 | 859.91 | 744.45 | 2.44x | 1.16x |
| `select_related_100_rows_300_models` | 1720.67 | 861.40 | 648.70 | 2.65x | 1.33x |
| `values_list_flat_100_rows` | 178.68 | 104.48 | 94.43 | 1.89x | 1.11x |
| `get_by_pk` | 183.21 | 102.58 | 74.11 | 2.47x | 1.38x |
| `count_filtered` | 219.52 | 114.19 | 101.42 | 2.16x | 1.13x |
| `exists_filtered` | 153.81 | 77.01 | 62.49 | 2.46x | 1.23x |
| `aggregate_multi` | 333.65 | 147.48 | 122.84 | 2.72x | 1.20x |
