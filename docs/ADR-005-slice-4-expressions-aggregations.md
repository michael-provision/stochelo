# ADR-005: Slice 4 Expressions & Aggregations (`F`, `Value`, Arithmetic, `Coalesce`, `aggregate`, `annotate`, `GROUP BY`/`HAVING`)

## Scope

Slice 4 extends `stochelo` from single-table reads, writes, and single-hop FK joins (Slices 1, 2, and 3) to native SQL expressions and aggregations across SQLite and PostgreSQL while preserving Django 6.0.11's exact type coercion, `EmptyResultSet` behavior, alias validation, and 3-valued `NULL` boundaries:

- **Scalar Expressions (`NativeExpr`)**: Supports `F("field")`, `F("fk__field")`, references to previously defined scalar annotations, `Value(lit)`, binary arithmetic (`+`, `-`, `*`, `/`) over numeric operands, and `Coalesce(*exprs)` over type-consistent operands.
- **Expression Filters, Excludes & Updates**: Supports `F(...)`, `Value(...)`, arithmetic, and `Coalesce(...)` on the RHS of `exact`/`gt`/`gte`/`lt`/`lte` filters and excludes (with dual-side `IS NOT NULL` guards for nullable columns under `NOT`, skipping redundant guards when expressions like `Coalesce(..., Value(0))` are statically non-null), filtering/ordering on scalar annotation aliases, and expression assignments in `QuerySet.update(...)` (`update(score=F("score") + 1, bonus=Coalesce("bonus", Value(0)))`).
- **Aggregations (`QuerySet.aggregate`)**: Supports `Count("*")`, `Count(expr)`, `Count(expr, distinct=True)`, `Sum`, `Min`, `Max`, `Avg`, filtered aggregates (`FILTER (WHERE ...)`), `default=` via `COALESCE`, positional `default_alias`, single-hop FK joins inside aggregates, zero-query `EmptyResultSet` short-circuiting (`none().aggregate(...)` and empty `aggregate()`), and dialect-exact Python output coercion (converting PostgreSQL `Decimal` returns from `AVG(int)` to `float` and `SUM(int)` to `int` to match Django).
- **Annotations, `GROUP BY` & `HAVING` (`QuerySet.annotate`)**:
  - Scalar annotations on `Model` QuerySets (including chained annotations and combined `select_related(...) + annotate(...)` hydrated in a single CPython C-API pass), as well as `annotate(...).values(...)` and `annotate(...).values_list(...)`.
  - Grouped aggregate annotations on `values(...)` / `values_list(...)` QuerySets (`values("tag").annotate(n=Count("id"), total=Sum("score"))`), automatically clearing `Meta.ordering` unless `.order_by(...)` is explicit, routing aggregate filters/excludes into `HAVING`, and supporting grouped `.count()` and `.exists()`.
- **Sound Fallbacks**: Routes Model-level aggregate annotations (e.g., reverse-FK `Count("books")`), temporal/Decimal arithmetic, `ExpressionWrapper`, `Case`/`When`, `Subquery`, `Window`, explicit custom `output_field`, non-identifier/forbidden SQL aliases, `Value(None)` top-level annotations (`OutputFieldIsNoneError`), and nullable compound expressions under `exclude()` (where stock Django omits compound `IS NOT NULL` guards) directly to stock Django.

## Formal Proofs in Lean 4 (`formal/Stochelo/Expressions.lean`, `ExprProofs.lean`)

14 new machine-checked theorems (49 total across Slices 1 through 4, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `scalarExpr_nonNull_sound`: Proves that whenever `scalarExprCanBeNull js e = false` (non-null column, non-null literal, non-division arithmetic on non-null operands, or `Coalesce` containing any non-null operand), `evalScalarExpr e env` can never evaluate to `Val.null`.
- `naive_expr_exclude_unsound_on_null`: Constructive counterexample proving that omitting the RHS `IS NOT NULL` guard on `exclude(a=F("b"))` drops rows where `a` is non-null and `b` is `NULL`.
- `compileExprFilter_negated_exact` & `compileExprFilter_sound`: Universal equivalence between `compileExprFilter` (guarding both nullable LHS and RHS under negation and omitting guards on proven non-null expressions) and abstract 2-valued Django filter evaluation across arbitrary nested `AND`/`OR`/`NOT` ASTs.
- `countStar_empty`, `countCol_empty`, `sum_empty_with_default`, `min_empty_with_default`, `max_empty_with_default`: Exact empty-set aggregation identities proving zero-query `EmptyResultSet` short-circuit values (`0` for `Count`, `default` or `NULL` for `Sum`/`Min`/`Max`).
- `countCol_le_countStar` & `countDistinct_le_countCol`: Cardinality monotonicity bounds (`COUNT(DISTINCT e) <= COUNT(e) <= COUNT(*)`).
- `renderExprSql_placeholder_bijection` & `renderAgg_placeholder_bijection`: Parameter placeholder count matches bound parameter list length for all rendered expression predicates and aggregates.
- `routeExprQuery_sound`: Bidirectional soundness proof for the Slice 4 strangler router.

## Validation Summary

- **49** Lean 4 theorems compiled with zero `sorry`s; extended `stochelo_oracle` with `"op": "expr_agg"`.
- **11/11** Rust core unit tests passed with zero compiler warnings.
- **1,650/1,650** official Django 6.0.11 ORM tests passed across **23 suites** (`select_related`, `select_related_onetoone`, `select_related_regress`, `bulk_create`, `update`, `delete`, `delete_regress`, `signals`, `basic`, `ordering`, `null_queries`, `or_lookups`, `lookup`, `queries`, `empty`, `get_earliest_or_latest`, `get_object_or_404`, `pagination`, `transactions`, `aggregation`, `aggregation_regress`, `annotations`, `expressions`), with **`5,257` native executions (`62.49%` coverage)** in `2.168s` vs `2.210s` stock.
- **280** Hypothesis 3-way differential fuzz tests (`SELECT`, `UPDATE`, `DELETE`, `JOIN SELECT`, `EXPR + AGG`) verified `stochelo_oracle` (Lean 4), `stochelo` (Rust/PyO3), and Django 6.0.11 (including uncovering an upstream non-commutativity bug in Django 6.0.11 for `~Q(fk__nullable=None) | ~Q(fk__nonnull=val)` where Stochelo and Lean 4 remain commutative).
- **99/99** SQLite pytest tests and **24/24** live PostgreSQL 18.7 tests passed.
- **Benchmarks**: `1.86x` to `9.03x` faster on SQLite and `1.56x` to `8.90x` faster on live PostgreSQL 18.7 across multi-metric `aggregate()`, `GROUP BY` + `HAVING`, annotated model hydration, nullable `exclude(F)`, `update(F + 1)`, and `EmptyResultSet` aggregation.
