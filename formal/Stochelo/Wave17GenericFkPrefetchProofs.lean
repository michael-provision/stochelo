import Stochelo.Wave17GenericFkPrefetch

namespace Stochelo.Wave17GenericFkPrefetch

/-!
# Wave 17 Machine-Checked Proofs (`Wave17GenericFkPrefetchProofs.lean`)

Complete machine-checked theorems covering all Wave 17 Branch 3 invariants
(standard Lean axioms only):

1.  `partitionByCt_keys_nodup`
2.  `partitionByCt_group_fks_nodup`
3.  `partitionByCt_complete`
4.  `partitionByCt_sound`
5.  `partitionByCt_disjoint_unique_batch`
6.  `partitionByCt_all_invalid_empty`
7.  `attachGfk_none_ct_caches_none`
8.  `attachGfk_none_fk_caches_none`
9.  `attachGfk_stale_ct_caches_none`
10. `attachGfk_unparseable_fk_caches_none`
11. `attachGfk_orphaned_fk_caches_none`
12. `attachGfk_toAttr_isolation`
13. `attachGfk_shared_key_same_target`
14. `buildCustomQuerysetMap_ok_keys_nodup`
15. `buildCustomQuerysetMap_rejects_duplicate_ct`
16. `routeGenericPrefetchQuery_selects_custom`
17. `routeGenericPrefetchQuery_falls_back_to_default`
18. `routeGenericPrefetchQuery_stale_skips`
19. `execGfkPipelined_eq_execGfkSequential`
20. `attachGfk_pipelined_eq_sequential`
21. `execGfkPipelined_preserves_batch_order`
-/

/-! ### Part 1: ContentType Partitioning Completeness, Disjointness, and Deduplication -/

