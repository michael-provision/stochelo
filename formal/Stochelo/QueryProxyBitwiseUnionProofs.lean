import Stochelo.QueryProxyBitwiseUnion

namespace Stochelo.QueryProxyBitwiseUnion

/-!
# Query Proxy, Bitwise & Union Proofs (`QueryProxyBitwiseUnionProofs.lean`)

35 machine-checked theorems covering query proxy, bitwise operator, and union invariants
(complete proofs, standard axioms only):
1.  `execTracked_eq_evalStock`
2.  `readOnly_preserves_native_and_stock_equiv`
3.  `setattr_invalidates_native_and_routes_to_stock`
4.  `mutator_invalidates_native_and_routes_to_stock`
5.  `inPlaceContainerDrift_caught_by_fingerprint`
6.  `cloneShadow_preserves_native_plan`
7.  `applyShadowOp_preserves_alignment`
8.  `tracked_shadow_end_to_end_soundness`
9.  `combine_or_all_left`
10. `combine_or_all_right`
11. `combine_or_empty_left`
12. `combine_or_empty_right`
13. `combine_and_all_left`
14. `combine_and_all_right`
15. `combine_and_empty_left`
16. `combine_and_empty_right`
17. `combine_xor_empty_left`
18. `combine_xor_empty_right`
19. `combine_xor_all_all`
20. `xor_case_sum_matches_bivalent_xor_all_9_3vl`
21. `naive_3vl_xor_diverges_on_true_unknown`
22. `or_join_promotion_one_sided_is_left_outer`
23. `or_join_promotion_preserves_unmatched_rows`
24. `or_unpromoted_inner_drops_witness`
25. `or_join_both_strict_inner_equiv_left_outer`
26. `and_mv_split_strictly_weaker_counterexample`
27. `in_union_dedup_invariant`
28. `in_union_all_iff_or`
29. `in_union_iff_or`
30. `in_intersect_iff_and`
31. `in_except_iff_diff`
32. `not_in_guarded_null_lhs_always_included`
33. `not_in_guarded_non_null_with_null_rhs_excluded`
34. `not_in_guarded_non_null_no_null_rhs_iff`
35. `in_empty_combinator_always_false_and_negated_true`
-/

/-! ### Part 1: Tracked `.query` Shadow Soundness -/

theorem execTracked_eq_evalStock
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (hAlign : NativeAligned evalNative evalStock qs) :
    execTracked evalNative evalStock qs = evalStock qs.stockFp := by
  rcases hAlign with ⟨hNoSh, hCur, hSnap⟩
  unfold execTracked validateBeforeExec
  cases hSh : qs.shadow with
  | none =>
    simp only
    cases hP : qs.nativePlan with
    | none => rfl
    | some p => exact hNoSh hSh p hP
  | some sh =>
    simp only
    by_cases hOk : sh.attached && (sh.currentFp == sh.snapshotFp)
    · simp only [hOk, ↓reduceIte]
      simp only [Bool.and_eq_true, beq_iff_eq] at hOk
      cases hP : qs.nativePlan with
      | none => rfl
      | some p =>
        simp only
        have hEq1 : evalNative p = evalStock sh.snapshotFp := hSnap sh p hSh hP hOk.1
        have hEq2 : sh.currentFp = qs.stockFp := hCur sh hSh hOk.1
        rw [hEq1, ← hOk.2, hEq2]
    · simp only [hOk, Bool.false_eq_true, ↓reduceIte]

theorem readOnly_preserves_native_and_stock_equiv
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (p : PlanId)
    (hPlan : qs.nativePlan = some p)
    (hAlign : NativeAligned evalNative evalStock qs) :
    let qs' := applyShadowOp qs .readOnly
    qs'.nativePlan = some p ∧
    execTracked evalNative evalStock qs' = evalStock qs'.stockFp := by
  rcases hAlign with ⟨hNoSh, hCur, hSnap⟩
  cases hSh : qs.shadow with
  | none =>
    simp only [applyShadowOp, openTrackedShadow, hSh, hPlan, execTracked, validateBeforeExec,
      beq_self_eq_true, Bool.and_self, ↓reduceIte]
    exact ⟨trivial, hNoSh hSh p hPlan⟩
  | some sh =>
    simp only [applyShadowOp, openTrackedShadow, hSh]
    refine ⟨hPlan, ?_⟩
    exact execTracked_eq_evalStock evalNative evalStock qs ⟨hNoSh, hCur, hSnap⟩

