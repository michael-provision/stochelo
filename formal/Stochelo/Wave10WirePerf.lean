import Stochelo.Semantics
import Stochelo.Wave9HotPath

namespace Stochelo

/-!
# Wave 10 Rust & Python Hot-Path Performance Invariants (`Wave10WirePerf.lean`)

Executable specifications for Wave 10 Branch 3:
1. Fused `with_join_and_simple_atom` and `with_joins_and_simple_atoms` equivalence to
   separate `with_join` + `with_filter` calls, including join deduplication idempotence
   and 3-valued NULL logic under `negate = true` on nullable forward FKs.
2. Zero-allocation no-op fast path in `_attach_joins_to_plan` when all required join keys
   and multi-valued flags are already present on the plan.
3. `_MASK_HAS_WINDOW` (bit 64) state-mask soundness guaranteeing that whenever the bit is
   unset, `window_feature_flags()` evaluates to `(false, false, false)` and no annotation
   contains a window expression.
4. Direct `first()` and `last()` `LIMIT 1` compilation equivalence to `order_by` / `reverse`
   composed with `[:1]` on both ordered and unordered unsliced plans.
5. Returning-column wire coercion cache soundness and single-pass `_resolve_wire_params`
   equivalence to two-pass parameter resolution across SQLite and PostgreSQL.
-/

/-! ### 1. Fused Join + Simple Atom Equivalence & 3VL Preservation -/

structure W10JoinEdge where
  joinKey : String
  leftCol : String
  targetTable : String
  rightCol : String
  nullable : Bool
  isMultiValued : Bool
  deriving DecidableEq, Repr

structure W10Plan where
  joins : List W10JoinEdge
  filter : W9FilterAst
  deriving DecidableEq, Repr

def W10Plan.hasJoin (p : W10Plan) (jk : String) : Bool :=
  p.joins.any (fun e => e.joinKey == jk)

def W10Plan.withJoin (p : W10Plan) (edge : W10JoinEdge) : W10Plan :=
  if p.hasJoin edge.joinKey then p
  else { p with joins := p.joins ++ [edge] }

def W10Plan.withSimpleAtom (p : W10Plan) (a : W9Atom) (negate : Bool) : W10Plan :=
  { p with filter := fastFilterSingle p.filter a negate }

def W10Plan.withSimpleAtoms (p : W10Plan) (atoms : List W9Atom) (negate : Bool) : W10Plan :=
  { p with filter := fastFilterMulti p.filter atoms negate }

def W10Plan.withJoinAndSimpleAtom
    (p : W10Plan) (edge : W10JoinEdge) (col : String) (lookup : W9Lookup) (negate : Bool) : W10Plan :=
  let nextJoins := if p.hasJoin edge.joinKey then p.joins else p.joins ++ [edge]
  let atom : W9Atom := { joinKey := some edge.joinKey, col := col, lookup := lookup }
  { joins := nextJoins, filter := attachFilterNode p.filter (.atom atom.canonicalize) negate }

def W10Plan.withJoinsAndSimpleAtoms
    (p : W10Plan) (edges : List W10JoinEdge) (atoms : List W9Atom) (negate : Bool) : W10Plan :=
  let nextJoins := edges.foldl (fun acc e =>
    if acc.any (fun x => x.joinKey == e.joinKey) then acc else acc ++ [e]) p.joins
  let nextFilter :=
    match foldAtomsAnd atoms with
    | none => p.filter
    | some conj => attachFilterNode p.filter conj negate
  { joins := nextJoins, filter := nextFilter }

def W9Lookup.canReturnUnknown : W9Lookup → Bool
  | .isnull _ => false
  | .exact none => false
  | _ => true

def W9Lookup.rejectsNull : W9Lookup → Bool
  | .exact (some _) => true
  | .gt _ => true
  | .gte _ => true
  | .lt _ => true
  | .lte _ => true
  | .isnull false => true
  | .inList vs => !(vs.filterMap id).isEmpty
  | _ => false

/-- Row lookup over a base row paired with an optional joined target row (LEFT JOIN yields `none`). -/
def evalJoinedLookup
    (targetRow : Option (String → Val)) (col : String) (lookup : W9Lookup) : TriBool :=
  let colVal := match targetRow with
    | none => Val.null
    | some r => r col
  evalW9Lookup colVal lookup

