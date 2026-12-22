import Stochelo.Semantics
import Stochelo.ExprAggJsonKeyQAnn

namespace Stochelo.Wave8QueryExt

open Stochelo
open Stochelo.ExprAggJsonKeyQAnn

/-!
# Wave 8 Query Extensions Formal Semantics (PR 25)

Executable specifications for:
1. Related-model `only()` / `defer()` algebraic state transitions (`defer`, `only`,
   `defer(None)`) and multi-hop `select_related` column projection preserving each
   model's primary key and required join foreign keys, plus conflict detection.
2. `DISTINCT ON` count equivalence with derived-table cardinality
   (`SELECT COUNT(*) FROM (SELECT DISTINCT ON (...) 1 FROM ...) subquery`) and
   empty-result short-circuit precedence over backend `NotSupportedError`.
3. Aggregate-annotation reference substitution inside scalar expressions
   (`Coalesce`, `NullIf`, arithmetic, and `Case(When(...))` with 3VL aggregate
   conditions and branches).
4. `COUNT(DISTINCT col) FILTER (WHERE pred)` equivalence with
   `COUNT(DISTINCT CASE WHEN pred THEN col ELSE NULL END)`, nullable `~Q(...)`
   3VL retention, and negated compound `HAVING NOT (total > 0 AND kept = 0)`.
-/

/-! ### 1. Related-Model `only()` / `defer()` Algebra & `select_related` Projection -/

structure DeferredState where
  fields : List String
  isDefer : Bool
  deriving DecidableEq, Repr

def initDeferredState : DeferredState :=
  { fields := [], isDefer := true }

def clearDefer (_ : DeferredState) : DeferredState :=
  initDeferredState

def listDiff (xs ys : List String) : List String :=
  xs.filter (fun x => !ys.contains x)

def applyDefer (st : DeferredState) (added : List String) : DeferredState :=
  if st.isDefer then
    { fields := st.fields ++ added, isDefer := true }
  else
    let remaining := listDiff st.fields added
    if !remaining.isEmpty then
      { fields := remaining, isDefer := false }
    else
      { fields := listDiff added st.fields, isDefer := true }

def applyOnly (st : DeferredState) (wanted : List String) : DeferredState :=
  if st.isDefer then
    { fields := listDiff wanted st.fields, isDefer := false }
  else
    { fields := wanted, isDefer := false }

structure RelNodeSpec where
  pkCol : String
  concreteCols : List String
  joinFkCol : Option String
  deriving DecidableEq, Repr

inductive RelProjResult where
  | ok (selectedCols : List String)
  | conflictError
  deriving DecidableEq, Repr

/-- Compute selected columns for one node in a `select_related` chain given its
node-local mask (`nodeFields`, `isDefer`) and whether `hasChildMask` indicates
an active descendant path under `joinFkCol` (e.g. `only("author__name")` or
`defer("author__bio")`). -/
def resolveNodeCols
    (spec : RelNodeSpec)
    (nodeFields : List String)
    (isDefer : Bool)
    (hasChildMask : Bool)
    (isRestricted : Bool) : RelProjResult :=
  let maskActive := !nodeFields.isEmpty || hasChildMask
  if !maskActive then
    .ok spec.concreteCols
  else
    match spec.joinFkCol with
    | none =>
      if isDefer then
        .ok (spec.concreteCols.filter (fun c => c == spec.pkCol || !nodeFields.contains c))
      else
        .ok (spec.concreteCols.filter (fun c => c == spec.pkCol || nodeFields.contains c))
    | some fk =>
      let fkInMask :=
        if isDefer then
          hasChildMask || !nodeFields.contains fk
        else
          hasChildMask || nodeFields.contains fk
      if isRestricted && !fkInMask then
        .conflictError
      else if isDefer then
        .ok (spec.concreteCols.filter (fun c =>
          c == spec.pkCol || (c == fk && hasChildMask) || !nodeFields.contains c))
      else
        .ok (spec.concreteCols.filter (fun c =>
          c == spec.pkCol || (c == fk && hasChildMask) || nodeFields.contains c))

def deferredFieldsOf (concreteCols selectedCols : List String) : List String :=
  concreteCols.filter (fun c => !selectedCols.contains c)

/-! ### 2. `DISTINCT ON` Derived-Table Count Equivalence & Backend Guard -/

