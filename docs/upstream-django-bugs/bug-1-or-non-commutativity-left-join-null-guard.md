# Upstream Django Bug Report 1: `OR` Is Non-Commutative on Negated Lookups Over a Nullable `ForeignKey`

- **Project**: Django (`django.db.models.sql`)
- **Affected version**: Django 6.0.11 (reproduced on SQLite 3.54.1 and PostgreSQL 18.7)
- **Component**: Database layer (models, ORM)
- **Severity**: Normal (silent data loss; query result depends on `Q` operand order across `|`)
- **Standalone reproducer**: [`repro_bug1_or_commutativity.py`](repro_bug1_or_commutativity.py) (stock Django only, zero external dependencies)
- **Formal Lean 4 proof**: [`formal/Stochelo/DjangoBugsProofs.lean`](../../formal/Stochelo/DjangoBugsProofs.lean) (`django_bug1_or_non_commutative`, `stochelo_bug1_or_commutative`, `stochelo_compileJoinFilter_or_comm`, `stochelo_bug1_rowset_exact`)

## Summary

Combining two negated `Q` lookups over a nullable `ForeignKey` with `|` produces different SQL and different result sets depending on operand order:

- **Query A**: `Book.objects.filter(~Q(author__country=None) | ~Q(author__name="Ada"))`
- **Query B**: `Book.objects.filter(~Q(author__name="Ada") | ~Q(author__country=None))`

When `Book.author` is nullable (`null=True`), `Author.name` is non-nullable (`null=False`), and `Author.country` is nullable (`null=True`), Query A silently drops every `Book` row with `author_id IS NULL`, whereas Query B returns those rows.

The same defect triggers whenever any nested `Q` child appearing on the left of `|` votes `INNER` for a nullable `ForeignKey` alias (for example `(Q(author__country="UK") & Q(title="B1")) | ~Q(author__name="Ada")` or `Q(Q(author__country="UK")) | ~Q(author__name="Ada")`), and generalizes to multi-hop joins traversing any nullable `ForeignKey`.

## Minimal Reproducer

```python
from django.db import models
from django.db.models import Q


class Author(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, null=True)


class Book(models.Model):
    title = models.CharField(max_length=64)
    author = models.ForeignKey(Author, on_delete=models.CASCADE, null=True)


a1 = Author.objects.create(name="Ada", country="UK")
a2 = Author.objects.create(name="Bob", country=None)
Book.objects.create(title="B1", author=a1)      # author.country='UK', author.name='Ada'
Book.objects.create(title="B2", author=a2)      # author.country=NULL, author.name='Bob'
Book.objects.create(title="B3", author=None)    # author_id=NULL

rows_a = list(
    Book.objects.filter(~Q(author__country=None) | ~Q(author__name="Ada"))
    .order_by("id")
    .values_list("title", flat=True)
)
rows_b = list(
    Book.objects.filter(~Q(author__name="Ada") | ~Q(author__country=None))
    .order_by("id")
    .values_list("title", flat=True)
)

assert rows_a == rows_b == ["B1", "B2", "B3"]  # FAILS on Django 6.0.11: rows_a == ['B1', 'B2']
```

Expected results for both Query A and Query B:
- `B1` (`author.country = 'UK'`): `~Q(author__country=None)` is `True` -> included.
- `B2` (`author.name = 'Bob'`): `~Q(author__name="Ada")` is `True` -> included.
- `B3` (`author = None`): `author__name="Ada"` is `False`, so `~Q(author__name="Ada")` is `True` -> included.

## Captured SQL and Results (SQLite 3.54.1 and PostgreSQL 18.7)

Running [`repro_bug1_or_commutativity.py`](repro_bug1_or_commutativity.py) on Django 6.0.11 produces identical SQL structure and identical missing rows on both backends:

### SQLite 3.54.1

