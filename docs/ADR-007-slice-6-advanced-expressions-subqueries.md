# ADR-007: Slice 6 Advanced Expressions & Subqueries

## Scope

Slice 6 extends `stochelo` from multi-hop joins and batched `prefetch_related` (Slices 1 through 5) to conditional expressions, string and null database functions, typed expression wrappers, correlated scalar subqueries, `EXISTS` / `~EXISTS`, and `IN (SELECT ...)` subqueries:

- **`Case` / `When` Conditional Expressions**: Supports `Case(When(...), ..., default=...)` across `annotate()`, `filter()`, `exclude()`, `order_by()`, and `update()`, with nested `Q` / `~Q` / `Exists` / `~Exists` branch conditions (preserving SQL 3-valued `NULL` guards inside `CASE WHEN`), empty-branch elimination (`Case(default=...)` emits `default` directly), non-nullability propagation (non-null branches + non-null default allow native `exclude()`), explicit primitive `output_field` coercion, and sound fallback for mixed types without `output_field` so Django raises `FieldError`.
- **String & NULL Functions (`Lower`, `Upper`, `Length`, `NullIf`, `Concat`)**:
  - `Lower(expr)`, `Upper(expr)`, `Length(expr)` emit `LOWER(...)`, `UPPER(...)`, `LENGTH(...)` on both SQLite and PostgreSQL.
  - `NullIf(a, b)` emits `NULLIF(a, b)` with `nullable = True` and matching operand kind validation for PostgreSQL type safety.
  - `Concat(*args)` recursively flattens Django's `ConcatPair` binary trees into `(COALESCE(a1, %s) || COALESCE(a2, %s) ...)` with empty-string parameters, proving non-null `str` output (`nullable = False`) and matching Django's `OutputFieldIsNoneError` when all operands are untyped `Value(None)`.
