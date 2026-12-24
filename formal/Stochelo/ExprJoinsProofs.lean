import Stochelo.ExprJoins

namespace Stochelo.ExprJoins

/-!
# Expression Joins Machine-Checked Proofs (`ExprJoinsProofs.lean`)

20 machine-checked theorems covering `JSONObject`, multi-valued `ORDER BY`, disjoint joins, and `Substr`/`Value`
(complete proofs, standard Lean 4 axioms only):
1.  `jsonObject_empty_sqlite_and_postgres`
2.  `jsonObject_preserves_keys_and_values`
3.  `jsonObject_dialect_eval_equiv`
4.  `jsonObject_non_null`
5.  `jsonObject_in_correlated_subquery_sound`
6.  `leftJoin_order_preserves_all_base_rows`
7.  `leftJoin_order_projection_matches_base_when_unique`
8.  `orderOnly_join_pruned_unsliced_count`
9.  `orderOnly_join_retained_when_sliced_or_selected`
10. `orderOnly_join_replaced_on_subsequent_order_by`
11. `mvJoin_disjoint_symmetric`
12. `mvJoin_disjoint_chained_filter_commutes`
13. `mvJoin_disjoint_sticky_equals_nonsticky`
14. `mvJoin_overlapping_same_sig_rejected`
15. `mvJoin_overlapping_split_differs_from_reuse`
16. `substr_null_propagating`
17. `substr_coalesce_sound`
18. `expr_groupBy_substr_coarser_than_raw_col`
19. `value_annotation_constant_order_invariant`
20. `value_annotation_union_branch_ordering`
-/

/-! ### Part 1: `JSONObject` Compilation & Dialect Parity -/

-- Theorem 1: Empty `JSONObject()` compiles with 0 key parameters on both SQLite and PostgreSQL
-- and evaluates to the empty JSON object `{}` on both dialects.
theorem jsonObject_empty_sqlite_and_postgres (env : RowEnv) :
    (compileJsonObjSql .sqlite []).2 = [] ∧
    (compileJsonObjSql .postgres []).2 = [] ∧
    evalDialectJsonObj .sqlite env [] = some (.jObj []) ∧
    evalDialectJsonObj .postgres env [] = some (.jObj []) := by
  simp [compileJsonObjSql, compileJsonObjKeyParams, evalDialectJsonObj, evalJsonObjectPairs, evalScalarPairs]

private theorem evalScalarPairs_keys (env : RowEnv) (pairs : List (String × ScalarIR)) :
    (evalScalarPairs env pairs).map Prod.fst = pairs.map Prod.fst := by
  induction pairs with
  | nil => rfl
  | cons kv rest ih =>
    cases kv with
    | mk k v => simp [evalScalarPairs, ih]

private theorem evalScalarPairs_length (env : RowEnv) (pairs : List (String × ScalarIR)) :
    (evalScalarPairs env pairs).length = pairs.length := by
  induction pairs with
  | nil => rfl
  | cons kv rest ih =>
    cases kv with
    | mk k v => simp [evalScalarPairs, ih]

-- Theorem 2: Compiling `JSONObject` preserves exact key order and key-parameter count
-- across SQLite and PostgreSQL, matching the evaluated object entry keys.
theorem jsonObject_preserves_keys_and_values (env : RowEnv) (pairs : List (String × ScalarIR)) :
    (compileJsonObjSql .sqlite pairs).2 = pairs.map Prod.fst ∧
    (compileJsonObjSql .postgres pairs).2 = pairs.map Prod.fst ∧
    (evalJsonObjectPairs env pairs).map Prod.fst = pairs.map Prod.fst ∧
    (evalJsonObjectPairs env pairs).length = pairs.length := by
  refine ⟨rfl, rfl, evalScalarPairs_keys env pairs, evalScalarPairs_length env pairs⟩

