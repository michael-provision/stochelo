import Stochelo.TemporalKtSliced

namespace Stochelo.TemporalKtSliced

/-!
# Temporal, Duration & Subquery KT Proofs (`TemporalKtSlicedProofs.lean`)

Complete machine-checked proofs covering temporal, duration, subquery `KT`, sliced, and UUID lookup invariants
(fully proved, standard axioms only):
1.  `dt_add_sub_cancel`
2.  `dt_sub_add_cancel`
3.  `dt_add_comm_dur`
4.  `dt_sub_add_inverse`
5.  `dur_mul_one`
6.  `dur_mul_comm`
7.  `dur_div_one`
8.  `dur_div_zero_none`
9.  `addDtDur_none_left`
10. `addDtDur_none_right`
11. `subDtDur_none_left`
12. `subDtDur_none_right`
13. `subDtDt_none_left`
14. `subDtDt_none_right`
15. `mulDurScalar_none_left`
16. `mulDurScalar_none_right`
17. `divDurScalar_none_left`
18. `divDurScalar_none_right`
19. `dur_add_zero`
20. `dur_add_assoc`
21. `preparePgTzDelta_involution`
22. `preparePgTzDelta_preserves_named_zone`
23. `tzinfo_rejected_for_non_datetime`
24. `truncWithTzOffset_zero_matches_utc`
25. `truncWithTzOffset_shifts_boundary`
26. `subquery_kt_empty_returns_none`
27. `subquery_kt_projects_first_match`
28. `subquery_kt_substr_none_propagates`
29. `subquery_kt_substr_matches_take`
30. `deferred_group_by_preserves_pk_and_exprs`
31. `sliced_bounded_equiv_sql_substr`
32. `sliced_unbounded_equiv_sql_substr`
33. `sliced_index_equiv_sql_substr`
34. `sliced_empty_range`
35. `sliced_guard_rejects_negative_start`
36. `sliced_guard_rejects_negative_stop`
37. `sliced_guard_rejects_step`
38. `sliced_guard_rejects_stop_lt_start`
39. `sliced_guard_valid_bounded_equiv`
40. `sliced_guard_valid_unbounded_equiv`
41. `stripHyphens_idempotent`
42. `stripHyphens_append`
43. `stripHyphens_commutes_asciiLower`
44. `uuid_sqlite_lookup_hyphen_invariant`
45. `uuid_sqlite_lookup_insert_hyphen_invariant`
-/

/-! ### Part 1: Temporal and Duration Arithmetic Algebra and NULL Propagation -/

theorem dt_add_sub_cancel (dt d : Int) :
    subDtDur (addDtDur (some dt) (some d)) (some d) = some dt := by
  simp [addDtDur, subDtDur]

theorem dt_sub_add_cancel (dt d : Int) :
    addDtDur (subDtDur (some dt) (some d)) (some d) = some dt := by
  simp [addDtDur, subDtDur]

theorem dt_add_comm_dur (d dt : Option Int) :
    addDurDt d dt = addDtDur dt d := by
  cases d <;> cases dt <;> simp [addDurDt, addDtDur, Int.add_comm]

theorem dt_sub_add_inverse (dt d : Int) :
    subDtDt (addDtDur (some dt) (some d)) (some dt) = some d := by
  simp [addDtDur, subDtDt]
  omega

theorem dur_mul_one (d : Option Int) :
    mulDurScalar d (some 1) = d := by
  cases d <;> simp [mulDurScalar]

theorem dur_mul_comm (k d : Option Int) :
    mulScalarDur k d = mulDurScalar d k := by
  cases k <;> cases d <;> simp [mulScalarDur, mulDurScalar, Int.mul_comm]

theorem dur_div_one (d : Option Int) :
    divDurScalar d (some 1) = d := by
  cases d <;> simp [divDurScalar]

theorem dur_div_zero_none (d : Option Int) :
    divDurScalar d (some 0) = none := by
  cases d <;> simp [divDurScalar]

