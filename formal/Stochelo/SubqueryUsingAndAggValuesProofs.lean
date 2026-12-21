import Stochelo.SubqueryUsingAndAggValues

namespace Stochelo.SubqueryUsingAndAggValues

/-- Theorem 1: `subqDbsCompatible` holds iff every collected subquery DB alias equals `outerDb`. -/
theorem subqDbsCompatible_iff (outerDb : String) (dbs : List String) :
    subqDbsCompatible outerDb dbs = true ↔ ∀ d ∈ dbs, d = outerDb := by
  unfold subqDbsCompatible
  rw [List.all_eq_true]
  constructor
  · intro h d hd
    exact beq_iff_eq.mp (h d hd)
  · intro h d hd
    exact beq_iff_eq.mpr (h d hd)

/-- Theorem 2: Native routing executes iff every inner subquery DB alias matches `outerDb`;
any mismatch forces fallback to Django. -/
theorem routeWithSubqDbs_sound (outerDb : String) (dbs : List String) :
    (routeWithSubqDbs outerDb dbs = .native ↔ ∀ d ∈ dbs, d = outerDb) ∧
    (∀ d ∈ dbs, d ≠ outerDb → routeWithSubqDbs outerDb dbs = .fallbackDjango) := by
  constructor
  · unfold routeWithSubqDbs
    cases h : subqDbsCompatible outerDb dbs with
    | true =>
      simp only [ite_true, true_iff]
      exact (subqDbsCompatible_iff outerDb dbs).mp h
    | false =>
      simp only [Bool.false_eq_true, ite_false, reduceCtorEq, false_iff]
      intro hAll
      have hTrue := (subqDbsCompatible_iff outerDb dbs).mpr hAll
      rw [h] at hTrue
      cases hTrue
  · intro d hd hNe
    unfold routeWithSubqDbs
    cases h : subqDbsCompatible outerDb dbs with
    | false => rfl
    | true =>
      have hEq := (subqDbsCompatible_iff outerDb dbs).mp h d hd
      exact absurd hEq hNe

/-- Theorem 3: DB compatibility distributes cleanly over list concatenation (combinators, chained filters,
and multiple annotations preserve exact compatibility). -/
theorem subqDbsCompatible_append (outerDb : String) (dbs1 dbs2 : List String) :
    subqDbsCompatible outerDb (dbs1 ++ dbs2) =
      (subqDbsCompatible outerDb dbs1 && subqDbsCompatible outerDb dbs2) := by
  unfold subqDbsCompatible
  simp [List.all_append]

/-- Auxiliary lemma: `collectSubqDbsForest` contains the collected DB aliases of every child tree. -/
theorem mem_collectSubqDbsForest_of_mem {child : SubqDbTree} {children : List SubqDbTree}
    (hChild : child ∈ children) {d : String} (hd : d ∈ collectSubqDbs child) :
    d ∈ collectSubqDbsForest children := by
  induction children with
  | nil => cases hChild
  | cons c cs ih =>
    simp only [List.mem_cons] at hChild
    simp only [collectSubqDbsForest, List.mem_append]
    rcases hChild with rfl | hRest
    · exact Or.inl hd
    · exact Or.inr (ih hRest)

/-- Theorem 4: If a nested `SubqDbTree` passes `subqDbsCompatible`, then its own explicit DB (when present)
equals `outerDb` and every child subtree also passes `subqDbsCompatible`. -/
theorem collectSubqDbs_nested_sound
    (outerDb : String) (explicitDb : Option String) (children : List SubqDbTree)
    (hCompat : subqDbsCompatible outerDb (collectSubqDbs (.node explicitDb children)) = true) :
    (∀ d, explicitDb = some d → d = outerDb) ∧
    (∀ child ∈ children, subqDbsCompatible outerDb (collectSubqDbs child) = true) := by
  have hAll := (subqDbsCompatible_iff outerDb _).mp hCompat
  constructor
  · intro d hEq
    subst hEq
    apply hAll d
    simp [collectSubqDbs]
  · intro child hMem
    rw [subqDbsCompatible_iff]
    intro d hd
    have hInForest := mem_collectSubqDbsForest_of_mem hMem hd
    apply hAll d
    cases explicitDb with
    | none => simpa [collectSubqDbs] using hInForest
    | some db =>
      simp only [collectSubqDbs, List.mem_cons]
      exact Or.inr hInForest

