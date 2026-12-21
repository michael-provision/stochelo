# Upstream Django 6.0.11 SQL 3-Valued Logic (3VL) Bugs

During differential verification of Stochelo's Lean 4 formal semantics and Hypothesis-driven query generation against stock Django 6.0.11, we discovered two silent data-loss bugs in Django's ORM SQL compiler (`django/db/models/sql/query.py`). Both bugs reproduce identically on SQLite (3.54.1) and PostgreSQL (18.7), violate fundamental Boolean algebra identities, and drop rows whose nullable `ForeignKey` is `NULL`.

## Summary of Discovered Bugs

| # | Bug | Minimal Query Pair | Stock Django 6.0.11 (SQLite & Postgres 18.7) | Expected / Stochelo / Lean 4 Oracle | Report & Standalone Reproducer |
|---|-----|--------------------|----------------------------------------------|-------------------------------------|--------------------------------|
| 1 | **OR Non-Commutativity on Negated Nullable-FK Joins** | `~Q(author__country=None) \| ~Q(author__name="Ada")` vs `~Q(author__name="Ada") \| ~Q(author__country=None)` | Query A: `['B1', 'B2']` (drops `B3`)<br>Query B: `['B1', 'B2', 'B3']` | Both: `['B1', 'B2', 'B3']` | [Report](bug-1-or-non-commutativity-left-join-null-guard.md) / [repro_bug1_or_commutativity.py](repro_bug1_or_commutativity.py) |
| 2 | **Double-Negated De Morgan Tautology Drops NULL-FK Rows** | `~Q(~Q(writer__name="W1") & Q(writer__name="W1"))` vs `Q(writer__name="W1") \| ~Q(writer__name="W1")` | Query A: `['V1', 'V2']` (drops `V3`)<br>Query B: `['V1', 'V2', 'V3']` | Both: `['V1', 'V2', 'V3']` | [Report](bug-2-double-negation-demorgan-tautology-drops-null-fk.md) / [repro_bug2_demorgan_tautology.py](repro_bug2_demorgan_tautology.py) |

## Shared Architectural Root Cause

Both bugs stem from the same phase-ordering flaw in `django/db/models/sql/query.py`:

1. `Query._add_q` (`django/db/models/sql/query.py:1687-1726`) walks child `Q` nodes recursively and calls `joinpromoter.update_join_types(self)` (`query.py:1723`, `2798-2853`) eagerly at the end of every child `Q` node. When a child `Q` node votes `INNER` for a nullable `ForeignKey` alias (either via `~Q(author__country=None)` in Bug 1 or via the doubly-negated `~Q(writer__name="W1")` in Bug 2), `Query.demote_joins` (`query.py:972-989`) mutates `self.alias_map[alias].join_type` in place from `LEFT OUTER JOIN` (`LOUTER`) to `INNER JOIN` (`INNER`).
2. When a subsequent sibling filter runs under odd negation (`current_negated=True`) against a `null=False` column on that joined table (`Author.name` or `Writer.name`), `Query.build_filter` (`query.py:1641-1647`) decides whether to append `col IS NOT NULL` by checking:
   ```python
   if (
       self.is_nullable(targets[0])
       or self.alias_map[join_list[-1]].join_type == LOUTER
   ):
   ```
   Because `self.alias_map[join_list[-1]].join_type` is transiently `INNER`, Django omits the `IS NOT NULL` guard.
3. After all siblings finish, the enclosing `OR` (Bug 1) or negated `AND` (Bug 2) runs its `JoinPromoter`, observes `votes < num_children` (`query.py:2820-2821`), and calls `Query.promote_joins` (`query.py:934-970`) to promote the join back to `LEFT OUTER JOIN`. The already-constructed `WhereNode` is never revisited, so `WhereNode.as_sql` (`django/db/models/sql/where.py:116-188`) renders a `LEFT OUTER JOIN` paired with an unguarded `NOT (joined.col = ...)`.
4. Under SQL three-valued logic (3VL), any row with a `NULL` foreign key produces `joined.col = NULL`, causing `NOT (NULL = '...')` to evaluate to `UNKNOWN` rather than `TRUE`, silently dropping the row.

