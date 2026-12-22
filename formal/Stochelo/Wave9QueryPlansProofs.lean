import Stochelo.Wave9QueryPlans

namespace Stochelo.Wave9QueryPlans

/-!
# Wave 9 Query Plans Machine-Checked Proofs (`Wave9QueryPlansProofs.lean`)

18 machine-checked theorems covering all PR 29 invariants (0 sorrys, standard Lean 4 axioms only):
1.  `postSlice_scalar_commutes_with_slice`
2.  `postSlice_scalar_preserves_length`
3.  `postSlice_values_shadow_sound`
4.  `postSlice_guard_iff_scalar_single_valued`
5.  `postQualify_inner_eval_eq_outer_projection`
6.  `postQualify_with_slice_eq_outer_projection`
7.  `postQualify_count_invariant_under_scalar_ann`
8.  `outerExpr_depth1_restores_outer_scope`
9.  `outerExpr_multilevel_restores_depth`
10. `outerExpr_nested_subquery_binds_outer_not_inner`
11. `outerExpr_coalesce_preserves_outer_evaluation`
12. `allocTwoNestedAliases_distinct_and_monotone`
13. `stripTrailingCols_recovers_user_projection`
14. `distinctWithExtraOrder_collapses_when_order_determined`
15. `distinctWithExtraOrder_preserves_sliced_count`
16. `sliced_distinct_exists_iff_offset_lt_count`
17. `reverseOrderDir_involution_and_nulls_flip`
18. `chunked_iterator_preserves_exact_order`
-/

/-! ### Part 1: Post-Slice Scalar Annotations -/

-- Theorem 1: Non-aggregate, non-window single-valued scalar annotation commutes with LIMIT/OFFSET.
theorem postSlice_scalar_commutes_with_slice {Row Val : Type}
    (s : SliceSpec) (f : Row → Val) (rows : List Row) :
    (applySlice s rows).map (extendRow f) = applySlice s (rows.map (extendRow f)) := by
  unfold applySlice
  cases s.stop with
  | none =>
    simp [List.map_drop]
  | some hi =>
    simp [List.map_drop, List.map_take]

-- Theorem 2: Post-slice scalar annotation never changes the number of sliced rows.
theorem postSlice_scalar_preserves_length {Row Val : Type}
    (s : SliceSpec) (f : Row → Val) (rows : List Row) :
    (applySlice s (rows.map (extendRow f))).length = (applySlice s rows).length := by
  rw [← postSlice_scalar_commutes_with_slice s f rows]
  simp

-- Theorem 3: Post-slice values() + shadowing scalar annotate() commutes with slicing
-- and preserves exact projected width per row.
theorem postSlice_values_shadow_sound {Row Col Val : Type}
    (s : SliceSpec) (proj : Row → List Col) (shadow : Row → Val) (rows : List Row) :
    (applySlice s rows).map (projectAndShadow proj shadow) =
      applySlice s (rows.map (projectAndShadow proj shadow)) := by
  unfold applySlice
  cases s.stop with
  | none =>
    simp [List.map_drop]
  | some hi =>
    simp [List.map_drop, List.map_take]

-- Theorem 4: The post-slice / post-QUALIFY guard accepts an annotation iff it is
-- neither an aggregate, nor a window expression, nor a multi-valued join.
theorem postSlice_guard_iff_scalar_single_valued (m : ScalarAnnMeta) :
    canAnnotatePostSlice m = true ↔
      m.isAgg = false ∧ m.isWindow = false ∧ m.isMultiValuedJoin = false := by
  cases m with
  | mk isAgg isWin isMv =>
    cases isAgg <;> cases isWin <;> cases isMv <;> simp [canAnnotatePostSlice]

/-! ### Part 2: Post-QUALIFY Outer Scalar Projection -/

