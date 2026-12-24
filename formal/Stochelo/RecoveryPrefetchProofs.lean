import Stochelo.RecoveryPrefetch

namespace Stochelo.RecoveryPrefetch

/-!
# Recovery & Nested Prefetch Machine-Checked Proofs (`RecoveryPrefetchProofs.lean`)

22 machine-checked theorems covering deepcopy, extended recovery, and nested prefetch invariants (complete proofs, standard Lean 4 axioms only):
1.  `deepcopyQuerySet_never_mutates_original`
2.  `deepcopyQuerySet_native_preserves_plan_and_resets_cache`
3.  `deepcopyQuerySet_native_compiles_identically`
4.  `deepcopyQuerySet_mutation_independence`
5.  `deepcopyQuerySet_recoverable_promotes_copy_without_mutating_original`
6.  `deepcopyQuerySet_fallback_preserves_original_native_plan`
7.  `recoverable_query_compiles_identically_to_django`
8.  `extractRecoverableQuery_rejects_disallowed_flags`
9.  `extractRecoverableQuery_rejects_joined_where_and_expr_rhs`
10. `extractRecoverableQuery_rejects_active_nonbase_join`
11. `extractRecoverableQuery_accepts_trimmed_zero_refcount_join`
12. `extractRecoverableQuery_rejects_unrestricted_sr_and_cleared_order`
13. `extractRecoverableQuery_accepts_soft_delete_sr_order_combo`
14. `nativePrefetchStep_eq_djangoGetPrefetchRows`
15. `nativePrefetchStep_independent_of_stale_cache`
16. `nativePrefetchStep_never_mutates_source_qs`
17. `nativePrefetchStep_fresh_after_insert`
18. `hasConflictingLookups_eq_djangoHasConflict`
19. `chained_prefix_extending_lookups_non_conflicting`
20. `reversed_prefix_order_conflicts`
21. `colliding_prefetch_to_conflict_iff_custom_qs`
22. `chained_level0_reuses_done_cache`
-/

-- Theorem 1: `deepcopyQuerySet` never mutates the source `QuerySet` in any branch.
theorem deepcopyQuerySet_never_mutates_original
    (qs : NativeQuerySetState) (canDeepcopyNative : Bool) :
    (deepcopyQuerySet qs canDeepcopyNative).1 = qs := by
  unfold deepcopyQuerySet
  cases qs.djangoQuery <;> cases qs.nativePlan <;> simp
  · split <;> rfl
  · split <;> rfl

-- Theorem 2: Deepcopying a native `QuerySet` preserves its native plan, keeps `_query = none`,
-- and resets `_result_cache = none` and `_prefetch_done = false`.
theorem deepcopyQuerySet_native_preserves_plan_and_resets_cache
    (qs : NativeQuerySetState) (p : NativePlanModel)
    (hNoDjango : qs.djangoQuery = none)
    (hNative : qs.nativePlan = some p) :
    let copied := (deepcopyQuerySet qs true).2
    copied.nativePlan = some p ∧
    copied.djangoQuery = none ∧
    copied.resultCache = none ∧
    copied.prefetchDone = false := by
  simp [deepcopyQuerySet, hNoDjango, hNative]

-- Theorem 3: Deepcopying a native `QuerySet` preserves exact compiled SQL semantics.
theorem deepcopyQuerySet_native_compiles_identically
    (qs : NativeQuerySetState) (p : NativePlanModel)
    (hNoDjango : qs.djangoQuery = none)
    (hNative : qs.nativePlan = some p) :
    compileQuerySet (deepcopyQuerySet qs true).2 = compileQuerySet qs := by
  simp [deepcopyQuerySet, compileQuerySet, hNoDjango, hNative]

-- Theorem 4: Adding a filter to the deep copy never alters the original `QuerySet` or its plan.
theorem deepcopyQuerySet_mutation_independence
    (qs : NativeQuerySetState) (p : NativePlanModel) (pred : String)
    (hNoDjango : qs.djangoQuery = none)
    (hNative : qs.nativePlan = some p) :
    let pair := deepcopyQuerySet qs true
    let mutatedCopy := addFilterToQs pair.2 pred
    pair.1.nativePlan = some p ∧
    mutatedCopy.nativePlan = some { p with filters := p.filters ++ [pred] } ∧
    pair.1.nativePlan ≠ mutatedCopy.nativePlan := by
  simp only [deepcopyQuerySet, hNoDjango, hNative, ↓reduceIte, addFilterToQs, ne_eq,
    Option.some.injEq, true_and]
  intro hEq
  have hLen := congrArg (fun x => x.filters.length) hEq
  simp at hLen

