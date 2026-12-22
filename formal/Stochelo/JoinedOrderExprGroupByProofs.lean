import Stochelo.JoinedOrderExprGroupBy

namespace Stochelo.JoinedOrderExprGroupBy

/-! ### Proofs for Section 1: Joined `Meta.ordering` Soundness & Override Precedence -/

/-- Theorem 1: Default ordering joins are attached iff the model has joined default ordering
edges, ordering was not explicitly overridden, `GROUP BY` is inactive, and the operation emits
an `ORDER BY` clause. In particular, unsliced `count()`, unsliced `exists()`, unsliced `IN`
subqueries, `aggregate()`, `update()`, and `delete()` never attach default ordering joins. -/
theorem default_order_joins_attached_iff_active_and_emitted
    (hasEdges orderExplicit hasGroupBy : Bool) (op : QueryOpKind) :
    (shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy op = true ↔
      hasEdges = true ∧ orderExplicit = false ∧ hasGroupBy = false ∧ opEmitsOrderBy op = true) ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .unslicedCount = false ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .unslicedExists = false ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .unslicedInSubq = false ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .aggregateOp = false ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .updateOp = false ∧
    shouldAttachDefaultOrderJoins hasEdges orderExplicit hasGroupBy .deleteOp = false := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · simp [shouldAttachDefaultOrderJoins, Bool.and_eq_true, and_assoc]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]
  · simp [shouldAttachDefaultOrderJoins, opEmitsOrderBy]

/-- Theorem 2: Explicit `order_by()` and active `GROUP BY` suppress default ordering and
default ordering joins, while `reverse()` is an involution that flips direction without
altering default ordering join eligibility. -/
theorem order_by_and_group_by_suppress_default_and_reverse_involution
    (defaultOrder explicitOrder : List OrderDir)
    (hasEdges : Bool)
    (op : QueryOpKind) :
    effectiveOrdering defaultOrder explicitOrder true false = explicitOrder ∧
    effectiveOrdering defaultOrder explicitOrder false true = [] ∧
    shouldAttachDefaultOrderJoins hasEdges true false op = false ∧
    shouldAttachDefaultOrderJoins hasEdges false true op = false ∧
    applyReverse true (applyReverse true defaultOrder) = defaultOrder := by
  refine ⟨rfl, rfl, ?_, ?_, ?_⟩
  · simp [shouldAttachDefaultOrderJoins]
  · simp [shouldAttachDefaultOrderJoins]
  · unfold applyReverse
    simp only [↓reduceIte, List.map_map]
    have hId : (flipDir ∘ flipDir) = id := by
      funext d
      cases d <;> rfl
    rw [hId, List.map_id]

/-- Theorem 3: Non-nullable single-valued forward-FK `INNER JOIN` multiplicity preservation.
When every base row holds a non-null FK key resolving in the functional target table `target`,
attaching the ordering `INNER JOIN` preserves the exact base row sequence and cardinality. -/
theorem non_null_fk_inner_join_preserves_rows
    {K P V : Type}
    (target : K → Option V)
    (rows : List (FkBaseRow K P))
    (hIntegrity : ∀ r ∈ rows, ∃ k v, r.fk = some k ∧ target k = some v) :
    (innerJoinOrderRows target rows).map Prod.fst = rows ∧
    (innerJoinOrderRows target rows).length = rows.length := by
  have hMap : (innerJoinOrderRows target rows).map Prod.fst = rows := by
    induction rows with
    | nil => rfl
    | cons r rs ih =>
      rcases hIntegrity r (List.mem_cons.mpr (Or.inl rfl)) with ⟨k, v, hFk, hTgt⟩
      have hRest : ∀ r' ∈ rs, ∃ k' v', r'.fk = some k' ∧ target k' = some v' :=
        fun r' hr' => hIntegrity r' (List.mem_cons.mpr (Or.inr hr'))
      simp only [innerJoinOrderRows, List.filterMap_cons, hFk, hTgt, Option.map_some,
        List.map_cons]
      exact congrArg (r :: ·) (ih hRest)
  refine ⟨hMap, ?_⟩
  have hLen := congrArg List.length hMap
  simpa [List.length_map] using hLen