/-- SQL evaluation of a negated joined atom with Django's 3VL null guard on nullable/LEFT-joined cols. -/
def evalGuardedNegatedJoinedAtom
    (targetRow : Option (String → Val)) (col : String) (lookup : W9Lookup) : TriBool :=
  let colVal := match targetRow with
    | none => Val.null
    | some r => r col
  let base := evalW9Lookup colVal lookup.toCanonical
  let guarded :=
    if lookup.toCanonical.canReturnUnknown then
      TriBool.and base (TriBool.ofBool (colVal != .null))
    else
      base
  TriBool.not guarded

/-! ### 2. Zero-Allocation `_attach_joins_to_plan` Fast Path -/

structure AttachState where
  plan : W10Plan
  joinKeys : List String
  mvKeys : List String
  deriving DecidableEq, Repr

def addKeyIfMissing (ks : List String) (k : String) : List String :=
  if ks.contains k then ks else ks ++ [k]

def attachJoinsGeneral (st : AttachState) (newJoins : List W10JoinEdge) : AttachState :=
  newJoins.foldl (fun acc edge =>
    let nextMv := if edge.isMultiValued then addKeyIfMissing acc.mvKeys edge.joinKey else acc.mvKeys
    if acc.joinKeys.contains edge.joinKey then
      { acc with mvKeys := nextMv }
    else
      { plan := acc.plan.withJoin edge
        joinKeys := acc.joinKeys ++ [edge.joinKey]
        mvKeys := nextMv }) st

def allJoinsPresent (existingKeys mvKeys : List String) (newJoins : List W10JoinEdge) : Bool :=
  newJoins.all (fun e => existingKeys.contains e.joinKey && (!e.isMultiValued || mvKeys.contains e.joinKey))

def attachJoinsFast (st : AttachState) (newJoins : List W10JoinEdge) : AttachState :=
  if newJoins.isEmpty then st
  else if allJoinsPresent st.joinKeys st.mvKeys newJoins then st
  else attachJoinsGeneral st newJoins

/-! ### 3. `_MASK_HAS_WINDOW` Bitmask Soundness -/

def maskJoins : Nat := 1
def maskFilteredRels : Nat := 2
def maskAnnotations : Nat := 4
def maskStickyFilter : Nat := 8
def maskStickyMv : Nat := 16
def maskOuterRef : Nat := 32
def maskHasWindow : Nat := 64

structure WindowFlags where
  hasWin : Bool
  hasExcl : Bool
  hasBounded : Bool
  deriving DecidableEq, Repr

def WindowFlags.empty : WindowFlags :=
  { hasWin := false, hasExcl := false, hasBounded := false }

def WindowFlags.merge (a b : WindowFlags) : WindowFlags :=
  { hasWin := a.hasWin || b.hasWin
    hasExcl := a.hasExcl || b.hasExcl
    hasBounded := a.hasBounded || b.hasBounded }

structure W10QsState where
  mask : Nat
  planFlags : WindowFlags
  annFlags : WindowFlags
  deriving DecidableEq, Repr

def effectiveWindowFlags (st : W10QsState) : WindowFlags :=
  WindowFlags.merge st.planFlags st.annFlags

def hasWindowBit (mask : Nat) : Bool :=
  (mask &&& maskHasWindow) != 0

def MaskWindowSound (st : W10QsState) : Prop :=
  hasWindowBit st.mask = false → effectiveWindowFlags st = WindowFlags.empty

def checkWindowFlagsAlways (st : W10QsState) : WindowFlags :=
  effectiveWindowFlags st

def checkWindowFlagsGated (st : W10QsState) : WindowFlags :=
  if hasWindowBit st.mask then effectiveWindowFlags st else WindowFlags.empty

def initQsState (isMti : Bool) : W10QsState :=
  { mask := if isMti then maskJoins else 0
    planFlags := WindowFlags.empty
    annFlags := WindowFlags.empty }

def applySimpleFilterOrJoin (st : W10QsState) (addedJoin : Bool) : W10QsState :=
  { st with mask := if addedJoin then st.mask ||| maskJoins else st.mask }

def applyNonWindowAnnotate (st : W10QsState) : W10QsState :=
  { st with mask := st.mask ||| maskAnnotations }

def applyWindowAnnotate (st : W10QsState) (wf : WindowFlags) : W10QsState :=
  { mask := st.mask ||| maskAnnotations ||| maskHasWindow
    planFlags := st.planFlags
    annFlags := WindowFlags.merge st.annFlags wf }

def applyQualify (st : W10QsState) (wf : WindowFlags) : W10QsState :=
  { mask := st.mask ||| maskHasWindow
    planFlags := WindowFlags.merge st.planFlags wf
    annFlags := st.annFlags }

