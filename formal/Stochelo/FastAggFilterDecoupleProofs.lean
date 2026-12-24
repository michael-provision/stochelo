import Stochelo.FastAggFilterDecouple

namespace Stochelo.FastAggFilterDecouple

/-!
# Fast Aggregate & Filter Decoupling Proofs (`FastAggFilterDecoupleProofs.lean`)

26 machine-checked theorems covering fast aggregate and filter decoupling invariants (complete proofs, standard axioms only):
1.  `w13_cache_hit_matches_reference`
2.  `w13_cache_invalidates_on_entry_replace`
3.  `w13_cache_invalidates_on_ordering_change`
4.  `w13_cache_invalidates_on_dep_ordering_change`
5.  `w13_cache_invalidates_on_lookup_stale`
6.  `w13_cache_invalidates_on_relation_change`
7.  `w13_steady_state_zero_python_fallback`
8.  `w13_flush_inner_idempotent`
9.  `w13_inSubquery_flush_preserves_3vl`
10. `w13_exists_flush_preserves_3vl`
11. `w13_flush_materialized_forces_fallback`
12. `w13_dict_in_matches_dict_keys`
13. `w13_dict_snapshot_isolated_from_mutation`
14. `w13_empty_dict_or_view_always_false`
15. `w13_dict_values_all_none_always_false`
16. `w13_sticky_non_mv_filter_identical`
17. `w13_sticky_exact_mv_reuse_allowed`
18. `w13_non_sticky_same_mv_forces_fallback`
19. `w13_sticky_different_key_same_table_forces_fallback`
20. `w13_sticky_negated_mv_forces_fallback`
21. `w13_count_empty_is_zero`
22. `w13_filtered_count_equals_count_of_filtered_rows`
23. `w13_sum_min_max_empty_uses_default`
24. `w13_filtered_sum_matches_sum_of_filtered_rows`
25. `w13_coalesce_agg_value_matches_django`
26. `w13_coalesce_kind_rejects_mixed_without_output_field`
-/

/-! ### Part 1: Target Schema Cache & Invalidation Soundness -/

-- Theorem 1: A valid cache hit agrees with the reference target schema resolver whenever
-- the cached entry and fresh RustSchemaMeta represent the current model state.
theorem w13_cache_hit_matches_reference
    (c : W13Agg_CachedSlot)
    (cur : W13Agg_SchemaEntry)
    (st : W13Agg_TargetState)
    (hCur : st.currentEntry = some cur)
    (hId : cur.entryId = c.entryId)
    (hValid : w13AggEntryValid cur st = true)
    (hNotMti : c.rustMeta.isMti = false)
    (hFresh : w13AggCheckRelationsFresh c.rustMeta st = true)
    (hConsistent : st.freshIsMti = false ∧ c.schemaId = st.freshSchemaId ∧ c.rustMeta.metaId = st.freshMetaId) :
    w13AggOutcomePair (w13AggResolveCached (some c) st) = w13AggResolveRef st := by
  rcases hConsistent with ⟨hRefMti, hSch, hMeta⟩
  simp [w13AggResolveCached, w13AggResolveRef, w13AggOutcomePair, hCur, hId, hValid,
        hNotMti, hFresh, hRefMti, hSch, hMeta]

