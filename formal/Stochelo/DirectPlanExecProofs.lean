import Stochelo.DirectPlanExec

namespace Stochelo

/-!
# Direct Plan Execution Machine-Checked Proofs (`DirectPlanExecProofs.lean`)

22 machine-checked theorems covering direct Rust plan execution and op-log invariants (complete proofs,
standard axioms only):
1.  `renderDirect_sqlite_sql_equiv_rewrite`
2.  `renderDirect_postgres_sql_equiv_rewrite`
3.  `renderDirect_params_eq_renderDjango`
4.  `renderDirect_param_count_matches_rewrite`
5.  `rewriteDjango_preserves_single_quoted_literal`
6.  `rewriteDjango_preserves_double_quoted_ident`
7.  `execPlanFused_equiv_twoStepRef`
8.  `execPlanFused_empty_short_circuit_no_db_hit`
9.  `execPlanFused_debug_or_wrappers_falls_back`
10. `execPlanFused_deferred_or_naive_falls_back`
11. `execPlanFused_error_propagation_parity`
12. `sqlParamsToWire_sound_on_primitives`
13. `execGetPkLimit2_equiv_filterGetRef`
14. `execGetPkLimit2_unique_pk_never_multiple`
15. `execGetPkLimit2_null_pk_on_nonnull_table_doesNotExist`
16. `getPkFastPath_gate_requires_clean_unfiltered_base`
17. `getPkDispatch_equiv_ref_all_states`
18. `iterOps_empty`
19. `iterOps_pushOp_eq_append`
20. `iterOps_length_eq_depth`
21. `hasOpWhere_equiv_iterOps_any`
22. `deepcopyOpLog_equiv_map_iterOps`
-/

/-! ### Part 1: Direct Dialect-Native SQL Compilation Equivalence -/

private theorem rewriteDjangoCharsAux_plain_prefix
    (d : W11Dialect) (cs tail : List Char) (idx : Nat)
    (hPlain : isPlainSqlChars cs = true) :
    rewriteDjangoCharsAux d (cs ++ tail) idx =
      let r := rewriteDjangoCharsAux d tail idx
      (cs ++ r.1, r.2) := by
  induction cs with
  | nil => simp
  | cons c rest ih =>
    simp only [isPlainSqlChars, List.all_cons, Bool.and_eq_true, isPlainSqlChar] at hPlain
    rcases hPlain with ⟨⟨⟨hNePct, hNeSq⟩, hNeDq⟩, hRest⟩
    have hc1 : c ≠ '\'' := by intro h; subst h; simp at hNeSq
    have hc2 : c ≠ '"' := by intro h; subst h; simp at hNeDq
    have hc3 : c ≠ '%' := by intro h; subst h; simp at hNePct
    simp only [List.cons_append]
    rw [rewriteDjangoCharsAux]
    · rw [ih hRest]
    · exact hc1
    · exact hc2
    · intro _ h _; exact hc3 h
    · intro _ h _; exact hc3 h

private theorem renderDirectCharsAux_equiv_rewrite
    (d : W11Dialect) (chunks : List SqlChunk) (idx : Nat)
    (hWf : wellFormedTemplate chunks = true) :
    let (directSql, directParams, directNextIdx) := renderDirectCharsAux d chunks idx
    let (djangoSql, djangoParams) := renderDjangoChars chunks
    let (rewrittenSql, rewrittenNextIdx) := rewriteDjangoCharsAux d djangoSql idx
    directSql = rewrittenSql ∧ directParams = djangoParams ∧ directNextIdx = rewrittenNextIdx := by
  induction chunks generalizing idx with
  | nil =>
    simp [renderDirectCharsAux, renderDjangoChars, rewriteDjangoCharsAux]
  | cons ch rest ih =>
    simp only [wellFormedTemplate, List.all_cons, Bool.and_eq_true] at hWf
    rcases hWf with ⟨hCh, hRest⟩
    cases ch with
    | lit cs =>
      have hSub := ih idx hRest
      simp only [renderDirectCharsAux, renderDjangoChars]
      rw [rewriteDjangoCharsAux_plain_prefix d cs (renderDjangoChars rest).1 idx hCh]
      rcases hSub with ⟨hSql, hParams, hIdx⟩
      refine ⟨?_, hParams, hIdx⟩
      simp [hSql]
    | pctEscape =>
      have hSub := ih idx hRest
      simp only [renderDirectCharsAux, renderDjangoChars, rewriteDjangoCharsAux]
      rcases hSub with ⟨hSql, hParams, hIdx⟩
      refine ⟨?_, ?_, hIdx⟩
      · simp [hSql]
      · exact hParams
    | param p =>
      have hSub := ih (idx + 1) hRest
      simp only [renderDirectCharsAux, renderDjangoChars, rewriteDjangoCharsAux]
      rcases hSub with ⟨hSql, hParams, hIdx⟩
      refine ⟨?_, ?_, hIdx⟩
      · simp [hSql]
      · simp [hParams]

