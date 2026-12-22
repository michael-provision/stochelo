import Stochelo.IterInNegSubqHaving
import Stochelo.NegatedAnnotation3VLProofs
import Stochelo.SubqueryCastReplaceProofs

namespace Stochelo.IterInNegSubqHaving

open Stochelo
open Stochelo.NegatedAnnotation3VL
open Stochelo.SubqueryCastReplace

/-!
# PR 17 Formal Proofs: Iterable `__in`, Negated `IN` Subqueries, Multi-Valued `FILTER`,
# Negated Compound `HAVING`, and Window `QUALIFY`
-/

private theorem val_isNull_false_of_ne_null {v : Val} (h : v ≠ .null) :
    v.isNull = false := by
  cases v with
  | null => exact absurd rfl h
  | int _ => rfl
  | str _ => rfl
  | bool _ => rfl

private theorem triBool_and_true (x : TriBool) :
    TriBool.and x .t = x := by
  cases x <;> rfl

private theorem triBool_or_true_left (x : TriBool) :
    TriBool.or .t x = .t := by
  cases x <;> rfl

private theorem triBool_or_unknown_of_ne_true {a b : TriBool}
    (ha : a = .u) (hb : b ≠ .t) : TriBool.or a b = .u := by
  subst ha
  cases b with
  | t => exact absurd rfl hb
  | f => rfl
  | u => rfl

private theorem triBool_or_of_right_unknown {a : TriBool} (ha : a ≠ .t) :
    TriBool.or a .u = .u := by
  cases a with
  | t => exact absurd rfl ha
  | f => rfl
  | u => rfl

private theorem sqlEq_same_nonnull {v : Val} (hv : v ≠ .null) :
    Val.sqlEq v v = .t := by
  cases v with
  | null => exact absurd rfl hv
  | int _ => simp [Val.sqlEq, TriBool.ofBool]
  | str _ => simp [Val.sqlEq, TriBool.ofBool]
  | bool _ => simp [Val.sqlEq, TriBool.ofBool]

private theorem sqlEq_ne_nonnull {a b : Val} (ha : a ≠ .null) (hb : b ≠ .null) (hne : a ≠ b) :
    Val.sqlEq a b = .f := by
  cases a with
  | null => exact absurd rfl ha
  | int x =>
    cases b with
    | null => exact absurd rfl hb
    | int y =>
      have hxy : x ≠ y := fun h => hne (by rw [h])
      simp [Val.sqlEq, hxy, TriBool.ofBool]
    | str _ => rfl
    | bool _ => rfl
  | str x =>
    cases b with
    | null => exact absurd rfl hb
    | str y =>
      have hxy : x ≠ y := fun h => hne (by rw [h])
      simp [Val.sqlEq, hxy, TriBool.ofBool]
    | int _ => rfl
    | bool _ => rfl
  | bool x =>
    cases b with
    | null => exact absurd rfl hb
    | bool y =>
      have hxy : x ≠ y := fun h => hne (by rw [h])
      simp [Val.sqlEq, hxy, TriBool.ofBool]
    | int _ => rfl
    | str _ => rfl

private theorem sqlEq_null_right (v : Val) :
    Val.sqlEq v .null = .u := by
  cases v <;> rfl

private theorem sqlEq_nonnull_ofBool {a b : Val} (ha : a.isNull = false) (hb : b.isNull = false) :
    Val.sqlEq a b = TriBool.ofBool (a == b) := by
  cases a with
  | null => cases ha
  | int x =>
    cases b with
    | null => cases hb
    | int y =>
      by_cases h : x = y
      · subst h; simp [Val.sqlEq]
      · have hne : Val.int x ≠ Val.int y := fun heq => h (Val.int.inj heq)
        have hbf : (Val.int x == Val.int y) = false := beq_false_of_ne hne
        simp [Val.sqlEq, h, hbf]
    | str _ => rfl
    | bool _ => rfl
  | str x =>
    cases b with
    | null => cases hb
    | str y =>
      by_cases h : x = y
      · subst h; simp [Val.sqlEq]
      · have hne : Val.str x ≠ Val.str y := fun heq => h (Val.str.inj heq)
        have hbf : (Val.str x == Val.str y) = false := beq_false_of_ne hne
        simp [Val.sqlEq, h, hbf]
    | int _ => rfl
    | bool _ => rfl
  | bool x =>
    cases b with
    | null => cases hb
    | bool y =>
      cases x <;> cases y <;> decide
    | int _ => rfl
    | str _ => rfl