-- Theorem 5: Deepcopying a recoverable import-time `QuerySet` promotes the copy to a native plan
-- while keeping the original import-time `QuerySet` untouched.
theorem deepcopyQuerySet_recoverable_promotes_copy_without_mutating_original
    (qs : NativeQuerySetState) (q : NativePlanModel)
    (hDjango : qs.djangoQuery = some q)
    (hNoNative : qs.nativePlan = none)
    (hRec : qs.recoverableDjangoQuery = true) :
    let pair := deepcopyQuerySet qs true
    pair.1 = qs ∧
    pair.2.nativePlan = some q ∧
    pair.2.djangoQuery = none ∧
    pair.2.resultCache = none ∧
    pair.2.prefetchDone = false := by
  simp [deepcopyQuerySet, hDjango, hNoNative, hRec]

-- Theorem 6: If deepcopying a native attribute fails, the copy falls back cleanly while the
-- original `QuerySet` retains its native plan and `_query = none`.
theorem deepcopyQuerySet_fallback_preserves_original_native_plan
    (qs : NativeQuerySetState) (p : NativePlanModel)
    (hNoDjango : qs.djangoQuery = none)
    (hNative : qs.nativePlan = some p) :
    let pair := deepcopyQuerySet qs false
    pair.1.nativePlan = some p ∧
    pair.1.djangoQuery = none ∧
    pair.2.nativePlan = none ∧
    pair.2.djangoQuery = some p ∧
    pair.2.resultCache = none ∧
    pair.2.prefetchDone = false := by
  simp [deepcopyQuerySet, hNoDjango, hNative]

-- Theorem 7: Every query accepted by `extractRecoverableQuery` compiles identically
-- to the recovered `RecoveredNativeSpec`.
theorem recoverable_query_compiles_identically_to_django
    (q : ExtendedDjangoQuery) (table : String)
    (validCols : List String) (validSrPaths : List (List String))
    (spec : RecoveredNativeSpec)
    (hRec : extractRecoverableQuery q table validCols validSrPaths = some spec) :
    compileExtendedDjango q validCols validSrPaths = compileRecoveredSpec spec := by
  have hTable : q.modelTable = table := by
    unfold extractRecoverableQuery at hRec
    split at hRec
    · rename_i hCond
      simp only [Bool.and_eq_true] at hCond
      exact beq_iff_eq.mp hCond.1.1.1.1.1
    · cases hRec
  subst hTable
  simp [compileExtendedDjango, hRec]

-- Theorem 8: Every disallowed `sql.Query` flag causes `extractRecoverableQuery` to return `none`.
theorem extractRecoverableQuery_rejects_disallowed_flags
    (table : String) (validCols : List String) (validSrPaths : List (List String)) :
    let q := initExtendedQuery table
    extractRecoverableQuery { q with hasAnnotations := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasFilteredRelations := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasExtra := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasDeferred := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with lowMark := 1 } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with highMark := some 10 } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with distinct := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasDistinctFields := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasCombinator := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with standardOrdering := false } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with defaultCols := false } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasGroupBy := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with selectForUpdate := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasValuesSelect := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasExplicitSelect := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with isEmptySet := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasExplain := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with filterSticky := true } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with hasCustomAttr := true } table validCols validSrPaths = none := by
  simp [initExtendedQuery, extractRecoverableQuery, hasCleanSafetyFlags]

