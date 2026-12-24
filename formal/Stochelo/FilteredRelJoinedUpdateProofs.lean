import Stochelo.FilteredRelJoinedUpdate

namespace Stochelo

/-!
# FilteredRelation & Joined Write/Combinator Proofs (`FilteredRelJoinedUpdateProofs.lean`)

16 machine-checked theorems covering `FilteredRelation`, joined `UPDATE`, and joined combinators:
1.  `filteredLeftJoinRow_nonempty`
2.  `filteredLeftJoin_preserves_every_left_row`
3.  `filteredLeftJoin_unmatched_emits_null_right`
4.  `filteredLeftJoin_on_differs_from_where_counterexample`
5.  `filteredLeftJoin_alwaysFalse_extraOn_preserves_base`
6.  `filteredLeftJoin_alwaysTrue_eq_plain_leftJoin`
7.  `filteredLeftJoin_strict_where_eq_innerJoin`
8.  `filtered_atom_rejects_null_is_strict`
9.  `filtered_strict_atom_promotes_to_inner_sound`
10. `joinedUpdate_preserves_row_count`
11. `joinedUpdate_idempotent_under_duplicate_pks`
12. `joinedUpdateCount_idempotent_under_duplicate_pks`
13. `joinedUpdate_exact_target_spec`
14. `joinedUpdate_alwaysFalse_short_circuits_zero`
15. `combinator_branch_alias_independence`
16. `combinator_joined_union_count_exists_membership`
-/

/-! ### Helper Lemmas -/

private theorem dedupPkVals_contains (vs : List Val) (x : Val) :
    (dedupPkVals vs).contains x = vs.contains x := by
  induction vs with
  | nil => rfl
  | cons v rest ih =>
    simp only [dedupPkVals]
    split
    · rename_i hIn
      rw [ih]
      cases hEq : (x == v) with
      | true =>
        have hEq' : x = v := beq_iff_eq.mp hEq
        subst hEq'
        rw [List.contains_cons, beq_self_eq_true, Bool.true_or]
        rw [ih] at hIn
        exact hIn
      | false =>
        rw [List.contains_cons, hEq, Bool.false_or]
    · rw [List.contains_cons, List.contains_cons, ih]

private theorem dedupTuples_contains (xs : List RowTuple) (r : RowTuple) :
    (dedupTuples xs).contains r = xs.contains r := by
  induction xs with
  | nil => rfl
  | cons x rest ih =>
    simp only [dedupTuples]
    split
    · rename_i hIn
      rw [ih]
      cases hEq : (r == x) with
      | true =>
        have hEq' : r = x := beq_iff_eq.mp hEq
        subst hEq'
        rw [List.contains_cons, beq_self_eq_true, Bool.true_or]
        rw [ih] at hIn
        exact hIn
      | false =>
        rw [List.contains_cons, hEq, Bool.false_or]
    · rw [List.contains_cons, List.contains_cons, ih]

private theorem dedupTuples_isEmpty (xs : List RowTuple) :
    (dedupTuples xs).isEmpty = xs.isEmpty := by
  induction xs with
  | nil => rfl
  | cons x rest ih =>
    simp only [dedupTuples]
    split
    · rename_i hIn
      cases hRest : rest with
      | nil =>
        subst hRest
        simp [dedupTuples] at hIn
      | cons y ys =>
        rw [hRest] at ih
        exact ih
    · rfl

private theorem null_sqlInList_not_true (vals : List Val) :
    (Val.null.sqlInList vals).isTrue = false := by
  simp only [Val.sqlInList]
  cases vals.filter (fun v => !v.isNull) <;> rfl

/-! ### Part 1: FilteredRelation LEFT OUTER JOIN ON Semantics -/

