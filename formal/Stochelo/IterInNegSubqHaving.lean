import Stochelo.AdvancedExprs
import Stochelo.NegatedAnnotation3VL

namespace Stochelo.IterInNegSubqHaving

open Stochelo
open Stochelo.NegatedAnnotation3VL

/-!
# PR 17 Formal Semantics: Iterable `__in` Materialization, Negated `IN` Subqueries,
# Multi-Valued Aggregate `FILTER` Negation, Negated Compound `HAVING`, and Window `QUALIFY`

Executable relational and 3VL semantics for:
1. Single-pass one-shot iterable materialization for `__in` lookups (native and fallback safety).
2. Negated `IN (SELECT ...)` subqueries under SQL 3VL for non-nullable PKs, nullable columns,
   annotations, nullable subqueries, `IS NOT NULL`-filtered subqueries, and empty subqueries.
3. Row-level `FILTER (WHERE ... AND NOT ...)` over multi-valued `LEFT OUTER JOIN` rows,
   negated compound `HAVING` over non-null and nullable aggregates, and `GROUP BY`/`HAVING`
   single-column `IN (SELECT ...)` subqueries.
4. Derived-table `QUALIFY` wrapping for filtered `Window` annotations (`SELECT`, `COUNT`,
   `EXISTS`, projection masking, and nullable window negation 3VL).
-/

/-! ### 1. One-Shot Iterable Materialization for `__in` Lookups -/

/-- A one-shot iterable holding its remaining elements to yield. -/
structure OneShotIter (α : Type) where
  remaining : List α
  deriving DecidableEq, Repr

/-- Consuming a one-shot iterable returns all remaining elements and leaves it exhausted. -/
def consumeOnce {α : Type} (it : OneShotIter α) : List α × OneShotIter α :=
  (it.remaining, ⟨[]⟩)

