import Stochelo.RelationsCombinators

namespace Stochelo

/-!
# PR 14 Formal Semantics: FilteredRelation, Joined UPDATE, and Joined Combinators

Executable semantics for:
- `FilteredRelation` `LEFT OUTER JOIN ... ON (pk_eq AND extra_on)` vs `INNER JOIN`
  vs unfiltered `LEFT OUTER JOIN` with `WHERE extra_on`.
- Strict `WHERE` predicate promotion of `FilteredRelation` from `LEFT OUTER JOIN`
  to `INNER JOIN`.
- Joined `UPDATE ... SET ... WHERE pk IN (SELECT u0.pk FROM base AS u0 JOIN ... WHERE p)`
  including at-most-once row updates under multi-valued joins and static empty short-circuit.
- Scope-isolated joined combinator branches (`UNION`, `UNION ALL`, `INTERSECT`, `EXCEPT`),
  branch alias independence, `COUNT`, and `EXISTS`.
-/

/-! ### 1. FilteredRelation Join Semantics -/

/-- Single-row step of a `LEFT OUTER JOIN ... ON (b.leftCol = t.rightCol AND extraOn b t)`.
Unmatched left rows are preserved as `(b, none)` with `NULL` right columns. -/
def evalFilteredLeftJoinRow
    (targetRows : List Row)
    (leftCol rightCol : String)
    (extraOn : Row → Row → Bool)
    (b : Row) : List (Row × Option Row) :=
  let lval := b leftCol
  let matches_ :=
    if lval.isNull then []
    else targetRows.filter (fun t => lval == t rightCol && extraOn b t)
  match matches_ with
  | [] => [(b, none)]
  | ms => ms.map (fun t => (b, some t))

/-- Full `LEFT OUTER JOIN ... ON (pk_eq AND extraOn)` over a base table. -/
def evalFilteredLeftJoin
    (baseRows targetRows : List Row)
    (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) : List (Row × Option Row) :=
  baseRows.flatMap (evalFilteredLeftJoinRow targetRows leftCol rightCol extraOn)

/-- Single-row step of an `INNER JOIN ... ON (b.leftCol = t.rightCol AND extraOn b t)`. -/
def evalFilteredInnerJoinRow
    (targetRows : List Row)
    (leftCol rightCol : String)
    (extraOn : Row → Row → Bool)
    (b : Row) : List (Row × Option Row) :=
  let lval := b leftCol
  let matches_ :=
    if lval.isNull then []
    else targetRows.filter (fun t => lval == t rightCol && extraOn b t)
  matches_.map (fun t => (b, some t))

/-- Full `INNER JOIN ... ON (pk_eq AND extraOn)` over a base table. -/
def evalFilteredInnerJoin
    (baseRows targetRows : List Row)
    (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) : List (Row × Option Row) :=
  baseRows.flatMap (evalFilteredInnerJoinRow targetRows leftCol rightCol extraOn)

/-- Unfiltered `LEFT OUTER JOIN` followed by placing `extraOn` in `WHERE`
(where `NULL`-extended right rows evaluate to `false` under a right-column predicate). -/
def evalPlainLeftJoinWhere
    (baseRows targetRows : List Row)
    (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) : List (Row × Option Row) :=
  (evalFilteredLeftJoin baseRows targetRows leftCol rightCol (fun _ _ => true)).filter
    (fun pair => match pair with
      | (b, some t) => extraOn b t
      | (_, none) => false)

/-- A predicate on joined pairs is strict on the right table if it rejects every
`NULL`-extended pair `(b, none)`. -/
def IsStrictRightPred (p : Row × Option Row → Bool) : Prop :=
  ∀ b : Row, p (b, none) = false

/-- Lift a joined pair `(b, optT)` to a `JoinedEnv` at join index `0`. -/
def pairToJoinedEnv (pair : Row × Option Row) : JoinedEnv :=
  (pair.1, fun idx => if idx == 0 then pair.2 else none)

/-! ### 2. Joined UPDATE Semantics -/

/-- Collect primary keys selected by `SELECT u0.pk FROM base AS u0 JOIN ... WHERE p`. -/
def evalJoinedUpdateSubqueryPks
    (baseRows : List Row)
    (pkCol : String)
    (joinedPairs : Row → List (Row × Option Row))
    (wherePred : Row × Option Row → Bool) : List Val :=
  ((baseRows.flatMap joinedPairs).filter wherePred).map (fun pair => pair.1 pkCol)

/-- Deduplicate primary keys while preserving membership. -/
def dedupPkVals : List Val → List Val
  | [] => []
  | v :: vs =>
    let rest := dedupPkVals vs
    if rest.contains v then rest else v :: rest

/-- Semantics of `UPDATE base SET ... WHERE base.pk IN (subquery_pks)`. -/
def evalJoinedUpdate
    (baseRows : List Row)
    (pkCol : String)
    (targetPks : List Val)
    (applySet : Row → Row) : List Row :=
  baseRows.map (fun b =>
    let pk := b pkCol
    if !pk.isNull && targetPks.contains pk then applySet b else b)

/-- Row count returned by `UPDATE base SET ... WHERE base.pk IN (subquery_pks)`. -/
def evalJoinedUpdateCount
    (baseRows : List Row)
    (pkCol : String)
    (targetPks : List Val) : Nat :=
  (baseRows.filter (fun b =>
    let pk := b pkCol
    !pk.isNull && targetPks.contains pk)).length

/-- Non-null and distinct primary key invariant for a base table. -/
def UniqueNonNullPks (baseRows : List Row) (pkCol : String) : Prop :=
  (∀ b ∈ baseRows, (b pkCol).isNull = false) ∧
  (∀ b1 ∈ baseRows, ∀ b2 ∈ baseRows, b1 pkCol = b2 pkCol → b1 = b2)

/-! ### 3. Scope-Isolated Joined Combinator Branches -/

/-- A joined combinator branch specification with an explicit local SQL table alias. -/
structure JoinedBranchSpec where
  joinAlias : String
  baseRows : List Row
  targetRows : List Row
  leftCol : String
  rightCol : String
  extraOn : Row → Row → Bool
  wherePred : Row × Option Row → Bool
  project : Row × Option Row → RowTuple

/-- Evaluate a joined combinator branch independently of sibling branch aliases. -/
def evalJoinedBranch (br : JoinedBranchSpec) : List RowTuple :=
  let joined := evalFilteredLeftJoin br.baseRows br.targetRows br.leftCol br.rightCol br.extraOn
  (joined.filter br.wherePred).map br.project

/-- Rename the local join alias of a branch without changing its semantics. -/
def renameBranchAlias (br : JoinedBranchSpec) (newAlias : String) : JoinedBranchSpec :=
  { br with joinAlias := newAlias }

end Stochelo
