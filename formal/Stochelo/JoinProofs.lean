import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Proofs
import Stochelo.Joins

namespace Stochelo

-- Section 1: Counterexamples demonstrating why naive JOIN & NULL compilation fails

theorem naive_inner_unsound_on_or :
    ∃ (baseRow : Row) (joined : Nat → Option Row),
      joined 0 = none ∧
      evalJoinFilterDjango
        (.or (.atom (.joined 0 "name") (.exact (.str "Ada")))
             (.atom (.base "title") (.exact (.str "B3"))))
        (baseRow, joined) = true := by
  refine ⟨fun c => if c == "title" then .str "B3" else .null, fun _ => none, rfl, ?_⟩
  decide

theorem naive_inner_unsound_on_exclude :
    ∃ (baseRow : Row) (joined : Nat → Option Row),
      joined 0 = none ∧
      evalJoinFilterDjango
        (.not (.atom (.joined 0 "name") (.exact (.str "Ada"))))
        (baseRow, joined) = true := by
  refine ⟨fun _ => .null, fun _ => none, rfl, ?_⟩
  decide

theorem naive_nonnull_col_exclude_unsound_on_left_join :
    ∃ (env : JoinedEnv),
      env.2 0 = none ∧
      (evalJoinSqlExpr (.not (.eq (.joined 0 "name") (.str "Ada"))) env).isTrue ≠
      evalJoinFilterDjango (.not (.atom (.joined 0 "name") (.exact (.str "Ada")))) env := by
  refine ⟨(fun _ => .null, fun _ => none), rfl, ?_⟩
  decide

-- Section 2: Universal Joined Filter Compiler Soundness

private theorem list_filter_idem_j {α : Type} (p : α → Bool) (xs : List α) :
    (xs.filter p).filter p = xs.filter p := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.filter]
    cases hp : p x with
    | false => exact ih
    | true => simp [hp, ih]

private theorem evalJoinLookupRaw_eq (c : ColRef) (lk : Lookup) (env : JoinedEnv) :
    evalJoinSqlExpr (compileJoinLookupRaw c lk) env = evalLookupTri (evalColRef env c) lk := by
  cases lk with
  | exact v => cases v <;> rfl
  | iexact _ | gt _ | gte _ | lt _ | lte _ | range _ _
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ => rfl
  | isNull flag => cases flag <;> rfl
  | inList vals =>
    simp only [compileJoinLookupRaw, evalLookupTri, Val.sqlInList]
    cases h : vals.filter (fun v => !v.isNull) with
    | nil => rfl
    | cons hd tl =>
      simp only [List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte, evalJoinSqlExpr, Val.sqlInList]
      have hfilter : (hd :: tl).filter (fun v => !v.isNull) = hd :: tl := by
        rw [← h]
        exact list_filter_idem_j (fun v => !v.isNull) vals
      rw [hfilter]

private theorem evalColRef_nonNull_of_not_nullable (js : JoinedSchema) (env : JoinedEnv)
    (c : ColRef) (hwt : JoinedEnvWellTyped js env) (hNotNull : js.colRefNullable c = false) :
    evalColRef env c ≠ .null := by
  cases c with
  | base col =>
    simp only [JoinedSchema.colRefNullable] at hNotNull
    exact hwt.1 col hNotNull
  | joined idx col =>
    simp only [JoinedSchema.colRefNullable] at hNotNull
    cases hJ : js.joins[idx]? with
    | none => simp [hJ] at hNotNull
    | some pair =>
      cases pair with
      | mk spec kind =>
        cases kind with
        | leftOuter => simp [hJ] at hNotNull
        | inner =>
          simp only [hJ] at hNotNull
          have hTarget := hwt.2 idx spec .inner hJ
          cases hEnv : env.2 idx with
          | none =>
            rw [hEnv] at hTarget
            cases hTarget
          | some targetRow =>
            rw [hEnv] at hTarget
            simp only [evalColRef, hEnv]
            exact hTarget col hNotNull

private theorem evalLookupTri_nonNull_twoValued_j (v : Val) (lk : Lookup)
    (hNonNull : v ≠ .null) (hwf : LookupWellFormed lk) :
    evalLookupTri v lk = TriBool.ofBool (evalLookupTri v lk).isTrue := by
  let s : TableSchema := { table := "t", columns := [{ name := "c", nullable := false }] }
  let r : Row := fun _ => v
  have hwt : RowWellTyped s r := by
    intro col hcol
    exact hNonNull
  have h := compileFilter_negated_exact s (.atom "c" lk) r hwt hwf
  simp only [compileFilter, TableSchema.isNullable, s, List.find?, beq_self_eq_true,
    Bool.true_and, Bool.false_and, Bool.false_eq_true, ↓reduceIte, evalFilterDjango] at h
  have hraw : evalSqlExpr (compileLookupRaw "c" lk) r = evalLookupTri (r "c") lk := by
    cases lk with
    | exact x => cases x <;> rfl
    | iexact _ | gt _ | gte _ | lt _ | lte _ | range _ _
    | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ => rfl
    | isNull flag => cases flag <;> rfl
    | inList vals =>
      simp only [compileLookupRaw, evalLookupTri, Val.sqlInList]
      cases hf : vals.filter (fun x => !x.isNull) with
      | nil => rfl
      | cons hd tl =>
        simp only [List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte, evalSqlExpr, Val.sqlInList]
        have hidem : (hd :: tl).filter (fun x => !x.isNull) = hd :: tl := by
          rw [← hf]; exact list_filter_idem_j (fun x => !x.isNull) vals
        rw [hidem]
  rw [hraw] at h
  exact h

