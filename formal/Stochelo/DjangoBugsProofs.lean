import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Proofs
import Stochelo.Joins
import Stochelo.JoinProofs

namespace Stochelo

-- Section 1: Concrete Counterexample Schemas, Rows, and Upstream Django 6.0.11 SQL ASTs

def bug1BookSchema : TableSchema :=
  { table := "book"
    columns :=
      [ { name := "id", nullable := false }
      , { name := "title", nullable := false }
      , { name := "author_id", nullable := true }
      ] }

def bug1AuthorSchema : TableSchema :=
  { table := "author"
    columns :=
      [ { name := "id", nullable := false }
      , { name := "name", nullable := false }
      , { name := "country", nullable := true }
      ] }

def bug1JoinSpec : JoinSpec :=
  { fkCol := "author_id"
    targetTable := "author"
    targetAlias := "j1"
    targetPkCol := "id"
    fkNullable := true
    targetSchema := bug1AuthorSchema }

def bug1JoinedSchema : JoinedSchema :=
  { baseSchema := bug1BookSchema
    joins := [(bug1JoinSpec, .leftOuter)] }

def bug1RowB1 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 1
      | "title" => .str "B1"
      | "author_id" => .int 1
      | _ => .null
  , fun idx =>
      if idx == 0 then
        some (fun c =>
          match c with
          | "id" => .int 1
          | "name" => .str "Ada"
          | "country" => .str "UK"
          | _ => .null)
      else none )

def bug1RowB2 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 2
      | "title" => .str "B2"
      | "author_id" => .int 2
      | _ => .null
  , fun idx =>
      if idx == 0 then
        some (fun c =>
          match c with
          | "id" => .int 2
          | "name" => .str "Bob"
          | "country" => .null
          | _ => .null)
      else none )

def bug1RowB3 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 3
      | "title" => .str "B3"
      | "author_id" => .null
      | _ => .null
  , fun _ => none )

def bug1Rows : List JoinedEnv := [bug1RowB1, bug1RowB2, bug1RowB3]

/-- Bug 1 Query A: `~Q(author__country=None) | ~Q(author__name="Ada")`. -/
def bug1QueryA : JoinFilterNode :=
  .or
    (.not (.atom (.joined 0 "country") (.exact .null)))
    (.not (.atom (.joined 0 "name") (.exact (.str "Ada"))))

/-- Bug 1 Query B: `~Q(author__name="Ada") | ~Q(author__country=None)`. -/
def bug1QueryB : JoinFilterNode :=
  .or
    (.not (.atom (.joined 0 "name") (.exact (.str "Ada"))))
    (.not (.atom (.joined 0 "country") (.exact .null)))

/-- Exact WHERE SQL AST emitted by Django 6.0.11 for Bug 1 Query A:
    child 1 demotes `author` to INNER JOIN, causing child 2 to omit `author.name IS NOT NULL`
    before the enclosing OR promotes `author` back to LEFT OUTER JOIN. -/
def djangoBug1QueryASql : JoinSqlExpr :=
  .or
    (.not (.isNull (.joined 0 "country")))
    (.not (.eq (.joined 0 "name") (.str "Ada")))

/-- Exact WHERE SQL AST emitted by Django 6.0.11 for Bug 1 Query B:
    child 1 executes while `author` is still LEFT OUTER JOIN, so `author.name IS NOT NULL` is emitted. -/
def djangoBug1QueryBSql : JoinSqlExpr :=
  .or
    (.not (.and (.eq (.joined 0 "name") (.str "Ada")) (.isNotNull (.joined 0 "name"))))
    (.not (.isNull (.joined 0 "country")))

def bug2VolumeSchema : TableSchema :=
  { table := "volume"
    columns :=
      [ { name := "id", nullable := false }
      , { name := "title", nullable := false }
      , { name := "writer_id", nullable := true }
      ] }

def bug2WriterSchema : TableSchema :=
  { table := "writer"
    columns :=
      [ { name := "id", nullable := false }
      , { name := "name", nullable := false }
      ] }

def bug2JoinSpec : JoinSpec :=
  { fkCol := "writer_id"
    targetTable := "writer"
    targetAlias := "j1"
    targetPkCol := "id"
    fkNullable := true
    targetSchema := bug2WriterSchema }

