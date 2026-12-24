import Stochelo.PgContribDjango6

namespace Stochelo.PgContribDjango6

/-!
# PostgreSQL Contrib & Django 6.0 Proofs (`PgContribDjango6Proofs.lean`)

24 machine-checked theorems covering PostgreSQL contrib and Django 6.0 model feature invariants
(complete proofs, standard axioms only):
1.  `generated_field_included_in_select`
2.  `generated_field_excluded_from_insert`
3.  `generated_field_excluded_from_update`
4.  `generated_field_returned_on_insert`
5.  `generated_field_not_returned_when_backend_disallows_returning`
6.  `generated_field_returned_on_update_when_referenced`
7.  `generated_field_not_returned_on_update_when_unreferenced`
8.  `composite_pk_pair_eq_iff`
9.  `composite_pk_tuple_list_eq_iff`
10. `composite_pk_pair_in_iff`
11. `composite_pk_pair_in_empty_is_false`
12. `composite_pk_lex_lt_irrefl_and_trans`
13. `composite_pk_lex_le_iff_lt_or_eq`
14. `composite_pk_tuple_null_disjoint_from_not_null`
15. `empty_range_contains_no_element`
16. `canonical_empty_contains_no_element`
17. `range_contains_reflexive_and_transitive`
18. `empty_range_contained_by_any`
19. `range_contains_iff_contained_by`
20. `range_overlap_symmetric_and_empty_never_overlaps`
21. `nonempty_contains_implies_overlap`
22. `fully_lt_disjoint_from_overlap_and_dual_to_fully_gt`
23. `pg_executes_all_contrib_aggs_and_sqlite_gates_pg_only_and_distinct`
24. `agg_sql_function_name_injective_and_coalesce_iff_default`
-/

/-! ### Part 1: GeneratedField Invariants -/

theorem generated_field_included_in_select
    (fields : List ModelFieldMeta)
    (f : ModelFieldMeta)
    (hMem : f ∈ fields) :
    f.name ∈ selectColumns fields := by
  simp only [selectColumns, List.mem_map]
  exact ⟨f, hMem, rfl⟩

