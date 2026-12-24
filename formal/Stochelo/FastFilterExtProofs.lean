import Stochelo.FastFilterExt

namespace Stochelo

/-!
# Fast Filter Extensions Machine-Checked Proofs (`FastFilterExtProofs.lean`)

26 machine-checked theorems covering fast filter extension invariants (complete proofs,
standard axioms only):
1.  `m2mHop_valid_order`
2.  `m2mHop_distinct_keys`
3.  `revFk_multi_valued_iff_not_o2o`
4.  `m2m_only_through_hop_multi_valued`
5.  `revM2mChain_valid_order`
6.  `m2m_isnull_false_promotes_through_inner`
7.  `mvSigOverlaps_refl`
8.  `mvSigOverlaps_symm`
9.  `mvSigOverlaps_same_table_col_collision`
10. `disjoint_mv_filters_commute`
11. `overlapping_mv_fast_filter_forces_fallback`
12. `negated_mv_fast_filter_forces_fallback_unless_join_on`
13. `empty_inSubquery_always_false_3vl`
14. `negated_empty_inSubquery_always_true_3vl`
15. `negated_nonempty_inSubquery_null_guard_3vl`
16. `empty_exists_and_negated_exists_3vl`
17. `exists_never_unknown_3vl`
18. `kindsComparable_symm`
19. `exprCmp_f_null_guard_lhs_and_rhs_3vl`
20. `exprCmp_outerRef_null_guard_lhs_only_3vl`
21. `outerCol_binding_preserves_eval`
22. `outerCol_binding_rejects_bad_depth_or_missing`
23. `flush_deferred_filter_equiv_direct`
24. `flush_deferred_filter_idempotent`
25. `annotated_regular_field_filter_allowed`
26. `annotated_shadowed_or_agg_or_window_forces_fallback`
-/

/-! ### Part 1: Reverse-FK, Reverse-O2O, and M2M 2-Hop Join Path Soundness -/

-- Theorem 1: Expanding an M2M hop from any root or already-seen parent key produces a valid
-- parent-before-child join order (`through` attached to parent, `target` attached to `through`).
theorem m2mHop_valid_order
    (seen : List String)
    (curKey : Option String)
    (hCur : match curKey with | none => True | some p => p ∈ seen)
    (seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol : String) :
    W12ParentBeforeChildFrom seen
      (expandW12Hop curKey (.m2m seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol)).1 := by
  simp only [expandW12Hop, W12ParentBeforeChildFrom]
  refine ⟨hCur, ?_, trivial⟩
  exact List.Mem.head _

-- Theorem 2: The M2M through join key (`k ++ "__through"`) is always distinct from the target key `k`.
theorem m2mHop_distinct_keys (k : String) :
    w12ThroughKey k ≠ k := by
  intro h
  have hLen := congrArg String.length h
  simp [w12ThroughKey] at hLen

-- Theorem 3: A reverse-FK hop is multi-valued if and only if it is not a reverse OneToOneRel.
theorem revFk_multi_valued_iff_not_o2o
    (curKey : Option String) (seg leftCol table rightCol : String) (isOneToOne : Bool) :
    ∀ e ∈ (expandW12Hop curKey (.reverseFk seg leftCol table rightCol isOneToOne)).1,
      e.isMultiValued = !isOneToOne := by
  intro e he
  simp only [expandW12Hop, List.mem_singleton] at he
  subst he
  rfl

-- Theorem 4: In an M2M 2-hop pair `(through, target)`, only the through edge is multi-valued.
theorem m2m_only_through_hop_multi_valued
    (curKey : Option String)
    (seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol : String) :
    match (expandW12Hop curKey (.m2m seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol)).1 with
    | [eThrough, eTarget] =>
      eThrough.isMultiValued = true ∧
      eTarget.isMultiValued = false ∧
      eTarget.parentJoinKey = some eThrough.joinKey
    | _ => False := by
  simp [expandW12Hop]

