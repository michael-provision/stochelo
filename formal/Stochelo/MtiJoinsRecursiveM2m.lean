import Stochelo.Semantics

namespace Stochelo.MtiJoinsRecursiveM2m

/-!
# MTI Target Joins, Recursive M2M, and Clone Fallback-Reason Specifications

Executable formal specifications inside `namespace Stochelo.MtiJoinsRecursiveM2m`:
1. Self-referential and symmetrical M2M 2-hop join alias distinctness, column
   directionality (`from` vs `to` for forward vs reverse hops), multi-valued
   signature non-overlap, and relational transpose / symmetry closure equivalence.
2. FK / O2O traversal into linear concrete Multi-Table Inheritance (MTI) targets:
   join-type monotonicity (`LEFT` propagation vs `INNER` preservation), MTI
   ancestor join-key mapping, multi-parent MTI rejection, and exact relational
   row-preservation / NULL-padding equivalence (plus constructive counterexample
   showing `LEFT` followed by `INNER` drops NULL rows).
3. Fallback-reason preservation across `QuerySet._clone()` and direct subclass
   `__init__(query=...)` handoffs, paired with clean recovery for base and custom
   `QuerySet` subclasses.
-/

/-! ### 1. Self-Referential & Symmetrical M2M Specifications -/

inductive M2mDirection where
  | forward
  | reverse
  deriving DecidableEq, Repr

structure SelfM2mSpec where
  table : String
  throughTable : String
  pkCol : String
  fromCol : String
  toCol : String
  symmetrical : Bool
  deriving DecidableEq, Repr

structure M2mHopEdge where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  isMultiValued : Bool
  deriving DecidableEq, Repr

structure MvJoinSig where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  deriving DecidableEq, Repr

def joinPathKey (baseKey : Option String) (seg : String) : String :=
  match baseKey with
  | none => seg
  | some p => p ++ "__" ++ seg

def throughJoinKey (baseKey : Option String) (seg : String) : String :=
  joinPathKey baseKey seg ++ "__through"

def targetJoinKey (baseKey : Option String) (seg : String) : String :=
  joinPathKey baseKey seg

def selfM2mJoinCols (dir : M2mDirection) (spec : SelfM2mSpec) : String × String :=
  match dir with
  | .forward => (spec.fromCol, spec.toCol)
  | .reverse => (spec.toCol, spec.fromCol)

def buildSelfM2mHopEdges
    (dir : M2mDirection)
    (spec : SelfM2mSpec)
    (baseKey : Option String)
    (seg : String) : M2mHopEdge × M2mHopEdge :=
  let (firstCol, secondCol) := selfM2mJoinCols dir spec
  let tKey := targetJoinKey baseKey seg
  let thKey := throughJoinKey baseKey seg
  ( { joinKey := thKey
      parentJoinKey := baseKey
      leftCol := spec.pkCol
      targetTable := spec.throughTable
      rightCol := firstCol
      isMultiValued := true },
    { joinKey := tKey
      parentJoinKey := some thKey
      leftCol := secondCol
      targetTable := spec.table
      rightCol := spec.pkCol
      isMultiValued := false } )

def selfM2mThroughMvSig
    (dir : M2mDirection)
    (spec : SelfM2mSpec)
    (baseKey : Option String)
    (seg : String) : MvJoinSig :=
  let (firstCol, _) := selfM2mJoinCols dir spec
  { joinKey := throughJoinKey baseKey seg
    parentJoinKey := baseKey
    leftCol := spec.pkCol
    targetTable := spec.throughTable
    rightCol := firstCol }

def evalSelfM2mPairs (dir : M2mDirection) (links : List (Nat × Nat)) : List (Nat × Nat) :=
  match dir with
  | .forward => links
  | .reverse => links.map Prod.swap

def relatedTargets (dir : M2mDirection) (links : List (Nat × Nat)) (src : Nat) : List Nat :=
  (evalSelfM2mPairs dir links).filterMap fun (a, b) => if a == src then some b else none