-- Theorem 1: Direct SQLite `?` rendering equals `%s` rendering followed by `rewrite_django_sql`.
theorem renderDirect_sqlite_sql_equiv_rewrite
    (chunks : List SqlChunk)
    (hWf : wellFormedTemplate chunks = true) :
    (renderDirectChars .sqlite chunks).1 =
      (rewriteDjangoCharsAux .sqlite (renderDjangoChars chunks).1 1).1 := by
  have h := renderDirectCharsAux_equiv_rewrite .sqlite chunks 1 hWf
  simpa [renderDirectChars] using h.1

-- Theorem 2: Direct PostgreSQL `$1..$N` rendering equals `%s` rendering followed by `rewrite_django_sql`.
theorem renderDirect_postgres_sql_equiv_rewrite
    (chunks : List SqlChunk)
    (hWf : wellFormedTemplate chunks = true) :
    (renderDirectChars .postgres chunks).1 =
      (rewriteDjangoCharsAux .postgres (renderDjangoChars chunks).1 1).1 := by
  have h := renderDirectCharsAux_equiv_rewrite .postgres chunks 1 hWf
  simpa [renderDirectChars] using h.1

-- Theorem 3: Direct dialect compilation emits the exact same parameter sequence as `%s` compilation.
theorem renderDirect_params_eq_renderDjango
    (d : W11Dialect) (chunks : List SqlChunk) :
    (renderDirectChars d chunks).2 = (renderDjangoChars chunks).2 := by
  have hAux : ∀ idx, (renderDirectCharsAux d chunks idx).2.1 = (renderDjangoChars chunks).2 := by
    induction chunks with
    | nil => intro _; rfl
    | cons ch rest ih =>
      intro idx
      cases ch with
      | lit cs => simp [renderDirectCharsAux, renderDjangoChars, ih idx]
      | pctEscape => simp [renderDirectCharsAux, renderDjangoChars, ih idx]
      | param p => simp [renderDirectCharsAux, renderDjangoChars, ih (idx + 1)]
  simpa [renderDirectChars] using hAux 1

-- Theorem 4: The placeholder counter advanced by `rewrite_django_sql` matches the parameter count.
theorem renderDirect_param_count_matches_rewrite
    (d : W11Dialect) (chunks : List SqlChunk)
    (hWf : wellFormedTemplate chunks = true) :
    (rewriteDjangoCharsAux d (renderDjangoChars chunks).1 1).2 =
      1 + (renderDirectChars d chunks).2.length := by
  have hLen : ∀ (cs : List SqlChunk) (idx : Nat), (renderDirectCharsAux d cs idx).2.2 =
      idx + (renderDirectCharsAux d cs idx).2.1.length := by
    intro cs
    induction cs with
    | nil => intro idx; simp [renderDirectCharsAux]
    | cons ch rest ih =>
      intro idx
      cases ch with
      | lit cs => simp [renderDirectCharsAux, ih idx]
      | pctEscape => simp [renderDirectCharsAux, ih idx]
      | param p =>
        have h1 := ih (idx + 1)
        rcases hR : renderDirectCharsAux d rest (idx + 1) with ⟨s, ps, nextIdx⟩
        rw [hR] at h1
        simp only [renderDirectCharsAux, hR, List.length_cons] at h1 ⊢
        omega
  have hEq := (renderDirectCharsAux_equiv_rewrite d chunks 1 hWf).2.2
  rw [← hEq]
  simpa [renderDirectChars] using hLen chunks 1

