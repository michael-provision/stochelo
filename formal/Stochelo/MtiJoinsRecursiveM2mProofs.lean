import Stochelo.MtiJoinsRecursiveM2m

namespace Stochelo.MtiJoinsRecursiveM2m

/-!
# MTI Target Joins & Recursive M2M Proofs (`MtiJoinsRecursiveM2mProofs.lean`)

22 machine-checked theorems covering MTI target joins, recursive M2M, and fallback-reason invariants (complete proofs,
standard axioms only):
1.  `selfM2m_through_and_target_keys_distinct`
2.  `selfM2m_chained_target_keys_distinct`
3.  `selfM2m_chained_through_keys_distinct`
4.  `selfM2m_forward_reverse_cols_swap`
5.  `selfM2m_distinct_from_to_yields_distinct_mv_sigs`
6.  `selfM2m_reverse_is_relational_transpose`
7.  `selfM2m_symmetrical_closure_matches_both_directions`
8.  `mti_ancestor_edges_all_left_when_path_left`
9.  `mti_ancestor_edges_all_inner_when_path_inner`
10. `mti_ptr_key_distinct_from_target`
11. `mti_ptr_key_injective_on_depth`
12. `resolveMtiJoinKey_local_preserves_target`
13. `resolveMtiJoinKey_ancestor_maps_to_ptr`
14. `mti_multi_parent_rejected`
15. `mti_left_outer_preserves_null_fk_row`
16. `mti_left_then_inner_drops_null_fk_row`
17. `mti_inner_then_inner_equiv_when_parent_exists`
18. `mti_left_then_left_equiv_when_parent_exists`
19. `clone_preserves_specific_fallback_reason`
20. `init_from_tagged_query_preserves_specific_reason`
21. `clone_recovers_clean_direct_query_for_base_and_subclass`
22. `clone_preserves_direct_query_access_when_unrecoverable`
-/

/-! ### Part 1: Self-Referential & Symmetrical M2M Proofs -/

private theorem string_append_nonempty_ne (a b : String) (hb : b.length > 0) :
    a ++ b ≠ a := by
  intro h
  have hlen : (a ++ b).length = a.length := congrArg String.length h
  rw [String.length_append] at hlen
  omega

theorem selfM2m_through_and_target_keys_distinct (baseKey : Option String) (seg : String) :
    throughJoinKey baseKey seg ≠ targetJoinKey baseKey seg := by
  unfold throughJoinKey targetJoinKey
  exact string_append_nonempty_ne (joinPathKey baseKey seg) "__through" (by decide)

theorem selfM2m_chained_target_keys_distinct (baseKey : Option String) (seg1 seg2 : String) :
    targetJoinKey (some (targetJoinKey baseKey seg1)) seg2 ≠ targetJoinKey baseKey seg1 := by
  simp only [targetJoinKey, joinPathKey]
  intro h
  have hlen := congrArg String.length h
  simp only [String.length_append] at hlen
  have h2 : ("__").length = 2 := by decide
  omega

theorem selfM2m_chained_through_keys_distinct (baseKey : Option String) (seg1 seg2 : String) :
    throughJoinKey (some (targetJoinKey baseKey seg1)) seg2 ≠ throughJoinKey baseKey seg1 := by
  unfold throughJoinKey targetJoinKey joinPathKey
  intro h
  have hlen := congrArg String.length h
  simp only [String.length_append] at hlen
  have h2 : ("__").length = 2 := by decide
  omega

theorem selfM2m_forward_reverse_cols_swap (spec : SelfM2mSpec) :
    selfM2mJoinCols .reverse spec = (selfM2mJoinCols .forward spec).swap := by
  rfl

theorem selfM2m_distinct_from_to_yields_distinct_mv_sigs
    (spec : SelfM2mSpec)
    (baseKey : Option String)
    (fwdSeg revSeg : String)
    (hDistinctCols : spec.fromCol ≠ spec.toCol) :
    selfM2mThroughMvSig .forward spec baseKey fwdSeg ≠
      selfM2mThroughMvSig .reverse spec baseKey revSeg := by
  intro hEq
  have hRight :
      (selfM2mThroughMvSig .forward spec baseKey fwdSeg).rightCol =
        (selfM2mThroughMvSig .reverse spec baseKey revSeg).rightCol :=
    congrArg MvJoinSig.rightCol hEq
  simp [selfM2mThroughMvSig, selfM2mJoinCols] at hRight
  exact hDistinctCols hRight

