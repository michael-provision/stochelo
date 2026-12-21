# ADR-010: Slice 9 ManyToMany Joins and Mutators, Anti-Join NOT EXISTS, Proxy Models, and Query Combinators

## Scope

Slice 9 extends `stochelo` from advanced expressions and subqueries (Slices 1 through 6) to correlated anti-joins for negated multi-valued relations, auto-created ManyToManyField joins and mutators, single-table proxy models, and SQL set-algebra query combinators (`union`, `intersection`, `difference`):

- **Anti-Join `NOT EXISTS` for Negated Reverse-FK and M2M `exclude()`**:
  - Compiles negated multi-valued relation predicates (`Parent.objects.exclude(children__score=5)`, `Parent.objects.exclude(children__score__gte=10, children__active=True)`, `Book.objects.exclude(topics__slug="rust")`, `~Q(...)`, double negation, and `OR` branches) into correlated `FilterNode::Not(FilterNode::Exists(subq))` subqueries, resolving Slice 5's `naive_left_join_exclude_unsound_on_multivalued` counterexample.
  - Matches Django 6.0.11 `split_exclude` semantics across both non-null-matching lookups (correlated directly against the child or through table `u0`) and NULL-matching lookups (`children__isnull=True`, `children__score__isnull=True`, `children__score=None`, correlated via `u0 LEFT OUTER JOIN u0_j1` so childless parents are excluded identically to Django).
  - Detects same-call positive-plus-negated multi-valued join reuse (`filter(Q(children__score=5) & ~Q(children__active=False))`) and nested anti-joins (`outer_ctx is not None`) and routes them cleanly to Django fallback; keeps `Case`/`When` and aggregate `filter=` predicates on non-split semantics (`allow_antijoin=False`) to match Django `split_subq=False`.
- **ManyToManyField Filtering, Aggregation, Projections, and Mutators**:
  - Resolves auto-created forward and reverse `ManyToManyField` relations (including symmetrical self-referential M2M) into 2-hop join edges (`base -> through -> target`) in `resolve_join_path`, supporting `filter()`, `distinct()`, `annotate(Count(...))` (including filtered and distinct counts), `values()`, `values_list()`, and anti-join `exclude()`.
  - Trims the redundant second join to the target table when projecting or counting M2M primary keys (`Count("topics")`, `values("id", "topics")`), referencing `through.to_col` directly via a single `LEFT OUTER JOIN`, and prunes unreferenced aggregate annotations from inner `SELECT` and unsliced `ORDER BY` during grouped `.count()`.
  - Supports native M2M mutators (`add()`, `remove()`, `set()`, `clear()`) by adding `ON CONFLICT DO NOTHING` (`ignore_conflicts=True`) to `compile_insert` / `compile_pg_unnest_insert` (omitting `RETURNING` to match Django) and 1-tuple FK lookup unwrapping (`RelatedExact`) for `DELETE FROM through_table`.
- **Single-Table Proxy Models**:
  - Enables native schema construction in `schema.py` for `Meta.proxy = True` models whose concrete base model is single-table (`concrete_model._meta.parents == {}`), covering proxies, proxies-of-proxies, multiple proxy inheritance, custom proxy `Meta.ordering`, and proxy `select_related` / `prefetch_related` / CRUD writes.
  - Hydrates instances of the exact proxy model class (`type(obj) is ProxyModel`), respects proxy-scoped signals, and routes multi-table concrete inheritance and proxies of multi-table models cleanly to Django fallback.
- **Query Combinators (`union`, `intersection`, `difference`)**:
  - Adds a dedicated Rust combinator compiler (`src/combinators.rs`, `NativeCombinatorPlan`) and Python orchestration module (`python/stochelo/combinators.py`) supporting `union(all=False)`, `union(all=True)`, `intersection()`, `difference()`, nested combinators, `order_by()`, `reverse()`, slicing, `count()`, `exists()`, `get()`, `first()`, `last()`, `none()`, `values()`, and `values_list()`.
  - Enforces dialect-specific SQL rules: SQLite forbids parentheses around leaf sub-SELECTs, wraps nested compound branches in `SELECT * FROM (...)`, and raises Django `DatabaseError` if any sub-branch has `ORDER BY` or `LIMIT/OFFSET`; PostgreSQL parenthesizes compound sub-branches and supports sub-branch `ORDER BY` and `LIMIT/OFFSET`, plus safe subquery wrapping when a single nonempty sliced/ordered branch remains after empty-branch elision.
  - Preserves zero-query static short-circuits for all-empty `UNION`, empty-branch `INTERSECT`, and empty-LHS `EXCEPT`; emits `SELECT 1 AS "a"` with a single outer `LIMIT 1` for unsliced `UNION` `exists()`; raises `NotSupportedError` for prohibited post-combinator methods.

## Formal Proofs in Lean 4 (`formal/Stochelo/RelationsCombinators.lean`, `RelationsCombinatorsProofs.lean`)