theorem generated_field_excluded_from_insert
    (fields : List ModelFieldMeta)
    (includePk : Bool)
    (col : String)
    (hUnique : ∀ f ∈ fields, f.name = col → f.isGenerated = true) :
    col ∉ insertColumns fields includePk := by
  simp only [insertColumns, List.mem_map, List.mem_filter, Bool.and_eq_true, Bool.not_eq_true']
  rintro ⟨f, ⟨hMem, hNotGen, _⟩, hName⟩
  have hGen := hUnique f hMem hName
  rw [hGen] at hNotGen
  exact Bool.false_ne_true hNotGen.symm

theorem generated_field_excluded_from_update
    (fields : List ModelFieldMeta)
    (targetNames : List String)
    (col : String)
    (hUnique : ∀ f ∈ fields, f.name = col → f.isGenerated = true) :
    col ∉ updateColumns fields targetNames := by
  simp only [updateColumns, List.mem_map, List.mem_filter, Bool.and_eq_true, Bool.not_eq_true']
  rintro ⟨f, ⟨hMem, ⟨_, hNotGen⟩, _⟩, hName⟩
  have hGen := hUnique f hMem hName
  rw [hGen] at hNotGen
  exact Bool.false_ne_true hNotGen.symm

theorem generated_field_returned_on_insert
    (fields : List ModelFieldMeta)
    (includePk : Bool)
    (f : ModelFieldMeta)
    (hMem : f ∈ fields)
    (hGen : f.isGenerated = true) :
    f.name ∈ insertReturningColumns fields includePk true := by
  simp only [insertReturningColumns, Bool.not_true, Bool.false_eq_true, ↓reduceIte,
    List.mem_append, List.mem_map, List.mem_filter]
  right
  exact ⟨f, ⟨hMem, hGen⟩, rfl⟩

theorem generated_field_not_returned_when_backend_disallows_returning
    (fields : List ModelFieldMeta)
    (includePk : Bool)
    (updatedNames : List String) :
    insertReturningColumns fields includePk false = [] ∧
    updateReturningColumns fields updatedNames false = [] := by
  simp [insertReturningColumns, updateReturningColumns]

theorem generated_field_returned_on_update_when_referenced
    (fields : List ModelFieldMeta)
    (updatedNames : List String)
    (f : ModelFieldMeta)
    (hMem : f ∈ fields)
    (hGen : f.isGenerated = true)
    (hRef : referencesAny f updatedNames = true) :
    f.name ∈ updateReturningColumns fields updatedNames true := by
  simp only [updateReturningColumns, Bool.not_true, Bool.false_eq_true, ↓reduceIte,
    List.mem_map, List.mem_filter, Bool.and_eq_true]
  exact ⟨f, ⟨hMem, hGen, hRef⟩, rfl⟩

theorem generated_field_not_returned_on_update_when_unreferenced
    (fields : List ModelFieldMeta)
    (updatedNames : List String)
    (col : String)
    (hUnref : ∀ f ∈ fields, f.name = col → referencesAny f updatedNames = false) :
    col ∉ updateReturningColumns fields updatedNames true := by
  simp only [updateReturningColumns, Bool.not_true, Bool.false_eq_true, ↓reduceIte,
    List.mem_map, List.mem_filter, Bool.and_eq_true]
  rintro ⟨f, ⟨hMem, _, hRef⟩, hName⟩
  have hFalse := hUnref f hMem hName
  rw [hFalse] at hRef
  exact Bool.false_ne_true hRef

/-! ### Part 2: CompositePrimaryKey Tuple Predicate Equivalence Proofs -/

theorem composite_pk_pair_eq_iff {α β : Type} [DecidableEq α] [DecidableEq β]
    (a x : α) (b y : β) :
    evalTuplePairEq (a, b) (x, y) = evalExpandedPairEq a b x y ∧
    (evalExpandedPairEq a b x y = true ↔ (a = x ∧ b = y)) := by
  constructor
  · simp [evalTuplePairEq, evalExpandedPairEq, Prod.mk.injEq]
  · simp [evalExpandedPairEq]

theorem composite_pk_tuple_list_eq_iff {α : Type} [DecidableEq α]
    (lhs rhs : List α) :
    evalTupleListEq lhs rhs = true ↔ lhs = rhs := by
  induction lhs generalizing rhs with
  | nil =>
    cases rhs with
    | nil => simp [evalTupleListEq]
    | cons y ys => simp [evalTupleListEq]
  | cons x xs ih =>
    cases rhs with
    | nil => simp [evalTupleListEq]
    | cons y ys =>
      simp only [evalTupleListEq, Bool.and_eq_true, decide_eq_true_eq, List.cons.injEq]
      rw [ih ys]

theorem composite_pk_pair_in_iff {α β : Type} [DecidableEq α] [DecidableEq β]
    (a : α) (b : β) (pairs : List (α × β)) :
    evalTuplePairIn (a, b) pairs = evalExpandedPairIn a b pairs ∧
    (evalExpandedPairIn a b pairs = true ↔ ∃ p ∈ pairs, a = p.1 ∧ b = p.2) := by
  induction pairs with
  | nil =>
    simp [evalTuplePairIn, evalExpandedPairIn]
  | cons hd tl ih =>
    rcases hd with ⟨x, y⟩
    rcases ih with ⟨hEq, hMem⟩
    constructor
    · simp only [evalTuplePairIn, List.contains_cons, evalExpandedPairIn] at hEq ⊢
      rw [← hEq]
      by_cases h1 : a = x <;> by_cases h2 : b = y <;> simp [h1, h2]
    · simp only [evalExpandedPairIn, Bool.or_eq_true, Bool.and_eq_true, decide_eq_true_eq,
        List.mem_cons]
      rw [hMem]
      constructor
      · rintro (⟨h1, h2⟩ | ⟨p, hp, h1, h2⟩)
        · exact ⟨(x, y), Or.inl rfl, h1, h2⟩
        · exact ⟨p, Or.inr hp, h1, h2⟩
      · rintro ⟨p, rfl | hp, h1, h2⟩
        · exact Or.inl ⟨h1, h2⟩
        · exact Or.inr ⟨p, hp, h1, h2⟩

theorem composite_pk_pair_in_empty_is_false {α β : Type} [DecidableEq α] [DecidableEq β]
    (a : α) (b : β) :
    evalTuplePairIn (a, b) [] = false ∧ evalExpandedPairIn a b [] = false := by
  simp [evalTuplePairIn, evalExpandedPairIn]

theorem composite_pk_lex_lt_irrefl_and_trans (p q r : Int × Int) :
    ¬ lexPairLt p p ∧ (lexPairLt p q → lexPairLt q r → lexPairLt p r) := by
  constructor
  · intro h
    rcases h with h1 | ⟨_, h2⟩ <;> omega
  · intro h1 h2
    rcases h1 with h1a | ⟨h1e, h1b⟩ <;> rcases h2 with h2a | ⟨h2e, h2b⟩
    · exact Or.inl (by omega)
    · exact Or.inl (by omega)
    · exact Or.inl (by omega)
    · exact Or.inr ⟨by omega, by omega⟩

theorem composite_pk_lex_le_iff_lt_or_eq (p q : Int × Int) :
    lexPairLe p q ↔ (lexPairLt p q ∨ p = q) := by
  rcases p with ⟨a, b⟩
  rcases q with ⟨x, y⟩
  simp only [lexPairLe, lexPairLt, Prod.mk.injEq]
  constructor
  · rintro (h | ⟨he, hle⟩)
    · exact Or.inl (Or.inl h)
    · by_cases hlt : b < y
      · exact Or.inl (Or.inr ⟨he, hlt⟩)
      · exact Or.inr ⟨he, by omega⟩
  · rintro ((h | ⟨he, hlt⟩) | ⟨he1, he2⟩)
    · exact Or.inl h
    · exact Or.inr ⟨he, by omega⟩
    · exact Or.inr ⟨he1, by omega⟩

theorem composite_pk_tuple_null_disjoint_from_not_null {α β : Type}
    (p : Option α × Option β) :
    ¬(tuplePairAllNull p = true ∧ tuplePairAllNotNull p = true) := by
  rcases p with ⟨a, b⟩
  cases a <;> cases b <;> simp [tuplePairAllNull, tuplePairAllNotNull]

/-! ### Part 3: PostgreSQL Range Axiom Proofs -/

theorem empty_range_contains_no_element (r : PgIntRange) (x : Int)
    (hEmpty : r.empty = true) :
    inRange r x = false := by
  simp [inRange, hEmpty]

theorem canonical_empty_contains_no_element (r : PgIntRange) (x : Int)
    (hEmpty : isCanonicalEmpty r = true) :
    inRange r x = false := by
  rcases r with ⟨emp, lo, hi, linc, uinc⟩
  cases emp
  · cases lo with
    | none => simp [isCanonicalEmpty] at hEmpty
    | some l =>
      cases hi with
      | none => simp [isCanonicalEmpty] at hEmpty
      | some u =>
        simp only [isCanonicalEmpty, Bool.false_eq_true, ↓reduceIte, Bool.or_eq_true,
          Bool.and_eq_true, decide_eq_true_eq, Bool.not_eq_true'] at hEmpty
        simp only [inRange, Bool.not_false, Bool.true_and, lowerBoundOk, upperBoundOk]
        cases linc <;> cases uinc <;> simp_all <;>
          (by_cases h1 : l ≤ x <;> by_cases h2 : l < x <;> by_cases h3 : x ≤ u <;> by_cases h4 : x < u <;>
            simp_all <;> omega)
  · simp [inRange]

theorem range_contains_reflexive_and_transitive (a b c : PgIntRange) :
    rangeContainsRange a a ∧
    (rangeContainsRange a b → rangeContainsRange b c → rangeContainsRange a c) := by
  constructor
  · intro x hx
    exact hx
  · intro hab hbc x hx
    exact hab x (hbc x hx)

theorem empty_range_contained_by_any (a b : PgIntRange) (hEmpty : b.empty = true) :
    rangeContainsRange a b := by
  intro x hx
  have hFalse := empty_range_contains_no_element b x hEmpty
  rw [hFalse] at hx
  exact False.elim (Bool.false_ne_true hx)

theorem range_contains_iff_contained_by (a b : PgIntRange) :
    rangeContainsRange a b ↔ rangeContainedBy b a := by
  rfl

theorem range_overlap_symmetric_and_empty_never_overlaps (a b : PgIntRange) :
    (rangeOverlaps a b ↔ rangeOverlaps b a) ∧
    (a.empty = true → ¬ rangeOverlaps a b) := by
  constructor
  · constructor
    · rintro ⟨x, ha, hb⟩
      exact ⟨x, hb, ha⟩
    · rintro ⟨x, hb, ha⟩
      exact ⟨x, ha, hb⟩
  · intro hEmpty hOv
    rcases hOv with ⟨x, ha, _⟩
    have hFalse := empty_range_contains_no_element a x hEmpty
    rw [hFalse] at ha
    exact Bool.false_ne_true ha

theorem nonempty_contains_implies_overlap (a b : PgIntRange)
    (hNonEmpty : rangeNonEmpty b)
    (hSub : rangeContainsRange a b) :
    rangeOverlaps a b := by
  rcases hNonEmpty with ⟨x, hbx⟩
  exact ⟨x, hSub x hbx, hbx⟩

theorem fully_lt_disjoint_from_overlap_and_dual_to_fully_gt (a b : PgIntRange) :
    (rangeFullyLt a b → ¬ rangeOverlaps a b) ∧
    (rangeFullyLt a b ↔ rangeFullyGt b a) := by
  constructor
  · intro hLt hOv
    rcases hOv with ⟨x, ha, hb⟩
    have hSelf := hLt x x ha hb
    omega
  · constructor
    · intro hLt x y hb ha
      exact hLt y x ha hb
    · intro hGt x y ha hb
      exact hGt y x hb ha

/-! ### Part 4: PostgreSQL Contrib Aggregate Routing Soundness Proofs -/

theorem pg_executes_all_contrib_aggs_and_sqlite_gates_pg_only_and_distinct
    (spec : AggCallSpec) :
    canExecuteAggNatively .postgresql spec = true ∧
    (isPgOnlyAgg spec.agg = true → canExecuteAggNatively .sqlite spec = false) ∧
    (spec.agg = .stringAgg → spec.distinct = true → canExecuteAggNatively .sqlite spec = false) ∧
    (spec.agg = .stringAgg → spec.distinct = false → canExecuteAggNatively .sqlite spec = true) ∧
    (∀ d, canExecuteAggNatively d spec = true → spec.agg = .stringAgg → spec.distinct = true → d = .postgresql) := by
  rcases spec with ⟨agg, dist, ord, flt, defl⟩
  cases agg <;> cases dist <;> simp [canExecuteAggNatively, isPgOnlyAgg, requiresDistinctMultiArg, supportsDistinctMultiArg]
  intro d hExec
  cases d <;> simp_all

theorem agg_sql_function_name_injective_and_coalesce_iff_default
    (a b : PgContribAgg)
    (spec : AggCallSpec) :
    (sqlAggFunctionName a = sqlAggFunctionName b → a = b) ∧
    (wrapsWithCoalesce spec = true ↔ spec.hasDefault = true) := by
  constructor
  · cases a <;> cases b <;> decide
  · simp [wrapsWithCoalesce]

#print axioms generated_field_included_in_select
#print axioms generated_field_excluded_from_insert
#print axioms generated_field_excluded_from_update
#print axioms generated_field_returned_on_insert
#print axioms generated_field_returned_on_update_when_referenced
#print axioms generated_field_not_returned_on_update_when_unreferenced
#print axioms composite_pk_pair_eq_iff
#print axioms composite_pk_tuple_list_eq_iff
#print axioms composite_pk_pair_in_iff
#print axioms composite_pk_lex_lt_irrefl_and_trans
#print axioms composite_pk_lex_le_iff_lt_or_eq
#print axioms empty_range_contains_no_element
#print axioms canonical_empty_contains_no_element
#print axioms range_contains_reflexive_and_transitive
#print axioms empty_range_contained_by_any
#print axioms range_overlap_symmetric_and_empty_never_overlaps
#print axioms nonempty_contains_implies_overlap
#print axioms fully_lt_disjoint_from_overlap_and_dual_to_fully_gt
#print axioms pg_executes_all_contrib_aggs_and_sqlite_gates_pg_only_and_distinct
#print axioms agg_sql_function_name_injective_and_coalesce_iff_default

end Stochelo.PgContribDjango6
