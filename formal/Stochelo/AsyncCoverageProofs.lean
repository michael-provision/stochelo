import Stochelo.AsyncCoverage

namespace Stochelo.AsyncCoverage

/-!
# Async ORM Coverage Machine-Checked Proofs (`AsyncCoverageProofs.lean`)

27 complete machine-checked theorems covering async projection, combinators, MTI, and concurrent prefetch invariants
(standard axioms only):
1.  `project_always_retains_pk`
2.  `project_subset_concrete`
3.  `pk_never_in_deferred`
4.  `deferred_exact_complement`
5.  `only_exact_deferred_characterization`
6.  `defer_exact_deferred_characterization`
7.  `select_related_deferred_retains_all_pks`
8.  `dedup_mem_iff`
9.  `dedup_nodup`
10. `combinator_union_all_membership`
11. `combinator_union_membership`
12. `combinator_intersection_membership`
13. `combinator_difference_membership`
14. `combinator_union_all_count`
15. `combinator_exists_iff_count_pos`
16. `combinator_union_exists_iff_branch_exists`
17. `combinator_distinct_nodup`
18. `mti_projection_includes_all_child_cols`
19. `mti_projection_includes_all_parent_cols`
20. `mti_projection_all_join_keys_valid`
21. `mti_projection_column_count`
22. `proxy_over_mti_preserves_projection`
23. `attach_sets_own_slot`
24. `attach_preserves_other_slots`
25. `attach_disjoint_commute`
26. `wave_attach_order_independent`
27. `async_prefetch_fallback_never_leaks_partial_cache`
-/

/-! ### Part 1: Async only() / defer() Column Projection Proofs -/

theorem project_always_retains_pk
    (schema : ModelSchema)
    (spec : DeferredSpec)
    (hPk : schema.pk ∈ schema.concreteFields) :
    schema.pk ∈ projectFields schema spec := by
  cases spec with
  | only wanted =>
    simp [projectFields, List.mem_filter, hPk]
  | defer omitted =>
    simp [projectFields, List.mem_filter, hPk]

theorem project_subset_concrete
    (schema : ModelSchema)
    (spec : DeferredSpec)
    (f : FieldName)
    (hMem : f ∈ projectFields schema spec) :
    f ∈ schema.concreteFields := by
  cases spec with
  | only wanted =>
    simp only [projectFields, List.mem_filter] at hMem
    exact hMem.1
  | defer omitted =>
    simp only [projectFields, List.mem_filter] at hMem
    exact hMem.1

theorem pk_never_in_deferred
    (schema : ModelSchema)
    (spec : DeferredSpec)
    (hPk : schema.pk ∈ schema.concreteFields) :
    schema.pk ∉ deferredFields schema (projectFields schema spec) := by
  have hProj : schema.pk ∈ projectFields schema spec :=
    project_always_retains_pk schema spec hPk
  simp [deferredFields, List.mem_filter, hProj]

theorem deferred_exact_complement
    (schema : ModelSchema)
    (spec : DeferredSpec)
    (f : FieldName)
    (hConcrete : f ∈ schema.concreteFields) :
    f ∈ deferredFields schema (projectFields schema spec) ↔
      f ∉ projectFields schema spec := by
  simp [deferredFields, List.mem_filter, hConcrete]

theorem only_exact_deferred_characterization
    (schema : ModelSchema)
    (wanted : List FieldName)
    (f : FieldName)
    (hConcrete : f ∈ schema.concreteFields) :
    f ∈ deferredFields schema (projectFields schema (.only wanted)) ↔
      (f ≠ schema.pk ∧ f ∉ wanted) := by
  rw [deferred_exact_complement schema (.only wanted) f hConcrete]
  simp [projectFields, List.mem_filter, hConcrete]

theorem defer_exact_deferred_characterization
    (schema : ModelSchema)
    (omitted : List FieldName)
    (f : FieldName)
    (hConcrete : f ∈ schema.concreteFields) :
    f ∈ deferredFields schema (projectFields schema (.defer omitted)) ↔
      (f ≠ schema.pk ∧ f ∈ omitted) := by
  rw [deferred_exact_complement schema (.defer omitted) f hConcrete]
  simp [projectFields, List.mem_filter, hConcrete]

theorem select_related_deferred_retains_all_pks
    (targets : List SelectRelatedTarget)
    (hValid : ∀ t ∈ targets, t.schema.pk ∈ t.schema.concreteFields) :
    allTargetsRetainPk targets := by
  intro t ht
  exact project_always_retains_pk t.schema t.spec (hValid t ht)

/-! ### Part 2: Async Combinator Equivalence Proofs -/

