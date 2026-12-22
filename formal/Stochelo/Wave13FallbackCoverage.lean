import Stochelo.Semantics

namespace Stochelo.Wave13FallbackCoverage

/-!
# Wave 13 Fallback Coverage Specifications (`Wave13FallbackCoverage.lean`)

Executable formal models for Wave 13 Branch 2:
1. Split multi-valued join relational semantics across chained non-sticky
   `filter()` calls vs single/sticky `filter()` calls, M2M 2-hop splits,
   MV -> FK chain splits, alias retirement (`<key>#n`) preserving Django's
   `reuse_aliases[-1]` latest-alias invariant, independent per-alias
   INNER / LEFT OUTER join promotion, and antijoin `NOT EXISTS` composition.
2. `UUID` / `Coalesce` / rich-scalar (`date`, `datetime`, `time`, `duration`,
   `decimal`) annotation filter 3VL evaluation and Django 6.0.11 validation
   guard parity.
3. `SELECT FOR [NO KEY] UPDATE OF` resolution on projected `values()` /
   `values_list()` and `exists()` queries matching Django 6.0.11
   `get_select_for_update_of_arguments()` and PostgreSQL outer-join locking
   constraints.
-/

/-! ### Part 1: Split Multi-Valued Joins and Alias Retirement -/

structure ParentRow where
  id : Nat
  deriving DecidableEq, Repr

structure ChildRow where
  id : Nat
  parentId : Nat
  categoryId : Option Nat
  tag : Nat
  score : Nat
  deriving DecidableEq, Repr

structure ThroughRow where
  parentId : Nat
  targetId : Nat
  deriving DecidableEq, Repr

structure TargetRow where
  id : Nat
  label : Nat
  deriving DecidableEq, Repr

structure CategoryRow where
  id : Nat
  code : Nat
  deriving DecidableEq, Repr

/-- Single or sticky `filter(A, B)` binds both predicates to the same child row. -/
def evalSingleFilter
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB : ChildRow → Bool) : Bool :=
  children.any (fun r => r.parentId == p.id && predA r && predB r)

/-- Chained non-sticky `filter(A).filter(B)` binds each filter to an independent child row. -/
def evalSplitFilter
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB : ChildRow → Bool) : Bool :=
  children.any (fun r1 => r1.parentId == p.id && predA r1) &&
    children.any (fun r2 => r2.parentId == p.id && predB r2)

/-- Three-way chained non-sticky `filter(A).filter(B).filter(C)`. -/
def evalSplit3Filter
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB predC : ChildRow → Bool) : Bool :=
  evalSplitFilter p children predA predB &&
    children.any (fun r3 => r3.parentId == p.id && predC r3)

/-- Single M2M filter `filter(tags__label=x, tags__label=y)` on one through+target pair. -/
def evalSingleM2M
    (p : ParentRow)
    (throughs : List ThroughRow)
    (targets : List TargetRow)
    (predA predB : TargetRow → Bool) : Bool :=
  throughs.any (fun th =>
    th.parentId == p.id &&
      targets.any (fun tg => tg.id == th.targetId && predA tg && predB tg))

/-- Split M2M filter `filter(tags__label=x).filter(tags__label=y)` across two pairs. -/
def evalSplitM2M
    (p : ParentRow)
    (throughs : List ThroughRow)
    (targets : List TargetRow)
    (predA predB : TargetRow → Bool) : Bool :=
  throughs.any (fun th1 =>
    th1.parentId == p.id &&
      targets.any (fun tg1 => tg1.id == th1.targetId && predA tg1)) &&
    throughs.any (fun th2 =>
      th2.parentId == p.id &&
        targets.any (fun tg2 => tg2.id == th2.targetId && predB tg2))

/-- Single MV -> FK chain filter `filter(items__category__code=c1, items__category__code=c2)`. -/
def evalSingleMvFk
    (p : ParentRow)
    (children : List ChildRow)
    (cats : List CategoryRow)
    (predA predB : CategoryRow → Bool) : Bool :=
  children.any (fun ch =>
    ch.parentId == p.id &&
      cats.any (fun cat => ch.categoryId == some cat.id && predA cat && predB cat))

