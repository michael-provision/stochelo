import Stochelo.FastSavePlanCache

namespace Stochelo.FastSavePlanCache

/-!
# Plan Cache, `fast_save` & `fast_update` Proofs (`FastSavePlanCacheProofs.lean`)

Complete machine-checked theorems covering compiled SQL plan cache, `fast_save`, and `fast_update` invariants
(standard Lean axioms only):

1.  `lookupCanReturnUnknown_determined_by_shape`
2.  `compileLookupSql_determined_by_shape`
3.  `compileFilterSql_determined_by_shape`
4.  `planCache_sound_sql`
5.  `planCache_extractParams_equiv_compileParams`
6.  `planCache_sound_param_arity`
7.  `planCache_distinct_exactNull_vs_val`
8.  `planCache_distinct_inList_arity`
9.  `planCache_distinct_dialect`
10. `planCache_distinct_distinct_flag`
11. `planCache_distinct_reversed_flag`
12. `planCache_distinct_slice`
13. `planCache_distinct_forUpdate`
14. `planCache_distinct_nullable_flag`
15. `planCache_distinct_mode`
16. `fastSave_rejects_mti`
17. `fastSave_rejects_raw`
18. `fastSave_rejects_missing_pk`
19. `fastSave_rejects_deferred_col`
20. `fastSave_rejects_expr_val`
21. `fastSave_equiv_django_update`
22. `fastSave_updateFields_autoNow_only_when_requested`
23. `fastSave_full_update_stamps_all_autoNow`
24. `fastSave_insert_stamps_autoNow_and_autoNowAdd`
25. `fastUpdate_rejects_mti_or_joins`
26. `fastUpdate_rejects_expr_kwarg`
27. `fastUpdate_equiv_django_assignments_and_where`
28. `fastUpdate_preserves_omitted_autoNow`
29. `fastUpdate_allows_explicit_autoNow`
30. `fastUpdate_validates_kwargs_before_empty_short_circuit`
-/

/-! ### Part 1: Compiled SQL Plan Cache Soundness and Collision-Freedom -/

theorem lookupCanReturnUnknown_determined_by_shape (lk : W15Lookup) :
    lookupCanReturnUnknown lk = lookupShapeCanReturnUnknown (lookupShape lk) := by
  cases lk with
  | exact p => cases p <;> rfl
  | isNull b => rfl
  | gt p => rfl
  | inList vals => rfl

private def renderLookupShapeSql (col : String) : W15LookupShape → String
  | .exactNull => col ++ " IS NULL"
  | .exactVal => col ++ " = %s"
  | .isNull true => col ++ " IS NULL"
  | .isNull false => col ++ " IS NOT NULL"
  | .gt => col ++ " > %s"
  | .inList n => if n == 0 then "1 = 0" else col ++ " IN (" ++ repeatPlaceholders n ++ ")"

private theorem compileLookupSql_eq_shape (col : String) (lk : W15Lookup) :
    compileLookupSql col lk = renderLookupShapeSql col (lookupShape lk) := by
  cases lk with
  | exact p => cases p <;> rfl
  | isNull b => cases b <;> rfl
  | gt p => rfl
  | inList vals => rfl

theorem compileLookupSql_determined_by_shape
    (col : String) (lk1 lk2 : W15Lookup)
    (hShape : lookupShape lk1 = lookupShape lk2) :
    compileLookupSql col lk1 = compileLookupSql col lk2 := by
  rw [compileLookupSql_eq_shape, compileLookupSql_eq_shape, hShape]

theorem compileFilterSql_determined_by_shape
    (f1 f2 : W15Filter)
    (hShape : filterShape f1 = filterShape f2) :
    ∀ underNeg : Bool, compileFilterSql underNeg f1 = compileFilterSql underNeg f2 := by
  induction f1 generalizing f2 with
  | alwaysTrue =>
    cases f2 <;> simp [filterShape, compileFilterSql] at hShape ⊢
  | alwaysFalse =>
    cases f2 <;> simp [filterShape, compileFilterSql] at hShape ⊢
  | atom c1 n1 lk1 =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨rfl, rfl, hLk⟩
    intro underNeg
    simp only [compileFilterSql]
    rw [compileLookupSql_determined_by_shape c1 lk1 _ hLk]
    rw [lookupCanReturnUnknown_determined_by_shape lk1,
        lookupCanReturnUnknown_determined_by_shape _, hLk]
  | and_ l1 r1 ihl ihr =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨hL, hR⟩
    intro underNeg
    simp only [compileFilterSql, ihl _ hL underNeg, ihr _ hR underNeg]
  | or_ l1 r1 ihl ihr =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨hL, hR⟩
    intro underNeg
    simp only [compileFilterSql, ihl _ hL underNeg, ihr _ hR underNeg]
  | not_ inner1 ih =>
    cases f2 <;> simp [filterShape] at hShape
    intro underNeg
    simp only [compileFilterSql, ih _ hShape true]

