namespace Stochelo.Wave16PgContribDjango6

/-!
# Wave 16 PostgreSQL Contrib & Django 6.0 Model Features (`Wave16PgContribDjango6.lean`)

Executable formal specifications for Wave 16 Branch 3:
1. `GeneratedField` write-column exclusion, read-column inclusion, and `RETURNING`
   population invariants on `INSERT` and `UPDATE`.
2. `CompositePrimaryKey` tuple-equality, lexicographic comparison, nullability,
   and `IN` tuple expansion predicate equivalence.
3. PostgreSQL range containment, overlap, ordering, and emptiness axioms.
4. `django.contrib.postgres.aggregates` (`StringAgg`, `ArrayAgg`, `JSONBAgg`,
   `BoolAnd`, `BoolOr`) dialect routing and `COALESCE` soundness.
-/

/-! ### Part 1: GeneratedField Column Exclusion, Inclusion & RETURNING -/

structure ModelFieldMeta where
  name : String
  isPk : Bool
  isPkAuto : Bool
  isGenerated : Bool
  referencedFieldNames : List String
  dbPersist : Bool
  deriving DecidableEq, Repr

def selectColumns (fields : List ModelFieldMeta) : List String :=
  fields.map (·.name)

def insertColumns (fields : List ModelFieldMeta) (includePk : Bool) : List String :=
  (fields.filter fun f =>
    !f.isGenerated && (includePk || !(f.isPk && f.isPkAuto))).map (·.name)

def updateColumns (fields : List ModelFieldMeta) (targetNames : List String) : List String :=
  (fields.filter fun f =>
    !f.isPk && !f.isGenerated && targetNames.contains f.name).map (·.name)

def insertReturningColumns
    (fields : List ModelFieldMeta)
    (includePk : Bool)
    (canReturn : Bool) : List String :=
  if !canReturn then
    []
  else
    let pkCols :=
      if includePk then []
      else (fields.filter fun f => f.isPk && f.isPkAuto).map (·.name)
    let genCols := (fields.filter fun f => f.isGenerated).map (·.name)
    pkCols ++ genCols

def referencesAny (f : ModelFieldMeta) (updatedNames : List String) : Bool :=
  f.referencedFieldNames.any (fun r => updatedNames.contains r)

def updateReturningColumns
    (fields : List ModelFieldMeta)
    (updatedNames : List String)
    (canReturn : Bool) : List String :=
  if !canReturn then
    []
  else
    (fields.filter fun f => f.isGenerated && referencesAny f updatedNames).map (·.name)

/-! ### Part 2: CompositePrimaryKey Tuple Predicate Equivalence -/

def evalTuplePairEq {α β : Type} [DecidableEq α] [DecidableEq β]
    (lhs rhs : α × β) : Bool :=
  decide (lhs = rhs)

def evalExpandedPairEq {α β : Type} [DecidableEq α] [DecidableEq β]
    (a : α) (b : β) (x : α) (y : β) : Bool :=
  decide (a = x) && decide (b = y)

def evalTupleListEq {α : Type} [DecidableEq α] : List α → List α → Bool
  | [], [] => true
  | x :: xs, y :: ys => decide (x = y) && evalTupleListEq xs ys
  | _, _ => false

def evalTuplePairIn {α β : Type} [DecidableEq α] [DecidableEq β]
    (lhs : α × β) (rhs : List (α × β)) : Bool :=
  rhs.contains lhs

def evalExpandedPairIn {α β : Type} [DecidableEq α] [DecidableEq β]
    (a : α) (b : β) : List (α × β) → Bool
  | [] => false
  | (x, y) :: rest => (decide (a = x) && decide (b = y)) || evalExpandedPairIn a b rest

def lexPairLt (lhs rhs : Int × Int) : Prop :=
  lhs.1 < rhs.1 ∨ (lhs.1 = rhs.1 ∧ lhs.2 < rhs.2)

