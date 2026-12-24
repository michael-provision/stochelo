import Stochelo.QueryExt

namespace Stochelo.QueryExt

open Stochelo
open Stochelo.ExprAggJsonKeyQAnn

/-!
# Query Extensions Machine-Checked Proofs (`QueryExtProofs.lean`)

19 machine-checked theorems covering query extension invariants (complete proofs, standard Lean 4 axioms only):
1.  `clearDefer_resets_to_full`
2.  `applyDefer_preserves_defer_mode`
3.  `applyOnly_replaces_only_mode`
4.  `applyDefer_after_only_removes_and_switches`
5.  `applyOnly_after_defer_respects_defer`
6.  `applyOnly_after_defer_same_clears`
7.  `resolveNodeCols_preserves_pk`
8.  `resolveNodeCols_preserves_join_fk`
9.  `resolveNodeCols_subset_concrete_and_disjoint_deferred`
10. `resolveNodeCols_restricted_conflict_raises`
11. `distinctOnDerivedCount_eq_distinctOnRows_length`
12. `distinctOnRows_count_eq_unique_keys`
13. `distinctOnRows_empty_and_singleton`
14. `distinctOnCountWithGuard_empty_precedence`
15. `evalAggRefExpr_inlined_eq_twoStage`
16. `evalCoalesce_agg_fallback_col`
17. `evalCaseWhen_agg_cond_3vl`
18. `countDistinct_filterWhere_eq_caseWhen`
19. `filterDeletedAndNotStatus_and_having_sound`
-/

-- Theorem 1: `defer(None)` resets any deferred/only state to empty defer mode, yielding
-- all concrete columns for any relation node.
theorem clearDefer_resets_to_full (st : DeferredState) (spec : RelNodeSpec) (isRestricted : Bool) :
    clearDefer st = { fields := [], isDefer := true } ∧
    resolveNodeCols spec (clearDefer st).fields (clearDefer st).isDefer false isRestricted =
      .ok spec.concreteCols := by
  simp [clearDefer, initDeferredState, resolveNodeCols]

-- Theorem 2: Chaining `defer(...)` on a defer state stays in defer mode and accumulates fields.
theorem applyDefer_preserves_defer_mode (fs1 fs2 : List String) :
    applyDefer { fields := fs1, isDefer := true } fs2 =
      { fields := fs1 ++ fs2, isDefer := true } := by
  simp [applyDefer]

-- Theorem 3: Chaining `only(...)` on an only state replaces the immediate field set.
theorem applyOnly_replaces_only_mode (fs1 fs2 : List String) :
    applyOnly { fields := fs1, isDefer := false } fs2 =
      { fields := fs2, isDefer := false } := by
  simp [applyOnly]

-- Theorem 4: Calling `defer(D)` after `only(S)` removes `D` from `S`, staying in only mode
-- if `S \ D` is non-empty and switching to defer mode over `D \ S` otherwise.
theorem applyDefer_after_only_removes_and_switches (s d : List String) :
    ((listDiff s d).isEmpty = false →
      applyDefer { fields := s, isDefer := false } d = { fields := listDiff s d, isDefer := false }) ∧
    ((listDiff s d).isEmpty = true →
      applyDefer { fields := s, isDefer := false } d = { fields := listDiff d s, isDefer := true }) := by
  constructor <;> intro h <;> simp [applyDefer, h]

-- Theorem 5: Calling `only(S)` after `defer(D)` respects prior deferrals by keeping `S \ D`.
theorem applyOnly_after_defer_respects_defer (d s : List String) :
    applyOnly { fields := d, isDefer := true } s =
      { fields := listDiff s d, isDefer := false } := by
  simp [applyOnly]

-- Theorem 6: `defer(fs).only(fs)` leaves an empty field list, which selects all concrete columns.
theorem applyOnly_after_defer_same_clears (fs : List String) :
    (applyOnly { fields := fs, isDefer := true } fs).fields = [] := by
  simp [applyOnly, listDiff]