-- Theorem 4: Equal structural shape keys imply identical rendered SQL strings.
theorem planCache_sound_sql
    (p1 p2 : W15Plan)
    (hKey : shapeKey p1 = shapeKey p2) :
    compileSql p1 = compileSql p2 := by
  cases p1; cases p2
  simp only [shapeKey, W15PlanShape.mk.injEq] at hKey
  rcases hKey with ⟨rfl, rfl, rfl, rfl, hFlt, rfl, rfl, rfl, rfl, rfl⟩
  simp only [compileSql]
  rw [compileFilterSql_determined_by_shape _ _ hFlt false]

private theorem extractLookupParams_eq_compile (lk : W15Lookup) :
    extractLookupParams lk = compileLookupParams lk := by
  cases lk <;> rfl

private theorem extractFilterParams_eq_compile (f : W15Filter) :
    extractFilterParams f = compileFilterParams f := by
  induction f with
  | alwaysTrue => rfl
  | alwaysFalse => rfl
  | atom _ _ lk => exact extractLookupParams_eq_compile lk
  | and_ l r ihl ihr => simp [extractFilterParams, compileFilterParams, ihl, ihr]
  | or_ l r ihl ihr => simp [extractFilterParams, compileFilterParams, ihl, ihr]
  | not_ inner ih => simp [extractFilterParams, compileFilterParams, ih]

-- Theorem 5: Parameter extraction order and values match full compilation identically.
theorem planCache_extractParams_equiv_compileParams (p : W15Plan) :
    extractParams p = compileParams p :=
  extractFilterParams_eq_compile p.filter

private def lookupShapeArity : W15LookupShape → Nat
  | .exactNull => 0
  | .exactVal => 1
  | .isNull _ => 0
  | .gt => 1
  | .inList n => n

private theorem extractLookupParams_len_eq_shape (lk : W15Lookup) :
    (extractLookupParams lk).length = lookupShapeArity (lookupShape lk) := by
  cases lk with
  | exact p => cases p <;> rfl
  | isNull b => rfl
  | gt p => rfl
  | inList vals => rfl

private theorem extractLookupParams_len_eq_of_shape
    (lk1 lk2 : W15Lookup)
    (hShape : lookupShape lk1 = lookupShape lk2) :
    (extractLookupParams lk1).length = (extractLookupParams lk2).length := by
  rw [extractLookupParams_len_eq_shape, extractLookupParams_len_eq_shape, hShape]

private theorem extractFilterParams_len_eq_of_shape
    (f1 f2 : W15Filter)
    (hShape : filterShape f1 = filterShape f2) :
    (extractFilterParams f1).length = (extractFilterParams f2).length := by
  induction f1 generalizing f2 with
  | alwaysTrue =>
    cases f2 <;> simp [filterShape, extractFilterParams] at hShape ⊢
  | alwaysFalse =>
    cases f2 <;> simp [filterShape, extractFilterParams] at hShape ⊢
  | atom c1 n1 lk1 =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨_, _, hLk⟩
    exact extractLookupParams_len_eq_of_shape lk1 _ hLk
  | and_ l1 r1 ihl ihr =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨hL, hR⟩
    simp [extractFilterParams, ihl _ hL, ihr _ hR]
  | or_ l1 r1 ihl ihr =>
    cases f2 <;> simp [filterShape] at hShape
    rcases hShape with ⟨hL, hR⟩
    simp [extractFilterParams, ihl _ hL, ihr _ hR]
  | not_ inner1 ih =>
    cases f2 with
    | not_ inner2 =>
      simp [filterShape] at hShape
      exact ih inner2 hShape
    | _ => simp [filterShape] at hShape

-- Theorem 6: Equal structural shape keys imply identical parameter arity.
theorem planCache_sound_param_arity
    (p1 p2 : W15Plan)
    (hKey : shapeKey p1 = shapeKey p2) :
    (extractParams p1).length = (extractParams p2).length := by
  cases p1; cases p2
  simp only [shapeKey, W15PlanShape.mk.injEq] at hKey
  exact extractFilterParams_len_eq_of_shape _ _ hKey.2.2.2.2.1

-- Theorem 7: `col = NULL` (`IS NULL`) vs `col = val` (`= %s`) produce distinct shape keys.
theorem planCache_distinct_exactNull_vs_val
    (p : W15Plan) (col : String) (nullable : Bool) (n : Int) :
    shapeKey { p with filter := .atom col nullable (.exact .nullVal) } ≠
      shapeKey { p with filter := .atom col nullable (.exact (.intVal n)) } := by
  intro h
  have hF := congrArg W15PlanShape.filter h
  simp [shapeKey, filterShape, lookupShape, W15Param.isNull] at hF

-- Theorem 8: Distinct non-null `IN` list lengths produce distinct shape keys.
theorem planCache_distinct_inList_arity
    (p : W15Plan) (col : String) (nullable : Bool)
    (vs1 vs2 : List W15Param)
    (hNe : nonNullCount vs1 ≠ nonNullCount vs2) :
    shapeKey { p with filter := .atom col nullable (.inList vs1) } ≠
      shapeKey { p with filter := .atom col nullable (.inList vs2) } := by
  intro h
  have hF := congrArg W15PlanShape.filter h
  simp [shapeKey, filterShape, lookupShape] at hF
  exact hNe hF

-- Theorem 9: Distinct SQL dialects strictly yield distinct shape keys.
theorem planCache_distinct_dialect (p1 p2 : W15Plan) (hNe : p1.dialect ≠ p2.dialect) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.dialect h)