/-- Theorem 4: Nullable single-valued forward-FK `LEFT OUTER JOIN` preservation.
Attaching a `LEFT OUTER JOIN` for nullable `Meta.ordering` unconditionally preserves every base
row in order, exact row count, and exact count of `NULL`-FK rows (never dropping `NULL` rows). -/
theorem nullable_fk_left_join_preserves_all_rows_including_nulls
    {K P V : Type}
    (target : K → Option V)
    (rows : List (FkBaseRow K P)) :
    (leftJoinOrderRows target rows).map Prod.fst = rows ∧
    (leftJoinOrderRows target rows).length = rows.length ∧
    ((leftJoinOrderRows target rows).filter (fun p => p.1.fk.isNone)).length =
      (rows.filter (fun r => r.fk.isNone)).length := by
  have hMap : (leftJoinOrderRows target rows).map Prod.fst = rows := by
    induction rows with
    | nil => rfl
    | cons r rs ih =>
      cases hFk : r.fk with
      | none =>
        simp only [leftJoinOrderRows, List.map_cons, hFk]
        exact congrArg (r :: ·) ih
      | some k =>
        simp only [leftJoinOrderRows, List.map_cons, hFk]
        exact congrArg (r :: ·) ih
  have hLen : (leftJoinOrderRows target rows).length = rows.length := by
    have h := congrArg List.length hMap
    simpa [List.length_map] using h
  have hNulls :
      ((leftJoinOrderRows target rows).filter (fun p => p.1.fk.isNone)).length =
        (rows.filter (fun r => r.fk.isNone)).length := by
    clear hMap hLen
    induction rows with
    | nil => rfl
    | cons r rs ih =>
      cases hFk : r.fk with
      | none =>
        simp only [leftJoinOrderRows, List.map_cons, hFk, List.filter_cons, Option.isNone_none,
          ↓reduceIte, List.length_cons]
        exact congrArg (· + 1) ih
      | some k =>
        simp only [leftJoinOrderRows, List.map_cons, hFk, List.filter_cons, Option.isNone_some,
          Bool.false_eq_true, ↓reduceIte]
        exact ih
  exact ⟨hMap, hLen, hNulls⟩

/-- Theorem 5: `DISTINCT` safety guard soundness. Under `SELECT DISTINCT` (without `DISTINCT ON`),
if any effective ordering reference (such as a joined `Meta.ordering` column) is not in
`selectedRefs`, native execution falls back cleanly; when all ordering refs are selected or
ordering is cleared, native execution is admissible. -/
theorem distinct_unselected_order_ref_fallback_guard
    {Ref : Type} [DecidableEq Ref]
    (selectedRefs effectiveOrderRefs : List Ref) :
    (distinctOrderAdmissible true false selectedRefs effectiveOrderRefs = true ↔
      ∀ r ∈ effectiveOrderRefs, r ∈ selectedRefs) ∧
    distinctOrderAdmissible true false selectedRefs [] = true := by
  constructor
  · simp [distinctOrderAdmissible, List.all_eq_true]
  · simp [distinctOrderAdmissible]

/-! ### Proofs for Section 2: Positional `GROUP BY` Ordinal Soundness -/