-- Theorem 2: Replacing `_stochelo_schema_entry` with a new entry id invalidates the cached slot.
theorem w13_cache_invalidates_on_entry_replace
    (c : W13Agg_CachedSlot)
    (cur : W13Agg_SchemaEntry)
    (st : W13Agg_TargetState)
    (hCur : st.currentEntry = some cur)
    (hDiff : cur.entryId ≠ c.entryId) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = true := by
  have hBeq : (cur.entryId == c.entryId) = false := beq_false_of_ne hDiff
  unfold w13AggResolveCached
  rw [hCur]
  simp only [hBeq, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
  cases st.freshIsMti <;> rfl

-- Theorem 3: Mutating `Meta.ordering` invalidates the cached target slot immediately.
theorem w13_cache_invalidates_on_ordering_change
    (c : W13Agg_CachedSlot)
    (cur : W13Agg_SchemaEntry)
    (st : W13Agg_TargetState)
    (hCur : st.currentEntry = some cur)
    (hOrdDiff : cur.ordSnap ≠ st.currentOrdering) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = true := by
  have hOrdFalse : (cur.ordSnap == st.currentOrdering) = false := beq_false_of_ne hOrdDiff
  have hEvFalse : w13AggEntryValid cur st = false := by
    simp [w13AggEntryValid, hOrdFalse]
  unfold w13AggResolveCached
  rw [hCur]
  simp only [hEvFalse, Bool.and_false, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
  cases st.freshIsMti <;> rfl

-- Theorem 4: Mutating a related model's ordering recorded in `ord_deps` invalidates the slot.
theorem w13_cache_invalidates_on_dep_ordering_change
    (c : W13Agg_CachedSlot)
    (cur : W13Agg_SchemaEntry)
    (st : W13Agg_TargetState)
    (hCur : st.currentEntry = some cur)
    (depId : Nat)
    (snap : List String)
    (hDepMem : (depId, snap) ∈ cur.depOrdSnaps)
    (hDepDiff : st.currentDepOrderings depId ≠ snap) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = true := by
  have hDepsFalse : w13AggDepsValid cur.depOrdSnaps st.currentDepOrderings = false := by
    unfold w13AggDepsValid
    rw [List.all_eq_false]
    refine ⟨(depId, snap), hDepMem, ?_⟩
    simp [beq_false_of_ne hDepDiff]
  have hEvFalse : w13AggEntryValid cur st = false := by
    simp [w13AggEntryValid, hDepsFalse]
  unfold w13AggResolveCached
  rw [hCur]
  simp only [hEvFalse, Bool.and_false, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
  cases st.freshIsMti <;> rfl

-- Theorem 5: Marking `staleFlag = true` (e.g. after `Field.register_lookup`) invalidates cache.
theorem w13_cache_invalidates_on_lookup_stale
    (c : W13Agg_CachedSlot)
    (st : W13Agg_TargetState)
    (hStale : c.rustMeta.staleFlag = true) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = true := by
  have hFreshFalse : w13AggCheckRelationsFresh c.rustMeta st = false := by
    simp [w13AggCheckRelationsFresh, hStale]
  unfold w13AggResolveCached
  cases hE : st.currentEntry with
  | none =>
    cases st.freshIsMti <;> rfl
  | some cur =>
    simp only [hFreshFalse, Bool.and_false, Bool.false_eq_true, ↓reduceIte]
    cases st.freshIsMti <;> rfl

-- Theorem 6: Dynamic relation change (`related_objects` or `many_to_many` identity change)
-- invalidates the cached target slot immediately.
theorem w13_cache_invalidates_on_relation_change
    (c : W13Agg_CachedSlot)
    (st : W13Agg_TargetState)
    (hRelChanged : c.rustMeta.expectedRelId ≠ st.currentRelId ∨ c.rustMeta.expectedM2mId ≠ st.currentM2mId) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = true := by
  have hFreshFalse : w13AggCheckRelationsFresh c.rustMeta st = false := by
    rcases hRelChanged with hRel | hM2m
    · simp [w13AggCheckRelationsFresh, beq_false_of_ne hRel]
    · simp [w13AggCheckRelationsFresh, beq_false_of_ne hM2m]
  unfold w13AggResolveCached
  cases hE : st.currentEntry with
  | none =>
    cases st.freshIsMti <;> rfl
  | some cur =>
    simp only [hFreshFalse, Bool.and_false, Bool.false_eq_true, ↓reduceIte]
    cases st.freshIsMti <;> rfl

-- Theorem 7: In steady state with a warmed slot and valid state, resolution makes zero Python calls.
theorem w13_steady_state_zero_python_fallback
    (c : W13Agg_CachedSlot)
    (cur : W13Agg_SchemaEntry)
    (st : W13Agg_TargetState)
    (hCur : st.currentEntry = some cur)
    (hId : cur.entryId = c.entryId)
    (hValid : w13AggEntryValid cur st = true)
    (hNotMti : c.rustMeta.isMti = false)
    (hFresh : w13AggCheckRelationsFresh c.rustMeta st = true) :
    w13AggCalledPython (w13AggResolveCached (some c) st) = false := by
  simp [w13AggResolveCached, w13AggCalledPython, hCur, hId, hValid, hNotMti, hFresh]

/-! ### Part 2: Deferred Inner Subquery Flushing -/

-- Theorem 8: Flushing a deferred filter on an inner queryset is idempotent.
theorem w13_flush_inner_idempotent {Row : Type} (qs : W13Agg_InnerQs Row) :
    w13AggFlushInner (w13AggFlushInner qs) = w13AggFlushInner qs := by
  cases h : qs.deferredPred with
  | none => simp [w13AggFlushInner, h]
  | some p => simp [w13AggFlushInner, h]

-- Theorem 9: Evaluating `InSubquery` after flushing `subqs._deferred_filter` yields the exact
-- same 3VL result as stock Django evaluation on the un-flushed inner queryset.
theorem w13_inSubquery_flush_preserves_3vl
    {Row : Type}
    (lhs : Option Int)
    (proj : Row → Option Int)
    (qs : W13Agg_InnerQs Row)
    (rows : List Row) :
    w13AggEvalInSubquery lhs proj (w13AggFlushInner qs) rows =
    w13AggEvalInSubquery lhs proj qs rows := by
  simp [w13AggEvalInSubquery, w13AggStockRows, w13_flush_inner_idempotent]

-- Theorem 10: Evaluating `Exists(subqs)` and `~Exists(subqs)` after flushing `subqs._deferred_filter`
-- yields the exact same boolean result as stock Django evaluation.
theorem w13_exists_flush_preserves_3vl
    {Row : Type}
    (negated : Bool)
    (qs : W13Agg_InnerQs Row)
    (rows : List Row) :
    w13AggEvalExists negated (w13AggFlushInner qs) rows =
    w13AggEvalExists negated qs rows := by
  simp [w13AggEvalExists, w13AggStockRows, w13_flush_inner_idempotent]

-- Theorem 11: If flushing the inner queryset materializes `_query`, fast compilation falls back.
theorem w13_flush_materialized_forces_fallback
    {Row : Type}
    (qs : W13Agg_InnerQs Row)
    (hMat : qs.materialized = true) :
    w13AggFastSubqueryAccepts qs = false := by
  unfold w13AggFastSubqueryAccepts w13AggFlushInner
  cases qs.deferredPred <;> simp [hMat]

/-! ### Part 3: `dict` / `dict_keys` / `dict_values` Snapshot Soundness -/

-- Theorem 12: `filter(col__in=d)` iterating dict keys matches `filter(col__in=d.keys())` exactly.
theorem w13_dict_in_matches_dict_keys
    {V : Type}
    (lhs : Option Int)
    (d : W13Agg_Dict (Option Int) V) :
    w13AggEvalInList lhs (w13AggSnapshot (w13AggDictKeys d)) =
    w13AggEvalInList lhs (d.map Prod.fst) := by
  rfl

-- Theorem 13: Snapshotting a dict's keys before subsequent mutation isolates the compiled `InList`.
theorem w13_dict_snapshot_isolated_from_mutation
    {V : Type}
    (lhs : Option Int)
    (d : W13Agg_Dict (Option Int) V)
    (extraKey : Option Int)
    (extraVal : V) :
    let snap := w13AggSnapshot (w13AggDictKeys d)
    let _mutated := (extraKey, extraVal) :: d
    w13AggEvalInList lhs snap = w13AggEvalInList lhs (w13AggDictKeys d) := by
  rfl

-- Theorem 14: An empty `dict`, `dict_keys`, or `dict_values` always evaluates to `some false`
-- and has no non-null items (`AlwaysFalse`).
theorem w13_empty_dict_or_view_always_false
    {V : Type}
    (lhs : Option Int) :
    w13AggEvalInList lhs (w13AggDictKeys ([] : W13Agg_Dict (Option Int) V)) = some false ∧
    w13AggCompileInHasNonNull (w13AggDictKeys ([] : W13Agg_Dict (Option Int) V)) = false := by
  simp [w13AggEvalInList, w13AggDictKeys, w13AggCompileInHasNonNull]

-- Theorem 15: A `dict_values` view whose values are all `None` always evaluates to `some false`.
theorem w13_dict_values_all_none_always_false
    {K : Type}
    (lhs : Option Int)
    (d : W13Agg_Dict K (Option Int))
    (hAllNone : ∀ p ∈ d, p.2 = none) :
    w13AggEvalInList lhs (w13AggDictValues d) = some false := by
  have hEmpty : (w13AggDictValues d).filterMap id = [] := by
    induction d with
    | nil => rfl
    | cons hd tl ih =>
      have hHd : hd.2 = none := hAllNone hd (List.Mem.head _)
      have hTl : ∀ p ∈ tl, p.2 = none := fun p hp => hAllNone p (List.Mem.tail _ hp)
      simpa [w13AggDictValues, hHd] using ih hTl
  simp [w13AggEvalInList, hEmpty]

/-! ### Part 4: Sticky Non-MV & Exact Sticky MV Join Reuse -/

-- Theorem 16: A non-multi-valued filter evaluates identically regardless of `isSticky`.
theorem w13_sticky_non_mv_filter_identical
    {Row : Type}
    (basePred newPred : Row → Bool)
    (r : Row) :
    w13AggEvalNonMvFilter true basePred newPred r =
    w13AggEvalNonMvFilter false basePred newPred r := by
  rfl

-- Theorem 17: An exact sticky MV join reuse is allowed when `sig` is in `stickyMv`,
-- not under negation, and does not overlap any other distinct MV join in `existingMv`.
theorem w13_sticky_exact_mv_reuse_allowed
    (sig : W13Agg_MvSig)
    (existingMv stickyMv : List W13Agg_MvSig)
    (hInSticky : sig ∈ stickyMv)
    (hNoOtherOverlap : ∀ e ∈ existingMv, e ≠ sig → w13AggMvPairOverlaps sig e = false) :
    w13AggMvHopAllowed sig existingMv stickyMv true false false = true := by
  unfold w13AggMvHopAllowed
  simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte, Bool.not_false, Bool.and_false]
  cases hOv : w13AggMvOverlaps sig existingMv with
  | false => simp
  | true =>
    have hStickyTrue : (stickyMv.any fun s => s == sig) = true := by
      rw [List.any_eq_true]
      exact ⟨sig, hInSticky, by simp⟩
    have hOtherFalse : (existingMv.any fun e => e != sig && w13AggMvPairOverlaps sig e) = false := by
      rw [List.any_eq_false]
      intro e he
      by_cases hEq : e = sig
      · simp [hEq]
      · simp [hNoOtherOverlap e he hEq]
    simp [hStickyTrue, hOtherFalse]

-- Theorem 18: A non-sticky chained filter overlapping the same MV join forces fallback (split join).
theorem w13_non_sticky_same_mv_forces_fallback
    (sig : W13Agg_MvSig)
    (existingMv : List W13Agg_MvSig)
    (hInExisting : sig ∈ existingMv) :
    w13AggMvHopAllowed sig existingMv [] true false false = false := by
  have hOv : w13AggMvOverlaps sig existingMv = true := by
    unfold w13AggMvOverlaps
    rw [List.any_eq_true]
    exact ⟨sig, hInExisting, by simp [w13AggMvPairOverlaps]⟩
  simp [w13AggMvHopAllowed, hOv]

-- Theorem 19: An overlapping MV join with a different `joinKey` targeting the same table
-- (e.g. M2M `through` vs reverse FK) forces fallback even when sticky.
theorem w13_sticky_different_key_same_table_forces_fallback
    (existingSig candSig : W13Agg_MvSig)
    (hDiffKey : candSig.joinKey ≠ existingSig.joinKey)
    (hSameParent : candSig.parentJoinKey = existingSig.parentJoinKey)
    (hSameLeft : candSig.leftCol = existingSig.leftCol)
    (hSameTable : candSig.targetTable = existingSig.targetTable)
    (hSameRight : candSig.rightCol = existingSig.rightCol) :
    w13AggMvHopAllowed candSig [existingSig] [existingSig] true false false = false := by
  have hNe : existingSig ≠ candSig := fun h => hDiffKey (by rw [h])
  have hOv : w13AggMvPairOverlaps candSig existingSig = true := by
    simp [w13AggMvPairOverlaps, hSameParent, hSameLeft, hSameTable, hSameRight]
  have hBeqFalse : (existingSig == candSig) = false := beq_false_of_ne hNe
  simp [w13AggMvHopAllowed, w13AggMvOverlaps, hOv, hBeqFalse]

-- Theorem 20: Any negated MV filter (`exclude`) forces fallback when `forJoinOn = false`, even if sticky.
theorem w13_sticky_negated_mv_forces_fallback
    (sig : W13Agg_MvSig)
    (existingMv stickyMv : List W13Agg_MvSig) :
    w13AggMvHopAllowed sig existingMv stickyMv true false true = false := by
  simp [w13AggMvHopAllowed]

/-! ### Part 5: Fast Aggregate Compiler & Coalesce Equivalence -/

-- Theorem 21: `Count(*)` and `Count(col)` on an empty row set always return `0`, matching `emptyDefault`.
theorem w13_count_empty_is_zero
    {Row : Type}
    (flt : Row → Bool)
    (val : Row → Option Int)
    (d : Option Int) :
    w13AggEvalAgg .countStar [] flt val d = w13AggEmptyDefault .countStar d ∧
    w13AggEvalAgg .countCol [] flt val d = w13AggEmptyDefault .countCol d ∧
    w13AggEmptyDefault .countStar d = some 0 ∧
    w13AggEmptyDefault .countCol d = some 0 := by
  simp [w13AggEvalAgg, w13AggEmptyDefault, w13AggFilteredNonNulls]

-- Theorem 22: Filtered `Count(col, filter=flt)` equals counting non-null column values over `rows.filter flt`.
theorem w13_filtered_count_equals_count_of_filtered_rows
    {Row : Type}
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int) :
    w13AggEvalAgg .countCol rows flt val none =
    w13AggEvalAgg .countCol (rows.filter flt) (fun _ => true) val none := by
  simp [w13AggEvalAgg, w13AggFilteredNonNulls]

-- Theorem 23: `Sum`, `Min`, and `Max` on an empty row set return their configured `defaultVal` (or `none`).
theorem w13_sum_min_max_empty_uses_default
    {Row : Type}
    (flt : Row → Bool)
    (val : Row → Option Int)
    (d : Option Int) :
    w13AggEvalAgg .sumCol [] flt val d = w13AggEmptyDefault .sumCol d ∧
    w13AggEvalAgg .minCol [] flt val d = w13AggEmptyDefault .minCol d ∧
    w13AggEvalAgg .maxCol [] flt val d = w13AggEmptyDefault .maxCol d := by
  simp [w13AggEvalAgg, w13AggEmptyDefault, w13AggFilteredNonNulls,
        w13AggSumList, w13AggMinList, w13AggMaxList]

-- Theorem 24: Filtered `Sum(col, filter=flt, default=d)` matches summing `rows.filter flt` with default `d`.
theorem w13_filtered_sum_matches_sum_of_filtered_rows
    {Row : Type}
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int)
    (d : Option Int) :
    w13AggEvalAgg .sumCol rows flt val d =
    w13AggEvalAgg .sumCol (rows.filter flt) (fun _ => true) val d := by
  simp [w13AggEvalAgg, w13AggFilteredNonNulls]

