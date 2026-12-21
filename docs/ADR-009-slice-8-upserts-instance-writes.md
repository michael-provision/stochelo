# ADR-009: Slice 8 Bulk Updates, Upserts, Get/Update-or-Create, and Instance Writes

## Scope

Slice 8 extends `stochelo` write coverage across bulk updates, conflict-aware bulk inserts, race-safe `get_or_create` / `update_or_create`, and instance-level `Model.save()` and `Model.refresh_from_db()`:

- **Native `bulk_update(objs, fields, batch_size=None)`**:
  - Compiles batched `UPDATE "t" SET "col" = CASE "pk" WHEN %s THEN %s ... END WHERE "pk" IN (...)` directly in Rust (`src/writes_ext.rs`), emitting PostgreSQL `CAST(CASE ... END AS <pg_type>)` when `vendor == "postgresql"` so all-NULL and typed batches match Django's type casting.
  - Extracts all PK and field values across batches directly from `obj.__dict__` via the PyO3 C-API (`extract_bulk_update_batches`) before executing any SQL, ensuring an expression (`F(...)`, `Lower(...)`) or non-primitive field (`DateField`, `JSONField`) anywhere in the input falls back atomically to Django without partial writes.
  - Preserves Django 6.0.11 validation (`ValueError` for non-positive `batch_size`, empty `fields`, unset PK, PK in `fields`, non-concrete fields, unsaved cached ForeignKey objects; `FieldDoesNotExist` for unknown fields), batch sizing via `connection.ops.bulk_batch_size`, zero-query short-circuiting for empty `objs`, and `transaction.atomic(savepoint=False)` rollback across batches.
- **Native `bulk_create` Conflict Handling (`ignore_conflicts`, `update_conflicts`)**:
  - Compiles `ON CONFLICT DO NOTHING` (`ignore_conflicts=True`) and `ON CONFLICT("u1", ...) DO UPDATE SET "c1" = EXCLUDED."c1", ...` (`update_conflicts=True`) in Rust for both SQLite (multi-row `VALUES`) and PostgreSQL (columnar `SELECT * FROM UNNEST(...)` when `len > 1` and `VALUES` for single rows).
  - Delegates option validation to Django's `_check_bulk_create_options` for exact parity across `ValueError`, `NotSupportedError`, and `FieldDoesNotExist`.
  - Matches Django's `RETURNING` and PK assignment semantics: omits `RETURNING` and leaves `objs_without_pk` PKs unset under `ignore_conflicts=True`, and emits `RETURNING "t"."pk"` to populate PKs and `_state` on `objs_without_pk` under `update_conflicts=True`.
- **Native `get_or_create` and `update_or_create`**:
  - Uses cached exact-lookup SQL (`SELECT ... FROM "t" WHERE ... LIMIT 21`, with `IS NULL` for `None` filters and `FOR UPDATE` on PostgreSQL inside `update_or_create`) and direct `INSERT ... RETURNING` / `UPDATE ... WHERE pk = %s` fast paths.
  - Wraps creation in `transaction.atomic(using=db_alias)` savepoints with `IntegrityError` race-condition retry so PostgreSQL transactions remain usable after constraint conflicts.
  - Evaluates callable `defaults` / `create_defaults` once inside the atomic block and falls back cleanly for property setters, `auto_now` fields, non-primitive values, or filtered/joined querysets.
- **Instance `Model.save()` and `Model.refresh_from_db()`**:
  - Patches `models.Model.save` and `models.Model.refresh_from_db` in `install()` / `uninstall()` with sound routing guards: concrete non-proxy single-PK models, standard `save`/`save_base`/`_save_table`/`_do_update`/`_do_insert`/`refresh_from_db` and standard `_base_manager`, no `pre_save`/`post_save` (or `pre_init`/`post_init` for refresh) signal listeners, no `select_on_save`, no `auto_now`/`db_default`/`generated` fields, and fast-scalar extraction from `instance.__dict__` (`extract_instance_field_params`).
  - Matches Django 6.0.11 `save()` routing (`force_insert`, `force_update`, `update_fields`, explicit-PK UPDATE-then-INSERT fallthrough, `Model.NotUpdated` on zero-row forced updates, empty `update_fields` zero-query no-op, and `_prepare_related_fields_for_save` sync/validation).
  - Matches Django 6.0.11 `refresh_from_db()` full and partial field reloading via in-place Rust C-API dictionary updates (`apply_refresh_row`), `DoesNotExist` handling, and `_prefetched_objects_cache` / `fields_cache` invalidation.
  - Suppresses nested fallback telemetry double-counting when fallback paths delegate to stock Django methods that internally invoke `Model.save()`.
  - Keeps heavy new code isolated in `src/writes_ext.rs` and `python/stochelo/upserts.py` with minimal hooks in `src/lib.rs`, `python/stochelo/patch.py`, and `python/stochelo/queryset.py`.