private theorem findSelectExprIdx_go_spec
    {Col Expr : Type} [DecidableEq Expr]
    (items : List (SelectSlot Col Expr))
    (target : Expr)
    (base idx : Nat)
    (hFound : findSelectExprIdx.go target base items = some idx) :
    base ≤ idx ∧ idx - base < items.length ∧ items[idx - base]? = some (.exprSlot target) := by
  induction items generalizing base with
  | nil => simp [findSelectExprIdx.go] at hFound
  | cons hd tl ih =>
    cases hd with
    | colSlot c =>
      simp only [findSelectExprIdx.go] at hFound
      rcases ih (base + 1) hFound with ⟨hLe, hLt, hGet⟩
      have hGe : base ≤ idx := Nat.le_of_succ_le hLe
      have hSub : idx - base = (idx - (base + 1)) + 1 := by omega
      refine ⟨hGe, ?_, ?_⟩
      · simp only [List.length_cons]; omega
      · rw [hSub]; simpa using hGet
    | aggSlot =>
      simp only [findSelectExprIdx.go] at hFound
      rcases ih (base + 1) hFound with ⟨hLe, hLt, hGet⟩
      have hGe : base ≤ idx := Nat.le_of_succ_le hLe
      have hSub : idx - base = (idx - (base + 1)) + 1 := by omega
      refine ⟨hGe, ?_, ?_⟩
      · simp only [List.length_cons]; omega
      · rw [hSub]; simpa using hGet
    | exprSlot e =>
      simp only [findSelectExprIdx.go] at hFound
      by_cases hEq : e = target
      · subst hEq
        simp only [↓reduceIte, Option.some.injEq] at hFound
        subst hFound
        refine ⟨Nat.le_refl _, ?_, ?_⟩
        · simp
        · simp
      · simp only [hEq, ↓reduceIte] at hFound
        rcases ih (base + 1) hFound with ⟨hLe, hLt, hGet⟩
        have hGe : base ≤ idx := Nat.le_of_succ_le hLe
        have hSub : idx - base = (idx - (base + 1)) + 1 := by omega
        refine ⟨hGe, ?_, ?_⟩
        · simp only [List.length_cons]; omega
        · rw [hSub]; simpa using hGet

private theorem findSelectExprIdx_go_some_of_mem
    {Col Expr : Type} [DecidableEq Expr]
    (items : List (SelectSlot Col Expr))
    (target : Expr)
    (base : Nat)
    (hMem : SelectSlot.exprSlot target ∈ items) :
    ∃ idx, findSelectExprIdx.go target base items = some idx := by
  induction items generalizing base with
  | nil => simp at hMem
  | cons hd tl ih =>
    rcases List.mem_cons.mp hMem with rfl | hTl
    · exact ⟨base, by simp [findSelectExprIdx.go]⟩
    · cases hd with
      | colSlot c =>
        simp only [findSelectExprIdx.go]
        exact ih (base + 1) hTl
      | aggSlot =>
        simp only [findSelectExprIdx.go]
        exact ih (base + 1) hTl
      | exprSlot e =>
        simp only [findSelectExprIdx.go]
        by_cases hEq : e = target
        · exact ⟨base, by simp [hEq]⟩
        · simp only [hEq, ↓reduceIte]
          exact ih (base + 1) hTl

/-- Theorem 6: Positional `GROUP BY` ordinal bounds and slot correspondence.
Whenever `compileGroupByTerm items (.expr e)` emits `.ordinal pos1`, `pos1` is a valid 1-based
index into `items` (`1 ≤ pos1 ≤ items.length`) pointing to `SelectSlot.exprSlot e`. -/
theorem positional_group_by_ordinal_in_bounds_and_matches_expr
    {Col Expr : Type} [DecidableEq Expr]
    (items : List (SelectSlot Col Expr))
    (e : Expr)
    (pos1 : Nat)
    (hComp : compileGroupByTerm items (.expr e) = .ordinal pos1) :
    1 ≤ pos1 ∧ pos1 ≤ items.length ∧ items[pos1 - 1]? = some (.exprSlot e) := by
  unfold compileGroupByTerm at hComp
  cases hFind : findSelectExprIdx items e with
  | none => simp [hFind] at hComp
  | some idx =>
    simp only [hFind, CompiledGroupByTerm.ordinal.injEq] at hComp
    subst hComp
    unfold findSelectExprIdx at hFind
    rcases findSelectExprIdx_go_spec items e 0 idx hFind with ⟨_, hLt, hGet⟩
    simp only [Nat.sub_zero] at hLt hGet
    refine ⟨Nat.succ_le_succ (Nat.zero_le idx), hLt, ?_⟩
    simpa using hGet

