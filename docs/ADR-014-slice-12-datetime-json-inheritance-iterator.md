# ADR-014: Slice 12 Date/Time Lookups, JSONField Paths, Regex, Concrete MTI, `iterator()`, `ExpressionWrapper(Q)`, and SQLite Decimal `HAVING`

## Scope

Slice 12 expands native ORM read coverage across seven high-impact Django query families on both SQLite and PostgreSQL, isolating the core Rust compiler logic in `src/coverage_ext.rs` and Python bridge logic in `python/stochelo/coverage_ext.py` with minimal hooks into the existing planner and patch layers:

- **Date/Time Lookups & Extracts**:
  - Supports `__year`, `__month`, `__day`, `__hour`, `__minute`, `__second`, and `__date` transforms with `exact`, `gt`, `gte`, `lt`, `lte`, `in`, `range`, `isnull`, and scalar expression RHS across `DateField` (any `USE_TZ`) and `DateTimeField` (when `not settings.USE_TZ`).
  - Applies Django 6.0.11's index-friendly `YearLookup` bounds optimization (`BETWEEN` / `>` / `>=` / `<` / `<=`) for direct integer `__year` comparisons (`1 <= year <= 9999`), avoiding per-row SQLite UDF invocations while remaining compatible with direct wire execution.
  - Supports `ExtractYear`, `ExtractMonth`, `ExtractDay`, `ExtractHour`, `ExtractMinute`, `ExtractSecond`, base `Extract`, and `TruncDate` (`DateTimeField` -> `Date`) using Django's SQLite UDFs (`django_date_extract`, `django_datetime_extract`, `django_datetime_cast_date`) and PostgreSQL's `EXTRACT(... FROM ...)` (with `DATE_TRUNC('second', ...)` truncation for datetime seconds) and `(...)::date`.
  - Direct SQLite wire execution (`python/stochelo/wire.py`) detects SQLite-only Django UDF markers (`django_date_extract(`, `django_datetime_extract(`, `django_datetime_cast_date(`, ` REGEXP `) and routes those queries cleanly through the native DB-API path while keeping PostgreSQL wire paths eligible.
- **Regex Lookups (`regex` / `iregex`)**:
  - Compiles `regex` and `iregex` on standard text fields to exact Django 6.0.11 SQL: `col REGEXP %s` and `col REGEXP '(?i)' || %s` on SQLite, and `col::text ~ %s` and `col::text ~* %s` on PostgreSQL, with full 3-valued `NULL` guarding under `exclude()` and `~Q`.
- **JSONField Key/Path Lookups**:
  - Supports single-key (`payload__key=val`), arbitrarily nested object paths (`payload__nested__key=val`), array indexing (`payload__arr__0=val`), key existence (`payload__has_key="k"`, `payload__nested__has_key="b"`), path `isnull` (`payload__key__isnull=True/False`), numeric/string comparisons (`gt`/`gte`/`lt`/`lte`), and `in` lists across SQLite (`JSON_TYPE` / `JSON_EXTRACT`) and PostgreSQL (`->` / `#> ARRAY[...]::text[]` / `?` with `Jsonb` parameters).
  - Preserves Django's exact distinction between SQL `NULL`, a missing key, and a present JSON `null` (`{"k": null}`): `payload__k=None` matches only present JSON `null` and omits the outer `IS NOT NULL` guard under `exclude()`, while `payload__k__isnull=True` matches SQL `NULL` or missing keys and `payload__k__isnull=False` matches present keys including JSON `null`.