def lexPairLe (lhs rhs : Int × Int) : Prop :=
  lhs.1 < rhs.1 ∨ (lhs.1 = rhs.1 ∧ lhs.2 ≤ rhs.2)

def tuplePairAllNull {α β : Type} (p : Option α × Option β) : Bool :=
  p.1.isNone && p.2.isNone

def tuplePairAllNotNull {α β : Type} (p : Option α × Option β) : Bool :=
  p.1.isSome && p.2.isSome

/-! ### Part 3: PostgreSQL Range Axioms -/

structure PgIntRange where
  empty : Bool
  lower : Option Int
  upper : Option Int
  lowerInc : Bool
  upperInc : Bool
  deriving DecidableEq, Repr

def lowerBoundOk (r : PgIntRange) (x : Int) : Bool :=
  match r.lower with
  | none => true
  | some lo => if r.lowerInc then decide (lo ≤ x) else decide (lo < x)

def upperBoundOk (r : PgIntRange) (x : Int) : Bool :=
  match r.upper with
  | none => true
  | some hi => if r.upperInc then decide (x ≤ hi) else decide (x < hi)

def inRange (r : PgIntRange) (x : Int) : Bool :=
  !r.empty && lowerBoundOk r x && upperBoundOk r x

def isCanonicalEmpty (r : PgIntRange) : Bool :=
  if r.empty then
    true
  else
    match r.lower, r.upper with
    | some lo, some hi =>
      decide (hi < lo) || (decide (hi = lo) && !(r.lowerInc && r.upperInc))
    | _, _ => false

def rangeContainsRange (a b : PgIntRange) : Prop :=
  ∀ x : Int, inRange b x = true → inRange a x = true

def rangeContainedBy (a b : PgIntRange) : Prop :=
  rangeContainsRange b a

def rangeOverlaps (a b : PgIntRange) : Prop :=
  ∃ x : Int, inRange a x = true ∧ inRange b x = true

def rangeFullyLt (a b : PgIntRange) : Prop :=
  ∀ x y : Int, inRange a x = true → inRange b y = true → x < y

def rangeFullyGt (a b : PgIntRange) : Prop :=
  ∀ x y : Int, inRange a x = true → inRange b y = true → x > y

def rangeNonEmpty (r : PgIntRange) : Prop :=
  ∃ x : Int, inRange r x = true

/-! ### Part 4: PostgreSQL Contrib Aggregate Routing Soundness -/

inductive Dialect where
  | sqlite
  | postgresql
  deriving DecidableEq, Repr

inductive PgContribAgg where
  | stringAgg
  | arrayAgg
  | jsonbAgg
  | boolAnd
  | boolOr
  deriving DecidableEq, Repr

structure AggCallSpec where
  agg : PgContribAgg
  distinct : Bool
  hasOrderBy : Bool
  hasFilter : Bool
  hasDefault : Bool
  deriving DecidableEq, Repr

def isPgOnlyAgg : PgContribAgg → Bool
  | .stringAgg => false
  | .arrayAgg | .jsonbAgg | .boolAnd | .boolOr => true

def requiresDistinctMultiArg (spec : AggCallSpec) : Bool :=
  spec.agg == .stringAgg && spec.distinct

def supportsDistinctMultiArg : Dialect → Bool
  | .sqlite => false
  | .postgresql => true

def canExecuteAggNatively (d : Dialect) (spec : AggCallSpec) : Bool :=
  match d with
  | .postgresql => true
  | .sqlite => !isPgOnlyAgg spec.agg && (!requiresDistinctMultiArg spec || supportsDistinctMultiArg d)

def sqlAggFunctionName : PgContribAgg → String
  | .stringAgg => "STRING_AGG"
  | .arrayAgg => "ARRAY_AGG"
  | .jsonbAgg => "JSONB_AGG"
  | .boolAnd => "BOOL_AND"
  | .boolOr => "BOOL_OR"

def wrapsWithCoalesce (spec : AggCallSpec) : Bool :=
  spec.hasDefault

end Stochelo.Wave16PgContribDjango6
