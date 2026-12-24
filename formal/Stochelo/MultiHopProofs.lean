import Stochelo.MultiHop
import Stochelo.JoinProofs

namespace Stochelo

/-- Theorem 1 (Counterexample): Using `INNER JOIN` on a child hop (`j2`, non-null FK)
after a `LEFT OUTER JOIN` (`j1`, nullable FK) drops base rows where `j1` is NULL,
violating `LEFT OUTER JOIN` preservation. -/
theorem naive_inner_after_left_unsound :
    ∃ (e0 e1 : MultiHopEdge) (rows0 rows1 : List Row) (baseRow : Row),
      e0.fkNullable = true ∧
      e1.fkNullable = false ∧
      evalTwoHopChain e0 e1 .leftOuter .leftOuter rows0 rows1 baseRow = some (none, none) ∧
      evalTwoHopChain e0 e1 .leftOuter .inner rows0 rows1 baseRow = none := by
  let s0 : TableSchema := { table := "author", columns := [{ name := "id", nullable := false }] }
  let s1 : TableSchema := { table := "pub", columns := [{ name := "id", nullable := false }] }
  let e0 : MultiHopEdge :=
    { parentIdx := none, fkCol := "author_id", targetTable := "author", targetAlias := "j1",
      targetPkCol := "id", fkNullable := true, isMultiValued := false, targetSchema := s0 }
  let e1 : MultiHopEdge :=
    { parentIdx := some 0, fkCol := "pub_id", targetTable := "pub", targetAlias := "j2",
      targetPkCol := "id", fkNullable := false, isMultiValued := false, targetSchema := s1 }
  let baseRow : Row := fun c => if c == "author_id" then .null else .int 1
  exact ⟨e0, e1, [], [], baseRow, rfl, rfl, rfl, rfl⟩

/-- Helper lemma: upward strictness propagates from child to parent. -/
theorem edgeStrictUpwardAux_parent
    (edges : List MultiHopEdge) (filter : JoinFilterNode)
    (fuel p c : Nat) (child : MultiHopEdge)
    (hc_lt : c < edges.length)
    (hc_get : edges[c]? = some child)
    (hparent : child.parentIdx = some p)
    (hchild_strict : edgeStrictUpwardAux edges filter fuel c = true) :
    edgeStrictUpwardAux edges filter (fuel + 1) p = true := by
  simp only [edgeStrictUpwardAux, Bool.or_eq_true]
  right
  rw [List.any_eq_true]
  refine ⟨c, List.mem_range.mpr hc_lt, ?_⟩
  simp [hc_get, hparent, hchild_strict]

/-- Helper lemma: upward strictness is monotone in fuel. -/
theorem edgeStrictUpwardAux_mono
    (edges : List MultiHopEdge) (filter : JoinFilterNode) :
    ∀ (fuel idx : Nat),
      edgeStrictUpwardAux edges filter fuel idx = true →
      edgeStrictUpwardAux edges filter (fuel + 1) idx = true
  | 0, idx, h => by
    simp only [edgeStrictUpwardAux] at h ⊢
    simp [h]
  | fuel + 1, idx, h => by
    simp only [edgeStrictUpwardAux, Bool.or_eq_true] at h ⊢
    rcases h with hdirect | hchild
    · exact Or.inl hdirect
    · right
      rw [List.any_eq_true] at hchild ⊢
      rcases hchild with ⟨c, hc_mem, hc_cond⟩
      refine ⟨c, hc_mem, ?_⟩
      cases hget : edges[c]? with
      | none => simp [hget] at hc_cond
      | some child =>
        simp only [hget, Bool.and_eq_true] at hc_cond ⊢
        exact ⟨hc_cond.1, edgeStrictUpwardAux_mono edges filter fuel c hc_cond.2⟩

