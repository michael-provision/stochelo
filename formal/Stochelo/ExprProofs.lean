import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Proofs
import Stochelo.Joins
import Stochelo.JoinProofs
import Stochelo.Expressions

namespace Stochelo

-- Theorem E1: Static scalar-expression nullability analysis is sound

private theorem evalColRef_nonNull_of_not_nullable_e (js : JoinedSchema) (env : JoinedEnv)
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
          | none => rw [hEnv] at hTarget; cases hTarget
          | some targetRow =>
            rw [hEnv] at hTarget
            simp only [evalColRef, hEnv]
            exact hTarget col hNotNull

mutual
  theorem scalarExpr_nonNull_sound (js : JoinedSchema) (env : JoinedEnv)
      (hwt : JoinedEnvWellTyped js env) :
      ∀ (e : ScalarExpr),
        ScalarExprWellTyped e env →
        scalarExprCanBeNull js e = false →
        evalScalarExpr e env ≠ .null
    | .col cref, _, hCan =>
      evalColRef_nonNull_of_not_nullable_e js env cref hwt hCan
    | .lit v, _, hCan => by
      cases v with
      | null => simp [scalarExprCanBeNull, Val.isNull] at hCan
      | int _ | str _ | bool _ => intro h; cases h
    | .binOp op l r, hEt, hCan => by
      simp only [scalarExprCanBeNull, Bool.or_eq_false_iff] at hCan
      rcases hEt with ⟨hlWt, hrWt, hlInt, hrInt⟩
      have hlNe := scalarExpr_nonNull_sound js env hwt l hlWt hCan.1
      have hrNe := scalarExpr_nonNull_sound js env hwt r hrWt hCan.2
      rcases hlInt hlNe with ⟨x, hx⟩
      rcases hrInt hrNe with ⟨y, hy⟩
      simp only [evalScalarExpr, hx, hy, evalArithOp]
      cases op <;> intro h <;> cases h
    | .coalesce args, hEt, hCan =>
      coalesce_nonNull_sound js env hwt args hEt hCan

  theorem coalesce_nonNull_sound (js : JoinedSchema) (env : JoinedEnv)
      (hwt : JoinedEnvWellTyped js env) :
      ∀ (args : List ScalarExpr),
        ScalarExprWellTyped.argsWellTyped args env →
        scalarExprCanBeNull.canBeNullList js args = false →
        evalScalarExpr.evalCoalesce args env ≠ .null
    | [], _, hCan => by
      simp [scalarExprCanBeNull.canBeNullList] at hCan
    | e :: rest, hEt, hCan => by
      simp only [scalarExprCanBeNull.canBeNullList, Bool.and_eq_false_iff] at hCan
      simp only [evalScalarExpr.evalCoalesce]
      cases hNull : (evalScalarExpr e env).isNull with
      | false =>
        cases hv : evalScalarExpr e env with
        | null => simp [hv, Val.isNull] at hNull
        | int _ | str _ | bool _ => simp
      | true =>
        cases hCan with
        | inl hE =>
          have hNe := scalarExpr_nonNull_sound js env hwt e hEt.1 hE
          cases hv : evalScalarExpr e env with
          | null => exact absurd hv hNe
          | int _ | str _ | bool _ => simp [hv, Val.isNull] at hNull
        | inr hRest =>
          simp only [↓reduceIte]
          exact coalesce_nonNull_sound js env hwt rest hEt.2 hRest
end

-- Theorem E2: Counterexample proving naive NOT (col1 = col2) fails on NULL under exclude(col=F(...))

theorem naive_expr_exclude_unsound_on_null :
    ∃ (env : JoinedEnv),
      (evalExprSql (.not (.cmp .eq (.col (.base "score")) (.col (.base "bonus")))) env).isTrue ≠
      evalExprFilterDjango
        (.not (.cmp .eq (.col (.base "score")) (.col (.base "bonus")))) env := by
  refine ⟨(fun c => if c == "score" then .int 10 else .null, fun _ => none), ?_⟩
  decide

-- Theorem E3: Universal Expression-Filter Compiler Soundness (F, Value, +, -, *, Coalesce)

