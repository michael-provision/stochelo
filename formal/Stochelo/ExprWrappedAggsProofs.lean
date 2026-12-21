import Stochelo.ExprWrappedAggs

namespace Stochelo.ExprWrappedAggs

/-- Theorem 1: Unary SQL negation `evalNeg v` coincides identically with Django's
`Combinable.__neg__` representation `v * -1` on every SQL value (including `NULL` and
non-integer values). -/
theorem evalNeg_eq_mul_neg_one (v : Val) :
    evalNeg v = evalArithOp .mul v (.int (-1)) := by
  cases v with
  | null => rfl
  | int n =>
    simp [evalNeg, evalArithOp]
  | str s => rfl
  | bool b => rfl

/-- Theorem 2: On an empty group, `Coalesce(Sum(e), d)` evaluates to the default `d`. -/
theorem coalesceSum_empty (e : ScalarExpr) (d : Val) :
    evalWrappedAgg (coalesceSum e d) [] = d := by
  cases d <;> simp [coalesceSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
    evalFilteredAgg, evalAggRaw, nonNullVals, sumIntVals]

/-- Theorem 3: Whenever `Sum(e)` yields a non-empty sum `total` over `grp`,
`Coalesce(Sum(e), d)` evaluates to `.int total` (preserving the aggregate result). -/
theorem coalesceSum_nonempty
    (e : ScalarExpr) (d : Val) (grp : List JoinedEnv) (total : Int)
    (hSum : sumIntVals (nonNullVals e grp) = some total) :
    evalWrappedAgg (coalesceSum e d) grp = .int total := by
  simp [coalesceSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
    evalFilteredAgg, evalAggRaw, hSum]

/-- Theorem 4: Whenever every row in `grp` evaluates `e` to `NULL`, `Coalesce(Sum(e), d)`
falls back to the default `d`. -/
theorem coalesceSum_all_null
    (e : ScalarExpr) (d : Val) (grp : List JoinedEnv)
    (hNone : sumIntVals (nonNullVals e grp) = none) :
    evalWrappedAgg (coalesceSum e d) grp = d := by
  cases d <;> simp [coalesceSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
    evalFilteredAgg, evalAggRaw, hNone]

/-- Theorem 5: `Coalesce(-Sum(e, filter), d)` via unary negation and
`Coalesce(Sum(e, filter) * -1, d)` via Django's `Combinable.__neg__` evaluate identically
on every group and default. -/
theorem coalesceNegSum_eq_mulNegOne
    (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) (d : Val) (grp : List JoinedEnv) :
    evalWrappedAgg (coalesceNegSum e flt d) grp =
      evalWrappedAgg (coalesceMulNegOneSum e flt d) grp := by
  simp only [coalesceNegSum, coalesceMulNegOneSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce]
  rw [evalNeg_eq_mul_neg_one]

/-- Theorem 6: On an empty group, `Coalesce(-Sum(e, filter), 0)` evaluates to `.int 0`
(preserving the default through negation). -/
theorem coalesceNegSum_empty
    (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) :
    evalWrappedAgg (coalesceNegSum e flt (.int 0)) [] = .int 0 := by
  cases flt <;> simp [coalesceNegSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
    evalFilteredAgg, evalAggRaw, nonNullVals, sumIntVals, evalNeg]

/-- Theorem 7: When no row in `grp` satisfies the aggregate `FILTER (WHERE pred)`,
`Coalesce(-Sum(e, some pred), 0)` evaluates to `.int 0`. -/
theorem coalesceNegSum_filtered_empty
    (e : ScalarExpr) (pred : JoinedEnv → Bool) (grp : List JoinedEnv)
    (hNoMatch : grp.filter pred = []) :
    evalWrappedAgg (coalesceNegSum e (some pred) (.int 0)) grp = .int 0 := by
  simp [coalesceNegSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
    evalFilteredAgg, hNoMatch, evalAggRaw, nonNullVals, sumIntVals, evalNeg]

/-- Theorem 8: Whenever the filtered sum over `grp` is `some total`,
`Coalesce(-Sum(e, filter), 0)` (and equivalently `Coalesce(Sum(e, filter) * -1, 0)`)
evaluates to `.int (-total)`. -/
theorem coalesceNegSum_nonempty
    (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) (grp : List JoinedEnv) (total : Int)
    (hSum : sumIntVals (nonNullVals e (match flt with | none => grp | some p => grp.filter p)) =
      some total) :
    evalWrappedAgg (coalesceNegSum e flt (.int 0)) grp = .int (-total) ∧
    evalWrappedAgg (coalesceMulNegOneSum e flt (.int 0)) grp = .int (-total) := by
  have hUnary : evalWrappedAgg (coalesceNegSum e flt (.int 0)) grp = .int (-total) := by
    cases flt <;> simp [coalesceNegSum, evalWrappedAgg, evalWrappedAgg.evalCoalesce,
      evalFilteredAgg, evalAggRaw, evalNeg] at hSum ⊢ <;> simp [hSum]
  exact ⟨hUnary, (coalesceNegSum_eq_mulNegOne e flt (.int 0) grp).symm.trans hUnary⟩