theorem addDtDur_none_left (d : Option Int) : addDtDur none d = none := rfl

theorem addDtDur_none_right (dt : Option Int) : addDtDur dt none = none := by
  cases dt <;> rfl

theorem subDtDur_none_left (d : Option Int) : subDtDur none d = none := rfl

theorem subDtDur_none_right (dt : Option Int) : subDtDur dt none = none := by
  cases dt <;> rfl

theorem subDtDt_none_left (b : Option Int) : subDtDt none b = none := rfl

theorem subDtDt_none_right (a : Option Int) : subDtDt a none = none := by
  cases a <;> rfl

theorem mulDurScalar_none_left (k : Option Int) : mulDurScalar none k = none := rfl

theorem mulDurScalar_none_right (d : Option Int) : mulDurScalar d none = none := by
  cases d <;> rfl

theorem divDurScalar_none_left (k : Option Int) : divDurScalar none k = none := rfl

theorem divDurScalar_none_right (d : Option Int) : divDurScalar d none = none := by
  cases d <;> rfl

theorem dur_add_zero (d : Option Int) : addDurDur d (some 0) = d := by
  cases d <;> simp [addDurDur]

theorem dur_add_assoc (a b c : Option Int) :
    addDurDur (addDurDur a b) c = addDurDur a (addDurDur b c) := by
  cases a <;> cases b <;> cases c <;> simp [addDurDur, Int.add_assoc]

/-! ### Part 2: Explicit Timezone Truncation and Extraction Soundness -/

theorem preparePgTzDelta_involution (tz : TzDeltaName) :
    preparePgTzDelta (preparePgTzDelta tz) = tz := by
  cases tz with
  | mk base offset =>
    cases offset with
    | none => rfl
    | some pair =>
      cases pair with
      | mk sign off =>
        cases sign <;> rfl

theorem preparePgTzDelta_preserves_named_zone (name : String) :
    preparePgTzDelta { base := name, offset := none } = { base := name, offset := none } :=
  rfl

theorem tzinfo_rejected_for_non_datetime (src : DateSourceKind) (hNotDt : src ≠ .datetime) :
    tzinfoAllowedForSource src true = false := by
  cases src with
  | date => rfl
  | time => rfl
  | datetime => exact absurd rfl hNotDt

theorem truncWithTzOffset_zero_matches_utc (utcMinutes : Int) :
    truncWithTzOffset utcMinutes 0 = truncDayMinutes utcMinutes := by
  simp [truncWithTzOffset]

theorem truncWithTzOffset_shifts_boundary :
    truncWithTzOffset 1410 600 ≠ truncWithTzOffset 1410 0 := by
  decide

/-! ### Part 3: Subquery Inner KT Projection and Substr Composition -/

theorem subquery_kt_empty_returns_none
    (rows : List TargetRow)
    (outerPk : Nat)
    (path : List String)
    (hNone : rows.filter (fun r => r.parentId == outerPk) = []) :
    evalSubqueryKTFirst rows outerPk path = none := by
  simp [evalSubqueryKTFirst, hNone]

theorem subquery_kt_projects_first_match
    (first : TargetRow)
    (rest : List TargetRow)
    (outerPk : Nat)
    (path : List String)
    (hMatch : first.parentId = outerPk) :
    evalSubqueryKTFirst (first :: rest) outerPk path = evalKT first.snapshot path := by
  simp [evalSubqueryKTFirst, hMatch]

theorem subquery_kt_substr_none_propagates (pos1 : Nat) (len : Option Nat) :
    evalSubstrChars none pos1 len = none := rfl

theorem subquery_kt_substr_matches_take (cs : List Char) (n : Nat) :
    evalSubstrChars (some cs) 1 (some n) = some (cs.take n) := by
  simp [evalSubstrChars]