theorem setattr_invalidates_native_and_routes_to_stock
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (newFp : QueryFp) :
    let qs' := applyShadowOp qs (.setattr newFp)
    qs'.nativePlan = none ∧
    execTracked evalNative evalStock qs' = evalStock newFp := by
  simp [applyShadowOp, invalidateShadow, execTracked, validateBeforeExec]

theorem mutator_invalidates_native_and_routes_to_stock
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (newFp : QueryFp) :
    let qs' := applyShadowOp qs (.mutator newFp)
    qs'.nativePlan = none ∧
    execTracked evalNative evalStock qs' = evalStock newFp := by
  simp [applyShadowOp, invalidateShadow, execTracked, validateBeforeExec]

theorem inPlaceContainerDrift_caught_by_fingerprint
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (p : PlanId)
    (newFp : QueryFp)
    (hNoShadow : qs.shadow = none)
    (hPlan : qs.nativePlan = some p)
    (hDrift : newFp ≠ qs.stockFp) :
    let qs' := applyShadowOp qs (.containerMutate newFp)
    (validateBeforeExec qs').nativePlan = none ∧
    execTracked evalNative evalStock qs' = evalStock newFp := by
  have hNeq : (newFp == qs.stockFp) = false := beq_false_of_ne hDrift
  simp [applyShadowOp, openTrackedShadow, hNoShadow, hPlan, validateBeforeExec, execTracked, hNeq]

theorem cloneShadow_preserves_native_plan
    (qs : QuerySetState)
    (p : PlanId)
    (hPlan : qs.nativePlan = some p) :
    (applyShadowOp qs .cloneShadow).nativePlan = some p := by
  cases hSh : qs.shadow <;> simp [applyShadowOp, openTrackedShadow, hSh, hPlan]

private theorem openTrackedShadow_preserves_alignment
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (hAlign : NativeAligned evalNative evalStock qs) :
    NativeAligned evalNative evalStock (openTrackedShadow qs) := by
  rcases hAlign with ⟨hNoSh, hCur, hSnap⟩
  cases hSh : qs.shadow with
  | some sh =>
    simp only [openTrackedShadow, hSh]
    exact ⟨hNoSh, hCur, hSnap⟩
  | none =>
    cases hP : qs.nativePlan with
    | none =>
      simp only [openTrackedShadow, hSh, hP]
      exact ⟨hNoSh, hCur, hSnap⟩
    | some p =>
      simp only [openTrackedShadow, hSh, hP]
      refine ⟨?_, ?_, ?_⟩
      · intro hCont; cases hCont
      · intro sh hEq _
        cases hEq
        rfl
      · intro sh p' hEq hp' _
        cases hEq
        cases hp'
        exact hNoSh hSh p hP

theorem applyShadowOp_preserves_alignment
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (qs : QuerySetState)
    (op : ShadowOp)
    (hAlign : NativeAligned evalNative evalStock qs) :
    NativeAligned evalNative evalStock (applyShadowOp qs op) := by
  have h1 := openTrackedShadow_preserves_alignment evalNative evalStock qs hAlign
  rcases h1 with ⟨hNoSh, hCur, hSnap⟩
  unfold applyShadowOp
  cases op with
  | readOnly => exact ⟨hNoSh, hCur, hSnap⟩
  | cloneShadow => exact ⟨hNoSh, hCur, hSnap⟩
  | setattr newFp =>
    simp only [invalidateShadow, NativeAligned]
    refine ⟨?_, ?_, ?_⟩
    · intro h; cases h
    · intro sh h hAtt; cases h; cases hAtt
    · intro sh p _ h; cases h
  | mutator newFp =>
    simp only [invalidateShadow, NativeAligned]
    refine ⟨?_, ?_, ?_⟩
    · intro h; cases h
    · intro sh h hAtt; cases h; cases hAtt
    · intro sh p _ h; cases h
  | containerMutate newFp =>
    cases hSh : (openTrackedShadow qs).shadow with
    | none =>
      have hNone : (openTrackedShadow qs).nativePlan = none := by
        cases hQ : qs.shadow with
        | some _ => simp [openTrackedShadow, hQ] at hSh
        | none =>
          cases hP : qs.nativePlan with
          | none => simp [openTrackedShadow, hQ, hP]
          | some _ => simp [openTrackedShadow, hQ, hP] at hSh
      simp only [hSh, NativeAligned]
      refine ⟨?_, ?_, ?_⟩
      · intro _ p hp
        rw [hNone] at hp
        cases hp
      · intro sh h; cases h
      · intro sh p h; cases h
    | some sh =>
      simp only [hSh, NativeAligned]
      refine ⟨?_, ?_, ?_⟩
      · intro h; cases h
      · intro sh' hEq _
        cases hEq
        rfl
      · intro sh' p hEq hp hAtt
        cases hEq
        exact hSnap sh p hSh hp hAtt

theorem tracked_shadow_end_to_end_soundness
    (evalNative : PlanId → Nat)
    (evalStock : QueryFp → Nat)
    (ops : List ShadowOp)
    (qs : QuerySetState)
    (hAlign : NativeAligned evalNative evalStock qs) :
    let finalQs := ops.foldl applyShadowOp qs
    execTracked evalNative evalStock finalQs = evalStock finalQs.stockFp := by
  induction ops generalizing qs with
  | nil =>
    exact execTracked_eq_evalStock evalNative evalStock qs hAlign
  | cons op rest ih =>
    simp only [List.foldl_cons]
    exact ih (applyShadowOp qs op) (applyShadowOp_preserves_alignment evalNative evalStock qs op hAlign)

/-! ### Part 2: Bitwise Combinators (`&`, `|`, `^`) and Join Promotion -/

private theorem tribool_or_t_right (v : TriBool) : TriBool.or v .t = .t := by
  cases v <;> rfl

private theorem tribool_or_f_left (v : TriBool) : TriBool.or .f v = v := by
  cases v <;> rfl

private theorem tribool_or_f_right (v : TriBool) : TriBool.or v .f = v := by
  cases v <;> rfl

private theorem tribool_and_t_left (v : TriBool) : TriBool.and .t v = v := by
  cases v <;> rfl

private theorem tribool_and_t_right (v : TriBool) : TriBool.and v .t = v := by
  cases v <;> rfl

private theorem tribool_and_f_right (v : TriBool) : TriBool.and v .f = .f := by
  cases v <;> rfl

private theorem xor_case_f_left (v : TriBool) :
    (v == .t) = (TriBool.ofBool (evalXorCase .f v) == .t) := by
  cases v <;> rfl

private theorem xor_case_f_right (v : TriBool) :
    (v == .t) = (TriBool.ofBool (evalXorCase v .f) == .t) := by
  cases v <;> rfl

theorem combine_or_all_left {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineOr .all f) = TriBool.or (evalBitFilter row .all) (evalBitFilter row f) := by
  cases f <;> rfl

theorem combine_or_all_right {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineOr f .all) = TriBool.or (evalBitFilter row f) (evalBitFilter row .all) := by
  cases f <;> simp only [combineOr, evalBitFilter, tribool_or_t_right]

theorem combine_or_empty_left {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineOr .empty f) = TriBool.or (evalBitFilter row .empty) (evalBitFilter row f) := by
  cases f <;> simp only [combineOr, evalBitFilter, tribool_or_f_left]

theorem combine_or_empty_right {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineOr f .empty) = TriBool.or (evalBitFilter row f) (evalBitFilter row .empty) := by
  cases f <;> simp only [combineOr, evalBitFilter, tribool_or_f_right]

theorem combine_and_all_left {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineAnd .all f) = TriBool.and (evalBitFilter row .all) (evalBitFilter row f) := by
  cases f <;> simp only [combineAnd, evalBitFilter, tribool_and_t_left]

theorem combine_and_all_right {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineAnd f .all) = TriBool.and (evalBitFilter row f) (evalBitFilter row .all) := by
  cases f <;> simp only [combineAnd, evalBitFilter, tribool_and_t_right]

theorem combine_and_empty_left {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineAnd .empty f) = TriBool.and (evalBitFilter row .empty) (evalBitFilter row f) := by
  cases f <;> rfl

theorem combine_and_empty_right {Row : Type} (row : Row) (f : BitFilter Row) :
    evalBitFilter row (combineAnd f .empty) = TriBool.and (evalBitFilter row f) (evalBitFilter row .empty) := by
  cases f <;> simp only [combineAnd, evalBitFilter, tribool_and_f_right]

theorem combine_xor_empty_left {Row : Type} (row : Row) (f : BitFilter Row) :
    (evalBitFilter row (combineXor .empty f) == .t) =
      (evalBitFilter row (.fXor .empty f) == .t) := by
  cases f <;> simp only [combineXor, evalBitFilter] <;> exact xor_case_f_left _

theorem combine_xor_empty_right {Row : Type} (row : Row) (f : BitFilter Row) :
    (evalBitFilter row (combineXor f .empty) == .t) =
      (evalBitFilter row (.fXor f .empty) == .t) := by
  cases f <;> simp only [combineXor, evalBitFilter] <;> exact xor_case_f_right _

theorem combine_xor_all_all {Row : Type} (row : Row) :
    evalBitFilter row (combineXor (.all : BitFilter Row) .all) =
      evalBitFilter row (.fXor .all .all) := by
  rfl

theorem xor_case_sum_matches_bivalent_xor_all_9_3vl (a b : TriBool) :
    evalXorCase a b = true ↔ (a = .t) ≠ (b = .t) := by
  cases a <;> cases b <;> decide

theorem naive_3vl_xor_diverges_on_true_unknown :
    evalXorCase .t .u = true ∧ evalNaive3vlXor .t .u = .u := by
  decide

theorem or_join_promotion_one_sided_is_left_outer :
    promoteOrJoin true false = .leftOuter ∧
    promoteOrJoin false true = .leftOuter ∧
    promoteOrJoin false false = .leftOuter ∧
    promoteOrJoin true true = .inner := by
  decide

theorem or_join_promotion_preserves_unmatched_rows
    (b : BaseRow)
    (children : List ChildRow)
    (childPred : ChildRow → Bool)
    (basePred : BaseRow → Bool)
    (hBase : basePred b = true) :
    evalJoinedOr (promoteOrJoin true false) b children childPred basePred = true := by
  unfold evalJoinedOr promoteOrJoin
  simp only [Bool.and_false, Bool.false_eq_true, ↓reduceIte]
  cases hM : children.filter (fun c => c.parentId == b.id) with
  | nil => exact hBase
  | cons hd tl =>
    simp [List.any_cons, hBase]

theorem or_unpromoted_inner_drops_witness :
    ∃ (b : BaseRow) (children : List ChildRow) (childPred : ChildRow → Bool) (basePred : BaseRow → Bool),
      basePred b = true ∧
      evalJoinedOr .inner b children childPred basePred = false ∧
      evalJoinedOr .leftOuter b children childPred basePred = true := by
  refine ⟨
    { id := 2, flag := true },
    [ { parentId := 1, code := 99 } ],
    (fun c => c.code == 99),
    (fun r => r.flag),
    ?_, ?_, ?_
  ⟩ <;> decide

theorem or_join_both_strict_inner_equiv_left_outer
    (b : BaseRow)
    (children : List ChildRow)
    (p1 p2 : ChildRow → Bool) :
    evalJoinedOrBothStrict .inner b children p1 p2 =
      evalJoinedOrBothStrict .leftOuter b children p1 p2 := by
  unfold evalJoinedOrBothStrict
  cases children.filter (fun c => c.parentId == b.id) with
  | nil => rfl
  | cons hd tl => rfl

theorem and_mv_split_strictly_weaker_counterexample :
    ∃ (b : BaseRow) (children : List ChildRow) (p1 p2 : ChildRow → Bool),
      evalAndMvSplit b children p1 p2 = true ∧
      evalAndMvShared b children p1 p2 = false := by
  refine ⟨
    { id := 1, flag := false },
    [ { parentId := 1, code := 10 }, { parentId := 1, code := 20 } ],
    (fun c => c.code == 10),
    (fun c => c.code == 20),
    ?_, ?_
  ⟩ <;> decide

/-! ### Part 3: Combinator Subqueries in `__in` and `NOT IN` 3VL Soundness -/

private theorem mem_dedupOptNat_iff (xs : List (Option Nat)) (a : Option Nat) :
    a ∈ dedupOptNat xs ↔ a ∈ xs := by
  induction xs generalizing a with
  | nil => simp [dedupOptNat]
  | cons hd tl ih =>
    simp only [dedupOptNat]
    by_cases hc : (dedupOptNat tl).contains hd = true
    · simp only [hc, ↓reduceIte, ih]
      have hHdInDedup : hd ∈ dedupOptNat tl := List.contains_iff_mem.mp hc
      have hHdMem : hd ∈ tl := (ih hd).mp hHdInDedup
      constructor
      · intro h; exact List.mem_cons_of_mem hd h
      · intro h
        cases h with
        | head => exact hHdMem
        | tail _ hTl => exact hTl
    · simp only [hc, Bool.false_eq_true, ↓reduceIte, List.mem_cons, ih]

private theorem contains_dedupOptNat_eq (xs : List (Option Nat)) (a : Option Nat) :
    (dedupOptNat xs).contains a = xs.contains a := by
  apply Bool.eq_iff_iff.mpr
  simp only [List.contains_iff_mem]
  exact mem_dedupOptNat_iff xs a

private theorem dedupOptNat_nil_iff (xs : List (Option Nat)) :
    dedupOptNat xs = [] ↔ xs = [] := by
  constructor
  · intro h
    cases xs with
    | nil => rfl
    | cons hd tl =>
      have hMem : hd ∈ dedupOptNat (hd :: tl) :=
        (mem_dedupOptNat_iff (hd :: tl) hd).mpr List.mem_cons_self
      rw [h] at hMem
      cases hMem
  · intro h
    rw [h]
    rfl

theorem in_union_dedup_invariant (lhs : Option Nat) (rows : List (Option Nat)) :
    evalIn3vl lhs (dedupOptNat rows) = evalIn3vl lhs rows := by
  unfold evalIn3vl
  cases hRows : rows with
  | nil => simp [dedupOptNat]
  | cons hd tl =>
    cases hDedup : dedupOptNat (hd :: tl) with
    | nil =>
      have hNil := (dedupOptNat_nil_iff (hd :: tl)).mp hDedup
      cases hNil
    | cons dhd dtl =>
      cases lhs with
      | none => rfl
      | some x =>
        have hC1 : (dhd :: dtl).contains (some x) = (hd :: tl).contains (some x) := by
          rw [← hDedup]
          exact contains_dedupOptNat_eq (hd :: tl) (some x)
        have hC2 : (dhd :: dtl).contains none = (hd :: tl).contains none := by
          rw [← hDedup]
          exact contains_dedupOptNat_eq (hd :: tl) none
        simp only [hC1, hC2]

private theorem evalIn3vl_some_eq_t_iff (x : Nat) (rhs : List (Option Nat)) :
    evalIn3vl (some x) rhs = .t ↔ some x ∈ rhs := by
  unfold evalIn3vl
  cases rhs with
  | nil => simp
  | cons hd tl =>
    by_cases hc : (hd :: tl).contains (some x) = true
    · simp only [hc, ↓reduceIte, true_iff]
      exact List.contains_iff_mem.mp hc
    · have hcf : (hd :: tl).contains (some x) = false := Bool.eq_false_iff.mpr hc
      have hNotMem : some x ∉ hd :: tl := fun hm => hc (List.contains_iff_mem.mpr hm)
      simp only [hcf, Bool.false_eq_true, ↓reduceIte, hNotMem, iff_false]
      split <;> intro h <;> cases h

theorem in_union_all_iff_or (x : Nat) (q1 q2 : List (Option Nat)) :
    evalIn3vl (some x) (evalCombRows .unionAll q1 q2) = .t ↔
      evalIn3vl (some x) q1 = .t ∨ evalIn3vl (some x) q2 = .t := by
  unfold evalCombRows
  rw [evalIn3vl_some_eq_t_iff, evalIn3vl_some_eq_t_iff, evalIn3vl_some_eq_t_iff]
  exact List.mem_append

theorem in_union_iff_or (x : Nat) (q1 q2 : List (Option Nat)) :
    evalIn3vl (some x) (evalCombRows .union q1 q2) = .t ↔
      evalIn3vl (some x) q1 = .t ∨ evalIn3vl (some x) q2 = .t := by
  unfold evalCombRows
  rw [in_union_dedup_invariant (some x) (q1 ++ q2)]
  exact in_union_all_iff_or x q1 q2

theorem in_intersect_iff_and (x : Nat) (q1 q2 : List (Option Nat)) :
    evalIn3vl (some x) (evalCombRows .intersect q1 q2) = .t ↔
      some x ∈ q1 ∧ some x ∈ q2 := by
  unfold evalCombRows
  rw [in_union_dedup_invariant, evalIn3vl_some_eq_t_iff, List.mem_filter, List.contains_iff_mem]

theorem in_except_iff_diff (x : Nat) (q1 q2 : List (Option Nat)) :
    evalIn3vl (some x) (evalCombRows .except q1 q2) = .t ↔
      some x ∈ q1 ∧ some x ∉ q2 := by
  unfold evalCombRows
  rw [in_union_dedup_invariant, evalIn3vl_some_eq_t_iff, List.mem_filter, Bool.not_eq_true']
  constructor
  · intro ⟨h1, h2⟩
    exact ⟨h1, fun hm => by rw [List.contains_iff_mem.mpr hm] at h2; cases h2⟩
  · intro ⟨h1, h2⟩
    refine ⟨h1, ?_⟩
    cases hc : q2.contains (some x) with
    | false => rfl
    | true => exact absurd (List.contains_iff_mem.mp hc) h2

theorem not_in_guarded_null_lhs_always_included (rhs : List (Option Nat)) :
    evalNegatedInGuarded none rhs = true := by
  unfold evalNegatedInGuarded evalIn3vl
  cases rhs with
  | nil => rfl
  | cons hd tl => rfl

theorem not_in_guarded_non_null_with_null_rhs_excluded
    (x : Nat)
    (rhs : List (Option Nat))
    (hNull : none ∈ rhs) :
    evalNegatedInGuarded (some x) rhs = false := by
  unfold evalNegatedInGuarded evalIn3vl
  cases hR : rhs with
  | nil => rw [hR] at hNull; cases hNull
  | cons hd tl =>
    have hHasNull : (hd :: tl).contains none = true := by
      rw [← hR]
      exact List.contains_iff_mem.mpr hNull
    by_cases hc : (hd :: tl).contains (some x) = true
    · simp only [hc, ↓reduceIte, TriBool.and, TriBool.not]
      rfl
    · have hcf : (hd :: tl).contains (some x) = false := Bool.eq_false_iff.mpr hc
      simp only [hcf, hHasNull, Bool.false_eq_true, ↓reduceIte, TriBool.and, TriBool.not]
      rfl

theorem not_in_guarded_non_null_no_null_rhs_iff
    (x : Nat)
    (rhs : List (Option Nat))
    (hNoNull : none ∉ rhs) :
    evalNegatedInGuarded (some x) rhs = true ↔ some x ∉ rhs := by
  unfold evalNegatedInGuarded evalIn3vl
  cases hR : rhs with
  | nil => simp
  | cons hd tl =>
    have hNoNullC : (hd :: tl).contains none = false := by
      cases hc : (hd :: tl).contains none with
      | false => rfl
      | true =>
        have hM : none ∈ rhs := by rw [hR]; exact List.contains_iff_mem.mp hc
        exact absurd hM hNoNull
    by_cases hc : (hd :: tl).contains (some x) = true
    · have hIn : some x ∈ hd :: tl := List.contains_iff_mem.mp hc
      simp only [hc, ↓reduceIte, TriBool.and, TriBool.not, hIn, not_true_eq_false, iff_false]
      decide
    · have hcf : (hd :: tl).contains (some x) = false := Bool.eq_false_iff.mpr hc
      have hNotIn : some x ∉ hd :: tl := fun hm => hc (List.contains_iff_mem.mpr hm)
      simp only [hcf, hNoNullC, Bool.false_eq_true, ↓reduceIte, TriBool.and, TriBool.not, hNotIn,
        not_false_eq_true, iff_true]
      decide

theorem in_empty_combinator_always_false_and_negated_true (lhs : Option Nat) :
    evalIn3vl lhs [] = .f ∧ evalNegatedInGuarded lhs [] = true := by
  exact ⟨rfl, rfl⟩

#print axioms tracked_shadow_end_to_end_soundness
#print axioms readOnly_preserves_native_and_stock_equiv
#print axioms inPlaceContainerDrift_caught_by_fingerprint
#print axioms xor_case_sum_matches_bivalent_xor_all_9_3vl
#print axioms or_join_promotion_preserves_unmatched_rows
#print axioms in_union_iff_or
#print axioms not_in_guarded_null_lhs_always_included
#print axioms not_in_guarded_non_null_with_null_rhs_excluded
#print axioms not_in_guarded_non_null_no_null_rhs_iff

end Stochelo.QueryProxyBitwiseUnion