private theorem evalCmpOp_nonNull_twoValued (op : CmpOp) (a b : Val)
    (ha : a ≠ .null) (hb : b ≠ .null) :
    evalCmpOp op a b = TriBool.ofBool (evalCmpOp op a b).isTrue := by
  cases op with
  | eq =>
    cases a with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases b with
      | null => contradiction
      | int _ | str _ | bool _ => simp [evalCmpOp, Val.sqlEq, TriBool.isTrue_ofBool]
  | gt =>
    cases a with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases b with
      | null => contradiction
      | int _ | str _ | bool _ =>
        simp only [evalCmpOp, Val.sqlGt]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | gte =>
    cases a with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases b with
      | null => contradiction
      | int _ | str _ | bool _ =>
        simp only [evalCmpOp, Val.sqlGte]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | lt =>
    cases a with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases b with
      | null => contradiction
      | int _ | str _ | bool _ =>
        simp only [evalCmpOp, Val.sqlLt]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | lte =>
    cases a with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases b with
      | null => contradiction
      | int _ | str _ | bool _ =>
        simp only [evalCmpOp, Val.sqlLte]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl

private theorem evalCmpOp_null_left (op : CmpOp) (b : Val) :
    evalCmpOp op .null b = .u := by
  cases op <;> rfl

private theorem evalCmpOp_null_right (op : CmpOp) (a : Val) :
    evalCmpOp op a .null = .u := by
  cases op <;> cases a <;> rfl

theorem compileExprFilter_negated_exact (js : JoinedSchema) (node : ExprFilterNode)
    (env : JoinedEnv) (hwt : JoinedEnvWellTyped js env) (hEt : ExprFilterWellTyped node env) :
    evalExprSql (compileExprFilter js true node) env =
      TriBool.ofBool (evalExprFilterDjango node env) := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | isNull e flag =>
    cases flag <;> simp [compileExprFilter, evalExprSql, evalExprFilterDjango]
  | and l r ihl ihr =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [ihl hEt.1, ihr hEt.2, TriBool.and_ofBool]
  | or l r ihl ihr =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [ihl hEt.1, ihr hEt.2, TriBool.or_ofBool]
  | not inner ih =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [ih hEt, TriBool.not_ofBool]
  | cmp op l r =>
    simp only [compileExprFilter, ↓reduceIte, evalExprFilterDjango]
    cases hL : scalarExprCanBeNull js l with
    | false =>
      have hlNe := scalarExpr_nonNull_sound js env hwt l hEt.1 hL
      cases hR : scalarExprCanBeNull js r with
      | false =>
        have hrNe := scalarExpr_nonNull_sound js env hwt r hEt.2 hR
        simp only [Bool.false_eq_true, ↓reduceIte, evalExprSql]
        exact evalCmpOp_nonNull_twoValued op _ _ hlNe hrNe
      | true =>
        simp only [Bool.false_eq_true, ↓reduceIte, evalExprSql]
        cases hrVal : evalScalarExpr r env with
        | null =>
          rw [evalCmpOp_null_right]
          rfl
        | int _ | str _ | bool _ =>
          have hrNe : evalScalarExpr r env ≠ .null := by rw [hrVal]; intro h; cases h
          have hTwo := evalCmpOp_nonNull_twoValued op _ _ hlNe hrNe
          rw [hrVal] at hTwo
          rw [hTwo]
          simp only [Val.isNull, Bool.not_false, TriBool.ofBool]
          cases (evalCmpOp op _ _).isTrue <;> rfl
    | true =>
      cases hR : scalarExprCanBeNull js r with
      | false =>
        have hrNe := scalarExpr_nonNull_sound js env hwt r hEt.2 hR
        simp only [Bool.false_eq_true, ↓reduceIte, evalExprSql]
        cases hlVal : evalScalarExpr l env with
        | null =>
          rw [evalCmpOp_null_left]
          rfl
        | int _ | str _ | bool _ =>
          have hlNe : evalScalarExpr l env ≠ .null := by rw [hlVal]; intro h; cases h
          have hTwo := evalCmpOp_nonNull_twoValued op _ _ hlNe hrNe
          rw [hlVal] at hTwo
          rw [hTwo]
          simp only [Val.isNull, Bool.not_false, TriBool.ofBool]
          cases (evalCmpOp op _ _).isTrue <;> rfl
      | true =>
        simp only [↓reduceIte, evalExprSql]
        cases hlVal : evalScalarExpr l env with
        | null =>
          rw [evalCmpOp_null_left]
          cases evalScalarExpr r env <;> rfl
        | int _ | str _ | bool _ =>
          cases hrVal : evalScalarExpr r env with
          | null =>
            rw [evalCmpOp_null_right]
            rfl
          | int _ | str _ | bool _ =>
            have hlNe : evalScalarExpr l env ≠ .null := by rw [hlVal]; intro h; cases h
            have hrNe : evalScalarExpr r env ≠ .null := by rw [hrVal]; intro h; cases h
            have hTwo := evalCmpOp_nonNull_twoValued op _ _ hlNe hrNe
            rw [hlVal, hrVal] at hTwo
            rw [hTwo]
            simp only [Val.isNull, Bool.not_false, TriBool.ofBool]
            cases (evalCmpOp op _ _).isTrue <;> rfl