11 new machine-checked theorems (98 total non-private theorems across Slices 1 through 6 and Slice 9, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `antiJoin_not_exists_eq_django_exclude`: Proves correlated `NOT EXISTS (SELECT 1 FROM child WHERE child.fk = parent.pk AND P(child))` equals exact Django 2-valued exclusion on 1-to-N reverse ForeignKeys for all rows and predicates.
- `antiJoin_resolves_multivalued_counterexample`: Constructively verifies that anti-join `NOT EXISTS` drops a parent having both matching (`rating = 5`) and non-matching (`rating = 3`) children while preserving a childless parent.
- `antiJoin_preserves_childless_parent`: Proves any childless parent is preserved by anti-join `NOT EXISTS`.
- `m2m_through_join_sound`: Proves 2-hop join expansion across an auto-created through table matches canonical M2M membership semantics.
- `union_all_length`: Proves `UNION ALL` preserves exact bag cardinality (`|xs| + |ys|`).
- `union_dedup_sound`: Proves `UNION` (distinct) preserves exact set-union membership and produces a duplicate-free result.
- `intersect_membership`: Proves `INTERSECT` preserves exact set-intersection membership and produces a duplicate-free result.
- `difference_membership`: Proves `EXCEPT` preserves exact set-difference membership and produces a duplicate-free result.
- `combinator_empty_identities`: Proves empty-branch short-circuit identities for `UNION ALL`, `INTERSECT`, and `EXCEPT`.
- `proxy_model_query_equiv`: Proves querying a proxy model over its concrete base table produces identical underlying rows while tagging every hydrated row with the proxy class.
- `routeSlice9Query_sound`: Bidirectional soundness proof for the Slice 9 strangler router.

## Validation Summary

- **11** new Lean 4 theorems (98 total non-private theorems across all proof modules, zero `sorry`s); extended `stochelo_oracle` with `"op": "rel_comb"` (`anti_join`, `m2m_join`, `combinator`, `proxy`).
- **18/18** Rust core unit tests passed with zero compiler warnings (5 new tests in `src/combinators.rs` plus `ignore_conflicts` insert coverage).
- **762/762** official Django 6.0.11 ORM tests passed across the 8 required target suites (`many_to_many`, `proxy_models`, `queries`, `many_to_one`, `many_to_one_null`, `reverse_lookup`, `or_lookups`, `prefetch_related`) with **0 failures**, lifting native coverage on these suites from `53.69%` (1,732/3,226) to `62.29%` (2,004/3,217, including 37 zero-query short-circuits) in `0.726s` vs `0.793s` stock (`many_to_many` reached `56.12%` native with 0 `unsupported_write_option` and 0 `has_joins_or_relations` fallbacks; `queries.test_qs_combinators` reached `70.17%` native; `proxy_models` passed `30/30` with `52.83%` native).
- **1,477/1,477** additional official Django 6.0.11 regression tests passed across 15 extended suites (`basic`, `lookup`, `ordering`, `null_queries`, `aggregation`, `aggregation_regress`, `annotations`, `expressions`, `expressions_case`, `db_functions`, `select_related`, `select_related_onetoone`, `bulk_create`, `delete`, `update`: 1,396/1,396 in `1.267s` vs `1.564s` stock, `60.59%` native) and 5 additional M2M and proxy suites (`m2m_regress`, `m2m_recursive`, `m2m_through`, `m2m_intermediary`, `proxy_model_inheritance`: 81/81, `47.09%` native) with **0 failures** (2,239/2,239 combined).
- **180** new Hypothesis 3-way differential fuzz examples (`anti_join` x50, `m2m_join` x40, `combinator` x50, `proxy` x40) confirmed `stochelo_oracle` (Lean 4) == `stochelo` (Rust/PyO3) == Django 6.0.11.
- **126/126** SQLite pytest tests (Slices 1 through 6 + Slice 9 + Lean 4 oracle) and **29/29** live PostgreSQL 18.7 tests passed.
- **Slice 5 Fallback Test Note**: `tests/test_slice5_multihop_prefetch.py::test_reverse_fk_filters_model_aggregates_and_multivalued_fallbacks` previously asserted `fallback_executions == 3` because `Writer.objects.exclude(novels__published=False)` fell back in Slice 5; updated to assert `native_executions == 1` and `fallback_executions == 2` now that anti-join `NOT EXISTS` executes natively.

## Benchmarks (Median Latency, 7 Rounds)

| Workload | SQLite Stock (us) | SQLite Native (us) | SQLite Speedup | Postgres 18.7 Stock (us) | Postgres 18.7 Native (us) | Postgres Speedup |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `antijoin_exclude_rev_fk_100_rows` | 565.39 | 156.77 | 3.61x | 959.59 | 257.40 | 3.73x |
| `m2m_filter_distinct_100_rows` | 188.05 | 70.39 | 2.67x | 319.60 | 192.92 | 1.66x |
| `m2m_annotate_count_100_rows` | 382.18 | 182.45 | 2.09x | 412.59 | 213.25 | 1.93x |
| `m2m_values_two_hop_100_rows` | 118.27 | 63.18 | 1.87x | 238.36 | 176.15 | 1.35x |
| `proxy_model_filter_hydrate_100_rows` | 285.96 | 106.24 | 2.69x | 325.55 | 150.06 | 2.17x |
| `combinator_union_order_slice_80_rows` | 319.81 | 113.91 | 2.81x | 452.73 | 216.04 | 2.10x |
| `combinator_intersection_count` | 206.74 | 63.14 | 3.27x | 319.92 | 151.03 | 2.12x |
| `combinator_difference_values_80_rows` | 217.90 | 90.11 | 2.42x | 310.21 | 176.90 | 1.75x |
| `combinator_empty_short_circuit` | 105.01 | 14.64 | 7.17x | 105.63 | 14.34 | 7.37x |