theorem selfM2m_reverse_is_relational_transpose (links : List (Nat × Nat)) (src : Nat) :
    relatedTargets .reverse links src = relatedTargets .forward (links.map Prod.swap) src := by
  rfl

theorem selfM2m_symmetrical_closure_matches_both_directions
    (links : List (Nat × Nat))
    (hSym : ∀ a b, (a, b) ∈ links ↔ (b, a) ∈ links)
    (src dst : Nat) :
    dst ∈ relatedTargets .forward links src ↔ dst ∈ relatedTargets .reverse links src := by
  unfold relatedTargets evalSelfM2mPairs
  simp only [List.mem_filterMap, List.mem_map, Prod.exists]
  constructor
  · rintro ⟨a, b, hMem, hCond⟩
    by_cases ha : a = src
    · subst ha
      simp only [beq_self_eq_true, ite_true, Option.some.injEq] at hCond
      subst hCond
      refine ⟨a, b, ⟨b, a, (hSym a b).mp hMem, rfl⟩, ?_⟩
      simp
    · have hFalse : (a == src) = false := beq_false_of_ne ha
      simp [hFalse] at hCond
  · rintro ⟨a, b, ⟨x, y, hMem, hSwap⟩, hCond⟩
    cases hSwap
    by_cases hy : y = src
    · subst hy
      simp only [beq_self_eq_true, ite_true, Option.some.injEq] at hCond
      subst hCond
      refine ⟨y, x, (hSym y x).mpr hMem, ?_⟩
      simp
    · have hFalse : (y == src) = false := beq_false_of_ne hy
      simp [hFalse] at hCond

/-! ### Part 2: Linear MTI Target Joins (Monotonicity & Relational Equivalence) -/

private theorem appendMtiAncestorEdgesAux_kind
    (targetKey : String)
    (pathLeft : Bool)
    (prevKey : String)
    (parents : List MtiParentLink) :
    ∀ e ∈ appendMtiAncestorEdgesAux targetKey pathLeft prevKey parents,
      e.kind = (if pathLeft then JoinKind.leftOuter else JoinKind.inner) ∧
        e.isMtiParent = true := by
  induction parents generalizing prevKey with
  | nil =>
    intro e he
    cases he
  | cons p rest ih =>
    intro e he
    simp only [appendMtiAncestorEdgesAux, List.mem_cons] at he
    cases he with
    | inl hHead =>
      subst hHead
      exact ⟨rfl, rfl⟩
    | inr hTail =>
      exact ih (mtiPtrKey targetKey p.depth) e hTail

theorem mti_ancestor_edges_all_left_when_path_left
    (targetKey : String)
    (parents : List MtiParentLink) :
    ∀ e ∈ appendMtiAncestorEdges targetKey true parents,
      e.kind = JoinKind.leftOuter ∧ e.isMtiParent = true := by
  simpa [appendMtiAncestorEdges] using
    appendMtiAncestorEdgesAux_kind targetKey true targetKey parents

theorem mti_ancestor_edges_all_inner_when_path_inner
    (targetKey : String)
    (parents : List MtiParentLink) :
    ∀ e ∈ appendMtiAncestorEdges targetKey false parents,
      e.kind = JoinKind.inner ∧ e.isMtiParent = true := by
  simpa [appendMtiAncestorEdges] using
    appendMtiAncestorEdgesAux_kind targetKey false targetKey parents

theorem mti_ptr_key_distinct_from_target (targetKey : String) (depth : Nat) :
    mtiPtrKey targetKey depth ≠ targetKey := by
  unfold mtiPtrKey
  have hAssoc : targetKey ++ "__ptr_" ++ toString depth = targetKey ++ ("__ptr_" ++ toString depth) := by
    rw [String.append_assoc]
  rw [hAssoc]
  apply string_append_nonempty_ne
  rw [String.length_append]
  have h6 : ("__ptr_").length = 6 := by decide
  omega

private theorem digitChar_injective {a b : Nat} (ha : a < 10) (hb : b < 10)
    (h : Nat.digitChar a = Nat.digitChar b) : a = b := by
  have : ∀ x < 10, ∀ y < 10, Nat.digitChar x = Nat.digitChar y → x = y := by decide
  exact this a ha b hb h