A 1-line fix in `Query.build_filter` (`query.py:1641-1647`) checking `any(self.alias_map[a].nullable for a in join_list[1:])` resolves both bugs (including multi-hop chains) and passes all 509 tests across Django 6.0.11's `null_queries`, `or_lookups`, and `queries` test suites.

By contrast, Stochelo's formally verified compiler separates pure join-kind selection (`chooseJoinKind`) from filter compilation (`compileJoinFilter`), determines column nullability from the immutable `JoinedSchema`, and propagates `underNegation` monotonically into negated subtrees, preventing order-dependent join mutation by construction.

## Formal Lean 4 Counterexamples and Proofs

All counterexamples and universal algebraic guarantees are machine-checked in [`formal/Stochelo/DjangoBugsProofs.lean`](../../formal/Stochelo/DjangoBugsProofs.lean) (12 theorems, 0 `sorry`s, standard Lean 4 axioms only):

| Theorem | What It Proves |
|---------|----------------|
| `django_bug1_or_non_commutative` | Constructive counterexample: Django 6.0.11's Bug 1A and Bug 1B SQL produce different row sets (`["B1", "B2"]` vs `["B1", "B2", "B3"]`), with Query A evaluating to `TriBool.u` on the NULL-FK row `B3`. |
| `django_bug2_tautology_drops_null_fk` | Constructive counterexample: Django 6.0.11's Bug 2A SQL for `~(~P & P)` evaluates to `TriBool.u` on NULL-FK row `V3` (dropping it), whereas Query B (`P \| ~P`) evaluates to `TriBool.t`. |
| `stochelo_bug1_or_commutative` | Stochelo's `compileJoinFilter` evaluates Bug 1A and Bug 1B identically on every row, matches exact Django 2VL semantics on all well-typed rows, and evaluates to `TriBool.t` on `B3`. |
| `stochelo_bug2_tautology_preserves_all_rows` | Stochelo's `compileJoinFilter` evaluates Bug 2A to `TriBool.t` on every row unconditionally, obeys De Morgan's law universally, and matches Bug 2B on all well-typed rows. |
| `stochelo_compileJoinFilter_or_comm` | Universal OR-commutativity (`A \| B = B \| A`) of `compileJoinFilter` across all join schemas and rows. |
| `stochelo_compileJoinFilter_demorgan_and` | Universal De Morgan's law (`~(A & B) = ~A \| ~B`) of `compileJoinFilter` across all join schemas and rows. |
| `stochelo_compileJoinFilter_demorgan_or` | Universal dual De Morgan's law (`~(A \| B) = ~A & ~B`) across all join schemas and rows. |
| `stochelo_compileJoinFilter_excluded_middle` | Universal law of excluded middle (`~(~P & P) = .t` and `(P \| ~P).isTrue = true`) across all well-typed join schemas, rows, and well-formed filters. |
| `stochelo_compileJoinFilter_double_neg` | Universal double-negation elimination (`(~~P).isTrue = P.isTrue`) across all well-typed join schemas, rows, and well-formed filters. |
| `stochelo_chooseJoinKind_or_comm` | Universal OR-commutativity of Stochelo's join-kind selector `chooseJoinKind`. |
| `stochelo_bug1_rowset_exact` | Exact concrete row-set comparison for Bug 1 on `[B1, B2, B3]`. |
| `stochelo_bug2_rowset_exact` | Exact concrete row-set comparison for Bug 2 on `[V1, V2, V3]`. |

## Running Verification Locally

```bash
# Standalone stock-Django reproducers (SQLite default; add --database postgres for PostgreSQL 18.7)
.venv/bin/python docs/upstream-django-bugs/repro_bug1_or_commutativity.py
.venv/bin/python docs/upstream-django-bugs/repro_bug1_or_commutativity.py --database postgres
.venv/bin/python docs/upstream-django-bugs/repro_bug2_demorgan_tautology.py
.venv/bin/python docs/upstream-django-bugs/repro_bug2_demorgan_tautology.py --database postgres

# Cross-engine pytest verification (SQLite + PostgreSQL 18.7 + Lean 4 oracle + Stochelo)
.venv/bin/pytest tests/test_upstream_django_bugs.py -v

# Lean 4 formal proof build
(cd formal && lake build)
```