private theorem sqlGt_ofNat_zero (n : Nat) :
    Val.sqlGt (Val.int (Int.ofNat n)) (Val.int 0) = if n > 0 then .t else .f := by
  cases n with
  | zero => decide
  | succ k =>
    have hlt : ¬ ((↑k : Int) + 1 < 0) := by omega
    have hne : (↑k : Int) + 1 ≠ 0 := by omega
    simp [Val.sqlGt, Val.cmpNonNull, compare, compareOfLessAndEq, hlt, hne]

private theorem evalInSubquerySql_of_mem_nonnull {lhs : Val} (hlhs : lhs ≠ .null) :
    ∀ {vals : List Val}, lhs ∈ vals → evalInSubquerySql lhs vals = .t
  | [], h => by cases h
  | v :: rest, h => by
    unfold evalInSubquerySql
    cases List.mem_cons.mp h with
    | inl heq =>
      subst heq
      rw [sqlEq_same_nonnull hlhs, triBool_or_true_left]
    | inr hmem =>
      rw [evalInSubquerySql_of_mem_nonnull hlhs hmem]
      cases Val.sqlEq lhs v <;> rfl

private theorem evalInSubquerySql_not_mem_with_null {lhs : Val} (hlhs : lhs ≠ .null) :
    ∀ {vals : List Val}, lhs ∉ vals → Val.null ∈ vals → evalInSubquerySql lhs vals = .u
  | [], _, hnull => by cases hnull
  | v :: rest, hnotmem, hnull => by
    unfold evalInSubquerySql
    have hne : lhs ≠ v := fun heq => hnotmem (by simp [heq])
    have hnotrest : lhs ∉ rest := fun h => hnotmem (List.mem_cons_of_mem v h)
    have hRestNotTrue : evalInSubquerySql lhs rest ≠ .t := by
      intro hTrue
      have hIsTrue : (evalInSubquerySql lhs rest).isTrue = true := by rw [hTrue]; rfl
      have ⟨_, hMem⟩ := (evalInSubquerySql_isTrue_iff lhs rest).mp hIsTrue
      exact hnotrest hMem
    cases List.mem_cons.mp hnull with
    | inl hvNull =>
      subst hvNull
      rw [sqlEq_null_right lhs]
      exact triBool_or_unknown_of_ne_true rfl hRestNotTrue
    | inr hnullRest =>
      rw [evalInSubquerySql_not_mem_with_null hlhs hnotrest hnullRest]
      have hEqNotTrue : Val.sqlEq lhs v ≠ .t := by
        cases v with
        | null =>
          rw [sqlEq_null_right]
          decide
        | int _ | str _ | bool _ =>
          rw [sqlEq_ne_nonnull hlhs (by simp) hne]
          decide
      exact triBool_or_of_right_unknown hEqNotTrue

private theorem evalInSubquerySql_null_left_nonempty :
    ∀ {vals : List Val}, vals ≠ [] → evalInSubquerySql .null vals = .u
  | [], h => absurd rfl h
  | _ :: rest, _ => by
    unfold evalInSubquerySql
    have hRestNotTrue : evalInSubquerySql .null rest ≠ .t := by
      intro hTrue
      have hIsTrue : (evalInSubquerySql .null rest).isTrue = true := by rw [hTrue]; rfl
      have ⟨hNe, _⟩ := (evalInSubquerySql_isTrue_iff .null rest).mp hIsTrue
      exact hNe rfl
    exact triBool_or_unknown_of_ne_true rfl hRestNotTrue