/-- Split MV -> FK chain filter `filter(items__category__code=c1).filter(items__category__code=c2)`. -/
def evalSplitMvFk
    (p : ParentRow)
    (children : List ChildRow)
    (cats : List CategoryRow)
    (predA predB : CategoryRow → Bool) : Bool :=
  children.any (fun ch1 =>
    ch1.parentId == p.id &&
      cats.any (fun cat1 => ch1.categoryId == some cat1.id && predA cat1)) &&
    children.any (fun ch2 =>
      ch2.parentId == p.id &&
        cats.any (fun cat2 => ch2.categoryId == some cat2.id && predB cat2))

/-- Split positive filters composed with an antijoin `exclude(C)` (`NOT EXISTS`). -/
def evalSplitWithExclude
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB predExcl : ChildRow → Bool) : Bool :=
  evalSplitFilter p children predA predB &&
    !(children.any (fun r3 => r3.parentId == p.id && predExcl r3))

/-- Join-key suffixing model for alias retirement (`<base>#<gen>`). -/
structure JoinKey where
  base : String
  gen : Nat
  deriving DecidableEq, Repr

def canonicalKey (base : String) : JoinKey :=
  { base := base, gen := 0 }

def maxGenForBase (keys : List JoinKey) (base : String) : Nat :=
  keys.foldl (fun acc k => if k.base == base then max acc k.gen else acc) 0

def allocateRetiredKey (existing : List JoinKey) (base : String) : JoinKey :=
  { base := base, gen := maxGenForBase existing base + 1 }

/-- Retire the canonical key for `base` (gen 0) to a fresh positive generation,
    freeing gen 0 for the incoming filter join. -/
def retireCanonical (existing : List JoinKey) (base : String) : List JoinKey :=
  let retired := allocateRetiredKey existing base
  existing.map (fun k => if k == canonicalKey base then retired else k)

inductive SplitJoinKind where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

/-- Per-alias join promotion from nullable FK + strictness of predicates targeting that alias. -/
def resolveSplitJoinKind (nullable : Bool) (aliasStrict : Bool) : SplitJoinKind :=
  if aliasStrict || !nullable then .inner else .leftOuter

/-! ### Part 2: UUID / Coalesce / Rich-Scalar Annotation Filter 3VL Soundness -/

abbrev UuidVal := Nat

inductive UuidInput where
  | uuidObj (u : UuidVal)
  | validHex (u : UuidVal)
  | invalidStr (raw : String)
  | otherVal
  deriving DecidableEq, Repr

/-- Exact Django 6.0.11 UUID lookup preparation guard: accepts `uuid.UUID` or valid hex string,
    rejects invalid strings and non-UUID objects so Django raises `ValidationError`. -/
def prepUuidValue : UuidInput → Option UuidVal
  | .uuidObj u => some u
  | .validHex u => some u
  | .invalidStr _ => none
  | .otherVal => none

/-- Two-argument `Coalesce(primary, fallback)` over nullable UUID values. -/
def evalCoalesce (primary fallback : Option UuidVal) : Option UuidVal :=
  match primary with
  | some u => some u
  | none => fallback

inductive UuidLookupOp where
  | exact (rhs : UuidVal)
  | gt (rhs : UuidVal)
  | gte (rhs : UuidVal)
  | lt (rhs : UuidVal)
  | lte (rhs : UuidVal)
  | isNull (expectNull : Bool)
  | inList (vals : List (Option UuidVal))
  | range (lo hi : UuidVal)
  deriving DecidableEq, Repr

def evalUuidInList (lhs : Option UuidVal) (vals : List (Option UuidVal)) : TriBool :=
  let nonNulls := vals.filterMap id
  match nonNulls with
  | [] => .f
  | _ =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (nonNulls.any (fun v => v == u))