/-- Theorem 5: Post-aggregate `.values(...)` projection preserves `GROUP BY` columns, group partitions,
and output row count identically. -/
theorem projectGroupedPlan_preserves_groupBy_and_rowCount
    (plan projected : GroupedPlan) (reqItems : List AggSelectItem) (rows : List Row)
    (hProj : projectGroupedPlan plan reqItems = some projected) :
    projected.groupByCols = plan.groupByCols ∧
    groupRows projected.groupByCols rows = groupRows plan.groupByCols rows ∧
    (evalGroupedPlan projected rows).length = (evalGroupedPlan plan rows).length := by
  unfold projectGroupedPlan at hProj
  split at hProj
  · cases hProj
    refine ⟨rfl, rfl, ?_⟩
    simp [evalGroupedPlan]
  · cases hProj

/-- Theorem 6: Projecting a grouped plan to a single aggregate (`values("run_id").annotate(total=Count(...)).values("total")`)
evaluates that aggregate over the exact partitions produced by the original `GROUP BY` columns. -/
theorem projectGroupedPlan_single_agg_exact
    (plan : GroupedPlan) (alias : String) (aggFn : List Row → Val) (rows : List Row)
    (hNonEmpty : plan.groupByCols.isEmpty = false) :
    ∃ projected,
      projectGroupedPlan plan [.agg alias aggFn] = some projected ∧
      evalGroupedPlan projected rows =
        (groupRows plan.groupByCols rows).map (fun (_, grp) => [aggFn grp]) := by
  have hAllowed : postAggValuesAllowed plan.groupByCols [.agg alias aggFn] = true := by
    simp [postAggValuesAllowed, hNonEmpty]
  refine ⟨{ groupByCols := plan.groupByCols, selectItems := [.agg alias aggFn] }, ?_, ?_⟩
  · simp [projectGroupedPlan, hAllowed]
  · simp [evalGroupedPlan, evalAggSelectItem]

/-- Theorem 7: Any post-aggregate `.values(...)` request containing a column not present in `groupByCols`
is rejected (`none`), forcing fallback to Django rather than emitting an invalid or altered `GROUP BY`. -/
theorem projectGroupedPlan_rejects_ungrouped_col
    (plan : GroupedPlan) (reqItems : List AggSelectItem) (colName : String)
    (hMem : AggSelectItem.col colName ∈ reqItems)
    (hNotGrouped : plan.groupByCols.contains colName = false) :
    projectGroupedPlan plan reqItems = none := by
  have hFalse : postAggValuesAllowed plan.groupByCols reqItems = false := by
    unfold postAggValuesAllowed
    cases hEmpty : plan.groupByCols.isEmpty with
    | true => simp
    | false =>
      simp only [Bool.not_false, Bool.true_and]
      cases hAll : reqItems.all (fun item =>
        match item with
        | .col name => plan.groupByCols.contains name
        | .agg _ _ => true) with
      | false => rfl
      | true =>
        have hItem := List.all_eq_true.mp hAll (.col colName) hMem
        dsimp only at hItem
        rw [hNotGrouped] at hItem
        cases hItem
  simp [projectGroupedPlan, hFalse]

/-- Theorem 8: `Coalesce(Subquery(...), Value(fb))` preserves non-null subquery results, replaces `NULL`
(empty subquery) with `fb`, and is guaranteed non-null whenever `fb ≠ .null`. -/
theorem coalesce_subquery_nonnull_fallback (subRes fb : Val) (hFb : fb ≠ .null) :
    evalCoalesce2 .null fb = fb ∧
    (subRes ≠ .null → evalCoalesce2 subRes fb = subRes) ∧
    evalCoalesce2 subRes fb ≠ .null := by
  refine ⟨rfl, ?_, ?_⟩
  · intro hNe
    cases subRes with
    | null => exact absurd rfl hNe
    | int _ => rfl
    | str _ => rfl
    | bool _ => rfl
  · cases subRes with
    | null => simpa [evalCoalesce2, Val.isNull] using hFb
    | int _ => simp [evalCoalesce2, Val.isNull]
    | str _ => simp [evalCoalesce2, Val.isNull]
    | bool _ => simp [evalCoalesce2, Val.isNull]