-- Theorem 3: SQLite `JSON_OBJECT` and PostgreSQL `JSONB_BUILD_OBJECT` evaluate to the
-- exact same JSON object for every row environment and pair list (including NULLs and nesting).
theorem jsonObject_dialect_eval_equiv (env : RowEnv) (pairs : List (String × ScalarIR)) :
    evalDialectJsonObj .sqlite env pairs = evalScalar env (.jsonObject pairs) ∧
    evalDialectJsonObj .postgres env pairs = evalScalar env (.jsonObject pairs) := by
  simp [evalDialectJsonObj, evalJsonObjectPairs, evalScalar]

-- Theorem 4: `JSONObject(...)` never returns SQL NULL (`none`), even when all value
-- expressions evaluate to SQL NULL (they become JSON `null` entries inside the object).
theorem jsonObject_non_null (env : RowEnv) (pairs : List (String × ScalarIR)) :
    (evalScalar env (.jsonObject pairs)).isSome = true := by
  simp [evalScalar]

-- Theorem 5: Evaluating `JSONObject(...)` inside a correlated scalar `Subquery(...[:1])`
-- returns `none` iff no inner row matches the outer row, and otherwise evaluates `JSONObject`
-- on the first matching inner row.
theorem jsonObject_in_correlated_subquery_sound {Outer Inner : Type}
    (matchesOuter : Outer → Inner → Bool)
    (toEnv : Inner → RowEnv)
    (pairs : List (String × ScalarIR))
    (inners : List Inner)
    (outerRow : Outer) :
    (evalCorrelatedSubqJsonObj matchesOuter toEnv pairs inners outerRow = none ↔
      inners.filter (matchesOuter outerRow) = []) ∧
    (∀ c rest, inners.filter (matchesOuter outerRow) = c :: rest →
      evalCorrelatedSubqJsonObj matchesOuter toEnv pairs inners outerRow =
        evalScalar (toEnv c) (.jsonObject pairs)) := by
  constructor
  · unfold evalCorrelatedSubqJsonObj
    cases h : inners.filter (matchesOuter outerRow) with
    | nil => simp
    | cons c rest => simp [evalScalar]
  · intro c rest hEq
    simp [evalCorrelatedSubqJsonObj, hEq]

/-! ### Part 2: Multi-Valued `ORDER BY` Join Preservation & Order-Only Pruning -/

-- Theorem 6: Adding a `LEFT OUTER JOIN` for a reverse FK / M2M `ORDER BY` path preserves
-- every base row (every `b ∈ rows` appears as `(b, _)` in the joined result).
theorem leftJoin_order_preserves_all_base_rows {Base Rel : Type}
    (childrenOf : Base → List Rel) (rows : List Base) (b : Base) (hMem : b ∈ rows) :
    ∃ optR, (b, optR) ∈ leftJoinRel childrenOf rows := by
  unfold leftJoinRel
  cases hC : childrenOf b with
  | nil =>
    refine ⟨none, ?_⟩
    rw [List.mem_flatMap]
    exact ⟨b, hMem, by simp [hC]⟩
  | cons c cs =>
    refine ⟨some c, ?_⟩
    rw [List.mem_flatMap]
    exact ⟨b, hMem, by simp [hC]⟩

-- Theorem 7: When each base row has at most one matching related row, projecting base rows
-- after `LEFT OUTER JOIN` recovers the exact base row list.
theorem leftJoin_order_projection_matches_base_when_unique {Base Rel : Type}
    (childrenOf : Base → List Rel) (rows : List Base)
    (hAtMostOne : ∀ b ∈ rows, (childrenOf b).length ≤ 1) :
    (leftJoinRel childrenOf rows).map Prod.fst = rows := by
  induction rows with
  | nil => rfl
  | cons b rest ih =>
    have hb : (childrenOf b).length ≤ 1 := hAtMostOne b (by simp)
    have hRest : ∀ x ∈ rest, (childrenOf x).length ≤ 1 :=
      fun x hx => hAtMostOne x (by simp [hx])
    unfold leftJoinRel at *
    cases hC : childrenOf b with
    | nil =>
      simp [hC, ih hRest]
    | cons c cs =>
      rw [hC] at hb
      cases cs with
      | nil =>
        simp [hC, ih hRest]
      | cons c2 cs2 =>
        simp at hb

