# ADR-006: Slice 5 Multi-Hop Joins, Reverse FKs/O2Os & Native `prefetch_related`

## Scope

Slice 5 extends `stochelo` from single-hop forward joins and scalar/grouped expressions (Slices 1 through 4) to arbitrary-depth multi-hop join DAGs, reverse `OneToOneField` and `ForeignKey` relations, Model-level reverse-FK aggregations, and native batched `prefetch_related`:

- **Multi-Hop Forward Joins (`a__b__c`, arbitrary depth)**: Generalizes `JoinSpec` with `parent_join_key` so arbitrary-depth paths compile with bottom-up upward strictness (a strict filter on a descendant promotes the entire ancestor chain to `INNER JOIN`) and top-down `LEFT OUTER` propagation (an unmatched `LEFT OUTER` parent forces non-strict descendants to `LEFT OUTER` even when their own FK is `null=False`). `hydrate_models_with_relations` hydrates entire multi-hop `select_related` trees in a single Rust CPython C-API pass.
- **Reverse `OneToOneField`**: Supports `select_related("profile")` and `select_related("profile__avatar")`, setting `fields_cache[cache_name] = None` on missing rows (matching Django's zero-extra-query `DoesNotExist` behavior) and populating reciprocal `fields_cache` back-links, plus reverse-O2O `filter`/`exclude`/`order_by`/`values`.
- **Reverse `ForeignKey` (1-to-N) & Model-Level Reverse Aggregates**: Supports positive `filter(books__...)`, `filter(books__isnull=True)`, `.distinct()`, and Model-level `annotate(n=Count("books"), total=Sum("books__pages"), pub=Count("books", filter=Q(...)))` with `GROUP BY` over base columns, `HAVING`, and `ORDER BY`. Soundly routes negated multi-valued joins (`exclude(books__rating=5)`) and chained `.filter()` calls reusing the same multi-valued reverse FK to stock Django (where Django splits joins or emits `NOT EXISTS` subqueries).
- **Native Batched `prefetch_related` (`python/stochelo/prefetch.py` + Rust `hydrate_and_group_by_key`)**:
  - Hooks `QuerySet.prefetch_related` (avoiding Django's `self.query` materialization) and `_prefetch_related_objects`.
  - Supports reverse `ForeignKey`, forward `ForeignKey` / `OneToOneField` (reusing already-populated `select_related` caches with 0 extra queries), reverse `OneToOneField`, auto-created `ManyToManyField` (forward and reverse via single-query `INNER JOIN` on the through table), arbitrary multi-hop chains (`"novels__topics"`, `"bio_profile__avatar"`, `"house__country"`), and `Prefetch(lookup, queryset=..., to_attr=...)`.
  - Hydrates, groups by parent key, and populates child-to-parent back-link `fields_cache` in a single Rust C-API loop (`hydrate_and_group_by_key`), caching lightweight native `QuerySet` shells in `_prefetched_objects_cache` so `.all()`, `.count()`, `.exists()`, and subsequent `.filter(...)` calls work identically to stock Django without instantiating Python `sql.Query` objects.
  - Soundly falls back for custom default/base managers, sliced `Prefetch` querysets, custom `through` models, `GenericForeignKey`, conflicting `to_attr` / ambiguous duplicate lookups, and monkey-patched `sql.Query.add_q`.
- **Django 6.0.11 Compatibility Fixes Surfaced by Official Suites**: Added `QuerySet.__deepcopy__` (handling circular back-links without pickling Rust handles), `to_field` unsaved-FK PK checks in `create`/`update`, and reciprocal `OneToOneField` `fields_cache` population on `create()`.

## Formal Proofs in Lean 4 (`formal/Stochelo/MultiHop.lean`, `MultiHopProofs.lean`)

11 new machine-checked theorems (**60 total** across Slices 1 through 5, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `naive_inner_after_left_unsound`: Constructive counterexample proving an `INNER JOIN` on a non-null child FK after a nullable `LEFT OUTER JOIN` parent silently drops unmatched base rows.
- `resolved_left_propagates_to_child_two_hop` & `resolved_inner_implies_parent_inner_two_hop`: Proves `resolveEdgeKind` never produces an illegal `LEFT OUTER -> INNER` transition and that an `INNER` child always implies an `INNER` parent.
- `strict_child_promotes_both_two_hop`: Proves a strict filter on a child join promotes both parent and child to `INNER JOIN`.
- `compileMultiHopFilter_sound`: Lifts Slice 3's universal filter soundness proof to arbitrary-depth resolved multi-hop schemas.
- `naive_left_join_exclude_unsound_on_multivalued`: Constructive counterexample proving flat `LEFT OUTER JOIN ... WHERE NOT (...)` is unsound for `exclude()` on a 1-to-N reverse FK when a parent owns both matching and non-matching children.
- `prefetchReverseFkBatch_eq_nPlusOne`, `prefetchReverseFkBatch_empty`, `prefetchForwardFkBatch_eq_nPlusOne`: Proves batched `IN`-query prefetch + grouping (with FK deduplication on forward FKs and 0 queries on empty parent sets) equals N+1 per-parent queries for every parent row.
- `reverseFkGroupCount_empty_children`: Proves reverse-FK `LEFT OUTER JOIN` + `GROUP BY` + `COUNT(child.id)` yields `0` for unmatched parents.
- `routeSlice5Query_sound`: Bidirectional soundness proof for the Slice 5 strangler router.

## Validation Summary

- **60** Lean 4 theorems compiled cleanly (0 `sorry`s); extended `stochelo_oracle` with `"op": "multihop_select"` and `"op": "prefetch_rev_fk"`.
- **12/12** Rust core unit tests passed with zero compiler warnings.
- **1,877/1,877** official Django 6.0.11 ORM tests passed across **28 suites** (adding `prefetch_related`, `many_to_one`, `many_to_one_null`, `one_to_one`, `reverse_lookup` to the 23 prior suites), with **`6,236` native executions (`63.23%` coverage)** in `2.791s` vs `2.850s` stock.
- **380** Hypothesis 3-way differential fuzz tests (`SELECT`, `UPDATE`, `DELETE`, `JOIN SELECT`, `EXPR + AGG`, `MULTI-HOP SELECT`, `PREFETCH + REV-FK COUNT`) confirmed `stochelo_oracle` (Lean 4) == `stochelo` (Rust/PyO3) == Django 6.0.11.
- **99/99** SQLite pytest tests and **25/25** live PostgreSQL 18.7 tests passed.
- **Benchmarks**: `2.10x` to `3.23x` faster on SQLite and `1.62x` to `3.29x` faster on live PostgreSQL 18.7 across 3-hop `select_related`, 3-hop `exclude`, reverse O2O `select_related`, Model-level reverse-FK `annotate(Count, Sum)` + `HAVING`, reverse-FK `prefetch_related`, M2M `prefetch_related`, and custom `Prefetch(..., to_attr=...)`.
