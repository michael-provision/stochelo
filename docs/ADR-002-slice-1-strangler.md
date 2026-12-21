# ADR-002: Slice 1 Scope, Strangler Boundary, and Formal Specification

## Why Slice 1 Starts With Single-Table Query / Filter / Select / Hydrate

We evaluated `.create()`, `.filter()`, and `.select()` as candidates for Slice 1:

- `.create()` alone is a single-row `INSERT` dominated by `pre_save`/`post_save` signal dispatch and PK return handling, exercising very little of the ORM query engine.
- Single-table `QuerySet` query compilation, predicate algebra, slicing, and `Model` hydration (`filter`, `exclude`, nested `Q`/`~Q`, 15 lookups, `order_by`, `reverse`, `distinct`, `values`, `values_list`, `count`, `exists`, `get`, `first`, `last`, `none`) captures the bulk of OLTP ORM read CPU time while touching Django's hardest semantic corners (3-valued SQL `NULL` negation, empty `IN` short-circuits, chained slice arithmetic, backend dialect divergence between SQLite and PostgreSQL, and CPython `Model` hydration).

## Lazy Strangler Architecture

1. **Zero-`sql.Query` fast path**: Eligible `QuerySet` instances defer instantiating `django.db.models.sql.Query` and instead chain an immutable Rust `NativeQueryPlan` (`#[pyclass]`) alongside a lightweight tuple of replayable ops.
2. **Sound lazy deoptimization**: The moment a query exits Slice 1's proven envelope (joins, `annotate`, `F()`, `Subquery`, custom lookups, custom `Model.__init__`, `post_init` signals, `distinct(fields)`, `pickle`, or direct `.query` access), `_materialize_django_query()` constructs Django's `sql.Query`, replays pending ops in order, initializes `alias_map` if already evaluated, and hands off to stock Django.
3. **Transaction & instrumentation parity**: Native queries execute on Django's active `connections[self.db].cursor()`, preserving `transaction.atomic()`, savepoints, `TestCase` rollback, `using()`, `execute_wrapper`, and `assertNumQueries()`.
4. **Live telemetry**: Every execution increments `native_executions`, `native_empty_short_circuits`, or `fallback_executions` + `fallback_reasons` so strangler coverage is directly observable.

## Formal Guarantees in Lean 4 (`formal/Manouche/Proofs.lean`)

All theorems below compile under Lean 4.37.1 with zero `sorry`s and only standard axioms:

- `naive_exclude_unsound_on_null`: Constructive counterexample proving SQL `NOT ("tag" = %s)` disagrees with Django's `exclude(tag="x")` on `NULL` rows.
- `compileFilter_negated_exact`: Guarding nullable lookups with `AND col IS NOT NULL` under negation makes every subexpression under `NOT` strictly two-valued (`TriBool.ofBool`), eliminating `UNKNOWN`.
- `compileFilter_sound`: Universal equivalence between `evalSqlExpr (compileFilter schema false node) row` and abstract Django `evalFilterDjango node row` for arbitrary nested `AND`/`OR`/`NOT` ASTs and well-typed rows.
- `filter_chain_equiv` & `exclude_complement_sound`: Chaining `.filter(p1).filter(p2)` equals `AND(p1, p2)` and `.exclude(p)` equals exact set complement even in the presence of `NULL`s.
- `empty_in_always_false` & `exclude_empty_in_always_true`: Correct `EmptyResultSet` / `FullResultSet` handling for empty `IN` lists.
- `slice_compose_sound`: Chained slicing `qs[a:b][c:d]` equals `SliceSpec.compose` for all lists and non-negative bounds.
- `renderExpr_placeholder_bijection`: Every rendered SQL expression emits an exact 1-to-1 bijection between `%s` parameter placeholders and bound parameter values; user values never enter SQL text.
- `strangler_route_sound` & `strangler_fallback_when_unsupported`: `routeQuery req = .native` iff every Slice 1 soundness precondition holds; otherwise a deterministic `FallbackReason` routes to stock Django.

## Edge Cases Surfaced by Django 6.0.11's 867 Official ORM Tests

Running 11 official Django 6.0.11 suites exposed 7 edge cases that are now handled cleanly and verified at 0 failures:

1. Ordering by a `ForeignKey` field name (`order_by("parent")`, `Meta.ordering = ["parent"]`) joins the related model's `Meta.ordering` instead of sorting by `parent_id`.
2. Field names on related models can collide with built-in lookup names (`Game.objects.filter(season__gt=222)` where `Season` defines a column named `gt`).
3. `values("misc").distinct().order_by("note", "-misc")` extends `SELECT DISTINCT` with order-by columns not in `.values()`.
4. `distinct()[1:3].exists()` must deduplicate before applying `OFFSET 1`.
5. `pickle.dumps(QuerySet)` must materialize `_query` and strip non-picklable Rust plan handles in `__getstate__`.
6. `Model.objects.none().ordered` must evaluate to `True`.
7. Patched `QuerySet` methods must preserve original `__doc__`, `__name__`, `__qualname__`, `queryset_only`, and `alters_data` attributes.

## Strangler Roadmap

- **Slice 1 (Done)**: Single-table read/filter/exclude/Q/order/slice/values/count/exists/get/first/last + native Rust `Model` hydration + SQLite & PostgreSQL + Lean 4 proofs & executable oracle.
- **Slice 2**: Single-table writes (`.create()`, `.bulk_create()`, `.update()`, `.delete()`) with verified signal/override routing guards and `RETURNING` support.
- **Slice 3**: Single-hop `ForeignKey` joins (`select_related()`, `fk__field` filtering, `fk` ordering) with Lean 4 join/NULL-preservation proofs.
- **Slice 4**: Expressions and aggregation (`F()`, `Value()`, `annotate()`, `aggregate()`, `Case`/`When`, `Coalesce`).
- **Slice 5**: Direct native PostgreSQL binary protocol execution sharing Django's connection handle / transaction state to eliminate remaining `psycopg` Python cursor overhead.