/-- Theorem 7: Evaluation preservation for compiled `GROUP BY` terms.
For every row `r`, evaluating `compileGroupByTerm items term` (via 1-based ordinal lookup for
selected expressions or direct rendering for unselected expressions and columns) yields the
exact same value as evaluating `term` directly. -/
theorem positional_group_by_eval_equals_expr_eval
    {Row Col Expr Val : Type} [DecidableEq Expr]
    (evalCol : Col → Row → Val)
    (evalExpr : Expr → Row → Val)
    (items : List (SelectSlot Col Expr))
    (term : GroupByIrTerm Col Expr)
    (r : Row) :
    evalCompiledGroupByTerm evalCol evalExpr items (compileGroupByTerm items term) r =
      some (evalGroupByIrTerm evalCol evalExpr term r) := by
  cases term with
  | col c => rfl
  | expr e =>
    unfold compileGroupByTerm evalGroupByIrTerm
    cases hFind : findSelectExprIdx items e with
    | none => simp [hFind, evalCompiledGroupByTerm]
    | some idx =>
      have hSpec := findSelectExprIdx_go_spec items e 0 idx hFind
      rcases hSpec with ⟨_, _, hGet⟩
      simp only [Nat.sub_zero] at hGet
      simp [hFind, evalCompiledGroupByTerm, hGet]

/-- Theorem 8: Equivalence-class invariance of positional `GROUP BY`.
Compiling an arbitrary list of `GroupByIrTerm`s (mixing columns, selected expressions as
1-based ordinals, and unselected inline expressions) induces the exact same row-grouping
equivalence relation as evaluating the uncompiled terms directly. -/
theorem positional_group_by_same_equivalence_classes
    {Row Col Expr Val : Type} [DecidableEq Expr]
    (evalCol : Col → Row → Val)
    (evalExpr : Expr → Row → Val)
    (items : List (SelectSlot Col Expr))
    (terms : List (GroupByIrTerm Col Expr))
    (r1 r2 : Row) :
    sameGroupByClass
      (fun r => terms.map (fun t =>
        evalCompiledGroupByTerm evalCol evalExpr items (compileGroupByTerm items t) r))
      r1 r2 ↔
    sameGroupByClass
      (fun r => terms.map (fun t => evalGroupByIrTerm evalCol evalExpr t r))
      r1 r2 := by
  unfold sameGroupByClass
  dsimp only
  have hMap : ∀ r,
      terms.map (fun t =>
        evalCompiledGroupByTerm evalCol evalExpr items (compileGroupByTerm items t) r) =
      (terms.map (fun t => evalGroupByIrTerm evalCol evalExpr t r)).map some := by
    intro r
    simp [positional_group_by_eval_equals_expr_eval, List.map_map]
  rw [hMap r1, hMap r2]
  have hSomeInj : ∀ (l1 l2 : List Val), l1.map some = l2.map some → l1 = l2 := by
    intro l1
    induction l1 with
    | nil =>
      intro l2 h
      cases l2 with
      | nil => rfl
      | cons _ _ => simp at h
    | cons x xs ih =>
      intro l2 h
      cases l2 with
      | nil => simp at h
      | cons y ys =>
        simp only [List.map_cons, List.cons.injEq, Option.some.injEq] at h
        rw [h.1, ih ys h.2]
  constructor
  · exact hSomeInj _ _
  · intro h
    exact congrArg (List.map some) h

/-- Theorem 9: Zero duplicate parameters for selected `GROUP BY` expressions.
Whenever `SelectSlot.exprSlot e` appears in `select_items`, `compileGroupByTerm items (.expr e)`
emits a positional `.ordinal` and introduces 0 extra SQL parameter placeholders in `GROUP BY`. -/
theorem positional_group_by_zero_duplicate_params
    {Col Expr : Type} [DecidableEq Expr]
    (exprParamCount : Expr → Nat)
    (items : List (SelectSlot Col Expr))
    (e : Expr)
    (hSelected : SelectSlot.exprSlot e ∈ items) :
    ∃ pos1,
      compileGroupByTerm items (.expr e) = .ordinal pos1 ∧
      compiledGroupByExtraParams exprParamCount (compileGroupByTerm items (.expr e)) = 0 := by
  rcases findSelectExprIdx_go_some_of_mem items e 0 hSelected with ⟨idx, hFind⟩
  refine ⟨idx + 1, ?_, ?_⟩
  · simp [compileGroupByTerm, findSelectExprIdx, hFind]
  · simp [compileGroupByTerm, findSelectExprIdx, hFind, compiledGroupByExtraParams]

/-! ### Proofs for Section 3: Multi-Hop M2M PK Hop Trimming Soundness -/