-- Theorem 5: Evaluating a non-window scalar expression inside the QUALIFY inner query
-- and projecting outer columns produces the exact same rows as filtering by QUALIFY first
-- and evaluating the scalar expression on the outer rows.
theorem postQualify_inner_eval_eq_outer_projection {Row WinVal Proj Val : Type}
    (qualPred : WinVal → Bool)
    (proj : Row → Proj)
    (scalarFn : Row → Val)
    (winRows : List (Row × WinVal)) :
    qualifyInnerScalar qualPred proj scalarFn winRows =
      qualifyOuterScalar qualPred proj scalarFn winRows := by
  induction winRows with
  | nil =>
    rfl
  | cons rw rest ih =>
    unfold qualifyInnerScalar qualifyOuterScalar at *
    cases hP : qualPred rw.2 <;> simp [hP, ih]

-- Theorem 6: Slicing after post-QUALIFY scalar annotation matches inner evaluation + outer slice.
theorem postQualify_with_slice_eq_outer_projection {Row WinVal Proj Val : Type}
    (s : SliceSpec)
    (qualPred : WinVal → Bool)
    (proj : Row → Proj)
    (scalarFn : Row → Val)
    (winRows : List (Row × WinVal)) :
    applySlice s (qualifyInnerScalar qualPred proj scalarFn winRows) =
      applySlice s (qualifyOuterScalar qualPred proj scalarFn winRows) := by
  rw [postQualify_inner_eval_eq_outer_projection]

-- Theorem 7: Adding a non-window scalar annotation after QUALIFY preserves exact row count.
theorem postQualify_count_invariant_under_scalar_ann {Row WinVal Proj Val : Type}
    (qualPred : WinVal → Bool)
    (proj : Row → Proj)
    (scalarFn : Row → Val)
    (winRows : List (Row × WinVal)) :
    (qualifyInnerScalar qualPred proj scalarFn winRows).length =
      (winRows.filter (fun rw => qualPred rw.2)).length := by
  rw [postQualify_inner_eval_eq_outer_projection]
  simp [qualifyOuterScalar]

/-! ### Part 3: `OuterRef` Prior-Annotation Lexical Scope Preservation -/

-- Theorem 8: A depth-1 OuterExpr restores the exact enclosing scope regardless of inner scope.
theorem outerExpr_depth1_restores_outer_scope
    (innerEnv : ScopeEnv) (outerStack : ScopeStack) (e : ScopedExpr) :
    evalScoped (innerEnv :: outerStack) (.outerExpr e 1) = evalScoped outerStack e := by
  simp [evalScoped]

-- Theorem 9: An OuterExpr at arbitrary nesting depth `prefixStack.length` restores `outerStack`.
theorem outerExpr_multilevel_restores_depth
    (prefixStack outerStack : ScopeStack) (e : ScopedExpr) :
    evalScoped (prefixStack ++ outerStack) (.outerExpr e prefixStack.length) =
      evalScoped outerStack e := by
  simp [evalScoped]

-- Theorem 10: A correlated Subquery annotation on `outerEnv` (whose inner predicate references
-- `outerCol none "id" 1`) resolves to `outerEnv` rather than `changedEnv` when referenced via
-- `OuterRef("ann")` inside `changedEnv`.
theorem outerExpr_nested_subquery_binds_outer_not_inner
    (changedEnv subEnv outerEnv : ScopeEnv) (ancestors : ScopeStack) :
    let annSubq := ScopedExpr.subqScalar subEnv (.outerCol none "id" 1)
    evalScoped (changedEnv :: outerEnv :: ancestors) (.outerExpr annSubq 1) =
      outerEnv.lookupCol none "id" := by
  simp [evalScoped, lookupAtDepth]

-- Theorem 11: Evaluating `Coalesce` inside an `OuterExpr` yields the exact value evaluated in
-- the enclosing scope.
theorem outerExpr_coalesce_preserves_outer_evaluation
    (innerEnv : ScopeEnv) (outerStack : ScopeStack) (a b : ScopedExpr) :
    evalScoped (innerEnv :: outerStack) (.outerExpr (.coalesce a b) 1) =
      evalScoped outerStack (.coalesce a b) := by
  simp [evalScoped]