private theorem toDigitsCore_acc_inv :
    ∀ (fuel n : Nat) (acc : List Char),
      fuel > n →
      (Nat.toDigitsCore 10 fuel n acc).foldl
          (fun v c => v * 10 + (c.toNat - '0'.toNat)) 0 =
        acc.foldl
          (fun v c => v * 10 + (c.toNat - '0'.toNat)) n := by
  intro fuel
  induction fuel with
  | zero =>
    intro n acc hlt
    omega
  | succ f ih =>
    intro n acc hlt
    unfold Nat.toDigitsCore
    have hlt10 : ∀ d < 10, (Nat.digitChar d).toNat - '0'.toNat = d := by decide
    by_cases hDiv : n / 10 = 0
    · simp only [hDiv, ↓reduceIte, List.foldl_cons]
      have hMod : n % 10 = n := Nat.mod_eq_of_lt (by omega)
      have hn10 : n < 10 := by omega
      rw [hMod, hlt10 n hn10]
      simp
    · simp only [hDiv, ↓reduceIte]
      have hLtNext : f > n / 10 := by omega
      rw [ih (n / 10) (Nat.digitChar (n % 10) :: acc) hLtNext]
      simp only [List.foldl_cons]
      have hMod10 : n % 10 < 10 := Nat.mod_lt n (by decide)
      rw [hlt10 (n % 10) hMod10]
      have hDivMod : n / 10 * 10 + n % 10 = n := by omega
      rw [hDivMod]

private theorem toString_nat_injective_aux : ∀ {n m : Nat}, toString n = toString m → n = m := by
  intro n m h
  have hList : (toString n).toList = (toString m).toList := congrArg String.toList h
  have hDecode : ∀ k : Nat,
      (toString k).toList.foldl (fun v c => v * 10 + (c.toNat - '0'.toNat)) 0 = k := by
    intro k
    have hEq : (toString k).toList = Nat.toDigitsCore 10 (k + 1) k [] := by
      change (Nat.repr k).toList = Nat.toDigitsCore 10 (k + 1) k []
      unfold Nat.repr Nat.toDigits
      rw [String.toList_ofList]
    rw [hEq, toDigitsCore_acc_inv (k + 1) k [] (by omega)]
    rfl
  rw [← hDecode n, ← hDecode m, hList]

theorem mti_ptr_key_injective_on_depth (targetKey : String) (d1 d2 : Nat)
    (hEq : mtiPtrKey targetKey d1 = mtiPtrKey targetKey d2) : d1 = d2 := by
  unfold mtiPtrKey at hEq
  have hList : (targetKey ++ "__ptr_" ++ toString d1).toList =
      (targetKey ++ "__ptr_" ++ toString d2).toList :=
    congrArg String.toList hEq
  simp only [String.toList_append] at hList
  have hSuffixList : (toString d1).toList = (toString d2).toList :=
    List.append_cancel_left hList
  have hSuffixStr : toString d1 = toString d2 := by
    have h1 := String.ofList_toList (s := toString d1)
    have h2 := String.ofList_toList (s := toString d2)
    rw [← h1, ← h2, hSuffixList]
  exact toString_nat_injective_aux hSuffixStr

theorem resolveMtiJoinKey_local_preserves_target (targetKey : String) :
    resolveMtiJoinKey (some targetKey) none = some targetKey := by
  rfl

theorem resolveMtiJoinKey_ancestor_maps_to_ptr (targetKey : String) (d : Nat) :
    resolveMtiJoinKey (some targetKey) (some ("__mti_" ++ toString d)) =
      some (mtiPtrKey targetKey d) := by
  simp only [resolveMtiJoinKey, mtiPtrKey, stripMtiPrefix, String.toList_append]
  have hPrefix : ("__mti_").toList = ['_', '_', 'm', 't', 'i', '_'] := by decide
  rw [hPrefix]
  simp only [List.cons_append, List.nil_append]
  rw [String.ofList_toList]

theorem mti_multi_parent_rejected (parentCount : Nat) (hMulti : parentCount > 1)
    (hasLinearChain joinColIsLocal : Bool) :
    canJoinLinearMti true parentCount hasLinearChain joinColIsLocal = false := by
  unfold canJoinLinearMti
  have hNe : (parentCount == 1) = false := by
    simp
    omega
  simp [hNe]