def applySubqueryWithWindow (st : W10QsState) (wf : WindowFlags) : W10QsState :=
  { mask := st.mask ||| maskHasWindow
    planFlags := WindowFlags.merge st.planFlags wf
    annFlags := st.annFlags }

def cloneW10QsState (st : W10QsState) : W10QsState :=
  { st with mask := st.mask ^^^ (st.mask &&& (maskStickyFilter ||| maskStickyMv)) }

/-! ### 4. Direct `first()` and `last()` `LIMIT 1` Compilation Equivalence -/

structure W10OrderTerm where
  joinKey : Option String
  col : String
  descending : Bool
  deriving DecidableEq, Repr

structure W10Slice where
  start : Nat
  stop : Option Nat
  deriving DecidableEq, Repr

def W10Slice.empty : W10Slice := { start := 0, stop := none }

def W10Slice.isSliced (s : W10Slice) : Bool :=
  s.start > 0 || s.stop.isSome

def W10Slice.compose (outer inner : W10Slice) : W10Slice :=
  let newStart := match outer.stop with
    | some oStop => Nat.min oStop (outer.start + inner.start)
    | none => outer.start + inner.start
  let newStop := match outer.stop, inner.stop with
    | some oStop, some iStop => some (Nat.min oStop (outer.start + iStop))
    | some oStop, none => some oStop
    | none, some iStop => some (outer.start + iStop)
    | none, none => none
  { start := newStart, stop := newStop }

structure W10OrderSlicePlan where
  defaultOrdering : List W10OrderTerm
  explicitOrdering : List W10OrderTerm
  orderExplicit : Bool
  reversed : Bool
  slice : W10Slice
  pkCol : Option String × String
  deriving DecidableEq, Repr

def W10OrderSlicePlan.effectiveOrdering (p : W10OrderSlicePlan) : List W10OrderTerm :=
  if p.orderExplicit then p.explicitOrdering else p.defaultOrdering

def W10OrderSlicePlan.isOrdered (p : W10OrderSlicePlan) : Bool :=
  !p.effectiveOrdering.isEmpty

def W10OrderSlicePlan.withOrderBy (p : W10OrderSlicePlan) (terms : List W10OrderTerm) : W10OrderSlicePlan :=
  { p with explicitOrdering := terms, orderExplicit := true, reversed := false }

def W10OrderSlicePlan.withReversed (p : W10OrderSlicePlan) : W10OrderSlicePlan :=
  if p.isOrdered then
    { p with reversed := !p.reversed }
  else
    { p with
      explicitOrdering := [{ joinKey := p.pkCol.1, col := p.pkCol.2, descending := false }]
      orderExplicit := true
      reversed := !p.reversed }

def W10OrderSlicePlan.withSlice (p : W10OrderSlicePlan) (inner : W10Slice) : W10OrderSlicePlan :=
  { p with slice := p.slice.compose inner }

structure CompiledOrderSlice where
  ordering : List W10OrderTerm
  reversed : Bool
  slice : W10Slice
  deriving DecidableEq, Repr

def compileOrderSlice (p : W10OrderSlicePlan) : CompiledOrderSlice :=
  { ordering := p.effectiveOrdering, reversed := p.reversed, slice := p.slice }

def firstGeneral (p : W10OrderSlicePlan) : CompiledOrderSlice :=
  let orderedPlan :=
    if p.isOrdered then p
    else p.withOrderBy [{ joinKey := p.pkCol.1, col := p.pkCol.2, descending := false }]
  compileOrderSlice (orderedPlan.withSlice { start := 0, stop := some 1 })

def lastGeneral (p : W10OrderSlicePlan) : CompiledOrderSlice :=
  let orderedPlan :=
    if p.isOrdered then p.withReversed
    else p.withOrderBy [{ joinKey := p.pkCol.1, col := p.pkCol.2, descending := true }]
  compileOrderSlice (orderedPlan.withSlice { start := 0, stop := some 1 })

def compileSelectLimitOne
    (p : W10OrderSlicePlan)
    (orderPk : Option W10OrderTerm)
    (reverseExisting : Bool) : CompiledOrderSlice :=
  let (effOrd, effRev) :=
    match orderPk with
    | some pkTerm => ([pkTerm], false)
    | none => (p.effectiveOrdering, if reverseExisting then !p.reversed else p.reversed)
  { ordering := effOrd
    reversed := effRev
    slice := p.slice.compose { start := 0, stop := some 1 } }

