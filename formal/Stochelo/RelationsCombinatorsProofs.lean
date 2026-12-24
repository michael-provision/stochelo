import Stochelo.RelationsCombinators
import Stochelo.AdvancedExprProofs

namespace Stochelo

/-- Theorem 1: Correlated anti-join `NOT EXISTS (SELECT 1 FROM child WHERE child.fk = parent.pk AND P(child))`
is EXACTLY equivalent to Django 2-valued exclusion on 1-to-N reverse ForeignKeys,
for every parent row (including NULL keys), every child list, and every child predicate. -/
theorem antiJoin_not_exists_eq_django_exclude
    (parentPkCol childFkCol : String)
    (children : List Row) (pred : Row → Bool) (parent : Row) :
    (evalAntiJoinSql parentPkCol childFkCol children pred parent).isTrue =
      evalDjangoReverseFkExclude parentPkCol childFkCol children pred parent := by
  unfold evalAntiJoinSql evalDjangoReverseFkExclude
  rw [exists_always_definite]
  unfold evalExistsSubquery
  by_cases hnull : (parent parentPkCol).isNull = true
  · simp [hnull]
  · have hnn : (parent parentPkCol).isNull = false := Bool.eq_false_iff.mpr hnull
    simp only [hnn, Bool.false_eq_true, ↓reduceIte, Bool.not_false, Bool.true_and]
    congr 1
    induction children with
    | nil => rfl
    | cons c rest ih =>
      simp only [List.filter_cons, List.any_cons]
      by_cases hmatch : (c childFkCol == parent parentPkCol) = true
      · simp only [hmatch, Bool.true_and, ↓reduceIte, List.any_cons, ih]
      · have hmf : (c childFkCol == parent parentPkCol) = false := Bool.eq_false_iff.mpr hmatch
        simp only [hmf, Bool.false_and, Bool.false_eq_true, ↓reduceIte, Bool.false_or, ih]

/-- Theorem 2: Anti-join `NOT EXISTS` resolves the flat `LEFT OUTER JOIN` multi-valued `exclude()` counterexample:
when a parent has BOTH a matching child (`rating = 5`) and a non-matching child (`rating = 3`),
`NOT EXISTS` drops the parent (`false`), while a parent with no children is preserved (`true`). -/
theorem antiJoin_resolves_multivalued_counterexample :
    ∃ (parent : Row) (children : List Row),
      (evalAntiJoinSql "id" "author_id" children (fun c => c "rating" == .int 5) parent).isTrue = false ∧
      (evalAntiJoinSql "id" "author_id" [] (fun c => c "rating" == .int 5) parent).isTrue = true := by
  let parent : Row := fun col => if col == "id" then .int 1 else .null
  let child1 : Row := fun col => if col == "author_id" then .int 1 else if col == "rating" then .int 5 else .null
  let child2 : Row := fun col => if col == "author_id" then .int 1 else if col == "rating" then .int 3 else .null
  exact ⟨parent, [child1, child2], rfl, rfl⟩

/-- Theorem 3: A parent with zero children is ALWAYS preserved by anti-join `NOT EXISTS`,
regardless of the child predicate. -/
theorem antiJoin_preserves_childless_parent
    (parentPkCol childFkCol : String) (pred : Row → Bool) (parent : Row) :
    (evalAntiJoinSql parentPkCol childFkCol [] pred parent).isTrue = true := rfl