private theorem w12ParentBeforeChildFrom_mono
    {s1 s2 : List String} (hSub : ∀ x, x ∈ s1 → x ∈ s2)
    {edges : List W12JoinEdge} (hOrd : W12ParentBeforeChildFrom s1 edges) :
    W12ParentBeforeChildFrom s2 edges := by
  induction edges generalizing s1 s2 with
  | nil => trivial
  | cons e rest ih =>
    rcases hOrd with ⟨hHead, hTail⟩
    refine ⟨?_, ih (fun x hx => by
      cases hx with
      | head => exact List.Mem.head _
      | tail _ hMem => exact List.Mem.tail _ (hSub x hMem)) hTail⟩
    cases hp : e.parentJoinKey with
    | none => trivial
    | some p =>
      rw [hp] at hHead
      exact hSub p hHead

private theorem w12ExpandChainAux_valid_order
    (seen : List String)
    (curKey : Option String)
    (hCur : match curKey with | none => True | some p => p ∈ seen)
    (hops : List W12HopSpec) :
    W12ParentBeforeChildFrom seen (expandW12ChainAux curKey hops) := by
  induction hops generalizing seen curKey with
  | nil => trivial
  | cons h rest ih =>
    cases h with
    | forwardFk seg leftCol table rightCol nullable =>
      simp only [expandW12ChainAux, expandW12Hop, List.cons_append, List.nil_append,
        W12ParentBeforeChildFrom]
      exact ⟨hCur, ih (w12AppendKey curKey seg :: seen) (some (w12AppendKey curKey seg))
        (List.Mem.head _)⟩
    | reverseFk seg leftCol table rightCol isO2O =>
      simp only [expandW12ChainAux, expandW12Hop, List.cons_append, List.nil_append,
        W12ParentBeforeChildFrom]
      exact ⟨hCur, ih (w12AppendKey curKey seg :: seen) (some (w12AppendKey curKey seg))
        (List.Mem.head _)⟩
    | m2m seg leftCol throughTable throughLeftCol throughRightCol targetTable targetPkCol =>
      simp only [expandW12ChainAux, expandW12Hop, List.cons_append, List.nil_append,
        W12ParentBeforeChildFrom]
      refine ⟨hCur, List.Mem.head _, ?_⟩
      exact ih
        (w12AppendKey curKey seg :: w12ThroughKey (w12AppendKey curKey seg) :: seen)
        (some (w12AppendKey curKey seg))
        (List.Mem.head _)

-- Theorem 5: Any mixed chain of forward-FK, reverse-FK/O2O, and M2M hops satisfies valid
-- parent-before-child join ordering.
theorem revM2mChain_valid_order (hops : List W12HopSpec) :
    W12ValidJoinOrder (expandW12Chain hops) :=
  w12ExpandChainAux_valid_order [] none trivial hops

-- Theorem 6: A strict leaf predicate (`isnull=False` / `exact` / `inSubquery`) on an M2M target
-- promotes both through and target joins to `INNER JOIN`, while `isnull=True` keeps both `LEFT OUTER`.
theorem m2m_isnull_false_promotes_through_inner :
    resolveM2mPairKinds true = (.inner, .inner) ∧
    resolveM2mPairKinds false = (.leftOuter, .leftOuter) := by
  exact ⟨rfl, rfl⟩

/-! ### Part 2: Disjoint MV Filter Commutativity & Overlapping / Negated MV Fallback Safety -/

-- Theorem 7: Structural MV signature overlap is reflexive.
theorem mvSigOverlaps_refl (a : W12MvSig) :
    w12MvPairOverlaps a a = true := by
  simp [w12MvPairOverlaps]

private theorem beq_symm_eq {α : Type} [BEq α] [LawfulBEq α] (x y : α) : (x == y) = (y == x) := by
  by_cases h : x = y
  · subst h; simp
  · have h1 : (x == y) = false := beq_false_of_ne h
    have h2 : (y == x) = false := beq_false_of_ne (Ne.symm h)
    rw [h1, h2]