def firstDirect (p : W10OrderSlicePlan) : CompiledOrderSlice :=
  if p.isOrdered then
    compileSelectLimitOne p none false
  else
    compileSelectLimitOne p (some { joinKey := p.pkCol.1, col := p.pkCol.2, descending := false }) false

def lastDirect (p : W10OrderSlicePlan) : CompiledOrderSlice :=
  if p.isOrdered then
    compileSelectLimitOne p none true
  else
    compileSelectLimitOne p (some { joinKey := p.pkCol.1, col := p.pkCol.2, descending := true }) false

/-! ### 5. Returning-Coercion Cache & Single-Pass `_resolve_wire_params` -/

inductive WireVendor where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

structure ReturningCacheKey where
  alias : String
  vendor : WireVendor
  opsVer : Nat
  tzKey : Option Nat
  retAttnames : List String
  deriving DecidableEq, Repr

structure ReturningCoercionMeta where
  tags : List Nat
  hasCustomConverters : Bool
  deriving DecidableEq, Repr

abbrev ReturningCache := List (ReturningCacheKey × Option ReturningCoercionMeta)

def ReturningCacheSound
    (computeFresh : ReturningCacheKey → Option ReturningCoercionMeta)
    (cache : ReturningCache) : Prop :=
  ∀ p ∈ cache, p.2 = computeFresh p.1

def lookupReturningCache
    (cache : ReturningCache) (key : ReturningCacheKey) : Option (Option ReturningCoercionMeta) :=
  (cache.find? (fun p => p.1 == key)).map Prod.snd

def getOrComputeReturning
    (computeFresh : ReturningCacheKey → Option ReturningCoercionMeta)
    (cache : ReturningCache)
    (key : ReturningCacheKey) : Option ReturningCoercionMeta × ReturningCache :=
  match lookupReturningCache cache key with
  | some hit => (hit, cache)
  | none =>
    let fresh := computeFresh key
    (fresh, (key, fresh) :: cache)

inductive WireParamItem where
  | primInt (n : Int)
  | primStr (s : String)
  | primBool (b : Bool)
  | primNull
  | primBytes (len : Nat)
  | uuidVal (s : String)
  | dateVal (d : Nat)
  | awareDatetime (ts : Int)
  | naiveDatetime (ts : Int)
  | listVal (elems : List WireParamItem)
  | deferredPrep (resolved : WireParamItem)
  deriving Repr

def resolveW10DbParamItem : WireParamItem → WireParamItem
  | .deferredPrep r => r
  | other => other

def resolveW10DbParams (ps : List WireParamItem) : List WireParamItem :=
  ps.map resolveW10DbParamItem

def isSqliteFastItem : WireParamItem → Bool
  | .primInt _ | .primStr _ | .primBool _ | .primNull | .primBytes _ => true
  | _ => false

def isPgFastItem : WireParamItem → Bool
  | .primInt _ | .primStr _ | .primBool _ | .primNull | .primBytes _
  | .uuidVal _ | .dateVal _ | .awareDatetime _ => true
  | _ => false

def isListItem : WireParamItem → Bool
  | .listVal _ => true
  | _ => false

def isNaiveDtOrContainsNaiveDt : WireParamItem → Bool
  | .naiveDatetime _ => true
  | .listVal elems => elems.any (fun e => match e with | .naiveDatetime _ => true | _ => false)
  | _ => false

def resolveWireParamsTwoPass
    (vendor : WireVendor) (useTz pgTzIsUtc : Bool)
    (ps : List WireParamItem) : Option (List WireParamItem) :=
  if ps.isEmpty then some ps
  else
    let resolved := resolveW10DbParams ps
    match vendor with
    | .sqlite =>
      if resolved.any isListItem then none else some resolved
    | .postgres =>
      let checkNaive := (!useTz && !pgTzIsUtc) || useTz
      if checkNaive && resolved.any isNaiveDtOrContainsNaiveDt then none else some resolved

def resolveWireParamsSinglePass
    (vendor : WireVendor) (useTz pgTzIsUtc : Bool)
    (ps : List WireParamItem) : Option (List WireParamItem) :=
  if ps.isEmpty then some ps
  else
    match vendor with
    | .sqlite =>
      if ps.all isSqliteFastItem then some ps
      else resolveWireParamsTwoPass .sqlite useTz pgTzIsUtc ps
    | .postgres =>
      if ps.all isPgFastItem then some ps
      else resolveWireParamsTwoPass .postgres useTz pgTzIsUtc ps

end Stochelo
