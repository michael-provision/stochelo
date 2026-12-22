import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 12 Fast Filter Extensions (`Wave12FastFilterExt.lean`)

Executable specifications for Wave 12 Branch 1 (`src/fast_filter.rs`, `python/stochelo/patch.py`,
`python/stochelo/bridge.py`, `python/stochelo/schema.py`):
1. Reverse-FK, reverse-O2O, and M2M 2-hop join path soundness, parent-before-child ordering,
   distinctness of through/target keys, and strict vs non-strict `isnull` join-kind promotion.
2. Multi-valued join structural signature overlap detection (reflexive, symmetric, prefix, and
   M2M-through vs reverse-FK same-table collision), disjoint MV filter commutativity, and
   overlapping / negated MV fallback safety (including `for_join_on` for filtered aggregates).
3. `InSubquery` and `Exists` / `~Exists` empty-result-set 3VL short-circuit preservation and
   negated `NOT IN` NULL-guard soundness.
4. `F()` and `OuterRef()` scalar comparison 3VL null guards, value-kind comparability, and
   `OuterCol` depth-1 binding soundness.
5. `_flush_deferred_filter` equivalence & idempotence, plus annotated queryset fast-path
   eligibility and `HAVING`/`QUALIFY`/annotation-shadowing fallback safety.
-/

/-! ### 1. Reverse-FK, Reverse-O2O, and M2M 2-Hop Join Paths -/

inductive W12HopSpec where
  | forwardFk (seg leftCol table rightCol : String) (nullable : Bool)
  | reverseFk (seg leftCol table rightCol : String) (isOneToOne : Bool)
  | m2m (seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol : String)
  deriving DecidableEq, Repr

structure W12JoinEdge where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  nullable : Bool
  isMultiValued : Bool
  deriving DecidableEq, Repr

inductive W12JoinKind where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

def w12AppendKey (curKey : Option String) (seg : String) : String :=
  match curKey with
  | none => seg
  | some p => p ++ "__" ++ seg

def w12ThroughKey (jk : String) : String :=
  jk ++ "__through"

def expandW12Hop (curKey : Option String) : W12HopSpec → List W12JoinEdge × String
  | .forwardFk seg leftCol table rightCol nullable =>
    let nk := w12AppendKey curKey seg
    ([{ joinKey := nk, parentJoinKey := curKey, leftCol := leftCol,
        targetTable := table, rightCol := rightCol, nullable := nullable,
        isMultiValued := false }], nk)
  | .reverseFk seg leftCol table rightCol isOneToOne =>
    let nk := w12AppendKey curKey seg
    ([{ joinKey := nk, parentJoinKey := curKey, leftCol := leftCol,
        targetTable := table, rightCol := rightCol, nullable := true,
        isMultiValued := !isOneToOne }], nk)
  | .m2m seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol =>
    let nk := w12AppendKey curKey seg
    let tk := w12ThroughKey nk
    ([ { joinKey := tk, parentJoinKey := curKey, leftCol := leftCol,
         targetTable := throughTable, rightCol := throughLeftCol, nullable := true,
         isMultiValued := true },
       { joinKey := nk, parentJoinKey := some tk, leftCol := throughRightCol,
         targetTable := targetTable, rightCol := targetPkCol, nullable := true,
         isMultiValued := false } ], nk)

def expandW12ChainAux (curKey : Option String) : List W12HopSpec → List W12JoinEdge
  | [] => []
  | h :: rest =>
    let (edges, nextKey) := expandW12Hop curKey h
    edges ++ expandW12ChainAux (some nextKey) rest

def expandW12Chain (hops : List W12HopSpec) : List W12JoinEdge :=
  expandW12ChainAux none hops

def W12ParentBeforeChildFrom (seen : List String) : List W12JoinEdge → Prop
  | [] => True
  | e :: rest =>
    (match e.parentJoinKey with
     | none => True
     | some p => p ∈ seen) ∧
    W12ParentBeforeChildFrom (e.joinKey :: seen) rest

def W12ValidJoinOrder (edges : List W12JoinEdge) : Prop :=
  W12ParentBeforeChildFrom [] edges

/-- Join-kind resolution for an M2M 2-hop pair `(through, target)` given leaf strictness
    (`isnull=False` / `exact non-null` / `inSubquery` -> `leafStrict = true`;
    `isnull=True` -> `leafStrict = false`). -/
