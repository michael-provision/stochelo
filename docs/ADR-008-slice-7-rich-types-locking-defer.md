# ADR-008: Slice 7 Rich Field Types, Deferred Loading, Row Locking, and QuerySet Primitives

## Scope

Slice 7 extends `stochelo` from advanced expressions and subqueries (Slices 1 through 6) to rich Django field types, deferred/immediate column projection, PostgreSQL row locking and `DISTINCT ON`, bulk PK lookup maps, unselected expression aliases, named tuple projections, and QuerySet helper methods:

- **Rich Field Types (`DecimalField`, `DateField`, `DateTimeField`, `TimeField`, `UUIDField`, `JSONField`)**:
  - Supports `DecimalField`, `DateField`, `DateTimeField`, `TimeField`, and `UUIDField` natively across `filter()`, `exclude()`, `order_by()`, `values()`, `values_list()`, `create()`, `bulk_create()`, and `update()` on both SQLite and PostgreSQL.
  - Supports `JSONField` `exact` (including `exact=None` matching JSON `null` rather than SQL `NULL`, matching Django's `JSONExact`), `isnull`, `exclude()`, `create()`, `bulk_create()`, and `update()`.
  - Uses deferred execution-time parameter preparation (`DeferredDbPrep` carried via Rust `SqlParam::OpaqueIndex`) so dialect-specific encoding (`field.get_db_prep_value` / `field.get_db_prep_save`, such as 32-character hex UUIDs on SQLite vs native `uuid.UUID` on PostgreSQL, ISO temporal formatting on SQLite vs native psycopg objects on PostgreSQL, and `Jsonb` adaptation on PostgreSQL) is resolved cleanly against the target connection at execute time.
  - Supports rich types inside `Case`/`When`, `Coalesce`, `NullIf`, `ExpressionWrapper`, `Min`, `Max`, `Sum(DecimalField)`, and `Avg(DecimalField)` with dialect-aware SQLite numeric casting (`ScalarExpr::CastNumeric` emitting `CAST(... AS NUMERIC)` on SQLite and no-op on PostgreSQL) so SQLite affinity preserves exact numeric comparisons and ordering.
  - Handles non-auto UUID primary keys with callable defaults (`create()`, `create(id=None)`, and `bulk_create()`) and enforces Django's integer field overflow bounds on `Positive*IntegerField`, `SmallIntegerField`, and `IntegerField`, plus `_filter_or_exclude_inplace` materialization for `complex_filter()`.
- **Deferred & Immediate Loading (`only(*fields)` and `defer(*fields)`)**:
  - Tracks Django's exact `(fields_set, is_defer)` set algebra across chained `only()` / `defer()` / `defer(None)` calls, including `select_related()` combinations and validation rules (`FieldError` when deferring or omitting a `select_related` foreign key, `TypeError` for `only(None)` or calling after `.values()`).
  - Always projects the primary key column plus non-deferred concrete columns, omitting deferred attributes from `instance.__dict__` in Rust C-API hydration so `get_deferred_fields()` and `DeferredAttribute.__get__` lazy refresh behave identically to Django 6.0.11.
- **Row Locking (`select_for_update(nowait=False, skip_locked=False, of=(), no_key=False)`)**:
  - Compiles `FOR UPDATE`, `FOR NO KEY UPDATE`, `OF "table", "j1"`, `NOWAIT`, and `SKIP LOCKED` natively on PostgreSQL (including `exists()` and `in_bulk()`), while matching Django's silent no-op on SQLite where `has_select_for_update` is false.
  - Enforces `ValueError` when `nowait=True` and `skip_locked=True` are both set, and raises `TransactionManagementError` on PostgreSQL when executed outside `transaction.atomic()` (`conn.get_autocommit()`).
- **Bulk Key Lookup (`in_bulk(id_list=None, field_name="pk")`)**:
  - Short-circuits `in_bulk([])` with 0 SQL queries and validates unique `field_name` constraints (including single-column `UniqueConstraint` and matching `distinct(field_name)`).
  - Hydrates single-batch standard model lookups directly into a Python `{key: instance}` dictionary via Rust C-API `hydrate_in_bulk`, eliminating intermediate list allocation.
- **QuerySet Primitives (`contains`, `earliest`, `latest`, `alias`, `values_list(named=True)`, PostgreSQL `DISTINCT ON`)**:
  - `contains(obj)`: validates model type and saved PK, checks `_result_cache` with 0 queries when evaluated, and runs native `filter(pk=obj.pk).exists()` otherwise.
  - `earliest(*fields)` and `latest(*fields)`: resolves positional fields or `Meta.get_latest_by`, preserves pre-existing `.reverse()` inversion semantics, and runs native `order_by(... )[:1].get()`.
  - `alias(*args, **kwargs)`: registers scalar and aggregate expressions with `selected=False` so they are usable in `filter()`, `exclude()`, `order_by()` (via Rust `OrderTarget::Agg` for unselected aggregate aliases), and promoted via `annotate(name=F("name"))`, without modifying projected output columns, while preserving Django's `FieldError` if selected in `values()` or aggregated in `aggregate()`.
  - `values_list(..., named=True)`: hydrates Django's cached `create_namedtuple_class` `Row` instances directly in Rust via `hydrate_named_values_list`, preserving boolean coercion and pickle support.
  - PostgreSQL `distinct(*field_names)`: compiles `SELECT DISTINCT ON (...)` natively on PostgreSQL for `select`, `count` (projecting a dummy `1 AS "__c"` inside the subquery to avoid duplicate column names across joins), `exists`, `values`, `values_list`, and `in_bulk(field_name=...)`, and raises `NotSupportedError` on SQLite.

## Formal Proofs in Lean 4 (`formal/Stochelo/RichTypes.lean`, `RichTypesProofs.lean`)

13 new public machine-checked theorems (**85 numbered / 100 total public `theorem` declarations** across Slices 1 through 7, 0 `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only; `rich_encode_roundtrip`, `rich_encode_injective`, and `select_for_update_row_set_invariant` use zero axioms):

- `rich_encode_roundtrip` and `rich_encode_injective`: Prove exact round-trip decoding and injectivity for DB encodings of `Decimal`, `Date`, `DateTime`, `Time`, `UUID`, and `NULL`.
- `rich_order_preserving`: Proves DB encoded comparison order equals domain order for all ordered rich value types.
- `defer_only_always_includes_pk`: Proves `projectColumns` always retains the primary key column under both `defer()` and `only()` whenever `pkCol` is in the model schema.
- `hydrate_preserves_loaded_and_marks_deferred`: Proves deferred hydration preserves exact values for all projected columns and marks every omitted column as `DEFERRED`.
- `defer_none_is_full_projection`: Proves `defer(None)` (empty deferral set) restores full concrete column projection.
- `in_bulk_empty_list_zero_rows`: Proves `in_bulk(id_list=[])` always evaluates to the empty map regardless of table rows, justifying the zero-query short-circuit.
- `in_bulk_unique_key_mapping`: Proves that when `keyCol` values are pairwise distinct (`Nodup`), `in_bulk(id_list=None)` maps every row's key uniquely to that exact row and preserves row cardinality.
- `select_for_update_row_set_invariant`: Proves uncontended row-lock acquisition preserves the exact filtered row list.
- `select_for_update_requires_transaction`: Proves that on backends supporting `FOR UPDATE`, lock validation succeeds if and only if execution is inside an atomic transaction block and `nowait` and `skip_locked` are not simultaneously enabled.
- `alias_output_columns_invariant`: Proves appending any list of `alias(...)` expressions (`selected = false`) leaves projected output column names unchanged.
- `distinct_on_unique_keys`: Proves PostgreSQL `DISTINCT ON (cols...)` produces pairwise unique key tuples (`Nodup`) for all returned rows.
- `routeSlice7Query_sound`: Bidirectional soundness proof for the Slice 7 strangler router.

## Validation Summary

- **13** new Lean 4 public theorems (**85 numbered / 100 total** public `theorem` declarations across Slices 1 through 7, 0 `sorry`s); extended `stochelo_oracle` with `"op": "rich_types"`.
- **15/15** Rust core unit tests passed with zero compiler warnings.
- **1,323/1,323** official Django 6.0.11 ORM tests passed across the 8 targeted Slice 7 suites (`defer`, `select_for_update`, `model_fields`, `basic`, `lookup`, `ordering`, `queries`, `get_earliest_or_latest`) in `1.084s` vs `1.178s` stock (`52.14%` native coverage), and **2,603/2,603** passed across 23 expanded Django 6.0.11 ORM suites (`59.58%` native coverage).
- **124/124** SQLite pytest tests (Slices 1 through 7 + 490 Hypothesis 3-way Lean 4 oracle differential fuzz examples, including 50 new `"op": "rich_types"` examples) and **30/30** live PostgreSQL 18.7 tests (including live two-connection `NOWAIT` / `SKIP LOCKED` row-lock contention and `DISTINCT ON` oracle cross-checks) passed.
- **Benchmarks**: `1.44x` to `3.37x` faster on SQLite across 8 workloads and `1.21x` to `2.44x` faster on live PostgreSQL 18.7 across 10 workloads (rich type filtering/ordering, `Sum`/`Avg`/`Min`/`Max` on `Decimal`/`Date`/`DateTime`, narrow `only()` projection, `in_bulk()`, empty `in_bulk([])` short-circuit, `values_list(named=True)`, `alias()` filter/order, `contains()` + `latest()`, PostgreSQL `select_for_update(nowait=True)`, and PostgreSQL `DISTINCT ON`).