-- Theorem 1: Every base row produces at least one output pair under `evalFilteredLeftJoinRow`,
-- and every emitted pair carries that exact base row on the left.
theorem filteredLeftJoinRow_nonempty
    (targetRows : List Row) (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) (b : Row) :
    (evalFilteredLeftJoinRow targetRows leftCol rightCol extraOn b).isEmpty = false ∧
    ∀ pair ∈ evalFilteredLeftJoinRow targetRows leftCol rightCol extraOn b, pair.1 = b := by
  unfold evalFilteredLeftJoinRow
  dsimp only
  generalize (if (b leftCol).isNull then []
    else targetRows.filter (fun t => b leftCol == t rightCol && extraOn b t)) = ms
  cases ms with
  | nil =>
    constructor
    · rfl
    · intro pair hMem
      simp at hMem
      rw [hMem]
  | cons t ts =>
    constructor
    · rfl
    · intro pair hMem
      simp at hMem
      rcases hMem with rfl | ⟨t', _, rfl⟩ <;> rfl

-- Theorem 2: `evalFilteredLeftJoin` preserves every base row in `baseRows`.
theorem filteredLeftJoin_preserves_every_left_row
    (baseRows targetRows : List Row) (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) :
    ∀ b ∈ baseRows, ∃ optT, (b, optT) ∈ evalFilteredLeftJoin baseRows targetRows leftCol rightCol extraOn := by
  intro b hMem
  have hRow := filteredLeftJoinRow_nonempty targetRows leftCol rightCol extraOn b
  cases hRes : evalFilteredLeftJoinRow targetRows leftCol rightCol extraOn b with
  | nil =>
    rw [hRes] at hRow
    exact absurd hRow.1 (by decide)
  | cons pair rest =>
    have hLeft : pair.1 = b := hRow.2 pair (by rw [hRes]; exact List.mem_cons_self ..)
    refine ⟨pair.2, ?_⟩
    unfold evalFilteredLeftJoin
    rw [List.mem_flatMap]
    refine ⟨b, hMem, ?_⟩
    rw [hRes]
    cases pair with
    | mk b' optT =>
      simp only at hLeft
      subst hLeft
      exact List.mem_cons_self ..

-- Theorem 3: When no target row satisfies both join key equality and `extraOn`,
-- `evalFilteredLeftJoinRow` emits the single `NULL`-extended pair `[(b, none)]`.
theorem filteredLeftJoin_unmatched_emits_null_right
    (targetRows : List Row) (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) (b : Row)
    (hNone : ∀ t ∈ targetRows, (b leftCol == t rightCol && extraOn b t) = false) :
    evalFilteredLeftJoinRow targetRows leftCol rightCol extraOn b = [(b, none)] := by
  unfold evalFilteredLeftJoinRow
  dsimp only
  cases hNull : (b leftCol).isNull with
  | true => rfl
  | false =>
    have hEmpty : targetRows.filter (fun t => b leftCol == t rightCol && extraOn b t) = [] := by
      rw [List.filter_eq_nil_iff]
      intro t hT
      simp [hNone t hT]
    simp [hEmpty]

-- Theorem 4: Placing `extraOn` in the `ON` clause of a `LEFT OUTER JOIN` is strictly
-- different from placing it in `WHERE` (constructive counterexample).
theorem filteredLeftJoin_on_differs_from_where_counterexample :
    ∃ (baseRows targetRows : List Row) (leftCol rightCol : String) (extraOn : Row → Row → Bool),
      evalFilteredLeftJoin baseRows targetRows leftCol rightCol extraOn ≠
      evalPlainLeftJoinWhere baseRows targetRows leftCol rightCol extraOn := by
  let b : Row := fun col => if col == "id" then Val.int 1 else Val.null
  let t : Row := fun col =>
    if col == "author_id" then Val.int 1
    else if col == "year" then Val.int 2020
    else Val.null
  refine ⟨[b], [t], "id", "author_id", (fun _ row => row "year" == Val.int 2024), ?_⟩
  intro hEq
  have hLen := congrArg List.length hEq
  simp [evalFilteredLeftJoin, evalFilteredLeftJoinRow, evalPlainLeftJoinWhere, b, t, Val.isNull] at hLen