theorem dedup_mem_iff
    {Row : Type} [DecidableEq Row]
    (xs : List Row) (r : Row) :
    r ∈ dedupRows xs ↔ r ∈ xs := by
  induction xs with
  | nil =>
    simp [dedupRows]
  | cons hd tl ih =>
    unfold dedupRows
    by_cases hIn : hd ∈ dedupRows tl
    · simp only [hIn, ↓reduceIte]
      constructor
      · intro hr
        exact List.mem_cons_of_mem hd (ih.mp hr)
      · intro hr
        cases List.mem_cons.mp hr with
        | inl hEq =>
          subst hEq
          exact hIn
        | inr hTl =>
          exact ih.mpr hTl
    · simp only [hIn, ↓reduceIte, List.mem_cons]
      constructor
      · rintro (rfl | hr)
        · exact Or.inl rfl
        · exact Or.inr (ih.mp hr)
      · rintro (rfl | hr)
        · exact Or.inl rfl
        · exact Or.inr (ih.mpr hr)

theorem dedup_nodup
    {Row : Type} [DecidableEq Row]
    (xs : List Row) :
    (dedupRows xs).Nodup := by
  induction xs with
  | nil =>
    simp [dedupRows]
  | cons hd tl ih =>
    unfold dedupRows
    by_cases hIn : hd ∈ dedupRows tl
    · simp only [hIn, ↓reduceIte]
      exact ih
    · simp only [hIn, ↓reduceIte]
      exact List.nodup_cons.mpr ⟨hIn, ih⟩

theorem combinator_union_all_membership
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) (r : Row) :
    r ∈ evalCombinator .unionAll lhs rhs ↔ (r ∈ lhs ∨ r ∈ rhs) := by
  simp [evalCombinator, List.mem_append]

theorem combinator_union_membership
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) (r : Row) :
    r ∈ evalCombinator .union lhs rhs ↔ (r ∈ lhs ∨ r ∈ rhs) := by
  simp [evalCombinator, dedup_mem_iff, List.mem_append]

theorem combinator_intersection_membership
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) (r : Row) :
    r ∈ evalCombinator .intersection lhs rhs ↔ (r ∈ lhs ∧ r ∈ rhs) := by
  simp [evalCombinator, dedup_mem_iff, List.mem_filter]

theorem combinator_difference_membership
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) (r : Row) :
    r ∈ evalCombinator .difference lhs rhs ↔ (r ∈ lhs ∧ r ∉ rhs) := by
  simp [evalCombinator, dedup_mem_iff, List.mem_filter]

theorem combinator_union_all_count
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) :
    asyncCombinatorCount .unionAll lhs rhs = lhs.length + rhs.length := by
  simp [asyncCombinatorCount, evalCombinator, List.length_append]

theorem combinator_exists_iff_count_pos
    {Row : Type} [DecidableEq Row]
    (op : CombinatorOp) (lhs rhs : List Row) :
    asyncCombinatorExists op lhs rhs = true ↔ asyncCombinatorCount op lhs rhs > 0 := by
  unfold asyncCombinatorExists asyncCombinatorCount
  cases hRes : evalCombinator op lhs rhs with
  | nil =>
    simp
  | cons hd tl =>
    simp

private theorem dedup_isEmpty_iff
    {Row : Type} [DecidableEq Row]
    (xs : List Row) :
    (dedupRows xs).isEmpty = xs.isEmpty := by
  cases xs with
  | nil =>
    simp [dedupRows]
  | cons hd tl =>
    have hNonEmpty : (dedupRows (hd :: tl)) ≠ [] := by
      intro hNil
      have hMem : hd ∈ dedupRows (hd :: tl) :=
        (dedup_mem_iff (hd :: tl) hd).mpr (List.mem_cons_self)
      rw [hNil] at hMem
      exact List.not_mem_nil hMem
    cases hEq : dedupRows (hd :: tl) with
    | nil =>
      exact False.elim (hNonEmpty hEq)
    | cons _ _ =>
      rfl

theorem combinator_union_exists_iff_branch_exists
    {Row : Type} [DecidableEq Row]
    (lhs rhs : List Row) :
    asyncCombinatorExists .union lhs rhs = (!lhs.isEmpty || !rhs.isEmpty) := by
  unfold asyncCombinatorExists evalCombinator
  rw [dedup_isEmpty_iff]
  cases lhs <;> cases rhs <;> rfl

theorem combinator_distinct_nodup
    {Row : Type} [DecidableEq Row]
    (op : CombinatorOp) (lhs rhs : List Row)
    (hDistinct : op ≠ .unionAll) :
    (evalCombinator op lhs rhs).Nodup := by
  cases op with
  | unionAll => exact False.elim (hDistinct rfl)
  | union => exact dedup_nodup _
  | intersection => exact dedup_nodup _
  | difference => exact dedup_nodup _