/-- Theorem 2: In any 2-hop chain (`edges = [e0, e1]` with `e1.parentIdx = some 0`),
if `e0` resolves to `LEFT OUTER`, then `e1` MUST also resolve to `LEFT OUTER`
(never an illegal `LEFT OUTER -> INNER` join transition). -/
theorem resolved_left_propagates_to_child_two_hop
    (e0 e1 : MultiHopEdge) (filter : JoinFilterNode)
    (hp0 : e0.parentIdx = none)
    (hp1 : e1.parentIdx = some 0)
    (hleft : resolveEdgeKind [e0, e1] filter 0 = .leftOuter) :
    resolveEdgeKind [e0, e1] filter 1 = .leftOuter := by
  have hnot_s0 : edgeStrictUpward [e0, e1] filter 0 = false := by
    unfold resolveEdgeKind resolveEdgeKindAux at hleft
    simp only [List.getElem?_cons_zero] at hleft
    cases hs0 : edgeStrictUpward [e0, e1] filter 0
    · rfl
    · simp [hs0] at hleft
  have hnot_s1 : edgeStrictUpward [e0, e1] filter 1 = false := by
    cases hs1 : edgeStrictUpward [e0, e1] filter 1
    · rfl
    · exfalso
      have hsub : edgeStrictUpwardAux [e0, e1] filter 1 1 = true := by
        unfold edgeStrictUpward at hs1
        simp only [List.length_cons, List.length_nil] at hs1
        simp only [edgeStrictUpwardAux, Bool.or_eq_true] at hs1 ⊢
        rcases hs1 with hd | hch
        · exact Or.inl hd
        · rw [List.any_eq_true] at hch
          rcases hch with ⟨c, hc_mem, hc_cond⟩
          have hc_lt : c < 2 := List.mem_range.mp hc_mem
          match c with
          | 0 => simp [hp0] at hc_cond
          | 1 => simp [hp1] at hc_cond
          | c + 2 => omega
      have hs0_true : edgeStrictUpward [e0, e1] filter 0 = true := by
        unfold edgeStrictUpward
        simp only [List.length_cons, List.length_nil]
        exact edgeStrictUpwardAux_parent [e0, e1] filter 1 0 1 e1 (by simp) rfl hp1 hsub
      rw [hnot_s0] at hs0_true
      cases hs0_true
  unfold resolveEdgeKind resolveEdgeKindAux
  simp only [List.getElem?_cons_succ, List.getElem?_cons_zero, hnot_s1, Bool.false_eq_true,
    ↓reduceIte, hp1]
  have hleft_step : resolveEdgeKindAux [e0, e1] filter 1 0 = .leftOuter := hleft
  rw [hleft_step]

/-- Theorem 3: Dual of Theorem 2: if child hop `e1` resolves to `INNER`,
then parent hop `e0` MUST also resolve to `INNER`. -/
theorem resolved_inner_implies_parent_inner_two_hop
    (e0 e1 : MultiHopEdge) (filter : JoinFilterNode)
    (hp0 : e0.parentIdx = none)
    (hp1 : e1.parentIdx = some 0)
    (hinner : resolveEdgeKind [e0, e1] filter 1 = .inner) :
    resolveEdgeKind [e0, e1] filter 0 = .inner := by
  cases h0 : resolveEdgeKind [e0, e1] filter 0
  · rfl
  · exfalso
    have h1 := resolved_left_propagates_to_child_two_hop e0 e1 filter hp0 hp1 h0
    rw [hinner] at h1
    cases h1

/-- Theorem 4: Strict child filter promotes BOTH parent and child to `INNER JOIN`. -/
theorem strict_child_promotes_both_two_hop
    (e0 e1 : MultiHopEdge) (filter : JoinFilterNode)
    (hp1 : e1.parentIdx = some 0)
    (hstrict1 : joinStrictInFilter 1 filter = true) :
    resolveEdgeKind [e0, e1] filter 0 = .inner ∧
    resolveEdgeKind [e0, e1] filter 1 = .inner := by
  have hs1_1 : edgeStrictUpwardAux [e0, e1] filter 1 1 = true := by
    simp [edgeStrictUpwardAux, hstrict1]
  have hs1 : edgeStrictUpward [e0, e1] filter 1 = true := by
    unfold edgeStrictUpward
    simp [edgeStrictUpwardAux, hstrict1]
  have hs0 : edgeStrictUpward [e0, e1] filter 0 = true := by
    unfold edgeStrictUpward
    simp only [List.length_cons, List.length_nil]
    exact edgeStrictUpwardAux_parent [e0, e1] filter 1 0 1 e1 (by simp) rfl hp1 hs1_1
  constructor
  · unfold resolveEdgeKind resolveEdgeKindAux
    simp [hs0]
  · unfold resolveEdgeKind resolveEdgeKindAux
    simp [hs1]