private theorem mem_of_nodup_lookupCtGroup [BEq CT] [LawfulBEq CT]
    {groups : CtGroupMap CT FK}
    (hnd : (groups.map Prod.fst).Nodup)
    {ct : CT} {fks : List FK}
    (hmem : (ct, fks) ∈ groups) :
    lookupCtGroup groups ct = some fks := by
  induction groups with
  | nil => cases hmem
  | cons hd rest ih =>
    rcases hd with ⟨ct', fks'⟩
    simp only [List.map_cons, List.nodup_cons] at hnd
    rcases hnd with ⟨hnotmem, hndRest⟩
    simp only [lookupCtGroup]
    cases List.mem_cons.mp hmem with
    | inl heq =>
      cases heq
      simp
    | inr htail =>
      have hne : ct' ≠ ct := by
        intro hEq
        subst hEq
        exact hnotmem (List.mem_map.mpr ⟨(ct', fks), htail, rfl⟩)
      have hbf : (ct' == ct) = false := beq_false_of_ne hne
      rw [hbf]
      simp only [Bool.false_eq_true, ↓reduceIte]
      exact ih hndRest htail

private theorem insertGfkGroup_keys_mem [BEq CT] [LawfulBEq CT] [BEq FK]
    (groups : CtGroupMap CT FK) (ct : CT) (fk : FK) (x : CT) :
    x ∈ (insertGfkGroup groups ct fk).map Prod.fst ↔
      x ∈ groups.map Prod.fst ∨ x = ct := by
  induction groups with
  | nil => simp [insertGfkGroup]
  | cons hd rest ih =>
    rcases hd with ⟨ct', fks⟩
    simp only [insertGfkGroup]
    by_cases h : ct' = ct
    · subst h
      simp only [beq_self_eq_true, ↓reduceIte]
      cases fks.contains fk
      · simp only [Bool.false_eq_true, ↓reduceIte, List.map_cons, List.mem_cons]
        constructor
        · intro hx; exact Or.inl hx
        · rintro (hx | rfl)
          · exact hx
          · exact Or.inl rfl
      · simp only [↓reduceIte, List.map_cons, List.mem_cons]
        constructor
        · intro hx; exact Or.inl hx
        · rintro (hx | rfl)
          · exact hx
          · exact Or.inl rfl
    · have hbf : (ct' == ct) = false := beq_false_of_ne h
      rw [hbf]
      simp only [Bool.false_eq_true, ↓reduceIte, List.map_cons, List.mem_cons]
      rw [ih]
      constructor
      · rintro (hx | (hr | heq))
        · exact Or.inl (Or.inl hx)
        · exact Or.inl (Or.inr hr)
        · exact Or.inr heq
      · rintro ((hx | hr) | heq)
        · exact Or.inl hx
        · exact Or.inr (Or.inl hr)
        · exact Or.inr (Or.inr heq)

private theorem insertGfkGroup_keys_nodup [BEq CT] [LawfulBEq CT] [BEq FK]
    (groups : CtGroupMap CT FK) (hnd : (groups.map Prod.fst).Nodup) (ct : CT) (fk : FK) :
    ((insertGfkGroup groups ct fk).map Prod.fst).Nodup := by
  induction groups with
  | nil => simp [insertGfkGroup]
  | cons hd rest ih =>
    rcases hd with ⟨ct', fks⟩
    simp only [List.map_cons, List.nodup_cons] at hnd
    rcases hnd with ⟨hnotmem, hndRest⟩
    simp only [insertGfkGroup]
    by_cases h : ct' = ct
    · subst h
      simp only [beq_self_eq_true, ↓reduceIte]
      cases fks.contains fk <;> simp [List.nodup_cons, hnotmem, hndRest]
    · have hbf : (ct' == ct) = false := beq_false_of_ne h
      rw [hbf]
      simp only [Bool.false_eq_true, ↓reduceIte, List.map_cons, List.nodup_cons]
      refine ⟨?_, ih hndRest⟩
      rw [insertGfkGroup_keys_mem]
      rintro (hm | heq)
      · exact hnotmem hm
      · exact h heq

private theorem foldl_partitionStep_keys_nodup [BEq CT] [LawfulBEq CT] [BEq FK]
    (parents : List (GfkParentRow CT FK)) (acc : CtGroupMap CT FK)
    (hnd : (acc.map Prod.fst).Nodup) :
    ((parents.foldl partitionStep acc).map Prod.fst).Nodup := by
  induction parents generalizing acc with
  | nil => exact hnd
  | cons p rest ih =>
    simp only [List.foldl_cons]
    apply ih
    cases h1 : p.ctId <;> cases h2 : p.fkVal <;> simp [partitionStep, h1, h2, hnd]
    exact insertGfkGroup_keys_nodup acc hnd _ _

-- Theorem 1: Every `content_type_id` appears in at most one partition group.
theorem partitionByCt_keys_nodup [BEq CT] [LawfulBEq CT] [BEq FK]
    (parents : List (GfkParentRow CT FK)) :
    ((partitionByCt parents).map Prod.fst).Nodup := by
  unfold partitionByCt
  exact foldl_partitionStep_keys_nodup parents [] List.nodup_nil

private theorem insertGfkGroup_fks_nodup [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (groups : CtGroupMap CT FK)
    (hall : ∀ e ∈ groups, e.2.Nodup)
    (ct : CT) (fk : FK) :
    ∀ e ∈ insertGfkGroup groups ct fk, e.2.Nodup := by
  induction groups with
  | nil =>
    intro e he
    simp [insertGfkGroup] at he
    rcases he with rfl
    simp
  | cons hd rest ih =>
    rcases hd with ⟨ct', fks⟩
    have hhd : fks.Nodup := hall (ct', fks) (List.mem_cons_self ..)
    have hrest : ∀ e ∈ rest, e.2.Nodup := fun e he => hall e (List.mem_cons_of_mem _ he)
    simp only [insertGfkGroup]
    by_cases h : ct' = ct
    · subst h
      simp only [beq_self_eq_true, ↓reduceIte]
      by_cases hc : fk ∈ fks
      · have hct : fks.contains fk = true := List.contains_iff_mem.mpr hc
        rw [hct]
        simp only [↓reduceIte]
        exact hall
      · have hcf : fks.contains fk = false := by
          cases hv : fks.contains fk
          · rfl
          · exact absurd (List.contains_iff_mem.mp hv) hc
        rw [hcf]
        simp only [Bool.false_eq_true, ↓reduceIte]
        intro e he
        cases List.mem_cons.mp he with
        | inl heq =>
          subst heq
          simp only [List.nodup_append, List.nodup_cons, List.nodup_nil, List.not_mem_nil,
            not_false_eq_true, List.mem_singleton, true_and, and_true, hhd]
          intro a ha b hb heqa
          subst hb; subst heqa
          exact hc ha
        | inr ht => exact hrest e ht
    · have hbf : (ct' == ct) = false := beq_false_of_ne h
      rw [hbf]
      simp only [Bool.false_eq_true, ↓reduceIte]
      intro e he
      cases List.mem_cons.mp he with
      | inl heq => subst heq; exact hhd
      | inr ht => exact ih hrest e ht

private theorem foldl_partitionStep_fks_nodup [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) (acc : CtGroupMap CT FK)
    (hall : ∀ e ∈ acc, e.2.Nodup) :
    ∀ e ∈ parents.foldl partitionStep acc, e.2.Nodup := by
  induction parents generalizing acc with
  | nil => exact hall
  | cons p rest ih =>
    simp only [List.foldl_cons]
    apply ih
    rcases p with ⟨pct, pfk⟩
    cases pct with
    | none => simpa [partitionStep] using hall
    | some ct =>
      cases pfk with
      | none => simpa [partitionStep] using hall
      | some fk =>
        simpa [partitionStep] using insertGfkGroup_fks_nodup acc hall ct fk

-- Theorem 2: Each content-type batch contains deduplicated object IDs.
theorem partitionByCt_group_fks_nodup [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) :
    ∀ e ∈ partitionByCt parents, e.2.Nodup := by
  unfold partitionByCt
  exact foldl_partitionStep_fks_nodup parents [] (by simp)

private theorem lookupCtGroup_insertGfkGroup [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (groups : CtGroupMap CT FK) (ct : CT) (fk : FK) (qct : CT) (qfk : FK) :
    (∃ fks, lookupCtGroup (insertGfkGroup groups ct fk) qct = some fks ∧ qfk ∈ fks) ↔
      (∃ fks, lookupCtGroup groups qct = some fks ∧ qfk ∈ fks) ∨ (qct = ct ∧ qfk = fk) := by
  induction groups with
  | nil =>
    simp only [insertGfkGroup, lookupCtGroup]
    by_cases h : ct = qct
    · subst h
      simp
    · have hbf : (ct == qct) = false := beq_false_of_ne h
      rw [hbf]
      simp [Ne.symm h]
  | cons hd rest ih =>
    rcases hd with ⟨ct', fks⟩
    simp only [insertGfkGroup]
    by_cases hct : ct' = ct
    · subst hct
      simp only [beq_self_eq_true, ↓reduceIte]
      by_cases hq : ct' = qct
      · subst hq
        by_cases hmem : fk ∈ fks
        · have htr : fks.contains fk = true := List.contains_iff_mem.mpr hmem
          rw [htr]
          simp only [↓reduceIte, lookupCtGroup, beq_self_eq_true, Option.some.injEq,
            exists_eq_left']
          constructor
          · intro hqfk; exact Or.inl hqfk
          · rintro (hqfk | ⟨_, rfl⟩)
            · exact hqfk
            · exact hmem
        · have hfa : fks.contains fk = false := by
            cases hv : fks.contains fk
            · rfl
            · exact absurd (List.contains_iff_mem.mp hv) hmem
          rw [hfa]
          simp only [Bool.false_eq_true, ↓reduceIte, lookupCtGroup, beq_self_eq_true,
            Option.some.injEq, exists_eq_left', List.mem_append, List.mem_singleton]
          constructor
          · rintro (hm | rfl)
            · exact Or.inl hm
            · exact Or.inr ⟨trivial, rfl⟩
          · rintro (hm | ⟨_, rfl⟩)
            · exact Or.inl hm
            · exact Or.inr rfl
      · have hqbf : (ct' == qct) = false := beq_false_of_ne hq
        have hqne : qct ≠ ct' := Ne.symm hq
        cases fks.contains fk
        · simp only [Bool.false_eq_true, ↓reduceIte, lookupCtGroup, hqbf, hqne, false_and, or_false]
        · simp only [↓reduceIte, lookupCtGroup, hqbf, Bool.false_eq_true, hqne, false_and, or_false]
    · have hctbf : (ct' == ct) = false := beq_false_of_ne hct
      rw [hctbf]
      simp only [Bool.false_eq_true, ↓reduceIte, lookupCtGroup]
      by_cases hq : ct' = qct
      · subst hq
        simp only [beq_self_eq_true, ↓reduceIte, Option.some.injEq, exists_eq_left']
        constructor
        · intro hm; exact Or.inl hm
        · rintro (hm | ⟨hEq, _⟩)
          · exact hm
          · exact absurd hEq hct
      · have hqbf : (ct' == qct) = false := beq_false_of_ne hq
        rw [hqbf]
        simp only [Bool.false_eq_true, ↓reduceIte]
        exact ih

private theorem foldl_partitionStep_mem_iff [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) (acc : CtGroupMap CT FK) (qct : CT) (qfk : FK) :
    (∃ fks, lookupCtGroup (parents.foldl partitionStep acc) qct = some fks ∧ qfk ∈ fks) ↔
      (∃ fks, lookupCtGroup acc qct = some fks ∧ qfk ∈ fks) ∨
        ({ ctId := some qct, fkVal := some qfk } : GfkParentRow CT FK) ∈ parents := by
  induction parents generalizing acc with
  | nil => simp
  | cons p rest ih =>
    simp only [List.foldl_cons, List.mem_cons]
    rw [ih]
    rcases p with ⟨pct, pfk⟩
    cases pct with
    | none =>
      simp [partitionStep]
    | some ct =>
      cases pfk with
      | none =>
        simp [partitionStep]
      | some fk =>
        simp only [partitionStep]
        rw [lookupCtGroup_insertGfkGroup]
        constructor
        · rintro ((hacc | ⟨rfl, rfl⟩) | hrest)
          · exact Or.inl hacc
          · exact Or.inr (Or.inl rfl)
          · exact Or.inr (Or.inr hrest)
        · rintro (hacc | (heq | hrest))
          · exact Or.inl (Or.inl hacc)
          · cases heq; exact Or.inl (Or.inr ⟨rfl, rfl⟩)
          · exact Or.inr hrest

-- Theorem 3: Partitioning is complete: every valid `(ct_id, fk_val)` appears in its CT batch.
theorem partitionByCt_complete [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) (p : GfkParentRow CT FK)
    (hmem : p ∈ parents) (ct : CT) (fk : FK)
    (hct : p.ctId = some ct) (hfk : p.fkVal = some fk) :
    ∃ fks, lookupCtGroup (partitionByCt parents) ct = some fks ∧ fk ∈ fks := by
  unfold partitionByCt
  rw [foldl_partitionStep_mem_iff]
  right
  cases p
  simp only at hct hfk
  subst hct; subst hfk
  exact hmem

-- Theorem 4: Partitioning is sound: every `(ct, fk)` in a batch originates from a valid parent.
theorem partitionByCt_sound [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) (ct : CT) (fks : List FK) (fk : FK)
    (hlook : lookupCtGroup (partitionByCt parents) ct = some fks)
    (hfk : fk ∈ fks) :
    ({ ctId := some ct, fkVal := some fk } : GfkParentRow CT FK) ∈ parents := by
  have h := (foldl_partitionStep_mem_iff parents [] ct fk).mp ⟨fks, hlook, hfk⟩
  simp [lookupCtGroup] at h
  exact h

-- Theorem 5: Disjointness + uniqueness: every valid `(ct, fk)` belongs to a unique target batch.
theorem partitionByCt_disjoint_unique_batch [BEq CT] [LawfulBEq CT] [BEq FK] [LawfulBEq FK]
    (parents : List (GfkParentRow CT FK)) (ct : CT) (fks1 fks2 : List FK)
    (h1 : (ct, fks1) ∈ partitionByCt parents)
    (h2 : (ct, fks2) ∈ partitionByCt parents) :
    fks1 = fks2 := by
  have hnd := partitionByCt_keys_nodup parents
  have hl1 := mem_of_nodup_lookupCtGroup hnd h1
  have hl2 := mem_of_nodup_lookupCtGroup hnd h2
  rw [hl1] at hl2
  exact Option.some.inj hl2

private theorem foldl_partitionStep_all_invalid [BEq CT] [BEq FK]
    (parents : List (GfkParentRow CT FK)) (acc : CtGroupMap CT FK)
    (hinv : ∀ p ∈ parents, p.ctId = none ∨ p.fkVal = none) :
    parents.foldl partitionStep acc = acc := by
  induction parents generalizing acc with
  | nil => rfl
  | cons p rest ih =>
    simp only [List.foldl_cons]
    have hp := hinv p (List.mem_cons_self ..)
    have hstep : partitionStep acc p = acc := by
      cases hp with
      | inl hct => simp [partitionStep, hct]
      | inr hfk => cases p.ctId <;> simp [partitionStep, hfk]
    rw [hstep]
    exact ih acc (fun q hq => hinv q (List.mem_cons_of_mem _ hq))

-- Theorem 6: Parents with `none` `ct_id` or `none` `object_id` produce zero batches.
theorem partitionByCt_all_invalid_empty [BEq CT] [BEq FK]
    (parents : List (GfkParentRow CT FK))
    (hinv : ∀ p ∈ parents, p.ctId = none ∨ p.fkVal = none) :
    partitionByCt parents = [] := by
  exact foldl_partitionStep_all_invalid parents [] hinv

/-! ### Part 2: Missing/Stale/Orphaned Attachment & Shared Target Identity -/

-- Theorem 7: `None` `ct_id` deterministically attaches `None` and marks cached.
theorem attachGfk_none_ct_caches_none [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK) (hct : p.ctId = none) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false =
      { fieldsCache := some none, toAttrVal := none } ∧
    isGfkCached (attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false) = true := by
  simp [resolveGfkTarget, hct, attachGfkOne, isGfkCached]

-- Theorem 8: `None` `object_id` deterministically attaches `None` and marks cached.
theorem attachGfk_none_fk_caches_none [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK) (hfk : p.fkVal = none) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false =
      { fieldsCache := some none, toAttrVal := none } ∧
    isGfkCached (attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false) = true := by
  cases hct : p.ctId <;> simp [resolveGfkTarget, hct, hfk, attachGfkOne, isGfkCached]

-- Theorem 9: Stale `ContentType` (`modelClass ct = none`) attaches `None` and marks cached.
theorem attachGfk_stale_ct_caches_none [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK) (ct : CT)
    (hct : p.ctId = some ct) (hstale : modelClass ct = none) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false =
      { fieldsCache := some none, toAttrVal := none } ∧
    isGfkCached (attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false) = true := by
  cases hfk : p.fkVal <;> simp [resolveGfkTarget, hct, hfk, hstale, attachGfkOne, isGfkCached]

-- Theorem 10: Unparseable `object_id` (`coercePk m fk = none`) attaches `None` and marks cached.
theorem attachGfk_unparseable_fk_caches_none [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK)
    (ct : CT) (m : M) (fk : FK)
    (hct : p.ctId = some ct) (hfk : p.fkVal = some fk)
    (hm : modelClass ct = some m) (hbad : coercePk m fk = none) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false =
      { fieldsCache := some none, toAttrVal := none } ∧
    isGfkCached (attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false) = true := by
  simp [resolveGfkTarget, hct, hfk, hm, hbad, attachGfkOne, isGfkCached]

-- Theorem 11: Orphaned/deleted target (`lookupGfkTarget = none`) attaches `None` and marks cached.
theorem attachGfk_orphaned_fk_caches_none [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK)
    (ct : CT) (m : M) (fk : FK) (k : K)
    (hct : p.ctId = some ct) (hfk : p.fkVal = some fk)
    (hm : modelClass ct = some m) (hk : coercePk m fk = some k)
    (hmiss : lookupGfkTarget idx ct k = none) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false =
      { fieldsCache := some none, toAttrVal := none } ∧
    isGfkCached (attachGfkOne (resolveGfkTarget modelClass coercePk idx p) false) = true := by
  simp [resolveGfkTarget, hct, hfk, hm, hk, hmiss, attachGfkOne, isGfkCached]

-- Theorem 12: `to_attr` isolates attachment from `_state.fields_cache`.
theorem attachGfk_toAttr_isolation [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p : GfkParentRow CT FK) :
    let st := attachGfkOne (resolveGfkTarget modelClass coercePk idx p) true
    st.fieldsCache = none ∧
    st.toAttrVal = some (resolveGfkTarget modelClass coercePk idx p) := by
  simp [attachGfkOne]

-- Theorem 13: Multiple parents sharing `(ct_id, object_id)` attach the exact same target.
theorem attachGfk_shared_key_same_target [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V))) (p1 p2 : GfkParentRow CT FK) (useToAttr : Bool)
    (hct : p1.ctId = p2.ctId) (hfk : p1.fkVal = p2.fkVal) :
    attachGfkOne (resolveGfkTarget modelClass coercePk idx p1) useToAttr =
      attachGfkOne (resolveGfkTarget modelClass coercePk idx p2) useToAttr := by
  simp [resolveGfkTarget, hct, hfk]

/-! ### Part 3: `GenericPrefetch` Per-Model QuerySet Routing -/

private theorem lookupCustomQs_none_iff [BEq CT] [LawfulBEq CT]
    (m : List (CT × QS)) (ct : CT) :
    lookupCustomQs m ct = none ↔ ct ∉ m.map Prod.fst := by
  induction m with
  | nil => simp [lookupCustomQs]
  | cons hd rest ih =>
    rcases hd with ⟨ct', qs⟩
    simp only [lookupCustomQs, List.map_cons, List.mem_cons, not_or]
    by_cases h : ct' = ct
    · subst h; simp
    · have hbf : (ct' == ct) = false := beq_false_of_ne h
      rw [hbf]
      simp only [Bool.false_eq_true, ↓reduceIte]
      rw [ih]
      constructor
      · intro hr; exact ⟨Ne.symm h, hr⟩
      · rintro ⟨_, hr⟩; exact hr

private theorem lookupCustomQs_append_some [BEq CT] [LawfulBEq CT]
    (m : List (CT × QS)) (ct : CT) (qs : QS)
    (hnone : lookupCustomQs m ct = none) :
    lookupCustomQs (m ++ [(ct, qs)]) ct = some qs := by
  induction m with
  | nil => simp [lookupCustomQs]
  | cons hd rest ih =>
    rcases hd with ⟨ct', qs'⟩
    simp only [lookupCustomQs] at hnone
    by_cases h : ct' = ct
    · subst h; simp at hnone
    · have hbf : (ct' == ct) = false := beq_false_of_ne h
      rw [hbf] at hnone
      simp only [Bool.false_eq_true, ↓reduceIte] at hnone
      simp only [List.cons_append, lookupCustomQs, hbf, Bool.false_eq_true, ↓reduceIte]
      exact ih hnone

private theorem lookupCustomQs_append_preserves [BEq CT] [LawfulBEq CT]
    (m : List (CT × QS)) (k : CT) (v : QS) (ct : CT) (qs : QS)
    (h : lookupCustomQs m ct = some qs) :
    lookupCustomQs (m ++ [(k, v)]) ct = some qs := by
  induction m with
  | nil => simp [lookupCustomQs] at h
  | cons hd rest ih =>
    rcases hd with ⟨ct', qs'⟩
    simp only [lookupCustomQs] at h
    simp only [List.cons_append, lookupCustomQs]
    by_cases heq : ct' = ct
    · subst heq
      simp only [beq_self_eq_true, ↓reduceIte] at h ⊢
      exact h
    · have hbf : (ct' == ct) = false := beq_false_of_ne heq
      rw [hbf] at h ⊢
      simp only [Bool.false_eq_true, ↓reduceIte] at h ⊢
      exact ih h

private theorem buildCustomQuerysetMapAux_ok_nodup [BEq CT] [LawfulBEq CT]
    (entries : List (CustomQsEntry CT QS)) (acc m : List (CT × QS))
    (hnd : (acc.map Prod.fst).Nodup)
    (hok : buildCustomQuerysetMapAux acc entries = .ok m) :
    (m.map Prod.fst).Nodup := by
  induction entries generalizing acc with
  | nil =>
    simp [buildCustomQuerysetMapAux] at hok
    subst hok
    exact hnd
  | cons e rest ih =>
    simp only [buildCustomQuerysetMapAux, insertCustomQs] at hok
    cases hl : lookupCustomQs acc e.ctId with
    | some _ =>
      rw [hl] at hok
      simp at hok
    | none =>
      rw [hl] at hok
      simp only at hok
      have hnotmem : e.ctId ∉ acc.map Prod.fst := (lookupCustomQs_none_iff acc e.ctId).mp hl
      have hnd' : ((acc ++ [(e.ctId, e.qs)]).map Prod.fst).Nodup := by
        simp only [List.map_append, List.map_singleton, List.nodup_append, List.nodup_cons,
          List.nodup_nil, List.not_mem_nil, not_false_eq_true, List.mem_singleton, true_and,
          and_true, hnd]
        intro a ha b hb heq
        subst hb; subst heq
        exact hnotmem ha
      exact ih (acc ++ [(e.ctId, e.qs)]) hnd' hok

-- Theorem 14: Valid `GenericPrefetch` queryset maps have strictly unique content-type keys.
theorem buildCustomQuerysetMap_ok_keys_nodup [BEq CT] [LawfulBEq CT]
    (entries : List (CustomQsEntry CT QS)) (m : List (CT × QS))
    (hok : buildCustomQuerysetMap entries = .ok m) :
    (m.map Prod.fst).Nodup := by
  exact buildCustomQuerysetMapAux_ok_nodup entries [] m List.nodup_nil hok

private theorem buildCustomQuerysetMapAux_fails_if_seen [BEq CT] [LawfulBEq CT]
    (entries : List (CustomQsEntry CT QS)) (acc : List (CT × QS))
    (ct : CT) (qs0 : QS) (hseen : lookupCustomQs acc ct = some qs0)
    (hdup : ∃ e ∈ entries, e.ctId = ct) :
    ∃ err, buildCustomQuerysetMapAux acc entries = .error err := by
  induction entries generalizing acc with
  | nil =>
    rcases hdup with ⟨_, hmem, _⟩
    cases hmem
  | cons e rest ih =>
    simp only [buildCustomQuerysetMapAux, insertCustomQs]
    by_cases he : e.ctId = ct
    · subst he
      rw [hseen]
      exact ⟨_, rfl⟩
    · cases hl : lookupCustomQs acc e.ctId with
      | some _ => exact ⟨_, rfl⟩
      | none =>
        have hseen' : lookupCustomQs (acc ++ [(e.ctId, e.qs)]) ct = some qs0 :=
          lookupCustomQs_append_preserves acc e.ctId e.qs ct qs0 hseen
        rcases hdup with ⟨e', hmem, hct'⟩
        cases List.mem_cons.mp hmem with
        | inl hEq =>
          subst hEq
          exact absurd hct' he
        | inr htail =>
          exact ih (acc ++ [(e.ctId, e.qs)]) hseen' ⟨e', htail, hct'⟩

-- Theorem 15: Duplicate content types in `GenericPrefetch.querysets` are always rejected.
theorem buildCustomQuerysetMap_rejects_duplicate_ct [BEq CT] [LawfulBEq CT]
    (prefixEntries midEntries suffixEntries : List (CustomQsEntry CT QS))
    (e1 e2 : CustomQsEntry CT QS) (hdup : e1.ctId = e2.ctId) :
    ∃ err, buildCustomQuerysetMap
      (prefixEntries ++ e1 :: midEntries ++ e2 :: suffixEntries) = .error err := by
  unfold buildCustomQuerysetMap
  suffices ∀ acc, ∃ err,
      buildCustomQuerysetMapAux acc (prefixEntries ++ e1 :: midEntries ++ e2 :: suffixEntries) =
        .error err by
    exact this []
  induction prefixEntries with
  | nil =>
    intro acc
    simp only [List.nil_append, List.cons_append, buildCustomQuerysetMapAux, insertCustomQs]
    cases hl : lookupCustomQs acc e1.ctId with
    | some _ => exact ⟨_, rfl⟩
    | none =>
      have hseen : lookupCustomQs (acc ++ [(e1.ctId, e1.qs)]) e1.ctId = some e1.qs :=
        lookupCustomQs_append_some acc e1.ctId e1.qs hl
      exact buildCustomQuerysetMapAux_fails_if_seen
        (midEntries ++ e2 :: suffixEntries)
        (acc ++ [(e1.ctId, e1.qs)])
        e1.ctId e1.qs hseen
        ⟨e2, List.mem_append_right _ (List.mem_cons_self ..), hdup.symm⟩
  | cons p rest ih =>
    intro acc
    simp only [List.cons_append, buildCustomQuerysetMapAux, insertCustomQs]
    cases hl : lookupCustomQs acc p.ctId with
    | some _ => exact ⟨_, rfl⟩
    | none => exact ih (acc ++ [(p.ctId, p.qs)])

-- Theorem 16: `GenericPrefetch` routes a live CT to its unique custom queryset when provided.
theorem routeGenericPrefetchQuery_selects_custom [BEq CT]
    (customMap : List (CT × QS)) (modelClass : CT → Option M)
    (ct : CT) (m : M) (qs : QS)
    (hm : modelClass ct = some m)
    (hqs : lookupCustomQs customMap ct = some qs) :
    routeGenericPrefetchQuery customMap modelClass ct = .custom qs := by
  simp [routeGenericPrefetchQuery, hm, hqs]

-- Theorem 17: Unmentioned live CTs fall back to the model's base/default manager.
theorem routeGenericPrefetchQuery_falls_back_to_default [BEq CT]
    (customMap : List (CT × QS)) (modelClass : CT → Option M)
    (ct : CT) (m : M)
    (hm : modelClass ct = some m)
    (hnone : lookupCustomQs customMap ct = none) :
    routeGenericPrefetchQuery customMap modelClass ct = .defaultManager m := by
  simp [routeGenericPrefetchQuery, hm, hnone]

-- Theorem 18: Stale ContentTypes skip querying regardless of customMap.
theorem routeGenericPrefetchQuery_stale_skips [BEq CT]
    (customMap : List (CT × QS)) (modelClass : CT → Option M)
    (ct : CT) (hstale : modelClass ct = none) :
    routeGenericPrefetchQuery customMap modelClass ct = .staleSkip := by
  simp [routeGenericPrefetchQuery, hstale]

/-! ### Part 4: Multi-ContentType PostgreSQL TCP Pipelining Equivalence -/

-- Theorem 19: Multi-CT PostgreSQL TCP pipelining produces exact results identical to sequential execution.
theorem execGfkPipelined_eq_execGfkSequential {S CT K V Err : Type}
    (s : S) (ops : List (CtBatchOp S CT K V Err))
    (hro : ∀ op ∈ ops, ctOpReadOnly op) :
    execGfkPipelined s ops = execGfkSequential s ops := by
  induction ops with
  | nil =>
    simp [execGfkPipelined, execGfkSequential, execGfkSequentialAux, collectCtBatch]
  | cons op rest ih =>
    have hroOp : ctOpReadOnly op := hro op (List.mem_cons_self ..)
    have hroRest : ∀ o ∈ rest, ctOpReadOnly o := fun o ho => hro o (List.mem_cons_of_mem _ ho)
    unfold execGfkPipelined execGfkSequential
    simp only [List.map_cons, execGfkSequentialAux, evalCtOpOnSnapshot]
    cases heval : op.eval s with
    | error e =>
      simp [collectCtBatch]
    | ok pair =>
      rcases pair with ⟨rows, s'⟩
      have hs : s' = s := hroOp s rows s' heval
      subst hs
      simp only [collectCtBatch]
      have hih := ih hroRest
      unfold execGfkPipelined execGfkSequential at hih
      rw [hih]
      cases hseq : execGfkSequentialAux s' rest with
      | error e => rfl
      | ok res => rfl

-- Theorem 20: Pipelined multi-CT execution preserves exact per-parent attached targets vs sequential.
theorem attachGfk_pipelined_eq_sequential [BEq CT] [BEq K]
    (modelClass : CT → Option M) (coercePk : M → FK → Option K)
    (parents : List (GfkParentRow CT FK)) (useToAttr : Bool)
    (s : S) (ops : List (CtBatchOp S CT K V Err))
    (hro : ∀ op ∈ ops, ctOpReadOnly op) :
    attachGfkBatch modelClass coercePk parents useToAttr (execGfkPipelined s ops) =
      attachGfkBatch modelClass coercePk parents useToAttr (execGfkSequential s ops) := by
  rw [execGfkPipelined_eq_execGfkSequential s ops hro]

-- Theorem 21: Pipelined batch execution strictly preserves ContentType ordering.
theorem execGfkPipelined_preserves_batch_order {S CT K V Err : Type}
    (s : S) (ops : List (CtBatchOp S CT K V Err))
    (res : List (CT × List (K × V)))
    (hok : execGfkPipelined s ops = .ok res) :
    res.map Prod.fst = ops.map CtBatchOp.ctId := by
  induction ops generalizing res with
  | nil =>
    simp [execGfkPipelined, collectCtBatch] at hok
    subst hok
    rfl
  | cons op rest ih =>
    unfold execGfkPipelined at hok
    simp only [List.map_cons, evalCtOpOnSnapshot] at hok
    cases heval : op.eval s with
    | error e =>
      rw [heval] at hok
      simp [collectCtBatch] at hok
    | ok pair =>
      rcases pair with ⟨rows, s'⟩
      rw [heval] at hok
      simp only [collectCtBatch] at hok
      cases htail : collectCtBatch (rest.map (evalCtOpOnSnapshot s)) with
      | error e =>
        rw [htail] at hok
        simp at hok
      | ok tail =>
        rw [htail] at hok
        simp only [Except.ok.injEq] at hok
        subst hok
        simp only [List.map_cons]
        congr 1
        exact ih tail htail

end Stochelo.Wave17GenericFkPrefetch

#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_keys_nodup
#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_group_fks_nodup
#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_complete
#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_sound
#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_disjoint_unique_batch
#print axioms Stochelo.Wave17GenericFkPrefetch.partitionByCt_all_invalid_empty
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_none_ct_caches_none
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_none_fk_caches_none
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_stale_ct_caches_none
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_unparseable_fk_caches_none
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_orphaned_fk_caches_none
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_toAttr_isolation
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_shared_key_same_target
#print axioms Stochelo.Wave17GenericFkPrefetch.buildCustomQuerysetMap_ok_keys_nodup
#print axioms Stochelo.Wave17GenericFkPrefetch.buildCustomQuerysetMap_rejects_duplicate_ct
#print axioms Stochelo.Wave17GenericFkPrefetch.routeGenericPrefetchQuery_selects_custom
#print axioms Stochelo.Wave17GenericFkPrefetch.routeGenericPrefetchQuery_falls_back_to_default
#print axioms Stochelo.Wave17GenericFkPrefetch.routeGenericPrefetchQuery_stale_skips
#print axioms Stochelo.Wave17GenericFkPrefetch.execGfkPipelined_eq_execGfkSequential
#print axioms Stochelo.Wave17GenericFkPrefetch.attachGfk_pipelined_eq_sequential
#print axioms Stochelo.Wave17GenericFkPrefetch.execGfkPipelined_preserves_batch_order