/-- Theorem 4: Soundness of 2-hop join across an auto-created ManyToMany through table:
a target row `tgt` appears in the 2-hop join expansion of `baseRow` if and only if
`tgt ∈ targetRows` and `m2mLinked` holds via some row in `throughRows`. -/
theorem m2m_through_join_sound
    (basePkCol throughFromCol throughToCol targetPkCol : String)
    (throughRows targetRows : List Row) (baseRow tgt : Row) :
    tgt ∈ evalM2mTwoHopJoin basePkCol throughFromCol throughToCol targetPkCol throughRows targetRows baseRow ↔
      tgt ∈ targetRows ∧
        m2mLinked basePkCol throughFromCol throughToCol targetPkCol throughRows baseRow tgt = true := by
  unfold evalM2mTwoHopJoin m2mLinked
  by_cases hnull : (baseRow basePkCol).isNull = true
  · simp [hnull]
  · have hnn : (baseRow basePkCol).isNull = false := Bool.eq_false_iff.mpr hnull
    simp only [hnn, Bool.false_eq_true, ↓reduceIte, Bool.not_false, Bool.true_and,
      List.mem_flatMap, List.mem_filter, Bool.and_eq_true, Bool.not_eq_true',
      List.any_eq_true]
    constructor
    · rintro ⟨t, ⟨ht_mem, hfrom, hto_nn⟩, htgt_mem, hpk_eq⟩
      have htpk_val : tgt targetPkCol = t throughToCol := beq_iff_eq.mp hpk_eq
      refine ⟨htgt_mem, ?_, ⟨t, ht_mem, hfrom, ?_⟩⟩
      · rw [htpk_val]; exact hto_nn
      · exact beq_iff_eq.mpr htpk_val.symm
    · rintro ⟨htgt_mem, htpk_nn, ⟨t, ht_mem, hfrom, hto_eq⟩⟩
      have hto_val : t throughToCol = tgt targetPkCol := beq_iff_eq.mp hto_eq
      refine ⟨t, ⟨ht_mem, hfrom, ?_⟩, htgt_mem, ?_⟩
      · rw [hto_val]; exact htpk_nn
      · exact beq_iff_eq.mpr hto_val.symm

/-- Helper: `dedupTuples` preserves membership. -/
private theorem mem_dedupTuples_iff (r : RowTuple) :
    ∀ (xs : List RowTuple), r ∈ dedupTuples xs ↔ r ∈ xs
  | [] => by simp [dedupTuples]
  | x :: rest => by
    unfold dedupTuples
    dsimp only
    by_cases h : (dedupTuples rest).contains x = true
    · simp only [h, ↓reduceIte, mem_dedupTuples_iff r rest, List.mem_cons]
      constructor
      · intro hr; exact Or.inr hr
      · intro hr
        rcases hr with rfl | hrest
        · exact (mem_dedupTuples_iff r rest).mp (List.contains_iff_mem.mp h)
        · exact hrest
    · simp only [Bool.eq_false_iff.mpr h, Bool.false_eq_true, ↓reduceIte, List.mem_cons,
        mem_dedupTuples_iff r rest]

/-- Helper: `dedupTuples` produces a duplicate-free list. -/
private theorem nodup_dedupTuples : ∀ (xs : List RowTuple), (dedupTuples xs).Nodup
  | [] => by simp [dedupTuples]
  | x :: rest => by
    unfold dedupTuples
    dsimp only
    by_cases h : (dedupTuples rest).contains x = true
    · simp only [h, ↓reduceIte]
      exact nodup_dedupTuples rest
    · have hf : (dedupTuples rest).contains x = false := Bool.eq_false_iff.mpr h
      simp only [hf, Bool.false_eq_true, ↓reduceIte, List.nodup_cons]
      refine ⟨?_, nodup_dedupTuples rest⟩
      intro hmem
      have hct : (dedupTuples rest).contains x = true := List.contains_iff_mem.mpr hmem
      rw [hf] at hct
      cases hct

/-- Theorem 5: `UNION ALL` preserves exact bag cardinality (`|xs ⊎ ys| = |xs| + |ys|`). -/
theorem union_all_length (xs ys : List RowTuple) :
    (evalUnionAll xs ys).length = xs.length + ys.length := by
  simp [evalUnionAll]

