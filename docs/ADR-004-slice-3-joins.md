# ADR-004: Slice 3 Single-Hop ForeignKey Joins (`select_related`, `fk__field`, FK Ordering)

## Scope

Slice 3 extends `stochelo` from single-table queries and writes (Slices 1 and 2) to single-hop forward `ForeignKey` and `OneToOneField` joins while preserving Django 6.0.11's exact `INNER JOIN` vs `LEFT OUTER JOIN` promotion, `NULL` negation semantics, and zero-extra-query `fields_cache` population:

- **`select_related(*fields)`**: Supports explicit single-hop forward FKs/O2Os (`select_related("author", "publisher")`), chained `.select_related("a").select_related("b")`, clearing via `.select_related(None)`, and zero-arg `.select_related()` when non-null forward FKs terminate at a single hop. Hydrates base and joined `Model` instances in a single Rust CPython C-API pass (`hydrate_models_with_relations`), caching `None` for unmatched `LEFT OUTER JOIN` rows and setting reverse `fields_cache` for `OneToOneField`.
- **Single-hop joined filtering & negation**: Supports `fk__field=val` and `fk__field__lookup=val` across all 15 Slice 1 lookups inside `filter()`, `exclude()`, and arbitrarily nested `Q`/`~Q`/`&`/`|` trees, respecting Django's field-vs-lookup collision precedence (checking related model fields before local FK lookups).
- **Single-hop joined ordering & projections**: Supports `order_by("fk__field")`, `order_by("-fk__field")`, `order_by("fk")` / `order_by("-fk")` (expanding the related model's `Meta.ordering` when local and non-cyclic), plus `values("...", "fk__field")` and `values_list("fk__field", flat=True)`.
- **Self-joins & multi-FK disambiguation**: Every joined relation gets a unique deterministic alias (`"j1"`, `"j2"`, ...) so self-referential FKs (`Node.parent`) and multiple FKs to the same table (`Album.lead`, `Album.guest`) compile without SQL ambiguity.

## Formal Proofs in Lean 4 (`formal/Stochelo/Joins.lean`, `JoinProofs.lean`)

10 new machine-checked theorems (35 total across Slices 1, 2, and 3, zero `sorry`s, standard axioms only):

- `naive_inner_unsound_on_or` & `naive_inner_unsound_on_exclude`: Constructive counterexamples proving naive `INNER JOIN` on a nullable FK drops matching `fk_id = NULL` rows under `Q(fk__col=v) | Q(base=w)` and `exclude(fk__col=v)`.
- `naive_nonnull_col_exclude_unsound_on_left_join`: Counterexample proving omitting `AND col IS NOT NULL` on a `null=False` column of a `LEFT OUTER JOIN` table drops unmatched `fk_id = NULL` rows under `exclude()`.
- `compileJoinFilter_negated_exact` & `compileJoinFilter_sound`: Universal equivalence between `compileJoinFilter` (using `effectiveNullable = (kind == LeftOuter) || targetCol.nullable`) and abstract Django single-hop join evaluation across arbitrary nested `AND`/`OR`/`NOT` ASTs.
- `strict_filter_rejects_missing_join` & `strict_filter_inner_eq_left`: Proves that promoting a nullable FK join to `INNER JOIN` when `joinStrictInFilter` holds produces the exact same row set as `LEFT OUTER JOIN`.
- `nonNullFk_inner_eq_left`: Proves `INNER JOIN` equals `LEFT OUTER JOIN` for non-nullable FKs under referential integrity.
- `renderJoinExpr_placeholder_bijection` & `routeSingleHopJoin_sound`: Parameter count bijection for joined queries and bidirectional soundness proof for the Slice 3 strangler router.

## Validation Summary

- **1,115/1,115** official Django 6.0.11 tests passed across 19 ORM suites (`select_related`, `select_related_onetoone`, `select_related_regress`, `bulk_create`, `update`, `delete`, `delete_regress`, `signals`, `basic`, `ordering`, `null_queries`, `or_lookups`, `lookup`, `queries`, `empty`, `get_earliest_or_latest`, `get_object_or_404`, `pagination`, `transactions`), with **`4,832` native executions (`69.00%` coverage)** in `1.744s` vs `1.798s` stock.
- **220** Hypothesis 3-way differential fuzz tests (`SELECT`, `UPDATE`, `DELETE`, `JOIN SELECT`) confirmed 100% agreement between `stochelo_oracle` (Lean 4), `stochelo` (Rust/PyO3), and stock Django 6.0.11.
- **27/27** Slice 3 SQLite tests and **23/23** live PostgreSQL 18.7 tests passed.