-- Theorem 10: Distinct `distinct` flags strictly yield distinct shape keys.
theorem planCache_distinct_distinct_flag (p1 p2 : W15Plan) (hNe : p1.distinct ≠ p2.distinct) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.distinct h)

-- Theorem 11: Distinct `reversed` flags strictly yield distinct shape keys.
theorem planCache_distinct_reversed_flag (p1 p2 : W15Plan) (hNe : p1.reversed ≠ p2.reversed) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.reversed h)

-- Theorem 12: Distinct `slice` specifications strictly yield distinct shape keys.
theorem planCache_distinct_slice (p1 p2 : W15Plan) (hNe : p1.slice ≠ p2.slice) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.slice h)

-- Theorem 13: Distinct `for_update` lock options strictly yield distinct shape keys.
theorem planCache_distinct_forUpdate (p1 p2 : W15Plan) (hNe : p1.forUpdate ≠ p2.forUpdate) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.forUpdate h)

-- Theorem 14: Distinct column nullability flags produce distinct shape keys.
theorem planCache_distinct_nullable_flag
    (p : W15Plan) (col : String) (lk : W15Lookup) :
    shapeKey { p with filter := .atom col true lk } ≠
      shapeKey { p with filter := .atom col false lk } := by
  intro h
  have hF := congrArg W15PlanShape.filter h
  simp [shapeKey, filterShape] at hF

-- Theorem 15: Distinct query modes (`Select` vs `Count` vs `Exists` vs `First` vs `Aggregate`)
-- strictly yield distinct shape keys.
theorem planCache_distinct_mode (p1 p2 : W15Plan) (hNe : p1.mode ≠ p2.mode) :
    shapeKey p1 ≠ shapeKey p2 := by
  intro h
  exact hNe (congrArg W15PlanShape.mode h)

/-! ### Part 2: Rust `fast_save` Equivalence and Safety Theorems -/

-- Theorem 16: Multi-table inheritance models are rejected cleanly by `fast_save`.
theorem fastSave_rejects_mti
    (flags : SaveFlags) (hMti : flags.isMti = true)
    (pkCol : String) (fields : List SaveFieldSpec) (pkVal : InstanceVal)
    (instVals : String → InstanceVal) (uf : Option (List String)) (nowTs : Int) :
    fastSaveUpdate flags pkCol fields pkVal instVals uf nowTs = none := by
  simp [fastSaveUpdate, isSaveEligible, hMti]

-- Theorem 17: `raw=True` saves are rejected cleanly by `fast_save`.
theorem fastSave_rejects_raw
    (flags : SaveFlags) (hRaw : flags.raw = true)
    (pkCol : String) (fields : List SaveFieldSpec) (pkVal : InstanceVal)
    (instVals : String → InstanceVal) (uf : Option (List String)) (nowTs : Int) :
    fastSaveUpdate flags pkCol fields pkVal instVals uf nowTs = none := by
  simp [fastSaveUpdate, isSaveEligible, hRaw]

-- Theorem 18: UPDATE with missing (`noneVal`) PK is rejected cleanly.
theorem fastSave_rejects_missing_pk
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (instVals : String → InstanceVal) (uf : Option (List String)) (nowTs : Int) :
    fastSaveUpdate flags pkCol fields .noneVal instVals uf nowTs = none := by
  unfold fastSaveUpdate
  split <;> rfl

private theorem extractUpdateCols_none_if_mem_none
    (isFull : Bool) (instVals : String → InstanceVal) (nowTs : Int)
    (fs : List SaveFieldSpec) (f : SaveFieldSpec)
    (hMem : f ∈ fs) (hNone : extractOneUpdateCol isFull instVals nowTs f = none) :
    extractUpdateCols isFull instVals nowTs fs = none := by
  induction fs with
  | nil => cases hMem
  | cons hd tl ih =>
    simp only [extractUpdateCols]
    rcases List.mem_cons.mp hMem with rfl | hTl
    · rw [hNone]
    · rw [ih hTl]
      cases extractOneUpdateCol isFull instVals nowTs hd <;> rfl

-- Theorem 19: Any deferred target column causes `fast_save` UPDATE to reject cleanly.
theorem fastSave_rejects_deferred_col
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (pkVal : InstanceVal) (instVals : String → InstanceVal)
    (uf : Option (List String)) (nowTs : Int)
    (targetFields : List SaveFieldSpec) (f : SaveFieldSpec)
    (hTarget : canonicalUpdateFields fields uf = some targetFields)
    (hMem : f ∈ targetFields)
    (hDef : instVals f.name = .deferred)
    (hFullOrNonAuto : uf.isNone = true ∨ f.isAutoNow = false) :
    fastSaveUpdate flags pkCol fields pkVal instVals uf nowTs = none := by
  unfold fastSaveUpdate
  cases hElig : isSaveEligible flags with
  | false => simp
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
    cases pkVal with
    | scalar pk =>
      have hOne : extractOneUpdateCol uf.isNone instVals nowTs f = none := by
        unfold extractOneUpdateCol
        rcases hFullOrNonAuto with hFull | hNonAuto
        · cases f.isAutoNow <;> simp [hFull, hDef]
        · simp [hNonAuto, hDef]
      have hExt := extractUpdateCols_none_if_mem_none uf.isNone instVals nowTs targetFields f hMem hOne
      simp [hTarget, hExt]
    | noneVal => rfl
    | deferred => rfl
    | exprVal => rfl
    | dbDefault => rfl

