import Stochelo.RelFiltersDelete

namespace Stochelo

/-!
# PR #2 Formal Proofs: Sticky/Deferred Filters, Joined Delete, and Signal Cascade Delete

Machine-checked Lean 4 proofs establishing:
1. Sticky-filter no-op equivalence when existing multi-valued joins are empty.
2. Sticky-filter invariance for single-valued subsequent filters.
3. Deferred-filter flush equivalence (preserving `filterIsSticky`).
4. Soundness of Stochelo's native sticky eligibility guard.
5. Joined `DELETE` via PK-selection subquery equivalence and row-count invariance under duplicates.
6. Signal-bearing cascade fast-leaf exclusion and `pre_delete` / SQL `DELETE` / `post_delete`
   ordering invariants (including child `post_delete` before parent `sqlDelete` and reversed PK order).
-/

/-! ### Part 1: Sticky and Deferred Filter Proofs -/

/-- Theorem 1: When no prior multi-valued joins exist (`usedMvAliases = []`), `filterIsSticky`
is a strict no-op on `chainStickyState`. -/
theorem sticky_noop_when_existing_mv_empty (stickyNext : Bool) (defOpt : Option FilterStep) :
    chainStickyState { usedMvAliases := [], filterIsSticky := true, stickyNext := stickyNext, deferred := defOpt } =
    chainStickyState { usedMvAliases := [], filterIsSticky := false, stickyNext := stickyNext, deferred := defOpt } := by
  simp [chainStickyState]

/-- Theorem 2: Any single-valued join (`isMultiValued = false`) is always reused identically
regardless of `reusableMv`. -/
theorem single_valued_join_ignores_sticky (mv1 mv2 : List String) (req : FilterJoinReq)
    (hSingle : req.isMultiValued = false) :
    djangoReusesJoin mv1 req = djangoReusesJoin mv2 req := by
  simp [djangoReusesJoin, hSingle]

/-- Theorem 3: When a filter step touches no multi-valued joins (`stepHasMvJoin step = false`),
every join in `step` gets identical reuse decisions regardless of `reusableMv`. -/
theorem non_mv_step_ignores_sticky (mv1 mv2 : List String) (step : FilterStep)
    (hNoMv : stepHasMvJoin step = false) :
    step.joins.map (djangoReusesJoin mv1) = step.joins.map (djangoReusesJoin mv2) := by
  unfold stepHasMvJoin at hNoMv
  rcases step with ⟨neg, joins⟩
  dsimp at hNoMv ⊢
  induction joins with
  | nil => rfl
  | cons r rs ih =>
    simp only [List.any_cons, Bool.or_eq_false_iff] at hNoMv
    simp only [List.map_cons]
    rw [single_valued_join_ignores_sticky mv1 mv2 r hNoMv.1, ih hNoMv.2]

/-- Theorem 4: Deferring a filter via `_defer_next_filter = true` and subsequently flushing it
produces the exact same `StickyJoinState` as applying it eagerly without deferral, preserving
`filterIsSticky` across the flush. -/
theorem deferred_filter_flush_equiv (st : StickyJoinState) (step : FilterStep) :
    flushDeferred (filterOrExcludeState st true step) =
    filterOrExcludeState st false step := by
  simp [filterOrExcludeState, flushDeferred, chainStickyState]