theorem deferred_group_by_preserves_pk_and_exprs
    (selectedBaseCols : List String)
    (priorGroupBy : List GroupByItem)
    (pkCol : String)
    (aliasName : String)
    (hPk : pkCol ∈ selectedBaseCols)
    (hExpr : GroupByItem.expr aliasName ∈ priorGroupBy) :
    GroupByItem.col pkCol ∈ adjustDeferredGroupBy selectedBaseCols priorGroupBy ∧
    GroupByItem.expr aliasName ∈ adjustDeferredGroupBy selectedBaseCols priorGroupBy := by
  constructor
  · simp only [adjustDeferredGroupBy, List.mem_append, List.mem_map]
    exact Or.inl ⟨pkCol, hPk, rfl⟩
  · simp only [adjustDeferredGroupBy, List.mem_append, List.mem_filter]
    exact Or.inr ⟨hExpr, trivial⟩

/-! ### Part 4: Sliced 0-Based Python to 1-Based SQL SUBSTR Equivalence -/

theorem sliced_bounded_equiv_sql_substr (cs : List Char) (a b : Nat) (_h : a ≤ b) :
    pySlice cs a (some b) = sqlSubstr cs (a + 1) (some (b - a)) := by
  simp [pySlice, sqlSubstr]

theorem sliced_unbounded_equiv_sql_substr (cs : List Char) (a : Nat) :
    pySlice cs a none = sqlSubstr cs (a + 1) none := by
  simp [pySlice, sqlSubstr]

theorem sliced_index_equiv_sql_substr (cs : List Char) (a : Nat) :
    pySlice cs a (some (a + 1)) = sqlSubstr cs (a + 1) (some 1) := by
  simp [pySlice, sqlSubstr]

theorem sliced_empty_range (cs : List Char) (a : Nat) :
    pySlice cs a (some a) = [] := by
  simp [pySlice]

theorem sliced_guard_rejects_negative_start
    (start : Int) (stop step : Option Int) (hNeg : start < 0) :
    validateSliceSpec (some start) stop step = none := by
  cases step with
  | some s => simp [validateSliceSpec]
  | none =>
    simp [validateSliceSpec, hNeg]

theorem sliced_guard_rejects_negative_stop
    (start : Option Int) (stop : Int) (step : Option Int) (hNeg : stop < 0) :
    validateSliceSpec start (some stop) step = none := by
  cases step with
  | some s => simp [validateSliceSpec]
  | none =>
    simp only [validateSliceSpec, Option.isSome_none, Bool.false_eq_true, ↓reduceIte]
    split
    · rfl
    · have hCond : (decide (stop < 0) || decide (stop < start.getD 0)) = true := by
        simp [hNeg]
      simp [hCond]

theorem sliced_guard_rejects_step (start stop : Option Int) (st : Int) :
    validateSliceSpec start stop (some st) = none := by
  simp [validateSliceSpec]

theorem sliced_guard_rejects_stop_lt_start (a b : Int) (hLt : b < a) :
    validateSliceSpec (some a) (some b) none = none := by
  simp only [validateSliceSpec, Option.isSome_none, Bool.false_eq_true, ↓reduceIte,
    Option.getD_some]
  split
  · rfl
  · have hCond : (decide (b < 0) || decide (b < a)) = true := by
      simp [hLt]
    simp [hCond]

theorem sliced_guard_valid_bounded_equiv
    (cs : List Char) (a b : Nat) (pos1 len : Nat)
    (hValid : validateSliceSpec (some (a : Int)) (some (b : Int)) none =
      some (pos1, some len)) :
    sqlSubstr cs pos1 (some len) = pySlice cs a (some b) := by
  simp [validateSliceSpec] at hValid
  rcases hValid with ⟨_, rfl, rfl⟩
  simp [sqlSubstr, pySlice]

theorem sliced_guard_valid_unbounded_equiv
    (cs : List Char) (a : Nat) (pos1 : Nat)
    (hValid : validateSliceSpec (some (a : Int)) none none = some (pos1, none)) :
    sqlSubstr cs pos1 none = pySlice cs a none := by
  simp [validateSliceSpec] at hValid
  subst hValid
  simp [sqlSubstr, pySlice]

