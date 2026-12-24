import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Joins
import Stochelo.MultiHop
import Stochelo.AdvancedExprs

namespace Stochelo

/-- Exact Django 2-valued exclusion semantics on a 1-to-N reverse ForeignKey:
a parent is kept iff NONE of its matching children satisfy `pred`. -/
def evalDjangoReverseFkExclude
    (parentPkCol childFkCol : String)
    (children : List Row) (pred : Row → Bool) (parent : Row) : Bool :=
  let pk := parent parentPkCol
  let matching := if pk.isNull then [] else children.filter (fun c => c childFkCol == pk)
  !(matching.any pred)

/-- Correlated SQL `NOT EXISTS (SELECT 1 FROM child WHERE child.fk = parent.pk AND pred(child))`
semantics in 3-valued SQL logic. -/
def evalAntiJoinSql
    (parentPkCol childFkCol : String)
    (children : List Row) (pred : Row → Bool) (parent : Row) : TriBool :=
  TriBool.not (evalExistsSql children
    (fun p c => !(p parentPkCol).isNull && c childFkCol == p parentPkCol && pred c)
    parent)

/-- 2-hop join across an auto-created ManyToMany through table (`base -> through -> target`). -/
def evalM2mTwoHopJoin
    (basePkCol throughFromCol throughToCol targetPkCol : String)
    (throughRows targetRows : List Row) (baseRow : Row) : List Row :=
  let pk := baseRow basePkCol
  if pk.isNull then
    []
  else
    let links := throughRows.filter (fun t => t throughFromCol == pk && !(t throughToCol).isNull)
    links.flatMap (fun t =>
      targetRows.filter (fun tgt => tgt targetPkCol == t throughToCol))

/-- Canonical ManyToMany membership relation between a base row and a target row via `throughRows`. -/
def m2mLinked
    (basePkCol throughFromCol throughToCol targetPkCol : String)
    (throughRows : List Row) (baseRow targetRow : Row) : Bool :=
  let bpk := baseRow basePkCol
  let tpk := targetRow targetPkCol
  !bpk.isNull && !tpk.isNull &&
    throughRows.any (fun t => t throughFromCol == bpk && t throughToCol == tpk)

/-- Projected output row tuple for SQL set-algebra combinators (`UNION`, `INTERSECT`, `EXCEPT`). -/
abbrev RowTuple := List Val

/-- Order-preserving deduplication of projected SQL tuples (using `IS NOT DISTINCT FROM` equality,
where `Val.null == Val.null` is `true`, matching SQL `UNION`/`INTERSECT`/`EXCEPT`). -/
def dedupTuples : List RowTuple → List RowTuple
  | [] => []
  | x :: rest =>
    let d := dedupTuples rest
    if d.contains x then d else x :: d

/-- SQL `UNION ALL` (bag concatenation). -/
def evalUnionAll (xs ys : List RowTuple) : List RowTuple :=
  xs ++ ys

/-- SQL `UNION` (deduplicated set union). -/
def evalUnionDistinct (xs ys : List RowTuple) : List RowTuple :=
  dedupTuples (xs ++ ys)

/-- SQL `INTERSECT` (deduplicated set intersection). -/
def evalIntersect (xs ys : List RowTuple) : List RowTuple :=
  dedupTuples (xs.filter (fun r => ys.contains r))

/-- SQL `EXCEPT` (deduplicated set difference). -/
def evalDifference (xs ys : List RowTuple) : List RowTuple :=
  dedupTuples (xs.filter (fun r => !(ys.contains r)))

inductive CombinatorKind where
  | union
  | unionAll
  | intersection
  | difference
  deriving DecidableEq, Repr

def evalCombinator : CombinatorKind → List RowTuple → List RowTuple → List RowTuple
  | .union, xs, ys => evalUnionDistinct xs ys
  | .unionAll, xs, ys => evalUnionAll xs ys
  | .intersection, xs, ys => evalIntersect xs ys
  | .difference, xs, ys => evalDifference xs ys

/-- Proxy model specification sharing a concrete base model's table schema. -/
structure ProxyModelSpec where
  concreteSchema : TableSchema
  proxyName : String
  isProxy : Bool
  deriving DecidableEq, Repr

/-- Hydrated model row tagged with its hydrated Python class name. -/
structure HydratedModelRow where
  modelTag : String
  data : Row

def evalConcreteQuery (filter : FilterNode) (tableRows : List Row) : List Row :=
  tableRows.filter (evalFilterDjango filter)

def evalProxyQuery (spec : ProxyModelSpec) (filter : FilterNode) (tableRows : List Row) :
    List HydratedModelRow :=
  (tableRows.filter (evalFilterDjango filter)).map (fun r =>
    { modelTag := spec.proxyName, data := r })

/-- Routing request for M2M joins, anti-join `NOT EXISTS`,
proxy models, and SQL query combinators. -/
structure RelationsCombinatorsRouteRequest where
  supportedVendor : Bool
  concreteOrSingleTableProxyModel : Bool
  validMultiHopOrM2mPaths : Bool
  antiJoinSingleDepthNoCollision : Bool
  validCombinatorDialectRules : Bool
  standardHydration : Bool
  deriving DecidableEq, Repr

inductive RelationsCombinatorsRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeRelationsCombinatorsQuery (req : RelationsCombinatorsRouteRequest) : RelationsCombinatorsRouteDecision :=
  if req.supportedVendor &&
     req.concreteOrSingleTableProxyModel &&
     req.validMultiHopOrM2mPaths &&
     req.antiJoinSingleDepthNoCollision &&
     req.validCombinatorDialectRules &&
     req.standardHydration then
    .native
  else
    .fallbackDjango

end Stochelo