private theorem evalInSubquerySql_all_nonnull (lhs : Val) (hlhs : lhs.isNull = false) :
    ∀ vals : List Val, (∀ v ∈ vals, v.isNull = false) →
      evalInSubquerySql lhs vals = TriBool.ofBool (vals.contains lhs)
  | [], _ => rfl
  | v :: rest, hnn => by
    have hv : v.isNull = false := hnn v (List.mem_cons_self ..)
    have hrest : ∀ u ∈ rest, u.isNull = false := fun u hu => hnn u (List.mem_cons_of_mem v hu)
    unfold evalInSubquerySql
    rw [sqlEq_nonnull_ofBool hlhs hv, evalInSubquerySql_all_nonnull lhs hlhs rest hrest,
      List.contains_cons]
    cases (lhs == v) <;> cases (rest.contains lhs) <;> rfl

private theorem filter_nonnull_idempotent (vals : List Val) :
    (vals.filter (fun v => !v.isNull)).filter (fun v => !v.isNull) =
      vals.filter (fun v => !v.isNull) := by
  induction vals with
  | nil => rfl
  | cons x xs ih =>
    cases hx : x.isNull with
    | true => simp [hx, ih]
    | false => simp [hx, ih]

private theorem mem_distinctNonNull_iff :
    ∀ (l : List Val) (x : Val), x ∈ distinctNonNull l ↔ x ∈ l ∧ x.isNull = false
  | [], x => by simp [distinctNonNull]
  | y :: ys, x => by
    unfold distinctNonNull
    have ih := mem_distinctNonNull_iff ys
    by_cases hskip : (y.isNull || (distinctNonNull ys).contains y) = true
    · simp only [hskip, ite_true]
      rw [ih x]
      constructor
      · rintro ⟨hx, hxn⟩
        exact ⟨List.mem_cons_of_mem y hx, hxn⟩
      · rintro ⟨hx, hxn⟩
        cases List.mem_cons.mp hx with
        | inl hxy =>
          subst hxy
          rw [hxn] at hskip
          have hmem : x ∈ distinctNonNull ys := List.mem_of_elem_eq_true (by simpa using hskip)
          exact ⟨((ih x).mp hmem).1, hxn⟩
        | inr hxys => exact ⟨hxys, hxn⟩
    · have hf : (y.isNull || (distinctNonNull ys).contains y) = false := Bool.eq_false_iff.mpr hskip
      simp only [hskip]
      have hyn : y.isNull = false := by
        cases h : y.isNull <;> simp [h] at hf ⊢
      constructor
      · intro hx
        cases List.mem_cons.mp hx with
        | inl hxy => exact ⟨hxy ▸ List.mem_cons_self .., hxy ▸ hyn⟩
        | inr hxys =>
          have ⟨h1, h2⟩ := (ih x).mp hxys
          exact ⟨List.mem_cons_of_mem y h1, h2⟩
      · rintro ⟨hx, hxn⟩
        cases List.mem_cons.mp hx with
        | inl hxy => exact hxy ▸ List.mem_cons_self ..
        | inr hxys => exact List.mem_cons_of_mem y ((ih x).mpr ⟨hxys, hxn⟩)

private theorem distinctNonNull_subset {a b : List Val}
    (hsub : ∀ x ∈ a, x ∈ b) :
    ∀ x ∈ distinctNonNull a, x ∈ distinctNonNull b := by
  intro x hx
  have ⟨hxa, hxn⟩ := (mem_distinctNonNull_iff a x).mp hx
  exact (mem_distinctNonNull_iff b x).mpr ⟨hsub x hxa, hxn⟩

private theorem distinctNonNull_nodup : ∀ l : List Val, (distinctNonNull l).Nodup
  | [] => List.nodup_nil
  | y :: ys => by
    unfold distinctNonNull
    have ih := distinctNonNull_nodup ys
    by_cases hskip : (y.isNull || (distinctNonNull ys).contains y) = true
    · simp only [hskip, ite_true]
      exact ih
    · simp only [hskip]
      have hf : (y.isNull || (distinctNonNull ys).contains y) = false := Bool.eq_false_iff.mpr hskip
      have hnotc : (distinctNonNull ys).contains y = false := by
        cases h1 : y.isNull <;> simp [h1] at hf ⊢
        exact hf
      have hnotmem : y ∉ distinctNonNull ys := fun hmem => by
        have htrue : (distinctNonNull ys).contains y = true := List.elem_eq_true_of_mem hmem
        rw [htrue] at hnotc
        cases hnotc
      exact List.nodup_cons.mpr ⟨hnotmem, ih⟩