-- Theorem 20: Any expression value (`F(...)`) on a non-auto_now target column causes
-- `fast_save` UPDATE to reject cleanly.
theorem fastSave_rejects_expr_val
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (pkVal : InstanceVal) (instVals : String → InstanceVal)
    (uf : Option (List String)) (nowTs : Int)
    (targetFields : List SaveFieldSpec) (f : SaveFieldSpec)
    (hTarget : canonicalUpdateFields fields uf = some targetFields)
    (hMem : f ∈ targetFields)
    (hNonAuto : f.isAutoNow = false)
    (hExpr : instVals f.name = .exprVal) :
    fastSaveUpdate flags pkCol fields pkVal instVals uf nowTs = none := by
  unfold fastSaveUpdate
  cases hElig : isSaveEligible flags with
  | false => simp
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
    cases pkVal with
    | scalar pk =>
      have hOne : extractOneUpdateCol uf.isNone instVals nowTs f = none := by
        simp [extractOneUpdateCol, hNonAuto, hExpr]
      have hExt := extractUpdateCols_none_if_mem_none uf.isNone instVals nowTs targetFields f hMem hOne
      simp [hTarget, hExt]
    | noneVal => rfl
    | deferred => rfl
    | exprVal => rfl
    | dbDefault => rfl

-- Theorem 21: Whenever `fast_save` UPDATE succeeds on an eligible model, it produces the
-- exact same column assignments, stamped `auto_now` columns, and `WHERE pk = ?` predicate
-- as Django `Model.save()`.
theorem fastSave_equiv_django_update
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (pkVal : InstanceVal) (instVals : String → InstanceVal)
    (uf : Option (List String)) (nowTs : Int)
    (plan : SaveUpdatePlan)
    (hFast : fastSaveUpdate flags pkCol fields pkVal instVals uf nowTs = some plan) :
    djangoSaveUpdate pkCol fields pkVal instVals uf nowTs = some plan := by
  unfold fastSaveUpdate at hFast
  cases hElig : isSaveEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    simpa [djangoSaveUpdate] using hFast

private theorem extractUpdateCols_stamped_mem_iff
    (isFull : Bool) (instVals : String → InstanceVal) (nowTs : Int)
    (fs : List SaveFieldSpec) (assigns : List (String × Option Int)) (stamped : List String)
    (hRes : extractUpdateCols isFull instVals nowTs fs = some (assigns, stamped))
    (c : String) :
    c ∈ stamped ↔ ∃ f ∈ fs, f.column = c ∧ f.isAutoNow = true := by
  induction fs generalizing assigns stamped with
  | nil =>
    simp [extractUpdateCols] at hRes
    rcases hRes with ⟨_, rfl⟩
    simp
  | cons hd tl ih =>
    simp only [extractUpdateCols] at hRes
    cases hOne : extractOneUpdateCol isFull instVals nowTs hd with
    | none => simp [hOne] at hRes
    | some one =>
      cases hTail : extractUpdateCols isFull instVals nowTs tl with
      | none => simp [hOne, hTail] at hRes
      | some rest =>
        simp only [hOne, hTail, Option.some.injEq, Prod.mk.injEq] at hRes
        rcases one with ⟨pair, isStamped⟩
        rcases rest with ⟨rAssigns, rStamped⟩
        rcases hRes with ⟨_, rfl⟩
        have hStEq : isStamped = hd.isAutoNow := by
          unfold extractOneUpdateCol at hOne
          cases hAuto : hd.isAutoNow with
          | true =>
            simp only [hAuto, ↓reduceIte] at hOne
            split at hOne
            · contradiction
            · simp only [Option.some.injEq, Prod.mk.injEq] at hOne
              exact hOne.2.symm
          | false =>
            simp only [hAuto, Bool.false_eq_true, ↓reduceIte] at hOne
            cases hV : instVals hd.name <;> simp [hV] at hOne
            · exact hOne.2
            · exact hOne.2
        subst hStEq
        have hIh := ih rAssigns rStamped hTail
        cases hAuto : hd.isAutoNow with
        | true =>
          simp only [↓reduceIte, List.mem_cons, hIh]
          constructor
          · intro h
            rcases h with rfl | ⟨f, hf, hCol, hFa⟩
            · exact ⟨hd, Or.inl rfl, rfl, hAuto⟩
            · exact ⟨f, Or.inr hf, hCol, hFa⟩
          · rintro ⟨f, hf, hCol, hFa⟩
            rcases hf with rfl | hTl
            · exact Or.inl hCol.symm
            · exact Or.inr ⟨f, hTl, hCol, hFa⟩
        | false =>
          simp only [Bool.false_eq_true, ↓reduceIte, hIh]
          constructor
          · rintro ⟨f, hf, hCol, hFa⟩
            exact ⟨f, List.mem_cons_of_mem hd hf, hCol, hFa⟩
          · rintro ⟨f, hf, hCol, hFa⟩
            rcases List.mem_cons.mp hf with rfl | hTl
            · simp [hAuto] at hFa
            · exact ⟨f, hTl, hCol, hFa⟩

