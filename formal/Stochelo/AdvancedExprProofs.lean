import Stochelo.AdvancedExprs

namespace Stochelo

/-- Theorem 1: `Case(default=d)` with zero `When` branches evaluates identically to `d`. -/
theorem case_empty_branches_eq_default (d : AdvScalarExpr) (env : JoinedEnv) :
    evalAdvExpr (.caseWhen [] d) env = evalAdvExpr d env := rfl

/-- Theorem 2: Short-circuit first-match semantics for `CASE WHEN`. -/
theorem case_first_match_wins
    (cond : ExprFilterNode) (res default : AdvScalarExpr)
    (rest : List (ExprFilterNode × AdvScalarExpr)) (env : JoinedEnv)
    (hmatch : evalExprFilterDjango cond env = true) :
    evalAdvExpr (.caseWhen ((cond, res) :: rest) default) env = evalAdvExpr res env := by
  simp [evalAdvExpr, evalCaseBranches, hmatch]

/-- Theorem 3: `Concat` NEVER evaluates to `NULL`, even when all arguments are `NULL`. -/
theorem concat_nonNull_sound (args : List AdvScalarExpr) (env : JoinedEnv) :
    (evalAdvExpr (.concat args) env).isNull = false := by
  simp [evalAdvExpr, evalConcat, Val.isNull]

/-- Theorem 4: Exact `NULLIF(a, b)` equality identity (`NULLIF(a, a) = NULL`). -/
theorem nullIf_equal_is_null (a : Val) :
    evalNullIf a a = .null := by
  cases a <;> simp [evalNullIf]

/-- Theorem 5: Exact `NULLIF(a, b)` distinctness identity (`a != b -> NULLIF(a, b) = a`). -/
theorem nullIf_distinct_is_left (a b : Val) (hne : a ≠ b) :
    evalNullIf a b = a := by
  have hbeq : (a == b) = false := beq_false_of_ne hne
  cases a <;> simp [evalNullIf, hbeq]

/-- Theorem 6: `LOWER`, `UPPER`, and `LENGTH` strictly propagate `NULL`. -/
theorem string_funcs_null_propagation :
    evalLower .null = .null ∧ evalUpper .null = .null ∧ evalLength .null = .null :=
  ⟨rfl, rfl, rfl⟩

/-- Theorem 7: `CASE WHEN` non-nullability soundness: if `default` and every `then` branch
cannot evaluate to `NULL`, then the entire `CASE` expression can never evaluate to `NULL`. -/
private theorem caseBranches_some_nonNull
    (env : JoinedEnv) :
    ∀ (branches : List (ExprFilterNode × AdvScalarExpr)),
      (∀ p ∈ branches, (evalAdvExpr p.2 env).isNull = false) →
      ∀ v, evalCaseBranches env branches = some v → v.isNull = false
  | [], _, _, h => by simp [evalCaseBranches] at h
  | (cond, res) :: rest, hall, v, h => by
    simp only [evalCaseBranches] at h
    by_cases hm : evalExprFilterDjango cond env = true
    · simp only [hm, ↓reduceIte, Option.some.injEq] at h
      subst h
      exact hall (cond, res) (List.mem_cons_self ..)
    · simp only [hm, Bool.false_eq_true, ↓reduceIte] at h
      exact caseBranches_some_nonNull env rest
        (fun p hp => hall p (List.mem_cons_of_mem _ hp)) v h

theorem case_nonNull_sound
    (env : JoinedEnv) (default : AdvScalarExpr)
    (branches : List (ExprFilterNode × AdvScalarExpr))
    (hdef : (evalAdvExpr default env).isNull = false)
    (hall : ∀ p ∈ branches, (evalAdvExpr p.2 env).isNull = false) :
    (evalAdvExpr (.caseWhen branches default) env).isNull = false := by
  simp only [evalAdvExpr]
  cases h : evalCaseBranches env branches with
  | none => exact hdef
  | some v => exact caseBranches_some_nonNull env branches hall v h