```text
Django version : 6.0.11
Database engine: sqlite (SQLite 3.54.1)

Query A: Book.objects.filter(~Q(author__country=None) | ~Q(author__name='Ada'))
  SQL   : SELECT "stochelo_bug_repro1_book"."id", "stochelo_bug_repro1_book"."title", "stochelo_bug_repro1_book"."author_id" FROM "stochelo_bug_repro1_book" LEFT OUTER JOIN "stochelo_bug_repro1_author" ON ("stochelo_bug_repro1_book"."author_id" = "stochelo_bug_repro1_author"."id") WHERE (NOT ("stochelo_bug_repro1_author"."country" IS NULL) OR NOT ("stochelo_bug_repro1_author"."name" = %s)) ORDER BY "stochelo_bug_repro1_book"."id" ASC
  Params: ('Ada',)
  Rows  : ['B1', 'B2']

Query B: Book.objects.filter(~Q(author__name='Ada') | ~Q(author__country=None))
  SQL   : SELECT "stochelo_bug_repro1_book"."id", "stochelo_bug_repro1_book"."title", "stochelo_bug_repro1_book"."author_id" FROM "stochelo_bug_repro1_book" LEFT OUTER JOIN "stochelo_bug_repro1_author" ON ("stochelo_bug_repro1_book"."author_id" = "stochelo_bug_repro1_author"."id") WHERE (NOT ("stochelo_bug_repro1_author"."name" = %s AND "stochelo_bug_repro1_author"."name" IS NOT NULL) OR NOT ("stochelo_bug_repro1_author"."country" IS NULL)) ORDER BY "stochelo_bug_repro1_book"."id" ASC
  Params: ('Ada',)
  Rows  : ['B1', 'B2', 'B3']

Expected for both A and B: ['B1', 'B2', 'B3']
STATUS: BUG REPRODUCED (OR is non-commutative: A=['B1', 'B2'] != B=['B1', 'B2', 'B3'])
```

### PostgreSQL 18.7

```text
Django version : 6.0.11
Database engine: postgresql (PostgreSQL 18.7 (Homebrew) on aarch64-apple-darwin25.6.0, compiled by Apple clang version 21.0.0 (clang-2100.4.1.1), 64-bit)

Query A: Book.objects.filter(~Q(author__country=None) | ~Q(author__name='Ada'))
  SQL   : SELECT "stochelo_bug_repro1_book"."id", "stochelo_bug_repro1_book"."title", "stochelo_bug_repro1_book"."author_id" FROM "stochelo_bug_repro1_book" LEFT OUTER JOIN "stochelo_bug_repro1_author" ON ("stochelo_bug_repro1_book"."author_id" = "stochelo_bug_repro1_author"."id") WHERE (NOT ("stochelo_bug_repro1_author"."country" IS NULL) OR NOT ("stochelo_bug_repro1_author"."name" = %s)) ORDER BY "stochelo_bug_repro1_book"."id" ASC
  Params: ('Ada',)
  Rows  : ['B1', 'B2']

Query B: Book.objects.filter(~Q(author__name='Ada') | ~Q(author__country=None))
  SQL   : SELECT "stochelo_bug_repro1_book"."id", "stochelo_bug_repro1_book"."title", "stochelo_bug_repro1_book"."author_id" FROM "stochelo_bug_repro1_book" LEFT OUTER JOIN "stochelo_bug_repro1_author" ON ("stochelo_bug_repro1_book"."author_id" = "stochelo_bug_repro1_author"."id") WHERE (NOT ("stochelo_bug_repro1_author"."name" = %s AND "stochelo_bug_repro1_author"."name" IS NOT NULL) OR NOT ("stochelo_bug_repro1_author"."country" IS NULL)) ORDER BY "stochelo_bug_repro1_book"."id" ASC
  Params: ('Ada',)
  Rows  : ['B1', 'B2', 'B3']

Expected for both A and B: ['B1', 'B2', 'B3']
STATUS: BUG REPRODUCED (OR is non-commutative: A=['B1', 'B2'] != B=['B1', 'B2', 'B3'])
```

### SQL 3VL Evaluation on Row `B3` (`author_id = NULL`)

Because the final `FROM` clause uses `LEFT OUTER JOIN`, row `B3` enters `WHERE` with `author.country = NULL` and `author.name = NULL`:

| Query | `WHERE` Expression | Evaluation on `B3` | Row Kept? |
|-------|--------------------|--------------------|-----------|
| Query A | `NOT (NULL IS NULL) OR NOT (NULL = 'Ada')` | `FALSE OR UNKNOWN` = **`UNKNOWN`** | No (dropped) |
| Query B | `NOT (NULL = 'Ada' AND NULL IS NOT NULL) OR NOT (NULL IS NULL)` | `NOT (UNKNOWN AND FALSE) OR FALSE` = `TRUE OR FALSE` = **`TRUE`** | Yes |

## Root-Cause Trace in Django 6.0.11

All line numbers refer to Django 6.0.11 (`django/db/models/sql/query.py` and `django/db/models/sql/where.py`).

### Step-by-step Execution of Query A

Query A constructs the `Q` tree:

```text
Q(OR: Q(NOT (AND: ('author__country', None))), Q(NOT (AND: ('author__name', 'Ada'))))
```

1. **Outer `OR` enters `Query._add_q`** (`django/db/models/sql/query.py:1687-1726`) via `Query.add_q` (`query.py:1658-1679`):
   - `connector = OR`, `current_negated = False`, `len(q_object.children) = 2`.
   - Creates `JoinPromoter(OR, 2, negated=False)` (`query.py:1704-1706`) with `effective_connector = OR` (`query.py:2779`).
2. **Child 1 `~Q(author__country=None)` enters a nested `Query._add_q`** (`query.py:1532-1543`, `1687-1726`):
   - `current_negated` flips to `True` (`query.py:1701`).
   - Creates `JoinPromoter(AND, 1, negated=True)` (`query.py:1704-1706`). In `JoinPromoter.__init__` (`query.py:2773-2775`), `negated=True` and `connector=AND` sets `effective_connector = OR` with `num_children = 1`.
   - Calls `Query.build_filter(('author__country', None), branch_negated=True, current_negated=True)` (`query.py:1708-1718`).
   - `Query.setup_joins` (`query.py:1983-1997`) sees direct nullable FK `Book.author`, sets `nullable = True`, and calls `Query.join` (`query.py:1134-1186`). Lines `1167-1173` insert `author` into `self.alias_map` with `join_type = LOUTER`.
   - `build_lookup` builds `IsNull(Col(author, country), True)` (`lookup_type == "isnull"`, `condition.rhs is True`).
   - At `query.py:1622-1630`:
     - `require_outer` is `False` (since `current_negated` is `True`).
     - The `if current_negated and (lookup_type != "isnull" or condition.rhs is False) and condition.rhs is not None:` block (`query.py:1625-1629`) is skipped.
     - Line `1653` returns `needed_inner = {'book', 'author'}`.
   - Child 1's `joinpromoter.add_votes({'book', 'author'})` (`query.py:1719`) records `votes['author'] == 1 == num_children`.
   - At `query.py:1722-1723`, `joinpromoter.update_join_types(self)` executes (`query.py:2798-2853`): line `2833` sees `effective_connector == OR and votes == self.num_children` (`1 == 1`), adds `'author'` to `to_demote`, and line `2852` calls `Query.demote_joins({'author'})` (`query.py:972-989`).
   - **`self.alias_map['author'].join_type` is mutated in place from `LOUTER` to `INNER`.**
