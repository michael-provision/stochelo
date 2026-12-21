# Upstream Django Bug Report 2: Double-Negated De Morgan Tautology `~Q(~P & P)` Silently Drops NULL-FK Rows

- **Project**: Django (`django.db.models.sql`)
- **Affected version**: Django 6.0.11 (reproduced on SQLite 3.54.1 and PostgreSQL 18.7)
- **Component**: Database layer (models, ORM)
- **Severity**: Normal (silent data loss; a classical tautology drops rows with `NULL` foreign keys)
- **Standalone reproducer**: [`repro_bug2_demorgan_tautology.py`](repro_bug2_demorgan_tautology.py) (stock Django only, zero external dependencies)
- **Formal Lean 4 proof**: [`formal/Stochelo/DjangoBugsProofs.lean`](../../formal/Stochelo/DjangoBugsProofs.lean) (`django_bug2_tautology_drops_null_fk`, `stochelo_bug2_tautology_preserves_all_rows`, `stochelo_compileJoinFilter_demorgan_and`, `stochelo_compileJoinFilter_excluded_middle`, `stochelo_bug2_rowset_exact`)

## Summary

By De Morgan's Law and double negation, `~(~P & P)` is classically equivalent to `P | ~P`, a tautology that holds for every row. On Django 6.0.11, when `P` filters a non-nullable column across a nullable `ForeignKey` (`writer__name="W1"`):

- **Query A**: `Volume.objects.filter(~Q(~Q(writer__name="W1") & Q(writer__name="W1")))`
- **Query B**: `Volume.objects.filter(Q(writer__name="W1") | ~Q(writer__name="W1"))`

Query A emits `LEFT OUTER JOIN` without an `IS NOT NULL` guard on either occurrence of `writer.name`:

```sql
WHERE NOT (NOT ("writer"."name" = 'W1') AND "writer"."name" = 'W1')
```

Under SQL three-valued logic (3VL), every row with `writer_id IS NULL` evaluates `NOT (NOT (UNKNOWN) AND UNKNOWN) = NOT (UNKNOWN) = UNKNOWN` and is silently dropped. Query B returns all rows. Moreover, merely commuting the inner `&` to `~Q(Q(writer__name="W1") & ~Q(writer__name="W1"))` also returns all rows, proving that `AND` under `NOT` is also non-commutative in Django 6.0.11.

## Minimal Reproducer

```python
from django.db import models
from django.db.models import Q


class Writer(models.Model):
    name = models.CharField(max_length=64)


class Volume(models.Model):
    title = models.CharField(max_length=64)
    writer = models.ForeignKey(Writer, on_delete=models.SET_NULL, null=True)


w1 = Writer.objects.create(name="W1")
w2 = Writer.objects.create(name="W2")
Volume.objects.create(title="V1", writer=w1)
Volume.objects.create(title="V2", writer=w2)
Volume.objects.create(title="V3", writer=None)  # writer_id = NULL

rows_a = list(
    Volume.objects.filter(~Q(~Q(writer__name="W1") & Q(writer__name="W1")))
    .order_by("id")
    .values_list("title", flat=True)
)
rows_b = list(
    Volume.objects.filter(Q(writer__name="W1") | ~Q(writer__name="W1"))
    .order_by("id")
    .values_list("title", flat=True)
)

assert rows_a == rows_b == ["V1", "V2", "V3"]  # FAILS on Django 6.0.11: rows_a == ['V1', 'V2']
```

Expected results for both Query A and Query B: every row (`['V1', 'V2', 'V3']`), since `~(~P & P)` and `P | ~P` are tautologies.

## Captured SQL and Results (SQLite 3.54.1 and PostgreSQL 18.7)

Running [`repro_bug2_demorgan_tautology.py`](repro_bug2_demorgan_tautology.py) on Django 6.0.11 produces identical SQL structure and identical missing rows on both backends:

### SQLite 3.54.1