def bug2JoinedSchema : JoinedSchema :=
  { baseSchema := bug2VolumeSchema
    joins := [(bug2JoinSpec, .leftOuter)] }

def bug2RowV1 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 1
      | "title" => .str "V1"
      | "writer_id" => .int 1
      | _ => .null
  , fun idx =>
      if idx == 0 then
        some (fun c =>
          match c with
          | "id" => .int 1
          | "name" => .str "W1"
          | _ => .null)
      else none )

def bug2RowV2 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 2
      | "title" => .str "V2"
      | "writer_id" => .int 2
      | _ => .null
  , fun idx =>
      if idx == 0 then
        some (fun c =>
          match c with
          | "id" => .int 2
          | "name" => .str "W2"
          | _ => .null)
      else none )

def bug2RowV3 : JoinedEnv :=
  ( fun c =>
      match c with
      | "id" => .int 3
      | "title" => .str "V3"
      | "writer_id" => .null
      | _ => .null
  , fun _ => none )

def bug2Rows : List JoinedEnv := [bug2RowV1, bug2RowV2, bug2RowV3]

def bug2Atom : JoinFilterNode :=
  .atom (.joined 0 "name") (.exact (.str "W1"))

/-- Bug 2 Query A: `~Q(~Q(writer__name="W1") & Q(writer__name="W1"))`. -/
def bug2QueryA : JoinFilterNode :=
  .not (.and (.not bug2Atom) bug2Atom)

/-- Bug 2 Query B: `Q(writer__name="W1") | ~Q(writer__name="W1")`. -/
def bug2QueryB : JoinFilterNode :=
  .or bug2Atom (.not bug2Atom)

/-- Exact WHERE SQL AST emitted by Django 6.0.11 for Bug 2 Query A:
    doubly-negated child 1 flips `current_negated` to False and demotes `writer` to INNER JOIN,
    causing child 2 to omit `writer.name IS NOT NULL` before the enclosing negated AND promotes
    `writer` back to LEFT OUTER JOIN. -/
def djangoBug2QueryASql : JoinSqlExpr :=
  .not
    (.and
      (.not (.eq (.joined 0 "name") (.str "W1")))
      (.eq (.joined 0 "name") (.str "W1")))

/-- Exact WHERE SQL AST emitted by Django 6.0.11 for Bug 2 Query B:
    `writer` stays LEFT OUTER JOIN when `~Q(writer__name="W1")` is built, so `IS NOT NULL` is emitted. -/
def djangoBug2QueryBSql : JoinSqlExpr :=
  .or
    (.eq (.joined 0 "name") (.str "W1"))
    (.not (.and (.eq (.joined 0 "name") (.str "W1")) (.isNotNull (.joined 0 "name"))))

-- Section 2: Constructive Counterexample Proofs for Upstream Django 6.0.11 Bugs

theorem django_bug1_or_non_commutative :
    ∃ (rows : List JoinedEnv),
      (rows.filter (fun env => (evalJoinSqlExpr djangoBug1QueryASql env).isTrue)).map
        (fun env => env.1 "title") ≠
      (rows.filter (fun env => (evalJoinSqlExpr djangoBug1QueryBSql env).isTrue)).map
        (fun env => env.1 "title") ∧
      evalJoinSqlExpr djangoBug1QueryASql bug1RowB3 = .u ∧
      evalJoinSqlExpr djangoBug1QueryBSql bug1RowB3 = .t ∧
      evalJoinFilterDjango bug1QueryA bug1RowB3 = true ∧
      evalJoinFilterDjango bug1QueryB bug1RowB3 = true := by
  refine ⟨bug1Rows, ?_, ?_, ?_, ?_, ?_⟩ <;> decide

theorem django_bug2_tautology_drops_null_fk :
    ∃ (env : JoinedEnv),
      env.2 0 = none ∧
      evalJoinSqlExpr djangoBug2QueryASql env = .u ∧
      (evalJoinSqlExpr djangoBug2QueryASql env).isTrue = false ∧
      evalJoinSqlExpr djangoBug2QueryBSql env = .t ∧
      evalJoinFilterDjango bug2QueryA env = true ∧
      evalJoinFilterDjango bug2QueryB env = true := by
  refine ⟨bug2RowV3, rfl, ?_, ?_, ?_, ?_, ?_⟩ <;> decide

-- Section 3: Universal Algebraic Laws for Stochelo's Joined Filter Compiler