-- Theorem 8: Structural MV signature overlap is symmetric.
theorem mvSigOverlaps_symm (a b : W12MvSig) :
    w12MvPairOverlaps a b = w12MvPairOverlaps b a := by
  simp only [w12MvPairOverlaps]
  rw [beq_symm_eq a.joinKey b.joinKey,
      beq_symm_eq a.parentJoinKey b.parentJoinKey,
      beq_symm_eq a.leftCol b.leftCol,
      beq_symm_eq a.targetTable b.targetTable,
      beq_symm_eq a.rightCol b.rightCol]
  cases (b.joinKey == a.joinKey) <;>
    cases w12IsKeyPrefix a.joinKey b.joinKey <;>
    cases w12IsKeyPrefix b.joinKey a.joinKey <;>
    simp

-- Theorem 9: An M2M through edge (`roles__through`) and a direct reverse-FK edge (`memberships`)
-- sharing `(parent, leftCol, targetTable, rightCol)` are detected as overlapping.
theorem mvSigOverlaps_same_table_col_collision
    (parent : Option String) (leftCol tbl rightCol : String) :
    w12MvPairOverlaps
      { joinKey := w12ThroughKey "roles", parentJoinKey := parent,
        leftCol := leftCol, targetTable := tbl, rightCol := rightCol }
      { joinKey := "memberships", parentJoinKey := parent,
        leftCol := leftCol, targetTable := tbl, rightCol := rightCol } = true := by
  simp [w12MvPairOverlaps]

-- Theorem 10: Chained filters on disjoint MV relations commute and match a combined join filter.
theorem disjoint_mv_filters_commute {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) :
    filterDisjointMvSeq rel1 rel2 p1 p2 rows =
      filterDisjointMvSeq rel2 rel1 p2 p1 rows ∧
    filterDisjointMvSeq rel1 rel2 p1 p2 rows =
      filterDisjointMvCombined rel1 rel2 p1 p2 rows := by
  constructor
  · induction rows with
    | nil => rfl
    | cons x xs ih =>
      simp only [filterDisjointMvSeq, List.filter_cons]
      cases h1 : (rel1 x).any p1 <;> cases h2 : (rel2 x).any p2 <;>
        simp [filterDisjointMvSeq, h1, h2] at ih ⊢ <;> exact ih
  · induction rows with
    | nil => rfl
    | cons x xs ih =>
      simp only [filterDisjointMvSeq, filterDisjointMvCombined, List.filter_cons]
      cases h1 : (rel1 x).any p1 <;> cases h2 : (rel2 x).any p2 <;>
        simp [filterDisjointMvSeq, filterDisjointMvCombined, h2] at ih ⊢ <;> exact ih

-- Theorem 11: An MV hop overlapping `existing` is always rejected by the non-join-on fast path.
theorem overlapping_mv_fast_filter_forces_fallback
    (cand : W12MvSig) (existing : List W12MvSig)
    (hOv : w12MvSigOverlapsList cand existing = true)
    (allowMv underNegation : Bool) :
    w12CheckMvHopAllowed cand existing allowMv false underNegation = false := by
  unfold w12CheckMvHopAllowed
  cases allowMv <;> cases underNegation <;> simp [hOv]

-- Theorem 12: Under negation, non-join-on MV hops always force fallback (preserving antijoin
-- `NOT EXISTS`), while `forJoinOn = true` (filtered aggregate `FILTER (WHERE ...)`) permits them.
theorem negated_mv_fast_filter_forces_fallback_unless_join_on
    (cand : W12MvSig) (existing : List W12MvSig) :
    w12CheckMvHopAllowed cand existing true false true = false ∧
    w12CheckMvHopAllowed cand existing true true true = true := by
  exact ⟨by simp [w12CheckMvHopAllowed], by simp [w12CheckMvHopAllowed]⟩

/-! ### Part 3: `InSubquery` and `Exists` Empty-Result-Set 3VL Preservation -/

-- Theorem 13: Empty `InSubquery` evaluates to `.f` for every `colVal` (including `.null`).
theorem empty_inSubquery_always_false_3vl (colVal : Val) (underNegation : Bool) :
    evalW12InSubquery colVal [] = .f ∧
    evalW12InSubqueryGuarded colVal [] underNegation = .f := by
  exact ⟨rfl, rfl⟩