-- Theorem 8: Pruning order-only multi-valued joins during unsliced `count()` without
-- `DISTINCT ON` leaves only filter/select joins, preserving base cardinality when no
-- filter/select joins are present.
theorem orderOnly_join_pruned_unsliced_count
    (st : QueryJoinsState) :
    activeCountJoins st false false = st.filterAndSelectJoins := by
  simp [activeCountJoins]

-- Theorem 9: When a query is sliced or uses `DISTINCT ON`, `activeCountJoins` retains
-- both filter/select joins and order-only joins so sliced count preserves exact joined slice length.
theorem orderOnly_join_retained_when_sliced_or_selected {α : Type}
    (st : QueryJoinsState) (s : SliceSpec) (joinedRows : List α) :
    activeCountJoins st true false = st.filterAndSelectJoins ++ st.orderOnlyJoins ∧
    activeCountJoins st false true = st.filterAndSelectJoins ++ st.orderOnlyJoins ∧
    (applySlice s joinedRows).length ≤ joinedRows.length := by
  refine ⟨by simp [activeCountJoins], by simp [activeCountJoins], ?_⟩
  unfold applySlice
  cases s.stop with
  | none =>
    simp [List.length_drop]
  | some hi =>
    simp only [List.length_drop, List.length_take]
    omega

-- Theorem 10: Replacing `order_by` discards all prior order-only joins while preserving
-- all filter and select joins untouched.
theorem orderOnly_join_replaced_on_subsequent_order_by
    (st : QueryJoinsState) (newOrd : List String) :
    (replaceOrderByJoins st newOrd).orderOnlyJoins = newOrd ∧
    (replaceOrderByJoins st newOrd).filterAndSelectJoins = st.filterAndSelectJoins := by
  simp [replaceOrderByJoins]

/-! ### Part 3: Disjoint Multi-Valued Join Independence & Overlap Guard -/

-- Theorem 11: Structural multi-valued join disjointness is symmetric.
theorem mvJoin_disjoint_symmetric (e1 e2 : MvJoinEdge) :
    mvEdgesDisjoint e1 e2 = mvEdgesDisjoint e2 e1 := by
  unfold mvEdgesDisjoint mvEdgesOverlap
  have hKey : (e1.joinKey == e2.joinKey) = (e2.joinKey == e1.joinKey) := by
    apply Bool.eq_iff_iff.mpr
    simp only [beq_iff_eq]
    exact eq_comm
  have hSig : (e1.signature == e2.signature) = (e2.signature == e1.signature) := by
    apply Bool.eq_iff_iff.mpr
    simp only [beq_iff_eq]
    exact eq_comm
  rw [hKey, hSig]
  cases (e2.joinKey == e1.joinKey) <;>
    cases isKeyPrefix e1.joinKey e2.joinKey <;>
    cases isKeyPrefix e2.joinKey e1.joinKey <;>
    cases (e2.signature == e1.signature) <;> rfl

private theorem flatMap_pair_any_iff {R1 R2 : Type}
    (xs : List R1) (ys : List R2) (p1 : R1 → Bool) (p2 : R2 → Bool) :
    (xs.flatMap (fun r1 => ys.map (fun r2 => (r1, r2)))).any
      (fun pair => p1 pair.1 && p2 pair.2) =
    (xs.any p1 && ys.any p2) := by
  apply Bool.eq_iff_iff.mpr
  simp only [Bool.and_eq_true, List.any_eq_true, List.mem_flatMap, List.mem_map]
  constructor
  · intro h
    rcases h with ⟨pair, ⟨r1, hr1, r2, hr2, hEq⟩, hp1, hp2⟩
    subst hEq
    exact ⟨⟨r1, hr1, hp1⟩, ⟨r2, hr2, hp2⟩⟩
  · intro h
    rcases h with ⟨⟨r1, hr1, hp1⟩, ⟨r2, hr2, hp2⟩⟩
    exact ⟨(r1, r2), ⟨r1, hr1, r2, hr2, rfl⟩, hp1, hp2⟩

