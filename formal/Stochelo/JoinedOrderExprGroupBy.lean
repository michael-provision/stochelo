import Stochelo.Semantics

namespace Stochelo.JoinedOrderExprGroupBy

/-! ### 1. Joined `Meta.ordering` Join-Attachment Soundness & Override Precedence -/

inductive QueryOpKind where
  | selectOp
  | scalarSubquery
  | slicedExists
  | unslicedExists
  | slicedInSubq
  | unslicedInSubq
  | slicedCount
  | unslicedCount
  | aggregateOp
  | updateOp
  | deleteOp
  | prefetchRevFk
  | prefetchM2m
  deriving DecidableEq, Repr

/-- Operations that emit an `ORDER BY` clause and therefore require default ordering joins
when default ordering is active. -/
def opEmitsOrderBy : QueryOpKind → Bool
  | .selectOp => true
  | .scalarSubquery => true
  | .slicedExists => true
  | .unslicedExists => false
  | .slicedInSubq => true
  | .unslicedInSubq => false
  | .slicedCount => true
  | .unslicedCount => false
  | .aggregateOp => false
  | .updateOp => false
  | .deleteOp => false
  | .prefetchRevFk => true
  | .prefetchM2m => true

/-- Exact condition for attaching `schema.default_ordering_edges` at compilation/execution time. -/
def shouldAttachDefaultOrderJoins
    (hasDefaultOrderEdges orderExplicit hasGroupBy : Bool)
    (op : QueryOpKind) : Bool :=
  hasDefaultOrderEdges && !orderExplicit && !hasGroupBy && opEmitsOrderBy op

inductive OrderDir where
  | asc
  | desc
  deriving DecidableEq, Repr

def flipDir : OrderDir → OrderDir
  | .asc => .desc
  | .desc => .asc

def effectiveOrdering
    (defaultOrder explicitOrder : List OrderDir)
    (orderExplicit hasGroupBy : Bool) : List OrderDir :=
  if orderExplicit then
    explicitOrder
  else if hasGroupBy then
    []
  else
    defaultOrder

def applyReverse (reversed : Bool) (dirs : List OrderDir) : List OrderDir :=
  if reversed then dirs.map flipDir else dirs

/-- A base row carrying a forward FK value (possibly `none` if nullable) and payload. -/
structure FkBaseRow (K P : Type) where
  fk : Option K
  payload : P
  deriving DecidableEq, Repr

/-- Single-valued forward-FK `INNER JOIN` on a functional target table (`K → Option V`). -/
def innerJoinOrderRows
    {K P V : Type}
    (target : K → Option V)
    (rows : List (FkBaseRow K P)) : List (FkBaseRow K P × V) :=
  rows.filterMap (fun r =>
    match r.fk with
    | none => none
    | some k => (target k).map (fun v => (r, v)))

/-- Single-valued forward-FK `LEFT OUTER JOIN` on a functional target table (`K → Option V`). -/
def leftJoinOrderRows
    {K P V : Type}
    (target : K → Option V)
    (rows : List (FkBaseRow K P)) : List (FkBaseRow K P × Option V) :=
  rows.map (fun r =>
    match r.fk with
    | none => (r, none)
    | some k => (r, target k))

/-- Guard for `SELECT DISTINCT` without `DISTINCT ON`: native execution is admissible iff every
effective ordering reference is already present in `selectedRefs`. -/
def distinctOrderAdmissible
    {Ref : Type} [DecidableEq Ref]
    (isDistinct hasDistinctOn : Bool)
    (selectedRefs effectiveOrderRefs : List Ref) : Bool :=
  if isDistinct && !hasDistinctOn then
    effectiveOrderRefs.all (fun r => decide (r ∈ selectedRefs))
  else
    true

/-! ### 2. Positional `GROUP BY` Ordinal Soundness -/

inductive SelectSlot (Col Expr : Type) where
  | colSlot (c : Col)
  | exprSlot (e : Expr)
  | aggSlot
  deriving DecidableEq, Repr

inductive GroupByIrTerm (Col Expr : Type) where
  | col (c : Col)
  | expr (e : Expr)
  deriving DecidableEq, Repr

inductive CompiledGroupByTerm (Col Expr : Type) where
  | colRef (c : Col)
  | ordinal (pos1 : Nat)
  | inlineExpr (e : Expr)
  deriving DecidableEq, Repr

/-- Find the 0-based index of the first `SelectSlot.exprSlot e'` matching `target`. -/
def findSelectExprIdx
    {Col Expr : Type} [DecidableEq Expr]
    (items : List (SelectSlot Col Expr))
    (target : Expr) : Option Nat :=
  let rec go (idx : Nat) : List (SelectSlot Col Expr) → Option Nat
    | [] => none
    | .exprSlot e :: rest => if e = target then some idx else go (idx + 1) rest
    | _ :: rest => go (idx + 1) rest
  go 0 items

