namespace Stochelo.Wave9QueryPlans

/-!
# Wave 9 Query Plans Formal Semantics (PR 29)

Executable specifications for:
1. Post-slice scalar `annotate()` / `alias()` commutativity and guard soundness
   (non-aggregate, non-window, non-multi-valued scalar annotations commute with
   `LIMIT` / `OFFSET` slicing).
2. Post-QUALIFY outer scalar projection soundness (evaluating scalar expressions
   inside the QUALIFY inner query and projecting outer columns matches evaluating
   scalar expressions over QUALIFY-filtered rows).
3. `OuterRef` prior-annotation resolution via `OuterExpr` lexical scope restoration
   and monotonic subquery alias allocation (`u0`, `u1`, ...).
4. `SELECT DISTINCT` extra `ORDER BY` projection stripping, functional dependency
   collapse, sliced `distinct().count()` cardinality preservation, and sliced
   `distinct().exists()` offset soundness.
5. Expression `ORDER BY` direction + `NULLS FIRST` / `NULLS LAST` reversal algebra
   and chunked `iterator(chunk_size=...)` order preservation.
-/

/-! ### 1. Post-Slice Scalar Annotations -/

structure SliceSpec where
  start : Nat
  stop : Option Nat
  deriving DecidableEq, Repr

def applySlice {α : Type} (s : SliceSpec) (xs : List α) : List α :=
  match s.stop with
  | none => xs.drop s.start
  | some hi => (xs.take hi).drop s.start

structure ScalarAnnMeta where
  isAgg : Bool
  isWindow : Bool
  isMultiValuedJoin : Bool
  deriving DecidableEq, Repr

def canAnnotatePostSlice (m : ScalarAnnMeta) : Bool :=
  !m.isAgg && !m.isWindow && !m.isMultiValuedJoin

def extendRow {Row Val : Type} (f : Row → Val) (r : Row) : Row × Val :=
  (r, f r)

def projectAndShadow {Row Col Val : Type} (proj : Row → List Col) (shadow : Row → Val) (r : Row) :
    List Col × Val :=
  (proj r, shadow r)

/-! ### 2. Post-QUALIFY Outer Scalar Projection -/

def qualifyOuterScalar {Row WinVal Proj Val : Type}
    (qualPred : WinVal → Bool)
    (proj : Row → Proj)
    (scalarFn : Row → Val)
    (winRows : List (Row × WinVal)) : List (Proj × Val) :=
  (winRows.filter (fun rw => qualPred rw.2)).map (fun rw => (proj rw.1, scalarFn rw.1))

def qualifyInnerScalar {Row WinVal Proj Val : Type}
    (qualPred : WinVal → Bool)
    (proj : Row → Proj)
    (scalarFn : Row → Val)
    (winRows : List (Row × WinVal)) : List (Proj × Val) :=
  let inner := winRows.map (fun rw => (proj rw.1, scalarFn rw.1, rw.2))
  let filtered := inner.filter (fun tup => qualPred tup.2.2)
  filtered.map (fun tup => (tup.1, tup.2.1))

/-! ### 3. `OuterRef` Prior-Annotation Lexical Scope Restoration & Alias Allocation -/

structure ScopeEnv where
  tableAlias : String
  lookupCol : Option String → String → Option Int

abbrev ScopeStack := List ScopeEnv

inductive ScopedExpr where
  | col (joinKey : Option String) (name : String)
  | outerCol (joinKey : Option String) (name : String) (depth : Nat)
  | outerExpr (inner : ScopedExpr) (depth : Nat)
  | lit (v : Int)
  | add (lhs rhs : ScopedExpr)
  | coalesce (lhs rhs : ScopedExpr)
  | subqScalar (innerEnv : ScopeEnv) (body : ScopedExpr)

def lookupAtDepth (stack : ScopeStack) (depth : Nat) : Option ScopeEnv :=
  (stack.drop depth).head?

def evalScoped (stack : ScopeStack) : ScopedExpr → Option Int
  | .col jk name =>
    match stack with
    | [] => none
    | env :: _ => env.lookupCol jk name
  | .outerCol jk name depth =>
    match lookupAtDepth stack depth with
    | none => none
    | some env => env.lookupCol jk name
  | .outerExpr inner depth =>
    evalScoped (stack.drop depth) inner
  | .lit v => some v
  | .add lhs rhs =>
    match evalScoped stack lhs, evalScoped stack rhs with
    | some a, some b => some (a + b)
    | _, _ => none
  | .coalesce lhs rhs =>
    match evalScoped stack lhs with
    | some a => some a
    | none => evalScoped stack rhs
  | .subqScalar innerEnv body =>
    evalScoped (innerEnv :: stack) body

inductive SubqAlias where
  | base (id : Nat)
  | join (subqId joinIdx : Nat)
  deriving DecidableEq, Repr

def SubqAlias.render : SubqAlias → String
  | .base id => "u" ++ toString id
  | .join sid jid => "u" ++ toString sid ++ "_j" ++ toString jid

def allocSubqAlias (counter : Nat) : SubqAlias × Nat :=
  (.base counter, counter + 1)

def allocTwoNestedAliases (counter : Nat) : SubqAlias × SubqAlias × Nat :=
  let (a0, c1) := allocSubqAlias counter
  let (a1, c2) := allocSubqAlias c1
  (a0, a1, c2)

/-! ### 4. `SELECT DISTINCT` Extra `ORDER BY` Projection Stripping & Sliced `count` / `exists` -/

def distinctRowsAux {α : Type} [DecidableEq α] (seen : List α) : List α → List α
  | [] => []
  | x :: xs =>
    if x ∈ seen then
      distinctRowsAux seen xs
    else
      x :: distinctRowsAux (x :: seen) xs

def distinctRows {α : Type} [DecidableEq α] (xs : List α) : List α :=
  distinctRowsAux [] xs

def stripTrailingCols {α : Type} (keepCount : Nat) (row : List α) : List α :=
  row.take keepCount

def distinctWithExtraOrder {Row Proj Ord : Type} [DecidableEq Proj] [DecidableEq Ord]
    (proj : Row → Proj) (ordKey : Row → Ord) (rows : List Row) : List Proj :=
  (distinctRows (rows.map (fun r => (proj r, ordKey r)))).map Prod.fst

def sliceHasResults {α : Type} (s : SliceSpec) (xs : List α) : Bool :=
  !(applySlice s xs).isEmpty

def sliceIsNonEmptySpec (s : SliceSpec) : Bool :=
  match s.stop with
  | none => true
  | some hi => s.start < hi

/-! ### 5. Expression `ORDER BY` Reversal & Chunked `iterator()` Preservation -/

structure OrderDir where
  descending : Bool
  nullsFirst : Option Bool
  deriving DecidableEq, Repr

def reverseOrderDir (d : OrderDir) : OrderDir :=
  { descending := !d.descending
    nullsFirst := d.nullsFirst.map (!·) }

def chunkListAux {α : Type} (chunkSize : Nat) (fuel : Nat) (xs : List α) : List (List α) :=
  match fuel, xs with
  | 0, [] => []
  | 0, ys => [ys]
  | _ + 1, [] => []
  | n + 1, ys => ys.take chunkSize :: chunkListAux chunkSize n (ys.drop chunkSize)

def chunkList {α : Type} (chunkSize : Nat) (xs : List α) : List (List α) :=
  chunkListAux chunkSize xs.length xs

end Stochelo.Wave9QueryPlans