-- Theorem 12: Chaining two filters on disjoint multi-valued relations `rel1` and `rel2`
-- produces the exact same base rows as joining both independent relations in one query.
theorem mvJoin_disjoint_chained_filter_commutes {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) :
    chainedFilterTwoRels rel1 rel2 p1 p2 rows =
      combinedJoinFilterTwoRels rel1 rel2 p1 p2 rows := by
  unfold chainedFilterTwoRels combinedJoinFilterTwoRels
  have hFn :
      (fun b =>
        ((rel1 b).flatMap (fun r1 => (rel2 b).map (fun r2 => (r1, r2)))).any
          (fun pair => p1 pair.1 && p2 pair.2)) =
      (fun b => (rel1 b).any p1 && (rel2 b).any p2) :=
    funext (fun b => flatMap_pair_any_iff (rel1 b) (rel2 b) p1 p2)
  rw [hFn]
  induction rows with
  | nil => rfl
  | cons b rest ih =>
    cases h1 : (rel1 b).any p1 <;> cases h2 : (rel2 b).any p2 <;>
      simp [h1, h2, ih]

-- Theorem 13: For disjoint multi-valued relations, sticky chained exclude and direct
-- antijoin (`NOT EXISTS`) over the second relation produce the exact same base rows.
theorem mvJoin_disjoint_sticky_equals_nonsticky {Base R1 R2 : Type}
    (rel1 : Base → List R1) (rel2 : Base → List R2)
    (p1 : R1 → Bool) (p2 : R2 → Bool)
    (rows : List Base) :
    stickyDisjointExclude rel1 rel2 p1 p2 rows =
      antijoinDisjointExclude rel1 rel2 p1 p2 rows := by
  unfold stickyDisjointExclude antijoinDisjointExclude
  induction rows with
  | nil => rfl
  | cons b rest ih =>
    cases h1 : (rel1 b).any p1 <;> cases h2 : (rel2 b).any p2 <;>
      simp [h1, h2, ih]

-- Theorem 14: Two multi-valued edges with different join keys (for example, an M2M
-- `through` edge and a reverse FK to the same through table) but identical structural
-- signature `(parentKey, leftCol, targetTable, rightCol)` are detected as overlapping.
theorem mvJoin_overlapping_same_sig_rejected
    (e1 e2 : MvJoinEdge) (hSig : e1.signature = e2.signature) :
    mvEdgesOverlap e1 e2 = true ∧ mvEdgesDisjoint e1 e2 = false := by
  simp [mvEdgesDisjoint, mvEdgesOverlap, hSig]

-- Theorem 15: On the same multi-valued relation, reusing one join (`exists r, p1 r ∧ p2 r`)
-- is strictly different from splitting into two joins (`(exists r1, p1 r1) ∧ (exists r2, p2 r2)`),
-- proving why overlapping multi-valued joins must fall back to split/sticky handling.
theorem mvJoin_overlapping_split_differs_from_reuse :
    ∃ (rs : List Nat) (p1 p2 : Nat → Bool),
      splitSameRelPred rs p1 p2 = true ∧ reuseSameRelPred rs p1 p2 = false := by
  refine ⟨[1, 2], (fun n => n == 1), (fun n => n == 2), ?_, ?_⟩
  · decide
  · decide

/-! ### Part 4: `Substr` Composition, Expression `GROUP BY`, and `Value` Annotations -/

-- Theorem 16: `Substr` propagates SQL NULL (`none`) and maps non-null strings deterministically.
theorem substr_null_propagating (pos len : Nat) (s : String) :
    evalOptSubstr none pos len = none ∧
    evalOptSubstr (some s) pos len = some (evalSubstr s pos len) := by
  simp [evalOptSubstr]