-- Theorem 12: Sequential subquery alias allocation across an enclosing `Exists` subquery and an
-- inlined `OuterExpr` subquery always produces distinct aliases and advances the counter by 2.
theorem allocTwoNestedAliases_distinct_and_monotone (c : Nat) :
    let (a0, a1, c2) := allocTwoNestedAliases c
    a0 ≠ a1 ∧ c2 = c + 2 := by
  simp only [allocTwoNestedAliases, allocSubqAlias]
  refine ⟨?_, trivial⟩
  intro hEq
  cases hEq

/-! ### Part 4: `SELECT DISTINCT` Extra `ORDER BY` Stripping & Sliced `count` / `exists` -/

-- Theorem 13: Stripping trailing extra ORDER BY columns recovers the exact user projection.
theorem stripTrailingCols_recovers_user_projection {α : Type}
    (userCols extraCols : List α) :
    stripTrailingCols userCols.length (userCols ++ extraCols) = userCols := by
  simp [stripTrailingCols]

private theorem mem_map_fst_of_funcDep {Row Proj Ord : Type}
    (proj : Row → Proj) (ordKey : Row → Ord)
    (hDep : ∀ r1 r2, proj r1 = proj r2 → ordKey r1 = ordKey r2)
    (seenRows : List Row) (r : Row) :
    (proj r, ordKey r) ∈ seenRows.map (fun x => (proj x, ordKey x)) ↔
      proj r ∈ seenRows.map proj := by
  constructor
  · intro hMem
    rw [List.mem_map] at hMem ⊢
    rcases hMem with ⟨x, hx, hPair⟩
    exact ⟨x, hx, congrArg Prod.fst hPair⟩
  · intro hMem
    rw [List.mem_map] at hMem ⊢
    rcases hMem with ⟨x, hx, hProj⟩
    refine ⟨x, hx, ?_⟩
    exact Prod.ext hProj (hDep x r hProj)

private theorem distinctRowsAux_pair_funcDep {Row Proj Ord : Type}
    [DecidableEq Proj] [DecidableEq Ord]
    (proj : Row → Proj) (ordKey : Row → Ord)
    (hDep : ∀ r1 r2, proj r1 = proj r2 → ordKey r1 = ordKey r2)
    (seenRows rows : List Row) :
    (distinctRowsAux (seenRows.map (fun x => (proj x, ordKey x)))
      (rows.map (fun x => (proj x, ordKey x)))).map Prod.fst =
    distinctRowsAux (seenRows.map proj) (rows.map proj) := by
  induction rows generalizing seenRows with
  | nil =>
    simp [distinctRowsAux]
  | cons r rest ih =>
    simp only [List.map_cons, distinctRowsAux]
    by_cases hIn : proj r ∈ seenRows.map proj
    · have hPairIn : (proj r, ordKey r) ∈ seenRows.map (fun x => (proj x, ordKey x)) :=
        (mem_map_fst_of_funcDep proj ordKey hDep seenRows r).mpr hIn
      simp only [hIn, hPairIn, ↓reduceIte]
      exact ih seenRows
    · have hPairNotIn : (proj r, ordKey r) ∉ seenRows.map (fun x => (proj x, ordKey x)) := by
        intro hMem
        exact hIn ((mem_map_fst_of_funcDep proj ordKey hDep seenRows r).mp hMem)
      simp only [hIn, hPairNotIn, ↓reduceIte, List.map_cons]
      have hNext := ih (r :: seenRows)
      simpa [List.map_cons] using congrArg (proj r :: ·) hNext

-- Theorem 14: When the ORDER BY key is functionally determined by the projected columns
-- (for example, ORDER BY columns are a subset of SELECT columns or PK is selected),
-- deduplicating on `(proj, ordKey)` and stripping `ordKey` equals plain `DISTINCT proj`.
theorem distinctWithExtraOrder_collapses_when_order_determined {Row Proj Ord : Type}
    [DecidableEq Proj] [DecidableEq Ord]
    (proj : Row → Proj) (ordKey : Row → Ord)
    (hDep : ∀ r1 r2, proj r1 = proj r2 → ordKey r1 = ordKey r2)
    (rows : List Row) :
    distinctWithExtraOrder proj ordKey rows = distinctRows (rows.map proj) := by
  simpa [distinctWithExtraOrder, distinctRows] using
    distinctRowsAux_pair_funcDep proj ordKey hDep [] rows