## Formal Proofs in Lean 4 (`formal/Stochelo/Upserts.lean`, `UpsertsProofs.lean`)

13 new machine-checked public theorems (100 public theorems total across `formal/Stochelo/*Proofs.lean`, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `bulkUpdate_case_eq_sequential`: Proves batched `CASE pk WHEN ... END WHERE pk IN (...)` update equals sequential per-row `UPDATE`s whenever batch PKs are distinct and non-PK columns are updated.
- `bulkUpdate_empty_identity`: Proves empty `bulk_update` leaves rows unchanged with 0 affected rows and 0 SQL tokens.
- `bulkUpdate_batched_eq_case`: Proves chunking `bulk_update` via `chunkList` preserves exact transition equivalence for any positive `batch_size`.
- `renderBulkUpdateTokens_placeholder_bijection`: Proves exact 1-to-1 bijection between `%s` placeholders and bound parameters in rendered `bulk_update` SQL.
- `insertIgnore_preserves_existing` and `insertIgnore_row_semantics`: Prove `ON CONFLICT DO NOTHING` preserves all existing rows as a prefix, skips conflicting rows, and appends non-conflicting rows.
- `upsert_row_conflict_semantics` and `upsert_row_fresh_inserts`: Prove `ON CONFLICT DO UPDATE` updates exactly `update_fields` on conflicting rows (preserving table length and all non-updated columns) and inserts fresh rows otherwise.
- `getOrCreate_postcondition` and `getOrCreate_idempotent`: Prove `get_or_create` returns an existing match without inserting or inserts once when absent, and repeating `get_or_create` always returns `created = false` with an unchanged table and identical row.
- `updateOrCreate_postcondition`: Proves `update_or_create` applies `defaults` on an existing row (preserving table length and non-matching rows) and inserts `create_defaults` / `defaults` on absence.
- `modelSave_routing_sound`: Proves `Model.save()` insert-vs-update routing invariants across all 128 boolean flag combinations matching Django 6.0.11.
- `routeSlice8Write_sound`: Proves bidirectional soundness of the Slice 8 write strangler router.

## Validation Summary

- **Lean 4**: 13 new public theorems (100 total across all proof modules), zero `sorry`s, standard axioms only; `stochelo_oracle` extended with `"op": "upserts"` covering `bulk_update`, `insert_ignore`, `upsert`, `get_or_create`, `update_or_create`, and `model_save`.
- **Rust**: 18/18 Rust core unit tests pass (`cargo test --no-default-features`, including 5 new tests in `src/writes_ext.rs`) with zero warnings; release PyO3 wheel builds cleanly.
- **Official Django 6.0.11 Suites**: 840/840 tests pass with 0 failures across `bulk_create`, `update`, `get_or_create`, `update_only_fields`, `basic`, `signals`, `transactions`, and `queries` (0.973s vs 1.049s stock; `bulk_create` at 80.39% native coverage and `transactions` at 93.17% native coverage), plus 1,299/1,299 tests passing across 14 additional ORM suites (`delete`, `defer`, `lookup`, `ordering`, `null_queries`, `or_lookups`, `select_related`, `prefetch_related`, `aggregation`, `expressions`, `expressions_case`, `db_functions`, `many_to_one`, `one_to_one`).
- **Pytest & Differential Fuzzing**: 9/9 tests pass in `tests/test_slice8_upserts_instance_writes.py` (including 4 Hypothesis Lean 4 oracle 3-way fuzz suites with 50 examples each = 200 fuzzed executions), 4/4 live PostgreSQL 18.7 tests pass in `tests/test_slice8_postgres.py`, and all 117 existing Slice 1 through 6 SQLite + Lean oracle tests pass with zero regressions.
- **Benchmarks (`benchmarks/slice8_results_sqlite.json`, `benchmarks/slice8_results_postgres.json`)**:
  - SQLite: `2.08x` to `53.06x` faster across all 10 workloads (`bulk_update` 53.06x, `refresh_from_db` 8.05x, `get_or_create` hit 5.18x, `update_or_create` 4.39x, `save(update_fields=...)` 3.80x, `save()` full update 3.77x, `get_or_create` miss 3.11x, `bulk_create(ignore_conflicts=True)` 2.55x, `bulk_create(update_conflicts=True)` 2.35x, `save()` insert 2.08x).
  - Live PostgreSQL 18.7: `1.09x` to `5.39x` faster across all 10 workloads (`bulk_update` 5.39x, `get_or_create` hit 1.92x, `refresh_from_db` 1.76x, `update_or_create` 1.64x, `save(update_fields=...)` 1.57x, `get_or_create` miss 1.52x, `save()` full update 1.50x, `save()` insert 1.45x, `bulk_create(ignore_conflicts=True)` 1.25x, `bulk_create(update_conflicts=True)` 1.09x).