private theorem nodup_length_le_of_subset {α : Type} [DecidableEq α] :
    ∀ {l1 l2 : List α}, l1.Nodup → (∀ x ∈ l1, x ∈ l2) → l1.length ≤ l2.length
  | [], _, _, _ => Nat.zero_le _
  | x :: xs, l2, hnd, hsub => by
    have ⟨hxNotIn, hxsNd⟩ := List.nodup_cons.mp hnd
    have hxIn : x ∈ l2 := hsub x (List.mem_cons_self ..)
    have hxsSub : ∀ y ∈ xs, y ∈ l2.erase x := by
      intro y hy
      have hyNe : y ≠ x := fun heq => hxNotIn (heq ▸ hy)
      exact (List.mem_erase_of_ne hyNe).mpr (hsub y (List.mem_cons_of_mem x hy))
    have hRec := nodup_length_le_of_subset hxsNd hxsSub
    have hEraseLen : (l2.erase x).length + 1 = l2.length := by
      rw [List.length_erase_of_mem hxIn]
      have hPos : 0 < l2.length := List.length_pos_of_mem hxIn
      omega
    show xs.length + 1 ≤ l2.length
    omega

/-! ### Part 1 Theorems: Iterable `__in` Materialization & One-Shot Safety -/

/-- Theorem 1: Pre-materializing a one-shot iterable preserves exact `IN` membership
matching stock Django across both native execution (`fallback = false`) and fallback
execution (`fallback = true`). -/
theorem materialize_preserves_in_membership
    (lhs : Val) (it : OneShotIter Val) (fallback : Bool) :
    materializedRoute lhs it fallback = stockEvalInIter lhs it := by
  cases fallback <;> rfl

/-- Theorem 2: Pre-materialization prevents silent iterator exhaustion on fallback:
whenever `it` yields a non-null element equal to `lhs`, `materializedRoute` evaluates to `.t`
under fallback, whereas unmaterialized routing exhausts `it` and evaluates to `.f`. -/
theorem materialize_prevents_fallback_exhaustion
    (lhs : Val) (it : OneShotIter Val)
    (hlhs : lhs ≠ .null) (hmem : lhs ∈ it.remaining) :
    materializedRoute lhs it true = .t ∧
    naiveUnmaterializedRoute lhs it true = .f := by
  constructor
  · unfold materializedRoute consumeOnce evalInListDirect
    dsimp only
    have hL : lhs.isNull = false := val_isNull_false_of_ne_null hlhs
    have hInFilt : lhs ∈ it.remaining.filter (fun v => !v.isNull) :=
      List.mem_filter.mpr ⟨hmem, by simp [hL]⟩
    cases hList : it.remaining.filter (fun v => !v.isNull) with
    | nil =>
      rw [hList] at hInFilt
      cases hInFilt
    | cons head tail =>
      simp only [List.isEmpty_cons, Bool.false_eq_true, ite_false]
      unfold Val.sqlInList
      dsimp only
      have hIdem := filter_nonnull_idempotent it.remaining
      rw [hList] at hIdem
      rw [hIdem]
      rw [hList] at hInFilt
      have hAny : ((head :: tail).any (fun v => decide (lhs = v))) = true :=
        List.any_eq_true.mpr ⟨lhs, hInFilt, by simp⟩
      simp [hAny, TriBool.ofBool]
  · rfl

/-- Theorem 3: An empty or null-only materialized iterable simplifies to `AlwaysFalse`
positively and `AlwaysTrue` under negation for every `lhs` and guard policy. -/
theorem materialize_empty_and_null_only_in
    (lhs : Val) (vals : List Val) (guardLhsNull : Bool)
    (hAllNull : ∀ v ∈ vals, v.isNull = true) :
    evalInListDirect lhs vals = .f ∧
    evalNegatedInListDirect lhs vals guardLhsNull = .t := by
  have hFiltNil : vals.filter (fun v => !v.isNull) = [] := by
    induction vals with
    | nil => rfl
    | cons x xs ih =>
      have hx : x.isNull = true := hAllNull x (List.mem_cons_self ..)
      have hxs : ∀ v ∈ xs, v.isNull = true := fun v hv => hAllNull v (List.mem_cons_of_mem x hv)
      simp [hx, ih hxs]
  simp [evalInListDirect, evalNegatedInListDirect, hFiltNil, TriBool.not]