-- Theorem 5: An `AlwaysFalse` `extraOn` condition (`AND (1 = 0)`) in a `LEFT OUTER JOIN`
-- preserves every base row paired with `none` (never short-circuiting the outer query).
theorem filteredLeftJoin_alwaysFalse_extraOn_preserves_base
    (baseRows targetRows : List Row) (leftCol rightCol : String) :
    evalFilteredLeftJoin baseRows targetRows leftCol rightCol (fun _ _ => false) =
      baseRows.map (fun b => (b, none)) := by
  induction baseRows with
  | nil => rfl
  | cons b bs ih =>
    unfold evalFilteredLeftJoin at ih ⊢
    rw [List.flatMap_cons, List.map_cons, ih]
    have hRow : evalFilteredLeftJoinRow targetRows leftCol rightCol (fun _ _ => false) b = [(b, none)] :=
      filteredLeftJoin_unmatched_emits_null_right targetRows leftCol rightCol (fun _ _ => false) b
        (fun t _ => by simp)
    rw [hRow]
    rfl

-- Theorem 6: An `AlwaysTrue` `extraOn` condition reduces identically to unfiltered `LEFT OUTER JOIN`.
theorem filteredLeftJoin_alwaysTrue_eq_plain_leftJoin
    (baseRows targetRows : List Row) (leftCol rightCol : String) :
    evalFilteredLeftJoin baseRows targetRows leftCol rightCol (fun _ _ => true) =
      baseRows.flatMap (fun b =>
        let matches_ := if (b leftCol).isNull then [] else targetRows.filter (fun t => b leftCol == t rightCol)
        match matches_ with
        | [] => [(b, none)]
        | ms => ms.map (fun t => (b, some t))) := by
  unfold evalFilteredLeftJoin evalFilteredLeftJoinRow
  congr 1
  funext b
  dsimp only
  simp only [Bool.and_true]
  rfl

/-! ### Part 2: FilteredRelation INNER Promotion Soundness -/

-- Theorem 7: Under any strict `WHERE` predicate rejecting `(b, none)`,
-- `LEFT OUTER JOIN ... ON (pk_eq AND extraOn)` is observationally identical to
-- `INNER JOIN ... ON (pk_eq AND extraOn)`.
theorem filteredLeftJoin_strict_where_eq_innerJoin
    (baseRows targetRows : List Row) (leftCol rightCol : String)
    (extraOn : Row → Row → Bool) (p : Row × Option Row → Bool)
    (hStrict : IsStrictRightPred p) :
    (evalFilteredLeftJoin baseRows targetRows leftCol rightCol extraOn).filter p =
    (evalFilteredInnerJoin baseRows targetRows leftCol rightCol extraOn).filter p := by
  unfold evalFilteredLeftJoin evalFilteredInnerJoin
  rw [List.filter_flatMap, List.filter_flatMap]
  congr 1
  funext b
  unfold evalFilteredLeftJoinRow evalFilteredInnerJoinRow
  dsimp only
  generalize (if (b leftCol).isNull then []
    else targetRows.filter (fun t => b leftCol == t rightCol && extraOn b t)) = ms
  cases ms with
  | nil =>
    simp [hStrict b]
  | cons t ts =>
    rfl