/-- Theorem 8: `EXISTS(subquery)` is ALWAYS 2-valued definite (never `TriBool.u`),
so `NOT EXISTS(...)` never needs an `IS NOT NULL` guard. -/
theorem exists_always_definite
    (innerRows : List Row) (pred : Row → Row → Bool) (outerRow : Row) :
    (TriBool.not (evalExistsSql innerRows pred outerRow)).isTrue =
      !(evalExistsSubquery innerRows pred outerRow) := by
  unfold evalExistsSql
  cases evalExistsSubquery innerRows pred outerRow <;> rfl

/-- Theorem 9: Empty subquery short-circuit identities:
`EXISTS(∅) = false`, `NOT EXISTS(∅) = true`, and `ScalarSubquery(∅) = NULL`. -/
theorem empty_subquery_identities
    (pred : Row → Row → Bool) (projectCol : String) (outerRow : Row) :
    evalExistsSubquery [] pred outerRow = false ∧
    (TriBool.not (evalExistsSql [] pred outerRow)).isTrue = true ∧
    evalScalarSubquery [] pred projectCol outerRow = .null :=
  ⟨rfl, rfl, rfl⟩

/-- Theorem 10 (Counterexample): SQL `NOT (x IN (SELECT col ...))` evaluates to `UNKNOWN`
(dropping row `x`) when the subquery returns a `NULL` value, even when `x` is non-null
and does not match any non-null element. -/
theorem naive_not_in_nullable_subquery_unsound :
    ∃ (lhs : Val) (subVals : List Val),
      lhs.isNull = false ∧
      subVals.contains lhs = false ∧
      (TriBool.not (evalInSubquerySql lhs subVals)).isTrue = false := by
  exact ⟨.int 1, [.int 2, .null], rfl, rfl, rfl⟩

/-- Theorem 11: When a subquery never returns `NULL` and `lhs` is non-null,
SQL `NOT (lhs IN (SELECT ...))` equals exact 2-valued non-membership `!(subVals.contains lhs)`. -/
private theorem sqlEq_nonnull_is_ofBool (a b : Val)
    (ha : a.isNull = false) (hb : b.isNull = false) :
    Val.sqlEq a b = TriBool.ofBool (a == b) := by
  have heq : (a == b) = decide (a = b) := rfl
  rw [heq]
  cases a <;> cases b <;> simp [Val.isNull, Val.sqlEq, TriBool.ofBool] at ha hb ⊢

private theorem evalInSubquerySql_nonnull (lhs : Val) (hlhs : lhs.isNull = false) :
    ∀ (subVals : List Val),
      (∀ v ∈ subVals, v.isNull = false) →
      evalInSubquerySql lhs subVals = TriBool.ofBool (subVals.contains lhs)
  | [], _ => rfl
  | v :: rest, hnonnull => by
    have hv : v.isNull = false := hnonnull v (List.mem_cons_self ..)
    have hrest : ∀ u ∈ rest, u.isNull = false :=
      fun u hu => hnonnull u (List.mem_cons_of_mem _ hu)
    simp only [evalInSubquerySql, sqlEq_nonnull_is_ofBool lhs v hlhs hv,
      evalInSubquerySql_nonnull lhs hlhs rest hrest, List.contains_cons]
    cases (lhs == v) <;> cases rest.contains lhs <;> rfl

theorem not_in_nonnull_subquery_exact
    (lhs : Val) (hlhs : lhs.isNull = false)
    (subVals : List Val) (hnonnull : ∀ v ∈ subVals, v.isNull = false) :
    (TriBool.not (evalInSubquerySql lhs subVals)).isTrue = !(subVals.contains lhs) := by
  rw [evalInSubquerySql_nonnull lhs hlhs subVals hnonnull]
  cases subVals.contains lhs <;> rfl

/-- Theorem 12: Bidirectional soundness of the advanced-expression and subquery router. -/
theorem routeAdvancedExprQuery_sound (req : AdvancedExprRouteRequest) :
    routeAdvancedExprQuery req = .native ↔
      req.supportedVendor = true ∧
      req.concreteNonProxyModels = true ∧
      req.supportedAdvExpressionsOnly = true ∧
      req.subqueryValidSingleColOrExists = true ∧
      req.noNullableNotInSubquery = true ∧
      req.standardOutputFieldCoercion = true ∧
      req.standardHydration = true := by
  unfold routeAdvancedExprQuery
  cases req
  simp

end Stochelo
