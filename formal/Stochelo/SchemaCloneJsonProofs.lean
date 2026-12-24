import Stochelo.SchemaCloneJson

namespace Stochelo

/-!
# Schema, Clone & JSON Validation Proofs (`SchemaCloneJsonProofs.lean`)

26 machine-checked theorems covering schema construction, clone, values, and JSON validation invariants (complete proofs,
standard axioms only):
1.  `rustIsValidJsonValue_equiv_py`
2.  `rustIsValidConstJson_equiv_py`
3.  `rustIsValidJsonValue_rejects_nonfinite_float`
4.  `rustIsValidJsonValue_rejects_forbidden_expr`
5.  `rustIsValidJsonValue_rejects_cycle_list`
6.  `rustIsValidJsonValue_rejects_cycle_dict`
7.  `rustIsValidJsonValue_accepts_dag_shared_ref`
8.  `rustIsValidConstJson_rejects_non_str_dict_key`
9.  `rustIsValidJsonValue_accepts_nonforbidden_subclasses`
10. `snapshotOrdering_self_match`
11. `ordering_mutation_invalidates_cache`
12. `ordering_dep_mutation_invalidates_cache`
13. `getNativeSchemaCached_equiv_fresh`
14. `signalHasListenersFast_equiv_ref`
15. `signalConnect_preserves_coherence_and_invalidates`
16. `signalConnect_global_invalidates_all_models`
17. `signalDisconnect_preserves_coherence_and_restores`
18. `signalReplace_same_len_still_invalidates`
19. `signalFlagDead_bypasses_cache`
20. `initQsFromTemplate_preserves_subclass_extra_attrs`
21. `cloneNativeQs_resets_ephemeral_state`
22. `cloneNativeQs_preserves_subclass_extra_attrs`
23. `cloneNativeQs_isolates_mutable_maps`
24. `fastLocalValuesProj_equiv_ref`
25. `fastLocalValuesProj_disqualified_on_complex_state`
26. `materializeExprFast_equiv_ref`
-/

/-! ### Part 1: Rust JSON Validation Equivalence, Cycles, and Non-Finite Rejection -/

private theorem rustCheckExactKey_false_sound (k : PyJsonObj) :
    (rustCheckExactKey k false = .valid → pyIsValidJsonKey k = true) ∧
    (rustCheckExactKey k false = .invalid → pyIsValidJsonKey k = false) := by
  cases k with
  | pyFloat fin => cases fin <;> simp [rustCheckExactKey, pyIsValidJsonKey]
  | _ => simp [rustCheckExactKey, pyIsValidJsonKey]