/-! ### Part 2 Theorems: Negated `IN (SELECT ...)` 3VL Equivalence -/

/-- Theorem 4: Stochelo's compiled negated `IN (SELECT ...)` matches Django 6.0.11's exact
3VL semantics for every `lhs`, every subquery result list (including `NULL`s), and both
guarded (nullable column) and unguarded (non-nullable PK / annotation) policies. -/
theorem negatedInSubquery_matches_django_3vl
    (lhs : Val) (subVals : List Val) (lhsIsNullableCol : Bool) :
    compileNegatedInSubquery lhs subVals lhsIsNullableCol =
      djangoNegatedInSubquery lhs subVals lhsIsNullableCol := by
  cases lhsIsNullableCol <;> rfl

/-- Theorem 5: When `lhs ≠ NULL` and the subquery yields at least one `NULL`, `NOT (lhs IN subVals)`
never evaluates to `.t` (`isTrue = false`), matching SQL 3VL and Django 6.0.11 on both SQLite and
PostgreSQL 18 regardless of `guardLhsNull`. -/
theorem negatedInSubquery_nonnull_lhs_with_null_rhs_excludes
    (lhs : Val) (subVals : List Val) (guardLhsNull : Bool)
    (hlhs : lhs ≠ .null) (hNullIn : Val.null ∈ subVals) :
    (compileNegatedInSubquery lhs subVals guardLhsNull).isTrue = false := by
  have hL : lhs.isNull = false := val_isNull_false_of_ne_null hlhs
  unfold compileNegatedInSubquery
  by_cases hMem : lhs ∈ subVals
  · have hEval := evalInSubquerySql_of_mem_nonnull hlhs hMem
    cases guardLhsNull <;>
      simp [hEval, hL, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]
  · have hEval := evalInSubquerySql_not_mem_with_null hlhs hMem hNullIn
    cases guardLhsNull <;>
      simp [hEval, hL, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]

/-- Theorem 6: Exact 3VL separation for `lhs = NULL` when `subVals` is non-empty:
- Guarded (nullable column): `NOT (NULL IN subVals AND NULL IS NOT NULL) = .t` (row included).
- Unguarded (annotation LHS): `NOT (NULL IN subVals) = .u` (row excluded). -/
theorem negatedInSubquery_nullable_lhs_guard_includes_null
    (subVals : List Val) (hNonEmpty : subVals ≠ []) :
    compileNegatedInSubquery .null subVals true = .t ∧
    (compileNegatedInSubquery .null subVals true).isTrue = true ∧
    compileNegatedInSubquery .null subVals false = .u ∧
    (compileNegatedInSubquery .null subVals false).isTrue = false := by
  have hEval := evalInSubquerySql_null_left_nonempty hNonEmpty
  simp [compileNegatedInSubquery, hEval, Val.isNull, TriBool.ofBool, TriBool.and,
    TriBool.not, TriBool.isTrue]

/-- Theorem 7: When the subquery explicitly filters out `NULL`s (`col IS NOT NULL`),
negated `IN (SELECT ...)` over any non-null `lhs` reduces to classical anti-membership. -/
theorem negatedInSubquery_filtered_nonnull_subquery_sound
    (lhs : Val) (subVals : List Val) (guardLhsNull : Bool)
    (hlhs : lhs ≠ .null) :
    let filtered := subVals.filter (fun v => !v.isNull)
    (compileNegatedInSubquery lhs filtered guardLhsNull).isTrue = !(filtered.contains lhs) := by
  dsimp only
  have hL : lhs.isNull = false := val_isNull_false_of_ne_null hlhs
  have hAllNonNull : ∀ v ∈ subVals.filter (fun v => !v.isNull), v.isNull = false := by
    intro v hv
    have hBool : (!v.isNull) = true := (List.mem_filter.mp hv).2
    cases h : v.isNull <;> simp [h] at hBool ⊢
  have hEval := evalInSubquerySql_all_nonnull lhs hL (subVals.filter (fun v => !v.isNull)) hAllNonNull
  unfold compileNegatedInSubquery
  rw [hEval]
  cases guardLhsNull with
  | false =>
    cases (subVals.filter (fun v => !v.isNull)).contains lhs <;> rfl
  | true =>
    simp only [hL, Bool.not_false, TriBool.ofBool, triBool_and_true]
    cases (subVals.filter (fun v => !v.isNull)).contains lhs <;> rfl

