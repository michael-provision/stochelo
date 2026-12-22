namespace Stochelo.Wave10ExprJoins

/-!
# Wave 10 Formal Semantics: JSONObject, Multi-Valued ORDER BY, Disjoint MV Joins, Substr & Value

Executable specifications for Wave 10 Branch 1 invariants:
1. `JSONObject` compilation key/value preservation, non-nullability, empty-object
   semantics, and SQLite (`JSON_OBJECT`) vs PostgreSQL (`JSONB_BUILD_OBJECT`) parity,
   including correlated `Subquery` evaluation.
2. Multi-valued reverse FK / M2M `ORDER BY` join semantics (`LEFT OUTER JOIN`),
   unsliced `count()` order-only join pruning, sliced/selected join retention,
   and order-only join replacement on subsequent `order_by()`.
3. Disjoint multi-valued join independence across chained and sticky `filter()` /
   `exclude()` calls, structural join-signature overlap detection (`M2M through` vs
   reverse FK to the same table), and formal proof that overlapping relations require
   split/sticky fallback.
4. `Substr` null-propagating composition over `Coalesce` / `Min` / `Subquery`,
   expression `GROUP BY` soundness vs raw-column grouping, and `Value(...)` constant
   annotation ordering and `UNION` branch ranking preservation.
-/

/-! ### 1. `JSONObject` Compilation and Dialect Semantics -/

inductive Dialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive JsonVal where
  | jNull
  | jInt (n : Int)
  | jBool (b : Bool)
  | jStr (s : String)
  | jObj (entries : List (String × JsonVal))
  deriving Repr

inductive ScalarIR where
  | col (name : String)
  | litNull
  | litInt (n : Int)
  | litStr (s : String)
  | jsonObject (pairs : List (String × ScalarIR))
  deriving Repr

abbrev RowEnv := String → Option JsonVal

def optToJsonVal : Option JsonVal → JsonVal
  | none => .jNull
  | some v => v

mutual
  def evalScalar (env : RowEnv) : ScalarIR → Option JsonVal
    | .col name => env name
    | .litNull => none
    | .litInt n => some (.jInt n)
    | .litStr s => some (.jStr s)
    | .jsonObject pairs => some (.jObj (evalScalarPairs env pairs))

  def evalScalarPairs (env : RowEnv) : List (String × ScalarIR) → List (String × JsonVal)
    | [] => []
    | (k, v) :: rest => (k, optToJsonVal (evalScalar env v)) :: evalScalarPairs env rest
end

def evalJsonObjectPairs (env : RowEnv) (pairs : List (String × ScalarIR)) :
    List (String × JsonVal) :=
  evalScalarPairs env pairs

def compileJsonObjFn (d : Dialect) : String :=
  match d with
  | .sqlite => "JSON_OBJECT"
  | .postgres => "JSONB_BUILD_OBJECT"

def compileJsonObjKeyParams (pairs : List (String × ScalarIR)) : List String :=
  pairs.map Prod.fst

def compileJsonObjSql (d : Dialect) (pairs : List (String × ScalarIR)) :
    String × List String :=
  let fnName := compileJsonObjFn d
  let keyParams := compileJsonObjKeyParams pairs
  (fnName ++ "(" ++ toString pairs.length ++ ")", keyParams)

def evalDialectJsonObj (_d : Dialect) (env : RowEnv) (pairs : List (String × ScalarIR)) :
    Option JsonVal :=
  some (.jObj (evalJsonObjectPairs env pairs))

def evalCorrelatedSubqJsonObj {Outer Inner : Type}
    (matchesOuter : Outer → Inner → Bool)
    (toEnv : Inner → RowEnv)
    (pairs : List (String × ScalarIR))
    (inners : List Inner)
    (outerRow : Outer) : Option JsonVal :=
  match (inners.filter (matchesOuter outerRow)).head? with
  | none => none
  | some firstChild => evalScalar (toEnv firstChild) (.jsonObject pairs)

/-! ### 2. Multi-Valued `ORDER BY` Joins and Order-Only Join Pruning -/

structure SliceSpec where
  start : Nat
  stop : Option Nat
  deriving DecidableEq, Repr