-- Theorem 15: Sliced `distinct().count()` over the extra-order-augmented `SELECT DISTINCT`
-- returns the exact length of the sliced, stripped `SELECT DISTINCT` result set.
theorem distinctWithExtraOrder_preserves_sliced_count {Row Proj Ord : Type}
    [DecidableEq Proj] [DecidableEq Ord]
    (s : SliceSpec) (proj : Row → Proj) (ordKey : Row → Ord) (rows : List Row) :
    (applySlice s (distinctWithExtraOrder proj ordKey rows)).length =
      (applySlice s (distinctRows (rows.map (fun r => (proj r, ordKey r))))).length := by
  unfold distinctWithExtraOrder applySlice
  cases s.stop with
  | none =>
    simp [List.length_drop, List.length_map]
  | some hi =>
    simp [List.length_drop, List.length_take, List.length_map]

-- Theorem 16: For any non-empty slice spec (`stop = none` or `start < stop`),
-- sliced `SELECT DISTINCT` has results iff `start < (distinctRows projected).length`.
theorem sliced_distinct_exists_iff_offset_lt_count {α : Type} [DecidableEq α]
    (s : SliceSpec) (xs : List α)
    (hNonEmpty : sliceIsNonEmptySpec s = true) :
    sliceHasResults s (distinctRows xs) = true ↔ s.start < (distinctRows xs).length := by
  unfold sliceHasResults applySlice sliceIsNonEmptySpec at *
  cases hStop : s.stop with
  | none =>
    simp only [List.isEmpty_iff, Bool.not_eq_true', Bool.eq_false_iff, ne_eq,
      List.drop_eq_nil_iff, Nat.not_le]
  | some hi =>
    rw [hStop] at hNonEmpty
    simp only [decide_eq_true_eq] at hNonEmpty
    simp only [List.isEmpty_iff, Bool.not_eq_true', Bool.eq_false_iff, ne_eq,
      List.drop_eq_nil_iff, List.length_take, Nat.not_le]
    omega

/-! ### Part 5: Expression `ORDER BY` Reversal & Chunked `iterator()` Preservation -/

-- Theorem 17: Reversing an `OrderDir` is an involution that flips `descending` and swaps
-- `NULLS FIRST` <-> `NULLS LAST` while keeping `none` unchanged.
theorem reverseOrderDir_involution_and_nulls_flip (d : OrderDir) :
    reverseOrderDir (reverseOrderDir d) = d ∧
    (reverseOrderDir d).descending = !d.descending ∧
    (d.nullsFirst = none → (reverseOrderDir d).nullsFirst = none) ∧
    (d.nullsFirst = some true → (reverseOrderDir d).nullsFirst = some false) ∧
    (d.nullsFirst = some false → (reverseOrderDir d).nullsFirst = some true) := by
  cases d with
  | mk desc nf =>
    cases desc <;> cases nf with
    | none => simp [reverseOrderDir]
    | some b => cases b <;> simp [reverseOrderDir]

private theorem chunkListAux_flatten {α : Type} (chunkSize : Nat) (fuel : Nat) (xs : List α) :
    (chunkListAux chunkSize fuel xs).flatten = xs := by
  induction fuel generalizing xs with
  | zero =>
    cases xs <;> simp [chunkListAux]
  | succ n ih =>
    cases xs with
    | nil => simp [chunkListAux]
    | cons h t =>
      simp only [chunkListAux, List.flatten_cons]
      rw [ih ((h :: t).drop chunkSize)]
      exact List.take_append_drop chunkSize (h :: t)

-- Theorem 18: Streaming rows through `iterator(chunk_size=k)` produces the exact same ordered
-- list as materializing the full query at once, regardless of expression ordering or chunk size.
theorem chunked_iterator_preserves_exact_order {α : Type}
    (chunkSize : Nat) (rows : List α) :
    (chunkList chunkSize rows).flatten = rows := by
  exact chunkListAux_flatten chunkSize rows.length rows

end Stochelo.Wave9QueryPlans
