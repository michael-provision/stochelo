import Stochelo.WirePerf

namespace Stochelo

/-!
# Wire Hot-Path Performance Machine-Checked Proofs (`WirePerfProofs.lean`)

22 machine-checked theorems covering wire hot-path performance invariants (complete proofs,
standard axioms only):
1.  `withJoinAndSimpleAtom_equiv_seq`
2.  `withJoinAndSimpleAtom_idempotent_join_when_present`
3.  `withJoinsAndSimpleAtoms_equiv_seq`
4.  `withJoinAndSimpleAtom_negated_nullable_fk_preserves_3vl`
5.  `withJoinAndSimpleAtom_strict_positive_excludes_null_fk`
6.  `attachJoinsFast_noop_when_all_present`
7.  `attachJoinsFast_equiv_general`
8.  `attachJoinsFast_empty_noop`
9.  `maskHasWindow_unset_implies_no_window_flags`
10. `checkWindowFlagsGated_equiv_always`
11. `initPlan_maskSound`
12. `nonWindowOps_preserve_maskSound`
13. `windowOps_set_mask_and_preserve_maskSound`
14. `cloneW10QsState_preserves_maskWindowSound`
15. `directFirst_ordered_equiv_sliceOne`
16. `directFirst_unordered_equiv_orderByPk_sliceOne`
17. `directLast_ordered_equiv_reverse_sliceOne`
18. `directLast_unordered_equiv_orderByDescPk_sliceOne`
19. `returningCache_hit_equiv_fresh`
20. `getOrComputeReturning_preserves_soundness`
21. `resolveWireParamsSinglePass_sqlite_equiv_twoPass`
22. `resolveWireParamsSinglePass_pg_equiv_twoPass`
-/

/-! ### Part 1: Fused Join + Simple Atom Equivalence & 3VL Preservation -/

-- Theorem 1: Fused `withJoinAndSimpleAtom` produces the exact same plan as `withJoin` + `withSimpleAtom`.
theorem withJoinAndSimpleAtom_equiv_seq
    (p : W10Plan) (edge : W10JoinEdge) (col : String) (lookup : W9Lookup) (negate : Bool) :
    p.withJoinAndSimpleAtom edge col lookup negate =
      (p.withJoin edge).withSimpleAtom { joinKey := some edge.joinKey, col := col, lookup := lookup } negate := by
  unfold W10Plan.withJoinAndSimpleAtom W10Plan.withJoin W10Plan.withSimpleAtom fastFilterSingle
  cases p.hasJoin edge.joinKey <;> rfl

-- Theorem 2: When the join key is already present on `p`, `withJoinAndSimpleAtom` does not duplicate it.
theorem withJoinAndSimpleAtom_idempotent_join_when_present
    (p : W10Plan) (edge : W10JoinEdge) (col : String) (lookup : W9Lookup) (negate : Bool)
    (hPresent : p.hasJoin edge.joinKey = true) :
    (p.withJoinAndSimpleAtom edge col lookup negate).joins = p.joins := by
  simp [W10Plan.withJoinAndSimpleAtom, hPresent]

-- Helper lemma: folding `withJoin` over edges produces the same joins list as the fused loop.
private theorem foldl_withJoin_joins_eq (p : W10Plan) (edges : List W10JoinEdge) :
    (edges.foldl W10Plan.withJoin p).joins =
      edges.foldl (fun acc e =>
        if acc.any (fun x => x.joinKey == e.joinKey) then acc else acc ++ [e]) p.joins := by
  induction edges generalizing p with
  | nil => rfl
  | cons e rest ih =>
    simp only [List.foldl_cons]
    have hStep : (p.withJoin e).joins =
        if p.joins.any (fun x => x.joinKey == e.joinKey) then p.joins else p.joins ++ [e] := by
      unfold W10Plan.withJoin W10Plan.hasJoin
      cases p.joins.any (fun x => x.joinKey == e.joinKey) <;> rfl
    rw [ih (p.withJoin e), hStep]

private theorem foldl_withJoin_filter_eq (p : W10Plan) (edges : List W10JoinEdge) :
    (edges.foldl W10Plan.withJoin p).filter = p.filter := by
  induction edges generalizing p with
  | nil => rfl
  | cons e rest ih =>
    simp only [List.foldl_cons]
    rw [ih (p.withJoin e)]
    unfold W10Plan.withJoin
    cases p.hasJoin e.joinKey <;> rfl

