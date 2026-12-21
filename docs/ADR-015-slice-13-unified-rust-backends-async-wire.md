# ADR-015: Slice 13 Unified Rust-Backed Django Database Backends & Native Async `tokio-postgres` Execution

## Context & Problem

Slice 11 (`ADR-012`) eliminated intermediate Python DB-API row tuple allocations for read queries outside transactions by opening a separate Rust wire connection alongside Django's DB-API connection (`sqlite3` or `psycopg`). That dual-connection design introduced three structural limits proved in `WireExecProofs.lean`:

1. Inside `transaction.atomic()` or manual `autocommit=False` blocks, a separate Rust wire connection cannot observe uncommitted writes on Django's connection, forcing direct wire execution to fall back to DB-API for every query inside a transaction (including apps configured with `ATOMIC_REQUESTS = True`).
2. In-memory SQLite databases (`:memory:` and shared-memory URIs) cannot be opened from a second independent `rusqlite::Connection` handle, preventing direct wire acceleration in typical Django test suites.
3. Django's async QuerySet API (`aget`, `acount`, `aexists`, `afirst`, `alast`) wraps synchronous calls via `asgiref.sync.sync_to_async(thread_sensitive=True)`, serializing concurrent `asyncio.gather` fan-outs onto a single worker thread and a single blocking database connection.

Slice 13 closes all three gaps with two drop-in Rust-backed Django database backends (`stochelo.backends.sqlite3` and `stochelo.backends.postgresql`) that unify Django's DB-API cursor layer and Stochelo's direct wire path onto a single Rust session handle, plus a native multi-threaded `tokio-postgres` async connection pool for concurrent PostgreSQL async ORM execution.

## Architecture & Design

- **Unified Rust SQLite Session (`src/wire_v2.rs`, `python/stochelo/backends/sqlite3/base.py`)**:
  - `RustSqliteSession` wraps a `Mutex<SqliteSessionCore>` owning one bundled `rusqlite::Connection` (compiled with `bundled`, `limits`, `functions`, and `column_decltype` features) and a bounded rewritten-SQL cache (512 entries).
  - Supports full PEP-249 DB-API cursor operations (`dbapi_execute`, `dbapi_executemany`, `commit`, `rollback`, `in_transaction`, `isolation_level`, `getlimit`, `create_function`, `create_aggregate`) so Django's schema editor, migrations, introspection, `django.db.backends.sqlite3._functions.register`, rich field converters, and fallback queries run natively on the single `rusqlite::Connection`.
  - Maps `rusqlite::Error` codes onto `sqlite3.IntegrityError`, `sqlite3.OperationalError`, `sqlite3.ProgrammingError`, `sqlite3.InterfaceError`, and `sqlite3.DatabaseError` so Django's `DatabaseErrorWrapper` translates errors identically to stock SQLite.
  - Exposes zero-tuple-allocation direct wire methods (`exec_models`, `exec_models_with_relations`, `exec_values`, `exec_values_list`, `exec_count`, `exec_exists`, `exec_aggregate`, and `exec_write`) on the exact same `rusqlite::Connection`, enabling direct wire execution inside `transaction.atomic()`, nested savepoints, manual `autocommit=False`, and `:memory:` SQLite.
- **Unified Rust PostgreSQL Session (`src/wire_v2.rs`, `python/stochelo/backends/postgresql/base.py`)**:
  - `RustPgSession` wraps a `Mutex<PgSessionCore>` owning one persistent `postgres::Client`, a bounded prepared-statement cache (512 entries), transaction state tracking (`autocommit`, `in_tx`, optional isolation level), server version, and session timezone.
  - Supports multi-statement DDL via PostgreSQL Simple Query (`CREATE TABLE`, `ALTER TABLE ...; SET CONSTRAINTS ... IMMEDIATE`, `SAVEPOINT`, `ROLLBACK TO SAVEPOINT`, `RELEASE SAVEPOINT`) and parameterized queries with full binary wire encoding/decoding across primitive scalars, `NUMERIC` (`Decimal`), `UUID`, `DATE`, `TIME`, `TIMESTAMP`/`TIMESTAMPTZ`, `INTERVAL`, `BYTEA`, `JSON`/`JSONB`, and generic PostgreSQL binary arrays (`Kind::Array`) for `UNNEST` bulk inserts.
  - Maps PostgreSQL 5-character SQLSTATE codes (`23xxx`, `22xxx`, `42xxx`, `0Axxx`, `25xxx`, `40xxx`, `XXxxx`, etc.) onto `psycopg` exception classes so Django's `DatabaseErrorWrapper` produces identical Django exceptions (`IntegrityError`, `DataError`, `ProgrammingError`, `OperationalError`, `NotSupportedError`, `InternalError`, `DatabaseError`).
  - Exposes direct wire read and fast primitive write methods (`exec_models`, `exec_models_with_relations`, `exec_values`, `exec_values_list`, `exec_count`, `exec_exists`, `exec_aggregate`, `exec_write`) on the exact same `postgres::Client` session.