/-- Theorem 6: `UNION` (distinct) is sound: exact set-union membership AND duplicate-free output. -/
theorem union_dedup_sound (xs ys : List RowTuple) :
    (∀ r, r ∈ evalUnionDistinct xs ys ↔ r ∈ xs ∨ r ∈ ys) ∧
    (evalUnionDistinct xs ys).Nodup := by
  constructor
  · intro r
    unfold evalUnionDistinct
    rw [mem_dedupTuples_iff, List.mem_append]
  · exact nodup_dedupTuples (xs ++ ys)

/-- Theorem 7: `INTERSECT` is sound: exact set-intersection membership AND duplicate-free output. -/
theorem intersect_membership (xs ys : List RowTuple) :
    (∀ r, r ∈ evalIntersect xs ys ↔ r ∈ xs ∧ r ∈ ys) ∧
    (evalIntersect xs ys).Nodup := by
  constructor
  · intro r
    unfold evalIntersect
    rw [mem_dedupTuples_iff, List.mem_filter, List.contains_iff_mem]
  · exact nodup_dedupTuples _

/-- Theorem 8: `EXCEPT` (difference) is sound: exact set-difference membership AND duplicate-free output. -/
theorem difference_membership (xs ys : List RowTuple) :
    (∀ r, r ∈ evalDifference xs ys ↔ r ∈ xs ∧ r ∉ ys) ∧
    (evalDifference xs ys).Nodup := by
  constructor
  · intro r
    unfold evalDifference
    rw [mem_dedupTuples_iff, List.mem_filter]
    simp only [Bool.not_eq_true', Bool.eq_false_iff, ne_eq, List.contains_iff_mem]
  · exact nodup_dedupTuples _

/-- Theorem 9: Empty-branch short-circuit identities for SQL combinators:
`xs UNION ALL ∅ = xs`, `xs INTERSECT ∅ = ∅`, `∅ INTERSECT ys = ∅`, and `∅ EXCEPT ys = ∅`. -/
theorem combinator_empty_identities (xs ys : List RowTuple) :
    evalUnionAll xs [] = xs ∧
    evalIntersect xs [] = [] ∧
    evalIntersect [] ys = [] ∧
    evalDifference [] ys = [] := by
  refine ⟨List.append_nil xs, ?_, rfl, rfl⟩
  unfold evalIntersect
  have hflt : xs.filter (fun r => ([] : List RowTuple).contains r) = [] := by
    induction xs with
    | nil => rfl
    | cons _ _ _ => simp
  rw [hflt]
  rfl

/-- Theorem 10: Proxy model query equivalence: querying a proxy model over its concrete base
table under any predicate yields the exact same underlying data rows as querying the concrete
base table directly, while tagging every hydrated instance with the proxy model class. -/
theorem proxy_model_query_equiv
    (spec : ProxyModelSpec) (filter : FilterNode) (tableRows : List Row) :
    (evalProxyQuery spec filter tableRows).map HydratedModelRow.data =
      evalConcreteQuery filter tableRows ∧
    (∀ h ∈ evalProxyQuery spec filter tableRows, h.modelTag = spec.proxyName) := by
  unfold evalProxyQuery evalConcreteQuery
  constructor
  · rw [List.map_map]
    exact List.map_id _
  · intro h hh
    rw [List.mem_map] at hh
    rcases hh with ⟨r, _, rfl⟩
    rfl

/-- Theorem 11: Bidirectional soundness of the relations and combinators router. -/
theorem routeRelationsCombinatorsQuery_sound (req : RelationsCombinatorsRouteRequest) :
    routeRelationsCombinatorsQuery req = .native ↔
      req.supportedVendor = true ∧
      req.concreteOrSingleTableProxyModel = true ∧
      req.validMultiHopOrM2mPaths = true ∧
      req.antiJoinSingleDepthNoCollision = true ∧
      req.validCombinatorDialectRules = true ∧
      req.standardHydration = true := by
  unfold routeRelationsCombinatorsQuery
  cases req
  simp

end Stochelo
