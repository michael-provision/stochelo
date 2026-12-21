# ADR-003: Slice 2 Single-Table Writes (`create`, `bulk_create`, `update`, `delete`)

## Scope

Slice 2 extends `manouche` from read-only single-table queries (Slice 1) to single-table mutations while preserving full Django 6.0.11 semantics for transactions, signals, cascades, and validation errors:

- **`QuerySet.create(**kwargs)`**: Pre-compiled single-row `INSERT ... RETURNING` SQL cached per model schema, fast primitive scalar preparation, FK `fields_cache` population (avoiding follow-up queries on `instance.fk`), callable/static defaults, explicit PK vs auto PK support, and native CPython C-API single-model hydration (`hydrate_single_model`).
- **`QuerySet.bulk_create(objs, batch_size=None)`**: Single-pass CPython C-API extraction and per-column type-tag validation before touching the DB (preventing partial inserts on fallback), splitting `objs_with_pk` vs `objs_without_pk`, automatic multi-batch `transaction.atomic(savepoint=False)` atomicity, `RETURNING` PK writeback via `finalize_bulk_insert_objs`, and **PostgreSQL columnar `UNNEST(%s::type[], ...)`** bulk inserts (`extract_bulk_insert_columnar`).
- **`QuerySet.update(**kwargs)`**: Reuses Slice 1's proven `NativeQueryPlan` WHERE compiler (including 3-valued SQL `NULL` negation guards), `SET` params strictly preceding `WHERE` params, empty-kwargs and `EmptyResultSet` zero-query short-circuits, slice guards, and `transaction.mark_for_rollback_on_error`.
- **`QuerySet.delete()`**: Fast-delete path matching Django's `Collector.can_fast_delete` contract (no reverse non-`DO_NOTHING` FK relations, no M2M, no `GenericRelation`/`bulk_related_objects`, no `pre_delete`/`post_delete` signal listeners), returning exact `(count, {model_label: count})` or `(0, {})`, wrapped in `transaction.atomic(savepoint=False)`.

## Formal Proofs in Lean 4 (`formal/Manouche/Writes.lean`, `WriteProofs.lean`)

14 new machine-checked theorems (25 total across Slices 1 and 2, zero `sorry`s, standard axioms only):

- `compileUpdate_sound`: Compiled SQL `UPDATE` matches abstract Django `applyUpdateDjango` on both updated rows and affected row count across arbitrary nested `Q`/`~Q`/`exclude` predicates over nullable tables.
- `compileDelete_sound` & `delete_conservation`: Compiled SQL `DELETE` matches abstract Django `applyDeleteDjango`, and `surviving.length + deleted = rows.length`.
- `update_preserves_length`: `UPDATE` never changes table cardinality.
- `chunkList_flatten`: Batch chunking for `bulk_create` preserves exact row order and element sequence (`(chunkList batchSize hPos xs).flatten = xs`).
- `renderInsertTokens_placeholder_bijection`, `renderInsertTokens_param_count_exact`, `renderPgUnnestInsertTokens_param_count_exact`, `renderUpdateTokens_placeholder_bijection`, `renderDeleteTokens_placeholder_bijection`: Exact placeholder-to-parameter count invariants across all write statements (`rows * cols` for row-wise `VALUES`, `cols` for PostgreSQL `UNNEST`).
- `routeCreate_sound`, `routeBulkCreate_sound`, `routeUpdate_sound`, `routeDelete_sound`: Bidirectional soundness proofs for all four write strangler routers.

## Engineering Findings from Validation & Benchmarking

1. **Multi-batch `bulk_create` atomicity**: Running Django's `bulk_create.tests.BulkCreateTransactionTests.test_multiple_batches` caught that multi-batch inserts must be wrapped in `transaction.atomic(using=db, savepoint=False)` (not only mixed PK/no-PK inserts), ensuring batch 2 failures roll back batch 1 in autocommit mode.
2. **PostgreSQL `UNNEST` vs row-wise `VALUES`**: Initial live PostgreSQL 18.7 benchmarking showed row-wise `VALUES (%s, %s), ...` (2,000 bound scalars for 500 rows) ran at `0.80x` vs Django 6.0's `SELECT * FROM UNNEST(%s::type[], ...)` (4 typed array parameters). Adding a Rust C-API columnar extractor (`extract_bulk_insert_columnar`) and `compile_pg_unnest_insert` flipped 500-row PostgreSQL `bulk_create` to `1.35x` faster than stock Django (`3,881 us` vs `5,225 us`).

## Validation Summary

- **1,064/1,064** official Django 6.0.11 tests passed across 16 read + write suites (`bulk_create`, `update`, `delete`, `delete_regress`, `signals`, `basic`, `ordering`, `null_queries`, `or_lookups`, `lookup`, `queries`, `empty`, `get_earliest_or_latest`, `get_object_or_404`, `pagination`, `transactions`), increasing native Rust coverage from `38.55%` to **`68.42%`** (`4,625 / 6,760` queries).
- **160** Hypothesis 3-way differential fuzz tests (`SELECT`, `UPDATE`, `DELETE`) confirmed 100% agreement between `manouche_oracle` (Lean 4), `manouche` (Rust/PyO3), and stock Django 6.0.11.
- **22/22** live PostgreSQL 18.7 equivalence tests passed.