/-! ### Part 3: Concrete Linear MTI and Proxy-over-MTI Column Completeness Proofs -/

theorem mti_projection_includes_all_child_cols
    (chain : MtiChain)
    (c : String)
    (hCol : c ∈ chain.child.localCols) :
    ⟨none, c⟩ ∈ mtiProjectedCols chain := by
  unfold mtiProjectedCols
  exact List.mem_append_left _ (List.mem_map.mpr ⟨c, hCol, rfl⟩)

private theorem parentColRefsAux_mem
    (parents : List MtiTable)
    (depth : Nat)
    (idx : Nat)
    (hIdx : idx < parents.length)
    (c : String)
    (hCol : c ∈ (parents[idx]'hIdx).localCols) :
    ⟨some (depth + idx), c⟩ ∈ parentColRefsAux depth parents := by
  induction parents generalizing depth idx with
  | nil =>
    cases hIdx
  | cons p ps ih =>
    cases idx with
    | zero =>
      simp only [Nat.add_zero, parentColRefsAux]
      exact List.mem_append_left _ (List.mem_map.mpr ⟨c, hCol, rfl⟩)
    | succ k =>
      have hK : k < ps.length := Nat.lt_of_succ_lt_succ hIdx
      have hRec := ih (depth + 1) k hK hCol
      have hArith : depth + 1 + k = depth + (k + 1) := by omega
      rw [hArith] at hRec
      simp only [parentColRefsAux]
      exact List.mem_append_right _ hRec

theorem mti_projection_includes_all_parent_cols
    (chain : MtiChain)
    (d : Nat)
    (hD : d < chain.parents.length)
    (c : String)
    (hCol : c ∈ (chain.parents[d]'hD).localCols) :
    ⟨some d, c⟩ ∈ mtiProjectedCols chain := by
  unfold mtiProjectedCols
  have hParent := parentColRefsAux_mem chain.parents 0 d hD c hCol
  simp only [Nat.zero_add] at hParent
  exact List.mem_append_right _ hParent

private theorem parentColRefsAux_join_key_bounds
    (parents : List MtiTable)
    (depth : Nat)
    (ref : MtiColRef)
    (hMem : ref ∈ parentColRefsAux depth parents) :
    ∃ k, ref.joinKey = some k ∧ depth ≤ k ∧ k < depth + parents.length := by
  induction parents generalizing depth with
  | nil =>
    simp [parentColRefsAux] at hMem
  | cons p ps ih =>
    simp only [parentColRefsAux, List.mem_append] at hMem
    cases hMem with
    | inl hHead =>
      rcases List.mem_map.mp hHead with ⟨c, _, hEq⟩
      subst hEq
      refine ⟨depth, rfl, Nat.le_refl depth, ?_⟩
      simp
    | inr hTail =>
      rcases ih (depth + 1) hTail with ⟨k, hJk, hGe, hLt⟩
      refine ⟨k, hJk, ?_, ?_⟩
      · omega
      · simp only [List.length_cons]
        omega

theorem mti_projection_all_join_keys_valid
    (chain : MtiChain)
    (ref : MtiColRef)
    (hMem : ref ∈ mtiProjectedCols chain) :
    validMtiJoinKey chain ref.joinKey := by
  unfold mtiProjectedCols at hMem
  cases List.mem_append.mp hMem with
  | inl hChild =>
    rcases List.mem_map.mp hChild with ⟨c, _, hEq⟩
    subst hEq
    trivial
  | inr hParent =>
    rcases parentColRefsAux_join_key_bounds chain.parents 0 ref hParent with ⟨k, hJk, _, hLt⟩
    simp only [validMtiJoinKey, hJk]
    omega

private theorem parentColRefsAux_length
    (parents : List MtiTable)
    (depth : Nat) :
    (parentColRefsAux depth parents).length =
      (parents.map (fun t => t.localCols.length)).sum := by
  induction parents generalizing depth with
  | nil =>
    simp [parentColRefsAux]
  | cons p ps ih =>
    simp [parentColRefsAux, List.length_append, List.length_map, ih (depth + 1)]

theorem mti_projection_column_count
    (chain : MtiChain) :
    (mtiProjectedCols chain).length =
      chain.child.localCols.length + (chain.parents.map (fun t => t.localCols.length)).sum := by
  simp [mtiProjectedCols, List.length_append, List.length_map, parentColRefsAux_length]

theorem proxy_over_mti_preserves_projection
    (chain : MtiChain)
    (proxyName : String) :
    mtiProjectedCols (proxyOverMti chain proxyName) = mtiProjectedCols chain := by
  rfl

/-! ### Part 4: Concurrent Async Prefetch Attachment Commutativity and Sound Fallback Proofs -/

theorem attach_sets_own_slot
    {Val : Type}
    (att : PrefetchAttachment Val)
    (st : ObjCacheState Val) :
    applyAttachment att st att.slot = some att.value := by
  simp [applyAttachment]

theorem attach_preserves_other_slots
    {Val : Type}
    (att : PrefetchAttachment Val)
    (st : ObjCacheState Val)
    (s : CacheSlot)
    (hNe : s ≠ att.slot) :
    applyAttachment att st s = st s := by
  have hBeq : (s == att.slot) = false := beq_eq_false_iff_ne.mpr hNe
  simp [applyAttachment, hBeq]

theorem attach_disjoint_commute
    {Val : Type}
    (a b : PrefetchAttachment Val)
    (st : ObjCacheState Val)
    (hNe : a.slot ≠ b.slot) :
    applyAttachment b (applyAttachment a st) = applyAttachment a (applyAttachment b st) := by
  funext s
  by_cases hsa : s = a.slot
  · subst hsa
    have hsb : (a.slot == b.slot) = false := beq_eq_false_iff_ne.mpr hNe
    simp [applyAttachment, hsb]
  · by_cases hsb : s = b.slot
    · subst hsb
      have hsa' : (b.slot == a.slot) = false := beq_eq_false_iff_ne.mpr (Ne.symm hNe)
      simp [applyAttachment, hsa']
    · have hsa' : (s == a.slot) = false := beq_eq_false_iff_ne.mpr hsa
      have hsb' : (s == b.slot) = false := beq_eq_false_iff_ne.mpr hsb
      simp [applyAttachment, hsa', hsb']

theorem wave_attach_order_independent
    {Val : Type}
    (xs ys : List (PrefetchAttachment Val))
    (st : ObjCacheState Val)
    (hPerm : xs.Perm ys)
    (hDisjoint : SlotsDisjoint xs) :
    applyWave xs st = applyWave ys st := by
  induction hPerm generalizing st with
  | nil =>
    rfl
  | cons a hTail ih =>
    unfold SlotsDisjoint at hDisjoint
    simp only [List.map_cons, List.nodup_cons] at hDisjoint
    exact ih (applyAttachment a st) hDisjoint.2
  | swap b a rest =>
    unfold SlotsDisjoint at hDisjoint
    simp only [List.map_cons, List.nodup_cons, List.mem_cons, not_or] at hDisjoint
    have hNe : a.slot ≠ b.slot := hDisjoint.1.1
    simp only [applyWave, List.foldl_cons]
    rw [attach_disjoint_commute a b st hNe]
  | trans h1 h2 ih1 ih2 =>
    have hDisjMid := (List.Perm.nodup_iff (h1.map PrefetchAttachment.slot)).mp hDisjoint
    exact Eq.trans (ih1 st hDisjoint) (ih2 st hDisjMid)

theorem async_prefetch_fallback_never_leaks_partial_cache
    {Val : Type}
    (initialCallerState : ObjCacheState Val)
    (waveAttachments : List (PrefetchAttachment Val)) :
    let res := executeAsyncPrefetchTransaction initialCallerState waveAttachments false
    res.route = .djangoAsyncFallback ∧
      res.callerVisibleState = initialCallerState ∧
      res.leakedPartialCache = false := by
  simp [executeAsyncPrefetchTransaction]

#print axioms project_always_retains_pk
#print axioms project_subset_concrete
#print axioms pk_never_in_deferred
#print axioms deferred_exact_complement
#print axioms only_exact_deferred_characterization
#print axioms defer_exact_deferred_characterization
#print axioms select_related_deferred_retains_all_pks
#print axioms dedup_mem_iff
#print axioms dedup_nodup
#print axioms combinator_union_all_membership
#print axioms combinator_union_membership
#print axioms combinator_intersection_membership
#print axioms combinator_difference_membership
#print axioms combinator_union_all_count
#print axioms combinator_exists_iff_count_pos
#print axioms combinator_union_exists_iff_branch_exists
#print axioms combinator_distinct_nodup
#print axioms mti_projection_includes_all_child_cols
#print axioms mti_projection_includes_all_parent_cols
#print axioms mti_projection_all_join_keys_valid
#print axioms mti_projection_column_count
#print axioms proxy_over_mti_preserves_projection
#print axioms attach_sets_own_slot
#print axioms attach_preserves_other_slots
#print axioms attach_disjoint_commute
#print axioms wave_attach_order_independent
#print axioms async_prefetch_fallback_never_leaks_partial_cache

end Stochelo.AsyncCoverage