/-- SQL 3VL evaluation of `lhs IN vals` (matching Django's `In` lookup, discarding `NULL`s). -/
def evalInListDirect (lhs : Val) (vals : List Val) : TriBool :=
  let nonNulls := vals.filter (fun v => !v.isNull)
  if nonNulls.isEmpty then .f else Val.sqlInList lhs nonNulls

/-- Stock Django evaluation of a single-pass iterable in `__in`: consumes once and evaluates. -/
def stockEvalInIter (lhs : Val) (it : OneShotIter Val) : TriBool :=
  let (xs, _) := consumeOnce it
  evalInListDirect lhs xs

/-- Naive unmaterialized routing: native compilation consumes `it`, so when a sibling
predicate triggers fallback (`fallback = true`), stock Django receives the exhausted iterator. -/
def naiveUnmaterializedRoute (lhs : Val) (it : OneShotIter Val) (fallback : Bool) : TriBool :=
  let (xs, exhausted) := consumeOnce it
  if fallback then
    stockEvalInIter lhs exhausted
  else
    evalInListDirect lhs xs

/-- Stochelo's pre-materialization routing: materializes `it` once into `xs` before building
the native filter or recording `_native_ops`, so both native and fallback see `xs`. -/
def materializedRoute (lhs : Val) (it : OneShotIter Val) (fallback : Bool) : TriBool :=
  let (xs, _) := consumeOnce it
  if fallback then
    evalInListDirect lhs xs
  else
    evalInListDirect lhs xs

/-- Negated evaluation of `NOT (lhs IN vals [AND lhs IS NOT NULL])`. -/
def evalNegatedInListDirect (lhs : Val) (vals : List Val) (guardLhsNull : Bool) : TriBool :=
  let nonNulls := vals.filter (fun v => !v.isNull)
  if nonNulls.isEmpty then
    TriBool.not .f
  else
    let base := Val.sqlInList lhs nonNulls
    let guarded :=
      if guardLhsNull then
        TriBool.and base (TriBool.ofBool (!lhs.isNull))
      else
        base
    TriBool.not guarded

/-! ### 2. Negated `IN (SELECT ...)` Subquery 3VL Semantics -/

/-- Compiled SQL 3VL evaluation of `NOT (lhs IN (SELECT ...) [AND lhs IS NOT NULL])`. -/
def compileNegatedInSubquery (lhs : Val) (subVals : List Val) (guardLhsNull : Bool) : TriBool :=
  let base := evalInSubquerySql lhs subVals
  let guarded :=
    if guardLhsNull then
      TriBool.and base (TriBool.ofBool (!lhs.isNull))
    else
      base
  TriBool.not guarded

/-- Django 6.0.11 reference 3VL evaluation of negated `IN (SELECT ...)`:
guards a nullable column LHS with `AND lhs IS NOT NULL`, omits the guard on non-nullable
columns and on annotations (`if reffed_expression:` early return), and never adds an RHS
subquery null filter. -/
def djangoNegatedInSubquery
    (lhs : Val) (subVals : List Val) (lhsIsNullableCol : Bool) : TriBool :=
  if lhsIsNullableCol then
    TriBool.not (TriBool.and (evalInSubquerySql lhs subVals) (TriBool.ofBool (!lhs.isNull)))
  else
    TriBool.not (evalInSubquerySql lhs subVals)

/-! ### 3. Multi-Valued Aggregate `FILTER`, Negated Compound `HAVING`, and Grouped Subqueries -/

/-- Row-level `FILTER (WHERE deleted_at IS NULL)` evaluated on a `LEFT OUTER JOIN` right row. -/
def evalTagLiveFilter (deletedCol : String) (optTag : Option Row) : Bool :=
  match optTag with
  | none => true
  | some t => (t deletedCol).isNull

/-- Row-level `FILTER (WHERE deleted_at IS NULL AND NOT (status = removed AND status IS NOT NULL))`
evaluated on a `LEFT OUTER JOIN` right row (where `none` denotes a `NULL`-extended join row). -/
def evalTagKeptFilter (deletedCol statusCol : String) (removedVal : Val) (optTag : Option Row) : Bool :=
  let delOk := evalTagLiveFilter deletedCol optTag
  let statusVal := match optTag with | none => Val.null | some t => t statusCol
  let eqRemoved := Val.sqlEq statusVal removedVal
  let guarded := TriBool.and eqRemoved (TriBool.ofBool (!statusVal.isNull))
  let notRemoved := (TriBool.not guarded).isTrue
  delOk && notRemoved

/-- Collect distinct non-null values from a list, preserving first-seen order. -/
def distinctNonNull : List Val → List Val
  | [] => []
  | v :: vs =>
    let rest := distinctNonNull vs
    if v.isNull || rest.contains v then rest else v :: rest

/-- `COUNT(DISTINCT tag_id) FILTER (WHERE pred)` over an item's `LEFT OUTER JOIN` tag rows. -/
def countDistinctFiltered (idCol : String) (pred : Option Row → Bool) (tagRows : List (Option Row)) : Nat :=
  let keptIds := (tagRows.filter pred).map (fun opt =>
    match opt with
    | none => Val.null
    | some t => t idCol)
  (distinctNonNull keptIds).length

/-- Negated compound `HAVING NOT (raw_total > 0 AND raw_kept = 0)` under SQL 3VL. -/
def evalNegatedCountCompoundHaving (rawTotal rawKept : Nat) : TriBool :=
  let c1 := Val.sqlGt (Val.int (Int.ofNat rawTotal)) (Val.int 0)
  let c2 := Val.sqlEq (Val.int (Int.ofNat rawKept)) (Val.int 0)
  TriBool.not (TriBool.and c1 c2)

/-- Compiled `HAVING NOT (agg > rhs)` for an aggregate annotation.
`guardAggNull = false` matches Django 6.0.11; `guardAggNull = true` models an erroneous guard. -/
def evalNegatedAggGtHaving (aggVal rhs : Val) (guardAggNull : Bool) : TriBool :=
  let base := Val.sqlGt aggVal rhs
  let guarded :=
    if guardAggNull then
      TriBool.and base (TriBool.ofBool (!aggVal.isNull))
    else
      base
  TriBool.not guarded

/-- Compound `HAVING NOT (sumVal > 0 AND countVal > 0)` under exact Django 6.0.11 3VL. -/
def evalNegatedSumAndCountHaving (sumVal : Val) (countVal : Nat) : TriBool :=
  let c1 := Val.sqlGt sumVal (Val.int 0)
  let c2 := Val.sqlGt (Val.int (Int.ofNat countVal)) (Val.int 0)
  TriBool.not (TriBool.and c1 c2)

/-- Grouped single-column `SELECT id ... GROUP BY id HAVING havingPred` subquery result. -/
def evalGroupedHavingIds
    (groups : List (Val × List (Option Row)))
    (havingPred : List (Option Row) → Bool) : List Val :=
  (groups.filter (fun g => havingPred g.2)).map Prod.fst

/-- Outer `SELECT ... FROM base WHERE base.pk IN (grouped_subquery_ids)`. -/
def evalOuterInGroupedSubquery
    (baseRows : List Row)
    (pkCol : String)
    (groupedIds : List Val) : List Row :=
  baseRows.filter (fun r => (evalInSubquerySql (r pkCol) groupedIds).isTrue)

/-! ### 4. `QUALIFY` Derived-Table Wrapping for Filtered `Window` Annotations -/

/-- A row augmented with its computed window value inside the inner `"qualify"` subquery. -/
structure WindowAugRow (α : Type) where
  projected : α
  winVal : Val
  deriving DecidableEq, Repr

/-- Build inner window-augmented rows over all `WHERE`-passing rows before `QUALIFY` filtering. -/
def evalInnerWindowRows {α : Type}
    (baseRows : List Row)
    (wherePred : Row → Bool)
    (computeWin : List Row → Row → Val)
    (projectOut : Row → Val → α) : List (WindowAugRow α) :=
  let filtered := baseRows.filter wherePred
  filtered.map (fun r =>
    let w := computeWin filtered r
    ⟨projectOut r w, w⟩)

/-- Slice a list by `[start, stop)` matching SQL `LIMIT`/`OFFSET`. -/
def applySlice {α : Type} (rows : List α) (start : Nat) (stop : Option Nat) : List α :=
  let dropped := rows.drop start
  match stop with
  | none => dropped
  | some s => dropped.take (s - start)

/-- Outer `QUALIFY` `SELECT`: filter inner window-augmented rows, mask hidden columns, then slice. -/
def evalQualifySelect {α : Type}
    (inner : List (WindowAugRow α))
    (qualifyPred : Val → Bool)
    (start : Nat)
    (stop : Option Nat) : List α :=
  let surviving := (inner.filter (fun wr => qualifyPred wr.winVal)).map WindowAugRow.projected
  applySlice surviving start stop

/-- Outer `QUALIFY` `COUNT(*)`: count surviving rows after `QUALIFY` filtering and slicing. -/
def evalQualifyCount {α : Type}
    (inner : List (WindowAugRow α))
    (qualifyPred : Val → Bool)
    (start : Nat)
    (stop : Option Nat) : Nat :=
  (applySlice (inner.filter (fun wr => qualifyPred wr.winVal)) start stop).length

/-- Outer `QUALIFY` `EXISTS`: whether at least one row survives `QUALIFY` filtering and slicing. -/
def evalQualifyExists {α : Type}
    (inner : List (WindowAugRow α))
    (qualifyPred : Val → Bool)
    (start : Nat)
    (stop : Option Nat) : Bool :=
  !(applySlice (inner.filter (fun wr => qualifyPred wr.winVal)) start stop).isEmpty

/-- Negated window predicate `NOT (winVal <op> rhs)` inside `QUALIFY` (`guardLhsNull = false`). -/
def evalQualifyNegatedCmp (winVal rhs : Val) (op : NegatedAnnotation3VL.CmpOp) : TriBool :=
  compileNegatedExprCmp winVal rhs op annotationPolicy

end Stochelo.IterInNegSubqHaving