theorem mti_left_outer_preserves_null_fk_row
    (baseId : Nat)
    (children : List ChildRow)
    (parents : List ParentRow) :
    evalTwoHopMtiJoin .leftOuter .leftOuter { id := baseId, fkVal := none } children parents =
      [{ baseId := baseId, childAttr := none, parentAttr := none }] := by
  simp [evalTwoHopMtiJoin, joinChildStep, joinParentStep]

theorem mti_left_then_inner_drops_null_fk_row
    (baseId : Nat)
    (children : List ChildRow)
    (parents : List ParentRow) :
    evalTwoHopMtiJoin .leftOuter .inner { id := baseId, fkVal := none } children parents = [] := by
  simp [evalTwoHopMtiJoin, joinChildStep, joinParentStep]

private theorem filter_map_const_true {α β : Type} (xs : List α) (f : α → β) (p : β → Bool)
    (hAll : ∀ x ∈ xs, p (f x) = true) :
    (xs.map f).filter p = xs.map f := by
  induction xs with
  | nil => rfl
  | cons x rest ih =>
    simp [hAll x (List.Mem.head rest), ih (fun y hy => hAll y (List.Mem.tail x hy))]

private theorem filter_map_const_false {α β : Type} (xs : List α) (f : α → β) (p : β → Bool)
    (hNone : ∀ x ∈ xs, p (f x) = false) :
    (xs.map f).filter p = [] := by
  induction xs with
  | nil => rfl
  | cons x rest ih =>
    simp [hNone x (List.Mem.head rest), ih (fun y hy => hNone y (List.Mem.tail x hy))]

private theorem flatMap_filter_eq_filter_flatMap
    (fk : Nat)
    (children : List ChildRow)
    (parents : List ParentRow) :
    (children.filter fun c => c.ptrId == fk).flatMap
        (fun c => (parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr)) =
      (materializeLinearMtiRows children parents).filter fun (pid, _, _) => pid == fk := by
  unfold materializeLinearMtiRows
  induction children with
  | nil => rfl
  | cons c rest ih =>
    simp only [List.filter_cons, List.flatMap_cons, List.filter_append]
    by_cases hc : (c.ptrId == fk) = true
    · simp only [hc, ite_true, List.flatMap_cons]
      have hHead :
          ((parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr)).filter
              (fun x : Nat × Nat × Nat => x.1 == fk) =
            (parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr) :=
        filter_map_const_true _ _ _ (fun _ _ => hc)
      rw [hHead, ih]
    · have hcF : (c.ptrId == fk) = false := Bool.eq_false_iff.mpr hc
      simp only [hcF, Bool.false_eq_true, ite_false]
      have hHead :
          ((parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr)).filter
              (fun x : Nat × Nat × Nat => x.1 == fk) = [] :=
        filter_map_const_false _ _ _ (fun _ _ => hcF)
      rw [hHead, List.nil_append, ih]

private theorem joinParentStep_inner_eq_map_when_parent_exists
    (b : BaseRow)
    (k2 : JoinKind)
    (c : ChildRow)
    (parents : List ParentRow)
    (hParent : (parents.filter fun p => p.id == c.ptrId) ≠ []) :
    joinParentStep k2 (b, some c) parents =
      (parents.filter fun p => p.id == c.ptrId).map fun p =>
        { baseId := b.id, childAttr := some c.childAttr, parentAttr := some p.parentAttr } := by
  unfold joinParentStep
  dsimp only
  cases hFilt : parents.filter (fun p => p.id == c.ptrId) with
  | nil => exact absurd hFilt hParent
  | cons p ps => rfl

private theorem flatMap_joinParentStep_eq_flattened_nonempty
    (b : BaseRow)
    (k2 : JoinKind)
    (cs : List ChildRow)
    (parents : List ParentRow)
    (hRefInt : ∀ c ∈ cs, (parents.filter fun p => p.id == c.ptrId) ≠ []) :
    (cs.map fun c => (b, some c)).flatMap (fun bc => joinParentStep k2 bc parents) =
      (cs.flatMap fun c =>
        (parents.filter fun p => p.id == c.ptrId).map fun p => (c.ptrId, c.childAttr, p.parentAttr)).map
        fun (_, ca, pa) => { baseId := b.id, childAttr := some ca, parentAttr := some pa } := by
  induction cs with
  | nil => rfl
  | cons c rest ih =>
    simp only [List.map_cons, List.flatMap_cons, List.map_append, List.map_map]
    rw [joinParentStep_inner_eq_map_when_parent_exists b k2 c parents (hRefInt c (List.Mem.head rest))]
    rw [ih (fun x hx => hRefInt x (List.Mem.tail c hx))]
    rfl