/-- Theorem 8: When the subquery is empty (`[]`), `NOT (lhs IN ())` evaluates to `.t`
for every `lhs` (null or non-null) and every `guardLhsNull`, justifying `AlwaysFalse -> AlwaysTrue`
simplification in `FilterNode::simplify`. -/
theorem negatedInSubquery_statically_empty_is_always_true
    (lhs : Val) (guardLhsNull : Bool) :
    compileNegatedInSubquery lhs [] guardLhsNull = .t := by
  cases lhs <;> cases guardLhsNull <;> rfl

/-! ### Part 3 Theorems: Multi-Valued `FILTER` Negation, Compound `HAVING`, Grouped Subqueries -/

/-- Theorem 9: Row-level `FILTER (WHERE deleted_at IS NULL AND NOT (status = removed AND status IS NOT NULL))`
over a `LEFT OUTER JOIN`:
1. Live tag with `status = NULL` passes the filter (`true`).
2. Live tag with `status = removed` (`removed ≠ NULL`) is excluded (`false`).
3. Live tag with `status = active` (`active ≠ NULL`, `active ≠ removed`) passes (`true`).
4. Unmatched `LEFT OUTER JOIN` (`none`) yields `COUNT(DISTINCT tag_id) = 0`. -/
theorem m2m_filter_negation_preserves_null_status_and_excludes_removed
    (idCol deletedCol statusCol : String) (removedVal : Val) (hRem : removedVal ≠ .null) :
    (∀ t : Row, t deletedCol = .null → t statusCol = .null →
      evalTagKeptFilter deletedCol statusCol removedVal (some t) = true) ∧
    (∀ t : Row, t deletedCol = .null → t statusCol = removedVal →
      evalTagKeptFilter deletedCol statusCol removedVal (some t) = false) ∧
    (∀ t : Row, t deletedCol = .null → t statusCol ≠ .null → t statusCol ≠ removedVal →
      evalTagKeptFilter deletedCol statusCol removedVal (some t) = true) ∧
    countDistinctFiltered idCol (evalTagKeptFilter deletedCol statusCol removedVal) [none] = 0 := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro t hDel hStat
    simp [evalTagKeptFilter, evalTagLiveFilter, hDel, hStat, Val.isNull, Val.sqlEq,
      TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]
  · intro t hDel hStat
    have hEq := sqlEq_same_nonnull hRem
    have hRn := val_isNull_false_of_ne_null hRem
    simp [evalTagKeptFilter, evalTagLiveFilter, hDel, hStat, hEq, hRn,
      TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]
  · intro t hDel hStatNN hStatNe
    have hEq := sqlEq_ne_nonnull hStatNN hRem hStatNe
    simp [evalTagKeptFilter, evalTagLiveFilter, hDel, hEq, Val.isNull,
      TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]
  · unfold countDistinctFiltered
    cases h : evalTagKeptFilter deletedCol statusCol removedVal none <;>
      simp [h, distinctNonNull, Val.isNull]