private theorem rewriteQuotedLoop_no_quote
    (q : Char) (inner : List Char)
    (hNoQ : inner.all (fun c => c != q) = true) :
    rewriteQuotedLoop q (inner ++ [q]) = (inner ++ [q], []) := by
  induction inner with
  | nil =>
    simp [rewriteQuotedLoop]
  | cons c rest ih =>
    simp only [List.all_cons, Bool.and_eq_true, bne_iff_ne] at hNoQ
    rcases hNoQ with ⟨hNe, hRest⟩
    simp only [List.cons_append]
    unfold rewriteQuotedLoop
    have hBeq : (c == q) = false := beq_false_of_ne hNe
    simp only [hBeq, Bool.false_eq_true, ↓reduceIte]
    rw [ih hRest]

-- Theorem 5: `%s` inside a single-quoted SQL string literal is never rewritten.
theorem rewriteDjango_preserves_single_quoted_literal
    (d : W11Dialect) (inner : List Char) (idx : Nat)
    (hNoQuote : inner.all (fun c => c != '\'') = true) :
    rewriteDjangoCharsAux d ('\'' :: (inner ++ ['\''])) idx =
      ('\'' :: (inner ++ ['\'']), idx) := by
  rw [rewriteDjangoCharsAux]
  dsimp only
  rw [rewriteQuotedLoop_no_quote '\'' inner hNoQuote]
  simp [rewriteDjangoCharsAux]

-- Theorem 6: `%s` inside a double-quoted SQL identifier is never rewritten.
theorem rewriteDjango_preserves_double_quoted_ident
    (d : W11Dialect) (inner : List Char) (idx : Nat)
    (hNoQuote : inner.all (fun c => c != '"') = true) :
    rewriteDjangoCharsAux d ('"' :: (inner ++ ['"'])) idx =
      ('"' :: (inner ++ ['"']), idx) := by
  rw [rewriteDjangoCharsAux]
  dsimp only
  rw [rewriteQuotedLoop_no_quote '"' inner hNoQuote]
  simp [rewriteDjangoCharsAux]

/-! ### Part 2: Fused `exec_plan_*` Routing and Execution Equivalence -/

-- Theorem 7: Fused single-crossing `execPlanFused` produces the exact same outcome as two-step `execTwoStepRef`.
theorem execPlanFused_equiv_twoStepRef
    (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan) :
    execPlanFused env o p = execTwoStepRef env o p := by
  unfold execPlanFused tryExecPlanDirect execTwoStepRef
  cases hRoute : canUseDirectPlanWire env with
  | false =>
    simp
  | true =>
    cases hEmpty : p.emptyResultSet with
    | true =>
      simp
    | false =>
      simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
      cases hParams : sqlParamsToWire p.params env.dialect env.pgGuardNaiveDt with
      | none => simp
      | some ws =>
        cases hExec : o.execWire p.kind ws with
        | ok res => simp [hExec]
        | error e => simp [hExec]

-- Theorem 8: Known-empty plans short-circuit without hitting wire telemetry or DB execution.
theorem execPlanFused_empty_short_circuit_no_db_hit
    (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan)
    (hEmpty : p.emptyResultSet = true) :
    execPlanFused env o p = .ok p.kind.emptyResult true false := by
  rw [execPlanFused_equiv_twoStepRef]
  simp [execTwoStepRef, hEmpty]

-- Theorem 9: Active debug cursor or execute_wrappers forces decline to cursor execution.
theorem execPlanFused_debug_or_wrappers_falls_back
    (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan)
    (hNonEmpty : p.emptyResultSet = false)
    (hGuard : env.isDebugOrLogged = true ∨ env.hasExecuteWrappers = true) :
    tryExecPlanDirect env o p = none ∧ execPlanFused env o p = execViaCursor o p := by
  have hRoute : canUseDirectPlanWire env = false := by
    unfold canUseDirectPlanWire
    rcases hGuard with hD | hW
    · simp [hD]
    · simp [hW]
  constructor
  · simp [tryExecPlanDirect, hRoute]
  · rw [execPlanFused_equiv_twoStepRef]
    simp [execTwoStepRef, hNonEmpty, hRoute]