-- Theorem 8: Every `JoinFilterNode.atom (.joined 0 col) lk` with `lookupRejectsNull lk = true`
-- is a strict predicate on the right table.
theorem filtered_atom_rejects_null_is_strict (col : String) (lk : Lookup)
    (hRej : lookupRejectsNull lk = true) :
    IsStrictRightPred (fun pair => evalJoinFilterDjango (.atom (.joined 0 col) lk) (pairToJoinedEnv pair)) := by
  intro b
  simp only [evalJoinFilterDjango, evalColRef, pairToJoinedEnv, beq_self_eq_true, ↓reduceIte]
  cases lk with
  | exact v =>
    cases v with
    | null => simp [lookupRejectsNull] at hRej
    | int _ => rfl
    | str _ => rfl
    | bool _ => rfl
  | iexact _ => rfl
  | gt _ => rfl
  | gte _ => rfl
  | lt _ => rfl
  | lte _ => rfl
  | inList vals =>
    simp only [evalLookupTri]
    exact null_sqlInList_not_true vals
  | isNull flag =>
    cases flag with
    | true => simp [lookupRejectsNull] at hRej
    | false => rfl
  | range _ _ => rfl
  | contains _ => rfl
  | icontains _ => rfl
  | startswith _ => rfl
  | istartswith _ => rfl
  | endswith _ => rfl
  | iendswith _ => rfl

-- Theorem 9: Promoting a `FilteredRelation` from `LEFT OUTER JOIN` to `INNER JOIN` when
-- `WHERE` contains a null-rejecting lookup on the filtered alias preserves exact result rows.
theorem filtered_strict_atom_promotes_to_inner_sound
    (baseRows targetRows : List Row) (leftCol rightCol filterCol : String)
    (extraOn : Row → Row → Bool) (lk : Lookup) (hRej : lookupRejectsNull lk = true) :
    (evalFilteredLeftJoin baseRows targetRows leftCol rightCol extraOn).filter
      (fun pair => evalJoinFilterDjango (.atom (.joined 0 filterCol) lk) (pairToJoinedEnv pair)) =
    (evalFilteredInnerJoin baseRows targetRows leftCol rightCol extraOn).filter
      (fun pair => evalJoinFilterDjango (.atom (.joined 0 filterCol) lk) (pairToJoinedEnv pair)) :=
  filteredLeftJoin_strict_where_eq_innerJoin baseRows targetRows leftCol rightCol extraOn _
    (filtered_atom_rejects_null_is_strict filterCol lk hRej)

/-! ### Part 3: Joined UPDATE Soundness -/

-- Theorem 10: Joined `UPDATE` preserves the total row count of the base table.
theorem joinedUpdate_preserves_row_count
    (baseRows : List Row) (pkCol : String) (targetPks : List Val) (applySet : Row → Row) :
    (evalJoinedUpdate baseRows pkCol targetPks applySet).length = baseRows.length := by
  simp [evalJoinedUpdate]

-- Theorem 11: Multi-valued join fanout (duplicate PKs in `SELECT u0.pk FROM base JOIN ...`)
-- does not alter `evalJoinedUpdate`; each matching base row is updated at most once.
theorem joinedUpdate_idempotent_under_duplicate_pks
    (baseRows : List Row) (pkCol : String) (targetPks : List Val) (applySet : Row → Row) :
    evalJoinedUpdate baseRows pkCol targetPks applySet =
    evalJoinedUpdate baseRows pkCol (dedupPkVals targetPks) applySet := by
  unfold evalJoinedUpdate
  congr 1
  funext b
  dsimp only
  rw [dedupPkVals_contains]

-- Theorem 12: Multi-valued join fanout does not inflate `evalJoinedUpdateCount`;
-- the updated row count depends only on the deduplicated PK set.
theorem joinedUpdateCount_idempotent_under_duplicate_pks
    (baseRows : List Row) (pkCol : String) (targetPks : List Val) :
    evalJoinedUpdateCount baseRows pkCol targetPks =
    evalJoinedUpdateCount baseRows pkCol (dedupPkVals targetPks) := by
  unfold evalJoinedUpdateCount
  congr 1
  congr 1
  funext b
  dsimp only
  rw [dedupPkVals_contains]