-- Theorem 9: Joined column predicates (`alias ≠ baseTable`) and non-constant RHS expressions
-- are always rejected by `extractRecoverableQuery`.
theorem extractRecoverableQuery_rejects_joined_where_and_expr_rhs
    (table otherAlias col : String) (op : LookupOp)
    (validCols : List String) (validSrPaths : List (List String))
    (hNe : otherAlias ≠ table) :
    let q := initExtendedQuery table
    extractRecoverableQuery
      { q with whereExpr := .leaf otherAlias col op true } table validCols validSrPaths = none ∧
    extractRecoverableQuery
      { q with whereExpr := .leaf table col op false } table validCols validSrPaths = none ∧
    extractRecoverableQuery
      { q with whereExpr := .unsupported } table validCols validSrPaths = none := by
  have hBeq : (otherAlias == table) = false := beq_false_of_ne hNe
  simp [initExtendedQuery, extractRecoverableQuery, isRecoverableWhere, hBeq]

-- Theorem 10: Any active non-base join (`refcount > 0`) or filtered-relation join in `alias_map`
-- is rejected by `extractRecoverableQuery`.
theorem extractRecoverableQuery_rejects_active_nonbase_join
    (table joinAlias joinTable : String) (rc : Nat)
    (validCols : List String) (validSrPaths : List (List String))
    (hPos : rc > 0) :
    let q := initExtendedQuery table
    let activeJoin : JoinAliasEntry :=
      { alias := joinAlias
        table := joinTable
        refcount := rc
        isBase := false
        isStandardJoin := true
        isFilteredRel := false }
    let frJoin : JoinAliasEntry :=
      { alias := joinAlias
        table := joinTable
        refcount := 0
        isBase := false
        isStandardJoin := true
        isFilteredRel := true }
    extractRecoverableQuery { q with aliases := [activeJoin] } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with aliases := [frJoin] } table validCols validSrPaths = none := by
  have hRc : (rc == 0) = false := beq_false_of_ne (Nat.ne_of_gt hPos)
  simp [initExtendedQuery, extractRecoverableQuery, isRecoverableAliases, isRecoverableAliasEntry, hRc]

-- Theorem 11: A trimmed zero-refcount standard join (created by Django for FK lookups or compiled
-- `select_related`) preserves recoverability alongside the base table entry.
theorem extractRecoverableQuery_accepts_trimmed_zero_refcount_join
    (table joinAlias joinTable : String)
    (validCols : List String) (validSrPaths : List (List String))
    (hNe : joinAlias ≠ table) :
    let q := initExtendedQuery table
    let baseEntry : JoinAliasEntry :=
      { alias := table, table := table, refcount := 1, isBase := true, isStandardJoin := false, isFilteredRel := false }
    let trimmedJoin : JoinAliasEntry :=
      { alias := joinAlias, table := joinTable, refcount := 0, isBase := false, isStandardJoin := true, isFilteredRel := false }
    (extractRecoverableQuery { q with aliases := [baseEntry, trimmedJoin] } table validCols validSrPaths).isSome = true := by
  have hBne : (joinAlias != table) = true := bne_iff_ne.mpr hNe
  simp [initExtendedQuery, extractRecoverableQuery, hasCleanSafetyFlags, isRecoverableWhere,
    isRecoverableAliases, isRecoverableAliasEntry, isRecoverableSelectRel, isRecoverableOrderBy, hBne]

-- Theorem 12: Unrestricted `select_related()` (`True`) and cleared ordering (`order_by()`)
-- are soundly rejected.
theorem extractRecoverableQuery_rejects_unrestricted_sr_and_cleared_order
    (table : String) (validCols : List String) (validSrPaths : List (List String)) :
    let q := initExtendedQuery table
    extractRecoverableQuery { q with selectRel := .unrestricted } table validCols validSrPaths = none ∧
    extractRecoverableQuery { q with orderBy := .cleared } table validCols validSrPaths = none := by
  simp [initExtendedQuery, extractRecoverableQuery, isRecoverableSelectRel, isRecoverableOrderBy]

