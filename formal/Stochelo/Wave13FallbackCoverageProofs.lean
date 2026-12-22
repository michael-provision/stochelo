import Stochelo.Wave13FallbackCoverage

namespace Stochelo.Wave13FallbackCoverage

/-!
# Wave 13 Machine-Checked Proofs (`Wave13FallbackCoverageProofs.lean`)

29 machine-checked theorems covering all Wave 13 Branch 2 invariants
(complete proofs, standard axioms only):
1.  `singleFilter_implies_splitFilter`
2.  `splitFilter_strictly_weaker_counterexample`
3.  `splitFilter_comm`
4.  `splitFilter_idempotent`
5.  `split3Filter_decomp`
6.  `splitM2M_strictly_weaker_counterexample`
7.  `splitMvFk_strictly_weaker_counterexample`
8.  `splitWithExclude_sound`
9.  `retireKey_disjoint_from_existing`
10. `retireCanonical_frees_canonical_root`
11. `resolveSplitJoinKind_independent`
12. `resolveSplitJoinKind_both_strict_inner`
13. `prepUuidValue_valid_hex_matches_uuid`
14. `prepUuidValue_rejects_invalid_str`
15. `coalesce_primary_some`
16. `coalesce_primary_none`
17. `uuidAnnFilter_exact_null_is_unknown`
18. `uuidAnnFilter_isnull_bivalent`
19. `uuidAnnFilter_inList_empty_is_false`
20. `uuidAnnFilter_inList_only_null_is_false`
21. `uuidAnnFilter_inList_mem_sound`
22. `uuidAnnFilter_range_iff_bounds`
23. `prepDatetime_useTz_rejects_naive`
24. `resolveForUpdate_values_self_with_base_col_locks_base`
25. `resolveForUpdate_values_self_without_base_col_empty_of`
26. `resolveForUpdate_values_invalid_of_raises_field_error`
27. `resolveForUpdate_rejects_distinct_and_group_by`
28. `resolveForUpdate_exists_clears_of`
29. `pgOuterJoinLockSafe_base_only_safe_with_left_joins`
-/

/-! ### Part 1: Split Multi-Valued Join Relational Semantics & Retirement -/

theorem singleFilter_implies_splitFilter
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB : ChildRow → Bool)
    (h : evalSingleFilter p children predA predB = true) :
    evalSplitFilter p children predA predB = true := by
  unfold evalSingleFilter at h
  unfold evalSplitFilter
  rw [List.any_eq_true] at h
  obtain ⟨r, hrMem, hrPred⟩ := h
  simp only [Bool.and_eq_true] at hrPred
  obtain ⟨⟨hPid, hA⟩, hB⟩ := hrPred
  rw [Bool.and_eq_true, List.any_eq_true, List.any_eq_true]
  exact ⟨⟨r, hrMem, by simp [hPid, hA]⟩, ⟨r, hrMem, by simp [hPid, hB]⟩⟩

theorem splitFilter_strictly_weaker_counterexample :
    ∃ (p : ParentRow) (children : List ChildRow) (predA predB : ChildRow → Bool),
      evalSplitFilter p children predA predB = true ∧
      evalSingleFilter p children predA predB = false := by
  refine ⟨
    { id := 1 },
    [ { id := 10, parentId := 1, categoryId := none, tag := 1, score := 5 },
      { id := 11, parentId := 1, categoryId := none, tag := 2, score := 20 } ],
    (fun r => r.tag == 1),
    (fun r => r.score == 20),
    ?_, ?_
  ⟩ <;> decide

theorem splitFilter_comm
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB : ChildRow → Bool) :
    evalSplitFilter p children predA predB = evalSplitFilter p children predB predA := by
  unfold evalSplitFilter
  exact Bool.and_comm _ _

theorem splitFilter_idempotent
    (p : ParentRow)
    (children : List ChildRow)
    (predA : ChildRow → Bool) :
    evalSplitFilter p children predA predA =
      children.any (fun r => r.parentId == p.id && predA r) := by
  unfold evalSplitFilter
  exact Bool.and_self _

theorem split3Filter_decomp
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB predC : ChildRow → Bool) :
    evalSplit3Filter p children predA predB predC = true ↔
      (∃ r1 ∈ children, r1.parentId == p.id ∧ predA r1 = true) ∧
      (∃ r2 ∈ children, r2.parentId == p.id ∧ predB r2 = true) ∧
      (∃ r3 ∈ children, r3.parentId == p.id ∧ predC r3 = true) := by
  unfold evalSplit3Filter evalSplitFilter
  simp only [Bool.and_eq_true, List.any_eq_true, and_assoc]