/-- Theorem 10: Monotonicity of filtered `COUNT(DISTINCT)`: `raw_kept` never exceeds `raw_total`
on any list of joined tag rows. -/
theorem raw_kept_le_raw_total
    (idCol deletedCol statusCol : String) (removedVal : Val) (tagRows : List (Option Row)) :
    countDistinctFiltered idCol (evalTagKeptFilter deletedCol statusCol removedVal) tagRows ≤
      countDistinctFiltered idCol (evalTagLiveFilter deletedCol) tagRows := by
  unfold countDistinctFiltered
  apply nodup_length_le_of_subset (distinctNonNull_nodup _)
  apply distinctNonNull_subset
  intro x hx
  have ⟨opt, hOptMem, hEq⟩ := List.mem_map.mp hx
  have ⟨hInRows, hKept⟩ := List.mem_filter.mp hOptMem
  have hLive : evalTagLiveFilter deletedCol opt = true := by
    unfold evalTagKeptFilter at hKept
    exact (Bool.and_eq_true _ _ |>.mp hKept).1
  exact List.mem_map.mpr ⟨opt, List.mem_filter.mpr ⟨hInRows, hLive⟩, hEq⟩

/-- Theorem 11: Negated compound `HAVING NOT (raw_total > 0 AND raw_kept = 0)` on non-null
`Count` aggregates evaluates identically to classical `!(rawTotal > 0 && rawKept == 0)`. -/
theorem negated_compound_having_matches_django_3vl (rawTotal rawKept : Nat) :
    (evalNegatedCountCompoundHaving rawTotal rawKept).isTrue =
      !(decide (rawTotal > 0) && decide (rawKept = 0)) := by
  unfold evalNegatedCountCompoundHaving
  rw [sqlGt_ofNat_zero rawTotal]
  cases rawTotal with
  | zero =>
    simp [TriBool.and, TriBool.not, TriBool.isTrue]
  | succ _ =>
    cases rawKept with
    | zero =>
      simp [Val.sqlEq, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]
    | succ k =>
      have hne : (↑k : Int) + 1 ≠ 0 := by omega
      simp [Val.sqlEq, hne, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]

/-- Theorem 12: Negated `HAVING` on a nullable aggregate (`Sum`/`Avg`/`Min`/`Max`) under
Django 6.0.11 omits `IS NOT NULL`:
1. Single predicate `HAVING NOT (NULL > rhs)` yields `.u` (excluded), whereas adding an
   erroneous `IS NOT NULL` guard would wrongly yield `.t` (included).
2. Compound `HAVING NOT (NULL > 0 AND count > 0)` yields `.t` when `count = 0` (`UNKNOWN AND FALSE = FALSE`)
   and `.u` when `count > 0` (`UNKNOWN AND TRUE = UNKNOWN`). -/
theorem negated_nullable_agg_having_omits_null_guard_matches_django (rhs : Val) (countVal : Nat) :
    (evalNegatedAggGtHaving .null rhs false = .u ∧
     evalNegatedAggGtHaving .null rhs true = .t) ∧
    (countVal = 0 → evalNegatedSumAndCountHaving .null countVal = .t) ∧
    (countVal > 0 → evalNegatedSumAndCountHaving .null countVal = .u) := by
  refine ⟨?_, ?_, ?_⟩
  · simp [evalNegatedAggGtHaving, Val.sqlGt, Val.isNull, TriBool.ofBool, TriBool.and, TriBool.not]
  · intro h0
    subst h0
    decide
  · intro hPos
    unfold evalNegatedSumAndCountHaving
    rw [sqlGt_ofNat_zero countVal]
    simp only [hPos, ite_true]
    rfl

/-- Theorem 13: Outer `WHERE base.pk IN (SELECT id ... GROUP BY id HAVING h)` selects a base
row `r` (with non-null `pk`) iff `r.pk` is one of the grouped IDs satisfying `h`. -/
theorem grouped_having_values_id_in_subquery_equiv
    (baseRows : List Row)
    (pkCol : String)
    (groups : List (Val × List (Option Row)))
    (havingPred : List (Option Row) → Bool)
    (r : Row) (hr : r ∈ baseRows) (hPk : r pkCol ≠ .null) :
    r ∈ evalOuterInGroupedSubquery baseRows pkCol (evalGroupedHavingIds groups havingPred) ↔
      ∃ g ∈ groups, g.1 = r pkCol ∧ havingPred g.2 = true := by
  unfold evalOuterInGroupedSubquery evalGroupedHavingIds
  rw [List.mem_filter]
  constructor
  · rintro ⟨_, hIn⟩
    have ⟨_, hMem⟩ := (evalInSubquerySql_isTrue_iff (r pkCol) _).mp hIn
    have ⟨g, hgFilt, hgEq⟩ := List.mem_map.mp hMem
    have ⟨hgIn, hgPred⟩ := List.mem_filter.mp hgFilt
    exact ⟨g, hgIn, hgEq, hgPred⟩
  · rintro ⟨g, hgIn, hgEq, hgPred⟩
    refine ⟨hr, (evalInSubquerySql_isTrue_iff (r pkCol) _).mpr ⟨hPk, ?_⟩⟩
    exact List.mem_map.mpr ⟨g, List.mem_filter.mpr ⟨hgIn, hgPred⟩, hgEq⟩