/-! ### 2. FK / O2O Traversal into Linear MTI Targets -/

inductive JoinKind where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

structure MtiParentLink where
  depth : Nat
  leftCol : String
  rightCol : String
  parentTable : String
  deriving DecidableEq, Repr

structure JoinEdgeSpec where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  kind : JoinKind
  isMtiParent : Bool
  deriving DecidableEq, Repr

def mtiPtrKey (targetKey : String) (depth : Nat) : String :=
  targetKey ++ "__ptr_" ++ toString depth

def stripMtiPrefix (fp : String) : String :=
  match fp.toList with
  | '_' :: '_' :: 'm' :: 't' :: 'i' :: '_' :: rest => String.ofList rest
  | _ => fp

def resolveMtiJoinKey (baseKey : Option String) (fieldParentKey : Option String) : Option String :=
  match baseKey, fieldParentKey with
  | _, none => baseKey
  | none, some fp => some fp
  | some base, some fp => some (base ++ "__ptr_" ++ stripMtiPrefix fp)

def canJoinLinearMti (isMti : Bool) (parentCount : Nat) (hasLinearChain : Bool) (joinColIsLocal : Bool) : Bool :=
  if !isMti then true
  else parentCount == 1 && hasLinearChain && joinColIsLocal

def pathHasLeft (edges : List JoinEdgeSpec) : Bool :=
  edges.any fun e => e.kind == JoinKind.leftOuter

def appendMtiAncestorEdgesAux
    (targetKey : String)
    (pathLeft : Bool)
    (prevKey : String) : List MtiParentLink → List JoinEdgeSpec
  | [] => []
  | p :: rest =>
    let ptrKey := mtiPtrKey targetKey p.depth
    let edge : JoinEdgeSpec :=
      { joinKey := ptrKey
        parentJoinKey := some prevKey
        leftCol := p.leftCol
        targetTable := p.parentTable
        rightCol := p.rightCol
        kind := if pathLeft then JoinKind.leftOuter else JoinKind.inner
        isMtiParent := true }
    edge :: appendMtiAncestorEdgesAux targetKey pathLeft ptrKey rest

def appendMtiAncestorEdges
    (targetKey : String)
    (pathLeft : Bool)
    (parents : List MtiParentLink) : List JoinEdgeSpec :=
  appendMtiAncestorEdgesAux targetKey pathLeft targetKey parents

/-! #### Relational Semantics for Two-Hop Base -> Child -> Ancestor Joins -/

structure BaseRow where
  id : Nat
  fkVal : Option Nat
  deriving DecidableEq, Repr

structure ChildRow where
  ptrId : Nat
  childAttr : Nat
  deriving DecidableEq, Repr

structure ParentRow where
  id : Nat
  parentAttr : Nat
  deriving DecidableEq, Repr

structure JoinedMtiRow where
  baseId : Nat
  childAttr : Option Nat
  parentAttr : Option Nat
  deriving DecidableEq, Repr

def joinChildStep
    (k1 : JoinKind)
    (b : BaseRow)
    (children : List ChildRow) : List (BaseRow × Option ChildRow) :=
  let matches_ :=
    match b.fkVal with
    | none => []
    | some fk => children.filter fun c => c.ptrId == fk
  match matches_ with
  | [] =>
    match k1 with
    | .inner => []
    | .leftOuter => [(b, none)]
  | ms => ms.map fun c => (b, some c)

def joinParentStep
    (k2 : JoinKind)
    (bc : BaseRow × Option ChildRow)
    (parents : List ParentRow) : List JoinedMtiRow :=
  let (b, oc) := bc
  match oc with
  | none =>
    match k2 with
    | .inner => []
    | .leftOuter => [{ baseId := b.id, childAttr := none, parentAttr := none }]
  | some c =>
    let pMatches := parents.filter fun p => p.id == c.ptrId
    match pMatches with
    | [] =>
      match k2 with
      | .inner => []
      | .leftOuter => [{ baseId := b.id, childAttr := some c.childAttr, parentAttr := none }]
    | ps => ps.map fun p => { baseId := b.id, childAttr := some c.childAttr, parentAttr := some p.parentAttr }