/-- Theorem 10: Multi-hop M2M PK hop trimming exactness.
Under foreign-key referential integrity from `through.targetPk` to `target.pk`, trimming the
final join hop (`Base -> Mid -> Through -> Target` to `Base -> Mid -> Through`) and projecting
`through.targetPk` produces the exact same sequence of `Option Nat` target PKs (including all
`none` rows) as joining all the way to `Target`. -/
theorem multihop_m2m_pk_trim_exact_multiset
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (targetLookup : Nat → Option TargetRow)
    (hIntegrity : ∀ tr ∈ through, ∃ tgt, targetLookup tr.targetPk = some tgt ∧ tgt.pk = tr.targetPk)
    (baseRows : List M2mBaseRow) :
    trimmedTwoHopM2mPkValues midExists through baseRows =
      fullThreeHopM2mPkValues midExists through targetLookup baseRows := by
  unfold trimmedTwoHopM2mPkValues fullThreeHopM2mPkValues
  congr 1
  apply List.map_congr_left
  intro b _
  unfold trimmedTwoHopM2mPksForRow fullThreeHopM2mPksForRow
  cases b.fkId with
  | none => rfl
  | some mid =>
    cases hMid : midExists mid with
    | false => simp [hMid]
    | true =>
      simp only [hMid, Bool.not_true, Bool.false_eq_true, ↓reduceIte]
      have hSub :
          ∀ ms : List ThroughRow,
            (∀ tr ∈ ms, tr ∈ through) →
            ms.map (fun tr => some tr.targetPk) =
              ms.map (fun tr => (targetLookup tr.targetPk).map (·.pk)) := by
        intro ms hMem
        apply List.map_congr_left
        intro tr hIn
        rcases hIntegrity tr (hMem tr hIn) with ⟨tgt, hLookup, hPk⟩
        simp [hLookup, hPk]
      cases hFilt : through.filter (fun tr => tr.midId == mid) with
      | nil => rfl
      | cons m ms =>
        apply hSub (m :: ms)
        intro tr hIn
        have hInFilt : tr ∈ through.filter (fun tr => tr.midId == mid) := by
          rw [hFilt]; exact hIn
        exact (List.mem_filter.mp hInFilt).1

/-- Theorem 11: Nullable intermediate FK and empty M2M preservation under trimmed multi-hop
projection. A base row with `fkId = none`, an unmatched `Mid`, or a `Mid` with zero `Through`
rows always produces `[none]` under both trimmed and full plans. -/
theorem multihop_m2m_pk_trim_preserves_null_fk_and_empty_m2m
    (midExists : Nat → Bool)
    (through : List ThroughRow)
    (targetLookup : Nat → Option TargetRow)
    (baseId mid : Nat)
    (hEmpty : through.filter (fun tr => tr.midId == mid) = []) :
    trimmedTwoHopM2mPksForRow midExists through ⟨baseId, none⟩ = [none] ∧
    fullThreeHopM2mPksForRow midExists through targetLookup ⟨baseId, none⟩ = [none] ∧
    trimmedTwoHopM2mPksForRow midExists through ⟨baseId, some mid⟩ = [none] ∧
    fullThreeHopM2mPksForRow midExists through targetLookup ⟨baseId, some mid⟩ = [none] := by
  refine ⟨rfl, rfl, ?_, ?_⟩
  · unfold trimmedTwoHopM2mPksForRow
    cases midExists mid <;> simp [hEmpty]
  · unfold fullThreeHopM2mPksForRow
    cases midExists mid <;> simp [hEmpty]

/-- Theorem 12: Hardened `_trim_m2m_pk_hop` guard rejects non-auto-created reverse O2O
primary-key hops while permitting genuine auto-created M2M target hops. -/
theorem m2m_pk_trim_guard_rejects_reverse_o2o_pk (c : HopTrimCandidate) :
    (c.prevIsAutoCreatedThrough = false → canTrimM2mPkHop c = false) ∧
    (c.prevKeyIsTargetThrough = false → canTrimM2mPkHop c = false) ∧
    canTrimM2mPkHop ⟨true, true, true, true, true, true⟩ = true := by
  refine ⟨?_, ?_, rfl⟩
  · intro h; simp [canTrimM2mPkHop, h]
  · intro h; simp [canTrimM2mPkHop, h]

end Stochelo.JoinedOrderExprGroupBy