mutual
  private theorem rustCheckExact_false_sound (obj : PyJsonObj) (seen : List Nat) :
      (rustCheckExact obj false seen = .valid → pyIsValidJsonValue obj seen = true) ∧
      (rustCheckExact obj false seen = .invalid → pyIsValidJsonValue obj seen = false) := by
    cases obj with
    | pyNone => simp [rustCheckExact, pyIsValidJsonValue]
    | pyBool b => simp [rustCheckExact, pyIsValidJsonValue]
    | pyInt n => simp [rustCheckExact, pyIsValidJsonValue]
    | pyStr s => simp [rustCheckExact, pyIsValidJsonValue]
    | pyFloat fin => cases fin <;> simp [rustCheckExact, pyIsValidJsonValue]
    | pyList vid elems =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidJsonValue, hIn]
      · simpa [rustCheckExact, pyIsValidJsonValue, hIn] using
          rustCheckExactList_false_sound elems (vid :: seen)
    | pyTuple vid elems =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidJsonValue, hIn]
      · simpa [rustCheckExact, pyIsValidJsonValue, hIn] using
          rustCheckExactList_false_sound elems (vid :: seen)
    | pyDict vid entries =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidJsonValue, hIn]
      · simpa [rustCheckExact, pyIsValidJsonValue, hIn] using
          rustCheckExactDict_false_sound entries (vid :: seen)
    | pySubStr _ => simp [rustCheckExact]
    | pySubInt _ => simp [rustCheckExact]
    | pySubFloat _ => simp [rustCheckExact]
    | pySubList _ _ => simp [rustCheckExact]
    | pySubDict _ _ => simp [rustCheckExact]
    | pyForbiddenExpr => simp [rustCheckExact]
    | pyOther => simp [rustCheckExact]
  termination_by sizeOf obj

  private theorem rustCheckExactList_false_sound (elems : List PyJsonObj) (seen : List Nat) :
      (rustCheckExactList elems false seen = .valid → pyIsValidJsonList elems seen = true) ∧
      (rustCheckExactList elems false seen = .invalid → pyIsValidJsonList elems seen = false) := by
    cases elems with
    | nil => simp [rustCheckExactList, pyIsValidJsonList]
    | cons x xs =>
      have ihX := rustCheckExact_false_sound x seen
      have ihXs := rustCheckExactList_false_sound xs seen
      constructor
      · intro h
        simp only [rustCheckExactList] at h
        cases hX : rustCheckExact x false seen with
        | valid =>
          rw [hX] at h
          simp [pyIsValidJsonList, ihX.1 hX, ihXs.1 h]
        | invalid => rw [hX] at h; cases h
        | hasNonExact => rw [hX] at h; cases h
      · intro h
        simp only [rustCheckExactList] at h
        cases hX : rustCheckExact x false seen with
        | valid =>
          rw [hX] at h
          simp [pyIsValidJsonList, ihXs.2 h]
        | invalid =>
          simp [pyIsValidJsonList, ihX.2 hX]
        | hasNonExact => rw [hX] at h; cases h
  termination_by sizeOf elems

  private theorem rustCheckExactDict_false_sound
      (entries : List (PyJsonObj × PyJsonObj)) (seen : List Nat) :
      (rustCheckExactDict entries false seen = .valid → pyIsValidJsonDict entries seen = true) ∧
      (rustCheckExactDict entries false seen = .invalid → pyIsValidJsonDict entries seen = false) := by
    cases entries with
    | nil => simp [rustCheckExactDict, pyIsValidJsonDict]
    | cons kv rest =>
      rcases kv with ⟨k, v⟩
      have hKey := rustCheckExactKey_false_sound k
      have ihV := rustCheckExact_false_sound v seen
      have ihRest := rustCheckExactDict_false_sound rest seen
      constructor
      · intro h
        simp only [rustCheckExactDict] at h
        cases hK : rustCheckExactKey k false with
        | valid =>
          rw [hK] at h
          cases hV : rustCheckExact v false seen with
          | valid =>
            rw [hV] at h
            simp [pyIsValidJsonDict, hKey.1 hK, ihV.1 hV, ihRest.1 h]
          | invalid => rw [hV] at h; cases h
          | hasNonExact => rw [hV] at h; cases h
        | invalid => rw [hK] at h; cases h
        | hasNonExact => rw [hK] at h; cases h
      · intro h
        simp only [rustCheckExactDict] at h
        cases hK : rustCheckExactKey k false with
        | valid =>
          rw [hK] at h
          cases hV : rustCheckExact v false seen with
          | valid =>
            rw [hV] at h
            simp [pyIsValidJsonDict, ihRest.2 h]
          | invalid =>
            simp [pyIsValidJsonDict, ihV.2 hV]
          | hasNonExact => rw [hV] at h; cases h
        | invalid =>
          simp [pyIsValidJsonDict, hKey.2 hK]
        | hasNonExact => rw [hK] at h; cases h
  termination_by sizeOf entries
end

-- Theorem 1: Two-phase Rust `is_valid_json_value` matches Python `_is_valid_json_value` identically.
theorem rustIsValidJsonValue_equiv_py (obj : PyJsonObj) (seen : List Nat) :
    rustIsValidJsonValue obj seen = pyIsValidJsonValue obj seen := by
  have h := rustCheckExact_false_sound obj seen
  unfold rustIsValidJsonValue
  cases hR : rustCheckExact obj false seen with
  | valid => exact (h.1 hR).symm
  | invalid => exact (h.2 hR).symm
  | hasNonExact => rfl

