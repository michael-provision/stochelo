import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

-- Section 1: 3-Valued Logic (SQL TriBool) Laws

theorem TriBool.not_not (a : TriBool) : a.not.not = a := by
  cases a <;> rfl

theorem TriBool.and_comm (a b : TriBool) : TriBool.and a b = TriBool.and b a := by
  cases a <;> cases b <;> rfl

theorem TriBool.and_assoc (a b c : TriBool) :
    TriBool.and (TriBool.and a b) c = TriBool.and a (TriBool.and b c) := by
  cases a <;> cases b <;> cases c <;> rfl

theorem TriBool.or_comm (a b : TriBool) : TriBool.or a b = TriBool.or b a := by
  cases a <;> cases b <;> rfl

theorem TriBool.or_assoc (a b c : TriBool) :
    TriBool.or (TriBool.or a b) c = TriBool.or a (TriBool.or b c) := by
  cases a <;> cases b <;> cases c <;> rfl

theorem TriBool.deMorgan_and (a b : TriBool) :
    TriBool.not (TriBool.and a b) = TriBool.or (TriBool.not a) (TriBool.not b) := by
  cases a <;> cases b <;> rfl

theorem TriBool.deMorgan_or (a b : TriBool) :
    TriBool.not (TriBool.or a b) = TriBool.and (TriBool.not a) (TriBool.not b) := by
  cases a <;> cases b <;> rfl

theorem TriBool.isTrue_ofBool (b : Bool) : (TriBool.ofBool b).isTrue = b := by
  cases b <;> rfl

theorem TriBool.not_ofBool (b : Bool) : (TriBool.ofBool b).not = TriBool.ofBool (!b) := by
  cases b <;> rfl

theorem TriBool.and_ofBool (a b : Bool) :
    TriBool.and (TriBool.ofBool a) (TriBool.ofBool b) = TriBool.ofBool (a && b) := by
  cases a <;> cases b <;> rfl

theorem TriBool.or_ofBool (a b : Bool) :
    TriBool.or (TriBool.ofBool a) (TriBool.ofBool b) = TriBool.ofBool (a || b) := by
  cases a <;> cases b <;> rfl

theorem TriBool.isTrue_and (a b : TriBool) :
    (TriBool.and a b).isTrue = (a.isTrue && b.isTrue) := by
  cases a <;> cases b <;> rfl

theorem TriBool.isTrue_or (a b : TriBool) :
    (TriBool.or a b).isTrue = (a.isTrue || b.isTrue) := by
  cases a <;> cases b <;> rfl

-- Section 2: Counterexample showing why naive SQL NOT (col = v) is UNSOUND for Django exclude()

theorem naive_exclude_unsound_on_null :
    ∃ (row : Row),
      (evalSqlExpr (.not (.eq "tag" (.str "x"))) row).isTrue ≠
      evalFilterDjango (.not (.atom "tag" (.exact (.str "x")))) row := by
  refine ⟨fun _ => .null, ?_⟩
  decide

-- Section 3: Exactness of Guarded Lookups and Universal Compiler Soundness

private theorem list_filter_idem {α : Type} (p : α → Bool) (xs : List α) :
    (xs.filter p).filter p = xs.filter p := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.filter]
    cases hp : p x with
    | false => exact ih
    | true => simp [hp, ih]

private theorem evalLookupRaw_eq_evalLookupTri (col : String) (lk : Lookup) (row : Row) :
    evalSqlExpr (compileLookupRaw col lk) row = evalLookupTri (row col) lk := by
  cases lk with
  | exact v =>
    cases v <;> rfl
  | iexact s => rfl
  | gt v => rfl
  | gte v => rfl
  | lt v => rfl
  | lte v => rfl
  | inList vals =>
    simp only [compileLookupRaw, evalLookupTri, Val.sqlInList]
    cases h : vals.filter (fun v => !v.isNull) with
    | nil => rfl
    | cons hd tl =>
      simp only [List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte, evalSqlExpr, Val.sqlInList]
      have hfilter : (hd :: tl).filter (fun v => !v.isNull) = hd :: tl := by
        rw [← h]
        exact list_filter_idem (fun v => !v.isNull) vals
      rw [hfilter]
  | isNull flag =>
    cases flag <;> rfl
  | range lo hi => rfl
  | contains s => rfl
  | icontains s => rfl
  | startswith s => rfl
  | istartswith s => rfl
  | endswith s => rfl
  | iendswith s => rfl