- **Concrete Multi-Table Inheritance (MTI)**:
  - Extends `python/stochelo/schema.py` to support linear concrete inheritance chains (`Child -> Parent -> ...`, single concrete parent per level with non-nullable `OneToOneField` `parent_link` and local PK) while cleanly falling back on multiple/diamond inheritance or proxy-of-MTI models.
  - Attaches ordered non-nullable auto-parent `INNER JOIN` edges (`__mti_0`, `__mti_1`, ...) to initial `NativeQueryPlan` instances and tracks `parent_join_key` on `FieldSpec`, `ForwardFkSpec`, `ReverseRelSpec`, and `M2MRelSpec` so `filter()`, `exclude()`, `order_by()`, `values()`, `values_list()`, `count()`, `exists()`, and full child + inherited-field model hydration execute natively.
  - Keeps all MTI mutations (`create`, `bulk_create`, `bulk_update`, `get_or_create`, `update_or_create`, `Model.save`, `Model.refresh_from_db`, `update`, `delete`, cascade `delete`) routed to stock Django so multi-table write ordering and signals stay strictly unchanged.
- **Streaming `QuerySet.iterator(chunk_size=None)`**:
  - Patches `QuerySet.iterator` (in both `patch.py` and `StocheloQuerySet`) with synchronous Django 6.0.11 validation (`chunk_size <= 0` raises `ValueError("Chunk size must be strictly positive.")`; `prefetch_related()` without explicit `chunk_size` raises `ValueError`).
  - Streams batches through `conn.chunked_cursor()` (PostgreSQL server-side cursors in both autocommit and `transaction.atomic()`, respecting `DISABLE_SERVER_SIDE_CURSORS`) and `django.db.models.sql.compiler.cursor_iter`, hydrating each batch natively in Rust (`hydrate_models`, `hydrate_models_with_relations`, `hydrate_values`, `hydrate_values_list`, `hydrate_named_values_list`) and running batched `prefetch_related` per chunk when requested.
- **`ExpressionWrapper(Q(...), output_field=BooleanField())` & SQLite `Decimal` `HAVING`**:
  - Compiles `ExpressionWrapper(Q(...), output_field=BooleanField())` via `CoverageExtExpr::BoolFilter`, preserving SQL 3VL on nullable predicates and 2VL under `~Q(...)`.
  - Compiles grouped `DecimalField` aggregate `HAVING` predicates (`Sum`, `Avg`, `Min`, `Max`) via `CoverageExtFilter::DecimalAggCmp`, emitting `CAST(<agg> AS NUMERIC) <op> CAST(%s AS NUMERIC)` on SQLite (preventing TEXT vs NUMERIC storage-class mismatches) and native `<agg> <op> %s` on PostgreSQL.

## Formal Verification in Lean 4 (`formal/Stochelo/CoverageExt.lean`, `CoverageExtProofs.lean`)

