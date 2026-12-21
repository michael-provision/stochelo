# ADR-011: Slice 10 Window Functions, Extended DB Functions, and Native Cascade Delete

## Scope

Slice 10 extends `stochelo` with SQL window expressions, extended comparison/math/text database functions, and native multi-table foreign-key cascade deletion across both SQLite and PostgreSQL:

- **Window Functions (`src/windows.rs`, `python/stochelo/windows.py`)**:
  - Supports `Window(expression=..., partition_by=..., order_by=..., frame=..., output_field=...)` with `RowNumber()`, `Rank()`, `DenseRank()`, `Lag(expr, offset=..., default=...)`, `Lead(expr, offset=..., default=...)`, `FirstValue(expr)`, `LastValue(expr)`, and windowed aggregates (`Sum`, `Count`, `Avg`, `Min`, `Max`, with optional `FILTER (WHERE ...)`).
  - Supports `RowRange(start=..., end=..., exclusion=...)` and `ValueRange(start=..., end=..., exclusion=...)` frames (including `UNBOUNDED PRECEDING`, `n PRECEDING`, `CURRENT ROW`, `n FOLLOWING`, `UNBOUNDED FOLLOWING`, and `WindowFrameExclusion` values `CURRENT ROW`, `GROUP`, `TIES`, `NO OTHERS`), plus `NULLS FIRST` / `NULLS LAST` ordering inside `OVER (...)`.
  - Preserves exact Django backend-feature and legality guards: falls back cleanly when `connection.features.supports_over_clause` or `supports_frame_exclusion` is disabled, when PostgreSQL rejects bounded `ValueRange` offsets (`only_supports_unbounded_with_preceding_and_following`), when invalid frame bounds are supplied, or when window annotations appear in `filter()`, `exclude()` (Django QUALIFY rewrite), `update()`, `create()`, `OuterRef`, or nested windows.
- **Extended DB Functions (`Cast`, `Greatest`, `Least`, `Abs`, `Trim`, `LTrim`, `RTrim`, `Left`, `Right`, `Substr`, `Replace`)**:
  - `Cast(expr, output_field=...)` compiles to dialect-exact SQL for standard primitive fields (`IntegerField` family, `FloatField`, `CharField` with optional `max_length`, `TextField`, `BooleanField`): `CAST(expr AS <sqlite_type>)` on SQLite and `(expr)::<pg_type>` on PostgreSQL, matching SQLite's `convert_booleanfield_value` (`bool(val) if val in (1, 0) else val`) and PostgreSQL's precision truncation (`varchar(N)`).
  - `Greatest(*exprs)` and `Least(*exprs)` emit `MAX(...)`/`MIN(...)` on SQLite (propagating `NULL`) and `GREATEST(...)`/`LEAST(...)` on PostgreSQL (skipping `NULL`), matching Django 6.0.11's dialect semantics and marking conservative nullability (`any(arg.nullable)`).
  - `Abs`, `Trim`, `LTrim`, `RTrim`, `Left`, `Right`, `Substr` (2-arg and 3-arg), and `Replace` compile to dialect-exact SQL (`LEFT`/`RIGHT`/`SUBSTRING` on PostgreSQL; `SUBSTR(expr, 1, len)`, `SUBSTR(expr, (len * -1), len)`, `SUBSTR(...)` on SQLite) across `annotate()`, `filter()`, `exclude()`, `order_by()`, and `update()`.