/-- Theorem 9: For any wrapped aggregate expression `e` and non-null literal default `d`,
`Coalesce(e, d)` never evaluates to `NULL` and its static nullability flag is `false`
(justifying elision of redundant `IS NOT NULL` guards in negated `HAVING` clauses). -/
theorem coalesce_with_nonnull_default_never_null
    (e : WrappedAggExpr) (d : Val) (grp : List JoinedEnv)
    (hd : d.isNull = false) :
    evalWrappedAgg (.coalesce [e, .lit d]) grp ≠ .null ∧
    wrappedAggCanBeNull (.coalesce [e, .lit d]) = false := by
  constructor
  · simp only [evalWrappedAgg, evalWrappedAgg.evalCoalesce]
    cases h : evalWrappedAgg e grp with
    | null =>
      cases d with
      | null => simp [Val.isNull] at hd
      | int _ => simp
      | str _ => simp
      | bool _ => simp
    | int n => simp
    | str s => simp
    | bool b => simp
  · simp [wrappedAggCanBeNull, wrappedAggCanBeNull.canBeNullList, hd]

/-- Theorem 10: `Coalesce(Sum(e), d)` and `Coalesce(-Sum(e, flt), d)` are both detected
as aggregate-bearing expressions (`containsAgg = true`). -/
theorem coalesceSum_and_coalesceNegSum_containsAgg
    (e : ScalarExpr) (flt : Option (JoinedEnv → Bool)) (d : Val) :
    (coalesceSum e d).containsAgg = true ∧
    (coalesceNegSum e flt d).containsAgg = true ∧
    (coalesceMulNegOneSum e flt d).containsAgg = true := by
  simp [coalesceSum, coalesceNegSum, coalesceMulNegOneSum,
    WrappedAggExpr.containsAgg, WrappedAggExpr.containsAgg.hasAggList]

/-- Theorem 11: Any select list containing an aggregate-bearing wrapped expression requires
`GROUP BY`. -/
theorem wrappedAgg_requires_groupBy
    (items : List SelectEntry) (alias : String) (e : WrappedAggExpr)
    (hMem : SelectEntry.wrappedAgg alias e ∈ items)
    (hAgg : e.containsAgg = true) :
    queryRequiresGroupBy items = true := by
  unfold queryRequiresGroupBy
  rw [List.any_eq_true]
  exact ⟨.wrappedAgg alias e, hMem, by simp [SelectEntry.isAggBearing, hAgg]⟩

/-- Theorem 12: Every column emitted by `extractGroupByCols` originates strictly from a
`SelectEntry.col` entry; aggregate-bearing `wrappedAgg` and `bareAgg` entries are excluded
from the `GROUP BY` column list and do not cause rejection. -/
theorem extractGroupByCols_excludes_wrappedAggs :
    ∀ (items : List SelectEntry) (cols : List ColRef),
      extractGroupByCols items = some cols →
      ∀ c ∈ cols, SelectEntry.col c ∈ items := by
  intro items
  induction items with
  | nil =>
    intro cols h c hc
    simp [extractGroupByCols] at h
    subst h
    cases hc
  | cons entry rest ih =>
    intro cols h c hc
    cases entry with
    | col cref =>
      simp only [extractGroupByCols] at h
      cases hRest : extractGroupByCols rest with
      | none => simp [hRest] at h
      | some restCols =>
        simp [hRest] at h
        subst h
        simp only [List.mem_cons] at hc ⊢
        rcases hc with rfl | hTail
        · exact Or.inl rfl
        · exact Or.inr (ih restCols hRest c hTail)
    | bareAgg a =>
      simp only [extractGroupByCols] at h
      exact List.mem_cons_of_mem _ (ih cols h c hc)
    | wrappedAgg a e =>
      simp only [extractGroupByCols] at h
      cases hAgg : e.containsAgg with
      | false => simp [hAgg] at h
      | true =>
        simp [hAgg] at h
        exact List.mem_cons_of_mem _ (ih cols h c hc)
    | plainExpr a =>
      simp [extractGroupByCols] at h

/-- Theorem 13: Appending any aggregate-bearing `wrappedAgg` entry to a select list preserves
the extracted `GROUP BY` column list unchanged. -/
theorem extractGroupByCols_cons_wrappedAgg
    (alias : String) (e : WrappedAggExpr) (rest : List SelectEntry)
    (hAgg : e.containsAgg = true) :
    extractGroupByCols (.wrappedAgg alias e :: rest) = extractGroupByCols rest := by
  simp [extractGroupByCols, hAgg]

end Stochelo.ExprWrappedAggs