def resolveM2mPairKinds (leafStrict : Bool) : W12JoinKind × W12JoinKind :=
  if leafStrict then (.inner, .inner) else (.leftOuter, .leftOuter)

/-! ### 2. Multi-Valued Structural Overlap, Disjoint Commutativity, and Fallback Safety -/

structure W12MvSig where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  deriving DecidableEq, Repr

def w12IsKeyPrefix (prefixKey fullKey : String) : Bool :=
  (prefixKey ++ "__").isPrefixOf fullKey

def w12MvPairOverlaps (a b : W12MvSig) : Bool :=
  a.joinKey == b.joinKey ||
  w12IsKeyPrefix a.joinKey b.joinKey ||
  w12IsKeyPrefix b.joinKey a.joinKey ||
  (a.parentJoinKey == b.parentJoinKey &&
   a.leftCol == b.leftCol &&
   a.targetTable == b.targetTable &&
   a.rightCol == b.rightCol)

def w12MvSigOverlapsList (cand : W12MvSig) (existing : List W12MvSig) : Bool :=
  existing.any (fun e => w12MvPairOverlaps cand e)

/-- Models `FilterBuildCtx::check_mv_hop_allowed` in `src/fast_filter.rs`. -/
def w12CheckMvHopAllowed
    (cand : W12MvSig)
    (existing : List W12MvSig)
    (allowMv : Bool)
    (forJoinOn : Bool)
    (underNegation : Bool) : Bool :=
  if !allowMv then false
  else if !forJoinOn && underNegation then false
  else if !forJoinOn && w12MvSigOverlapsList cand existing then false
  else true