theorem splitM2M_strictly_weaker_counterexample :
    ∃ (p : ParentRow) (throughs : List ThroughRow) (targets : List TargetRow)
      (predA predB : TargetRow → Bool),
      evalSplitM2M p throughs targets predA predB = true ∧
      evalSingleM2M p throughs targets predA predB = false := by
  refine ⟨
    { id := 1 },
    [ { parentId := 1, targetId := 100 }, { parentId := 1, targetId := 200 } ],
    [ { id := 100, label := 1 }, { id := 200, label := 2 } ],
    (fun t => t.label == 1),
    (fun t => t.label == 2),
    ?_, ?_
  ⟩ <;> decide

theorem splitMvFk_strictly_weaker_counterexample :
    ∃ (p : ParentRow) (children : List ChildRow) (cats : List CategoryRow)
      (predA predB : CategoryRow → Bool),
      evalSplitMvFk p children cats predA predB = true ∧
      evalSingleMvFk p children cats predA predB = false := by
  refine ⟨
    { id := 1 },
    [ { id := 10, parentId := 1, categoryId := some 50, tag := 0, score := 0 },
      { id := 11, parentId := 1, categoryId := some 60, tag := 0, score := 0 } ],
    [ { id := 50, code := 1 }, { id := 60, code := 2 } ],
    (fun c => c.code == 1),
    (fun c => c.code == 2),
    ?_, ?_
  ⟩ <;> decide