mutual
  private theorem rustCheckExact_true_equiv_const (obj : PyJsonObj) (seen : List Nat) :
      (rustCheckExact obj true seen == .valid) = pyIsValidConstJson obj seen := by
    cases obj with
    | pyNone => simp [rustCheckExact, pyIsValidConstJson]
    | pyBool b => simp [rustCheckExact, pyIsValidConstJson]
    | pyInt n => simp [rustCheckExact, pyIsValidConstJson]
    | pyStr s => simp [rustCheckExact, pyIsValidConstJson]
    | pyFloat fin => cases fin <;> simp [rustCheckExact, pyIsValidConstJson]
    | pyList vid elems =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidConstJson, hIn]
      · simpa [rustCheckExact, pyIsValidConstJson, hIn] using
          rustCheckExactList_true_equiv_const elems (vid :: seen)
    | pyTuple vid elems =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidConstJson, hIn]
      · simpa [rustCheckExact, pyIsValidConstJson, hIn] using
          rustCheckExactList_true_equiv_const elems (vid :: seen)
    | pyDict vid entries =>
      by_cases hIn : vid ∈ seen
      · simp [rustCheckExact, pyIsValidConstJson, hIn]
      · simpa [rustCheckExact, pyIsValidConstJson, hIn] using
          rustCheckExactDict_true_equiv_const entries (vid :: seen)
    | pySubStr _ => simp [rustCheckExact, pyIsValidConstJson]
    | pySubInt _ => simp [rustCheckExact, pyIsValidConstJson]
    | pySubFloat _ => simp [rustCheckExact, pyIsValidConstJson]
    | pySubList _ _ => simp [rustCheckExact, pyIsValidConstJson]
    | pySubDict _ _ => simp [rustCheckExact, pyIsValidConstJson]
    | pyForbiddenExpr => simp [rustCheckExact, pyIsValidConstJson]
    | pyOther => simp [rustCheckExact, pyIsValidConstJson]
  termination_by sizeOf obj

  private theorem rustCheckExactList_true_equiv_const (elems : List PyJsonObj) (seen : List Nat) :
      (rustCheckExactList elems true seen == .valid) = pyIsValidConstList elems seen := by
    cases elems with
    | nil => simp [rustCheckExactList, pyIsValidConstList]
    | cons x xs =>
      have ihX := rustCheckExact_true_equiv_const x seen
      have ihXs := rustCheckExactList_true_equiv_const xs seen
      simp only [rustCheckExactList, pyIsValidConstList]
      cases hX : rustCheckExact x true seen with
      | valid =>
        rw [hX] at ihX
        simp only [beq_self_eq_true] at ihX
        rw [← ihX, Bool.true_and]
        exact ihXs
      | invalid =>
        rw [hX] at ihX
        have hF : pyIsValidConstJson x seen = false := by rw [← ihX]; rfl
        simp [hF]
      | hasNonExact =>
        rw [hX] at ihX
        have hF : pyIsValidConstJson x seen = false := by rw [← ihX]; rfl
        simp [hF]
  termination_by sizeOf elems

  private theorem rustCheckExactDict_true_equiv_const
      (entries : List (PyJsonObj × PyJsonObj)) (seen : List Nat) :
      (rustCheckExactDict entries true seen == .valid) = pyIsValidConstDict entries seen := by
    cases entries with
    | nil => simp [rustCheckExactDict, pyIsValidConstDict]
    | cons kv rest =>
      rcases kv with ⟨k, v⟩
      have ihV := rustCheckExact_true_equiv_const v seen
      have ihRest := rustCheckExactDict_true_equiv_const rest seen
      cases k with
      | pyStr s =>
        simp only [rustCheckExactDict, rustCheckExactKey, pyIsValidConstDict]
        cases hV : rustCheckExact v true seen with
        | valid =>
          rw [hV] at ihV
          simp only [beq_self_eq_true] at ihV
          rw [← ihV, Bool.true_and]
          exact ihRest
        | invalid =>
          rw [hV] at ihV
          have hF : pyIsValidConstJson v seen = false := by rw [← ihV]; rfl
          simp [hF]
        | hasNonExact =>
          rw [hV] at ihV
          have hF : pyIsValidConstJson v seen = false := by rw [← ihV]; rfl
          simp [hF]
      | _ =>
        simp [rustCheckExactDict, rustCheckExactKey, pyIsValidConstDict]
  termination_by sizeOf entries
end

-- Theorem 2: Rust `is_valid_const_json` matches Python `_is_valid_const_json` identically.
theorem rustIsValidConstJson_equiv_py (obj : PyJsonObj) (seen : List Nat) :
    rustIsValidConstJson obj seen = pyIsValidConstJson obj seen :=
  rustCheckExact_true_equiv_const obj seen

-- Theorem 3: Non-finite floats (NaN, +Inf, -Inf) are rejected by both JSON validators.
theorem rustIsValidJsonValue_rejects_nonfinite_float (seen : List Nat) :
    rustIsValidJsonValue (.pyFloat false) seen = false ∧
    rustIsValidConstJson (.pyFloat false) seen = false := by
  simp [rustIsValidJsonValue, rustIsValidConstJson, rustCheckExact]

-- Theorem 4: Forbidden Django expressions, QuerySets, and DatabaseDefaults are always rejected.
theorem rustIsValidJsonValue_rejects_forbidden_expr (seen : List Nat) :
    rustIsValidJsonValue .pyForbiddenExpr seen = false ∧
    rustIsValidConstJson .pyForbiddenExpr seen = false := by
  simp [rustIsValidJsonValue, rustIsValidConstJson, rustCheckExact, pyIsValidJsonValue]