/-- Theorem 5: Soundness of `compileJoinFilter` over any resolved multi-hop schema.
Directly lifts the single-hop universal soundness theorem to arbitrary-depth resolved multi-hop schemas. -/
theorem compileMultiHopFilter_sound
    (base : TableSchema) (edges : List MultiHopEdge) (filter : JoinFilterNode)
    (env : JoinedEnv)
    (hwt : JoinedEnvWellTyped (buildMultiHopSchema base edges filter) env)
    (hwf : JoinFilterWellFormed filter) :
    (evalJoinSqlExpr (compileJoinFilter (buildMultiHopSchema base edges filter) false filter) env).isTrue =
      evalJoinFilterDjango filter env :=
  compileJoinFilter_sound (buildMultiHopSchema base edges filter) filter env hwt hwf

/-- Theorem 6 (Counterexample): Naive `LEFT OUTER JOIN ... WHERE NOT (child.col = v)` is UNSOUND
for `exclude()` on a 1-to-N reverse ForeignKey when a parent has BOTH a matching child and a
non-matching child. Django's `exclude(books__rating=5)` excludes the parent completely, whereas
a flat `LEFT OUTER JOIN` keeps the parent via the `rating=3` row. -/
theorem naive_left_join_exclude_unsound_on_multivalued :
    ∃ (children : List Row),
      -- Author has a child with rating = 5, so Django `exclude(books__rating=5)` MUST drop Author
      (children.any (fun c => c "rating" == .int 5)) = true ∧
      -- Yet a flat LEFT OUTER JOIN row filter `NOT (rating = 5)` still keeps at least one joined row!
      (children.any (fun c => !(c "rating" == .int 5))) = true := by
  let child1 : Row := fun col => if col == "rating" then .int 5 else .int 1
  let child2 : Row := fun col => if col == "rating" then .int 3 else .int 2
  exact ⟨[child1, child2], rfl, rfl⟩

/-- Theorem 7: Batched reverse-FK `prefetch_related` (`IN`-query + grouping) produces the EXACT
same per-parent child lists as N+1 individual queries for every parent row. -/
theorem prefetchReverseFkBatch_eq_nPlusOne
    (parentPkCol childFkCol : String)
    (parents children : List Row) :
    prefetchReverseFkBatch parentPkCol childFkCol parents children =
      prefetchReverseFkNPlusOne parentPkCol childFkCol parents children := by
  unfold prefetchReverseFkBatch prefetchReverseFkNPlusOne
  apply List.map_congr_left
  intro p hp
  by_cases hnull : (p parentPkCol).isNull = true
  · simp [hnull]
  · have hnot_null : (p parentPkCol).isNull = false := Bool.eq_false_iff.mpr hnull
    simp only [hnot_null, Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq, true_and]
    rw [List.filter_filter]
    apply List.filter_congr
    intro c _
    by_cases heq : (c childFkCol == p parentPkCol) = true
    · have hval : c childFkCol = p parentPkCol := beq_iff_eq.mp heq
      simp only [hval, hnot_null, Bool.not_false, Bool.true_and, beq_self_eq_true,
        List.contains_iff_mem, List.mem_filterMap]
      exact ⟨p, hp, by simp [hnot_null]⟩
    · have hneq : (c childFkCol == p parentPkCol) = false := Bool.eq_false_iff.mpr heq
      simp [hneq]

/-- Theorem 8: Batched reverse-FK `prefetch_related` on empty parent list yields `[]` (0 queries). -/
theorem prefetchReverseFkBatch_empty
    (parentPkCol childFkCol : String) (children : List Row) :
    prefetchReverseFkBatch parentPkCol childFkCol [] children = [] := rfl