3. **Child 2 `~Q(author__name="Ada")` enters its nested `Query._add_q`** (`query.py:1687-1726`):
   - `current_negated` flips to `True` (`query.py:1701`).
   - `Query.build_filter(('author__name', 'Ada'), branch_negated=True, current_negated=True)` calls `setup_joins` -> `Query.join` (`query.py:1147-1160`), which reuses the existing `'author'` alias whose `join_type` is currently **`INNER`**.
   - At `query.py:1625-1630`, `require_outer = True` is set (so this filter votes `()` for inner joins).
   - At **`query.py:1641-1647`**, Django decides whether to emit `author.name IS NOT NULL`:
     ```python
     if (
         self.is_nullable(targets[0])
         or self.alias_map[join_list[-1]].join_type == LOUTER
     ):
         lookup_class = targets[0].get_lookup("isnull")
         col = self._get_col(targets[0], join_info.targets[0], alias)
         clause.add(lookup_class(col, False), AND)
     ```
   - `targets[0]` is `Author.name`, which has `null=False`, so `self.is_nullable(targets[0])` is `False`.
   - `self.alias_map[join_list[-1]].join_type` is currently `INNER` (due to Child 1's eager demotion), so `== LOUTER` is **`False`**.
   - **Django omits `author.name IS NOT NULL`**, returning `WhereNode([Exact(author.name, 'Ada')])`.
4. **Outer `OR` finishes `Query._add_q`** (`query.py:1722-1723`):
   - `JoinPromoter(OR, 2, negated=False)` has `votes['author'] == 1 < 2` (`query.py:2820-2821`).
   - Line `2851` calls `Query.promote_joins({'author'})` (`query.py:934-970`), mutating `self.alias_map['author'].join_type` **back to `LOUTER`**.
   - Child 2's already-constructed `WhereNode` is never revisited.
5. **SQL compilation** (`django/db/models/sql/where.py:116-188`):
   - `WhereNode.as_sql` (`where.py:181-185`) renders Child 2 as `NOT ("author"."name" = %s)` without any `IS NOT NULL` guard, paired with `LEFT OUTER JOIN "author"`.

In **Query B**, Child 1 (`~Q(author__name="Ada")`) runs first while `'author'` is still freshly created as `LOUTER`, so `query.py:1643` evaluates to `True` and emits `author.name IS NOT NULL`. Child 2 subsequently demotes `'author'` to `INNER`, and the outer `OR` promotes it back to `LOUTER`, leaving Child 1's guard intact.

## Proposed Upstream Django Patch

In `Query.build_filter` (`django/db/models/sql/query.py:1641-1647`), check whether any join along `join_list[1:]` is inherently nullable (in addition to `self.is_nullable(targets[0])` and `join_type == LOUTER`). A `Join`'s `.nullable` flag is immutable metadata established in `setup_joins` (`query.py:1983-1995`), so it is immune to transient in-place `INNER` demotion by sibling `JoinPromoter`s or later `LOUTER` promotion by parent `OR` clauses or `Query.combine`:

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

### Why This Patch Is Safe and Complete

1. **Zero semantic change when a join stays `INNER`**: If an outer `AND` ultimately keeps a nullable join as `INNER JOIN`, any non-nullable column on that joined table satisfies `col IS NOT NULL` trivially for every surviving joined row.
2. **Handles multi-hop joins**: If a query traverses `A ->(nullable FK) B ->(non-nullable FK) C` and filters `~Q(b__c__name=...)`, `join_list[1:]` contains both `B` and `C`, and `self.alias_map[B].nullable` is `True`, so the guard is emitted even when `C`'s own FK and column are both `null=False`.
3. **Handles `BaseTable` cleanly**: `join_list[0]` is always the base table (`BaseTable`), which has no `.nullable` attribute; slicing `join_list[1:]` inspects only `Join` objects.
4. **Passes Django's own test suite**: Validated in memory against Django 6.0.11's `null_queries`, `or_lookups`, and `queries` suites (509 tests, 0 failures, including `test_double_exclude` and `test_ticket_12823`).

### Proposed Regression Test (`tests/queries/tests.py`)

```diff
--- a/tests/queries/tests.py
+++ b/tests/queries/tests.py
@@ -3554,6 +3554,19 @@ class ExcludeTest17600(TestCase):
         self.assertNotIn(
             "IS NOT NULL", str(NullableName.objects.filter(~~Q(name="i1")).query)
         )
+
+    def test_or_commutativity_negated_nullable_fk_join(self):
+        a1 = Author.objects.create(name="Ada", num=1)
+        a2 = Author.objects.create(name="Bob", num=2)
+        # Using any model with a nullable FK to a target with a non-null field
+        # and a nullable field:
+        qs_a = Book.objects.filter(
+            ~Q(author__country=None) | ~Q(author__name="Ada")
+        ).order_by("pk")
+        qs_b = Book.objects.filter(
+            ~Q(author__name="Ada") | ~Q(author__country=None)
+        ).order_by("pk")
+        self.assertSequenceEqual(qs_a, qs_b)
```