- **`ExpressionWrapper` & Primitive `output_field` Coercion**: Supports `ExpressionWrapper(expr, output_field=...)` and explicit `output_field` on `Case`, `Coalesce`, `NullIf`, and `Subquery` for standard Django primitive fields (`IntegerField` subclasses, `FloatField`, `CharField`, `TextField`, `BooleanField`), coercing hydrated values identically to Django on SQLite and PostgreSQL.
- **Lazy `Subquery` & `Exists` Interception (`OuterRef` Correlation)**:
  - Patches `Subquery.__init__`, `Exists.__init__`, `Subquery.copy`, `Subquery.__getstate__`, and a lazy `Subquery.query` property (tracked via `WeakSet` and materialized cleanly on `uninstall()`), eliminating `sql.Query` instantiation when constructing `Subquery(native_qs)` and `Exists(native_qs)`.
  - Preserves inner querysets containing single-level `OuterRef("field")` or `OuterRef("fk__field")` without eagerly creating `sql.Query`, resolving outer references against the enclosing query schema and joins when attached (and falling back to Django if evaluated directly at top level so Django raises `ValueError`).
  - Aliases subquery base tables as `"u0"` and subquery joins as `"u0_j1"`, `"u0_j2"`, ... so self-correlated subqueries on the same table never collide with outer table or join aliases.
  - Detects nested subqueries via `NativeQueryPlan.has_subquery()` and routes depth > 1 subqueries cleanly to Django (preventing alias collision and preserving Django's subquery recursion-depth guard).
- **`Exists` / `~Exists` & `IN (SELECT ...)` Subqueries**:
  - Supports `Exists(qs)` and `~Exists(qs)` (`NegatedExpression`) in `filter()`, `exclude()`, `Q`, `When`, and `annotate()` (returning Python `bool` on both SQLite and PostgreSQL).
  - Supports `col__in=Subquery(qs)` and `col__in=QuerySet` (automatically projecting `pk` for Model querysets, enforcing FK related-model checks, and promoting positive `IN` join paths to `INNER JOIN`).
  - Statically short-circuits `Exists(Model.objects.none())`, `Exists(Model.objects.filter(id__in=[]))`, and `col__in=Model.objects.none()` with **0 SQL queries** (`FilterNode::AlwaysFalse` / `AlwaysTrue` under negation).
  - Enforces SQL 3-valued `NOT IN` soundness: `exclude(col__in=subquery)` runs natively when the inner subquery's selected column is proven non-nullable (adding an `IS NOT NULL` guard for nullable LHS columns) and routes to Django fallback when the subquery's selected column is nullable.

## Formal Proofs in Lean 4 (`formal/Stochelo/AdvancedExprs.lean`, `AdvancedExprProofs.lean`)

12 new machine-checked theorems (**72 total** across Slices 1 through 6, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only; `exists_always_definite` and `empty_subquery_identities` use zero axioms):

- `case_empty_branches_eq_default`: Proves `Case` with an empty branch list evaluates identically to `default`.
- `case_first_match_wins`: Proves short-circuit first-match semantics for `Case`/`When`.
- `concat_nonNull_sound`: Proves `Concat` with `COALESCE(..., '')` never evaluates to SQL `NULL`.
- `nullIf_equal_is_null` & `nullIf_distinct_is_left`: Proves `NULLIF(a, b)` returns `NULL` when `a = b` and returns `a` when `a != b`.
- `string_funcs_null_propagation`: Proves `Lower`, `Upper`, and `Length` propagate `NULL` and preserve non-nullness on string inputs.
- `case_nonNull_sound`: Proves `Case` is guaranteed non-null whenever every branch result and `default` are non-null.
- `exists_always_definite`: Proves `EXISTS(...)` is strictly 2-valued (never `UNKNOWN`), justifying omission of redundant `IS NOT NULL` guards under `NOT EXISTS`.
- `empty_subquery_identities`: Proves an empty subquery makes `EXISTS` false, `IN (SELECT ...)` false, and scalar `(SELECT ...)` equal to `NULL`, justifying zero-query static short-circuiting.
- `naive_not_in_nullable_subquery_unsound`: Constructive counterexample proving naive SQL `x NOT IN (SELECT y ...)` disagrees with Django 2-valued exclusion when the subquery returns `NULL`.
- `not_in_nonnull_subquery_exact`: Proves guarded `NOT (x IN (SELECT y ...) AND x IS NOT NULL)` is exact when every subquery row is non-null.
- `routeSlice6Query_sound`: Bidirectional soundness proof for the Slice 6 strangler router.

## Validation Summary

- **72** Lean 4 theorems compiled cleanly (0 `sorry`s); extended `stochelo_oracle` with `"op": "adv_expr_subq"`.
- **13/13** Rust core unit tests passed with zero compiler warnings.
- **2,329/2,329** official Django 6.0.11 ORM tests passed across **30 suites** (adding `expressions_case` and `db_functions` to the 28 prior suites; `89/89` `expressions_case` tests passed with `66.50%` native coverage), with **`6,655` native executions** in `3.596s` vs `3.967s` stock (`64.04%` native coverage across the 28 prior suites, up from `63.23%`).
- **440** Hypothesis 3-way differential fuzz tests (`SELECT`, `UPDATE`, `DELETE`, `JOIN SELECT`, `EXPR + AGG`, `MULTI-HOP SELECT`, `PREFETCH + REV-FK COUNT`, `ADV EXPR + SUBQUERY`) confirmed `stochelo_oracle` (Lean 4) == `stochelo` (Rust/PyO3) == Django 6.0.11.
- **117/117** SQLite pytest tests (Slices 1 through 6 + Lean 4 oracle) and **26/26** live PostgreSQL 18.7 tests passed.
- **Benchmarks**: `2.46x` to `9.12x` faster on SQLite and `1.12x` to `13.33x` faster on live PostgreSQL 18.7 across `Case`/`When` annotations and updates, string/null functions (`Concat`, `Upper`, `Lower`, `Length`, `NullIf`), correlated `Subquery` + `OuterRef`, `Exists`, `IN (SELECT ...)`, and zero-query empty-subquery short-circuiting.