theorem stochelo_compileJoinFilter_or_comm (js : JoinedSchema) (underNeg : Bool)
    (a b : JoinFilterNode) (env : JoinedEnv) :
    evalJoinSqlExpr (compileJoinFilter js underNeg (.or a b)) env =
    evalJoinSqlExpr (compileJoinFilter js underNeg (.or b a)) env := by
  simp only [compileJoinFilter, evalJoinSqlExpr]
  exact TriBool.or_comm _ _

theorem stochelo_chooseJoinKind_or_comm (fkNullable : Bool) (targetIdx : Nat)
    (a b : JoinFilterNode) :
    chooseJoinKind fkNullable targetIdx (.or a b) =
    chooseJoinKind fkNullable targetIdx (.or b a) := by
  rfl

theorem stochelo_compileJoinFilter_demorgan_and (js : JoinedSchema) (underNeg : Bool)
    (a b : JoinFilterNode) (env : JoinedEnv) :
    evalJoinSqlExpr (compileJoinFilter js underNeg (.not (.and a b))) env =
    evalJoinSqlExpr (compileJoinFilter js underNeg (.or (.not a) (.not b))) env := by
  simp only [compileJoinFilter, evalJoinSqlExpr]
  exact TriBool.deMorgan_and _ _

theorem stochelo_compileJoinFilter_demorgan_or (js : JoinedSchema) (underNeg : Bool)
    (a b : JoinFilterNode) (env : JoinedEnv) :
    evalJoinSqlExpr (compileJoinFilter js underNeg (.not (.or a b))) env =
    evalJoinSqlExpr (compileJoinFilter js underNeg (.and (.not a) (.not b))) env := by
  simp only [compileJoinFilter, evalJoinSqlExpr]
  exact TriBool.deMorgan_or _ _

theorem stochelo_compileJoinFilter_excluded_middle (js : JoinedSchema) (p : JoinFilterNode)
    (env : JoinedEnv) (hwt : JoinedEnvWellTyped js env) (hwf : JoinFilterWellFormed p) :
    evalJoinSqlExpr (compileJoinFilter js false (.not (.and (.not p) p))) env = .t ∧
    (evalJoinSqlExpr (compileJoinFilter js false (.or p (.not p))) env).isTrue = true := by
  constructor
  · simp only [compileJoinFilter, evalJoinSqlExpr]
    rw [compileJoinFilter_negated_exact js p env hwt hwf, TriBool.not_ofBool, TriBool.and_ofBool]
    cases evalJoinFilterDjango p env <;> rfl
  · rw [compileJoinFilter_sound js (.or p (.not p)) env hwt ⟨hwf, hwf⟩]
    simp only [evalJoinFilterDjango]
    cases evalJoinFilterDjango p env <;> rfl

theorem stochelo_compileJoinFilter_double_neg (js : JoinedSchema) (p : JoinFilterNode)
    (env : JoinedEnv) (hwt : JoinedEnvWellTyped js env) (hwf : JoinFilterWellFormed p) :
    (evalJoinSqlExpr (compileJoinFilter js false (.not (.not p))) env).isTrue =
    (evalJoinSqlExpr (compileJoinFilter js false p) env).isTrue := by
  rw [compileJoinFilter_sound js (.not (.not p)) env hwt hwf,
      compileJoinFilter_sound js p env hwt hwf]
  simp only [evalJoinFilterDjango, Bool.not_not]

-- Section 4: Stochelo Correctness on Both Concrete Counterexamples and Universally

theorem stochelo_bug1_or_commutative :
    (∀ env,
      evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryA) env =
      evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryB) env) ∧
    (∀ env, JoinedEnvWellTyped bug1JoinedSchema env →
      (evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryA) env).isTrue =
        evalJoinFilterDjango bug1QueryA env ∧
      (evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryB) env).isTrue =
        evalJoinFilterDjango bug1QueryB env) ∧
    evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryA) bug1RowB3 = .t ∧
    evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryB) bug1RowB3 = .t := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro env
    exact stochelo_compileJoinFilter_or_comm bug1JoinedSchema false
      (.not (.atom (.joined 0 "country") (.exact .null)))
      (.not (.atom (.joined 0 "name") (.exact (.str "Ada"))))
      env
  · intro env hwt
    have hwfA : JoinFilterWellFormed bug1QueryA := ⟨trivial, trivial⟩
    have hwfB : JoinFilterWellFormed bug1QueryB := ⟨trivial, trivial⟩
    exact ⟨compileJoinFilter_sound bug1JoinedSchema bug1QueryA env hwt hwfA,
           compileJoinFilter_sound bug1JoinedSchema bug1QueryB env hwt hwfB⟩
  · decide
  · decide