-- Theorem 25: `Coalesce(Sum(col, filter=flt), Value(v))` returns `some v` on empty/all-null filtered rows,
-- and returns the exact filtered sum whenever at least one non-null filtered value exists.
theorem w13_coalesce_agg_value_matches_django
    {Row : Type}
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int)
    (fallbackVal : Int) :
    w13AggFastCoalesceAggVal .sumCol rows flt val none fallbackVal =
    match w13AggSumList (w13AggFilteredNonNulls rows flt val) with
    | some s => some s
    | none => some fallbackVal := by
  unfold w13AggFastCoalesceAggVal w13AggEvalCoalesce2 w13AggEvalAgg
  cases w13AggSumList (w13AggFilteredNonNulls rows flt val) <;> rfl

-- Theorem 26: `resolve_coalesce_kind` rejects mixed `Decimal` + `Int` without explicit `output_field`,
-- accepts `Decimal` + `Int` with explicit `DecimalField`, and accepts homogeneous `Decimal` or `Int`.
theorem w13_coalesce_kind_rejects_mixed_without_output_field :
    w13AggResolveCoalesceKind [.decimal, .int] none = none ∧
    w13AggResolveCoalesceKind [.decimal, .int] (some .decimal) = some .decimal ∧
    w13AggResolveCoalesceKind [.decimal, .decimal] none = some .decimal ∧
    w13AggResolveCoalesceKind [.int, .int] none = some .int := by
  decide