/-- Theorem 9: `Case`/`When` nullability soundness: when `caseCanBeNull` is `false` and every branch result
plus `defaultVal` respects its nullability flag (such as `Coalesce(Subquery(...), Value(""))`),
`evalCaseWhen` is guaranteed non-null. -/
theorem caseWhen_nonnull_of_branches
    (branches : List (Bool × Val)) (defaultVal : Val)
    (hDef : defaultVal ≠ .null)
    (hBranches : ∀ p ∈ branches, p.2 ≠ .null) :
    evalCaseWhen branches defaultVal ≠ .null := by
  induction branches with
  | nil => exact hDef
  | cons b rest ih =>
    rcases b with ⟨cond, res⟩
    simp only [evalCaseWhen]
    cases cond with
    | true =>
      simp only [ite_true]
      exact hBranches (true, res) (List.mem_cons_self ..)
    | false =>
      simp only [Bool.false_eq_true, ite_false]
      exact ih (fun p hp => hBranches p (List.mem_cons_of_mem _ hp))

/-- Corollary: `caseCanBeNull` returning `false` implies every branch flag and `defaultNullable` are `false`. -/
theorem caseCanBeNull_false_iff (branchNullables : List Bool) (defaultNullable : Bool) :
    caseCanBeNull branchNullables defaultNullable = false ↔
      defaultNullable = false ∧ ∀ b ∈ branchNullables, b = false := by
  unfold caseCanBeNull
  rw [Bool.or_eq_false_iff]
  constructor
  · rintro ⟨hDef, hAny⟩
    refine ⟨hDef, ?_⟩
    intro b hb
    cases b with
    | false => rfl
    | true =>
      have hTrue : branchNullables.any id = true :=
        List.any_eq_true.mpr ⟨true, hb, rfl⟩
      rw [hTrue] at hAny
      cases hAny
  · rintro ⟨hDef, hAll⟩
    refine ⟨hDef, ?_⟩
    cases hAny : branchNullables.any id with
    | false => rfl
    | true =>
      rcases List.any_eq_true.mp hAny with ⟨b, hb, hId⟩
      have hB := hAll b hb
      subst hB
      cases hId

/-- Theorem 10: `evalCaseWhen` returns `defaultVal` iff all branch conditions are `false`, and
short-circuits immediately on the first `true` branch condition. -/
theorem caseWhen_first_true_and_default
    (branches : List (Bool × Val)) (defaultVal : Val) :
    ((∀ p ∈ branches, p.1 = false) → evalCaseWhen branches defaultVal = defaultVal) ∧
    (∀ res rest, evalCaseWhen ((true, res) :: rest) defaultVal = res) := by
  refine ⟨?_, ?_⟩
  · induction branches with
    | nil => intro _; rfl
    | cons b rest ih =>
      rcases b with ⟨cond, res⟩
      intro hAll
      have hCond : cond = false := hAll (cond, res) (List.mem_cons_self ..)
      subst hCond
      simp only [evalCaseWhen, Bool.false_eq_true, ite_false]
      exact ih (fun p hp => hAll p (List.mem_cons_of_mem _ hp))
  · intro res rest
    rfl

private theorem foldl_str_append_acc (xs : List String) (acc : String) :
    xs.foldl (fun r s => r ++ s) acc = acc ++ xs.foldl (fun r s => r ++ s) "" := by
  induction xs generalizing acc with
  | nil => simp
  | cons x rest ih =>
    simp only [List.foldl_cons, String.empty_append]
    rw [ih (acc ++ x), ih x, String.append_assoc]

/-- Auxiliary lemma: `String.join` distributes over list append. -/
private theorem string_join_append (xs ys : List String) :
    String.join (xs ++ ys) = String.join xs ++ String.join ys := by
  unfold String.join
  rw [List.foldl_append, foldl_str_append_acc]

/-- Theorem 11: Mixed-type `Concat` always produces a non-null string, and inserting `.null`
anywhere in its argument list leaves the result unchanged. -/
theorem evalMixedConcat_nonnull_and_null_identity (pre post : List Val) :
    evalMixedConcat (pre ++ post) ≠ .null ∧
    evalMixedConcat (pre ++ [.null] ++ post) = evalMixedConcat (pre ++ post) := by
  constructor
  · simp [evalMixedConcat]
  · unfold evalMixedConcat
    congr 1
    simp only [List.map_append, List.map_cons, List.map_nil, evalMixedConcatArg]
    rw [string_join_append, string_join_append, string_join_append]
    simp [String.join]

end Stochelo.SubqueryUsingAndAggValues