theorem splitWithExclude_sound
    (p : ParentRow)
    (children : List ChildRow)
    (predA predB predExcl : ChildRow → Bool) :
    evalSplitWithExclude p children predA predB predExcl = true ↔
      evalSplitFilter p children predA predB = true ∧
      (∀ r ∈ children, r.parentId == p.id → predExcl r = false) := by
  unfold evalSplitWithExclude
  constructor
  · intro h
    simp only [Bool.and_eq_true, Bool.not_eq_true'] at h
    obtain ⟨hSplit, hNoExcl⟩ := h
    refine ⟨hSplit, ?_⟩
    intro r hrMem hPid
    by_cases hE : predExcl r = true
    · exfalso
      have hAny : children.any (fun r3 => r3.parentId == p.id && predExcl r3) = true := by
        rw [List.any_eq_true]
        exact ⟨r, hrMem, by simp [hPid, hE]⟩
      rw [hAny] at hNoExcl
      cases hNoExcl
    · exact Bool.eq_false_iff.mpr hE
  · intro ⟨hSplit, hAllFalse⟩
    simp only [Bool.and_eq_true, Bool.not_eq_true']
    refine ⟨hSplit, ?_⟩
    cases hAny : children.any (fun r3 => r3.parentId == p.id && predExcl r3) with
    | false => rfl
    | true =>
      rw [List.any_eq_true] at hAny
      obtain ⟨r, hrMem, hrCond⟩ := hAny
      simp only [Bool.and_eq_true] at hrCond
      have hF := hAllFalse r hrMem hrCond.1
      rw [hF] at hrCond
      cases hrCond.2

private theorem foldl_max_ge_init (keys : List JoinKey) (base : String) (init : Nat) :
    init ≤ keys.foldl (fun acc k => if k.base == base then max acc k.gen else acc) init := by
  induction keys generalizing init with
  | nil => exact Nat.le_refl init
  | cons hd tl ih =>
    simp only [List.foldl_cons]
    by_cases hb : hd.base == base
    · simp only [hb, ↓reduceIte]
      exact Nat.le_trans (Nat.le_max_left init hd.gen) (ih (max init hd.gen))
    · simp only [hb, Bool.false_eq_true, ↓reduceIte]
      exact ih init

private theorem foldl_max_ge_mem (keys : List JoinKey) (base : String) (init : Nat)
    (k : JoinKey) (hMem : k ∈ keys) (hBase : k.base = base) :
    k.gen ≤ keys.foldl (fun acc x => if x.base == base then max acc x.gen else acc) init := by
  induction keys generalizing init with
  | nil => cases hMem
  | cons hd tl ih =>
    simp only [List.foldl_cons]
    cases hMem with
    | head =>
      have hb : (k.base == base) = true := by simp [hBase]
      simp only [hb, ↓reduceIte]
      exact Nat.le_trans (Nat.le_max_right init k.gen) (foldl_max_ge_init tl base (max init k.gen))
    | tail _ hTl =>
      by_cases hb : hd.base == base
      · simp only [hb, ↓reduceIte]
        exact ih (max init hd.gen) hTl
      · simp only [hb, Bool.false_eq_true, ↓reduceIte]
        exact ih init hTl

theorem retireKey_disjoint_from_existing (existing : List JoinKey) (base : String) :
    allocateRetiredKey existing base ∉ existing := by
  intro hMem
  have hLe : (allocateRetiredKey existing base).gen ≤ maxGenForBase existing base :=
    foldl_max_ge_mem existing base 0 (allocateRetiredKey existing base) hMem rfl
  simp only [allocateRetiredKey] at hLe
  omega

theorem retireCanonical_frees_canonical_root (existing : List JoinKey) (base : String) :
    canonicalKey base ∉ retireCanonical existing base := by
  unfold retireCanonical
  intro hMem
  rw [List.mem_map] at hMem
  obtain ⟨k, _, hkEq⟩ := hMem
  by_cases hIsCan : k == canonicalKey base
  · simp only [hIsCan, ↓reduceIte] at hkEq
    have hGenEq := congrArg JoinKey.gen hkEq
    simp only [allocateRetiredKey, canonicalKey] at hGenEq
    omega
  · simp only [hIsCan, Bool.false_eq_true, ↓reduceIte] at hkEq
    rw [hkEq] at hIsCan
    simp at hIsCan

theorem resolveSplitJoinKind_independent :
    resolveSplitJoinKind true true = .inner ∧
    resolveSplitJoinKind true false = .leftOuter := by
  decide

theorem resolveSplitJoinKind_both_strict_inner (n1 n2 : Bool) :
    resolveSplitJoinKind n1 true = .inner ∧ resolveSplitJoinKind n2 true = .inner := by
  cases n1 <;> cases n2 <;> decide

/-! ### Part 2: UUID / Coalesce / Rich-Scalar Annotation Filter 3VL Soundness -/

theorem prepUuidValue_valid_hex_matches_uuid (u : UuidVal) :
    prepUuidValue (.validHex u) = prepUuidValue (.uuidObj u) := by
  rfl

theorem prepUuidValue_rejects_invalid_str (raw : String) :
    prepUuidValue (.invalidStr raw) = none := by
  rfl

theorem coalesce_primary_some (u : UuidVal) (fb : Option UuidVal) :
    evalCoalesce (some u) fb = some u := by
  rfl

theorem coalesce_primary_none (fb : Option UuidVal) :
    evalCoalesce none fb = fb := by
  rfl

theorem uuidAnnFilter_exact_null_is_unknown (rhs : UuidVal) :
    evalUuidAnnFilter none (.exact rhs) = .u := by
  rfl

theorem uuidAnnFilter_isnull_bivalent (lhs : Option UuidVal) :
    (evalUuidAnnFilter lhs (.isNull true) = .t ∧ evalUuidAnnFilter lhs (.isNull false) = .f) ∨
    (evalUuidAnnFilter lhs (.isNull true) = .f ∧ evalUuidAnnFilter lhs (.isNull false) = .t) := by
  cases lhs with
  | none => left; simp [evalUuidAnnFilter, TriBool.ofBool]
  | some _ => right; simp [evalUuidAnnFilter, TriBool.ofBool]

theorem uuidAnnFilter_inList_empty_is_false (lhs : Option UuidVal) :
    evalUuidAnnFilter lhs (.inList []) = .f := by
  rfl

theorem uuidAnnFilter_inList_only_null_is_false (lhs : Option UuidVal) :
    evalUuidAnnFilter lhs (.inList [none]) = .f := by
  rfl

theorem uuidAnnFilter_inList_mem_sound (u : UuidVal) (vals : List (Option UuidVal))
    (hMem : some u ∈ vals) :
    evalUuidAnnFilter (some u) (.inList vals) = .t := by
  unfold evalUuidAnnFilter evalUuidInList
  have hInFiltered : u ∈ vals.filterMap id := by
    rw [List.mem_filterMap]
    exact ⟨some u, hMem, rfl⟩
  cases hF : vals.filterMap id with
  | nil =>
    rw [hF] at hInFiltered
    cases hInFiltered
  | cons hd tl =>
    rw [hF] at hInFiltered
    have hAny : (hd :: tl).any (fun v => v == u) = true := by
      rw [List.any_eq_true]
      exact ⟨u, hInFiltered, by simp⟩
    simp only [hF, hAny, TriBool.ofBool]

theorem uuidAnnFilter_range_iff_bounds (u lo hi : UuidVal) :
    evalUuidAnnFilter (some u) (.range lo hi) = .t ↔ (lo ≤ u ∧ u ≤ hi) := by
  unfold evalUuidAnnFilter
  by_cases h : lo ≤ u ∧ u ≤ hi
  · simp [h, TriBool.ofBool]
  · simp [h, TriBool.ofBool]

theorem prepDatetime_useTz_rejects_naive :
    prepDatetimeAllowed true .naive = false ∧
    prepDatetimeAllowed true .aware = true ∧
    prepDatetimeAllowed false .naive = true ∧
    prepDatetimeAllowed false .aware = false := by
  decide

/-! ### Part 3: `FOR UPDATE OF` Lock Soundness on Projected `values()` / `values_list()` -/

theorem resolveForUpdate_values_self_with_base_col_locks_base
    (iter : IterableKind)
    (hVal : isValuesIterable iter = true)
    (extraItems : List SelectItemKind) :
    resolveForUpdate {
      iterable := iter,
      isMti := false,
      forExists := false,
      hasGroupBy := false,
      isDistinct := false,
      hasDistinctOn := false,
      selectRelated := [],
      selectItems := .localBaseCol :: extraItems,
      ofTargets := ["self"],
    } = .ok [none] := by
  cases iter <;> simp_all [isValuesIterable, resolveForUpdate]

theorem resolveForUpdate_values_self_without_base_col_empty_of
    (iter : IterableKind)
    (hVal : isValuesIterable iter = true)
    (relKey : String) :
    resolveForUpdate {
      iterable := iter,
      isMti := false,
      forExists := false,
      hasGroupBy := false,
      isDistinct := false,
      hasDistinctOn := false,
      selectRelated := [],
      selectItems := [.joinedCol relKey],
      ofTargets := ["self"],
    } = .ok [] := by
  cases iter <;> simp_all [isValuesIterable, resolveForUpdate]

theorem resolveForUpdate_values_invalid_of_raises_field_error
    (iter : IterableKind)
    (hVal : isValuesIterable iter = true)
    (relName : String)
    (hNotSelf : relName ≠ "self") :
    resolveForUpdate {
      iterable := iter,
      isMti := false,
      forExists := false,
      hasGroupBy := false,
      isDistinct := false,
      hasDistinctOn := false,
      selectRelated := [],
      selectItems := [.localBaseCol, .joinedCol relName],
      ofTargets := ["self", relName],
    } = .fieldError [relName] := by
  have hNe : (relName != "self") = true := by
    simp [hNotSelf]
  cases iter <;> simp_all [isValuesIterable, resolveForUpdate]

theorem resolveForUpdate_rejects_distinct_and_group_by (q : ForUpdateQuery)
    (hBad : q.hasGroupBy = true ∨ q.isDistinct = true ∨ q.hasDistinctOn = true) :
    resolveForUpdate q = .fallback := by
  unfold resolveForUpdate
  rcases hBad with h | h | h <;> simp [h]

theorem resolveForUpdate_exists_clears_of (q : ForUpdateQuery)
    (hNoGrp : q.hasGroupBy = false)
    (hNoDist : q.isDistinct = false)
    (hNoDistOn : q.hasDistinctOn = false)
    (hEx : q.forExists = true) :
    resolveForUpdate q = .ok [] := by
  unfold resolveForUpdate
  cases q.ofTargets.isEmpty <;> simp [hNoGrp, hNoDist, hNoDistOn, hEx]

theorem pgOuterJoinLockSafe_base_only_safe_with_left_joins (outerAlias : String) (rest : List String) :
    pgOuterJoinLockSafe (outerAlias :: rest) [none] = true ∧
    pgOuterJoinLockSafe (outerAlias :: rest) [] = false ∧
    pgOuterJoinLockSafe (outerAlias :: rest) [some outerAlias] = false := by
  simp [pgOuterJoinLockSafe]

#print axioms singleFilter_implies_splitFilter
#print axioms splitFilter_strictly_weaker_counterexample
#print axioms splitFilter_comm
#print axioms splitFilter_idempotent
#print axioms split3Filter_decomp
#print axioms splitM2M_strictly_weaker_counterexample
#print axioms splitMvFk_strictly_weaker_counterexample
#print axioms splitWithExclude_sound
#print axioms retireKey_disjoint_from_existing
#print axioms retireCanonical_frees_canonical_root
#print axioms resolveSplitJoinKind_independent
#print axioms resolveSplitJoinKind_both_strict_inner
#print axioms prepUuidValue_valid_hex_matches_uuid
#print axioms prepUuidValue_rejects_invalid_str
#print axioms coalesce_primary_some
#print axioms coalesce_primary_none
#print axioms uuidAnnFilter_exact_null_is_unknown
#print axioms uuidAnnFilter_isnull_bivalent
#print axioms uuidAnnFilter_inList_empty_is_false
#print axioms uuidAnnFilter_inList_only_null_is_false
#print axioms uuidAnnFilter_inList_mem_sound
#print axioms uuidAnnFilter_range_iff_bounds
#print axioms prepDatetime_useTz_rejects_naive
#print axioms resolveForUpdate_values_self_with_base_col_locks_base
#print axioms resolveForUpdate_values_self_without_base_col_empty_of
#print axioms resolveForUpdate_values_invalid_of_raises_field_error
#print axioms resolveForUpdate_rejects_distinct_and_group_by
#print axioms resolveForUpdate_exists_clears_of
#print axioms pgOuterJoinLockSafe_base_only_safe_with_left_joins

end Stochelo.Wave13FallbackCoverage