- **Unified Routing in `python/stochelo/wire.py` and `python/stochelo/patch.py`**:
  - Both backends subclass Django's official `DatabaseWrapper` (`sqlite3` and `postgresql`), set `_stochelo_is_unified_backend = True`, and expose `conn._stochelo_rust_session`.
  - When `is_direct_driver_enabled()` is active on a unified backend, `wire.py` routes directly to `conn._stochelo_rust_session` even inside `transaction.atomic()`, when `autocommit=False`, and on `:memory:` SQLite, while still verifying thread sharing (`_thread_ident`), broken-transaction state (`needs_rollback`), debug cursors (`force_debug_cursor` / `queries_logged`), `execute_wrappers`, primitive columns, and converter absence.
  - `_patched_create`, `_patched_update`, and `_patched_delete` also call `try_execute_wire_write` when on a unified backend, accelerating primitive in-transaction DML directly on the shared Rust session while preserving `wrap_database_errors` and `mark_for_rollback_on_error`.
- **Native Async `tokio-postgres` Pool (`src/wire_v2.rs`, `python/stochelo/async_wire.py`)**:
  - Hosts a shared 4-worker multi-threaded `tokio::runtime::Runtime` and per-DSN `AsyncPgDsnPool` with up to 16 concurrent pooled `tokio_postgres::Client` connections, each keeping a bounded 512-entry prepared-statement cache.
  - Exposes `async_wire_exec_models`, `async_wire_exec_models_with_relations`, `async_wire_exec_count`, `async_wire_exec_exists`, `async_wire_exec_values`, `async_wire_exec_values_list`, and `async_wire_close_pools`.
  - Releases the Python GIL via PyO3 `py.detach(...)` across the entire async PostgreSQL network round-trip, re-acquiring briefly only to hydrate `tokio_postgres::Row` (type-identical to `postgres::Row`) straight into CPython objects.
  - `python/stochelo/async_wire.py` bridges `asyncio` via a 16-worker `ThreadPoolExecutor` (`loop.run_in_executor`), hooks `QuerySet.aget`, `QuerySet.acount`, `QuerySet.aexists`, `QuerySet.afirst`, `QuerySet.alast`, and exports `stochelo.alist(qs)` plus `get_async_wire_telemetry()` / `reset_async_wire_telemetry()`.
  - Checks async routing guards using plain attribute inspection without triggering Django's `@async_unsafe` checks, and falls back to Django's stock async methods inside atomic blocks, under debug cursors / `settings.DEBUG`, on non-PostgreSQL backends, or when non-primitive converters are present.

## Formal Proofs in Lean 4 (`formal/Stochelo/WireV2.lean`, `WireV2Proofs.lean`)