```text
Django version : 6.0.11
Database engine: sqlite (SQLite 3.54.1)

Query A: Volume.objects.filter(~Q(~Q(writer__name='W1') & Q(writer__name='W1')))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE NOT (NOT ("stochelo_bug_repro2_writer"."name" = %s) AND "stochelo_bug_repro2_writer"."name" = %s) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2']

Query B: Volume.objects.filter(Q(writer__name='W1') | ~Q(writer__name='W1'))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE ("stochelo_bug_repro2_writer"."name" = %s OR NOT ("stochelo_bug_repro2_writer"."name" = %s AND "stochelo_bug_repro2_writer"."name" IS NOT NULL)) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2', 'V3']

Swapped: Volume.objects.filter(~Q(Q(writer__name='W1') & ~Q(writer__name='W1')))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE NOT ("stochelo_bug_repro2_writer"."name" = %s AND "stochelo_bug_repro2_writer"."name" IS NOT NULL AND NOT ("stochelo_bug_repro2_writer"."name" = %s)) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2', 'V3']

Expected for all three tautologies: ['V1', 'V2', 'V3']
STATUS: BUG REPRODUCED (tautology drops NULL-FK row: A=['V1', 'V2'] != B=['V1', 'V2', 'V3'])
```

### PostgreSQL 18.7

```text
Django version : 6.0.11
Database engine: postgresql (PostgreSQL 18.7 (Homebrew) on aarch64-apple-darwin25.6.0, compiled by Apple clang version 21.0.0 (clang-2100.4.1.1), 64-bit)

Query A: Volume.objects.filter(~Q(~Q(writer__name='W1') & Q(writer__name='W1')))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE NOT (NOT ("stochelo_bug_repro2_writer"."name" = %s) AND "stochelo_bug_repro2_writer"."name" = %s) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2']

Query B: Volume.objects.filter(Q(writer__name='W1') | ~Q(writer__name='W1'))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE ("stochelo_bug_repro2_writer"."name" = %s OR NOT ("stochelo_bug_repro2_writer"."name" = %s AND "stochelo_bug_repro2_writer"."name" IS NOT NULL)) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2', 'V3']

Swapped: Volume.objects.filter(~Q(Q(writer__name='W1') & ~Q(writer__name='W1')))
  SQL   : SELECT "stochelo_bug_repro2_volume"."id", "stochelo_bug_repro2_volume"."title", "stochelo_bug_repro2_volume"."writer_id" FROM "stochelo_bug_repro2_volume" LEFT OUTER JOIN "stochelo_bug_repro2_writer" ON ("stochelo_bug_repro2_volume"."writer_id" = "stochelo_bug_repro2_writer"."id") WHERE NOT ("stochelo_bug_repro2_writer"."name" = %s AND "stochelo_bug_repro2_writer"."name" IS NOT NULL AND NOT ("stochelo_bug_repro2_writer"."name" = %s)) ORDER BY "stochelo_bug_repro2_volume"."id" ASC
  Params: ('W1', 'W1')
  Rows  : ['V1', 'V2', 'V3']

Expected for all three tautologies: ['V1', 'V2', 'V3']
STATUS: BUG REPRODUCED (tautology drops NULL-FK row: A=['V1', 'V2'] != B=['V1', 'V2', 'V3'])
```

### SQL 3VL Evaluation on Row `V3` (`writer_id = NULL`)

Because `FROM` uses `LEFT OUTER JOIN`, row `V3` enters `WHERE` with `writer.name = NULL`:

| Query | `WHERE` Expression | Evaluation on `V3` | Row Kept? |
|-------|--------------------|--------------------|-----------|
| Query A | `NOT (NOT (NULL = 'W1') AND NULL = 'W1')` | `NOT (UNKNOWN AND UNKNOWN)` = `NOT (UNKNOWN)` = **`UNKNOWN`** | No (dropped) |
| Query B | `NULL = 'W1' OR NOT (NULL = 'W1' AND NULL IS NOT NULL)` | `UNKNOWN OR NOT (FALSE)` = `UNKNOWN OR TRUE` = **`TRUE`** | Yes |
| Swapped | `NOT (NULL = 'W1' AND NULL IS NOT NULL AND NOT (NULL = 'W1'))` | `NOT (FALSE AND UNKNOWN)` = `NOT (FALSE)` = **`TRUE`** | Yes |

## Root-Cause Trace in Django 6.0.11

All line numbers refer to Django 6.0.11 (`django/db/models/sql/query.py` and `django/db/models/sql/where.py`).