-- Theorem 14: Negated empty `InSubquery` (`exclude(col__in=empty_qs)`) evaluates to `.t`
-- for every row, both NULL and non-NULL.
theorem negated_empty_inSubquery_always_true_3vl (colVal : Val) :
    TriBool.not (evalW12InSubqueryGuarded colVal [] true) = .t := by
  simp [evalW12InSubqueryGuarded, TriBool.not]

private theorem tribool_and_f (tb : TriBool) : TriBool.and tb .f = .f := by
  cases tb <;> rfl

-- Theorem 15: Under negation with a non-empty subquery, the `col IS NOT NULL` guard guarantees
-- a NULL `colVal` evaluates to `.f` inside the negated predicate and `.t` after `NOT`, retaining NULL rows.
theorem negated_nonempty_inSubquery_null_guard_3vl (v : Val) (rest : List Val) :
    evalW12InSubqueryGuarded .null (v :: rest) true = .f ∧
    TriBool.not (evalW12InSubqueryGuarded .null (v :: rest) true) = .t := by
  have h : evalW12InSubqueryGuarded .null (v :: rest) true = .f := by
    simp only [evalW12InSubqueryGuarded, List.isEmpty_cons, Bool.false_eq_true, ↓reduceIte,
      bne_self_eq_false, TriBool.ofBool]
    exact tribool_and_f _
  exact ⟨h, by rw [h]; rfl⟩

-- Theorem 16: Empty `Exists` and `~Exists` under both positive and negated contexts preserve exact 3VL.
theorem empty_exists_and_negated_exists_3vl {α : Type} :
    evalW12Exists ([] : List α) = .f ∧
    evalW12NegExists ([] : List α) = .t ∧
    TriBool.not (evalW12Exists ([] : List α)) = .t ∧
    TriBool.not (evalW12NegExists ([] : List α)) = .f := by
  simp [evalW12Exists, evalW12NegExists, TriBool.ofBool, TriBool.not]

-- Theorem 17: `Exists` is strictly two-valued (never `.u`), so double negation is always involutive.
theorem exists_never_unknown_3vl {α : Type} (rows : List α) :
    evalW12Exists rows ≠ .u ∧
    TriBool.not (evalW12NegExists rows) = evalW12Exists rows := by
  cases rows with
  | nil => simp [evalW12Exists, evalW12NegExists, TriBool.ofBool, TriBool.not]
  | cons _ _ => simp [evalW12Exists, evalW12NegExists, TriBool.ofBool, TriBool.not]

/-! ### Part 4: `F()`/`OuterRef` Comparison 3VL Null Guards & `OuterCol` Binding -/

-- Theorem 18: Value-kind comparability is symmetric, rejects `other`, and keeps `int`/`decimal` distinct.
theorem kindsComparable_symm (a b : W12ValKind) :
    w12KindsComparable a b = w12KindsComparable b a ∧
    w12KindsComparable .other a = false ∧
    w12KindsComparable .int .decimal = false := by
  refine ⟨?_, ?_, rfl⟩
  · cases a <;> cases b <;> rfl
  · cases a <;> rfl

-- Theorem 19: Under negation (`exclude(a=F("b"))`), guarding both nullable `a` and nullable `b`
-- evaluates to `.f` inside the predicate (and `.t` after `NOT`) whenever either side is NULL.
theorem exprCmp_f_null_guard_lhs_and_rhs_3vl (op : W12CmpOp) (x : Val) :
    TriBool.not (evalW12ExprCmp op .null x true true true) = .t ∧
    TriBool.not (evalW12ExprCmp op x .null true true true) = .t := by
  constructor
  · simp only [evalW12ExprCmp, ↓reduceIte, bne_self_eq_false, TriBool.ofBool, tribool_and_f]
    cases (x != .null) <;> rfl
  · simp only [evalW12ExprCmp, ↓reduceIte, bne_self_eq_false, TriBool.ofBool, tribool_and_f]
    rfl

-- Theorem 20: Under negation (`exclude(a=OuterRef("x"))`), `guardLhsNull = true, guardRhsNull = false`
-- retains NULL LHS rows while leaving non-NULL comparisons governed by SQL 3VL.
theorem exprCmp_outerRef_null_guard_lhs_only_3vl (op : W12CmpOp) (r : Val) :
    TriBool.not (evalW12ExprCmp op .null r true false true) = .t := by
  simp only [evalW12ExprCmp, ↓reduceIte, Bool.false_eq_true, bne_self_eq_false, TriBool.ofBool,
    tribool_and_f]
  rfl

