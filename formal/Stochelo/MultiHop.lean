import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Joins
import Stochelo.Expressions

namespace Stochelo

/-- A join edge in a topologically ordered multi-hop join DAG.
`parentIdx = none` joins off the base table; `parentIdx = some p` joins off join `p` (with `p < idx`). -/
structure MultiHopEdge where
  parentIdx : Option Nat
  fkCol : String
  targetTable : String
  targetAlias : String
  targetPkCol : String
  fkNullable : Bool
  isMultiValued : Bool
  targetSchema : TableSchema
  deriving DecidableEq, Repr

/-- Topological well-formedness: every join edge references only earlier joins (`p < i`). -/
def EdgesTopologicallyOrdered (edges : List MultiHopEdge) : Prop :=
  ∀ (i : Nat) (e : MultiHopEdge), edges[i]? = some e →
    match e.parentIdx with
    | none => True
    | some p => p < i

/-- Is join `target` strictly required (non-null) by `filter` either directly or through a descendant edge?
Fuel-bounded recursion over the topological DAG (`fuel = edges.length`). -/
def edgeStrictUpwardAux (edges : List MultiHopEdge) (filter : JoinFilterNode) :
    Nat → Nat → Bool
  | 0, idx => joinStrictInFilter idx filter
  | fuel + 1, idx =>
    joinStrictInFilter idx filter ||
      (List.range edges.length).any (fun childIdx =>
        match edges[childIdx]? with
        | some child =>
          (child.parentIdx == some idx) && edgeStrictUpwardAux edges filter fuel childIdx
        | none => false)

def edgeStrictUpward (edges : List MultiHopEdge) (filter : JoinFilterNode) (idx : Nat) : Bool :=
  edgeStrictUpwardAux edges filter edges.length idx

/-- Resolve join kinds top-down in topological order so `LEFT OUTER` always propagates to children
unless an upward-strict filter forces the entire ancestor chain to `INNER`. -/
def resolveEdgeKindAux (edges : List MultiHopEdge) (filter : JoinFilterNode) :
    Nat → Nat → JoinKind
  | 0, _ => .leftOuter
  | fuel + 1, idx =>
    match edges[idx]? with
    | none => .leftOuter
    | some edge =>
      if edgeStrictUpward edges filter idx then
        .inner
      else
        match edge.parentIdx with
        | none => if !edge.fkNullable then .inner else .leftOuter
        | some p =>
          match resolveEdgeKindAux edges filter fuel p with
          | .inner => if !edge.fkNullable then .inner else .leftOuter
          | .leftOuter => .leftOuter

def resolveEdgeKind (edges : List MultiHopEdge) (filter : JoinFilterNode) (idx : Nat) : JoinKind :=
  resolveEdgeKindAux edges filter (idx + 1) idx

def MultiHopEdge.toJoinSpec (e : MultiHopEdge) : JoinSpec :=
  { fkCol := e.fkCol
    targetTable := e.targetTable
    targetAlias := e.targetAlias
    targetPkCol := e.targetPkCol
    fkNullable := e.fkNullable
    targetSchema := e.targetSchema }

def buildMultiHopSchema (base : TableSchema) (edges : List MultiHopEdge) (filter : JoinFilterNode) :
    JoinedSchema :=
  let resolved := (List.range edges.length).filterMap (fun idx =>
    match edges[idx]? with
    | some e => some (e.toJoinSpec, resolveEdgeKind edges filter idx)
    | none => none)
  { baseSchema := base, joins := resolved }

/-- Evaluates a single multi-hop join step given parent row and target table rows. -/
def lookupTargetRow (targetRows : List Row) (pkCol : String) (fkVal : Val) : Option Row :=
  if fkVal.isNull then
    none
  else
    targetRows.find? (fun r => r pkCol == fkVal)