-- Theorem 22: With `update_fields = some req`, an `auto_now` column is stamped iff
-- a non-PK `auto_now` field matching that column was requested in `req`.
theorem fastSave_updateFields_autoNow_only_when_requested
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (pkVal : InstanceVal) (instVals : String → InstanceVal)
    (req : List String) (nowTs : Int) (plan : SaveUpdatePlan)
    (hFast : fastSaveUpdate flags pkCol fields pkVal instVals (some req) nowTs = some plan)
    (c : String) :
    c ∈ plan.stampedCols ↔
      ∃ f ∈ fields, f.isPk = false ∧ f.name ∈ req ∧ f.column = c ∧ f.isAutoNow = true := by
  unfold fastSaveUpdate at hFast
  cases hElig : isSaveEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    cases pkVal with
    | scalar pk =>
      dsimp only at hFast
      cases hCan : canonicalUpdateFields fields (some req) with
      | none => simp [hCan] at hFast
      | some targetFields =>
        rw [hCan] at hFast
        simp only [Option.isNone_some] at hFast
        cases hExt : extractUpdateCols false instVals nowTs targetFields with
        | none => simp [hExt] at hFast
        | some res =>
          rcases res with ⟨assigns, stamped⟩
          rw [hExt] at hFast
          simp only [Option.some.injEq] at hFast
          subst hFast
          have hSt := extractUpdateCols_stamped_mem_iff false instVals nowTs
            targetFields assigns stamped hExt c
          unfold canonicalUpdateFields at hCan
          dsimp only at hCan
          split at hCan
          · contradiction
          · split at hCan
            · split at hCan
              · contradiction
              · simp only [Option.some.injEq] at hCan
                subst hCan
                rw [hSt]
                constructor
                · rintro ⟨f, hf, hCol, hAuto⟩
                  simp only [List.mem_filter, Bool.not_eq_true', List.contains_eq_mem,
                    decide_eq_true_eq] at hf
                  exact ⟨f, hf.1.1, hf.1.2, hf.2, hCol, hAuto⟩
                · rintro ⟨f, hf, hNotPk, hInReq, hCol, hAuto⟩
                  refine ⟨f, ?_, hCol, hAuto⟩
                  simp [List.mem_filter, hf, hNotPk, hInReq]
            · contradiction
    | noneVal => simp at hFast
    | deferred => simp at hFast
    | exprVal => simp at hFast
    | dbDefault => simp at hFast

-- Theorem 23: Full `fast_save` UPDATE (`update_fields = none`) stamps every non-PK `auto_now` field.
theorem fastSave_full_update_stamps_all_autoNow
    (flags : SaveFlags) (pkCol : String) (fields : List SaveFieldSpec)
    (pkVal : InstanceVal) (instVals : String → InstanceVal)
    (nowTs : Int) (plan : SaveUpdatePlan)
    (hFast : fastSaveUpdate flags pkCol fields pkVal instVals none nowTs = some plan)
    (f : SaveFieldSpec)
    (hMem : f ∈ fields) (hNotPk : f.isPk = false) (hAuto : f.isAutoNow = true) :
    f.column ∈ plan.stampedCols := by
  unfold fastSaveUpdate at hFast
  cases hElig : isSaveEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    cases pkVal with
    | scalar pk =>
      dsimp only at hFast
      cases hCan : canonicalUpdateFields fields none with
      | none => simp [hCan] at hFast
      | some targetFields =>
        rw [hCan] at hFast
        simp only [Option.isNone_none] at hFast
        cases hExt : extractUpdateCols true instVals nowTs targetFields with
        | none => simp [hExt] at hFast
        | some res =>
          rcases res with ⟨assigns, stamped⟩
          rw [hExt] at hFast
          simp only [Option.some.injEq] at hFast
          subst hFast
          have hSt := extractUpdateCols_stamped_mem_iff true instVals nowTs
            targetFields assigns stamped hExt f.column
          unfold canonicalUpdateFields at hCan
          dsimp only at hCan
          split at hCan
          · contradiction
          · simp only [Option.some.injEq] at hCan
            subst hCan
            rw [hSt]
            exact ⟨f, by simp [List.mem_filter, hMem, hNotPk], rfl, hAuto⟩
    | noneVal => simp at hFast
    | deferred => simp at hFast
    | exprVal => simp at hFast
    | dbDefault => simp at hFast