private theorem flatMap_nonempty_of_cons_nonempty
    {α β : Type} (x : α) (xs : List α) (f : α → List β) (hx : f x ≠ []) :
    ((x :: xs).flatMap f) ≠ [] := by
  simp only [List.flatMap_cons]
  intro hNil
  exact hx (List.append_eq_nil_iff.mp hNil).1

theorem mti_inner_then_inner_equiv_when_parent_exists
    (b : BaseRow)
    (children : List ChildRow)
    (parents : List ParentRow)
    (hRefInt : ∀ c ∈ children, (parents.filter fun p => p.id == c.ptrId) ≠ []) :
    evalTwoHopMtiJoin .inner .inner b children parents =
      evalFlattenedMtiJoin .inner b children parents := by
  simp only [evalTwoHopMtiJoin, evalFlattenedMtiJoin, joinChildStep]
  cases hFk : b.fkVal with
  | none =>
    simp
  | some fk =>
    simp only
    rw [← flatMap_filter_eq_filter_flatMap fk children parents]
    cases hMatch : children.filter (fun c => c.ptrId == fk) with
    | nil =>
      simp
    | cons c rest =>
      have hAll : ∀ x ∈ (c :: rest), (parents.filter fun p => p.id == x.ptrId) ≠ [] := by
        intro x hx
        have hIn : x ∈ children.filter (fun y => y.ptrId == fk) := hMatch ▸ hx
        exact hRefInt x (List.mem_filter.mp hIn).1
      have hNonEmpty :
          ((c :: rest).flatMap fun x =>
            (parents.filter fun p => p.id == x.ptrId).map fun p => (x.ptrId, x.childAttr, p.parentAttr)) ≠ [] := by
        apply flatMap_nonempty_of_cons_nonempty
        intro hMapNil
        exact hAll c (List.Mem.head rest) (List.map_eq_nil_iff.mp hMapNil)
      have hLhs := flatMap_joinParentStep_eq_flattened_nonempty b .inner (c :: rest) parents hAll
      rw [hLhs]
      cases hFlat :
          ((c :: rest).flatMap fun x =>
            (parents.filter fun p => p.id == x.ptrId).map fun p => (x.ptrId, x.childAttr, p.parentAttr)) with
      | nil => exact absurd hFlat hNonEmpty
      | cons r rs => rfl

theorem mti_left_then_left_equiv_when_parent_exists
    (b : BaseRow)
    (children : List ChildRow)
    (parents : List ParentRow)
    (hRefInt : ∀ c ∈ children, (parents.filter fun p => p.id == c.ptrId) ≠ []) :
    evalTwoHopMtiJoin .leftOuter .leftOuter b children parents =
      evalFlattenedMtiJoin .leftOuter b children parents := by
  simp only [evalTwoHopMtiJoin, evalFlattenedMtiJoin, joinChildStep]
  cases hFk : b.fkVal with
  | none =>
    simp [joinParentStep]
  | some fk =>
    simp only
    rw [← flatMap_filter_eq_filter_flatMap fk children parents]
    cases hMatch : children.filter (fun c => c.ptrId == fk) with
    | nil =>
      simp [joinParentStep]
    | cons c rest =>
      have hAll : ∀ x ∈ (c :: rest), (parents.filter fun p => p.id == x.ptrId) ≠ [] := by
        intro x hx
        have hIn : x ∈ children.filter (fun y => y.ptrId == fk) := hMatch ▸ hx
        exact hRefInt x (List.mem_filter.mp hIn).1
      have hNonEmpty :
          ((c :: rest).flatMap fun x =>
            (parents.filter fun p => p.id == x.ptrId).map fun p => (x.ptrId, x.childAttr, p.parentAttr)) ≠ [] := by
        apply flatMap_nonempty_of_cons_nonempty
        intro hMapNil
        exact hAll c (List.Mem.head rest) (List.map_eq_nil_iff.mp hMapNil)
      have hLhs := flatMap_joinParentStep_eq_flattened_nonempty b .leftOuter (c :: rest) parents hAll
      rw [hLhs]
      cases hFlat :
          ((c :: rest).flatMap fun x =>
            (parents.filter fun p => p.id == x.ptrId).map fun p => (x.ptrId, x.childAttr, p.parentAttr)) with
      | nil => exact absurd hFlat hNonEmpty
      | cons r rs => rfl