/-! ### Part 4 Theorems: `QUALIFY` Derived-Table Wrapping for Filtered `Window` Annotations -/

private theorem applySlice_map {α β : Type} (xs : List α) (f : α → β)
    (start : Nat) (stop : Option Nat) :
    applySlice (xs.map f) start stop = (applySlice xs start stop).map f := by
  unfold applySlice
  cases stop with
  | none => simp [List.map_drop]
  | some s => simp [List.map_take, List.map_drop]

/-- Theorem 14: `QUALIFY` `COUNT(*)` and `EXISTS` agree identically with the cardinality and
non-emptiness of `QUALIFY` `SELECT` for every slice `[start, stop)`. -/
theorem qualify_count_and_exists_match_select {α : Type}
    (inner : List (WindowAugRow α))
    (qualifyPred : Val → Bool)
    (start : Nat)
    (stop : Option Nat) :
    evalQualifyCount inner qualifyPred start stop =
      (evalQualifySelect inner qualifyPred start stop).length ∧
    evalQualifyExists inner qualifyPred start stop =
      !(evalQualifySelect inner qualifyPred start stop).isEmpty := by
  unfold evalQualifyCount evalQualifyExists evalQualifySelect
  rw [applySlice_map]
  simp [List.length_map, List.isEmpty_map]

/-- Theorem 15: Projecting a hidden window column in the inner `"qualify"` subquery, filtering
on it in the outer `WHERE`, and masking it out in the outer `SELECT` produces the exact same
output sequence as mapping a projection function over the surviving inner rows. -/
theorem qualify_projection_masking_invariance {α β : Type}
    (inner : List (WindowAugRow α))
    (maskFn : α → β)
    (qualifyPred : Val → Bool)
    (start : Nat)
    (stop : Option Nat) :
    evalQualifySelect (inner.map (fun wr => ⟨maskFn wr.projected, wr.winVal⟩)) qualifyPred start stop =
      (evalQualifySelect inner qualifyPred start stop).map maskFn := by
  unfold evalQualifySelect applySlice
  have hFilt :
      ((inner.map (fun wr => (⟨maskFn wr.projected, wr.winVal⟩ : WindowAugRow β))).filter
        (fun wr => qualifyPred wr.winVal)).map WindowAugRow.projected =
      ((inner.filter (fun wr => qualifyPred wr.winVal)).map WindowAugRow.projected).map maskFn := by
    induction inner with
    | nil => rfl
    | cons x xs ih =>
      by_cases h : qualifyPred x.winVal = true
      · simp [h, ih]
      · have hf : qualifyPred x.winVal = false := Bool.eq_false_iff.mpr h
        simp [hf, ih]
  rw [hFilt]
  cases stop with
  | none => simp [List.map_drop]
  | some s => simp [List.map_take, List.map_drop]

/-- Theorem 16: Negated `QUALIFY` comparison on a nullable window value (e.g. `Lag`/`Lead` on
a partition boundary) evaluates `NOT (NULL <op> rhs)` to `.u` (`isTrue = false`), matching
Django 6.0.11's annotation 3VL semantics. -/
theorem qualify_negated_nullable_window_3vl (rhs : Val) (op : NegatedAnnotation3VL.CmpOp) :
    evalQualifyNegatedCmp .null rhs op = .u ∧
    (evalQualifyNegatedCmp .null rhs op).isTrue = false := by
  have ⟨h1, h2, _, _⟩ := annotation_null_excluded_vs_column_null_included rhs op false
  exact ⟨h1, h2⟩

end Stochelo.IterInNegSubqHaving