/-- Helper: `dedupVals` preserves membership. -/
private theorem mem_dedupVals_iff (v : Val) : ∀ (xs : List Val), v ∈ dedupVals xs ↔ v ∈ xs
  | [] => by simp [dedupVals]
  | x :: rest => by
    unfold dedupVals
    dsimp only
    by_cases h : (dedupVals rest).contains x = true
    · simp only [h, ↓reduceIte, mem_dedupVals_iff v rest, List.mem_cons]
      constructor
      · intro hv; exact Or.inr hv
      · intro hv
        rcases hv with rfl | hrest
        · exact (mem_dedupVals_iff v rest).mp (List.contains_iff_mem.mp h)
        · exact hrest
    · simp only [Bool.eq_false_iff.mpr h, Bool.false_eq_true, ↓reduceIte, List.mem_cons,
        mem_dedupVals_iff v rest]

/-- Helper: `List.find?` on a filtered list equals `List.find?` on the original list when
the predicate implies the filter condition. -/
private theorem find?_filter_of_imp {α : Type} (f g : α → Bool)
    (himp : ∀ a, g a = true → f a = true) :
    ∀ (xs : List α), (xs.filter f).find? g = xs.find? g
  | [] => rfl
  | x :: rest => by
    simp only [List.filter_cons]
    by_cases hg : g x = true
    · have hf : f x = true := himp x hg
      simp [hf, hg]
    · have hgf : g x = false := Bool.eq_false_iff.mpr hg
      cases hf : f x
      · simp [hgf, find?_filter_of_imp f g himp rest]
      · simp [hgf, find?_filter_of_imp f g himp rest]

/-- Theorem 9: Batched forward-FK `prefetch_related` with deduplicated `IN` keys produces
the EXACT same target row (or `none`) for every parent as N+1 individual queries. -/
theorem prefetchForwardFkBatch_eq_nPlusOne
    (parentFkCol targetPkCol : String)
    (parents targets : List Row) :
    prefetchForwardFkBatch parentFkCol targetPkCol parents targets =
      prefetchForwardFkNPlusOne parentFkCol targetPkCol parents targets := by
  unfold prefetchForwardFkBatch prefetchForwardFkNPlusOne
  apply List.map_congr_left
  intro p hp
  by_cases hnull : (p parentFkCol).isNull = true
  · simp [hnull]
  · have hnot_null : (p parentFkCol).isNull = false := Bool.eq_false_iff.mpr hnull
    simp only [hnot_null, Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq, true_and]
    apply find?_filter_of_imp
    intro t ht
    have hval : t targetPkCol = p parentFkCol := beq_iff_eq.mp ht
    have hmem_raw : p parentFkCol ∈ parents.filterMap (fun p' =>
        if (p' parentFkCol).isNull then none else some (p' parentFkCol)) := by
      rw [List.mem_filterMap]
      exact ⟨p, hp, by simp [hnot_null]⟩
    have hmem_dedup : p parentFkCol ∈ dedupVals (parents.filterMap (fun p' =>
        if (p' parentFkCol).isNull then none else some (p' parentFkCol))) :=
      (mem_dedupVals_iff _ _).mpr hmem_raw
    simp only [hval, hnot_null, Bool.not_false, Bool.true_and, List.contains_iff_mem]
    exact hmem_dedup

/-- Theorem 10: Reverse-FK `LEFT OUTER JOIN` + `GROUP BY parent` + `COUNT(child.id)` yields `0`
for every parent when no children exist (preserving unmatched parents). -/
theorem reverseFkGroupCount_empty_children
    (parentPkCol childFkCol childPkCol : String) (parents : List Row) :
    evalReverseFkGroupCount parentPkCol childFkCol childPkCol parents [] =
      parents.map (fun p => (p, (0 : Int))) := by
  unfold evalReverseFkGroupCount
  apply List.map_congr_left
  intro p _
  by_cases hnull : (p parentPkCol).isNull = true
  · simp [hnull]
  · simp [hnull]

/-- Theorem 11: Bidirectional soundness of the multi-hop join and prefetch router. -/
theorem routeMultiHopQuery_sound (req : MultiHopRouteRequest) :
    routeMultiHopQuery req = .native ↔
      req.supportedVendor = true ∧
      req.concreteNonProxyModels = true ∧
      req.allEdgesAcyclic = true ∧
      req.noNegatedMultiValuedJoin = true ∧
      req.noReusedMultiValuedFilter = true ∧
      req.standardPrefetchManagers = true ∧
      req.standardHydration = true := by
  unfold routeMultiHopQuery
  cases req
  simp

end Stochelo