/-! ### Part 3: Fallback-Reason Preservation & Subclass Recovery Proofs -/

theorem clone_preserves_specific_fallback_reason
    (qs : QsState)
    (tag : String)
    (hFallback : qs.hasNativePlan = false)
    (hReason : qs.fallbackReason = .specific tag) :
    (patchedClone qs).hasNativePlan = false ∧
      (patchedClone qs).fallbackReason = .specific tag := by
  unfold patchedClone
  rw [hFallback, hReason]
  cases qs.query with
  | none => simp
  | some q => simp [allowCloneRecovery, patchedInitFromQuery]

theorem init_from_tagged_query_preserves_specific_reason
    (qs : QsState)
    (tag : String)
    (hNoExisting : qs.fallbackReason = .none)
    (isCustom : Bool) :
    ∃ q, (materializeQuery qs (.specific tag)).query = some q ∧
      (patchedInitFromQuery q isCustom).fallbackReason = .specific tag := by
  refine ⟨{ clean := true, taggedReason := .specific tag }, ?_, ?_⟩
  · simp [materializeQuery, hNoExisting]
  · simp [patchedInitFromQuery]

theorem clone_recovers_clean_direct_query_for_base_and_subclass
    (q : QueryState)
    (isCustom : Bool)
    (r : FallbackReason)
    (hClean : q.clean = true)
    (hReason : r = .none ∨ r = .directQueryAccess) :
    let qs : QsState :=
      { hasNativePlan := false
        query := some q
        fallbackReason := r
        isCustomSubclass := isCustom }
    (patchedClone qs).hasNativePlan = true ∧
      (patchedClone qs).query = none ∧
      (patchedClone qs).fallbackReason = .none ∧
      (patchedClone qs).isCustomSubclass = isCustom := by
  cases hReason with
  | inl hr =>
    subst hr
    simp [patchedClone, allowCloneRecovery, hClean]
  | inr hr =>
    subst hr
    simp [patchedClone, allowCloneRecovery, hClean]

theorem clone_preserves_direct_query_access_when_unrecoverable
    (q : QueryState)
    (isCustom : Bool)
    (hDirty : q.clean = false) :
    let qs : QsState :=
      { hasNativePlan := false
        query := some q
        fallbackReason := .directQueryAccess
        isCustomSubclass := isCustom }
    (patchedClone qs).hasNativePlan = false ∧
      (patchedClone qs).fallbackReason = .directQueryAccess := by
  simp [patchedClone, allowCloneRecovery, hDirty, patchedInitFromQuery]

#print axioms selfM2m_through_and_target_keys_distinct
#print axioms selfM2m_chained_target_keys_distinct
#print axioms selfM2m_chained_through_keys_distinct
#print axioms selfM2m_forward_reverse_cols_swap
#print axioms selfM2m_distinct_from_to_yields_distinct_mv_sigs
#print axioms selfM2m_reverse_is_relational_transpose
#print axioms selfM2m_symmetrical_closure_matches_both_directions
#print axioms mti_ancestor_edges_all_left_when_path_left
#print axioms mti_ancestor_edges_all_inner_when_path_inner
#print axioms mti_ptr_key_distinct_from_target
#print axioms mti_ptr_key_injective_on_depth
#print axioms resolveMtiJoinKey_local_preserves_target
#print axioms resolveMtiJoinKey_ancestor_maps_to_ptr
#print axioms mti_multi_parent_rejected
#print axioms mti_left_outer_preserves_null_fk_row
#print axioms mti_left_then_inner_drops_null_fk_row
#print axioms mti_inner_then_inner_equiv_when_parent_exists
#print axioms mti_left_then_left_equiv_when_parent_exists
#print axioms clone_preserves_specific_fallback_reason
#print axioms init_from_tagged_query_preserves_specific_reason
#print axioms clone_recovers_clean_direct_query_for_base_and_subclass
#print axioms clone_preserves_direct_query_access_when_unrecoverable

end Stochelo.MtiJoinsRecursiveM2m