-- Theorem 3: Multi-kwarg fused `withJoinsAndSimpleAtoms` equals sequential `withJoin`s + `withSimpleAtoms`.
theorem withJoinsAndSimpleAtoms_equiv_seq
    (p : W10Plan) (edges : List W10JoinEdge) (atoms : List W9Atom) (negate : Bool) :
    p.withJoinsAndSimpleAtoms edges atoms negate =
      (edges.foldl W10Plan.withJoin p).withSimpleAtoms atoms negate := by
  unfold W10Plan.withJoinsAndSimpleAtoms W10Plan.withSimpleAtoms fastFilterMulti
  dsimp only
  rw [foldl_withJoin_joins_eq, foldl_withJoin_filter_eq]
  rfl

-- Theorem 4: On a LEFT-joined unmatched row (`targetRow = none`), a negated non-isnull lookup
-- with the 3VL null guard evaluates to `TriBool.t` (rows with NULL FK are retained by `exclude()`).
theorem withJoinAndSimpleAtom_negated_nullable_fk_preserves_3vl
    (col : String) (lookup : W9Lookup)
    (hCanUnk : lookup.toCanonical.canReturnUnknown = true) :
    evalGuardedNegatedJoinedAtom none col lookup = .t := by
  unfold evalGuardedNegatedJoinedAtom
  simp only [hCanUnk, ↓reduceIte, bne_self_eq_false]
  cases hBase : evalW9Lookup Val.null lookup.toCanonical <;> rfl