12 new machine-checked theorems (156 total across the repository, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

1. `extract_null_propagation`: Proves `extractYear`, `extractMonth`, `extractDay`, `extractHour`, `extractMinute`, `extractSecond`, and `truncDate` propagate SQL `NULL` (`none`).
2. `extract_range_bounds`: Proves valid `DateTimeVal` extractions satisfy `1 <= month <= 12`, `1 <= day <= 31`, `hour <= 23`, `minute <= 59`, and `second <= 59`.
3. `truncDate_preserves_ymd`: Proves `truncDate` preserves `year`, `month`, `day`, and calendar validity.
4. `evalJsonPath_append_assoc`: Proves JSON path traversal is associative under concatenation (`evalJsonPath (p1 ++ p2) v = (evalJsonPath p1 v).bind (evalJsonPath p2)`).
5. `evalJsonPath_missing_key_none`: Proves a missing object key yields `none` (SQL `NULL`), `has_key = false`, and `isnull = true` regardless of path suffix.
6. `evalJsonPath_null_vs_missing_distinct`: Proves a present JSON `null` (`{"k": null}`) yields `isnull = false`, `exact(None) = true`, and `has_key = true`, strictly distinct from a missing key.
7. `mti_inner_join_bijection_sound`: Proves that under parent PK uniqueness and referential integrity, the auto-parent `INNER JOIN` preserves exact child row count, maps child rows 1-to-1 in order, and binds every child to its matching parent row.
8. `iterChunkList_flatten_eq`: Proves `(iterChunkList k xs).flatten = xs` for every `k > 0`.
9. `iterChunkList_chunk_bounds`: Proves every emitted chunk for `k > 0` satisfies `0 < c.length <= k`.
10. `exprWrapper_q_2vl_sound`: Proves `ExpressionWrapper(Q(...))` boolean coercion agrees with `evalFilterDjango` and guarantees pure 2VL (never SQL `UNKNOWN`) under strict and negated `~Q` compilation.
11. `decimal_scaled_cmp_preserves_order`: Proves scaled numeric comparison (`a * 10^s < b * 10^s <-> a < b` and equality) preserves exact decimal order.
12. `routeSlice12_sound`: Bidirectional soundness proof for the Slice 12 strangler router.

Extended `lake exe stochelo_oracle` with `"op": "coverage_ext"` (`datetime`, `json_path`, `mti_join`, `chunk_stream`, `expr_wrapper_q`, `route`).

## Validation & Benchmark Summary

- **Lean 4**: 12 new machine-checked theorems (156 total, 0 `sorry`s, standard axioms only); `(cd formal && lake build)` succeeds cleanly.
- **Rust unit tests**: `cargo test --no-default-features` -> **40/40 passed**, 0 compiler warnings (6 new tests in `src/coverage_ext.rs`).
- **Slice 12 SQLite + Lean 4 oracle fuzzing**: `tests/test_slice12_coverage_ext.py` -> **6/6 passed** (including 55 Hypothesis 3-way differential fuzz cases confirming `Lean 4 Oracle == Rust Native == Django 6.0.11`, 0 fallbacks on all native paths).
- **Slice 12 live PostgreSQL 18.7**: `tests/test_slice12_postgres.py` -> **2/2 passed** using `stochelo_s12_*` tables dropped cleanly in `finally:`, 0 fallbacks on all native paths.
- **Official Django 6.0.11 suites (47 suites, including `model_inheritance` and `model_inheritance_regress`)**: **3,346/3,346 passed, 0 failures** (`6.540s` strangler vs `7.085s` stock). Native coverage increased from `9,247 / 14,513` (**63.72%**) to `9,536 / 14,521` (**65.67%**, `+289` native executions, `+1.95%`).

### End-to-End Benchmarks (`benchmarks/slice12_coverage_ext_before_after.py`)

| Workload | SQLite Stock | SQLite Native | SQLite Speedup | PG 18.7 Stock | PG 18.7 Native | PG Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Date/time year filter + extracts + `TruncDate` (100 rows) | `1,029.54 us` | `758.69 us` | **1.36x** | `1,327.20 us` | `1,005.06 us` | **1.32x** |
| `iregex` filter (100 rows) | `608.14 us` | `424.76 us` | **1.43x** | `1,123.19 us` | `1,020.79 us` | **1.10x** |
| `JSONField` nested path + array index + `has_key` (100 rows) | `684.31 us` | `459.71 us` | **1.49x** | `1,079.18 us` | `810.50 us` | **1.33x** |
| Concrete MTI child filter + hydration (100 rows) | `271.89 us` | `88.04 us` | **3.09x** | `588.47 us` | `214.28 us` | **2.75x** |
| `iterator(chunk_size=50)` over 400 rows | `1,738.50 us` | `1,215.64 us` | **1.43x** | `3,243.26 us` | `2,934.06 us` | **1.11x** |
| `ExpressionWrapper(Q(...), BooleanField)` (100 rows) | `589.62 us` | `337.91 us` | **1.74x** | `945.76 us` | `664.77 us` | **1.42x** |
| Grouped `Decimal` `Sum` + `HAVING` | `183.43 us` | `96.41 us` | **1.90x** | `379.76 us` | `151.66 us` | **2.50x** |