-- Theorem 5: Cyclic lists (ancestor `vid ∈ seen`) are safely rejected without divergence.
theorem rustIsValidJsonValue_rejects_cycle_list
    (vid : Nat) (elems : List PyJsonObj) (seen : List Nat) (hIn : vid ∈ seen) :
    rustIsValidJsonValue (.pyList vid elems) seen = false ∧
    rustIsValidConstJson (.pyList vid elems) seen = false := by
  simp [rustIsValidJsonValue, rustIsValidConstJson, rustCheckExact, hIn]

-- Theorem 6: Cyclic dicts (ancestor `vid ∈ seen`) are safely rejected without divergence.
theorem rustIsValidJsonValue_rejects_cycle_dict
    (vid : Nat) (entries : List (PyJsonObj × PyJsonObj)) (seen : List Nat) (hIn : vid ∈ seen) :
    rustIsValidJsonValue (.pyDict vid entries) seen = false ∧
    rustIsValidConstJson (.pyDict vid entries) seen = false := by
  simp [rustIsValidJsonValue, rustIsValidConstJson, rustCheckExact, hIn]

-- Theorem 7: Shared non-cyclic DAG references `[inner, inner]` are accepted after exiting `inner`.
theorem rustIsValidJsonValue_accepts_dag_shared_ref
    (outerId innerId : Nat) (hNe : innerId ≠ outerId) :
    let inner := PyJsonObj.pyList innerId [.pyInt 1, .pyStr "ok"]
    rustIsValidJsonValue (.pyList outerId [inner, inner]) [] = true := by
  simp [rustIsValidJsonValue, rustCheckExact, rustCheckExactList, hNe]

-- Theorem 8: Strict `is_valid_const_json` rejects dicts with non-exact-string keys.
theorem rustIsValidConstJson_rejects_non_str_dict_key
    (vid : Nat) (n : Int) (s : String) :
    rustIsValidConstJson (.pyDict vid [(.pyInt n, .pyStr "v")]) [] = false ∧
    rustIsValidConstJson (.pyDict vid [(.pySubStr s, .pyStr "v")]) [] = false := by
  simp [rustIsValidConstJson, rustCheckExact, rustCheckExactDict, rustCheckExactKey]

-- Theorem 9: Non-forbidden str/int subclasses are accepted by `is_valid_json_value` but rejected by `is_valid_const_json`.
theorem rustIsValidJsonValue_accepts_nonforbidden_subclasses (s : String) (n : Int) :
    rustIsValidJsonValue (.pySubStr s) [] = true ∧
    rustIsValidJsonValue (.pySubInt n) [] = true ∧
    rustIsValidConstJson (.pySubStr s) [] = false ∧
    rustIsValidConstJson (.pySubInt n) [] = false := by
  simp [rustIsValidJsonValue, rustIsValidConstJson, rustCheckExact, pyIsValidJsonValue]

/-! ### Part 2: Zero-Allocation Schema Ordering & Dependency Cache Soundness -/

private theorem orderingMatchesSnap_toSeq_eq
    (cur orig : OrderingVal)
    (hMatch : orderingMatchesSnap cur (snapshotOrdering orig) = true) :
    cur.toSeq = orig.toSeq := by
  cases orig with
  | empty =>
    cases cur with
    | empty => rfl
    | ordList xs =>
      cases xs with
      | nil => rfl
      | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
    | ordTuple xs =>
      cases xs with
      | nil => rfl
      | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
  | ordList ys =>
    cases ys with
    | nil =>
      cases cur with
      | empty => rfl
      | ordList xs =>
        cases xs with
        | nil => rfl
        | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
      | ordTuple xs =>
        cases xs with
        | nil => rfl
        | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
    | cons y ys' =>
      simp only [snapshotOrdering, orderingMatchesSnap, beq_iff_eq] at hMatch
      subst hMatch
      rfl
  | ordTuple ys =>
    cases ys with
    | nil =>
      cases cur with
      | empty => rfl
      | ordList xs =>
        cases xs with
        | nil => rfl
        | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
      | ordTuple xs =>
        cases xs with
        | nil => rfl
        | cons _ _ => simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty] at hMatch
    | cons y ys' =>
      simp only [snapshotOrdering, orderingMatchesSnap, beq_iff_eq] at hMatch
      subst hMatch
      rfl

-- Theorem 10: A snapshot taken from an ordering always matches that ordering.
theorem snapshotOrdering_self_match (o : OrderingVal) :
    orderingMatchesSnap o (snapshotOrdering o) = true := by
  cases o with
  | empty => rfl
  | ordList xs => cases xs <;> simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty]
  | ordTuple xs => cases xs <;> simp [snapshotOrdering, orderingMatchesSnap, OrderingVal.isEmpty]