-- Theorem 7: Whenever `resolveNodeCols` succeeds, `pkCol` is always selected (and never deferred).
theorem resolveNodeCols_preserves_pk
    (spec : RelNodeSpec) (nodeFields : List String) (isDefer hasChildMask isRestricted : Bool)
    (cols : List String)
    (hPk : spec.pkCol ∈ spec.concreteCols)
    (hOk : resolveNodeCols spec nodeFields isDefer hasChildMask isRestricted = .ok cols) :
    spec.pkCol ∈ cols ∧ spec.pkCol ∉ deferredFieldsOf spec.concreteCols cols := by
  have hIn : spec.pkCol ∈ cols := by
    unfold resolveNodeCols at hOk
    cases hFk : spec.joinFkCol with
    | none =>
      rw [hFk] at hOk
      cases isDefer <;> cases hasChildMask <;> cases hEmpty : nodeFields.isEmpty <;>
        simp_all <;> subst hOk <;> simp_all
    | some fk =>
      rw [hFk] at hOk
      cases isDefer <;> cases hasChildMask <;> cases isRestricted <;>
        cases hEmpty : nodeFields.isEmpty <;> cases hc : nodeFields.contains fk <;>
        simp_all <;> subst hOk <;> simp_all
  refine ⟨hIn, ?_⟩
  intro hDef
  unfold deferredFieldsOf at hDef
  have hNot : cols.contains spec.pkCol = false := by
    simpa using (List.mem_filter.mp hDef).2
  have hYes : cols.contains spec.pkCol = true := List.contains_iff_mem.mpr hIn
  rw [hYes] at hNot
  cases hNot

-- Theorem 8: Whenever `resolveNodeCols` succeeds on a restricted `select_related` parent edge
-- with `joinFkCol = some fk`, the join FK `fk` is always selected (and never deferred).
theorem resolveNodeCols_preserves_join_fk
    (spec : RelNodeSpec) (fk : String) (nodeFields : List String)
    (isDefer hasChildMask : Bool) (cols : List String)
    (hFkEq : spec.joinFkCol = some fk)
    (hFkConcrete : fk ∈ spec.concreteCols)
    (hOk : resolveNodeCols spec nodeFields isDefer hasChildMask true = .ok cols) :
    fk ∈ cols ∧ fk ∉ deferredFieldsOf spec.concreteCols cols := by
  have hIn : fk ∈ cols := by
    unfold resolveNodeCols at hOk
    rw [hFkEq] at hOk
    cases isDefer <;> cases hasChildMask <;> cases hEmpty : nodeFields.isEmpty <;>
      cases hc : nodeFields.contains fk <;> simp_all <;> subst hOk <;> simp_all
  refine ⟨hIn, ?_⟩
  intro hDef
  unfold deferredFieldsOf at hDef
  have hNot : cols.contains fk = false := by
    simpa using (List.mem_filter.mp hDef).2
  have hYes : cols.contains fk = true := List.contains_iff_mem.mpr hIn
  rw [hYes] at hNot
  cases hNot

-- Theorem 9: Every selected column is a concrete column, and selected vs deferred columns partition
-- `concreteCols` disjointly.
theorem resolveNodeCols_subset_concrete_and_disjoint_deferred
    (spec : RelNodeSpec) (nodeFields : List String) (isDefer hasChildMask isRestricted : Bool)
    (cols : List String)
    (hOk : resolveNodeCols spec nodeFields isDefer hasChildMask isRestricted = .ok cols) :
    (∀ c ∈ cols, c ∈ spec.concreteCols) ∧
    (∀ c, c ∈ cols → c ∉ deferredFieldsOf spec.concreteCols cols) := by
  constructor
  · intro c hc
    unfold resolveNodeCols at hOk
    cases hFk : spec.joinFkCol with
    | none =>
      rw [hFk] at hOk
      cases isDefer <;> cases hasChildMask <;> cases hEmpty : nodeFields.isEmpty <;>
        simp_all <;> subst hOk <;> first | exact hc | exact (List.mem_filter.mp hc).1
    | some fk =>
      rw [hFk] at hOk
      cases isDefer <;> cases hasChildMask <;> cases isRestricted <;>
        cases hEmpty : nodeFields.isEmpty <;> cases hcf : nodeFields.contains fk <;>
        simp_all <;> subst hOk <;> first | exact hc | exact (List.mem_filter.mp hc).1
  · intro c hc hDef
    unfold deferredFieldsOf at hDef
    have hNot : cols.contains c = false := by
      simpa using (List.mem_filter.mp hDef).2
    have hYes : cols.contains c = true := List.contains_iff_mem.mpr hc
    rw [hYes] at hNot
    cases hNot