-- Theorem 21: Soundly binding unbound depth-1 `OuterCol` references preserves exact 3VL evaluation
-- across arbitrary boolean combinations (`And`/`Or`/`Not`/`ExprCmp`).
theorem outerCol_binding_preserves_eval
    (mapping : String → Option String)
    (innerRow : String → Val)
    (outerRowByName outerRowByCol : String → Val)
    (hMap : ∀ refName boundCol, mapping refName = some boundCol →
      outerRowByCol boundCol = outerRowByName refName)
    (flt boundFlt : W12OuterFilter)
    (hBind : bindW12OuterFilter mapping flt = some boundFlt) :
    evalW12OuterFilter innerRow outerRowByCol boundFlt =
      evalW12OuterFilter innerRow outerRowByName flt := by
  induction flt generalizing boundFlt with
  | constBool b =>
    simp only [bindW12OuterFilter, Option.some.injEq] at hBind
    subst hBind
    rfl
  | colLitEq c v =>
    simp only [bindW12OuterFilter, Option.some.injEq] at hBind
    subst hBind
    rfl
  | cmpOuter lhsCol op refName depth =>
    simp only [bindW12OuterFilter] at hBind
    split at hBind
    · contradiction
    · cases hm : mapping refName with
      | none => rw [hm] at hBind; contradiction
      | some bc =>
        rw [hm] at hBind
        simp only [Option.some.injEq] at hBind
        subst hBind
        simp only [evalW12OuterFilter, hMap refName bc hm]
  | and l r ihl ihr =>
    simp only [bindW12OuterFilter] at hBind
    cases hl : bindW12OuterFilter mapping l with
    | none => rw [hl] at hBind; contradiction
    | some l' =>
      cases hr : bindW12OuterFilter mapping r with
      | none => rw [hl, hr] at hBind; contradiction
      | some r' =>
        rw [hl, hr] at hBind
        simp only [Option.some.injEq] at hBind
        subst hBind
        simp only [evalW12OuterFilter, ihl l' hl, ihr r' hr]
  | or l r ihl ihr =>
    simp only [bindW12OuterFilter] at hBind
    cases hl : bindW12OuterFilter mapping l with
    | none => rw [hl] at hBind; contradiction
    | some l' =>
      cases hr : bindW12OuterFilter mapping r with
      | none => rw [hl, hr] at hBind; contradiction
      | some r' =>
        rw [hl, hr] at hBind
        simp only [Option.some.injEq] at hBind
        subst hBind
        simp only [evalW12OuterFilter, ihl l' hl, ihr r' hr]
  | not inner ih =>
    simp only [bindW12OuterFilter] at hBind
    cases hi : bindW12OuterFilter mapping inner with
    | none => rw [hi] at hBind; contradiction
    | some i' =>
      rw [hi] at hBind
      simp only [Option.some.injEq] at hBind
      subst hBind
      simp only [evalW12OuterFilter, ih i' hi]

-- Theorem 22: Binding strictly rejects nested `OuterRef` (`depth != 1`) or unmapped outer names.
theorem outerCol_binding_rejects_bad_depth_or_missing
    (mapping : String → Option String) (lhsCol refName : String) (op : W12CmpOp) (depth : Nat) :
    (depth ≠ 1 → bindW12OuterFilter mapping (.cmpOuter lhsCol op refName depth) = none) ∧
    (mapping refName = none → bindW12OuterFilter mapping (.cmpOuter lhsCol op refName 1) = none) := by
  constructor
  · intro hNe
    have hBne : (depth != 1) = true := bne_iff_ne.mpr hNe
    simp [bindW12OuterFilter, hBne]
  · intro hNone
    simp [bindW12OuterFilter, hNone]

/-! ### Part 5: `_flush_deferred_filter` Equivalence & Annotated Queryset Gate -/

-- Theorem 23: Stashing a deferred filter and flushing it via `_flush_deferred_filter` yields the
-- exact same query plan state as applying the filter immediately.
theorem flush_deferred_filter_equiv_direct
    (qs : W12QsState) (f : W12DeferredFilter) :
    flushDeferredFilter (stashDeferredFilter qs f) = applyFilterImmediate qs f := by
  rfl

-- Theorem 24: `_flush_deferred_filter` is idempotent (a second flush is a no-op).
theorem flush_deferred_filter_idempotent (qs : W12QsState) :
    flushDeferredFilter (flushDeferredFilter qs) = flushDeferredFilter qs := by
  cases qs with
  | mk applied mv defF =>
    cases defF with
    | none => rfl
    | some f => rfl

-- Theorem 25: On a plain annotated queryset (no agg/group_by/window/filtered_rel/deferred_outer),
-- filtering on a regular model field not in `annotations` is allowed on the Rust fast path.
theorem annotated_regular_field_filter_allowed
    (anns : List String) (firstSeg : String)
    (hNotAnn : anns.contains firstSeg = false) :
    w12AnnotatedFastFilterAllowed
      { annotations := anns, hasAggAnnotations := false, hasGroupBy := false,
        hasWindow := false, hasFilteredRels := false, hasOuterRefDeferred := false }
      firstSeg = true := by
  unfold w12AnnotatedFastFilterAllowed
  simp only [hNotAnn]
  rfl

-- Theorem 26: Filtering on an annotated alias, or on any queryset with aggregate annotations,
-- GROUP BY, window annotations, FilteredRelation, or deferred OuterRef, strictly forces fallback.
theorem annotated_shadowed_or_agg_or_window_forces_fallback
    (flags : W12AnnotatedQsFlags) (firstSeg : String)
    (hDisq :
      flags.annotations.contains firstSeg = true ∨
      flags.hasAggAnnotations = true ∨
      flags.hasGroupBy = true ∨
      flags.hasWindow = true ∨
      flags.hasFilteredRels = true ∨
      flags.hasOuterRefDeferred = true) :
    w12AnnotatedFastFilterAllowed flags firstSeg = false := by
  unfold w12AnnotatedFastFilterAllowed
  rcases hDisq with h | h | h | h | h | h
  · simp only [h, Bool.not_true, Bool.and_false]
  · simp only [h, Bool.not_true, Bool.false_and]
  · simp only [h, Bool.not_true, Bool.and_false, Bool.false_and]
  · simp only [h, Bool.not_true, Bool.and_false, Bool.false_and]
  · simp only [h, Bool.not_true, Bool.and_false, Bool.false_and]
  · simp only [h, Bool.not_true, Bool.and_false, Bool.false_and]

#print axioms m2mHop_valid_order
#print axioms m2mHop_distinct_keys
#print axioms revFk_multi_valued_iff_not_o2o
#print axioms m2m_only_through_hop_multi_valued
#print axioms revM2mChain_valid_order
#print axioms m2m_isnull_false_promotes_through_inner
#print axioms mvSigOverlaps_refl
#print axioms mvSigOverlaps_symm
#print axioms mvSigOverlaps_same_table_col_collision
#print axioms disjoint_mv_filters_commute
#print axioms overlapping_mv_fast_filter_forces_fallback
#print axioms negated_mv_fast_filter_forces_fallback_unless_join_on
#print axioms empty_inSubquery_always_false_3vl
#print axioms negated_empty_inSubquery_always_true_3vl
#print axioms negated_nonempty_inSubquery_null_guard_3vl
#print axioms empty_exists_and_negated_exists_3vl
#print axioms exists_never_unknown_3vl
#print axioms kindsComparable_symm
#print axioms exprCmp_f_null_guard_lhs_and_rhs_3vl
#print axioms exprCmp_outerRef_null_guard_lhs_only_3vl
#print axioms outerCol_binding_preserves_eval
#print axioms outerCol_binding_rejects_bad_depth_or_missing
#print axioms flush_deferred_filter_equiv_direct
#print axioms flush_deferred_filter_idempotent
#print axioms annotated_regular_field_filter_allowed
#print axioms annotated_shadowed_or_agg_or_window_forces_fallback

end Stochelo
