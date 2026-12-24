import Stochelo.Semantics

namespace Stochelo.QueryProxyBitwiseUnion

/-!
# Query Proxy, Bitwise & Union Specifications (`QueryProxyBitwiseUnion.lean`)

Executable formal models:
1. Non-poisoning read-only `qs.query` inspection via a tracked shadow
   `sql.Query` with setter/mutator hooks and structural container fingerprint
   validation.
2. Native QuerySet bitwise combinators (`&`, `|`, `^`): algebraic filter
   identities, 3-valued `XOR` `CASE WHEN` parity with Django 6.0.11, `OR` join
   promotion from `INNER JOIN` to `LEFT OUTER JOIN`, and `&` multi-valued join
   splitting.
3. Combinator subqueries (`UNION`, `UNION ALL`, `INTERSECT`, `EXCEPT`) on the
   RHS of `__in`: set-membership equivalence, deduplication invariance, static
   empty short-circuiting, and 3-valued `NOT IN` NULL-guard soundness.
-/

/-! ### Part 1: Tracked `.query` Shadow Soundness -/

abbrev PlanId := Nat
abbrev QueryFp := Nat

structure ShadowState where
  snapshotFp : QueryFp
  currentFp : QueryFp
  attached : Bool
  deriving DecidableEq, Repr

structure QuerySetState where
  nativePlan : Option PlanId
  shadow : Option ShadowState
  stockFp : QueryFp
  deriving DecidableEq, Repr

inductive ShadowOp where
  | readOnly
  | setattr (newFp : QueryFp)
  | mutator (newFp : QueryFp)
  | containerMutate (newFp : QueryFp)
  | cloneShadow
  deriving DecidableEq, Repr

/-- Materialize a tracked shadow from a native plan without invalidating it. -/
def openTrackedShadow (qs : QuerySetState) : QuerySetState :=
  match qs.shadow with
  | some _ => qs
  | none =>
    match qs.nativePlan with
    | some _ =>
      { qs with
        shadow := some { snapshotFp := qs.stockFp, currentFp := qs.stockFp, attached := true } }
    | none => qs

/-- Invalidate the owning QuerySet's native plan and detach the shadow. -/
def invalidateShadow (_qs : QuerySetState) (newFp : QueryFp) : QuerySetState :=
  { nativePlan := none
    shadow := some { snapshotFp := newFp, currentFp := newFp, attached := false }
    stockFp := newFp }

/-- Apply an operation on `qs.query` under tracked-shadow instrumentation. -/
def applyShadowOp (qs : QuerySetState) (op : ShadowOp) : QuerySetState :=
  let qs1 := openTrackedShadow qs
  match op with
  | .readOnly => qs1
  | .cloneShadow => qs1
  | .setattr newFp => invalidateShadow qs1 newFp
  | .mutator newFp => invalidateShadow qs1 newFp
  | .containerMutate newFp =>
    match qs1.shadow with
    | some sh =>
      { qs1 with
        shadow := some { sh with currentFp := newFp }
        stockFp := newFp }
    | none => { qs1 with stockFp := newFp }

/-- Pre-execution fingerprint check: drops native plan if container drifted. -/
def validateBeforeExec (qs : QuerySetState) : QuerySetState :=
  match qs.shadow with
  | none => qs
  | some sh =>
    if sh.attached && sh.currentFp == sh.snapshotFp then
      qs
    else
      { qs with
        nativePlan := none
        shadow := some { sh with attached := false } }

/-- Execute a QuerySet given an oracle mapping plan / stock query to results. -/
def execTracked (evalNative : PlanId → Nat) (evalStock : QueryFp → Nat) (qs : QuerySetState) : Nat :=
  let checked := validateBeforeExec qs
  match checked.nativePlan with
  | some p => evalNative p
  | none => evalStock checked.stockFp

/-- Invariant linking a valid native plan to stock query equivalence. -/
def NativeAligned (evalNative : PlanId → Nat) (evalStock : QueryFp → Nat) (qs : QuerySetState) : Prop :=
  (qs.shadow = none → ∀ p, qs.nativePlan = some p → evalNative p = evalStock qs.stockFp) ∧
  (∀ sh, qs.shadow = some sh → sh.attached = true → sh.currentFp = qs.stockFp) ∧
  (∀ sh p, qs.shadow = some sh → qs.nativePlan = some p → sh.attached = true → evalNative p = evalStock sh.snapshotFp)

/-! ### Part 2: Bitwise Combinators (`&`, `|`, `^`) and Join Promotion -/

inductive BitFilter (Row : Type) where
  | all
  | empty
  | pred (f : Row → TriBool)
  | fAnd (l r : BitFilter Row)
  | fOr (l r : BitFilter Row)
  | fXor (l r : BitFilter Row)

def evalXorCase (a b : TriBool) : Bool :=
  let cA : Nat := if a == .t then 1 else 0
  let cB : Nat := if b == .t then 1 else 0
  (a == .t || b == .t) && (cA + cB == 1)

/-- Naive 3-valued `(a AND NOT b) OR (NOT a AND b)` for comparison. -/
def evalNaive3vlXor (a b : TriBool) : TriBool :=
  TriBool.or (TriBool.and a (TriBool.not b)) (TriBool.and (TriBool.not a) b)