-- Theorem 10: Presence of `DeferredDbPrep` or guarded PG naive `datetime` returns `none` and falls back.
theorem execPlanFused_deferred_or_naive_falls_back
    (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan)
    (hNonEmpty : p.emptyResultSet = false)
    (hNone : sqlParamsToWire p.params env.dialect env.pgGuardNaiveDt = none) :
    tryExecPlanDirect env o p = none ∧ execPlanFused env o p = execViaCursor o p := by
  constructor
  · unfold tryExecPlanDirect
    cases canUseDirectPlanWire env <;> simp [hNonEmpty, hNone]
  · rw [execPlanFused_equiv_twoStepRef]
    unfold execTwoStepRef
    cases canUseDirectPlanWire env <;> simp [hNonEmpty, hNone]

-- Theorem 11: When both wire and cursor fail with error `e`, fused and two-step paths surface identical errors.
theorem execPlanFused_error_propagation_parity
    (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan) (e : String)
    (hNonEmpty : p.emptyResultSet = false)
    (hConsistent : o.WireCursorConsistent env)
    (hCursorErr : o.execCursor p.kind p.params = .error e) :
    execPlanFused env o p = .err e ∧ execTwoStepRef env o p = .err e := by
  have hRef : execTwoStepRef env o p = .err e := by
    unfold execTwoStepRef execViaCursor
    simp only [hNonEmpty, Bool.false_eq_true, ↓reduceIte]
    cases canUseDirectPlanWire env with
    | false => simp [hCursorErr]
    | true =>
      cases hConv : sqlParamsToWire p.params env.dialect env.pgGuardNaiveDt with
      | none => simp [hCursorErr]
      | some ws =>
        have hWire := hConsistent p.kind p.params ws hConv
        rw [hCursorErr] at hWire
        simp [hWire, hCursorErr]
  exact ⟨by rw [execPlanFused_equiv_twoStepRef]; exact hRef, hRef⟩

-- Theorem 12: Every list of primitive `SqlParam`s converts cleanly without Python fallback and preserves length.
theorem sqlParamsToWire_sound_on_primitives
    (ps : List W11SqlParam) (d : W11Dialect) (pgGuardNaiveDt : Bool)
    (hPrim : ps.all W11SqlParam.isPrimitive = true) :
    ∃ ws, sqlParamsToWire ps d pgGuardNaiveDt = some ws ∧ ws.length = ps.length := by
  induction ps with
  | nil => exact ⟨[], rfl, rfl⟩
  | cons p rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hPrim
    rcases hPrim with ⟨hP, hRest⟩
    rcases ih hRest with ⟨ws, hWs, hLen⟩
    cases p with
    | intVal n => exact ⟨.intVal n :: ws, by simp [sqlParamsToWire, sqlParamToWire, hWs], by simp [hLen]⟩
    | strVal s => exact ⟨.strVal s :: ws, by simp [sqlParamsToWire, sqlParamToWire, hWs], by simp [hLen]⟩
    | boolVal b => exact ⟨.boolVal b :: ws, by simp [sqlParamsToWire, sqlParamToWire, hWs], by simp [hLen]⟩
    | nullVal => exact ⟨.nullVal :: ws, by simp [sqlParamsToWire, sqlParamToWire, hWs], by simp [hLen]⟩
    | bytesVal len => exact ⟨.bytesVal len :: ws, by simp [sqlParamsToWire, sqlParamToWire, hWs], by simp [hLen]⟩
    | deferredPrep => simp [W11SqlParam.isPrimitive] at hP
    | naiveDateTime => simp [W11SqlParam.isPrimitive] at hP

/-! ### Part 3: `exec_plan_get_pk` (`LIMIT 2`) Exact Equivalence -/

private theorem classifyGetRows_take_equiv (xs : List W11Row) :
    classifyGetRows (xs.take 2) = classifyGetRows (xs.take 21) := by
  cases xs with
  | nil => rfl
  | cons r1 rest1 =>
    cases rest1 with
    | nil => rfl
    | cons r2 rest2 => rfl

-- Theorem 13: `exec_plan_get_pk` (`LIMIT 2`) returns the exact same outcome as `filter(pk=v).get()` (`LIMIT 21`).
theorem execGetPkLimit2_equiv_filterGetRef (rows : List W11Row) (pkVal : Val) :
    execGetPkLimit2 rows pkVal = filterGetRef rows pkVal := by
  unfold execGetPkLimit2 filterGetRef
  exact classifyGetRows_take_equiv (rows.filter (fun r => r.pk == pkVal))