12 new machine-checked theorems (**156 total** across the repository, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `sameSession_visibility_exact_in_atomic`: Proves direct wire reads inside an active transaction on a unified Rust backend observe exact uncommitted writes matching Django's session view while leaving committed state untouched.
- `savepoint_rollback_restores_state`: Proves rolling back a nested savepoint restores exact pre-savepoint state while preserving outer transaction writes.
- `outer_rollback_restores_committed`: Proves rolling back the outer transaction after any sequence of uncommitted writes, savepoints, savepoint rollbacks, and savepoint releases restores exact initial committed state and session well-formedness.
- `commit_persists_to_committed`: Proves committing an active transaction promotes buffered writes to committed state and leaves the session well-formed.
- `asyncWire_eq_syncWire`: Proves native async `tokio-postgres` wire hydration produces identical outputs to both sync direct wire hydration and DB-API tuple hydration.
- `concurrent_read_order_independent`: Proves concurrent read-only async queries on a committed snapshot commute and return identical results regardless of completion interleaving without mutating the snapshot.
- `concurrent_batch_lookup_order_independent`: Proves any task index lookup in an arbitrarily interleaved batch of read-only snapshot queries returns its exact deterministic result.
- `savepoint_release_preserves_writes`: Proves releasing a savepoint pops the savepoint frame while preserving inner writes in the active session state.
- `nested_savepoints_lifo_restore`: Proves nested savepoints obey LIFO rollback semantics across distinct savepoint identifiers.
- `routeSlice13WireV2_sound`: Bidirectional soundness proof for unified-backend direct wire routing, allowing `in_atomic_block`, `autocommit = false`, and `:memory:` SQLite whenever `isUnifiedRustBackend = true` while keeping debug cursor, query logging, execute wrapper, primitive column, converter, and parameter guards mandatory.
- `routeSlice13_extends_slice11`: Proves every Slice 11 direct-wire-eligible request (without execute wrappers) remains direct-wire-eligible under Slice 13.
- `routeAsyncPgWire_sound`: Bidirectional soundness proof for async PostgreSQL wire pool routing.

Extended `stochelo_oracle` (`formal/Stochelo/OracleMain.lean`) with `"op": "wire_v2"` to cross-check Python routing functions (`evaluate_wire_v2_route`, `evaluate_async_pg_route`), transaction/savepoint state traces, async hydration equivalence, and concurrent read commutativity against the Lean 4 specification.

## Validation & Benchmark Summary

- **Lean 4**: 12 new theorems (156 total), 0 `sorry`s, standard axioms only; `lake build` succeeded cleanly (85 jobs) with `"op": "wire_v2"`.
- **Rust**: 38/38 core unit tests passed (including 4 new `wire_v2` tests covering unified `:memory:` SQLite transaction/savepoint visibility, `NUMERIC` binary round-trip encoding/decoding, SQL statement classification, and async PostgreSQL pool lifecycle) with 0 warnings in both debug and `--release` builds.
- **Python, Live PostgreSQL 18.7, & Official Django Suite**:
  - 8/8 Slice 13 tests passed across `:memory:` SQLite (`stochelo.backends.sqlite3`), file-backed SQLite (`stochelo.backends.sqlite3`), live PostgreSQL 18.7 (`stochelo.backends.postgresql`), nested LIFO savepoint rollbacks, manual `autocommit=False`, custom SQLite DB functions, `CaptureQueriesContext`, rich types + custom converters, 20-way concurrent `asyncio.gather` parity (`aget`, `acount`, `aexists`, `afirst`, `alast`, `stochelo.alist`), async fallback guards, and Lean 4 `"op": "wire_v2"` differential oracle checks.
  - 64/64 regression tests passed across `test_slice11_direct_wire_driver.py` and `test_slice1_equivalence.py`.
  - 87/87 official Django 6.0.11 `transactions` tests passed both on stock SQLite with Stochelo strangler (`0.047s` vs `0.058s` stock) and directly on `ENGINE = "stochelo.backends.sqlite3"` with `direct_driver()` enabled (`0.044s`, 223 direct wire executions, 0 failures).

### Benchmark Results (Interleaved Median Latency)

#### SQLite In-Transaction & `:memory:` (`benchmarks/slice13_results_sqlite.json`)

| Workload | Stock Django (us) | Slice 11 on Stock Backend (us) | Slice 13 Unified Backend (us) | Unified vs Stock | Unified vs Slice 11 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `atomic_select_models_100` | 386.61 | 140.66 | 84.53 | 4.57x | 1.66x |
| `atomic_select_related_100_rows_300_models` | 882.24 | 336.00 | 227.98 | 3.87x | 1.47x |
| `atomic_read_write_cycle` | 806.41 | 518.30 | 446.08 | 1.81x | 1.16x |
| `atomic_request_batch_5_queries` | 1066.51 | 397.10 | 283.32 | 3.76x | 1.40x |
| `atomic_values_list_flat_100` | 122.82 | 63.64 | 44.01 | 2.79x | 1.45x |
| `atomic_aggregate_multi` | 252.97 | 91.38 | 77.66 | 3.26x | 1.18x |
| `memory_sqlite_select_models_100` | 376.04 | 114.47 | 62.37 | 6.03x | 1.84x |

#### Live PostgreSQL 18.7 In-Transaction (`benchmarks/slice13_results_postgres.json`)

| Workload | Stock Django (us) | Slice 11 on Stock Backend (us) | Slice 13 Unified Backend (us) | Unified vs Stock | Unified vs Slice 11 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `atomic_select_models_100` | 442.49 | 224.42 | 223.06 | 1.98x | 1.01x |
| `atomic_select_related_100_rows_300_models` | 1087.86 | 565.30 | 450.75 | 2.41x | 1.25x |
| `atomic_read_write_cycle` | 944.42 | 620.83 | 512.51 | 1.84x | 1.21x |
| `atomic_request_batch_5_queries` | 1640.89 | 860.77 | 670.04 | 2.45x | 1.28x |
| `atomic_values_list_flat_100` | 233.97 | 174.26 | 183.99 | 1.27x | 0.95x |
| `atomic_aggregate_multi` | 369.72 | 209.02 | 208.41 | 1.77x | 1.00x |

#### Live PostgreSQL 18.7 Concurrent Async (`asyncio.gather` x 20, `benchmarks/slice13_results_postgres.json`)

| Workload | Stock Django Async (us) | Stochelo `tokio-postgres` Async Wire (us) | Speedup vs Stock |
| --- | ---: | ---: | ---: |
| `async_gather_20_aget` | 3723.38 | 1439.13 | 2.59x |
| `async_gather_20_acount` | 4880.81 | 1418.37 | 3.44x |
| `async_gather_20_aexists` | 4296.08 | 1299.53 | 3.31x |
| `async_gather_20_alist_select_related_25` | 15697.17 | 3194.88 | 4.91x |