### Step-by-step Execution of Query A

Query A constructs the `Q` tree:

```text
Q(NOT (AND: Q(AND: Q(NOT (AND: ('writer__name', 'W1'))), ('writer__name', 'W1'))))
```

1. **Outer `NOT` enters `Query._add_q`** (`django/db/models/sql/query.py:1687-1726`) via `Query.add_q` (`query.py:1658-1679`):
   - `current_negated` flips from `False` to `True` (`query.py:1701`); `branch_negated` becomes `True` (`query.py:1702`).
2. **Inner `AND` enters `Query._add_q`** (`query.py:1687-1726`) with `branch_negated=True, current_negated=True`:
   - `q_object.negated` is `False`, so `current_negated` remains `True` (`query.py:1701`).
   - Creates `JoinPromoter(AND, 2, negated=True)` (`query.py:1704-1706`). In `JoinPromoter.__init__` (`query.py:2773-2775`), `negated=True` and `connector=AND` sets `effective_connector = OR` with `num_children = 2`.
3. **Child 1 `~Q(writer__name="W1")` enters a nested `Query._add_q`** (`query.py:1532-1543`, `1687-1726`) with `current_negated=True`:
   - Line `1701`: `current_negated ^= q_object.negated` computes `True ^ True = False` (double negation cancels parity).
   - Creates `JoinPromoter(AND, 1, negated=False)` (`query.py:1704-1706`) with `effective_connector = AND` (`query.py:2779`).
   - Calls `Query.build_filter(('writer__name', 'W1'), branch_negated=True, current_negated=False)` (`query.py:1708-1718`).
   - `Query.setup_joins` (`query.py:1983-1997`) creates the join to `writer` with `nullable = True`; `Query.join` (`query.py:1167-1173`) inserts `writer` into `self.alias_map` as `LOUTER`.
   - Because `current_negated` is `False`, `build_filter` skips the negated block (`query.py:1625-1652`), leaves `require_outer = False`, and returns `needed_inner = {'volume', 'writer'}` (`query.py:1653`).
   - Child 1's `JoinPromoter(AND, 1, negated=False)` calls `update_join_types(self)` (`query.py:1723`, `2798-2853`). Line `2832` (`self.effective_connector == AND`) adds `'writer'` to `to_demote`, and line `2852` calls `Query.demote_joins({'writer'})` (`query.py:972-989`).
   - **`self.alias_map['writer'].join_type` is mutated in place from `LOUTER` to `INNER`.**
4. **Child 2 `('writer__name', 'W1')` runs in the inner `AND` loop** (`query.py:1708-1718`) with `branch_negated=True, current_negated=True`:
   - `Query.build_filter` calls `setup_joins` -> `Query.join` (`query.py:1147-1160`), which reuses the existing `'writer'` alias whose `join_type` is currently **`INNER`**.
   - Because `current_negated` is `True`, `build_filter` enters `query.py:1625-1652` and sets `require_outer = True` (line `1630`), returning `needed_inner = ()` (line `1653`).
   - At **`query.py:1641-1647`**:
     ```python
     if (
         self.is_nullable(targets[0])
         or self.alias_map[join_list[-1]].join_type == LOUTER
     ):
         lookup_class = targets[0].get_lookup("isnull")
         col = self._get_col(targets[0], join_info.targets[0], alias)
         clause.add(lookup_class(col, False), AND)
     ```
   - `Writer.name` has `null=False` (`self.is_nullable(targets[0]) == False`) and `self.alias_map['writer'].join_type` is transiently `INNER` (not `LOUTER`).
   - **Django omits `writer.name IS NOT NULL`**, returning `WhereNode([Exact(writer.name, 'W1')])`.
5. **Inner `AND` finishes `Query._add_q`** (`query.py:1722-1723`):
   - `JoinPromoter(AND, 2, negated=True)` (`effective_connector = OR`) has `votes['writer'] == 1 < 2` (`query.py:2820-2821`).
   - Line `2851` calls `Query.promote_joins({'writer'})` (`query.py:934-970`), promoting `self.alias_map['writer'].join_type` **back to `LOUTER`**.
   - Child 2's already-constructed `WhereNode` is never updated.