def filterDisjointMvSeq {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  (rows.filter (fun b => (rel1 b).any p1)).filter (fun b => (rel2 b).any p2)

def filterDisjointMvCombined {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  rows.filter (fun b => (rel1 b).any p1 && (rel2 b).any p2)

/-! ### 3. `InSubquery` and `Exists` 3VL Semantics -/

def evalW12InSubquery (colVal : Val) (subqVals : List Val) : TriBool :=
  if subqVals.isEmpty then .f
  else
    subqVals.foldl (fun acc v => TriBool.or acc (Val.sqlEq colVal v)) .f

def evalW12InSubqueryGuarded
    (colVal : Val) (subqVals : List Val) (underNegation : Bool) : TriBool :=
  if subqVals.isEmpty then .f
  else
    let base := evalW12InSubquery colVal subqVals
    if underNegation then
      TriBool.and base (TriBool.ofBool (colVal != .null))
    else
      base

def evalW12Exists {α : Type} (rows : List α) : TriBool :=
  TriBool.ofBool (!rows.isEmpty)

def evalW12NegExists {α : Type} (rows : List α) : TriBool :=
  TriBool.not (evalW12Exists rows)

/-! ### 4. Value-Kind Comparability, `F()`/`OuterRef` 3VL Null Guards, and `OuterCol` Binding -/

inductive W12ValKind where
  | other
  | int
  | float
  | decimal
  | str
  | bool
  | date
  | datetime
  | time
  | uuid
  deriving DecidableEq, Repr

def w12KindsComparable (a b : W12ValKind) : Bool :=
  match a, b with
  | .other, _ => false
  | _, .other => false
  | .int, .float => true
  | .float, .int => true
  | x, y => x == y

inductive W12CmpOp where
  | eq | gt | gte | lt | lte
  deriving DecidableEq, Repr

def evalW12CmpOp (op : W12CmpOp) (l r : Val) : TriBool :=
  match op with
  | .eq  => Val.sqlEq l r
  | .gt  => Val.sqlGt l r
  | .gte => Val.sqlGte l r
  | .lt  => Val.sqlLt l r
  | .lte => Val.sqlLte l r

/-- Models `FilterNode::ExprCmp` SQL evaluation under Django's `under_negation` 3VL guards. -/
def evalW12ExprCmp
    (op : W12CmpOp)
    (lhsVal rhsVal : Val)
    (guardLhsNull guardRhsNull underNegation : Bool) : TriBool :=
  let base := evalW12CmpOp op lhsVal rhsVal
  if underNegation then
    let g1 := if guardLhsNull then TriBool.and base (TriBool.ofBool (lhsVal != .null)) else base
    if guardRhsNull then TriBool.and g1 (TriBool.ofBool (rhsVal != .null)) else g1
  else
    base

inductive W12OuterFilter where
  | constBool (b : Bool)
  | colLitEq (col : String) (v : Val)
  | cmpOuter (lhsCol : String) (op : W12CmpOp) (outerRefName : String) (depth : Nat)
  | and (l r : W12OuterFilter)
  | or (l r : W12OuterFilter)
  | not (inner : W12OuterFilter)
  deriving DecidableEq, Repr

/-- Models `bind_outer_cols_in_filter` in `src/fast_filter.rs`. -/
def bindW12OuterFilter (mapping : String → Option String) : W12OuterFilter → Option W12OuterFilter
  | .constBool b => some (.constBool b)
  | .colLitEq c v => some (.colLitEq c v)
  | .cmpOuter lhsCol op refName depth =>
    if depth != 1 then none
    else
      match mapping refName with
      | none => none
      | some boundCol => some (.cmpOuter lhsCol op boundCol 1)
  | .and l r =>
    match bindW12OuterFilter mapping l, bindW12OuterFilter mapping r with
    | some l', some r' => some (.and l' r')
    | _, _ => none
  | .or l r =>
    match bindW12OuterFilter mapping l, bindW12OuterFilter mapping r with
    | some l', some r' => some (.or l' r')
    | _, _ => none
  | .not inner =>
    match bindW12OuterFilter mapping inner with
    | some i' => some (.not i')
    | none => none

def evalW12OuterFilter
    (innerRow : String → Val)
    (outerRow : String → Val) : W12OuterFilter → TriBool
  | .constBool b => TriBool.ofBool b
  | .colLitEq col v => Val.sqlEq (innerRow col) v
  | .cmpOuter lhsCol op outerCol _ => evalW12CmpOp op (innerRow lhsCol) (outerRow outerCol)
  | .and l r => TriBool.and (evalW12OuterFilter innerRow outerRow l) (evalW12OuterFilter innerRow outerRow r)
  | .or l r => TriBool.or (evalW12OuterFilter innerRow outerRow l) (evalW12OuterFilter innerRow outerRow r)
  | .not inner => TriBool.not (evalW12OuterFilter innerRow outerRow inner)

/-! ### 5. `_flush_deferred_filter` Equivalence & Annotated Queryset Fast-Path Gate -/

structure W12DeferredFilter where
  negate : Bool
  pred : Nat
  mvSigs : List W12MvSig
  deriving DecidableEq, Repr

structure W12QsState where
  appliedFilters : List (Bool × Nat)
  mvJoins : List W12MvSig
  deferredFilter : Option W12DeferredFilter
  deriving DecidableEq, Repr

def applyFilterImmediate (qs : W12QsState) (f : W12DeferredFilter) : W12QsState :=
  { appliedFilters := qs.appliedFilters ++ [(f.negate, f.pred)]
  , mvJoins := qs.mvJoins ++ f.mvSigs
  , deferredFilter := none }

def stashDeferredFilter (qs : W12QsState) (f : W12DeferredFilter) : W12QsState :=
  { qs with deferredFilter := some f }

def flushDeferredFilter (qs : W12QsState) : W12QsState :=
  match qs.deferredFilter with
  | none => qs
  | some f => applyFilterImmediate { qs with deferredFilter := none } f

structure W12AnnotatedQsFlags where
  annotations : List String
  hasAggAnnotations : Bool
  hasGroupBy : Bool
  hasWindow : Bool
  hasFilteredRels : Bool
  hasOuterRefDeferred : Bool
  deriving DecidableEq, Repr

/-- Models the fast-path eligibility gate in `_patched_filter_or_exclude` + `compile_atom`. -/
def w12AnnotatedFastFilterAllowed (flags : W12AnnotatedQsFlags) (firstSeg : String) : Bool :=
  !flags.hasAggAnnotations &&
  !flags.hasGroupBy &&
  !flags.hasWindow &&
  !flags.hasFilteredRels &&
  !flags.hasOuterRefDeferred &&
  !(flags.annotations.contains firstSeg)

end Stochelo