def evalBitFilter {Row : Type} (row : Row) : BitFilter Row → TriBool
  | .all => .t
  | .empty => .f
  | .pred f => f row
  | .fAnd l r => TriBool.and (evalBitFilter row l) (evalBitFilter row r)
  | .fOr l r => TriBool.or (evalBitFilter row l) (evalBitFilter row r)
  | .fXor l r => TriBool.ofBool (evalXorCase (evalBitFilter row l) (evalBitFilter row r))

def combineAnd {Row : Type} : BitFilter Row → BitFilter Row → BitFilter Row
  | .empty, _ => .empty
  | _, .empty => .empty
  | .all, r => r
  | l, .all => l
  | l, r => .fAnd l r

def combineOr {Row : Type} : BitFilter Row → BitFilter Row → BitFilter Row
  | .all, _ => .all
  | _, .all => .all
  | .empty, r => r
  | l, .empty => l
  | l, r => .fOr l r

def combineXor {Row : Type} : BitFilter Row → BitFilter Row → BitFilter Row
  | .empty, r => r
  | l, .empty => l
  | .all, .all => .empty
  | l, r => .fXor l r

inductive JoinMode where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

/-- Join promotion rule for `OR`: INNER only if INNER on both branches, else LEFT OUTER. -/
def promoteOrJoin (lhsInner rhsInner : Bool) : JoinMode :=
  if lhsInner && rhsInner then .inner else .leftOuter

structure BaseRow where
  id : Nat
  flag : Bool
  deriving DecidableEq, Repr

structure ChildRow where
  parentId : Nat
  code : Nat
  deriving DecidableEq, Repr

/-- Evaluate a base row joined to children under `INNER` vs `LEFT OUTER` with an `OR` predicate
    `childPred(child) OR basePred(base)`. -/
def evalJoinedOr
    (mode : JoinMode)
    (b : BaseRow)
    (children : List ChildRow)
    (childPred : ChildRow → Bool)
    (basePred : BaseRow → Bool) : Bool :=
  let matching := children.filter (fun c => c.parentId == b.id)
  match mode with
  | .inner => matching.any (fun c => childPred c || basePred b)
  | .leftOuter =>
    match matching with
    | [] => basePred b
    | cs => cs.any (fun c => childPred c || basePred b)

/-- Evaluate a base row when BOTH branches of `OR` strictly filter the child table. -/
def evalJoinedOrBothStrict
    (mode : JoinMode)
    (b : BaseRow)
    (children : List ChildRow)
    (childPred1 childPred2 : ChildRow → Bool) : Bool :=
  let matching := children.filter (fun c => c.parentId == b.id)
  match mode with
  | .inner => matching.any (fun c => childPred1 c || childPred2 c)
  | .leftOuter =>
    match matching with
    | [] => false
    | cs => cs.any (fun c => childPred1 c || childPred2 c)

/-- Evaluate `&` over a multi-valued relation with split aliases vs shared alias. -/
def evalAndMvSplit
    (b : BaseRow)
    (children : List ChildRow)
    (p1 p2 : ChildRow → Bool) : Bool :=
  children.any (fun c1 => c1.parentId == b.id && p1 c1) &&
    children.any (fun c2 => c2.parentId == b.id && p2 c2)

def evalAndMvShared
    (b : BaseRow)
    (children : List ChildRow)
    (p1 p2 : ChildRow → Bool) : Bool :=
  children.any (fun c => c.parentId == b.id && p1 c && p2 c)

/-! ### Part 3: Combinator Subqueries in `__in` and `NOT IN` 3VL Soundness -/

inductive CombOp where
  | union
  | unionAll
  | intersect
  | except
  deriving DecidableEq, Repr

def dedupOptNat : List (Option Nat) → List (Option Nat)
  | [] => []
  | x :: xs =>
    let rest := dedupOptNat xs
    if rest.contains x then rest else x :: rest

def evalCombRows (op : CombOp) (q1 q2 : List (Option Nat)) : List (Option Nat) :=
  match op with
  | .union => dedupOptNat (q1 ++ q2)
  | .unionAll => q1 ++ q2
  | .intersect => dedupOptNat (q1.filter (fun x => q2.contains x))
  | .except => dedupOptNat (q1.filter (fun x => !(q2.contains x)))

/-- SQL 3-valued `lhs IN (rhs)` semantics over nullable values. -/
def evalIn3vl (lhs : Option Nat) (rhs : List (Option Nat)) : TriBool :=
  match rhs with
  | [] => .f
  | _ =>
    match lhs with
    | none => .u
    | some x =>
      if rhs.contains (some x) then
        .t
      else if rhs.contains none then
        .u
      else
        .f

/-- Django's guarded `NOT (lhs IN rhs AND lhs IS NOT NULL)` used for `exclude(col__in=subq)`. -/
def evalNegatedInGuarded (lhs : Option Nat) (rhs : List (Option Nat)) : Bool :=
  match rhs with
  | [] => true
  | _ =>
    let inRes := evalIn3vl lhs rhs
    let notNullRes : TriBool := match lhs with | none => .f | some _ => .t
    TriBool.not (TriBool.and inRes notNullRes) == .t

/-- Static emptiness decision for binary combinators. -/
def isStaticallyEmptyComb (op : CombOp) (e1 e2 : Bool) : Bool :=
  match op with
  | .union | .unionAll => e1 && e2
  | .intersect => e1 || e2
  | .except => e1

end Stochelo.QueryProxyBitwiseUnion