- **Native Cascade `delete()` (`python/stochelo/cascade.py`)**:
  - Replaces the multi-table fallback in `_patched_delete` whenever the reachable reverse-FK/O2O/M2M graph consists of concrete non-proxy models with standard `_base_manager`, no `pre_delete`/`post_delete` signal receivers on any reachable model, no `GenericRelation` (`bulk_related_objects`), no non-nullable FK cycles, and supported `on_delete` actions (`CASCADE`, `SET_NULL`, `SET_DEFAULT` with static scalar defaults, `PROTECT`, `RESTRICT`, `DO_NOTHING`).
  - Caches static FK graph structure per root model (keyed on each visited model's `_meta.related_objects` identity) while re-checking `pre_delete`/`post_delete` signal listeners dynamically on every call.
  - Performs discovery and `PROTECT`/`RESTRICT` validation before entering `transaction.atomic(savepoint=False)` so raising `ProtectedError` or `RestrictedError` matches Django's exact message, `.protected_objects`/`.restricted_objects` sets, and non-poisoning transaction semantics.
  - Fast-deletes leaf `CASCADE` children (including auto-created `ManyToManyField` through tables) in `bulk_batch_size` batches without hydrating child PKs, runs `SET_NULL`/`SET_DEFAULT`/cycle-breaking `UPDATE`s, deletes collected models in reverse topological order in `GET_ITERATOR_CHUNK_SIZE` (100) batches, and returns exact `(total_deleted, {model._meta.label: count})`.

## Formal Proofs in Lean 4 (`formal/Stochelo/WindowsCascade.lean`, `WindowsCascadeProofs.lean`)

10 new machine-checked theorems (zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `rowNumber_starts_at_one_and_unique`: Proves `ROW_NUMBER()` over a partition produces `1..k` with no duplicates.
- `rank_monotone_and_ties_equal`: Proves `RANK()` assigns equal rank to tied order keys, is monotone non-decreasing, and strictly increases across distinct keys.
- `denseRank_no_gaps`: Proves `DENSE_RANK()` starts at 1 for non-empty partitions and emits every integer `m` with `1 <= m <= r` for any emitted rank `r` (zero gaps).
- `greatest_least_null_laws`: Proves SQLite `NULL` propagation, PostgreSQL `NULL` skipping, and integer monotonicity (`Greatest(a, b) >= a`, `Least(a, b) <= a`).
- `cascade_delete_preserves_fk_integrity`: Proves deleting root rows plus all transitively reachable `CASCADE` descendants leaves zero dangling foreign keys across arbitrary finite graphs (chains, diamonds, cycles).
- `set_null_delete_preserves_children`: Proves `SET_NULL` preserves every child row (exact count and PKs), nulls references to deleted parents, and leaves zero dangling FKs.
- `protect_blocks_delete_when_referenced`: Proves `PROTECT` blocks deletion if and only if at least one referencing child exists.
- `routeSlice10_sound`: Bidirectional soundness proof for the Slice 10 strangler router.
- `restrict_blocks_iff_uncascaded_child_exists`: Proves `RESTRICT` blocks deletion if and only if a referencing child exists that is not also scheduled for deletion via `CASCADE`.
- `lag_lead_boundary_laws`: Proves `LAG` and `LEAD` preserve partition length and return `defaultVal` at boundary positions.

## Validation Summary

- **10** new Lean 4 theorems (82 total across the repository, 0 `sorry`s); extended `stochelo_oracle` with `"op": "win_cascade"`.
- **18/18** Rust core unit tests passed (including 5 new Slice 10 tests in `src/windows.rs`) with zero compiler warnings.
- **616/616** official Django 6.0.11 ORM tests passed across 6 suites (`expressions_window`, `db_functions`, `delete`, `delete_regress`, `signals`, `basic`) with 0 failures (`3,536` native executions, `67.90%` native ratio).
- **50** Hypothesis 3-way differential fuzz tests (`tests/test_slice10_windows_funcs_cascade.py`) confirmed `stochelo_oracle` (Lean 4) == `stochelo` (Rust/PyO3 + `cascade.py`) == stock Django 6.0.11 across window functions, extended DB functions, and cascade/`SET_NULL`/`PROTECT` deletes.
- **6/6** Slice 10 SQLite pytest tests and **3/3** live PostgreSQL 18.7 tests (`tests/test_slice10_postgres.py` using `stochelo_s10_*` tables dropped in `finally:`) passed with 0 fallback executions on all native paths.
- **Benchmarks**: `1.37x` to `6.43x` faster on SQLite and `1.48x` to `5.72x` faster on live PostgreSQL 18.7 across window rankings/running frames, extended DB functions, targeted updates, zero-query empty cascade short-circuits, and multi-level `CASCADE` + `M2M` + `SET_NULL` deletes.