-- Theorem 13: A combined soft-delete filter + forward `select_related` + explicit `order_by`
-- import-time query recovers cleanly with exact preserved structure.
theorem extractRecoverableQuery_accepts_soft_delete_sr_order_combo :
    let w : WhereExpr :=
      .andNode (.leaf "tpl_table" "deleted_at" .isNull true)
        (.notNode (.leaf "tpl_table" "status" .exact true))
    let q : ExtendedDjangoQuery :=
      { initExtendedQuery "tpl_table" with
        whereExpr := w
        selectRel := .paths [["org"]]
        orderBy := .explicit ["name"] }
    extractRecoverableQuery q "tpl_table" ["id", "name", "status", "deleted_at"] [["org"]] =
      some
        { table := "tpl_table"
          whereExpr := w
          selectRelPaths := [["org"]]
          orderByCols := ["name"] } := by
  decide

-- Theorem 14: Native prefetch produces the exact same rows as Django's `get_prefetch_querysets`
-- for any `PrefetchQuerySet` (regardless of whether `resultCache` is `none`, `some []`, or populated).
theorem nativePrefetchStep_eq_djangoGetPrefetchRows
    (db : List DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat) :
    (nativePrefetchStep db pqs parentKeys).2 = djangoGetPrefetchRows db pqs parentKeys := by
  rfl

-- Theorem 15: Replacing `resultCache` on a `PrefetchQuerySet` (e.g., `Prefetch.__getstate__` setting `[]`
-- or prior user evaluation caching stale rows) never alters prefetched rows.
theorem nativePrefetchStep_independent_of_stale_cache
    (db : List DbRow) (pqs : PrefetchQuerySet) (c1 c2 : Option (List DbRow)) (parentKeys : List Nat) :
    (nativePrefetchStep db { pqs with resultCache := c1 } parentKeys).2 =
      (nativePrefetchStep db { pqs with resultCache := c2 } parentKeys).2 := by
  rfl

-- Theorem 16: Native prefetch never mutates the source `PrefetchQuerySet` or its `_result_cache`.
theorem nativePrefetchStep_never_mutates_source_qs
    (db : List DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat) :
    (nativePrefetchStep db pqs parentKeys).1 = pqs := by
  rfl