theorem compileExprFilter_sound (js : JoinedSchema) (node : ExprFilterNode) (env : JoinedEnv)
    (hwt : JoinedEnvWellTyped js env) (hEt : ExprFilterWellTyped node env) :
    (evalExprSql (compileExprFilter js false node) env).isTrue =
      evalExprFilterDjango node env := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | cmp op l r =>
    simp [compileExprFilter, evalExprSql, evalExprFilterDjango]
  | isNull e flag =>
    cases flag <;> simp [compileExprFilter, evalExprSql, evalExprFilterDjango, TriBool.isTrue_ofBool]
  | and l r ihl ihr =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [TriBool.isTrue_and, ihl hEt.1, ihr hEt.2]
  | or l r ihl ihr =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [TriBool.isTrue_or, ihl hEt.1, ihr hEt.2]
  | not inner _ =>
    simp only [compileExprFilter, evalExprSql, evalExprFilterDjango]
    rw [compileExprFilter_negated_exact js inner env hwt hEt, TriBool.not_ofBool,
      TriBool.isTrue_ofBool]

-- Theorem E4 & E5: Aggregate empty-set and default-value laws

theorem countStar_empty : evalAggRaw .countStar [] = .int 0 := rfl

theorem countCol_empty (e : ScalarExpr) (d : Bool) : evalAggRaw (.countCol e d) [] = .int 0 := by
  cases d <;> rfl

theorem sum_empty_with_default (e : ScalarExpr) (d : Val) :
    evalAggWithDefault (.sum e) (some d) [] = d := rfl

theorem min_empty_with_default (e : ScalarExpr) (d : Val) :
    evalAggWithDefault (.min e) (some d) [] = d := rfl

theorem max_empty_with_default (e : ScalarExpr) (d : Val) :
    evalAggWithDefault (.max e) (some d) [] = d := rfl

-- Theorem E6: Count cardinality monotonicity: Count(DISTINCT e) <= Count(e) <= Count(*)

private theorem dedupVals_length_le (xs : List Val) : (dedupVals xs).length ≤ xs.length := by
  induction xs with
  | nil => simp [dedupVals]
  | cons x xs ih =>
    simp only [dedupVals, List.length_cons]
    split
    · omega
    · simp only [List.length_cons]; omega

theorem countCol_le_countStar (e : ScalarExpr) (envs : List JoinedEnv) :
    (nonNullVals e envs).length ≤ envs.length := by
  unfold nonNullVals
  calc
    ((envs.map (evalScalarExpr e)).filter (fun v => !v.isNull)).length
        ≤ (envs.map (evalScalarExpr e)).length := List.length_filter_le _ _
    _ = envs.length := List.length_map ..

theorem countDistinct_le_countCol (e : ScalarExpr) (envs : List JoinedEnv) :
    (dedupVals (nonNullVals e envs)).length ≤ (nonNullVals e envs).length :=
  dedupVals_length_le (nonNullVals e envs)

-- Theorem E7: Parameter bijection for expressions & aggregates, plus router soundness

theorem renderExprSql_placeholder_bijection (js : JoinedSchema) (expr : ExprSqlNode) :
    countParamTokens (renderExprSqlTokens js expr) =
      (materializeSql (renderExprSqlTokens js expr)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length (renderExprSqlTokens js expr)

theorem renderAgg_placeholder_bijection (js : JoinedSchema) (agg : AggFunc)
    (defaultVal : Option Val) (alias : String) :
    countParamTokens (renderAggTokens js agg defaultVal alias) =
      (materializeSql (renderAggTokens js agg defaultVal alias)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length (renderAggTokens js agg defaultVal alias)

theorem routeExprQuery_sound (req : ExprQueryRequest) :
    routeExprQuery req = .native ↔ SupportedExprQuery req := by
  cases req with
  | mk v1 v2 v3 v4 v5 v6 v7 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;> cases v6 <;> cases v7 <;>
      simp [routeExprQuery, SupportedExprQuery]

end Stochelo