def dedupKeys {KeyT : Type} [DecidableEq KeyT] : List KeyT → List KeyT
  | [] => []
  | k :: ks => if k ∈ ks then dedupKeys ks else k :: dedupKeys ks

def distinctOnRowsAux {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (seen : List KeyT) : List RowT → List RowT
  | [] => []
  | r :: rs =>
    let k := keyFn r
    if k ∈ seen then
      distinctOnRowsAux keyFn seen rs
    else
      r :: distinctOnRowsAux keyFn (k :: seen) rs

def distinctOnRows {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (rows : List RowT) : List RowT :=
  distinctOnRowsAux keyFn [] rows

/-- Derived-table count SQL semantics:
`SELECT COUNT(*) FROM (SELECT DISTINCT ON (k) 1 FROM rows ...) subquery`. -/
def distinctOnDerivedCount {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (rows : List RowT) : Nat :=
  ((distinctOnRows keyFn rows).map (fun _ => (1 : Int))).length

inductive DistinctCountOutcome where
  | ok (n : Nat)
  | notSupported
  deriving DecidableEq, Repr

/-- Backend-guarded `distinct(fields).count()` matching Django 6.0.11:
empty result short-circuits to `0` before checking `canDistinctOn`. -/
def distinctOnCountWithGuard {RowT KeyT : Type} [DecidableEq KeyT]
    (canDistinctOn : Bool) (forceEmpty : Bool) (keyFn : RowT → KeyT) (rows : List RowT) :
    DistinctCountOutcome :=
  if forceEmpty || rows.isEmpty then
    .ok 0
  else if !canDistinctOn then
    .notSupported
  else
    .ok (distinctOnDerivedCount keyFn rows)

/-! ### 3. Aggregate-Annotation Reference Substitution Inside Scalar Expressions -/

inductive TriBool where
  | t
  | f
  | u
  deriving DecidableEq, Repr

def TriBool.and3 : TriBool → TriBool → TriBool
  | .f, _ => .f
  | _, .f => .f
  | .t, .t => .t
  | _, _ => .u

def TriBool.or3 : TriBool → TriBool → TriBool
  | .t, _ => .t
  | _, .t => .t
  | .f, .f => .f
  | _, _ => .u

def TriBool.not3 : TriBool → TriBool
  | .t => .f
  | .f => .t
  | .u => .u

def evalCmpGt (lhs rhs : Option Int) : TriBool :=
  match lhs, rhs with
  | some a, some b => if a > b then .t else .f
  | _, _ => .u

inductive AggRefCond (RowT : Type) where
  | colGt (colFn : RowT → Option Int) (bound : Int)
  | aggGt (aggName : String) (bound : Int)
  | andC (l r : AggRefCond RowT)
  | orC (l r : AggRefCond RowT)
  | notC (c : AggRefCond RowT)

inductive AggRefExpr (RowT : Type) where
  | col (colFn : RowT → Option Int)
  | aggRef (aggName : String)
  | lit (val : Option Int)
  | coalesce (a b : AggRefExpr RowT)
  | nullIf (a b : AggRefExpr RowT)
  | binOp (op : Int → Int → Int) (a b : AggRefExpr RowT)
  | caseWhen (cond : AggRefCond RowT) (thenE elseE : AggRefExpr RowT)

/-- Two-stage evaluation: look up precomputed aggregate values from `aggEnv`. -/
def evalCondTwoStage {RowT : Type}
    (aggEnv : String → Option Int) (baseRow : RowT) : AggRefCond RowT → TriBool
  | .colGt fn b => evalCmpGt (fn baseRow) (some b)
  | .aggGt name b => evalCmpGt (aggEnv name) (some b)
  | .andC l r => (evalCondTwoStage aggEnv baseRow l).and3 (evalCondTwoStage aggEnv baseRow r)
  | .orC l r => (evalCondTwoStage aggEnv baseRow l).or3 (evalCondTwoStage aggEnv baseRow r)
  | .notC c => (evalCondTwoStage aggEnv baseRow c).not3

def evalExprTwoStage {RowT : Type}
    (aggEnv : String → Option Int) (baseRow : RowT) : AggRefExpr RowT → Option Int
  | .col fn => fn baseRow
  | .aggRef name => aggEnv name
  | .lit v => v
  | .coalesce a b =>
    match evalExprTwoStage aggEnv baseRow a with
    | some v => some v
    | none => evalExprTwoStage aggEnv baseRow b
  | .nullIf a b =>
    match evalExprTwoStage aggEnv baseRow a, evalExprTwoStage aggEnv baseRow b with
    | some x, some y => if x == y then none else some x
    | some x, none => some x
    | none, _ => none
  | .binOp op a b =>
    match evalExprTwoStage aggEnv baseRow a, evalExprTwoStage aggEnv baseRow b with
    | some x, some y => some (op x y)
    | _, _ => none
  | .caseWhen cond thenE elseE =>
    match evalCondTwoStage aggEnv baseRow cond with
    | .t => evalExprTwoStage aggEnv baseRow thenE
    | .f | .u => evalExprTwoStage aggEnv baseRow elseE

/-- Inlined SQL evaluation: compute aggregate specs directly from the group's joined rows. -/
def evalCondInlined {RowT GroupRowT : Type}
    (aggDefs : String → ExprAggSpec GroupRowT) (groupRows : List GroupRowT) (baseRow : RowT) :
    AggRefCond RowT → TriBool
  | .colGt fn b => evalCmpGt (fn baseRow) (some b)
  | .aggGt name b => evalCmpGt (evalExprAggBag (aggDefs name) groupRows) (some b)
  | .andC l r =>
    (evalCondInlined aggDefs groupRows baseRow l).and3
      (evalCondInlined aggDefs groupRows baseRow r)
  | .orC l r =>
    (evalCondInlined aggDefs groupRows baseRow l).or3
      (evalCondInlined aggDefs groupRows baseRow r)
  | .notC c => (evalCondInlined aggDefs groupRows baseRow c).not3

def evalExprInlined {RowT GroupRowT : Type}
    (aggDefs : String → ExprAggSpec GroupRowT) (groupRows : List GroupRowT) (baseRow : RowT) :
    AggRefExpr RowT → Option Int
  | .col fn => fn baseRow
  | .aggRef name => evalExprAggBag (aggDefs name) groupRows
  | .lit v => v
  | .coalesce a b =>
    match evalExprInlined aggDefs groupRows baseRow a with
    | some v => some v
    | none => evalExprInlined aggDefs groupRows baseRow b
  | .nullIf a b =>
    match evalExprInlined aggDefs groupRows baseRow a, evalExprInlined aggDefs groupRows baseRow b with
    | some x, some y => if x == y then none else some x
    | some x, none => some x
    | none, _ => none
  | .binOp op a b =>
    match evalExprInlined aggDefs groupRows baseRow a, evalExprInlined aggDefs groupRows baseRow b with
    | some x, some y => some (op x y)
    | _, _ => none
  | .caseWhen cond thenE elseE =>
    match evalCondInlined aggDefs groupRows baseRow cond with
    | .t => evalExprInlined aggDefs groupRows baseRow thenE
    | .f | .u => evalExprInlined aggDefs groupRows baseRow elseE

/-! ### 4. `COUNT(DISTINCT ...) FILTER (WHERE ...)` & Negated Compound `HAVING` -/

/-- PostgreSQL `COUNT(DISTINCT val(r)) FILTER (WHERE pred(r))`. -/
def countDistinctFilterWhere {RowT : Type}
    (pred : RowT → Bool) (val : RowT → Option Int) (rows : List RowT) : Nat :=
  (dedupInts (collectNonNull val (rows.filter pred))).length

/-- Conditional NULL projection `COUNT(DISTINCT CASE WHEN pred(r) THEN val(r) ELSE NULL END)`. -/
def countDistinctCaseWhen {RowT : Type}
    (pred : RowT → Bool) (val : RowT → Option Int) (rows : List RowT) : Nat :=
  (dedupInts (collectNonNull (fun r => if pred r then val r else none) rows)).length

/-- Row-level 3VL predicate matching
`Q(deleted_at__isnull=True) & ~Q(status=removed)` where NULL `status` is retained. -/
def filterDeletedAndNotStatus (removed : String) (deletedAt : Option Int) (status : Option String) :
    Bool :=
  deletedAt.isNone &&
    match status with
    | none => true
    | some s => s != removed

/-- Negated compound HAVING predicate matching `.exclude(Q(total__gt=0) & Q(kept=0))`. -/
def havingNotTotalGt0AndKeptEq0 (total kept : Nat) : Bool :=
  !(decide (total > 0) && decide (kept = 0))

end Stochelo.Wave8QueryExt