-- Theorem 11: Mutating a model's ordering to a different sequence invalidates its cache snapshot.
theorem ordering_mutation_invalidates_cache
    (orig mutated : OrderingVal) (hDiff : mutated.toSeq ≠ orig.toSeq) :
    orderingMatchesSnap mutated (snapshotOrdering orig) = false := by
  cases h : orderingMatchesSnap mutated (snapshotOrdering orig) with
  | false => rfl
  | true =>
    exfalso
    exact hDiff (orderingMatchesSnap_toSeq_eq mutated orig h)

-- Theorem 12: Mutating any dependent model's ordering invalidates `orderingDepsValid`.
theorem ordering_dep_mutation_invalidates_cache
    (envOrig envNew : Nat → OrderingVal) (depIds : List Nat) (changedId : Nat)
    (hMem : changedId ∈ depIds)
    (hDiff : (envNew changedId).toSeq ≠ (envOrig changedId).toSeq) :
    orderingDepsValid envNew (depIds.map (fun d => (d, snapshotOrdering (envOrig d)))) = false := by
  cases h : orderingDepsValid envNew (depIds.map (fun d => (d, snapshotOrdering (envOrig d)))) with
  | false => rfl
  | true =>
    exfalso
    simp only [orderingDepsValid, List.all_eq_true, List.mem_map] at h
    have hMatch := h (changedId, snapshotOrdering (envOrig changedId)) ⟨changedId, hMem, rfl⟩
    exact hDiff (orderingMatchesSnap_toSeq_eq (envNew changedId) (envOrig changedId) hMatch)

-- Theorem 13: Cached schema lookup is always equivalent to fresh reconstruction under any env mutation.
theorem getNativeSchemaCached_equiv_fresh
    (envOld envNew : Nat → OrderingVal) (modelId : Nat) (depIds : List Nat) :
    getNativeSchemaCached envNew modelId depIds
      (some (mkSchemaCacheEntry envOld modelId depIds)) =
    buildSchemaFromEnv envNew modelId depIds := by
  unfold getNativeSchemaCached mkSchemaCacheEntry
  dsimp only
  cases hSelf : orderingMatchesSnap (envNew modelId) (snapshotOrdering (envOld modelId)) with
  | false => simp
  | true =>
    cases hDeps : orderingDepsValid envNew
        (depIds.map (fun d => (d, snapshotOrdering (envOld d)))) with
    | false => simp
    | true =>
      simp only [Bool.true_and, ↓reduceIte, buildSchemaFromEnv]
      have hSelfEq := orderingMatchesSnap_toSeq_eq (envNew modelId) (envOld modelId) hSelf
      have hDepsEq :
          depIds.map (fun d => (d, (envOld d).toSeq)) =
          depIds.map (fun d => (d, (envNew d).toSeq)) := by
        apply List.map_congr_left
        intro d hd
        simp only [orderingDepsValid, List.all_eq_true, List.mem_map] at hDeps
        have hm := hDeps (d, snapshotOrdering (envOld d)) ⟨d, hd, rfl⟩
        exact congrArg (d, ·) (orderingMatchesSnap_toSeq_eq (envNew d) (envOld d) hm).symm
      rw [hSelfEq, hDepsEq]

/-! ### Part 3: Signal Cache Invalidation Soundness -/

-- Theorem 14: Fast signal listener check equals Django reference check whenever cache is coherent.
theorem signalHasListenersFast_equiv_ref
    (s : SignalState) (m : Nat) (hCoh : CacheCoherent s) :
    signalHasListenersFast s m = signalHasListenersRef s m := by
  unfold signalHasListenersFast
  cases hEmpty : s.receivers.isEmpty with
  | true =>
    have hNil : s.receivers = [] := by
      cases hR : s.receivers with
      | nil => rfl
      | cons _ _ => rw [hR] at hEmpty; simp at hEmpty
    simp [signalHasListenersRef, hNil]
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    cases hUse : (s.useCaching && !s.deadReceivers) with
    | false => simp
    | true =>
      simp only [↓reduceIte]
      cases hCache : lookupSigCache s.senderCache m with
      | none => rfl
      | some v =>
        cases v with
        | noReceivers => exact (hCoh m hCache).symm
        | hasReceivers => rfl