-- Theorem 13: Under unique non-null base PKs, `pk ∈ evalJoinedUpdateSubqueryPks` holds
-- iff some joined pair emitted for `b` satisfies `wherePred`.
theorem joinedUpdate_exact_target_spec
    (baseRows : List Row) (pkCol : String)
    (joinedPairs : Row → List (Row × Option Row))
    (wherePred : Row × Option Row → Bool)
    (hUnique : UniqueNonNullPks baseRows pkCol)
    (hLeftId : ∀ b ∈ baseRows, ∀ pair ∈ joinedPairs b, pair.1 = b)
    (b : Row) (hB : b ∈ baseRows) :
    (evalJoinedUpdateSubqueryPks baseRows pkCol joinedPairs wherePred).contains (b pkCol) = true ↔
      ∃ optT, (b, optT) ∈ joinedPairs b ∧ wherePred (b, optT) = true := by
  unfold evalJoinedUpdateSubqueryPks
  rw [List.contains_iff_exists_mem_beq]
  constructor
  · rintro ⟨pk, hMem, hEq⟩
    have hPkEq : b pkCol = pk := beq_iff_eq.mp hEq
    rw [List.mem_map] at hMem
    rcases hMem with ⟨pair, hFilt, hPairPk⟩
    rw [List.mem_filter] at hFilt
    rcases hFilt with ⟨hFlat, hPred⟩
    rw [List.mem_flatMap] at hFlat
    rcases hFlat with ⟨b', hB', hInPairs⟩
    have hLeft : pair.1 = b' := hLeftId b' hB' pair hInPairs
    have hSamePk : b pkCol = b' pkCol := by
      rw [hPkEq, ← hPairPk, hLeft]
    have hSameRow : b = b' := hUnique.2 b hB b' hB' hSamePk
    subst hSameRow
    cases pair with
    | mk p1 p2 =>
      simp only at hLeft
      subst hLeft
      exact ⟨p2, hInPairs, hPred⟩
  · rintro ⟨optT, hInPairs, hPred⟩
    refine ⟨b pkCol, ?_, beq_self_eq_true _⟩
    rw [List.mem_map]
    refine ⟨(b, optT), ?_, rfl⟩
    rw [List.mem_filter]
    refine ⟨?_, hPred⟩
    rw [List.mem_flatMap]
    exact ⟨b, hB, hInPairs⟩

-- Theorem 14: When the joined filter simplifies to `AlwaysFalse`, the subquery selects
-- zero PKs, `evalJoinedUpdate` leaves the base table unchanged, and updated row count is `0`.
theorem joinedUpdate_alwaysFalse_short_circuits_zero
    (baseRows : List Row) (pkCol : String)
    (joinedPairs : Row → List (Row × Option Row))
    (applySet : Row → Row) :
    let targetPks := evalJoinedUpdateSubqueryPks baseRows pkCol joinedPairs (fun _ => false)
    targetPks = [] ∧
    evalJoinedUpdate baseRows pkCol targetPks applySet = baseRows ∧
    evalJoinedUpdateCount baseRows pkCol targetPks = 0 := by
  have hPks : evalJoinedUpdateSubqueryPks baseRows pkCol joinedPairs (fun _ => false) = [] := by
    simp [evalJoinedUpdateSubqueryPks]
  refine ⟨hPks, ?_, ?_⟩
  · rw [hPks]
    simp [evalJoinedUpdate]
  · rw [hPks]
    simp [evalJoinedUpdateCount]

/-! ### Part 4: Joined Combinator Branch Independence and Set Algebra -/

-- Theorem 15: Join aliases inside combinator branches are scope-isolated; renaming any
-- branch's join alias leaves branch output and all combinators (`UNION`, `UNION ALL`,
-- `INTERSECT`, `EXCEPT`) identically invariant.
theorem combinator_branch_alias_independence
    (op : CombinatorKind) (b1 b2 : JoinedBranchSpec) (a1 a2 : String) :
    evalJoinedBranch (renameBranchAlias b1 a1) = evalJoinedBranch b1 ∧
    evalCombinator op (evalJoinedBranch (renameBranchAlias b1 a1)) (evalJoinedBranch (renameBranchAlias b2 a2)) =
    evalCombinator op (evalJoinedBranch b1) (evalJoinedBranch b2) := by
  exact ⟨rfl, rfl⟩