private theorem extractInsertCols_stamped_mem_iff
    (instVals : String → InstanceVal) (nowTs : Int)
    (fs : List SaveFieldSpec) (assigns : List (String × Option Int)) (stamped : List String)
    (hRes : extractInsertCols instVals nowTs fs = some (assigns, stamped))
    (c : String) :
    c ∈ stamped ↔ ∃ f ∈ fs, f.column = c ∧ (f.isAutoNow = true ∨ f.isAutoNowAdd = true) := by
  induction fs generalizing assigns stamped with
  | nil =>
    simp [extractInsertCols] at hRes
    rcases hRes with ⟨_, rfl⟩
    simp
  | cons hd tl ih =>
    simp only [extractInsertCols] at hRes
    cases hOne : extractOneInsertCol instVals nowTs hd with
    | none => simp [hOne] at hRes
    | some one =>
      cases hTail : extractInsertCols instVals nowTs tl with
      | none => simp [hOne, hTail] at hRes
      | some rest =>
        simp only [hOne, hTail, Option.some.injEq, Prod.mk.injEq] at hRes
        rcases one with ⟨pair, isStamped⟩
        rcases rest with ⟨rAssigns, rStamped⟩
        rcases hRes with ⟨_, rfl⟩
        have hStEq : isStamped = (hd.isAutoNow || hd.isAutoNowAdd) := by
          unfold extractOneInsertCol at hOne
          cases hOr : (hd.isAutoNow || hd.isAutoNowAdd) with
          | true =>
            simp only [hOr, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hOne
            exact hOne.2.symm
          | false =>
            simp only [hOr, Bool.false_eq_true, ↓reduceIte] at hOne
            cases hV : instVals hd.name <;> simp [hV] at hOne
            · exact hOne.2
            · exact hOne.2
        subst hStEq
        have hIh := ih rAssigns rStamped hTail
        cases hOr : (hd.isAutoNow || hd.isAutoNowAdd) with
        | true =>
          simp only [↓reduceIte, List.mem_cons, hIh]
          have hDisj : hd.isAutoNow = true ∨ hd.isAutoNowAdd = true := Bool.or_eq_true _ _ |>.mp hOr
          constructor
          · intro h
            rcases h with rfl | ⟨f, hf, hCol, hFa⟩
            · exact ⟨hd, Or.inl rfl, rfl, hDisj⟩
            · exact ⟨f, Or.inr hf, hCol, hFa⟩
          · rintro ⟨f, hf, hCol, hFa⟩
            rcases hf with rfl | hTl
            · exact Or.inl hCol.symm
            · exact Or.inr ⟨f, hTl, hCol, hFa⟩
        | false =>
          simp only [Bool.false_eq_true, ↓reduceIte, hIh]
          have hBoth := Bool.or_eq_false_iff.mp hOr
          constructor
          · rintro ⟨f, hf, hCol, hFa⟩
            exact ⟨f, List.mem_cons_of_mem hd hf, hCol, hFa⟩
          · rintro ⟨f, hf, hCol, hFa⟩
            rcases List.mem_cons.mp hf with rfl | hTl
            · rcases hFa with hA | hB
              · rw [hBoth.1] at hA; contradiction
              · rw [hBoth.2] at hB; contradiction
            · exact ⟨f, hTl, hCol, hFa⟩

-- Theorem 24: `fast_save` INSERT stamps every included `auto_now` and `auto_now_add` field.
theorem fastSave_insert_stamps_autoNow_and_autoNowAdd
    (flags : SaveFlags) (fields : List SaveFieldSpec) (includePk : Bool)
    (instVals : String → InstanceVal) (nowTs : Int) (plan : SaveInsertPlan)
    (hFast : fastSaveInsert flags fields includePk instVals nowTs = some plan)
    (f : SaveFieldSpec) (hMem : f ∈ fields)
    (hIncl : includePk = true ∨ f.isPk = false)
    (hAuto : f.isAutoNow = true ∨ f.isAutoNowAdd = true) :
    f.column ∈ plan.stampedCols := by
  unfold fastSaveInsert at hFast
  cases hElig : isSaveEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    cases hExt : extractInsertCols instVals nowTs
        (if includePk then fields else fields.filter (fun x => !x.isPk)) with
    | none => simp [hExt] at hFast
    | some res =>
      rcases res with ⟨assigns, stamped⟩
      simp only [hExt, Option.some.injEq] at hFast
      subst hFast
      have hSt := extractInsertCols_stamped_mem_iff instVals nowTs _ assigns stamped hExt f.column
      rw [hSt]
      refine ⟨f, ?_, rfl, hAuto⟩
      rcases hIncl with rfl | hNotPk
      · simp [hMem]
      · cases includePk <;> simp [List.mem_filter, hMem, hNotPk]

/-! ### Part 3: Rust `fast_update` (`QuerySet.update(**kwargs)`) Equivalence Theorems -/

-- Theorem 25: Joined updates and MTI models are rejected cleanly by `fast_update`.
theorem fastUpdate_rejects_mti_or_joins
    (flags : UpdateFlags)
    (hDisq : flags.isMti = true ∨ flags.hasJoins = true)
    (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (flt : W15Filter) (forceEmpty : Bool) :
    fastUpdatePrepare flags fields kwargs flt forceEmpty = none := by
  rcases hDisq with hMti | hJoins
  · simp [fastUpdatePrepare, isFastUpdateEligible, hMti]
  · simp [fastUpdatePrepare, isFastUpdateEligible, hJoins]

private theorem resolveUpdateKwargs_none_if_expr
    (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (nm : String)
    (hMem : (nm, .exprVal) ∈ kwargs) :
    resolveUpdateKwargs fields kwargs = none := by
  induction kwargs with
  | nil => cases hMem
  | cons hd tl ih =>
    rcases hd with ⟨k, v⟩
    simp only [resolveUpdateKwargs]
    rcases List.mem_cons.mp hMem with hEq | hTl
    · rcases Prod.mk.inj hEq with ⟨rfl, rfl⟩
      cases findFieldByName fields nm <;>
        cases resolveUpdateKwargs fields tl <;>
        simp
    · rw [ih hTl]
      cases findFieldByName fields k <;> rfl

-- Theorem 26: Any expression kwarg (`F(...)`) causes `fast_update` to fall back cleanly.
theorem fastUpdate_rejects_expr_kwarg
    (flags : UpdateFlags) (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (flt : W15Filter) (forceEmpty : Bool)
    (nm : String) (hMem : (nm, .exprVal) ∈ kwargs) :
    fastUpdatePrepare flags fields kwargs flt forceEmpty = none := by
  unfold fastUpdatePrepare
  cases hElig : isFastUpdateEligible flags with
  | false => simp
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
    have hNonEmpty : kwargs.isEmpty = false := by
      cases kwargs with
      | nil => cases hMem
      | cons _ _ => rfl
    simp only [hNonEmpty, Bool.false_eq_true, ↓reduceIte]
    rw [resolveUpdateKwargs_none_if_expr fields kwargs nm hMem]

-- Theorem 27: Whenever `fast_update` succeeds, its `SET` assignments, `WHERE` SQL,
-- and `WHERE` parameter sequence are identical to Django `QuerySet.update()`.
theorem fastUpdate_equiv_django_assignments_and_where
    (flags : UpdateFlags) (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (flt : W15Filter) (forceEmpty : Bool)
    (plan : FastUpdatePlan)
    (hFast : fastUpdatePrepare flags fields kwargs flt forceEmpty = some plan) :
    djangoQuerySetUpdate fields kwargs flt forceEmpty = some plan := by
  unfold fastUpdatePrepare at hFast
  cases hElig : isFastUpdateEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    unfold djangoQuerySetUpdate
    cases hEmpty : kwargs.isEmpty with
    | true =>
      simpa [hEmpty] using hFast
    | false =>
      simp only [hEmpty, Bool.false_eq_true, ↓reduceIte] at hFast ⊢
      cases hRes : resolveUpdateKwargs fields kwargs with
      | none => simp [hRes] at hFast
      | some assigns =>
        simp only [hRes] at hFast ⊢
        cases hStop : (forceEmpty || flt == .alwaysFalse) with
        | true => simpa [hStop] using hFast
        | false =>
          simp only [hStop, Bool.false_eq_true, ↓reduceIte, Option.some.injEq] at hFast ⊢
          rw [← hFast, extractFilterParams_eq_compile flt]

private theorem resolveUpdateKwargs_cols_from_kwargs
    (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (assigns : List (String × Option Int))
    (hRes : resolveUpdateKwargs fields kwargs = some assigns)
    (col : String) (v : Option Int)
    (hMem : (col, v) ∈ assigns) :
    ∃ nm val spec, (nm, val) ∈ kwargs ∧ findFieldByName fields nm = some spec ∧ spec.column = col := by
  induction kwargs generalizing assigns with
  | nil =>
    simp [resolveUpdateKwargs] at hRes
    subst hRes
    cases hMem
  | cons hd tl ih =>
    rcases hd with ⟨nm, val⟩
    simp only [resolveUpdateKwargs] at hRes
    cases hFind : findFieldByName fields nm with
    | none => simp [hFind] at hRes
    | some spec =>
      cases hTail : resolveUpdateKwargs fields tl with
      | none => simp [hFind, hTail] at hRes
      | some restAssigns =>
        simp only [hFind, hTail] at hRes
        split at hRes
        · contradiction
        · cases val with
          | scalar n =>
            simp only [Option.some.injEq] at hRes
            subst hRes
            rcases List.mem_cons.mp hMem with hEq | hInTail
            · rcases Prod.mk.inj hEq with ⟨hCol, _⟩
              exact ⟨nm, .scalar n, spec, List.mem_cons_self, hFind, hCol.symm⟩
            · rcases ih restAssigns hTail hInTail with ⟨nm', val', spec', hIn, hF', hC'⟩
              exact ⟨nm', val', spec', List.mem_cons_of_mem _ hIn, hF', hC'⟩
          | noneVal =>
            simp only [Option.some.injEq] at hRes
            subst hRes
            rcases List.mem_cons.mp hMem with hEq | hInTail
            · rcases Prod.mk.inj hEq with ⟨hCol, _⟩
              exact ⟨nm, .noneVal, spec, List.mem_cons_self, hFind, hCol.symm⟩
            · rcases ih restAssigns hTail hInTail with ⟨nm', val', spec', hIn, hF', hC'⟩
              exact ⟨nm', val', spec', List.mem_cons_of_mem _ hIn, hF', hC'⟩
          | fkInstance pk =>
            simp only [Option.some.injEq] at hRes
            subst hRes
            rcases List.mem_cons.mp hMem with hEq | hInTail
            · rcases Prod.mk.inj hEq with ⟨hCol, _⟩
              exact ⟨nm, .fkInstance pk, spec, List.mem_cons_self, hFind, hCol.symm⟩
            · rcases ih restAssigns hTail hInTail with ⟨nm', val', spec', hIn, hF', hC'⟩
              exact ⟨nm', val', spec', List.mem_cons_of_mem _ hIn, hF', hC'⟩
          | exprVal => contradiction
          | invalidVal => contradiction

-- Theorem 28: Omitted `auto_now` columns are never silently mutated by `QuerySet.update()`,
-- matching stock Django semantics.
theorem fastUpdate_preserves_omitted_autoNow
    (flags : UpdateFlags) (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (flt : W15Filter) (forceEmpty : Bool)
    (plan : FastUpdatePlan)
    (hFast : fastUpdatePrepare flags fields kwargs flt forceEmpty = some plan)
    (col : String) (v : Option Int)
    (hAssign : (col, v) ∈ plan.assignments) :
    ∃ nm val spec, (nm, val) ∈ kwargs ∧ findFieldByName fields nm = some spec ∧ spec.column = col := by
  unfold fastUpdatePrepare at hFast
  cases hElig : isFastUpdateEligible flags with
  | false => simp [hElig] at hFast
  | true =>
    simp only [hElig, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hFast
    cases hEmpty : kwargs.isEmpty with
    | true =>
      simp only [hEmpty, ↓reduceIte, Option.some.injEq] at hFast
      subst hFast
      cases hAssign
    | false =>
      simp only [hEmpty, Bool.false_eq_true, ↓reduceIte] at hFast
      cases hRes : resolveUpdateKwargs fields kwargs with
      | none => simp [hRes] at hFast
      | some assigns =>
        simp only [hRes] at hFast
        cases hStop : (forceEmpty || flt == .alwaysFalse) with
        | true =>
          simp only [hStop, ↓reduceIte, Option.some.injEq] at hFast
          subst hFast
          cases hAssign
        | false =>
          simp only [hStop, Bool.false_eq_true, ↓reduceIte, Option.some.injEq] at hFast
          subst hFast
          exact resolveUpdateKwargs_cols_from_kwargs fields kwargs assigns hRes col v hAssign

-- Theorem 29: An explicitly supplied `auto_now` field in `QuerySet.update()` receives the
-- caller's exact value.
theorem fastUpdate_allows_explicit_autoNow
    (flags : UpdateFlags) (hElig : isFastUpdateEligible flags = true)
    (fields : List SaveFieldSpec) (spec : SaveFieldSpec)
    (hFind : findFieldByName fields spec.name = some spec)
    (ts : Int) (flt : W15Filter) (hNotFalse : (flt == .alwaysFalse) = false) :
    fastUpdatePrepare flags fields [(spec.name, .scalar ts)] flt false =
      some
        { emptyShortCircuit := false
          assignments := [(spec.column, some ts)]
          whereSql := compileFilterSql false flt
          whereParams := extractFilterParams flt } := by
  simp [fastUpdatePrepare, hElig, resolveUpdateKwargs, hFind, hNotFalse]

-- Theorem 30: Invalid kwargs on a statically empty queryset (`forceEmpty = true`) still
-- fail validation instead of silently returning an empty short-circuit.
theorem fastUpdate_validates_kwargs_before_empty_short_circuit
    (flags : UpdateFlags) (fields : List SaveFieldSpec)
    (badName : String) (hMissing : findFieldByName fields badName = none)
    (flt : W15Filter) :
    fastUpdatePrepare flags fields [(badName, .scalar 1)] flt true = none := by
  unfold fastUpdatePrepare
  cases hElig : isFastUpdateEligible flags with
  | false => simp
  | true =>
    simp [resolveUpdateKwargs, hMissing]

#print axioms planCache_sound_sql
#print axioms planCache_extractParams_equiv_compileParams
#print axioms planCache_sound_param_arity
#print axioms planCache_distinct_exactNull_vs_val
#print axioms planCache_distinct_inList_arity
#print axioms planCache_distinct_dialect
#print axioms planCache_distinct_distinct_flag
#print axioms planCache_distinct_reversed_flag
#print axioms planCache_distinct_slice
#print axioms planCache_distinct_forUpdate
#print axioms planCache_distinct_nullable_flag
#print axioms planCache_distinct_mode
#print axioms fastSave_rejects_mti
#print axioms fastSave_rejects_raw
#print axioms fastSave_rejects_missing_pk
#print axioms fastSave_rejects_deferred_col
#print axioms fastSave_rejects_expr_val
#print axioms fastSave_equiv_django_update
#print axioms fastSave_updateFields_autoNow_only_when_requested
#print axioms fastSave_full_update_stamps_all_autoNow
#print axioms fastSave_insert_stamps_autoNow_and_autoNowAdd
#print axioms fastUpdate_rejects_mti_or_joins
#print axioms fastUpdate_rejects_expr_kwarg
#print axioms fastUpdate_equiv_django_assignments_and_where
#print axioms fastUpdate_preserves_omitted_autoNow
#print axioms fastUpdate_allows_explicit_autoNow
#print axioms fastUpdate_validates_kwargs_before_empty_short_circuit

end Stochelo.FastSavePlanCache