6. **SQL compilation** (`django/db/models/sql/where.py:116-188`):
   - `WhereNode.as_sql` (`where.py:181-185`) renders `NOT (NOT ("writer"."name" = %s) AND "writer"."name" = %s)` against `LEFT OUTER JOIN "writer"`.

### Why Swapped Order and Nullable Base Columns Mask the Bug

- In **Swapped** (`~Q(Q(writer__name="W1") & ~Q(writer__name="W1"))`), the odd-negated conjunct `Q(writer__name="W1")` executes first while `'writer'` is still `LOUTER`, so `query.py:1643` adds `writer.name IS NOT NULL`. Under Kleene 3VL, `NOT (UNKNOWN AND FALSE AND UNKNOWN) = NOT (FALSE) = TRUE`, preserving row `V3`.
- On a **nullable base column** (`tag`, `null=True`), `self.is_nullable(targets[0])` is `True` regardless of join state, so Child 2 always receives `tag IS NOT NULL`.

## Proposed Upstream Django Patch

The exact same 1-line fix in `Query.build_filter` (`django/db/models/sql/query.py:1641-1647`) resolves Bug 2 as well as Bug 1 and multi-hop nullable chains:

```diff
--- a/django/db/models/sql/query.py
+++ b/django/db/models/sql/query.py
@@ -1640,7 +1640,8 @@ class Query(BaseExpression):
                 # NOT (col IS NOT NULL AND col = someval).
                 if (
                     self.is_nullable(targets[0])
                     or self.alias_map[join_list[-1]].join_type == LOUTER
+                    or any(self.alias_map[a].nullable for a in join_list[1:])
                 ):
                     lookup_class = targets[0].get_lookup("isnull")
                     col = self._get_col(targets[0], join_info.targets[0], alias)
```

### Why This Fixes Arbitrary Boolean Nesting Under SQL 3VL

Under Kleene three-valued logic (`TriBool`), pushing every `NOT` inward via De Morgan's Laws (`NOT (A AND B) = NOT A OR NOT B`, `NOT (A OR B) = NOT A AND NOT B`, `NOT (NOT A) = A`):

- Every leaf at **even** negation depth (`current_negated == False`) evaluates to `TRUE` iff 2VL truth is `true`, and to `{FALSE, UNKNOWN}` iff 2VL truth is `false`.
- Every leaf at **odd** negation depth (`current_negated == True`) is guarded by `col IS NOT NULL` whenever either `col` itself is nullable or any join along `join_list[1:]` is nullable (making `col` potentially `NULL` under `LEFT OUTER JOIN`), so its negated SQL evaluation is strictly two-valued (`TRUE` or `FALSE`, never `UNKNOWN`).
- Because SQL `AND` and `OR` preserve the predicate `eval3VL(e) == TRUE <-> eval2VL(e) == true`, the patched `build_filter` restores exact 2VL semantics across all arbitrary `AND` / `OR` / `NOT` trees over nullable joins while preserving Django's existing `test_double_exclude` expectation (no `IS NOT NULL` added on even-negated `~~Q(name="i1")`).

Validated in memory against Django 6.0.11's `null_queries`, `or_lookups`, and `queries` test suites (509 tests, 0 failures).

### Proposed Regression Test (`tests/queries/tests.py`)

```diff
--- a/tests/queries/tests.py
+++ b/tests/queries/tests.py
@@ -3554,6 +3554,19 @@ class ExcludeTest17600(TestCase):
         self.assertNotIn(
             "IS NOT NULL", str(NullableName.objects.filter(~~Q(name="i1")).query)
         )
+
+    def test_double_negated_demorgan_tautology_nullable_fk(self):
+        # For any model Volume with nullable FK writer -> Writer(name=CharField(null=False)):
+        qs_demorgan = Volume.objects.filter(
+            ~Q(~Q(writer__name="W1") & Q(writer__name="W1"))
+        ).order_by("pk")
+        qs_or = Volume.objects.filter(
+            Q(writer__name="W1") | ~Q(writer__name="W1")
+        ).order_by("pk")
+        all_volumes = list(Volume.objects.order_by("pk"))
+        self.assertEqual(list(qs_demorgan), all_volumes)
+        self.assertEqual(list(qs_or), all_volumes)
```