-- Theorem 15: `signalConnect` clears cache, preserves coherence, and immediately enables listener detection.
theorem signalConnect_preserves_coherence_and_invalidates
    (s : SignalState) (recvId modelId : Nat) :
    CacheCoherent (signalConnect s recvId (some modelId)) ∧
    signalHasListenersFast (signalConnect s recvId (some modelId)) modelId = true := by
  have hCoh : CacheCoherent (signalConnect s recvId (some modelId)) := by
    intro m hLook
    simp [signalConnect, lookupSigCache] at hLook
  refine ⟨hCoh, ?_⟩
  rw [signalHasListenersFast_equiv_ref _ _ hCoh]
  unfold signalConnect signalHasListenersRef
  dsimp only
  by_cases hHas : s.receivers.contains (recvId, some modelId)
  · simp only [hHas, ↓reduceIte, List.any_eq_true]
    have hMem : (recvId, some modelId) ∈ s.receivers := by
      simpa [List.contains_iff_mem] using hHas
    exact ⟨(recvId, some modelId), hMem, by simp [receiverMatches]⟩
  · simp only [hHas, Bool.false_eq_true, ↓reduceIte, List.any_eq_true]
    exact ⟨(recvId, some modelId), by simp, by simp [receiverMatches]⟩

-- Theorem 16: Connecting a global receiver (`sender = none`) invalidates every model immediately.
theorem signalConnect_global_invalidates_all_models
    (s : SignalState) (recvId modelId : Nat) :
    signalHasListenersFast (signalConnect s recvId none) modelId = true := by
  have hCoh : CacheCoherent (signalConnect s recvId none) := by
    intro m hLook
    simp [signalConnect, lookupSigCache] at hLook
  rw [signalHasListenersFast_equiv_ref _ _ hCoh]
  unfold signalConnect signalHasListenersRef
  dsimp only
  by_cases hHas : s.receivers.contains (recvId, none)
  · simp only [hHas, ↓reduceIte, List.any_eq_true]
    have hMem : (recvId, none) ∈ s.receivers := by
      simpa [List.contains_iff_mem] using hHas
    exact ⟨(recvId, none), hMem, by simp [receiverMatches]⟩
  · simp only [hHas, Bool.false_eq_true, ↓reduceIte, List.any_eq_true]
    exact ⟨(recvId, none), by simp, by simp [receiverMatches]⟩

-- Theorem 17: Disconnecting a sole receiver clears cache, preserves coherence, and restores fast path.
theorem signalDisconnect_preserves_coherence_and_restores
    (useCaching dead : Bool) (cache : List (Nat × SigCacheVal)) (recvId modelId : Nat) :
    let s : SignalState :=
      { receivers := [(recvId, some modelId)]
        useCaching := useCaching
        deadReceivers := dead
        senderCache := cache }
    CacheCoherent (signalDisconnect s recvId (some modelId)) ∧
    signalHasListenersFast (signalDisconnect s recvId (some modelId)) modelId = false := by
  refine ⟨?_, ?_⟩
  · intro m hLook
    simp [signalDisconnect, lookupSigCache] at hLook
  · simp [signalDisconnect, signalHasListenersFast]

-- Theorem 18: Swapping a receiver from `otherModel` to `targetModel` (keeping `receivers.length` equal)
-- still invalidates `senderCache` and detects the new listener on `targetModel`.
theorem signalReplace_same_len_still_invalidates
    (useCaching : Bool) (r1 r2 otherModel targetModel : Nat)
    (hNe : targetModel ≠ otherModel) :
    let s0 : SignalState :=
      { receivers := [(r1, some otherModel)]
        useCaching := useCaching
        deadReceivers := false
        senderCache := [(targetModel, .noReceivers)] }
    let s1 := signalDisconnect s0 r1 (some otherModel)
    let s2 := signalConnect s1 r2 (some targetModel)
    s0.receivers.length = s2.receivers.length ∧
    signalHasListenersFast s0 targetModel = false ∧
    signalHasListenersFast s2 targetModel = true := by
  refine ⟨?_, ?_, ?_⟩
  · simp [signalDisconnect, signalConnect]
  · simp only [signalHasListenersFast, List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte]
    cases useCaching with
    | true => simp [lookupSigCache]
    | false =>
      have hNeB : (otherModel == targetModel) = false := by
        simp [beq_eq_false_iff_ne, Ne.symm hNe]
      simp [signalHasListenersRef, receiverMatches, hNeB]
  · exact (signalConnect_preserves_coherence_and_invalidates _ r2 targetModel).2