theorem stochelo_bug2_tautology_preserves_all_rows :
    (∀ env,
      evalJoinSqlExpr (compileJoinFilter bug2JoinedSchema false bug2QueryA) env = .t) ∧
    (∀ js a b env,
      evalJoinSqlExpr (compileJoinFilter js false (.not (.and a b))) env =
      evalJoinSqlExpr (compileJoinFilter js false (.or (.not a) (.not b))) env) ∧
    (∀ env, JoinedEnvWellTyped bug2JoinedSchema env →
      (evalJoinSqlExpr (compileJoinFilter bug2JoinedSchema false bug2QueryA) env).isTrue =
      (evalJoinSqlExpr (compileJoinFilter bug2JoinedSchema false bug2QueryB) env).isTrue) := by
  refine ⟨?_, ?_, ?_⟩
  · intro env
    simp only [bug2QueryA, bug2Atom, compileJoinFilter, JoinedSchema.colRefNullable,
      bug2JoinedSchema, List.getElem?_cons_zero, lookupCanReturnUnknown,
      Bool.and_self, ↓reduceIte, compileJoinLookupRaw, evalJoinSqlExpr]
    cases hVal : evalColRef env (.joined 0 "name") with
    | null => rfl
    | int n => rfl
    | bool b => rfl
    | str s =>
      simp only [Val.sqlEq, Val.isNull, Bool.not_false, TriBool.ofBool]
      cases decide (Val.str s = Val.str "W1") <;> rfl
  · intro js a b env
    exact stochelo_compileJoinFilter_demorgan_and js false a b env
  · intro env hwt
    have h := stochelo_compileJoinFilter_excluded_middle bug2JoinedSchema bug2Atom env hwt trivial
    rw [show bug2QueryA = .not (.and (.not bug2Atom) bug2Atom) from rfl,
        show bug2QueryB = .or bug2Atom (.not bug2Atom) from rfl, h.1, h.2]
    rfl

theorem stochelo_bug1_rowset_exact :
    (bug1Rows.filter (fun env =>
      (evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryA) env).isTrue)).map
        (fun env => env.1 "title") = [.str "B1", .str "B2", .str "B3"] ∧
    (bug1Rows.filter (fun env =>
      (evalJoinSqlExpr (compileJoinFilter bug1JoinedSchema false bug1QueryB) env).isTrue)).map
        (fun env => env.1 "title") = [.str "B1", .str "B2", .str "B3"] ∧
    (bug1Rows.filter (fun env =>
      (evalJoinSqlExpr djangoBug1QueryASql env).isTrue)).map
        (fun env => env.1 "title") = [.str "B1", .str "B2"] ∧
    (bug1Rows.filter (fun env =>
      (evalJoinSqlExpr djangoBug1QueryBSql env).isTrue)).map
        (fun env => env.1 "title") = [.str "B1", .str "B2", .str "B3"] := by
  decide

theorem stochelo_bug2_rowset_exact :
    (bug2Rows.filter (fun env =>
      (evalJoinSqlExpr (compileJoinFilter bug2JoinedSchema false bug2QueryA) env).isTrue)).map
        (fun env => env.1 "title") = [.str "V1", .str "V2", .str "V3"] ∧
    (bug2Rows.filter (fun env =>
      (evalJoinSqlExpr (compileJoinFilter bug2JoinedSchema false bug2QueryB) env).isTrue)).map
        (fun env => env.1 "title") = [.str "V1", .str "V2", .str "V3"] ∧
    (bug2Rows.filter (fun env =>
      (evalJoinSqlExpr djangoBug2QueryASql env).isTrue)).map
        (fun env => env.1 "title") = [.str "V1", .str "V2"] ∧
    (bug2Rows.filter (fun env =>
      (evalJoinSqlExpr djangoBug2QueryBSql env).isTrue)).map
        (fun env => env.1 "title") = [.str "V1", .str "V2", .str "V3"] := by
  decide

end Stochelo