private theorem filter_unique_pk_length_le_one
    (rows : List W11Row) (pkVal : Val)
    (hUnique : rows.Pairwise (fun a b => a.pk ≠ b.pk)) :
    (rows.filter (fun r => r.pk == pkVal)).length ≤ 1 := by
  induction rows with
  | nil => simp
  | cons r rest ih =>
    cases hUnique with
    | cons hHead hTail =>
      simp only [List.filter_cons]
      cases hEq : (r.pk == pkVal) with
      | false =>
        exact ih hTail
      | true =>
        have hrEq : r.pk = pkVal := eq_of_beq hEq
        have hNoneRest : rest.filter (fun x => x.pk == pkVal) = [] := by
          rw [List.filter_eq_nil_iff]
          intro x hx
          have hNe : r.pk ≠ x.pk := hHead x hx
          intro hXEq
          exact hNe (hrEq.trans (eq_of_beq hXEq).symm)
        simp [hNoneRest]

-- Theorem 14: On a table with unique primary keys, `execGetPkLimit2` never returns `multipleObjectsReturned`.
theorem execGetPkLimit2_unique_pk_never_multiple
    (rows : List W11Row) (pkVal : Val)
    (hUnique : rows.Pairwise (fun a b => a.pk ≠ b.pk)) :
    execGetPkLimit2 rows pkVal ≠ .multipleObjectsReturned := by
  unfold execGetPkLimit2
  have hLen := filter_unique_pk_length_le_one rows pkVal hUnique
  cases hFilt : rows.filter (fun r => r.pk == pkVal) with
  | nil => simp [classifyGetRows]
  | cons r1 rest1 =>
    cases rest1 with
    | nil => simp [classifyGetRows]
    | cons r2 rest2 =>
      rw [hFilt] at hLen
      simp at hLen

-- Theorem 15: Looking up `pk = NULL` on a table with non-null PKs always raises `DoesNotExist`.
theorem execGetPkLimit2_null_pk_on_nonnull_table_doesNotExist
    (rows : List W11Row)
    (hNonNull : ∀ r ∈ rows, r.pk ≠ Val.null) :
    execGetPkLimit2 rows Val.null = .doesNotExist := by
  unfold execGetPkLimit2
  have hNil : rows.filter (fun r => r.pk == Val.null) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr hEq
    exact hNonNull r hr (eq_of_beq hEq)
  simp [hNil, classifyGetRows]

-- Theorem 16: `canUseGetPkFastPath` holds iff all 11 clean-base preconditions hold simultaneously.
theorem getPkFastPath_gate_requires_clean_unfiltered_base (g : W11GetPkGate) :
    canUseGetPkFastPath g = true ↔
      g.opsEmpty = true ∧
      g.isBasePlan = true ∧
      g.isModelIterable = true ∧
      g.noSelectRelated = true ∧
      g.noPrefetch = true ∧
      g.noKnownRelated = true ∧
      g.noDeferred = true ∧
      g.noForUpdate = true ∧
      g.noSubqueryDbs = true ∧
      g.notMti = true ∧
      g.isPkSpec = true := by
  unfold canUseGetPkFastPath
  simp [Bool.and_eq_true, and_assoc]

-- Theorem 17: Gated `dispatchGetPk` equals `filterGetRef` across all gate states and routing environments.
theorem getPkDispatch_equiv_ref_all_states
    (g : W11GetPkGate) (env : W11RouteEnv) (rows : List W11Row) (pkVal : Val) :
    dispatchGetPk g env rows pkVal = filterGetRef rows pkVal := by
  unfold dispatchGetPk
  cases (canUseGetPkFastPath g && canUseDirectPlanWire env) with
  | false => rfl
  | true => exact execGetPkLimit2_equiv_filterGetRef rows pkVal

/-! ### Part 4: O(1) Persistent Cons-Cell Op Log Algebraic Equivalence -/