-- Theorem 19: Setting `_dead_receivers = true` always bypasses `senderCache` and consults reference.
theorem signalFlagDead_bypasses_cache (s : SignalState) (m : Nat) :
    signalHasListenersFast (signalFlagDead s) m = signalHasListenersRef (signalFlagDead s) m := by
  unfold signalHasListenersFast signalFlagDead
  dsimp only
  cases hEmpty : s.receivers.isEmpty with
  | true =>
    have hNil : s.receivers = [] := by
      cases hR : s.receivers with
      | nil => rfl
      | cons _ _ => rw [hR] at hEmpty; simp at hEmpty
    simp [signalHasListenersRef, hNil]
  | false =>
    simp

/-! ### Part 4: QuerySet Template Init & Clone State Isolation -/

-- Theorem 20: Template-based `QuerySet` initialization preserves custom subclass attributes.
theorem initQsFromTemplate_preserves_subclass_extra_attrs
    (modelId basePlanId : Nat) (usingDb : Option String) (extra : List (String × Nat)) :
    let qs := initQsFromTemplate modelId basePlanId usingDb extra
    qs.extraAttrs = extra ∧ qs.nativePlanId = basePlanId ∧ qs.dbAlias = usingDb := by
  simp [initQsFromTemplate]

-- Theorem 21: Cloning a native QuerySet resets all ephemeral execution/fallback caches.
theorem cloneNativeQs_resets_ephemeral_state
    (src : W12CloneQsState) (nextPlanId nextOpsLen : Nat) :
    let c := cloneNativeQs src nextPlanId nextOpsLen
    c.resultCache = none ∧
    c.djangoQuery = none ∧
    c.prefetchDone = false ∧
    c.deferNextFilter = false ∧
    c.deferredFilter = none ∧
    c.fallbackReason = none ∧
    c.nativePlanId = nextPlanId ∧
    c.nativeOpsLen = nextOpsLen := by
  simp [cloneNativeQs]

-- Theorem 22: Cloning a native QuerySet preserves all subclass extra attributes identically.
theorem cloneNativeQs_preserves_subclass_extra_attrs
    (src : W12CloneQsState) (nextPlanId nextOpsLen : Nat) :
    (cloneNativeQs src nextPlanId nextOpsLen).extraAttrs = src.extraAttrs := by
  simp [cloneNativeQs]

-- Theorem 23: Updating maps on a cloned QuerySet leaves the source QuerySet maps unchanged.
theorem cloneNativeQs_isolates_mutable_maps
    (src : W12CloneQsState) (nextPlanId nextOpsLen : Nat) (newJoin : String) :
    let c := cloneNativeQs src nextPlanId nextOpsLen
    let cMut := { c with maps := { c.maps with joins := newJoin :: c.maps.joins } }
    src.maps.joins = c.maps.joins ∧ cMut.maps.joins = newJoin :: src.maps.joins := by
  simp [cloneNativeQs]

/-! ### Part 5: Local Values Projection & Leaf Expression Materialization Equivalence -/

-- Theorem 24: Whenever local-concrete-fields `values`/`values_list` fast path succeeds,
-- it produces the exact same projection as the full `buildSelectFieldsRef`.
theorem fastLocalValuesProj_equiv_ref
    (ctx : ValuesQueryCtx) (req : List String) (proj : List (String × String))
    (hFast : fastLocalValuesProj ctx req = some proj) :
    buildSelectFieldsRef ctx req = some proj := by
  unfold fastLocalValuesProj at hFast
  unfold buildSelectFieldsRef
  cases hMti : ctx.isMti <;>
  cases hAnn : ctx.hasAnnotations <;>
  cases hFr : ctx.hasFilteredRels <;>
  cases hOut : ctx.hasOuterRef <;>
  cases hAgg : ctx.hasAggAnnotations <;>
  cases hGb : ctx.hasGroupBy <;>
  simp_all

-- Theorem 25: Annotations, filtered relations, outer refs, aggregates, GROUP BY, or MTI
-- disqualify the local-concrete-fields fast path so the full builder runs.
theorem fastLocalValuesProj_disqualified_on_complex_state
    (ctx : ValuesQueryCtx) (req : List String)
    (hComplex :
      ctx.isMti = true ∨ ctx.hasAnnotations = true ∨ ctx.hasFilteredRels = true ∨
      ctx.hasOuterRef = true ∨ ctx.hasAggAnnotations = true ∨ ctx.hasGroupBy = true) :
    fastLocalValuesProj ctx req = none := by
  unfold fastLocalValuesProj
  rcases hComplex with h | h | h | h | h | h <;> simp [h]