-- Theorem 5: A positive strict lookup on an unmatched LEFT-joined row never evaluates to `TriBool.t`.
theorem withJoinAndSimpleAtom_strict_positive_excludes_null_fk
    (col : String) (lookup : W9Lookup)
    (hStrict : lookup.rejectsNull = true) :
    evalJoinedLookup none col lookup ≠ .t := by
  unfold evalJoinedLookup
  cases lookup with
  | exact opt =>
    cases opt with
    | none => simp [W9Lookup.rejectsNull] at hStrict
    | some rhs =>
      cases rhs <;> simp [evalW9Lookup]
  | isnull b =>
    cases b with
    | true => simp [W9Lookup.rejectsNull] at hStrict
    | false => simp [evalW9Lookup, TriBool.ofBool]
  | gt rhs => cases rhs <;> simp [evalW9Lookup]
  | gte rhs => cases rhs <;> simp [evalW9Lookup]
  | lt rhs => cases rhs <;> simp [evalW9Lookup]
  | lte rhs => cases rhs <;> simp [evalW9Lookup]
  | inList vs =>
    simp only [W9Lookup.rejectsNull, Bool.not_eq_true'] at hStrict
    simp [evalW9Lookup, hStrict]

/-! ### Part 2: Zero-Allocation `_attach_joins_to_plan` Fast Path -/

-- Theorem 6: When every required join key (and multi-valued flag) is already present,
-- `attachJoinsFast` is a strict zero-allocation no-op returning `st` identically.
theorem attachJoinsFast_noop_when_all_present
    (st : AttachState) (newJoins : List W10JoinEdge)
    (hAll : allJoinsPresent st.joinKeys st.mvKeys newJoins = true) :
    attachJoinsFast st newJoins = st := by
  unfold attachJoinsFast
  cases hEmpty : newJoins.isEmpty with
  | true => rfl
  | false => simp [hAll]

private theorem attachJoinsGeneral_noop_when_all_present
    (st : AttachState) (newJoins : List W10JoinEdge)
    (hAll : allJoinsPresent st.joinKeys st.mvKeys newJoins = true) :
    attachJoinsGeneral st newJoins = st := by
  induction newJoins with
  | nil => rfl
  | cons e rest ih =>
    unfold allJoinsPresent at hAll
    simp only [List.all_cons, Bool.and_eq_true] at hAll
    rcases hAll with ⟨⟨hInKeys, hMvOk⟩, hRest⟩
    unfold attachJoinsGeneral
    simp only [List.foldl_cons]
    have hStep :
        (let nextMv := if e.isMultiValued then addKeyIfMissing st.mvKeys e.joinKey else st.mvKeys
         if st.joinKeys.contains e.joinKey then { st with mvKeys := nextMv }
         else { plan := st.plan.withJoin e, joinKeys := st.joinKeys ++ [e.joinKey], mvKeys := nextMv }) = st := by
      simp only [hInKeys, ↓reduceIte]
      cases hMv : e.isMultiValued with
      | false => rfl
      | true =>
        simp only [hMv, Bool.not_true, Bool.false_or] at hMvOk
        simp only [addKeyIfMissing, hMvOk, ↓reduceIte]
    rw [hStep]
    exact ih hRest

-- Theorem 7: `attachJoinsFast` is extensionally identical to `attachJoinsGeneral` on all inputs.
theorem attachJoinsFast_equiv_general
    (st : AttachState) (newJoins : List W10JoinEdge) :
    attachJoinsFast st newJoins = attachJoinsGeneral st newJoins := by
  unfold attachJoinsFast
  cases newJoins with
  | nil => rfl
  | cons e rest =>
    simp only [List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte]
    cases hAll : allJoinsPresent st.joinKeys st.mvKeys (e :: rest) with
    | false => rfl
    | true =>
      simp only [↓reduceIte]
      exact (attachJoinsGeneral_noop_when_all_present st (e :: rest) hAll).symm

-- Theorem 8: Empty `newJoins` is always a no-op.
theorem attachJoinsFast_empty_noop (st : AttachState) :
    attachJoinsFast st [] = st := by
  rfl

/-! ### Part 3: `_MASK_HAS_WINDOW` Bitmask Soundness -/

-- Theorem 9: Whenever `MaskWindowSound` holds and bit 64 is unset, effective window flags are empty.
theorem maskHasWindow_unset_implies_no_window_flags
    (st : W10QsState)
    (hSound : MaskWindowSound st)
    (hUnset : hasWindowBit st.mask = false) :
    effectiveWindowFlags st = WindowFlags.empty :=
  hSound hUnset

-- Theorem 10: Gating `window_feature_flags()` behind `hasWindowBit` matches calling it unconditionally.
theorem checkWindowFlagsGated_equiv_always
    (st : W10QsState)
    (hSound : MaskWindowSound st) :
    checkWindowFlagsGated st = checkWindowFlagsAlways st := by
  unfold checkWindowFlagsGated checkWindowFlagsAlways
  cases hBit : hasWindowBit st.mask with
  | true => rfl
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    exact (hSound hBit).symm

-- Theorem 11: Initial QuerySet state (both regular and MTI) satisfies `MaskWindowSound` with bit 64 unset.
theorem initPlan_maskSound (isMti : Bool) :
    MaskWindowSound (initQsState isMti) ∧ hasWindowBit (initQsState isMti).mask = false := by
  cases isMti <;> constructor
  · intro _; rfl
  · decide
  · intro _; rfl
  · decide

-- Helper lemmas on bitwise operations with bit 64 (`maskHasWindow = 64`).
private theorem hasWindowBit_or_maskJoins (m : Nat) :
    hasWindowBit (m ||| maskJoins) = hasWindowBit m := by
  unfold hasWindowBit maskJoins maskHasWindow
  have h : ((m ||| 1) &&& 64) = (m &&& 64) := by
    rw [Nat.and_or_distrib_right]
    have h1 : (1 &&& 64) = 0 := by decide
    rw [h1, Nat.or_zero]
  rw [h]

private theorem hasWindowBit_or_maskAnnotations (m : Nat) :
    hasWindowBit (m ||| maskAnnotations) = hasWindowBit m := by
  unfold hasWindowBit maskAnnotations maskHasWindow
  have h : ((m ||| 4) &&& 64) = (m &&& 64) := by
    rw [Nat.and_or_distrib_right]
    have h4 : (4 &&& 64) = 0 := by decide
    rw [h4, Nat.or_zero]
  rw [h]

private theorem and_64_or_64 (m : Nat) : ((m ||| 64) &&& 64) = 64 := by
  apply Nat.eq_of_testBit_eq
  intro i
  simp only [Nat.testBit_and, Nat.testBit_or]
  cases Nat.testBit 64 i <;> simp

-- Theorem 12: Non-window operations (simple/joined filters and non-window annotations) preserve
-- `MaskWindowSound` and do not spuriously set bit 64.
theorem nonWindowOps_preserve_maskSound
    (st : W10QsState) (addedJoin : Bool)
    (hSound : MaskWindowSound st) :
    MaskWindowSound (applySimpleFilterOrJoin st addedJoin) ∧
    MaskWindowSound (applyNonWindowAnnotate st) := by
  constructor
  · intro hUnset
    unfold applySimpleFilterOrJoin at hUnset ⊢
    cases addedJoin with
    | false => exact hSound hUnset
    | true =>
      simp only [↓reduceIte] at hUnset
      rw [hasWindowBit_or_maskJoins] at hUnset
      exact hSound hUnset
  · intro hUnset
    unfold applyNonWindowAnnotate at hUnset ⊢
    rw [hasWindowBit_or_maskAnnotations] at hUnset
    exact hSound hUnset

-- Theorem 13: Every window-introducing operation (window annotate, QUALIFY, window subquery)
-- sets bit 64 and preserves `MaskWindowSound`.
theorem windowOps_set_mask_and_preserve_maskSound
    (st : W10QsState) (wf : WindowFlags) :
    (hasWindowBit (applyWindowAnnotate st wf).mask = true ∧
      MaskWindowSound (applyWindowAnnotate st wf)) ∧
    (hasWindowBit (applyQualify st wf).mask = true ∧
      MaskWindowSound (applyQualify st wf)) ∧
    (hasWindowBit (applySubqueryWithWindow st wf).mask = true ∧
      MaskWindowSound (applySubqueryWithWindow st wf)) := by
  have hSet : ∀ m : Nat, hasWindowBit (m ||| maskHasWindow) = true := by
    intro m
    unfold hasWindowBit maskHasWindow
    rw [and_64_or_64]
    decide
  refine ⟨⟨hSet _, ?_⟩, ⟨hSet _, ?_⟩, ⟨hSet _, ?_⟩⟩
  · intro hFalse
    unfold applyWindowAnnotate at hFalse
    rw [hSet] at hFalse
    cases hFalse
  · intro hFalse
    unfold applyQualify at hFalse
    rw [hSet] at hFalse
    cases hFalse
  · intro hFalse
    unfold applySubqueryWithWindow at hFalse
    rw [hSet] at hFalse
    cases hFalse

-- Theorem 14: Cloning a QuerySet clears only sticky-filter bits (8 | 16) and preserves bit 64 and `MaskWindowSound`.
theorem cloneW10QsState_preserves_maskWindowSound
    (st : W10QsState)
    (hSound : MaskWindowSound st) :
    hasWindowBit (cloneW10QsState st).mask = hasWindowBit st.mask ∧
    MaskWindowSound (cloneW10QsState st) := by
  have hBit : hasWindowBit (cloneW10QsState st).mask = hasWindowBit st.mask := by
    dsimp only [cloneW10QsState, hasWindowBit, maskStickyFilter, maskStickyMv, maskHasWindow]
    have hEq : ((st.mask ^^^ (st.mask &&& (8 ||| 16))) &&& 64) = (st.mask &&& 64) := by
      apply Nat.eq_of_testBit_eq
      intro i
      simp only [Nat.testBit_and, Nat.testBit_xor]
      cases Nat.lt_or_ge i 7 with
      | inl hlt =>
        match i, hlt with
        | 0, _ => cases st.mask.testBit 0 <;> decide
        | 1, _ => cases st.mask.testBit 1 <;> decide
        | 2, _ => cases st.mask.testBit 2 <;> decide
        | 3, _ => cases st.mask.testBit 3 <;> decide
        | 4, _ => cases st.mask.testBit 4 <;> decide
        | 5, _ => cases st.mask.testBit 5 <;> decide
        | 6, _ => cases st.mask.testBit 6 <;> decide
      | inr hge =>
        have h64 : Nat.testBit 64 i = false := by
          apply Nat.testBit_lt_two_pow
          have h7 : 64 < 2 ^ 7 := by decide
          have hle : 2 ^ 7 ≤ 2 ^ i := Nat.pow_le_pow_right (by omega) hge
          exact Nat.lt_of_lt_of_le h7 hle
        simp [h64]
    rw [hEq]
  refine ⟨hBit, ?_⟩
  intro hUnset
  rw [hBit] at hUnset
  exact hSound hUnset

/-! ### Part 4: Direct `first()` and `last()` `LIMIT 1` Equivalence -/

-- Theorem 15: On an ordered plan, `firstDirect` compiles identically to `qs[:1]`.
theorem directFirst_ordered_equiv_sliceOne
    (p : W10OrderSlicePlan)
    (hOrd : p.isOrdered = true) :
    firstDirect p = firstGeneral p := by
  simp [firstDirect, firstGeneral, compileSelectLimitOne, compileOrderSlice,
    W10OrderSlicePlan.withSlice, W10OrderSlicePlan.effectiveOrdering, hOrd]

-- Theorem 16: On an unordered plan, `firstDirect` compiles identically to `qs.order_by("pk")[:1]`.
theorem directFirst_unordered_equiv_orderByPk_sliceOne
    (p : W10OrderSlicePlan)
    (hUnord : p.isOrdered = false) :
    firstDirect p = firstGeneral p := by
  simp [firstDirect, firstGeneral, compileSelectLimitOne, compileOrderSlice,
    W10OrderSlicePlan.withOrderBy, W10OrderSlicePlan.withSlice,
    W10OrderSlicePlan.effectiveOrdering, hUnord]

-- Theorem 17: On an ordered plan, `lastDirect` compiles identically to `qs.reverse()[:1]` (including double reverse).
theorem directLast_ordered_equiv_reverse_sliceOne
    (p : W10OrderSlicePlan)
    (hOrd : p.isOrdered = true) :
    lastDirect p = lastGeneral p := by
  simp [lastDirect, lastGeneral, compileSelectLimitOne, compileOrderSlice,
    W10OrderSlicePlan.withReversed, W10OrderSlicePlan.withSlice,
    W10OrderSlicePlan.effectiveOrdering, hOrd]

-- Theorem 18: On an unordered plan, `lastDirect` compiles identically to `qs.order_by("-pk")[:1]`.
theorem directLast_unordered_equiv_orderByDescPk_sliceOne
    (p : W10OrderSlicePlan)
    (hUnord : p.isOrdered = false) :
    lastDirect p = lastGeneral p := by
  simp [lastDirect, lastGeneral, compileSelectLimitOne, compileOrderSlice,
    W10OrderSlicePlan.withOrderBy, W10OrderSlicePlan.withSlice,
    W10OrderSlicePlan.effectiveOrdering, hUnord]

/-! ### Part 5: Returning-Coercion Cache & Single-Pass `_resolve_wire_params` -/

-- Theorem 19: A hit in `_wire_returning_cache` equals fresh coercion resolution.
theorem returningCache_hit_equiv_fresh
    (computeFresh : ReturningCacheKey → Option ReturningCoercionMeta)
    (cache : ReturningCache)
    (key : ReturningCacheKey)
    (res : Option ReturningCoercionMeta)
    (hSound : ReturningCacheSound computeFresh cache)
    (hHit : lookupReturningCache cache key = some res) :
    res = computeFresh key := by
  unfold lookupReturningCache at hHit
  cases hFind : cache.find? (fun p => p.1 == key) with
  | none => simp [hFind] at hHit
  | some pair =>
    simp only [hFind, Option.map_some, Option.some.injEq] at hHit
    have hMem := List.mem_of_find?_eq_some hFind
    have hPred := List.find?_some hFind
    have hKeyEq : pair.1 = key := beq_iff_eq.mp hPred
    have hPairSound := hSound pair hMem
    rw [hKeyEq] at hPairSound
    rw [← hHit, hPairSound]

-- Theorem 20: `getOrComputeReturning` returns the exact fresh coercions and preserves `ReturningCacheSound`.
theorem getOrComputeReturning_preserves_soundness
    (computeFresh : ReturningCacheKey → Option ReturningCoercionMeta)
    (cache : ReturningCache)
    (key : ReturningCacheKey)
    (hSound : ReturningCacheSound computeFresh cache) :
    let (res, nextCache) := getOrComputeReturning computeFresh cache key
    res = computeFresh key ∧ ReturningCacheSound computeFresh nextCache := by
  unfold getOrComputeReturning
  cases hHit : lookupReturningCache cache key with
  | some hit =>
    exact ⟨returningCache_hit_equiv_fresh computeFresh cache key hit hSound hHit, hSound⟩
  | none =>
    refine ⟨rfl, ?_⟩
    intro p hMem
    simp only [List.mem_cons] at hMem
    rcases hMem with rfl | hTail
    · rfl
    · exact hSound p hTail

private theorem resolveW10DbParams_eq_self_of_sqliteFast
    (ps : List WireParamItem)
    (hFast : ps.all isSqliteFastItem = true) :
    resolveW10DbParams ps = ps := by
  induction ps with
  | nil => rfl
  | cons x rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hFast
    rcases hFast with ⟨hx, hRest⟩
    unfold resolveW10DbParams at ih ⊢
    simp only [List.map_cons]
    have hX : resolveW10DbParamItem x = x := by
      cases x <;> simp [isSqliteFastItem] at hx <;> rfl
    rw [hX, ih hRest]

private theorem no_listItem_of_sqliteFast
    (ps : List WireParamItem)
    (hFast : ps.all isSqliteFastItem = true) :
    ps.any isListItem = false := by
  induction ps with
  | nil => rfl
  | cons x rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hFast
    rcases hFast with ⟨hx, hRest⟩
    simp only [List.any_cons, Bool.or_eq_false_iff]
    refine ⟨?_, ih hRest⟩
    cases x <;> simp [isSqliteFastItem] at hx <;> rfl

-- Theorem 21: Single-pass `_resolve_wire_params` on SQLite is identical to two-pass resolution on all inputs.
theorem resolveWireParamsSinglePass_sqlite_equiv_twoPass
    (useTz pgTzIsUtc : Bool) (ps : List WireParamItem) :
    resolveWireParamsSinglePass .sqlite useTz pgTzIsUtc ps =
      resolveWireParamsTwoPass .sqlite useTz pgTzIsUtc ps := by
  unfold resolveWireParamsSinglePass
  cases hEmpty : ps.isEmpty with
  | true => simp [resolveWireParamsTwoPass, hEmpty]
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    cases hFast : ps.all isSqliteFastItem with
    | false => rfl
    | true =>
      simp only [↓reduceIte]
      unfold resolveWireParamsTwoPass
      simp only [hEmpty, Bool.false_eq_true, ↓reduceIte]
      rw [resolveW10DbParams_eq_self_of_sqliteFast ps hFast]
      rw [no_listItem_of_sqliteFast ps hFast]
      rfl

private theorem resolveW10DbParams_eq_self_of_pgFast
    (ps : List WireParamItem)
    (hFast : ps.all isPgFastItem = true) :
    resolveW10DbParams ps = ps := by
  induction ps with
  | nil => rfl
  | cons x rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hFast
    rcases hFast with ⟨hx, hRest⟩
    unfold resolveW10DbParams at ih ⊢
    simp only [List.map_cons]
    have hX : resolveW10DbParamItem x = x := by
      cases x <;> simp [isPgFastItem] at hx <;> rfl
    rw [hX, ih hRest]

private theorem no_naiveDt_of_pgFast
    (ps : List WireParamItem)
    (hFast : ps.all isPgFastItem = true) :
    ps.any isNaiveDtOrContainsNaiveDt = false := by
  induction ps with
  | nil => rfl
  | cons x rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hFast
    rcases hFast with ⟨hx, hRest⟩
    simp only [List.any_cons, Bool.or_eq_false_iff]
    refine ⟨?_, ih hRest⟩
    cases x <;> simp [isPgFastItem] at hx <;> rfl

-- Theorem 22: Single-pass `_resolve_wire_params` on PostgreSQL is identical to two-pass resolution on all inputs.
theorem resolveWireParamsSinglePass_pg_equiv_twoPass
    (useTz pgTzIsUtc : Bool) (ps : List WireParamItem) :
    resolveWireParamsSinglePass .postgres useTz pgTzIsUtc ps =
      resolveWireParamsTwoPass .postgres useTz pgTzIsUtc ps := by
  unfold resolveWireParamsSinglePass
  cases hEmpty : ps.isEmpty with
  | true => simp [resolveWireParamsTwoPass, hEmpty]
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    cases hFast : ps.all isPgFastItem with
    | false => rfl
    | true =>
      simp only [↓reduceIte]
      unfold resolveWireParamsTwoPass
      simp only [hEmpty, Bool.false_eq_true, ↓reduceIte]
      rw [resolveW10DbParams_eq_self_of_pgFast ps hFast]
      rw [no_naiveDt_of_pgFast ps hFast]
      simp

end Stochelo
