import Stochelo.Semantics
import Stochelo.AdvancedExprs

namespace Stochelo.SubqueryUsingAndAggValues

/-- Tree of nested subqueries / combinator branches, each optionally pinned to a DB alias via `.using(db)`. -/
inductive SubqDbTree where
  | node (explicitDb : Option String) (children : List SubqDbTree)
  deriving Repr

mutual
  /-- Collect every explicit database alias referenced anywhere in a subquery tree. -/
  def collectSubqDbs : SubqDbTree → List String
    | .node none children => collectSubqDbsForest children
    | .node (some db) children => db :: collectSubqDbsForest children

  def collectSubqDbsForest : List SubqDbTree → List String
    | [] => []
    | t :: ts => collectSubqDbs t ++ collectSubqDbsForest ts
end

/-- Runtime execution check: every collected inner subquery DB alias must match `outerDb`. -/
def subqDbsCompatible (outerDb : String) (requiredDbs : List String) : Bool :=
  requiredDbs.all (fun d => d == outerDb)

/-- Routing decision for a query carrying collected subquery DB aliases. -/
inductive SubqDbRoute where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeWithSubqDbs (outerDb : String) (requiredDbs : List String) : SubqDbRoute :=
  if subqDbsCompatible outerDb requiredDbs then .native else .fallbackDjango

/-- Select item in a grouped query: either a grouped column reference or an aggregate function over a group partition. -/
inductive AggSelectItem where
  | col (name : String)
  | agg (alias : String) (evalGroup : List Row → Val)

/-- Grouped query plan tracking the `GROUP BY` columns and the projected `SELECT` items. -/
structure GroupedPlan where
  groupByCols : List String
  selectItems : List AggSelectItem

/-- Extract the grouping key tuple for a single row from `groupByCols`. -/
def groupKeyOf (groupByCols : List String) (r : Row) : List Val :=
  groupByCols.map r

/-- Insert a row into key-indexed partitions while preserving group membership by key equality. -/
def insertGroupedRow (key : List Val) (r : Row) :
    List (List Val × List Row) → List (List Val × List Row)
  | [] => [(key, [r])]
  | (k, rs) :: rest =>
    if k == key then (k, rs ++ [r]) :: rest
    else (k, rs) :: insertGroupedRow key r rest

/-- Partition input rows into groups keyed by `groupByCols`. -/
def groupRows (groupByCols : List String) (rows : List Row) : List (List Val × List Row) :=
  rows.foldl (fun acc r => insertGroupedRow (groupKeyOf groupByCols r) r acc) []

/-- Evaluate one select item over a non-empty group partition. -/
def evalAggSelectItem (grp : List Row) : AggSelectItem → Val
  | .col name =>
    match grp with
    | [] => .null
    | r :: _ => r name
  | .agg _ fn => fn grp

/-- Evaluate a grouped query plan over input rows. -/
def evalGroupedPlan (plan : GroupedPlan) (rows : List Row) : List (List Val) :=
  (groupRows plan.groupByCols rows).map (fun (_, grp) =>
    plan.selectItems.map (evalAggSelectItem grp))

/-- Guard permitting post-aggregate `.values(...)` / `.values_list(...)` projection without changing `GROUP BY`:
`groupByCols` must be non-empty and every requested column must already appear in `groupByCols`. -/
def postAggValuesAllowed (groupByCols : List String) (reqItems : List AggSelectItem) : Bool :=
  !groupByCols.isEmpty &&
    reqItems.all (fun item =>
      match item with
      | .col name => groupByCols.contains name
      | .agg _ _ => true)

/-- Re-project a grouped plan's `SELECT` list while keeping `groupByCols` unchanged;
returns `none` (Django fallback) whenever an ungrouped column is requested. -/
def projectGroupedPlan (plan : GroupedPlan) (reqItems : List AggSelectItem) : Option GroupedPlan :=
  if postAggValuesAllowed plan.groupByCols reqItems then
    some { groupByCols := plan.groupByCols, selectItems := reqItems }
  else
    none

/-- Binary `COALESCE(a, b)` semantics (used for `Coalesce(Subquery(...), Value(...))`). -/
def evalCoalesce2 (a b : Val) : Val :=
  if a.isNull then b else a

/-- `CASE WHEN cond THEN result ... ELSE default END` evaluation over pre-evaluated branch predicates and results. -/
def evalCaseWhen : List (Bool × Val) → Val → Val
  | [], defaultVal => defaultVal
  | (cond, res) :: rest, defaultVal =>
    if cond then res else evalCaseWhen rest defaultVal

/-- Conservative nullability flag for `CASE WHEN` mirroring `bridge.py`. -/
def caseCanBeNull (branchNullables : List Bool) (defaultNullable : Bool) : Bool :=
  defaultNullable || branchNullables.any id

/-- Mixed-type `Concat` argument conversion (`COALESCE(CAST(arg AS text), '')`), turning `NULL` into `""`. -/
def evalMixedConcatArg : Val → String
  | .null => ""
  | .str s => s
  | .int n => toString n
  | .bool b => if b then "true" else "false"

/-- Mixed-type `Concat` over an arbitrary list of scalar values. -/
def evalMixedConcat (vals : List Val) : Val :=
  .str (String.join (vals.map evalMixedConcatArg))

end Stochelo.SubqueryUsingAndAggValues