mutual
  private theorem materializeExprFast_equiv_ref_aux (e : SimpleExpr) :
      materializeExprFast e = materializeExprRef e := by
    cases e with
    | leafF s => simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf]
    | leafValue v => simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf]
    | leafCol c => simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf]
    | leafStar => simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf]
    | qInGen items mat =>
      cases mat <;> simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf]
    | aggExpr flt srcs =>
      cases flt with
      | none =>
        cases srcs with
        | nil =>
          simp [materializeExprFast, materializeExprRef, materializeExprListRef, SimpleExpr.isLeaf]
        | cons s rest =>
          cases rest with
          | nil =>
            have ihS := materializeExprFast_equiv_ref_aux s
            cases hLeaf : s.isLeaf with
            | true =>
              cases s with
              | leafF _ | leafValue _ | leafCol _ | leafStar =>
                simp [materializeExprFast, materializeExprRef, materializeExprListRef, SimpleExpr.isLeaf]
              | qInGen _ _ | aggExpr _ _ | combined _ _ =>
                simp [SimpleExpr.isLeaf] at hLeaf
            | false =>
              simp [materializeExprFast, materializeExprRef, materializeExprListRef, hLeaf, ihS]
              cases s with
              | leafF _ | leafValue _ | leafCol _ | leafStar => simp [SimpleExpr.isLeaf] at hLeaf
              | qInGen _ _ | aggExpr _ _ | combined _ _ => simp [SimpleExpr.isLeaf]
          | cons s2 rest2 =>
            have ihL := materializeExprListFast_equiv_ref_aux (s :: s2 :: rest2)
            simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf, ihL]
      | some f =>
        have ihF := materializeExprFast_equiv_ref_aux f
        have ihS := materializeExprListFast_equiv_ref_aux srcs
        simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf, ihF, ihS]
    | combined l r =>
      have ihL := materializeExprFast_equiv_ref_aux l
      have ihR := materializeExprFast_equiv_ref_aux r
      simp [materializeExprFast, materializeExprRef, SimpleExpr.isLeaf, ihL, ihR]
  termination_by sizeOf e

  private theorem materializeExprListFast_equiv_ref_aux (es : List SimpleExpr) :
      materializeExprListFast es = materializeExprListRef es := by
    cases es with
    | nil => rfl
    | cons x xs =>
      have ihX := materializeExprFast_equiv_ref_aux x
      have ihXs := materializeExprListFast_equiv_ref_aux xs
      cases x with
      | leafF _ | leafValue _ | leafCol _ | leafStar =>
        simp [materializeExprListFast, materializeExprListRef, materializeExprRef,
          SimpleExpr.isLeaf, ihXs]
      | qInGen _ _ | aggExpr _ _ | combined _ _ =>
        simp [materializeExprListFast, materializeExprListRef, SimpleExpr.isLeaf, ihX, ihXs]
  termination_by sizeOf es
end

-- Theorem 26: Fast leaf-short-circuiting `materializeExprFast` equals reference `materializeExprRef`
-- for every expression tree (preserving one-shot generator materialization in `Aggregate.filter`).
theorem materializeExprFast_equiv_ref (e : SimpleExpr) :
    materializeExprFast e = materializeExprRef e :=
  materializeExprFast_equiv_ref_aux e

#print axioms rustIsValidJsonValue_equiv_py
#print axioms rustIsValidConstJson_equiv_py
#print axioms rustIsValidJsonValue_rejects_nonfinite_float
#print axioms rustIsValidJsonValue_rejects_forbidden_expr
#print axioms rustIsValidJsonValue_rejects_cycle_list
#print axioms rustIsValidJsonValue_rejects_cycle_dict
#print axioms rustIsValidJsonValue_accepts_dag_shared_ref
#print axioms rustIsValidConstJson_rejects_non_str_dict_key
#print axioms rustIsValidJsonValue_accepts_nonforbidden_subclasses
#print axioms snapshotOrdering_self_match
#print axioms ordering_mutation_invalidates_cache
#print axioms ordering_dep_mutation_invalidates_cache
#print axioms getNativeSchemaCached_equiv_fresh
#print axioms signalHasListenersFast_equiv_ref
#print axioms signalConnect_preserves_coherence_and_invalidates
#print axioms signalConnect_global_invalidates_all_models
#print axioms signalDisconnect_preserves_coherence_and_restores
#print axioms signalReplace_same_len_still_invalidates
#print axioms signalFlagDead_bypasses_cache
#print axioms initQsFromTemplate_preserves_subclass_extra_attrs
#print axioms cloneNativeQs_resets_ephemeral_state
#print axioms cloneNativeQs_preserves_subclass_extra_attrs
#print axioms cloneNativeQs_isolates_mutable_maps
#print axioms fastLocalValuesProj_equiv_ref
#print axioms fastLocalValuesProj_disqualified_on_complex_state
#print axioms materializeExprFast_equiv_ref

end Stochelo