private theorem evalLookupTri_nonNull_twoValued (v : Val) (lk : Lookup)
    (hNonNull : v ≠ .null) (hwf : LookupWellFormed lk) :
    evalLookupTri v lk = TriBool.ofBool (evalLookupTri v lk).isTrue := by
  cases lk with
  | exact rhs =>
    cases rhs with
    | null =>
      simp [evalLookupTri, TriBool.isTrue_ofBool]
    | int n =>
      cases v with
      | null => contradiction
      | int _ | str _ | bool _ => simp [evalLookupTri, Val.sqlEq, TriBool.isTrue_ofBool]
    | str s =>
      cases v with
      | null => contradiction
      | int _ | str _ | bool _ => simp [evalLookupTri, Val.sqlEq, TriBool.isTrue_ofBool]
    | bool b =>
      cases v with
      | null => contradiction
      | int _ | str _ | bool _ => simp [evalLookupTri, Val.sqlEq, TriBool.isTrue_ofBool]
  | iexact s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlIExact, TriBool.isTrue_ofBool]
  | gt rhs =>
    cases v with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases rhs with
      | null => exact absurd rfl hwf
      | int _ | str _ | bool _ =>
        simp only [evalLookupTri, Val.sqlGt]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | gte rhs =>
    cases v with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases rhs with
      | null => exact absurd rfl hwf
      | int _ | str _ | bool _ =>
        simp only [evalLookupTri, Val.sqlGte]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | lt rhs =>
    cases v with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases rhs with
      | null => exact absurd rfl hwf
      | int _ | str _ | bool _ =>
        simp only [evalLookupTri, Val.sqlLt]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | lte rhs =>
    cases v with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases rhs with
      | null => exact absurd rfl hwf
      | int _ | str _ | bool _ =>
        simp only [evalLookupTri, Val.sqlLte]
        cases Val.cmpNonNull _ _ with
        | none => rfl
        | some o => cases o <;> rfl
  | inList vals =>
    simp only [evalLookupTri, Val.sqlInList]
    cases vals.filter (fun x => !x.isNull) with
    | nil => rfl
    | cons _ _ =>
      cases v with
      | null => contradiction
      | int _ | str _ | bool _ => simp [TriBool.isTrue_ofBool]
  | isNull flag =>
    cases flag <;> simp [evalLookupTri, TriBool.isTrue_ofBool]
  | range lo hi =>
    cases v with
    | null => contradiction
    | int _ | str _ | bool _ =>
      cases lo with
      | null => exact absurd rfl hwf.1
      | int _ | str _ | bool _ =>
        cases hi with
        | null => exact absurd rfl hwf.2
        | int _ | str _ | bool _ =>
          simp only [evalLookupTri, Val.sqlBetween, Val.sqlGte, Val.sqlLte]
          cases Val.cmpNonNull _ _ with
          | none =>
            cases Val.cmpNonNull _ _ with
            | none => rfl
            | some o2 => cases o2 <;> rfl
          | some o1 =>
            cases o1 <;> (
              cases Val.cmpNonNull _ _ with
              | none => rfl
              | some o2 => cases o2 <;> rfl)
  | contains s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrContains, TriBool.isTrue_ofBool]
  | icontains s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrContains, TriBool.isTrue_ofBool]
  | startswith s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrStartsWith, TriBool.isTrue_ofBool]
  | istartswith s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrStartsWith, TriBool.isTrue_ofBool]
  | endswith s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrEndsWith, TriBool.isTrue_ofBool]
  | iendswith s =>
    cases v with
    | null => contradiction
    | int _ | bool _ => rfl
    | str _ => simp [evalLookupTri, Val.sqlStrEndsWith, TriBool.isTrue_ofBool]