-- Theorem 16: Joined combinators preserve exact `UNION ALL` count additivity, `UNION`
-- `EXISTS` equivalence, and `UNION`/`INTERSECT`/`EXCEPT` tuple membership.
theorem combinator_joined_union_count_exists_membership
    (b1 b2 : JoinedBranchSpec) (r : RowTuple) :
    let xs := evalJoinedBranch b1
    let ys := evalJoinedBranch b2
    (evalCombinator .unionAll xs ys).length = xs.length + ys.length ∧
    ((evalCombinator .union xs ys).isEmpty = false ↔ xs.isEmpty = false ∨ ys.isEmpty = false) ∧
    ((evalCombinator .union xs ys).contains r = (xs.contains r || ys.contains r)) ∧
    ((evalCombinator .intersection xs ys).contains r = (xs.contains r && ys.contains r)) ∧
    ((evalCombinator .difference xs ys).contains r = (xs.contains r && !(ys.contains r))) := by
  dsimp only
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · simp [evalCombinator, evalUnionAll]
  · simp only [evalCombinator, evalUnionDistinct, dedupTuples_isEmpty]
    cases hX : evalJoinedBranch b1 <;> cases hY : evalJoinedBranch b2 <;> simp
  · rw [evalCombinator, evalUnionDistinct, dedupTuples_contains, List.contains_append]
  · simp only [evalCombinator, evalIntersect, dedupTuples_contains]
    cases hIn : (evalJoinedBranch b1).contains r with
    | true =>
      have hMem : r ∈ evalJoinedBranch b1 := List.elem_iff.mp hIn
      cases hY : (evalJoinedBranch b2).contains r with
      | true =>
        simp only [Bool.true_and]
        exact List.elem_iff.mpr (List.mem_filter.mpr ⟨hMem, hY⟩)
      | false =>
        simp only [Bool.and_false]
        cases hF : ((evalJoinedBranch b1).filter (fun x => (evalJoinedBranch b2).contains x)).contains r with
        | false => rfl
        | true =>
          have hMF := List.mem_filter.mp (List.elem_iff.mp hF)
          rw [hY] at hMF
          cases hMF.2
    | false =>
      simp only [Bool.false_and]
      cases hF : ((evalJoinedBranch b1).filter (fun x => (evalJoinedBranch b2).contains x)).contains r with
      | false => rfl
      | true =>
        have hMF := List.mem_filter.mp (List.elem_iff.mp hF)
        have hIn1 : (evalJoinedBranch b1).contains r = true := List.elem_iff.mpr hMF.1
        rw [hIn] at hIn1
        cases hIn1
  · simp only [evalCombinator, evalDifference, dedupTuples_contains]
    cases hIn : (evalJoinedBranch b1).contains r with
    | true =>
      have hMem : r ∈ evalJoinedBranch b1 := List.elem_iff.mp hIn
      cases hY : (evalJoinedBranch b2).contains r with
      | false =>
        simp only [Bool.not_false, Bool.true_and]
        exact List.elem_iff.mpr (List.mem_filter.mpr ⟨hMem, by rw [hY]; rfl⟩)
      | true =>
        simp only [Bool.not_true, Bool.and_false]
        cases hF : ((evalJoinedBranch b1).filter (fun x => !((evalJoinedBranch b2).contains x))).contains r with
        | false => rfl
        | true =>
          have hMF := List.mem_filter.mp (List.elem_iff.mp hF)
          rw [hY] at hMF
          cases hMF.2
    | false =>
      simp only [Bool.false_and]
      cases hF : ((evalJoinedBranch b1).filter (fun x => !((evalJoinedBranch b2).contains x))).contains r with
      | false => rfl
      | true =>
        have hMF := List.mem_filter.mp (List.elem_iff.mp hF)
        have hIn1 : (evalJoinedBranch b1).contains r = true := List.elem_iff.mpr hMF.1
        rw [hIn] at hIn1
        cases hIn1

end Stochelo