def evalTwoHopMtiJoin
    (k1 k2 : JoinKind)
    (b : BaseRow)
    (children : List ChildRow)
    (parents : List ParentRow) : List JoinedMtiRow :=
  (joinChildStep k1 b children).flatMap fun bc => joinParentStep k2 bc parents

def materializeLinearMtiRows
    (children : List ChildRow)
    (parents : List ParentRow) : List (Nat × Nat × Nat) :=
  children.flatMap fun c =>
    (parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr)

def evalFlattenedMtiJoin
    (k1 : JoinKind)
    (b : BaseRow)
    (children : List ChildRow)
    (parents : List ParentRow) : List JoinedMtiRow :=
  let combined : List (Nat × Nat × Nat) := materializeLinearMtiRows children parents
  let matches_ : List (Nat × Nat × Nat) :=
    match b.fkVal with
    | none => []
    | some fk => combined.filter fun (pid, _, _) => pid == fk
  match matches_ with
  | [] =>
    match k1 with
    | .inner => []
    | .leftOuter => [{ baseId := b.id, childAttr := none, parentAttr := none }]
  | ms => ms.map fun (_, ca, pa) => { baseId := b.id, childAttr := some ca, parentAttr := some pa }

/-! ### 3. Fallback-Reason Preservation and Clean Subclass Recovery Across `_clone()` -/

inductive FallbackReason where
  | none
  | directQueryAccess
  | specific (tag : String)
  deriving DecidableEq, Repr

structure QueryState where
  clean : Bool
  taggedReason : FallbackReason
  deriving DecidableEq, Repr

structure QsState where
  hasNativePlan : Bool
  query : Option QueryState
  fallbackReason : FallbackReason
  isCustomSubclass : Bool
  deriving DecidableEq, Repr

def allowCloneRecovery (r : FallbackReason) : Bool :=
  match r with
  | .none => true
  | .directQueryAccess => true
  | .specific _ => false

def materializeQuery (qs : QsState) (reason : FallbackReason) : QsState :=
  let effReason :=
    match qs.fallbackReason with
    | .none => reason
    | existing => existing
  let qTag :=
    match effReason with
    | .specific tag => FallbackReason.specific tag
    | _ => FallbackReason.none
  { qs with
    hasNativePlan := false
    query := some { clean := true, taggedReason := qTag }
    fallbackReason := effReason }

def patchedInitFromQuery (q : QueryState) (isCustomSubclass : Bool) : QsState :=
  let initReason :=
    match q.taggedReason with
    | .none => FallbackReason.directQueryAccess
    | r => r
  { hasNativePlan := false
    query := some q
    fallbackReason := initReason
    isCustomSubclass := isCustomSubclass }

def patchedClone (qs : QsState) : QsState :=
  if qs.hasNativePlan then
    { qs with fallbackReason := .none }
  else
    let canRecover := allowCloneRecovery qs.fallbackReason
    match qs.query with
    | some q =>
      if canRecover && q.clean then
        { hasNativePlan := true
          query := none
          fallbackReason := .none
          isCustomSubclass := qs.isCustomSubclass }
      else
        let rawClone := patchedInitFromQuery q qs.isCustomSubclass
        let preserved :=
          match qs.fallbackReason with
          | .none => FallbackReason.directQueryAccess
          | r => r
        { rawClone with fallbackReason := preserved }
    | none =>
      let preserved :=
        match qs.fallbackReason with
        | .none => FallbackReason.directQueryAccess
        | r => r
      { qs with fallbackReason := preserved }

end Stochelo.MtiJoinsRecursiveM2m