private theorem evalLookupTri_null_when_canUnknown (lk : Lookup)
    (hCan : lookupCanReturnUnknown lk = true) :
    (evalLookupTri .null lk).isTrue = false := by
  cases lk with
  | exact rhs =>
    cases rhs with
    | null => simp [lookupCanReturnUnknown] at hCan
    | int _ | str _ | bool _ => rfl
  | iexact _ => rfl
  | gt _ => rfl
  | gte _ => rfl
  | lt _ => rfl
  | lte _ => rfl
  | inList vals =>
    simp only [evalLookupTri, Val.sqlInList]
    cases vals.filter (fun x => !x.isNull) <;> rfl
  | isNull _ => simp [lookupCanReturnUnknown] at hCan
  | range lo hi =>
    simp only [evalLookupTri, Val.sqlBetween, Val.sqlGte, Val.sqlLte]
    rfl
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ => rfl

private theorem evalLookupTri_when_cannotUnknown (v : Val) (lk : Lookup)
    (hCannot : lookupCanReturnUnknown lk = false) :
    evalLookupTri v lk = TriBool.ofBool (evalLookupTri v lk).isTrue := by
  cases lk with
  | exact rhs =>
    cases rhs with
    | null => simp [evalLookupTri, TriBool.isTrue_ofBool]
    | int _ | str _ | bool _ => simp [lookupCanReturnUnknown] at hCannot
  | isNull flag =>
    cases flag <;> simp [evalLookupTri, TriBool.isTrue_ofBool]
  | inList vals =>
    simp only [lookupCanReturnUnknown, Bool.not_eq_false'] at hCannot
    simp only [evalLookupTri, Val.sqlInList]
    cases h : vals.filter (fun x => !x.isNull) with
    | nil => rfl
    | cons _ _ => simp [h] at hCannot
  | iexact _ | gt _ | gte _ | lt _ | lte _ | range _ _
  | contains _ | icontains _ | startswith _ | istartswith _ | endswith _ | iendswith _ =>
    simp [lookupCanReturnUnknown] at hCannot

theorem compileFilter_negated_exact (schema : TableSchema) (node : FilterNode) (row : Row)
    (hwt : RowWellTyped schema row) (hwf : FilterWellFormed node) :
    evalSqlExpr (compileFilter schema true node) row =
      TriBool.ofBool (evalFilterDjango node row) := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | and l r ihl ihr =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [ihl hwf.1, ihr hwf.2, TriBool.and_ofBool]
  | or l r ihl ihr =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [ihl hwf.1, ihr hwf.2, TriBool.or_ofBool]
  | not inner ih =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [ih hwf, TriBool.not_ofBool]
  | atom col lk =>
    simp only [compileFilter, evalFilterDjango]
    cases hNull : schema.isNullable col with
    | false =>
      simp only [Bool.true_and, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      rw [evalLookupRaw_eq_evalLookupTri]
      exact evalLookupTri_nonNull_twoValued (row col) lk (hwt col hNull) hwf
    | true =>
      cases hCan : lookupCanReturnUnknown lk with
      | false =>
        simp only [Bool.true_and, Bool.false_eq_true, ↓reduceIte]
        rw [evalLookupRaw_eq_evalLookupTri]
        exact evalLookupTri_when_cannotUnknown (row col) lk hCan
      | true =>
        simp only [Bool.true_and, ↓reduceIte, evalSqlExpr]
        rw [evalLookupRaw_eq_evalLookupTri]
        cases hVal : row col with
        | null =>
          have hFalse := evalLookupTri_null_when_canUnknown lk hCan
          rw [hFalse]
          simp [Val.isNull, TriBool.ofBool, TriBool.and]
          cases evalLookupTri .null lk <;> rfl
        | int _ | str _ | bool _ =>
          have hNe : row col ≠ .null := by rw [hVal]; intro h; cases h
          have hTwo := evalLookupTri_nonNull_twoValued (row col) lk hNe hwf
          rw [hVal] at hTwo
          rw [hTwo]
          simp only [Val.isNull, Bool.not_false, TriBool.ofBool]
          cases (evalLookupTri _ lk).isTrue <;> rfl

theorem compileFilter_sound (schema : TableSchema) (node : FilterNode) (row : Row)
    (hwt : RowWellTyped schema row) (hwf : FilterWellFormed node) :
    (evalSqlExpr (compileFilter schema false node) row).isTrue =
      evalFilterDjango node row := by
  induction node with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | atom col lk =>
    simp only [compileFilter, Bool.false_and, Bool.false_eq_true, ↓reduceIte, evalFilterDjango]
    rw [evalLookupRaw_eq_evalLookupTri]
  | and l r ihl ihr =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [TriBool.isTrue_and, ihl hwf.1, ihr hwf.2]
  | or l r ihl ihr =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [TriBool.isTrue_or, ihl hwf.1, ihr hwf.2]
  | not inner _ =>
    simp only [compileFilter, evalSqlExpr, evalFilterDjango]
    rw [compileFilter_negated_exact schema inner row hwt hwf]
    rw [TriBool.not_ofBool, TriBool.isTrue_ofBool]

-- Section 4: Django QuerySet Algebraic Laws

theorem filter_chain_equiv (schema : TableSchema) (p1 p2 : FilterNode) (row : Row)
    (hwt : RowWellTyped schema row) (hwf1 : FilterWellFormed p1) (hwf2 : FilterWellFormed p2) :
    (evalSqlExpr (compileFilter schema false (.and p1 p2)) row).isTrue =
      ((evalSqlExpr (compileFilter schema false p1) row).isTrue &&
       (evalSqlExpr (compileFilter schema false p2) row).isTrue) := by
  rw [compileFilter_sound schema (.and p1 p2) row hwt ⟨hwf1, hwf2⟩]
  rw [compileFilter_sound schema p1 row hwt hwf1]
  rw [compileFilter_sound schema p2 row hwt hwf2]
  rfl

theorem exclude_complement_sound (schema : TableSchema) (p : FilterNode) (row : Row)
    (hwt : RowWellTyped schema row) (hwf : FilterWellFormed p) :
    (evalSqlExpr (compileFilter schema false (.not p)) row).isTrue =
      !(evalSqlExpr (compileFilter schema false p) row).isTrue := by
  rw [compileFilter_sound schema (.not p) row hwt hwf]
  rw [compileFilter_sound schema p row hwt hwf]
  rfl

theorem empty_in_always_false (schema : TableSchema) (col : String) (row : Row)
    (hwt : RowWellTyped schema row) :
    (evalSqlExpr (compileFilter schema false (.atom col (.inList []))) row).isTrue = false := by
  have hwf : FilterWellFormed (.atom col (.inList [])) := trivial
  rw [compileFilter_sound schema (.atom col (.inList [])) row hwt hwf]
  rfl

theorem exclude_empty_in_always_true (schema : TableSchema) (col : String) (row : Row)
    (hwt : RowWellTyped schema row) :
    (evalSqlExpr (compileFilter schema false (.not (.atom col (.inList [])))) row).isTrue = true := by
  have hwf : FilterWellFormed (.not (.atom col (.inList []))) := trivial
  rw [compileFilter_sound schema (.not (.atom col (.inList []))) row hwt hwf]
  rfl

-- Section 5: Chained Slicing Composition Soundness (qs[a:b][c:d])

private theorem drop_take_comm {α : Type} (m n : Nat) (xs : List α) :
    (xs.take n).drop m = (xs.drop m).take (n - m) := by
  induction xs generalizing m n with
  | nil => simp
  | cons x xs ih =>
    cases n with
    | zero => simp
    | succ n =>
      cases m with
      | zero => simp
      | succ m =>
        simp only [List.take_succ_cons, List.drop_succ_cons, Nat.succ_sub_succ_eq_sub]
        exact ih m n

theorem slice_compose_sound {α : Type} (outer inner : SliceSpec) (xs : List α) :
    applySlice inner (applySlice outer xs) = applySlice (SliceSpec.compose outer inner) xs := by
  unfold applySlice SliceSpec.compose
  cases hOuter : outer.stop with
  | none =>
    cases hInner : inner.stop with
    | none =>
      simp only [List.drop_drop]
    | some iStop =>
      simp only [List.drop_drop]
      have hSub : outer.start + iStop - (outer.start + inner.start) = iStop - inner.start := by omega
      rw [hSub]
  | some oStop =>
    cases hInner : inner.stop with
    | none =>
      simp only [drop_take_comm, List.drop_drop]
      by_cases hLe : outer.start + inner.start ≤ oStop
      · have hMin : min oStop (outer.start + inner.start) = outer.start + inner.start := by omega
        have hSub : oStop - outer.start - inner.start = oStop - (outer.start + inner.start) := by omega
        rw [hMin, hSub]
      · have hMin : min oStop (outer.start + inner.start) = oStop := by omega
        have hSub1 : oStop - outer.start - inner.start = 0 := by omega
        have hSub2 : oStop - oStop = 0 := by omega
        rw [hMin, hSub1, hSub2]
        simp
    | some iStop =>
      simp only [drop_take_comm, List.drop_drop, List.take_take]
      by_cases hLe : outer.start + inner.start ≤ oStop
      · have hMin1 : min oStop (outer.start + inner.start) = outer.start + inner.start := by omega
        have hEq :
            min (iStop - inner.start) (oStop - outer.start - inner.start) =
            min oStop (outer.start + iStop) - (outer.start + inner.start) := by omega
        rw [hMin1, hEq]
      · have hMin1 : min oStop (outer.start + inner.start) = oStop := by omega
        have hZero1 : min (iStop - inner.start) (oStop - outer.start - inner.start) = 0 := by omega
        have hZero2 : min oStop (outer.start + iStop) - oStop = 0 := by omega
        rw [hMin1, hZero1, hZero2]
        simp

-- Section 6: Parameterization Safety & Placeholder-Parameter Bijection

private theorem countParamTokens_append (a b : List SqlToken) :
    countParamTokens (a ++ b) = countParamTokens a + countParamTokens b := by
  induction a with
  | nil => simp [countParamTokens]
  | cons hd tl ih =>
    cases hd <;> simp [countParamTokens, ih, Nat.add_assoc]

private theorem extractParams_append (a b : List SqlToken) :
    extractParams (a ++ b) = extractParams a ++ extractParams b := by
  induction a with
  | nil => simp [extractParams]
  | cons hd tl ih =>
    cases hd <;> simp [extractParams, ih]

theorem countParamTokens_eq_extractParams_length (tokens : List SqlToken) :
    countParamTokens tokens = (extractParams tokens).length := by
  induction tokens with
  | nil => rfl
  | cons hd tl ih =>
    cases hd with
    | raw _ => exact ih
    | param _ => simp [countParamTokens, extractParams, ih, Nat.add_comm]

theorem renderExpr_placeholder_bijection (dialect : Dialect) (table : String) (expr : SqlExpr) :
    countParamTokens (renderExprTokens dialect table expr) =
      (materializeSql (renderExprTokens dialect table expr)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length (renderExprTokens dialect table expr)

-- Section 7: Strangler Router Soundness & Completeness

theorem strangler_route_sound (req : StranglerRequest) :
    routeQuery req = .native ↔ SupportedRequest req := by
  cases req with
  | mk v1 v2 v3 v4 v5 v6 v7 v8 v9 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;>
      cases v6 <;> cases v7 <;> cases v8 <;> cases v9 <;>
      simp [routeQuery, SupportedRequest]

theorem strangler_fallback_when_unsupported (req : StranglerRequest)
    (hUnsup : ¬ SupportedRequest req) :
    ∃ reason, routeQuery req = .fallbackDjango reason := by
  cases h : routeQuery req with
  | native =>
    exact absurd ((strangler_route_sound req).mp h) hUnsup
  | fallbackDjango r =>
    exact ⟨r, rfl⟩

end Stochelo