-- Theorem 10: Under restricted `select_related`, omitting a traversed FK in `only(...)`
-- (with no child mask) or deferring it in `defer(...)` (with no child mask) yields `.conflictError`.
theorem resolveNodeCols_restricted_conflict_raises
    (spec : RelNodeSpec) (fk : String) (nodeFields : List String)
    (hFkEq : spec.joinFkCol = some fk)
    (hNonEmpty : nodeFields.isEmpty = false) :
    (nodeFields.contains fk = false →
      resolveNodeCols spec nodeFields false false true = .conflictError) ∧
    (nodeFields.contains fk = true →
      resolveNodeCols spec nodeFields true false true = .conflictError) := by
  constructor
  · intro hNotIn
    have hNotMem : fk ∉ nodeFields := by
      intro hm
      have hc := List.contains_iff_mem.mpr hm
      rw [hNotIn] at hc
      cases hc
    simp [resolveNodeCols, hFkEq, hNonEmpty, hNotMem]
  · intro hIn
    have hMem : fk ∈ nodeFields := List.contains_iff_mem.mp hIn
    simp [resolveNodeCols, hFkEq, hNonEmpty, hMem]

-- Theorem 11: Derived-table `SELECT COUNT(*) FROM (SELECT DISTINCT ON (k) 1 FROM ...) subquery`
-- has exact cardinality equal to `(distinctOnRows keyFn rows).length`.
theorem distinctOnDerivedCount_eq_distinctOnRows_length
    {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (rows : List RowT) :
    distinctOnDerivedCount keyFn rows = (distinctOnRows keyFn rows).length := by
  simp [distinctOnDerivedCount]

private theorem dedupKeys_mem_iff {KeyT : Type} [DecidableEq KeyT] :
    ∀ (xs : List KeyT) (k : KeyT), k ∈ dedupKeys xs ↔ k ∈ xs
  | [], _ => by simp [dedupKeys]
  | x :: xs, k => by
    unfold dedupKeys
    by_cases h : x ∈ xs
    · simp only [h, ↓reduceIte, dedupKeys_mem_iff xs k, List.mem_cons]
      constructor
      · intro hk; exact Or.inr hk
      · rintro (rfl | hk)
        · exact h
        · exact hk
    · simp only [h, ↓reduceIte, List.mem_cons, dedupKeys_mem_iff xs k]

private theorem dedupKeys_cons {KeyT : Type} [DecidableEq KeyT] (x : KeyT) (xs : List KeyT) :
    dedupKeys (x :: xs) = if x ∈ xs then dedupKeys xs else x :: dedupKeys xs := rfl

private theorem dedupKeys_filter_not_mem {KeyT : Type} [DecidableEq KeyT]
    (seen : List KeyT) :
    ∀ (xs : List KeyT),
      (dedupKeys (xs.filter (fun k => !decide (k ∈ seen)))).length =
      (dedupKeys xs).countP (fun k => !decide (k ∈ seen))
  | [] => by simp [dedupKeys]
  | x :: xs => by
    by_cases hInSeen : x ∈ seen
    · simp only [List.filter_cons, hInSeen, decide_true, Bool.not_true, Bool.false_eq_true, ↓reduceIte]
      rw [dedupKeys_filter_not_mem seen xs, dedupKeys_cons]
      by_cases hInXs : x ∈ xs
      · simp [hInXs]
      · simp [hInXs, hInSeen]
    · simp only [List.filter_cons, hInSeen, decide_false, Bool.not_false, ↓reduceIte]
      rw [dedupKeys_cons, dedupKeys_cons]
      by_cases hInXs : x ∈ xs
      · have hInFilt : x ∈ xs.filter (fun k => !decide (k ∈ seen)) := by
          rw [List.mem_filter]
          exact ⟨hInXs, by simp [hInSeen]⟩
        simp only [hInFilt, ↓reduceIte, hInXs]
        exact dedupKeys_filter_not_mem seen xs
      · have hNotFilt : x ∉ xs.filter (fun k => !decide (k ∈ seen)) := by
          intro hM
          exact hInXs (List.mem_filter.mp hM).1
        simp only [hNotFilt, ↓reduceIte, hInXs, List.length_cons, List.countP_cons,
          hInSeen, decide_false, Bool.not_false]
        rw [dedupKeys_filter_not_mem seen xs]

private theorem dedupKeys_nodup {KeyT : Type} [DecidableEq KeyT] :
    ∀ (l : List KeyT), (dedupKeys l).Nodup
  | [] => by simp [dedupKeys]
  | a :: as => by
    rw [dedupKeys_cons]
    by_cases h : a ∈ as
    · simp [h, dedupKeys_nodup as]
    · simp only [h, ↓reduceIte, List.nodup_cons]
      exact ⟨fun hm => h ((dedupKeys_mem_iff as a).mp hm), dedupKeys_nodup as⟩

private theorem countP_add_one_for_new_seen {KeyT : Type} [DecidableEq KeyT]
    (x : KeyT) (seen : List KeyT) (hNotSeen : x ∉ seen) :
    ∀ (l : List KeyT), l.Nodup → x ∈ l →
      l.countP (fun k => !decide (k ∈ x :: seen)) + 1 =
      l.countP (fun k => !decide (k ∈ seen))
  | [], _, hMem => by cases hMem
  | a :: as, hNd, hMem => by
    have ⟨hNotInAs, hNdAs⟩ := List.nodup_cons.mp hNd
    by_cases hEq : a = x
    · subst hEq
      have hEqRest :
          as.countP (fun k => !decide (k ∈ a :: seen)) =
          as.countP (fun k => !decide (k ∈ seen)) := by
        apply List.countP_congr
        intro y hy
        have hNe : y ≠ a := fun h => hNotInAs (h ▸ hy)
        simp [hNe]
      rw [List.countP_cons, List.countP_cons, hEqRest]
      have hHead1 : (!decide (a ∈ a :: seen)) = false := by simp
      have hHead2 : (!decide (a ∈ seen)) = true := by simp [hNotSeen]
      rw [hHead1, hHead2]
      simp
    · have hMemAs : x ∈ as := by
        cases List.mem_cons.mp hMem with
        | inl h => exact absurd h.symm hEq
        | inr h => exact h
      have hStep := countP_add_one_for_new_seen x seen hNotSeen as hNdAs hMemAs
      rw [List.countP_cons, List.countP_cons]
      by_cases hASeen : a ∈ seen
      · have h1 : (!decide (a ∈ x :: seen)) = false := by simp [hASeen]
        have h2 : (!decide (a ∈ seen)) = false := by simp [hASeen]
        rw [h1, h2]
        simpa using hStep
      · have h1 : (!decide (a ∈ x :: seen)) = true := by simp [hEq, hASeen]
        have h2 : (!decide (a ∈ seen)) = true := by simp [hASeen]
        rw [h1, h2]
        simp only [↓reduceIte]
        omega

private theorem distinctOnRowsAux_length {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) :
    ∀ (rows : List RowT) (seen : List KeyT),
      (distinctOnRowsAux keyFn seen rows).length =
      (dedupKeys ((rows.map keyFn).filter (fun k => !decide (k ∈ seen)))).length
  | [], seen => by simp [distinctOnRowsAux, dedupKeys]
  | r :: rs, seen => by
    unfold distinctOnRowsAux
    by_cases hSeen : keyFn r ∈ seen
    · simp only [hSeen, ↓reduceIte, List.map_cons, List.filter_cons, decide_true,
        Bool.not_true, Bool.false_eq_true]
      exact distinctOnRowsAux_length keyFn rs seen
    · simp only [hSeen, ↓reduceIte, List.length_cons, List.map_cons]
      rw [distinctOnRowsAux_length keyFn rs (keyFn r :: seen)]
      rw [dedupKeys_filter_not_mem (keyFn r :: seen) (rs.map keyFn)]
      rw [dedupKeys_filter_not_mem seen (keyFn r :: rs.map keyFn)]
      rw [dedupKeys_cons]
      by_cases hInTail : keyFn r ∈ rs.map keyFn
      · simp only [hInTail, ↓reduceIte]
        have hMemDedup : keyFn r ∈ dedupKeys (rs.map keyFn) :=
          (dedupKeys_mem_iff (rs.map keyFn) (keyFn r)).mpr hInTail
        exact countP_add_one_for_new_seen (keyFn r) seen hSeen
          (dedupKeys (rs.map keyFn)) (dedupKeys_nodup (rs.map keyFn)) hMemDedup
      · simp only [hInTail, ↓reduceIte, List.countP_cons, hSeen, decide_false, Bool.not_false]
        have hCongr :
            (dedupKeys (rs.map keyFn)).countP (fun k => !decide (k ∈ keyFn r :: seen)) =
            (dedupKeys (rs.map keyFn)).countP (fun k => !decide (k ∈ seen)) := by
          apply List.countP_congr
          intro y hy
          have hYIn : y ∈ rs.map keyFn := (dedupKeys_mem_iff (rs.map keyFn) y).mp hy
          have hNe : y ≠ keyFn r := fun h => hInTail (h ▸ hYIn)
          simp [hNe]
        rw [hCongr]

-- Theorem 12: `DISTINCT ON` derived-table count equals the number of distinct keys
-- in the projected key column (including `NULL` / `none` collapsed to one key).
theorem distinctOnRows_count_eq_unique_keys
    {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (rows : List RowT) :
    distinctOnDerivedCount keyFn rows = (dedupKeys (rows.map keyFn)).length := by
  rw [distinctOnDerivedCount_eq_distinctOnRows_length]
  unfold distinctOnRows
  rw [distinctOnRowsAux_length keyFn rows []]
  have hAll : (rows.map keyFn).filter (fun k => !decide (k ∈ ([] : List KeyT))) = rows.map keyFn := by
    induction (rows.map keyFn) with
    | nil => rfl
    | cons a as _ => simp
  rw [hAll]

-- Theorem 13: Empty input yields `0` and singleton input yields `1`.
theorem distinctOnRows_empty_and_singleton
    {RowT KeyT : Type} [DecidableEq KeyT]
    (keyFn : RowT → KeyT) (r : RowT) :
    distinctOnDerivedCount keyFn ([] : List RowT) = 0 ∧
    distinctOnDerivedCount keyFn [r] = 1 := by
  simp [distinctOnDerivedCount, distinctOnRows, distinctOnRowsAux]

-- Theorem 14: Empty-result short-circuit precedes `canDistinctOn` backend checks
-- (returning `0` on SQLite for empty queries and `notSupported` for non-empty SQLite queries).
theorem distinctOnCountWithGuard_empty_precedence
    {RowT KeyT : Type} [DecidableEq KeyT]
    (canDistinctOn : Bool) (keyFn : RowT → KeyT) (rows : List RowT) (r : RowT) :
    distinctOnCountWithGuard canDistinctOn true keyFn rows = .ok 0 ∧
    distinctOnCountWithGuard canDistinctOn false keyFn ([] : List RowT) = .ok 0 ∧
    distinctOnCountWithGuard false false keyFn (r :: rows) = .notSupported ∧
    distinctOnCountWithGuard true false keyFn (r :: rows) =
      .ok (distinctOnDerivedCount keyFn (r :: rows)) := by
  simp [distinctOnCountWithGuard]

-- Theorem 15: Inlining prior aggregate annotations directly inside scalar expressions
-- (`Coalesce`, `NullIf`, arithmetic, and `Case(When(...))` with 3VL conditions) is
-- extensionally equal to two-stage evaluation against the aggregate environment.
private theorem evalCond_inlined_eq_twoStage {RowT GroupRowT : Type}
    (aggDefs : String → ExprAggSpec GroupRowT) (groupRows : List GroupRowT) (baseRow : RowT)
    (c : AggRefCond RowT) :
    evalCondInlined aggDefs groupRows baseRow c =
    evalCondTwoStage (fun name => evalExprAggBag (aggDefs name) groupRows) baseRow c := by
  induction c with
  | colGt fn b => rfl
  | aggGt name b => rfl
  | andC l r ihl ihr => simp [evalCondInlined, evalCondTwoStage, ihl, ihr]
  | orC l r ihl ihr => simp [evalCondInlined, evalCondTwoStage, ihl, ihr]
  | notC c ih => simp [evalCondInlined, evalCondTwoStage, ih]

theorem evalAggRefExpr_inlined_eq_twoStage {RowT GroupRowT : Type}
    (aggDefs : String → ExprAggSpec GroupRowT) (groupRows : List GroupRowT)
    (baseRow : RowT) (e : AggRefExpr RowT) :
    evalExprInlined aggDefs groupRows baseRow e =
    evalExprTwoStage (fun name => evalExprAggBag (aggDefs name) groupRows) baseRow e := by
  induction e with
  | col fn => rfl
  | aggRef name => rfl
  | lit v => rfl
  | coalesce a b iha ihb => simp [evalExprInlined, evalExprTwoStage, iha, ihb]
  | nullIf a b iha ihb => simp [evalExprInlined, evalExprTwoStage, iha, ihb]
  | binOp op a b iha ihb => simp [evalExprInlined, evalExprTwoStage, iha, ihb]
  | caseWhen cond thenE elseE iht ihe =>
    simp [evalExprInlined, evalExprTwoStage, evalCond_inlined_eq_twoStage, iht, ihe]

-- Theorem 16: `COALESCE(agg, localCol)` yields `some v` whenever the aggregate is `some v`,
-- and falls back to `localCol` iff the aggregate is `none` (e.g. empty FilteredRelation group).
theorem evalCoalesce_agg_fallback_col {RowT : Type}
    (aggEnv : String → Option Int) (baseRow : RowT)
    (aggName : String) (colFn : RowT → Option Int) :
    (∀ v, aggEnv aggName = some v →
      evalExprTwoStage aggEnv baseRow (.coalesce (.aggRef aggName) (.col colFn)) = some v) ∧
    (aggEnv aggName = none →
      evalExprTwoStage aggEnv baseRow (.coalesce (.aggRef aggName) (.col colFn)) = colFn baseRow) := by
  constructor
  · intro v hv
    simp [evalExprTwoStage, hv]
  · intro hNone
    simp [evalExprTwoStage, hNone]

-- Theorem 17: `CASE WHEN ~Q(agg > bound) THEN thenE ELSE elseE` evaluates to `elseE`
-- when `agg` is `NULL` (`none`) under SQL 3VL (`NOT (NULL > bound) = UNKNOWN`).
theorem evalCaseWhen_agg_cond_3vl {RowT : Type}
    (aggEnv : String → Option Int) (baseRow : RowT)
    (aggName : String) (bound : Int) (thenE elseE : AggRefExpr RowT) :
    (aggEnv aggName = none →
      evalExprTwoStage aggEnv baseRow (.caseWhen (.notC (.aggGt aggName bound)) thenE elseE) =
      evalExprTwoStage aggEnv baseRow elseE) ∧
    (∀ v, aggEnv aggName = some v → v ≤ bound →
      evalExprTwoStage aggEnv baseRow (.caseWhen (.notC (.aggGt aggName bound)) thenE elseE) =
      evalExprTwoStage aggEnv baseRow thenE) := by
  constructor
  · intro hNone
    simp [evalExprTwoStage, evalCondTwoStage, evalCmpGt, hNone, TriBool.not3]
  · intro v hv hLe
    have hNotGt : ¬ (v > bound) := by omega
    simp [evalExprTwoStage, evalCondTwoStage, evalCmpGt, hv, hNotGt, TriBool.not3]

private theorem collectNonNull_filter_eq_caseWhen {RowT : Type}
    (pred : RowT → Bool) (val : RowT → Option Int) :
    ∀ rows : List RowT,
      collectNonNull val (rows.filter pred) =
      collectNonNull (fun r => if pred r then val r else none) rows
  | [] => rfl
  | r :: rs => by
    cases hP : pred r with
    | false =>
      simp [hP, collectNonNull, collectNonNull_filter_eq_caseWhen pred val rs]
    | true =>
      simp only [List.filter_cons, hP, ↓reduceIte, collectNonNull]
      cases val r with
      | none => exact collectNonNull_filter_eq_caseWhen pred val rs
      | some v =>
        simp [collectNonNull_filter_eq_caseWhen pred val rs]

-- Theorem 18: PostgreSQL `COUNT(DISTINCT col) FILTER (WHERE pred)` is extensionally equal
-- to SQLite-style `COUNT(DISTINCT CASE WHEN pred THEN col ELSE NULL END)` for all bags,
-- predicates, and nullable columns, and ignores rows where `pred r = false` or `val r = none`.
theorem countDistinct_filterWhere_eq_caseWhen {RowT : Type}
    (pred : RowT → Bool) (val : RowT → Option Int) (rows : List RowT) :
    countDistinctFilterWhere pred val rows = countDistinctCaseWhen pred val rows ∧
    (∀ r, (pred r = false ∨ val r = none) →
      countDistinctFilterWhere pred val (r :: rows) = countDistinctFilterWhere pred val rows) := by
  constructor
  · unfold countDistinctFilterWhere countDistinctCaseWhen
    rw [collectNonNull_filter_eq_caseWhen pred val rows]
  · intro r hSkip
    unfold countDistinctFilterWhere
    rcases hSkip with hFalse | hNone
    · simp [hFalse]
    · cases hP : pred r <;> simp [hP, collectNonNull, hNone]

-- Theorem 19: `Q(deleted_at__isnull=True) & ~Q(status=removed)` retains NULL status rows
-- while excluding deleted and removed rows, and `HAVING NOT (total > 0 AND kept = 0)`
-- holds iff `total = 0 ∨ kept > 0`.
theorem filterDeletedAndNotStatus_and_having_sound
    (removed : String) (ts : Int) (total kept : Nat) :
    filterDeletedAndNotStatus removed none none = true ∧
    filterDeletedAndNotStatus removed none (some removed) = false ∧
    (∀ st, filterDeletedAndNotStatus removed (some ts) st = false) ∧
    (havingNotTotalGt0AndKeptEq0 total kept = true ↔ (total = 0 ∨ kept > 0)) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · simp [filterDeletedAndNotStatus]
  · simp [filterDeletedAndNotStatus]
  · intro st
    simp [filterDeletedAndNotStatus]
  · unfold havingNotTotalGt0AndKeptEq0
    by_cases ht : total > 0 <;> by_cases hk : kept = 0 <;> simp [ht, hk] <;> omega

end Stochelo.QueryExt