def evalUuidAnnFilter (lhs : Option UuidVal) (op : UuidLookupOp) : TriBool :=
  match op with
  | .exact rhs =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (u == rhs)
  | .gt rhs =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (decide (u > rhs))
  | .gte rhs =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (decide (u ≥ rhs))
  | .lt rhs =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (decide (u < rhs))
  | .lte rhs =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (decide (u ≤ rhs))
  | .isNull expectNull =>
    match lhs with
    | none => TriBool.ofBool expectNull
    | some _ => TriBool.ofBool (!expectNull)
  | .inList vals => evalUuidInList lhs vals
  | .range lo hi =>
    match lhs with
    | none => .u
    | some u => TriBool.ofBool (decide (lo ≤ u ∧ u ≤ hi))

inductive DatetimeTzState where
  | naive
  | aware
  deriving DecidableEq, Repr

/-- `USE_TZ` parity guard for `DateTimeField` annotation lookup preparation. -/
def prepDatetimeAllowed (useTz : Bool) (tzState : DatetimeTzState) : Bool :=
  match useTz, tzState with
  | true, .aware => true
  | false, .naive => true
  | _, _ => false

/-! ### Part 3: `FOR UPDATE OF` Lock Soundness on Projected `values()` / `values_list()` -/

inductive IterableKind where
  | model
  | values
  | valuesList
  | flatValuesList
  | namedValuesList
  | custom
  deriving DecidableEq, Repr

def isValuesIterable : IterableKind → Bool
  | .values => true
  | .valuesList => true
  | .flatValuesList => true
  | .namedValuesList => true
  | _ => false

inductive SelectItemKind where
  | localBaseCol
  | joinedCol (joinKey : String)
  | exprOrAgg
  deriving DecidableEq, Repr

structure ForUpdateQuery where
  iterable : IterableKind
  isMti : Bool
  forExists : Bool
  hasGroupBy : Bool
  isDistinct : Bool
  hasDistinctOn : Bool
  selectRelated : List String
  selectItems : List SelectItemKind
  ofTargets : List String
  deriving DecidableEq, Repr

inductive ForUpdateResolution where
  | ok (lockedKeys : List (Option String))
  | fieldError (invalidNames : List String)
  | fallback
  deriving DecidableEq, Repr

/-- Exact specification of `_resolve_for_update_exec` matching Django 6.0.11
    `get_select_for_update_of_arguments()` semantics. -/
def resolveForUpdate (q : ForUpdateQuery) : ForUpdateResolution :=
  if q.hasGroupBy || q.isDistinct || q.hasDistinctOn then
    .fallback
  else if q.ofTargets.isEmpty then
    .ok []
  else if q.forExists then
    .ok []
  else if q.iterable == .model then
    let invalid := q.ofTargets.filter (fun n => n != "self" && !(q.selectRelated.contains n))
    if !invalid.isEmpty then
      .fallback
    else
      .ok (q.ofTargets.map (fun n => if n == "self" then none else some n))
  else if isValuesIterable q.iterable then
    if q.isMti then
      .fallback
    else
      let hasAnyCol := q.selectItems.any (fun item =>
        match item with
        | .localBaseCol => true
        | .joinedCol _ => true
        | .exprOrAgg => false)
      if !hasAnyCol then
        .ok []
      else
        let invalid := q.ofTargets.filter (fun n => n != "self")
        if !invalid.isEmpty then
          .fieldError invalid
        else
          let hasSelfCol := q.selectItems.any (fun item => item == .localBaseCol)
          if hasSelfCol then
            .ok (q.ofTargets.map (fun _ => none))
          else
            .ok []
  else
    .fallback

/-- PostgreSQL outer-join lock safety: `FOR [NO KEY] UPDATE` with empty `OF` locks
    all referenced tables (rejecting any `LEFT OUTER JOIN`), while `OF` locks only
    the listed aliases (safe whenever no listed alias is a `LEFT OUTER JOIN`). -/
def pgOuterJoinLockSafe (leftOuterAliases : List String) (lockedKeys : List (Option String)) : Bool :=
  match lockedKeys with
  | [] => leftOuterAliases.isEmpty
  | keys =>
    keys.all (fun k =>
      match k with
      | none => true
      | some alias => !(leftOuterAliases.contains alias))

end Stochelo.Wave13FallbackCoverage