/-- Evaluate a two-hop chain (`base -> j0 -> j1`) with explicit join kinds `(k0, k1)`.
Returns `none` if an `INNER JOIN` drops the base row, else `some (optRow0, optRow1)`. -/
def evalTwoHopChain
    (e0 e1 : MultiHopEdge) (k0 k1 : JoinKind)
    (rows0 rows1 : List Row) (baseRow : Row) : Option (Option Row × Option Row) :=
  let r0 := lookupTargetRow rows0 e0.targetPkCol (baseRow e0.fkCol)
  match r0, k0 with
  | none, .inner => none
  | none, .leftOuter =>
    match k1 with
    | .inner => none
    | .leftOuter => some (none, none)
  | some row0, _ =>
    let r1 := lookupTargetRow rows1 e1.targetPkCol (row0 e1.fkCol)
    match r1, k1 with
    | none, .inner => none
    | none, .leftOuter => some (some row0, none)
    | some row1, _ => some (some row0, some row1)

/-- Batched `prefetch_related` for a reverse FK (1-to-N):
Given parent rows, child rows, parent key column (`parentPkCol`), and child FK column (`childFkCol`),
returns the list of children matching each parent using a single `IN` filter + grouping pass. -/
def prefetchReverseFkBatch
    (parentPkCol childFkCol : String)
    (parents children : List Row) : List (Row × List Row) :=
  let parentKeys := parents.filterMap (fun p =>
    let v := p parentPkCol
    if v.isNull then none else some v)
  let fetched := children.filter (fun c =>
    let fk := c childFkCol
    !fk.isNull && parentKeys.contains fk)
  parents.map (fun p =>
    let pk := p parentPkCol
    let group := if pk.isNull then [] else fetched.filter (fun c => c childFkCol == pk)
    (p, group))

/-- Reference N+1 specification for reverse FK lookup on each parent row. -/
def prefetchReverseFkNPlusOne
    (parentPkCol childFkCol : String)
    (parents children : List Row) : List (Row × List Row) :=
  parents.map (fun p =>
    let pk := p parentPkCol
    let group := if pk.isNull then [] else children.filter (fun c => c childFkCol == pk)
    (p, group))

/-- Batched `prefetch_related` for a forward FK (N-to-1) with PK deduplication. -/
def prefetchForwardFkBatch
    (parentFkCol targetPkCol : String)
    (parents targets : List Row) : List (Row × Option Row) :=
  let fkKeys := dedupVals (parents.filterMap (fun p =>
    let v := p parentFkCol
    if v.isNull then none else some v))
  let fetched := targets.filter (fun t =>
    let pk := t targetPkCol
    !pk.isNull && fkKeys.contains pk)
  parents.map (fun p =>
    let fk := p parentFkCol
    let hit := if fk.isNull then none else fetched.find? (fun t => t targetPkCol == fk)
    (p, hit))

/-- Reference N+1 specification for forward FK lookup on each parent row. -/
def prefetchForwardFkNPlusOne
    (parentFkCol targetPkCol : String)
    (parents targets : List Row) : List (Row × Option Row) :=
  parents.map (fun p =>
    let fk := p parentFkCol
    let hit := if fk.isNull then none else targets.find? (fun t => t targetPkCol == fk)
    (p, hit))

/-- Reverse-FK `LEFT OUTER JOIN` + `GROUP BY parent` + `COUNT(child.pkCol)` semantics. -/
def evalReverseFkGroupCount
    (parentPkCol childFkCol childPkCol : String)
    (parents children : List Row) : List (Row × Int) :=
  parents.map (fun p =>
    let pk := p parentPkCol
    let matching := if pk.isNull then [] else children.filter (fun c => c childFkCol == pk)
    let nonNullChildPks := matching.filter (fun c => !(c childPkCol).isNull)
    (p, Int.ofNat nonNullChildPks.length))

/-- Slice 5 strangler routing request for multi-hop joins, reverse FKs, and `prefetch_related`. -/
structure Slice5RouteRequest where
  supportedVendor : Bool
  concreteNonProxyModels : Bool
  allEdgesAcyclic : Bool
  noNegatedMultiValuedJoin : Bool
  noReusedMultiValuedFilter : Bool
  standardPrefetchManagers : Bool
  standardHydration : Bool
  deriving DecidableEq, Repr

inductive Slice5RouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeSlice5Query (req : Slice5RouteRequest) : Slice5RouteDecision :=
  if req.supportedVendor &&
     req.concreteNonProxyModels &&
     req.allEdgesAcyclic &&
     req.noNegatedMultiValuedJoin &&
     req.noReusedMultiValuedFilter &&
     req.standardPrefetchManagers &&
     req.standardHydration then
    .native
  else
    .fallbackDjango

end Stochelo