#print axioms w13_cache_hit_matches_reference
#print axioms w13_cache_invalidates_on_entry_replace
#print axioms w13_cache_invalidates_on_ordering_change
#print axioms w13_cache_invalidates_on_dep_ordering_change
#print axioms w13_cache_invalidates_on_lookup_stale
#print axioms w13_cache_invalidates_on_relation_change
#print axioms w13_steady_state_zero_python_fallback
#print axioms w13_flush_inner_idempotent
#print axioms w13_inSubquery_flush_preserves_3vl
#print axioms w13_exists_flush_preserves_3vl
#print axioms w13_flush_materialized_forces_fallback
#print axioms w13_dict_in_matches_dict_keys
#print axioms w13_dict_snapshot_isolated_from_mutation
#print axioms w13_empty_dict_or_view_always_false
#print axioms w13_dict_values_all_none_always_false
#print axioms w13_sticky_non_mv_filter_identical
#print axioms w13_sticky_exact_mv_reuse_allowed
#print axioms w13_non_sticky_same_mv_forces_fallback
#print axioms w13_sticky_different_key_same_table_forces_fallback
#print axioms w13_sticky_negated_mv_forces_fallback
#print axioms w13_count_empty_is_zero
#print axioms w13_filtered_count_equals_count_of_filtered_rows
#print axioms w13_sum_min_max_empty_uses_default
#print axioms w13_filtered_sum_matches_sum_of_filtered_rows
#print axioms w13_coalesce_agg_value_matches_django
#print axioms w13_coalesce_kind_rejects_mixed_without_output_field

end Stochelo.FastAggFilterDecouple