/-- Theorem 5: Whenever Stochelo's native sticky guard `canApplyStickyNative st step` holds,
every join in `step` receives the exact same join-reuse decision under `st.usedMvAliases`
as under empty `[]` (so Stochelo's non-reusing native plan is exact). -/
theorem native_sticky_guard_sound (st : StickyJoinState) (step : FilterStep)
    (hGuard : canApplyStickyNative st step = true) :
    step.joins.map (djangoReusesJoin st.usedMvAliases) =
    step.joins.map (djangoReusesJoin []) := by
  unfold canApplyStickyNative at hGuard
  simp only [Bool.or_eq_true, List.isEmpty_iff, Bool.not_eq_true'] at hGuard
  rcases hGuard with hEmpty | hNoMv
  · rw [hEmpty]
  · exact non_mv_step_ignores_sticky st.usedMvAliases [] step hNoMv

/-- Theorem 6: If prior multi-valued joins exist (`usedMvAliases ≠ []`) and `step` touches a
multi-valued join, `canApplyStickyNative` returns `false` (forcing sound fallback). -/
theorem sticky_mv_overlap_forces_fallback (st : StickyJoinState) (step : FilterStep)
    (hNonEmpty : st.usedMvAliases ≠ [])
    (hMv : stepHasMvJoin step = true) :
    canApplyStickyNative st step = false := by
  unfold canApplyStickyNative
  have hNotEmpty : st.usedMvAliases.isEmpty = false := by
    cases hU : st.usedMvAliases with
    | nil => exact absurd hU hNonEmpty
    | cons _ _ => rfl
  simp [hNotEmpty, hMv]

/-! ### Part 2: Joined DELETE via PK-Selection Proofs -/

/-- Theorem 7: Joined `DELETE` via `WHERE pk IN (SELECT pk FROM ...)` produces the exact same
surviving table as direct relational joined `DELETE`, even when `selectedPks` contains duplicates
from multi-valued joins. -/
theorem joined_delete_pk_subquery_equiv {α : Type}
    (rows : List (RowId × α))
    (matchesJoin : RowId → Bool)
    (selectedPks : List RowId)
    (hEquiv : ∀ pk, selectedPks.contains pk = matchesJoin pk) :
    evalSubqueryPkDelete rows selectedPks = evalDirectJoinedDelete rows matchesJoin := by
  unfold evalSubqueryPkDelete evalDirectJoinedDelete
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    simp only [List.filter_cons, hEquiv r.1, ih]

/-- Theorem 8: The deleted row count of PK-subquery delete equals the direct joined delete count
(unaffected by duplicate PKs in `selectedPks`). -/
theorem joined_delete_count_equiv {α : Type}
    (rows : List (RowId × α))
    (matchesJoin : RowId → Bool)
    (selectedPks : List RowId)
    (hEquiv : ∀ pk, selectedPks.contains pk = matchesJoin pk) :
    countSubqueryDeleted rows selectedPks = countDirectDeleted rows matchesJoin := by
  unfold countSubqueryDeleted countDirectDeleted
  rw [joined_delete_pk_subquery_equiv rows matchesJoin selectedPks hEquiv]

/-- Theorem 9: Empty PK selection leaves every row intact and deletes 0 rows. -/
theorem joined_delete_empty_short_circuit {α : Type} (rows : List (RowId × α)) :
    evalSubqueryPkDelete rows [] = rows ∧ countSubqueryDeleted rows [] = 0 := by
  have hId : evalSubqueryPkDelete rows [] = rows := by
    unfold evalSubqueryPkDelete
    induction rows with
    | nil => rfl
    | cons _ _ _ => simp
  refine ⟨hId, ?_⟩
  unfold countSubqueryDeleted
  rw [hId]
  omega

/-! ### Part 3: Signal-Bearing Cascade Delete Ordering Proofs -/

/-- Theorem 10: No model with active `pre_delete` or `post_delete` signal listeners (on a
non-auto-created model) can ever be fast-deleted. -/
theorem no_fast_delete_when_signal_listeners_exist (cfg : CascadeModelCfg)
    (hSig : modelEmitsSignals cfg = true) :
    isEffectiveFastLeaf cfg = false := by
  simp [isEffectiveFastLeaf, hSig]

/-- Theorem 11: Auto-created models (such as M2M through tables) never emit `pre_delete` or
`post_delete` signals. -/
theorem auto_created_never_emits_signals (cfg : CascadeModelCfg)
    (hAuto : cfg.autoCreated = true) :
    modelEmitsSignals cfg = false := by
  simp [modelEmitsSignals, hAuto]

private theorem mem_append_split {α : Type} {x : α} {xs : List α} (h : x ∈ xs) :
    ∃ pfx sfx, xs = pfx ++ [x] ++ sfx := by
  induction xs with
  | nil => cases h
  | cons y ys ih =>
    simp only [List.mem_cons] at h
    rcases h with rfl | hTail
    · exact ⟨[], ys, by simp⟩
    · rcases ih hTail with ⟨p, s, hp⟩
      exact ⟨y :: p, s, by simp [hp]⟩

private theorem event_precedes_of_split {a b : DeleteEvent} {l1 l2 : List DeleteEvent}
    (ha : a ∈ l1) (hb : b ∈ l2) :
    EventPrecedes a b (l1 ++ l2) := by
  rcases mem_append_split ha with ⟨p1, s1, h1⟩
  rcases mem_append_split hb with ⟨p2, s2, h2⟩
  refine ⟨p1, s1 ++ p2, s2, ?_⟩
  rw [h1, h2]
  simp [List.append_assoc]

/-- Theorem 12: Every `pre_delete` event in `buildCascadeTrace` precedes every `sqlFastDelete`,
`sqlFieldUpdate`, `sqlDelete`, and `postDelete` event. -/
theorem pre_delete_precedes_all_sql_and_post
    (batches : List CollectedModelBatch)
    (fastLeaves updates : List ModelId)
    (evPre evLater : DeleteEvent)
    (hPre : evPre ∈ emitPreDeletePhase batches)
    (hLater : evLater ∈ emitFastDeletePhase fastLeaves ++
                        emitFieldUpdatePhase updates ++
                        emitDeleteAndPostPhase batches) :
    EventPrecedes evPre evLater (buildCascadeTrace batches fastLeaves updates) := by
  unfold buildCascadeTrace
  have hAssoc :
      emitPreDeletePhase batches ++ emitFastDeletePhase fastLeaves ++
        emitFieldUpdatePhase updates ++ emitDeleteAndPostPhase batches =
      emitPreDeletePhase batches ++
        (emitFastDeletePhase fastLeaves ++ emitFieldUpdatePhase updates ++
          emitDeleteAndPostPhase batches) := by
    simp [List.append_assoc]
  rw [hAssoc]
  exact event_precedes_of_split hPre hLater

/-- Theorem 13: For every batch `b ∈ batches` with `b.emitsPost = true` and every `pk ∈ b.ascPks`,
the model's `sqlDelete b.modelId` strictly precedes `postDelete b.modelId pk` in `buildCascadeTrace`. -/
theorem sql_delete_precedes_post_delete
    (batches : List CollectedModelBatch)
    (fastLeaves updates : List ModelId)
    (b : CollectedModelBatch)
    (pk : RowId)
    (hb : b ∈ batches)
    (hPost : b.emitsPost = true)
    (hPk : pk ∈ b.ascPks) :
    EventPrecedes (DeleteEvent.sqlDelete b.modelId) (DeleteEvent.postDelete b.modelId pk)
      (buildCascadeTrace batches fastLeaves updates) := by
  rcases mem_append_split hb with ⟨bPfx, bSfx, hBatches⟩
  have hPkRev : pk ∈ b.ascPks.reverse := List.mem_reverse.mpr hPk
  have hEvPost :
      DeleteEvent.postDelete b.modelId pk ∈ b.ascPks.reverse.map (DeleteEvent.postDelete b.modelId) :=
    List.mem_map.mpr ⟨pk, hPkRev, rfl⟩
  rcases mem_append_split hEvPost with ⟨ePfx, eSfx, hPostMap⟩
  unfold buildCascadeTrace emitDeleteAndPostPhase
  rw [hBatches]
  simp only [List.flatMap_append, List.flatMap_cons, List.flatMap_nil, List.append_nil, hPost,
    ↓reduceIte, hPostMap]
  refine ⟨
    emitPreDeletePhase (bPfx ++ [b] ++ bSfx) ++
      emitFastDeletePhase fastLeaves ++
      emitFieldUpdatePhase updates ++
      bPfx.flatMap (fun x => [DeleteEvent.sqlDelete x.modelId] ++
        if x.emitsPost then x.ascPks.reverse.map (DeleteEvent.postDelete x.modelId) else []),
    ePfx,
    eSfx ++ bSfx.flatMap (fun x => [DeleteEvent.sqlDelete x.modelId] ++
      if x.emitsPost then x.ascPks.reverse.map (DeleteEvent.postDelete x.modelId) else []),
    ?_
  ⟩
  simp [List.append_assoc]

/-- Theorem 14: If child batch `bChild` precedes parent batch `bParent` in `batches` and
`bChild.emitsPost = true`, then for every `pk ∈ bChild.ascPks`, `postDelete bChild.modelId pk`
fires strictly before `sqlDelete bParent.modelId` (parent row still exists during child `post_delete`). -/
theorem child_post_delete_precedes_parent_sql_delete
    (bPfx bMid bSfx : List CollectedModelBatch)
    (bChild bParent : CollectedModelBatch)
    (fastLeaves updates : List ModelId)
    (pk : RowId)
    (hPost : bChild.emitsPost = true)
    (hPk : pk ∈ bChild.ascPks) :
    EventPrecedes (DeleteEvent.postDelete bChild.modelId pk) (DeleteEvent.sqlDelete bParent.modelId)
      (buildCascadeTrace (bPfx ++ [bChild] ++ bMid ++ [bParent] ++ bSfx) fastLeaves updates) := by
  have hPkRev : pk ∈ bChild.ascPks.reverse := List.mem_reverse.mpr hPk
  have hEvPost :
      DeleteEvent.postDelete bChild.modelId pk ∈
        bChild.ascPks.reverse.map (DeleteEvent.postDelete bChild.modelId) :=
    List.mem_map.mpr ⟨pk, hPkRev, rfl⟩
  rcases mem_append_split hEvPost with ⟨ePfx, eSfx, hPostMap⟩
  unfold buildCascadeTrace emitDeleteAndPostPhase
  simp only [List.flatMap_append, List.flatMap_cons, List.flatMap_nil, List.append_nil, hPost,
    ↓reduceIte, hPostMap]
  refine ⟨
    emitPreDeletePhase (bPfx ++ [bChild] ++ bMid ++ [bParent] ++ bSfx) ++
      emitFastDeletePhase fastLeaves ++
      emitFieldUpdatePhase updates ++
      bPfx.flatMap (fun x => [DeleteEvent.sqlDelete x.modelId] ++
        if x.emitsPost then x.ascPks.reverse.map (DeleteEvent.postDelete x.modelId) else []) ++
      [DeleteEvent.sqlDelete bChild.modelId] ++ ePfx,
    eSfx ++ bMid.flatMap (fun x => [DeleteEvent.sqlDelete x.modelId] ++
      if x.emitsPost then x.ascPks.reverse.map (DeleteEvent.postDelete x.modelId) else []),
    (if bParent.emitsPost then bParent.ascPks.reverse.map (DeleteEvent.postDelete bParent.modelId)
      else []) ++
      bSfx.flatMap (fun x => [DeleteEvent.sqlDelete x.modelId] ++
        if x.emitsPost then x.ascPks.reverse.map (DeleteEvent.postDelete x.modelId) else []),
    ?_
  ⟩
  simp [List.append_assoc]

private theorem filterMap_map_pre_eq (m : ModelId) (pks : List RowId) :
    extractPrePks m (pks.map (DeleteEvent.preDelete m)) = pks := by
  unfold extractPrePks
  induction pks with
  | nil => rfl
  | cons pk rest ih =>
    simp only [List.map_cons, List.filterMap_cons, beq_self_eq_true, ↓reduceIte, ih]

private theorem filterMap_map_post_eq (m : ModelId) (pks : List RowId) :
    extractPostPks m (pks.map (DeleteEvent.postDelete m)) = pks := by
  unfold extractPostPks
  induction pks with
  | nil => rfl
  | cons pk rest ih =>
    simp only [List.map_cons, List.filterMap_cons, beq_self_eq_true, ↓reduceIte, ih]

/-- Theorem 15: For a single model batch with both `pre_delete` and `post_delete` enabled,
the PK sequence dispatched to `post_delete` is the exact reverse of the PK sequence
dispatched to `pre_delete`. -/
theorem single_model_post_delete_reverses_pre_delete
    (b : CollectedModelBatch)
    (fastLeaves updates : List ModelId)
    (hPre : b.emitsPre = true)
    (hPost : b.emitsPost = true) :
    extractPostPks b.modelId (buildCascadeTrace [b] fastLeaves updates) =
      (extractPrePks b.modelId (buildCascadeTrace [b] fastLeaves updates)).reverse := by
  have hPreFast : extractPrePks b.modelId (emitFastDeletePhase fastLeaves) = [] := by
    unfold extractPrePks emitFastDeletePhase
    induction fastLeaves with
    | nil => rfl
    | cons _ _ _ => simp
  have hPreUpd : extractPrePks b.modelId (emitFieldUpdatePhase updates) = [] := by
    unfold extractPrePks emitFieldUpdatePhase
    induction updates with
    | nil => rfl
    | cons _ _ _ => simp
  have hPrePost : extractPrePks b.modelId (b.ascPks.reverse.map (DeleteEvent.postDelete b.modelId)) = [] := by
    unfold extractPrePks
    induction b.ascPks.reverse with
    | nil => rfl
    | cons _ _ _ => simp
  have hPostPre : extractPostPks b.modelId (b.ascPks.map (DeleteEvent.preDelete b.modelId)) = [] := by
    unfold extractPostPks
    induction b.ascPks with
    | nil => rfl
    | cons _ _ _ => simp
  have hPostFast : extractPostPks b.modelId (emitFastDeletePhase fastLeaves) = [] := by
    unfold extractPostPks emitFastDeletePhase
    induction fastLeaves with
    | nil => rfl
    | cons _ _ _ => simp
  have hPostUpd : extractPostPks b.modelId (emitFieldUpdatePhase updates) = [] := by
    unfold extractPostPks emitFieldUpdatePhase
    induction updates with
    | nil => rfl
    | cons _ _ _ => simp
  have hExtractPre :
      extractPrePks b.modelId (buildCascadeTrace [b] fastLeaves updates) = b.ascPks := by
    unfold buildCascadeTrace emitPreDeletePhase emitDeleteAndPostPhase
    simp only [List.flatMap_cons, List.flatMap_nil, List.append_nil, hPre, hPost, ↓reduceIte]
    unfold extractPrePks
    simp only [List.filterMap_append, List.filterMap_cons, List.filterMap_nil]
    change extractPrePks b.modelId (b.ascPks.map (DeleteEvent.preDelete b.modelId)) ++
      extractPrePks b.modelId (emitFastDeletePhase fastLeaves) ++
      extractPrePks b.modelId (emitFieldUpdatePhase updates) ++
      extractPrePks b.modelId (b.ascPks.reverse.map (DeleteEvent.postDelete b.modelId)) = b.ascPks
    rw [filterMap_map_pre_eq, hPreFast, hPreUpd, hPrePost]
    simp
  have hExtractPost :
      extractPostPks b.modelId (buildCascadeTrace [b] fastLeaves updates) = b.ascPks.reverse := by
    unfold buildCascadeTrace emitPreDeletePhase emitDeleteAndPostPhase
    simp only [List.flatMap_cons, List.flatMap_nil, List.append_nil, hPre, hPost, ↓reduceIte]
    unfold extractPostPks
    simp only [List.filterMap_append, List.filterMap_cons, List.filterMap_nil]
    change extractPostPks b.modelId (b.ascPks.map (DeleteEvent.preDelete b.modelId)) ++
      extractPostPks b.modelId (emitFastDeletePhase fastLeaves) ++
      extractPostPks b.modelId (emitFieldUpdatePhase updates) ++
      extractPostPks b.modelId (b.ascPks.reverse.map (DeleteEvent.postDelete b.modelId)) =
      b.ascPks.reverse
    rw [hPostPre, hPostFast, hPostUpd, filterMap_map_post_eq]
    simp
  rw [hExtractPre, hExtractPost]

end Stochelo