/-- Compile a `GroupByIrTerm` against `select_items`: selected expressions emit 1-based ordinals. -/
def compileGroupByTerm
    {Col Expr : Type} [DecidableEq Expr]
    (items : List (SelectSlot Col Expr))
    (term : GroupByIrTerm Col Expr) : CompiledGroupByTerm Col Expr :=
  match term with
  | .col c => .colRef c
  | .expr e =>
    match findSelectExprIdx items e with
    | some idx => .ordinal (idx + 1)
    | none => .inlineExpr e

def evalGroupByIrTerm
    {Row Col Expr Val : Type}
    (evalCol : Col → Row → Val)
    (evalExpr : Expr → Row → Val)
    (term : GroupByIrTerm Col Expr)
    (r : Row) : Val :=
  match term with
  | .col c => evalCol c r
  | .expr e => evalExpr e r

def evalCompiledGroupByTerm
    {Row Col Expr Val : Type}
    (evalCol : Col → Row → Val)
    (evalExpr : Expr → Row → Val)
    (items : List (SelectSlot Col Expr))
    (term : CompiledGroupByTerm Col Expr)
    (r : Row) : Option Val :=
  match term with
  | .colRef c => some (evalCol c r)
  | .inlineExpr e => some (evalExpr e r)
  | .ordinal pos1 =>
    match pos1 with
    | 0 => none
    | idx + 1 =>
      match items[idx]? with
      | some (.exprSlot e) => some (evalExpr e r)
      | _ => none

/-- Two rows belong to the same `GROUP BY` equivalence class iff all grouping keys agree. -/
def sameGroupByClass
    {Row Key : Type}
    (keyFn : Row → Key)
    (r1 r2 : Row) : Prop :=
  keyFn r1 = keyFn r2

/-- Extra SQL parameter placeholders emitted in the `GROUP BY` clause for a compiled term. -/
def compiledGroupByExtraParams
    {Col Expr : Type}
    (exprParamCount : Expr → Nat) : CompiledGroupByTerm Col Expr → Nat
  | .colRef _ => 0
  | .ordinal _ => 0
  | .inlineExpr e => exprParamCount e

/-! ### 3. Multi-Hop M2M PK Hop Trimming Soundness -/

structure M2mBaseRow where
  baseId : Nat
  fkId : Option Nat
  deriving DecidableEq, Repr

structure ThroughRow where
  midId : Nat
  targetPk : Nat
  deriving DecidableEq, Repr

structure TargetRow where
  pk : Nat
  deriving DecidableEq, Repr

/-- Full 3-hop `LEFT OUTER JOIN` (`Base -> Mid -> Through -> Target`) selecting `Target.pk`. -/
def fullThreeHopM2mPksForRow
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (targetLookup : Nat → Option TargetRow)
    (b : M2mBaseRow) : List (Option Nat) :=
  match b.fkId with
  | none => [none]
  | some mid =>
    if !midExists mid then
      [none]
    else
      let matched := through.filter (fun tr => tr.midId == mid)
      match matched with
      | [] => [none]
      | ms => ms.map (fun tr => (targetLookup tr.targetPk).map (·.pk))

def fullThreeHopM2mPkValues
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (targetLookup : Nat → Option TargetRow)
    (baseRows : List M2mBaseRow) : List (Option Nat) :=
  (baseRows.map (fullThreeHopM2mPksForRow midExists through targetLookup)).flatten

/-- Trimmed 2-hop `LEFT OUTER JOIN` (`Base -> Mid -> Through`) selecting `Through.targetPk`. -/
def trimmedTwoHopM2mPksForRow
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (b : M2mBaseRow) : List (Option Nat) :=
  match b.fkId with
  | none => [none]
  | some mid =>
    if !midExists mid then
      [none]
    else
      let matched := through.filter (fun tr => tr.midId == mid)
      match matched with
      | [] => [none]
      | ms => ms.map (fun tr => some tr.targetPk)

def trimmedTwoHopM2mPkValues
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (baseRows : List M2mBaseRow) : List (Option Nat) :=
  (baseRows.map (trimmedTwoHopM2mPksForRow midExists through)).flatten

/-- Metadata describing the final two edges of a multi-hop join path for `_trim_m2m_pk_hop`. -/
structure HopTrimCandidate where
  prevIsMultiValued : Bool
  prevIsAutoCreatedThrough : Bool
  prevKeyIsTargetThrough : Bool
  lastParentMatchesPrev : Bool
  lastRightIsTargetPk : Bool
  lastLeftInPrevCols : Bool
  deriving DecidableEq, Repr

/-- Hardened `_trim_m2m_pk_hop` predicate: trims only genuine auto-created M2M target hops. -/
def canTrimM2mPkHop (c : HopTrimCandidate) : Bool :=
  c.prevIsMultiValued &&
  c.prevIsAutoCreatedThrough &&
  c.prevKeyIsTargetThrough &&
  c.lastParentMatchesPrev &&
  c.lastRightIsTargetPk &&
  c.lastLeftInPrevCols

end Stochelo.JoinedOrderExprGroupBy