private theorem iterOpsAcc_append {α : Type} (log : OpLog α) (acc : List α) :
    iterOpsAcc log acc = iterOpsAcc log [] ++ acc := by
  induction log generalizing acc with
  | empty => simp [iterOpsAcc]
  | cons prev op ih =>
    simp only [iterOpsAcc]
    rw [ih (op :: acc), ih [op], List.append_assoc]
    rfl

-- Theorem 18: Empty op log materializes to the empty list.
theorem iterOps_empty {α : Type} :
    iterOps (OpLog.empty : OpLog α) = [] :=
  rfl

-- Theorem 19: Pushing onto the cons-cell op log is extensionally identical to flat list append.
theorem iterOps_pushOp_eq_append {α : Type} (log : OpLog α) (op : α) :
    iterOps (pushOp log op) = iterOps log ++ [op] := by
  unfold iterOps pushOp
  simp only [iterOpsAcc]
  exact iterOpsAcc_append log [op]

-- Theorem 20: Materialized op count equals cons-cell chain depth.
theorem iterOps_length_eq_depth {α : Type} (log : OpLog α) :
    (iterOps log).length = opLogDepth log := by
  induction log with
  | empty => rfl
  | cons prev op ih =>
    change (iterOps (pushOp prev op)).length = opLogDepth prev + 1
    rw [iterOps_pushOp_eq_append, List.length_append, ih]
    rfl

-- Theorem 21: Direct chain scan `hasOpWhere` equals `(iterOps log).any p` without reversing or allocating.
theorem hasOpWhere_equiv_iterOps_any {α : Type} (p : α → Bool) (log : OpLog α) :
    hasOpWhere p log = (iterOps log).any p := by
  induction log with
  | empty => rfl
  | cons prev op ih =>
    change (if p op then true else hasOpWhere p prev) = (iterOps (pushOp prev op)).any p
    rw [iterOps_pushOp_eq_append, List.any_append, List.any_cons, List.any_nil, Bool.or_false, ih]
    cases p op <;> simp

private theorem iterOps_buildFromList {α : Type} (xs : List α) (acc : OpLog α) :
    iterOps (buildFromList xs acc) = iterOps acc ++ xs := by
  induction xs generalizing acc with
  | nil => simp [buildFromList]
  | cons x rest ih =>
    simp only [buildFromList]
    rw [ih (.cons acc x)]
    change iterOps (pushOp acc x) ++ rest = iterOps acc ++ x :: rest
    rw [iterOps_pushOp_eq_append, List.append_assoc]
    rfl

-- Theorem 22: Iterative `deepcopyOpLog` preserves exact op order and applies `f` to every payload.
theorem deepcopyOpLog_equiv_map_iterOps {α : Type} (f : α → α) (log : OpLog α) :
    iterOps (deepcopyOpLog f log) = (iterOps log).map f := by
  unfold deepcopyOpLog
  rw [iterOps_buildFromList, iterOps_empty, List.nil_append]

#print axioms renderDirect_sqlite_sql_equiv_rewrite
#print axioms renderDirect_postgres_sql_equiv_rewrite
#print axioms renderDirect_params_eq_renderDjango
#print axioms renderDirect_param_count_matches_rewrite
#print axioms rewriteDjango_preserves_single_quoted_literal
#print axioms rewriteDjango_preserves_double_quoted_ident
#print axioms execPlanFused_equiv_twoStepRef
#print axioms execPlanFused_empty_short_circuit_no_db_hit
#print axioms execPlanFused_debug_or_wrappers_falls_back
#print axioms execPlanFused_deferred_or_naive_falls_back
#print axioms execPlanFused_error_propagation_parity
#print axioms sqlParamsToWire_sound_on_primitives
#print axioms execGetPkLimit2_equiv_filterGetRef
#print axioms execGetPkLimit2_unique_pk_never_multiple
#print axioms execGetPkLimit2_null_pk_on_nonnull_table_doesNotExist
#print axioms getPkFastPath_gate_requires_clean_unfiltered_base
#print axioms getPkDispatch_equiv_ref_all_states
#print axioms iterOps_empty
#print axioms iterOps_pushOp_eq_append
#print axioms iterOps_length_eq_depth
#print axioms hasOpWhere_equiv_iterOps_any
#print axioms deepcopyOpLog_equiv_map_iterOps

end Stochelo