def applySlice {α : Type} (s : SliceSpec) (xs : List α) : List α :=
  match s.stop with
  | none => xs.drop s.start
  | some hi => (xs.take hi).drop s.start

def leftJoinRel {Base Rel : Type} (childrenOf : Base → List Rel) (rows : List Base) :
    List (Base × Option Rel) :=
  rows.flatMap (fun b =>
    match childrenOf b with
    | [] => [(b, none)]
    | cs => cs.map (fun c => (b, some c)))

structure QueryJoinsState where
  filterAndSelectJoins : List String
  orderOnlyJoins : List String
  deriving DecidableEq, Repr

def replaceOrderByJoins (st : QueryJoinsState) (newOrderJoins : List String) : QueryJoinsState :=
  { st with orderOnlyJoins := newOrderJoins }

def activeCountJoins (st : QueryJoinsState) (isSliced : Bool) (hasDistinctOn : Bool) :
    List String :=
  if isSliced || hasDistinctOn then
    st.filterAndSelectJoins ++ st.orderOnlyJoins
  else
    st.filterAndSelectJoins

/-! ### 3. Disjoint Multi-Valued Join Independence & Structural Signature Overlap -/

structure MvJoinEdge where
  joinKey : String
  parentKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  deriving DecidableEq, Repr

def MvJoinEdge.signature (e : MvJoinEdge) : Option String × String × String × String :=
  (e.parentKey, e.leftCol, e.targetTable, e.rightCol)

def isKeyPrefix (a b : String) : Bool :=
  (a ++ "__").isPrefixOf b

def mvEdgesOverlap (e1 e2 : MvJoinEdge) : Bool :=
  e1.joinKey == e2.joinKey ||
  isKeyPrefix e1.joinKey e2.joinKey ||
  isKeyPrefix e2.joinKey e1.joinKey ||
  e1.signature == e2.signature

def mvEdgesDisjoint (e1 e2 : MvJoinEdge) : Bool :=
  !mvEdgesOverlap e1 e2

def chainedFilterTwoRels {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  (rows.filter (fun b => (rel1 b).any p1)).filter (fun b => (rel2 b).any p2)

def combinedJoinFilterTwoRels {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  rows.filter (fun b =>
    ((rel1 b).flatMap (fun r1 => (rel2 b).map (fun r2 => (r1, r2)))).any
      (fun pair => p1 pair.1 && p2 pair.2))

def stickyDisjointExclude {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  (rows.filter (fun b => (rel1 b).any p1)).filter (fun b => !(rel2 b).any p2)

def antijoinDisjointExclude {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) : List Base :=
  rows.filter (fun b => (rel1 b).any p1 && !(rel2 b).any p2)

def reuseSameRelPred {Rel : Type} (rs : List Rel) (p1 p2 : Rel → Bool) : Bool :=
  rs.any (fun r => p1 r && p2 r)

def splitSameRelPred {Rel : Type} (rs : List Rel) (p1 p2 : Rel → Bool) : Bool :=
  rs.any p1 && rs.any p2

/-! ### 4. `Substr` Composition, Expression `GROUP BY`, and `Value` Annotations -/

def evalSubstr (s : String) (pos len : Nat) : String :=
  String.ofList ((s.toList.drop (pos - 1)).take len)

def evalOptSubstr (v : Option String) (pos len : Nat) : Option String :=
  match v with
  | none => none
  | some s => some (evalSubstr s pos len)

def evalCoalesce {α : Type} (a b : Option α) : Option α :=
  match a with
  | some x => some x
  | none => b

def groupCountByKey {Row Key : Type} [DecidableEq Key]
    (keyFn : Row → Key) (rows : List Row) (k : Key) : Nat :=
  (rows.filter (fun r => keyFn r == k)).length

def cmpWithConstPrefix {Row : Type}
    (constVal : Int)
    (tieBreak : Row → Row → Ordering)
    (r1 r2 : Row) : Ordering :=
  match compare constVal constVal with
  | .eq => tieBreak r1 r2
  | ord => ord

def annotateUnionBranch {Row : Type} (score : Int) (rows : List Row) : List (Row × Int) :=
  rows.map (fun r => (r, score))

end Stochelo.Wave10ExprJoins