private theorem evalLookupTri_null_canUnknown_j (lk : Lookup)
    (hCan : lookupCanReturnUnknown lk = true) :
    (evalLookupTri .null lk).isTrue = false := by
  cases lk with
  | exact rhs =>
    cases rhs with
    | null => simp [lookupCanReturnUnknown] at hCan
    | int _ | str _ | bool _ => rfl
  | inList vals =>
    simp only [evalLookupTri, Val.sqlInList]
    cases vals.filter (fun x => !x.isNull) <;> rfl
  | isNull _ => simp [lookupCanReturnUnknown] at hCan
  | range _ _ => rfl
  | iexact _ | gt _ | gte _ | lt _ | lte _
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ => rfl

private theorem evalLookupTri_cannotUnknown_j (v : Val) (lk : Lookup)
    (hCannot : lookupCanReturnUnknown lk = false) :
    evalLookupTri v lk = TriBool.ofBool (evalLookupTri v lk).isTrue := by
  cases lk with
  | exact rhs =>
    cases rhs with
    | null => simp [evalLookupTri, TriBool.isTrue_ofBool]
    | int _ | str _ | bool _ => simp [lookupCanReturnUnknown] at hCannot
  | isNull flag => cases flag <;> simp [evalLookupTri, TriBool.isTrue_ofBool]
  | inList vals =>
    simp only [lookupCanReturnUnknown, Bool.not_eq_false'] at hCannot
    simp only [evalLookupTri, Val.sqlInList]
    cases hf : vals.filter (fun x => !x.isNull) with
    | nil => rfl
    | cons _ _ => simp [hf] at hCannot
  | iexact _ | gt _ | gte _ | lt _ | lte _ | range _ _
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ =>
    simp [lookupCanReturnUnknown] at hCannot

theorem compileJoinFilter_negated_exact (js : JoinedSchema) (node : JoinFilterNode)
    (env : JoinedEnv) (hwt : JoinedEnvWellTyped js env) (hwf : JoinFilterWellFormed node) :
    evalJoinSqlExpr (compileJoinFilter js true node) env =
      TriBool.ofBool (evalJoinFilterDjango node env) := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | and l r ihl ihr =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [ihl hwf.1, ihr hwf.2, TriBool.and_ofBool]
  | or l r ihl ihr =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [ihl hwf.1, ihr hwf.2, TriBool.or_ofBool]
  | not inner ih =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [ih hwf, TriBool.not_ofBool]
  | atom c lk =>
    simp only [compileJoinFilter, evalJoinFilterDjango]
    cases hNull : js.colRefNullable c with
    | false =>
      simp only [Bool.true_and, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      rw [evalJoinLookupRaw_eq]
      exact evalLookupTri_nonNull_twoValued_j (evalColRef env c) lk
        (evalColRef_nonNull_of_not_nullable js env c hwt hNull) hwf
    | true =>
      cases hCan : lookupCanReturnUnknown lk with
      | false =>
        simp only [Bool.true_and, Bool.false_eq_true, ↓reduceIte]
        rw [evalJoinLookupRaw_eq]
        exact evalLookupTri_cannotUnknown_j (evalColRef env c) lk hCan
      | true =>
        simp only [Bool.true_and, ↓reduceIte, evalJoinSqlExpr]
        rw [evalJoinLookupRaw_eq]
        cases hVal : evalColRef env c with
        | null =>
          have hFalse := evalLookupTri_null_canUnknown_j lk hCan
          rw [hFalse]
          simp [Val.isNull, TriBool.ofBool, TriBool.and]
          cases evalLookupTri .null lk <;> rfl
        | int _ | str _ | bool _ =>
          have hNe : evalColRef env c ≠ .null := by rw [hVal]; intro h; cases h
          have hTwo := evalLookupTri_nonNull_twoValued_j (evalColRef env c) lk hNe hwf
          rw [hVal] at hTwo
          rw [hTwo]
          simp only [Val.isNull, Bool.not_false, TriBool.ofBool]
          cases (evalLookupTri _ lk).isTrue <;> rfl

theorem compileJoinFilter_sound (js : JoinedSchema) (node : JoinFilterNode) (env : JoinedEnv)
    (hwt : JoinedEnvWellTyped js env) (hwf : JoinFilterWellFormed node) :
    (evalJoinSqlExpr (compileJoinFilter js false node) env).isTrue =
      evalJoinFilterDjango node env := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | atom c lk =>
    simp only [compileJoinFilter, Bool.false_and, Bool.false_eq_true, ↓reduceIte,
      evalJoinFilterDjango]
    rw [evalJoinLookupRaw_eq]
  | and l r ihl ihr =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [TriBool.isTrue_and, ihl hwf.1, ihr hwf.2]
  | or l r ihl ihr =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [TriBool.isTrue_or, ihl hwf.1, ihr hwf.2]
  | not inner _ =>
    simp only [compileJoinFilter, evalJoinSqlExpr, evalJoinFilterDjango]
    rw [compileJoinFilter_negated_exact js inner env hwt hwf, TriBool.not_ofBool,
      TriBool.isTrue_ofBool]

-- Section 3: INNER JOIN Promotion Soundness (Strict Filters and Non-Nullable FKs)

private theorem evalLookupTri_null_false_of_rejectsNull (lk : Lookup)
    (hRej : lookupRejectsNull lk = true) :
    (evalLookupTri .null lk).isTrue = false := by
  cases lk with
  | exact v =>
    cases v with
    | null => simp [lookupRejectsNull] at hRej
    | int _ | str _ | bool _ => rfl
  | inList vals =>
    simp only [evalLookupTri, Val.sqlInList]
    cases vals.filter (fun x => !x.isNull) <;> rfl
  | isNull flag =>
    cases flag with
    | true => simp [lookupRejectsNull] at hRej
    | false => rfl
  | range _ _ => rfl
  | iexact _ | gt _ | gte _ | lt _ | lte _
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ => rfl

theorem strict_filter_rejects_missing_join (targetIdx : Nat) (node : JoinFilterNode)
    (env : JoinedEnv) (hStrict : joinStrictInFilter targetIdx node = true)
    (hMissing : env.2 targetIdx = none) :
    evalJoinFilterDjango node env = false := by
  induction node with
  | alwaysTrue | alwaysFalse | or _ _ | not _ =>
    simp [joinStrictInFilter] at hStrict
  | atom c lk =>
    cases c with
    | base _ => simp [joinStrictInFilter] at hStrict
    | joined idx col =>
      simp only [joinStrictInFilter, Bool.and_eq_true, beq_iff_eq] at hStrict
      rcases hStrict with ⟨rfl, hRej⟩
      simp only [evalJoinFilterDjango, evalColRef, hMissing]
      exact evalLookupTri_null_false_of_rejectsNull lk hRej
  | and l r ihl ihr =>
    simp only [joinStrictInFilter, Bool.or_eq_true] at hStrict
    simp only [evalJoinFilterDjango]
    rcases hStrict with hl | hr
    · rw [ihl hl]; rfl
    · rw [ihr hr]; simp

theorem strict_filter_inner_eq_left (targetIdx : Nat) (node : JoinFilterNode)
    (envs : List JoinedEnv) (hStrict : joinStrictInFilter targetIdx node = true) :
    (envs.filter (fun env => env.2 targetIdx |>.isSome)).filter
      (fun env => evalJoinFilterDjango node env) =
    envs.filter (fun env => evalJoinFilterDjango node env) := by
  induction envs with
  | nil => rfl
  | cons env rest ih =>
    simp only [List.filter_cons]
    cases hOpt : env.2 targetIdx with
    | some row =>
      simp only [Option.isSome_some, ↓reduceIte, List.filter_cons]
      cases evalJoinFilterDjango node env <;> simp [ih]
    | none =>
      have hFalse := strict_filter_rejects_missing_join targetIdx node env hStrict hOpt
      simp [hFalse, ih]

theorem nonNullFk_inner_eq_left (targetIdx : Nat) (envs : List JoinedEnv)
    (hRefIntegrity : ∀ env ∈ envs, (env.2 targetIdx).isSome = true) :
    envs.filter (fun env => (env.2 targetIdx).isSome) = envs := by
  induction envs with
  | nil => rfl
  | cons env rest ih =>
    have hHead := hRefIntegrity env (List.mem_cons_self ..)
    have hTail : ∀ e ∈ rest, (e.2 targetIdx).isSome = true :=
      fun e he => hRefIntegrity e (List.mem_cons_of_mem env he)
    simp [hHead, ih hTail]

-- Section 4: Parameter Bijection & Single-Hop Join Router Soundness

theorem renderJoinExpr_placeholder_bijection (dialect : Dialect) (js : JoinedSchema)
    (expr : JoinSqlExpr) :
    countParamTokens (renderJoinExprTokens dialect js expr) =
      (materializeSql (renderJoinExprTokens dialect js expr)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length (renderJoinExprTokens dialect js expr)

theorem routeSingleHopJoin_sound (req : SingleHopJoinRequest) :
    routeSingleHopJoin req = .native ↔ SupportedSingleHopJoin req := by
  cases req with
  | mk v1 v2 v3 v4 v5 v6 v7 v8 v9 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;>
      cases v6 <;> cases v7 <;> cases v8 <;> cases v9 <;>
      simp [routeSingleHopJoin, SupportedSingleHopJoin]

end Stochelo