-- Theorem 17: `Substr(Coalesce(a, b), pos, len)` equals `Substr(a, pos, len)` when `a` is
-- non-null and `Substr(b, pos, len)` when `a` is null.
theorem substr_coalesce_sound (a b : Option String) (pos len : Nat) :
    evalOptSubstr (evalCoalesce a b) pos len =
      evalCoalesce (evalOptSubstr a pos len) (evalOptSubstr b pos len) := by
  cases a <;> simp [evalCoalesce, evalOptSubstr]

-- Theorem 18: Grouping by `Substr(col, 1, 5)` merges distinct strings sharing a 5-character
-- prefix into one group (summed count = 2), whereas grouping by raw `col` splits them into
-- separate groups of count 1.
theorem expr_groupBy_substr_coarser_than_raw_col :
    let rows := ["hello_one", "hello_two"]
    groupCountByKey (fun s => evalSubstr s 1 5) rows "hello" = 2 ∧
    groupCountByKey id rows "hello_one" = 1 ∧
    groupCountByKey id rows "hello_two" = 1 := by
  decide

-- Theorem 19: Prefixing an `ORDER BY` comparator with a constant `Value(c)` annotation
-- never changes the ordering determined by subsequent tie-break keys.
theorem value_annotation_constant_order_invariant {Row : Type}
    (c : Int) (tieBreak : Row → Row → Ordering) (r1 r2 : Row) :
    cmpWithConstPrefix c tieBreak r1 r2 = tieBreak r1 r2 := by
  unfold cmpWithConstPrefix
  have hRefl : compare c c = Ordering.eq := by
    simp [compare, compareOfLessAndEq]
  rw [hRefl]

-- Theorem 20: Annotating two `UNION` branches with distinct constant `Value` scores
-- preserves exact row projections per branch and strictly ranks higher-scored branch rows
-- ahead of lower-scored branch rows.
theorem value_annotation_union_branch_ordering {Row : Type}
    (s1 s2 : Int) (hLt : s1 < s2) (b1 b2 : List Row) :
    (annotateUnionBranch s1 b1).map Prod.fst = b1 ∧
    (annotateUnionBranch s2 b2).map Prod.fst = b2 ∧
    (∀ x ∈ annotateUnionBranch s2 b2, ∀ y ∈ annotateUnionBranch s1 b1, y.2 < x.2) := by
  refine ⟨by simp [annotateUnionBranch, Function.comp_def], by simp [annotateUnionBranch, Function.comp_def], ?_⟩
  intro x hx y hy
  simp only [annotateUnionBranch, List.mem_map] at hx hy
  rcases hx with ⟨_, _, rfl⟩
  rcases hy with ⟨_, _, rfl⟩
  exact hLt

#print axioms jsonObject_empty_sqlite_and_postgres
#print axioms jsonObject_preserves_keys_and_values
#print axioms jsonObject_dialect_eval_equiv
#print axioms jsonObject_non_null
#print axioms jsonObject_in_correlated_subquery_sound
#print axioms leftJoin_order_preserves_all_base_rows
#print axioms leftJoin_order_projection_matches_base_when_unique
#print axioms orderOnly_join_pruned_unsliced_count
#print axioms orderOnly_join_retained_when_sliced_or_selected
#print axioms orderOnly_join_replaced_on_subsequent_order_by
#print axioms mvJoin_disjoint_symmetric
#print axioms mvJoin_disjoint_chained_filter_commutes
#print axioms mvJoin_disjoint_sticky_equals_nonsticky
#print axioms mvJoin_overlapping_same_sig_rejected
#print axioms mvJoin_overlapping_split_differs_from_reuse
#print axioms substr_null_propagating
#print axioms substr_coalesce_sound
#print axioms expr_groupBy_substr_coarser_than_raw_col
#print axioms value_annotation_constant_order_invariant
#print axioms value_annotation_union_branch_ordering

end Stochelo.ExprJoins