-- Theorem 17: Inserting a new matching row into the database after `pqs` was already evaluated
-- causes prefetch to return that new row (matching Django's fresh clone semantics).
theorem nativePrefetchStep_fresh_after_insert
    (db : List DbRow) (newRow : DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat)
    (hPred : pqs.pred newRow = true)
    (hKey : parentKeys.contains newRow.fk = true) :
    newRow ∈ (nativePrefetchStep (newRow :: db) pqs parentKeys).2 := by
  simp [nativePrefetchStep, hPred, List.contains_iff_mem.mp hKey]

private theorem nonEmptyPrefixesAux_append_singleton
    (pre xs : List String) (seg : String) :
    nonEmptyPrefixesAux pre (xs ++ [seg]) =
      nonEmptyPrefixesAux pre xs ++ [pre ++ xs ++ [seg]] := by
  induction xs generalizing pre with
  | nil => simp [nonEmptyPrefixesAux]
  | cons x xs' ihX =>
    simp only [List.cons_append, nonEmptyPrefixesAux]
    rw [ihX (pre ++ [x])]
    simp [List.append_assoc]

private theorem nonEmptyPrefixes_append_singleton (xs : List String) (seg : String) :
    nonEmptyPrefixes (xs ++ [seg]) = nonEmptyPrefixes xs ++ [xs ++ [seg]] := by
  simpa [nonEmptyPrefixes] using nonEmptyPrefixesAux_append_singleton [] xs seg

private theorem nonEmptyPrefixesAux_prefix_closed
    (acc : List String) (path : List String) (q : List String)
    (hMem : q ∈ nonEmptyPrefixesAux acc path) :
    ∀ r, r ∈ nonEmptyPrefixes q → r ∈ nonEmptyPrefixes acc ∨ r ∈ nonEmptyPrefixesAux acc path := by
  induction path generalizing acc with
  | nil => simp [nonEmptyPrefixesAux] at hMem
  | cons seg rest ih =>
    simp only [nonEmptyPrefixesAux, List.mem_cons] at hMem
    rcases hMem with rfl | hTail
    · intro r hr
      rw [nonEmptyPrefixes_append_singleton, List.mem_append, List.mem_singleton] at hr
      rcases hr with hInAcc | rfl
      · exact Or.inl hInAcc
      · exact Or.inr (List.mem_cons_self ..)
    · intro r hr
      have hRec := ih (acc ++ [seg]) hTail r hr
      rcases hRec with hInAccSeg | hInRest
      · rw [nonEmptyPrefixes_append_singleton, List.mem_append, List.mem_singleton] at hInAccSeg
        rcases hInAccSeg with hL | rfl
        · exact Or.inl hL
        · exact Or.inr (List.mem_cons_self ..)
      · exact Or.inr (List.mem_cons_of_mem _ hInRest)

private theorem prefixClosed_append_prefixes
    (seen : List (List String)) (path : List String)
    (hClosed : ∀ p ∈ seen, ∀ r ∈ nonEmptyPrefixes p, r ∈ seen) :
    ∀ p ∈ seen ++ nonEmptyPrefixes path, ∀ r ∈ nonEmptyPrefixes p, r ∈ seen ++ nonEmptyPrefixes path := by
  intro p hp r hr
  rw [List.mem_append] at hp ⊢
  rcases hp with hInSeen | hInPref
  · exact Or.inl (hClosed p hInSeen r hr)
  · have h := nonEmptyPrefixesAux_prefix_closed [] path p hInPref r hr
    rcases h with hNil | hInPath
    · simp [nonEmptyPrefixes, nonEmptyPrefixesAux] at hNil
    · exact Or.inr hInPath

private theorem hasConflictAux_ext
    (ls : List PrefetchLookup) :
    ∀ (s1 s2 : List (List String)),
      (∀ x, x ∈ s1 ↔ x ∈ s2) →
      hasConflictAux s1 ls = hasConflictAux s2 ls := by
  induction ls with
  | nil => intro _ _ _; rfl
  | cons l ls' ihL =>
    intro s1 s2 hIff
    unfold hasConflictAux
    by_cases hE : (l.throughPath.isEmpty || l.toPath.isEmpty) = true
    · simp [hE]
    · have hEf : (l.throughPath.isEmpty || l.toPath.isEmpty) = false := Bool.eq_false_iff.mpr hE
      have hCont : s1.contains l.toPath = s2.contains l.toPath := by
        by_cases h1 : s1.contains l.toPath = true
        · have h2 : s2.contains l.toPath = true :=
            List.contains_iff_mem.mpr ((hIff l.toPath).mp (List.contains_iff_mem.mp h1))
          rw [h1, h2]
        · have h1f : s1.contains l.toPath = false := Bool.eq_false_iff.mpr h1
          have h2f : s2.contains l.toPath = false := Bool.eq_false_iff.mpr fun h2 =>
            h1 (List.contains_iff_mem.mpr ((hIff l.toPath).mpr (List.contains_iff_mem.mp h2)))
          rw [h1f, h2f]
      simp only [hEf, Bool.false_eq_true, ↓reduceIte, hCont]
      by_cases hC : (l.hasCustomQs && s2.contains l.toPath) = true
      · simp only [hC, ↓reduceIte]
      · have hCf : (l.hasCustomQs && s2.contains l.toPath) = false := Bool.eq_false_iff.mpr hC
        simp only [hCf, Bool.false_eq_true, ↓reduceIte]
        apply ihL
        intro x
        simp only [List.mem_append, hIff]

private theorem hasConflictAux_eq_djangoConflictAux
    (lookups : List PrefetchLookup) :
    ∀ (seen : List (List String)),
      (∀ p ∈ seen, ∀ r ∈ nonEmptyPrefixes p, r ∈ seen) →
      hasConflictAux seen lookups = djangoConflictAux seen lookups := by
  induction lookups with
  | nil =>
    intro _ _
    rfl
  | cons lkp rest ih =>
    intro seen hClosed
    unfold hasConflictAux djangoConflictAux
    by_cases hEmpty : (lkp.throughPath.isEmpty || lkp.toPath.isEmpty) = true
    · simp [hEmpty]
    · have hEmptyF : (lkp.throughPath.isEmpty || lkp.toPath.isEmpty) = false :=
        Bool.eq_false_iff.mpr hEmpty
      simp only [hEmptyF, Bool.false_eq_true, ↓reduceIte]
      by_cases hSeen : seen.contains lkp.toPath = true
      · by_cases hCustom : lkp.hasCustomQs = true
        · simp only [hSeen, hCustom, Bool.and_self, ↓reduceIte]
        · have hCustomF : lkp.hasCustomQs = false := Bool.eq_false_iff.mpr hCustom
          simp only [hSeen, hCustomF, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
          have hMem : lkp.toPath ∈ seen := List.contains_iff_mem.mp hSeen
          have hSub : ∀ z, z ∈ nonEmptyPrefixes lkp.toPath → z ∈ seen :=
            fun z hz => hClosed lkp.toPath hMem z hz
          have hIff : ∀ x, x ∈ seen ++ nonEmptyPrefixes lkp.toPath ↔ x ∈ seen := by
            intro x
            simp only [List.mem_append]
            exact ⟨fun h => h.elim id (hSub x), Or.inl⟩
          rw [hasConflictAux_ext rest (seen ++ nonEmptyPrefixes lkp.toPath) seen hIff]
          exact ih seen hClosed
      · have hNotSeen : seen.contains lkp.toPath = false := Bool.eq_false_iff.mpr hSeen
        simp only [hNotSeen, Bool.and_false, Bool.false_eq_true, ↓reduceIte]
        exact ih (seen ++ nonEmptyPrefixes lkp.toPath) (prefixClosed_append_prefixes seen lkp.toPath hClosed)

-- Theorem 18: `_has_conflicting_or_duplicate_lookups` is provably equivalent to Django 6.0.11's
-- `done_queries` conflict detection across all lookup lists.
theorem hasConflictingLookups_eq_djangoHasConflict (lookups : List PrefetchLookup) :
    hasConflictingLookups lookups = djangoHasConflict lookups := by
  apply hasConflictAux_eq_djangoConflictAux lookups []
  intro _ h
  cases h

-- Theorem 19: Chained prefix-extending lookups (`Prefetch("a", qs1)` followed by
-- `Prefetch("a__b", qs2)`) are always non-conflicting.
theorem chained_prefix_extending_lookups_non_conflicting (a b : String) :
    hasConflictingLookups
      [ { throughPath := [a], toPath := [a], hasCustomQs := true },
        { throughPath := [a, b], toPath := [a, b], hasCustomQs := true } ] = false := by
  simp [hasConflictingLookups, hasConflictAux, nonEmptyPrefixes, nonEmptyPrefixesAux]

-- Theorem 20: Reversed order (`Prefetch("a__b", qs2)` followed by `Prefetch("a", qs1)`)
-- is detected as a conflict, matching Django's `ValueError`.
theorem reversed_prefix_order_conflicts (a b : String) :
    hasConflictingLookups
      [ { throughPath := [a, b], toPath := [a, b], hasCustomQs := true },
        { throughPath := [a], toPath := [a], hasCustomQs := true } ] = true := by
  simp [hasConflictingLookups, hasConflictAux, nonEmptyPrefixes, nonEmptyPrefixesAux]

-- Theorem 21: Colliding `toPath` conflicts iff the second lookup supplies a custom queryset.
theorem colliding_prefetch_to_conflict_iff_custom_qs
    (a b : String) (qs1 qs2 : Bool) :
    hasConflictingLookups
      [ { throughPath := [a], toPath := [a], hasCustomQs := qs1 },
        { throughPath := [b], toPath := [a], hasCustomQs := qs2 } ] = qs2 := by
  cases qs1 <;> cases qs2 <;>
    simp [hasConflictingLookups, hasConflictAux, nonEmptyPrefixes, nonEmptyPrefixesAux]

-- Theorem 22: After `[a]` runs and populates `doneQueries`, executing `[a, b]` skips
-- level 0 (`[a]`) via `doneQueries` and fetches only level 1 (`[a, b]`).
theorem chained_level0_reuses_done_cache (a b : String) :
    let (_, doneAfterA) := execLookupLevels [] [a]
    let (fetchedForAB, doneAfterAB) := execLookupLevels doneAfterA [a, b]
    fetchedForAB = [[a, b]] ∧ doneAfterAB = [[a], [a, b]] := by
  simp [execLookupLevels, nonEmptyPrefixes, nonEmptyPrefixesAux]

end Stochelo.RecoveryPrefetch