/-! ### Part 5: UUID Hyphen-Normalization Lookup Invariance -/

theorem stripHyphens_idempotent (cs : List Char) :
    stripHyphens (stripHyphens cs) = stripHyphens cs := by
  simp [stripHyphens]

theorem stripHyphens_append (xs ys : List Char) :
    stripHyphens (xs ++ ys) = stripHyphens xs ++ stripHyphens ys := by
  simp [stripHyphens, List.filter_append]

private theorem char_toLower_eq_hyphen_iff (c : Char) :
    (c.toLower != '-') = (c != '-') := by
  unfold Char.toLower
  split
  · rename_i hUpper
    have hlo : 65 ≤ c.val.toNat := hUpper.1
    have hhi : c.val.toNat ≤ 90 := hUpper.2
    have hDiff : ('a'.val - 'A'.val).toNat = 32 := by decide
    have hAdd : (c.val + ('a'.val - 'A'.val)).toNat = c.val.toNat + 32 := by
      rw [UInt32.toNat_add, hDiff]
      exact Nat.mod_eq_of_lt (by omega)
    have hDash : ('-').val.toNat = 45 := by decide
    have hNe1 : (c == '-') = false := by
      rw [beq_eq_false_iff_ne]
      intro hEq
      have hV := congrArg (fun x : Char => x.val.toNat) hEq
      omega
    have hNe2 : ∀ hVld, (Char.mk (c.val + ('a'.val - 'A'.val)) hVld == '-') = false := by
      intro hVld
      rw [beq_eq_false_iff_ne]
      intro hEq
      have hV := congrArg (fun x : Char => x.val.toNat) hEq
      simp only at hV
      omega
    simp only [bne, hNe1, hNe2]
  · rfl

theorem stripHyphens_commutes_asciiLower (cs : List Char) :
    stripHyphens (asciiLower cs) = asciiLower (stripHyphens cs) := by
  induction cs with
  | nil => rfl
  | cons c rest ih =>
    simp only [stripHyphens, asciiLower, List.map_cons, List.filter_cons]
    rw [char_toLower_eq_hyphen_iff c]
    cases h : (c != '-')
    · simpa [stripHyphens, asciiLower] using ih
    · exact congrArg (c.toLower :: ·) ih

theorem uuid_sqlite_lookup_hyphen_invariant
    (storedHex : List Char) (op : UuidTextOp) (pat : List Char) :
    evalSqliteUuidTextLookup storedHex op pat =
      evalSqliteUuidTextLookup storedHex op (stripHyphens pat) := by
  simp [evalSqliteUuidTextLookup, stripHyphens_idempotent]

theorem uuid_sqlite_lookup_insert_hyphen_invariant
    (storedHex xs ys : List Char) (op : UuidTextOp) :
    evalSqliteUuidTextLookup storedHex op (xs ++ '-' :: ys) =
      evalSqliteUuidTextLookup storedHex op (xs ++ ys) := by
  have hStrip : stripHyphens (xs ++ '-' :: ys) = stripHyphens (xs ++ ys) := by
    simp [stripHyphens, List.filter_append]
  simp [evalSqliteUuidTextLookup, hStrip]

#print axioms dt_add_sub_cancel
#print axioms dt_add_comm_dur
#print axioms dur_mul_one
#print axioms dur_div_zero_none
#print axioms preparePgTzDelta_involution
#print axioms tzinfo_rejected_for_non_datetime
#print axioms subquery_kt_empty_returns_none
#print axioms subquery_kt_projects_first_match
#print axioms deferred_group_by_preserves_pk_and_exprs
#print axioms sliced_bounded_equiv_sql_substr
#print axioms sliced_guard_rejects_negative_start
#print axioms sliced_guard_rejects_step
#print axioms sliced_guard_valid_bounded_equiv
#print axioms stripHyphens_commutes_asciiLower
#print axioms uuid_sqlite_lookup_hyphen_invariant
#print axioms uuid_sqlite_lookup_insert_hyphen_invariant

end Stochelo.TemporalKtSliced
