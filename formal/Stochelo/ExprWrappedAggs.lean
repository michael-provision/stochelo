import Stochelo.Semantics
import Stochelo.Joins
import Stochelo.Expressions

namespace Stochelo.ExprWrappedAggs

/-- Filtered aggregate function evaluated over a group of joined rows. -/
structure FilteredAggSpec where
  func : AggFunc
  rowFilter : Option (JoinedEnv → Bool)

/-- Scalar expression language extended with embedded aggregate expressions and unary negation. -/
inductive WrappedAggExpr where
  | lit (v : Val)
  | agg (spec : FilteredAggSpec)
  | neg (inner : WrappedAggExpr)
  | binOp (op : ArithOp) (left right : WrappedAggExpr)
  | coalesce (args : List WrappedAggExpr)

/-- Unary negation on SQL values (strict NULL propagation on non-integer values). -/
def evalNeg : Val → Val
  | .int n => .int (-n)
  | _ => .null

/-- Evaluate a filtered aggregate over a group of rows. -/
def evalFilteredAgg (spec : FilteredAggSpec) (grp : List JoinedEnv) : Val :=
  let filtered :=
    match spec.rowFilter with
    | none => grp
    | some pred => grp.filter pred
  evalAggRaw spec.func filtered

/-- Evaluate a scalar expression wrapping aggregates over a group of rows. -/
def evalWrappedAgg : WrappedAggExpr → List JoinedEnv → Val
  | .lit v, _ => v
  | .agg spec, grp => evalFilteredAgg spec grp
  | .neg inner, grp => evalNeg (evalWrappedAgg inner grp)
  | .binOp op l r, grp => evalArithOp op (evalWrappedAgg l grp) (evalWrappedAgg r grp)
  | .coalesce args, grp => evalCoalesce args grp
where
  evalCoalesce : List WrappedAggExpr → List JoinedEnv → Val
    | [], _ => .null
    | e :: rest, grp =>
      match evalWrappedAgg e grp with
      | .null => evalCoalesce rest grp
      | v => v

/-- Static nullability analysis mirroring Rust's `scalar_expr_can_be_null` for wrapped aggregates. -/
def wrappedAggCanBeNull : WrappedAggExpr → Bool
  | .lit v => v.isNull
  | .agg spec =>
    match spec.func with
    | .countStar | .countCol _ _ => false
    | .sum _ | .min _ | .max _ => true
  | .neg inner => wrappedAggCanBeNull inner
  | .binOp _ l r => wrappedAggCanBeNull l || wrappedAggCanBeNull r
  | .coalesce args => canBeNullList args
where
  canBeNullList : List WrappedAggExpr → Bool
    | [] => true
    | e :: rest => wrappedAggCanBeNull e && canBeNullList rest

/-- Whether a `WrappedAggExpr` contains at least one embedded aggregate. -/
def WrappedAggExpr.containsAgg : WrappedAggExpr → Bool
  | .lit _ => false
  | .agg _ => true
  | .neg inner => inner.containsAgg
  | .binOp _ l r => l.containsAgg || r.containsAgg
  | .coalesce args => hasAggList args
where
  hasAggList : List WrappedAggExpr → Bool
    | [] => false
    | e :: rest => e.containsAgg || hasAggList rest

/-- Select-list entries in a grouped query, distinguishing plain columns, plain scalar expressions,
bare aggregates, and aggregate-bearing scalar expressions. -/
inductive SelectEntry where
  | col (cref : ColRef)
  | plainExpr (alias : String)
  | bareAgg (alias : String)
  | wrappedAgg (alias : String) (expr : WrappedAggExpr)

/-- Whether a select-list entry is aggregate-bearing. -/
def SelectEntry.isAggBearing : SelectEntry → Bool
  | .col _ => false
  | .plainExpr _ => false
  | .bareAgg _ => true
  | .wrappedAgg _ e => e.containsAgg

/-- A query requires `GROUP BY` whenever any select-list entry is aggregate-bearing. -/
def queryRequiresGroupBy (items : List SelectEntry) : Bool :=
  items.any SelectEntry.isAggBearing

/-- Extract `GROUP BY` columns for a grouped query, mirroring `patch.py`:
- `col` items are added to the `GROUP BY` column list,
- `bareAgg` and aggregate-bearing `wrappedAgg` items are excluded from `GROUP BY`,
- non-aggregate `plainExpr` (or non-agg `wrappedAgg`) items trigger fallback (`none`). -/
def extractGroupByCols : List SelectEntry → Option (List ColRef)
  | [] => some []
  | .col c :: rest =>
    match extractGroupByCols rest with
    | some cols => some (c :: cols)
    | none => none
  | .bareAgg _ :: rest => extractGroupByCols rest
  | .wrappedAgg _ e :: rest =>
    if e.containsAgg then extractGroupByCols rest else none
  | .plainExpr _ :: _ => none

/-- Convenience builder for `Coalesce(Sum(e), d)` (unfiltered). -/
def coalesceSum (e : ScalarExpr) (d : Val) : WrappedAggExpr :=
  .coalesce [.agg { func := .sum e, rowFilter := none }, .lit d]

/-- Convenience builder for `Coalesce(-Sum(e, filter), d)` using unary negation. -/
def coalesceNegSum (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) (d : Val) : WrappedAggExpr :=
  .coalesce [.neg (.agg { func := .sum e, rowFilter := flt }), .lit d]

/-- Convenience builder for `Coalesce(Sum(e, filter) * -1, d)` matching Django's `Combinable.__neg__`. -/
def coalesceMulNegOneSum (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) (d : Val) :
    WrappedAggExpr :=
  .coalesce
    [ .binOp .mul (.agg { func := .sum e, rowFilter := flt }) (.lit (.int (-1)))
    , .lit d
    ]

end Stochelo.ExprWrappedAggs
