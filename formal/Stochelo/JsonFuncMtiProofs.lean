import Stochelo.JsonFuncMti

namespace Stochelo.JsonFuncMti

/-!
# JSON Containment, Func & MTI Machine-Checked Proofs (`JsonFuncMtiProofs.lean`)

28 machine-checked theorems covering JSON containment, generic `Func`, and MTI/proxy invariants (complete proofs,
standard axioms only):
1.  `jsonContains_containedBy_duality`
2.  `jsonContains_refl`
3.  `jsonContains_trans`
4.  `jsonContains_empty_obj`
5.  `jsonContains_empty_arr`
6.  `evalJsonContains3VL_null_lhs`
7.  `negated_json_contains_null_guard_sound`
8.  `negated_json_containedBy_null_guard_sound`
9.  `sqlite_json_contains_not_supported`
10. `sqlite_json_containedBy_not_supported`
11. `pg_array_len_null_vs_empty_distinction`
12. `pg_array_contains_containedBy_duality`
13. `pg_array_overlap_symm`
14. `genericFunc_rejects_overridden_asSql`
15. `genericFunc_rejects_overridden_vendor`
16. `genericFunc_rejects_nonstandard_template`
17. `genericFunc_rejects_extra_kwargs`
18. `genericFunc_rejects_invalid_ident`
19. `validSqlIdent_no_sql_injection_chars`
20. `genericFunc_arity_and_nullability_sound`
21. `sqlite_round_neg_precision_rejected`
22. `pg_fix_decimal_input_casts_floats`
23. `textFunc_dialect_parity_ord_and_sha256`
24. `collate_rejects_unsafe_chars`
25. `proxy_over_mti_preserves_table_and_joins`
26. `fk_chain_unwrap_reaches_scalar`
27. `mti_deferred_projection_preserves_pk_and_subset`
28. `mti_create_rejects_explicit_ancestor_pk_and_propagates`
-/

/-! ### Part 1: JSONB Containment, 3VL Negation Guard, SQLite Guard, and PG Array Ops -/

theorem jsonContains_containedBy_duality (a b : JsonVal) :
    jsonContains a b = true ↔ jsonContainedBy b a = true := by
  rfl

private theorem jsonArrayContainsElem_of_mem {xs : List JsonVal} {y : JsonVal}
    (hMem : y ∈ xs) (hRefl : jsonContains y y = true) :
    jsonArrayContainsElem xs y = true := by
  induction xs with
  | nil => cases hMem
  | cons x rest ih =>
    simp only [jsonArrayContainsElem, Bool.or_eq_true]
    cases hMem with
    | head => exact Or.inl hRefl
    | tail _ hTail => exact Or.inr (ih hTail)

private theorem jsonObjContainsEntry_of_mem {xs : List (String × JsonVal)} {k : String} {v : JsonVal}
    (hMem : (k, v) ∈ xs) (hRefl : jsonContains v v = true) :
    jsonObjContainsEntry xs k v = true := by
  induction xs with
  | nil => cases hMem
  | cons kv rest ih =>
    rcases kv with ⟨xk, xv⟩
    simp only [jsonObjContainsEntry, Bool.or_eq_true, Bool.and_eq_true, beq_iff_eq]
    cases hMem with
    | head => exact Or.inl ⟨rfl, hRefl⟩
    | tail _ hTail => exact Or.inr (ih hTail)

private theorem sizeOf_lt_of_mem_list {a : JsonVal} {xs : List JsonVal} (h : a ∈ xs) :
    sizeOf a < sizeOf xs := by
  induction xs with
  | nil => cases h
  | cons hd tl ih =>
    cases h with
    | head => simp +arith
    | tail _ hTail =>
      have h1 := ih hTail
      simp +arith only [List.cons.sizeOf_spec]
      omega

private theorem sizeOf_val_lt_of_mem_obj {k : String} {v : JsonVal} {xs : List (String × JsonVal)}
    (h : (k, v) ∈ xs) : sizeOf v < sizeOf xs := by
  induction xs with
  | nil => cases h
  | cons hd tl ih =>
    cases h with
    | head => simp +arith
    | tail _ hTail =>
      have h1 := ih hTail
      simp +arith only [List.cons.sizeOf_spec]
      omega

theorem jsonContains_refl (a : JsonVal) : jsonContains a a = true := by
  cases a with
  | jNull => simp [jsonContains]
  | jBool b => simp [jsonContains]
  | jInt n => simp [jsonContains]
  | jStr s => simp [jsonContains]
  | jArray xs =>
    simp only [jsonContains]
    have hSub : ∀ y, y ∈ xs → jsonArrayContainsElem xs y = true := by
      intro y hy
      have _hlt : sizeOf y < sizeOf xs := sizeOf_lt_of_mem_list hy
      exact jsonArrayContainsElem_of_mem hy (jsonContains_refl y)
    suffices ∀ ys, (∀ y, y ∈ ys → jsonArrayContainsElem xs y = true) →
        jsonArrayContainsAll xs ys = true from this xs hSub
    intro ys hYs
    induction ys with
    | nil => simp [jsonArrayContainsAll]
    | cons y rest ih =>
      simp only [jsonArrayContainsAll, Bool.and_eq_true]
      exact ⟨hYs y (List.Mem.head rest), ih (fun z hz => hYs z (List.Mem.tail y hz))⟩
  | jObj xs =>
    simp only [jsonContains]
    have hSub : ∀ k v, (k, v) ∈ xs → jsonObjContainsEntry xs k v = true := by
      intro k v hkv
      have _hlt : sizeOf v < sizeOf xs := sizeOf_val_lt_of_mem_obj hkv
      exact jsonObjContainsEntry_of_mem hkv (jsonContains_refl v)
    suffices ∀ ys, (∀ k v, (k, v) ∈ ys → jsonObjContainsEntry xs k v = true) →
        jsonObjContainsAll xs ys = true from this xs hSub
    intro ys hYs
    induction ys with
    | nil => simp [jsonObjContainsAll]
    | cons kv rest ih =>
      rcases kv with ⟨k, v⟩
      simp only [jsonObjContainsAll, Bool.and_eq_true]
      exact ⟨hYs k v (List.Mem.head rest),
        ih (fun k' v' hz => hYs k' v' (List.Mem.tail (k, v) hz))⟩
termination_by sizeOf a

private theorem mem_of_jsonArrayContainsElem {xs : List JsonVal} {y : JsonVal}
    (h : jsonArrayContainsElem xs y = true) :
    ∃ x, x ∈ xs ∧ jsonContains x y = true := by
  induction xs with
  | nil => simp [jsonArrayContainsElem] at h
  | cons x rest ih =>
    simp only [jsonArrayContainsElem, Bool.or_eq_true] at h
    cases h with
    | inl hx => exact ⟨x, List.Mem.head rest, hx⟩
    | inr hRest =>
      rcases ih hRest with ⟨w, hwMem, hwC⟩
      exact ⟨w, List.Mem.tail x hwMem, hwC⟩

private theorem jsonArrayContainsElem_of_exists {xs : List JsonVal} {z : JsonVal}
    (hEx : ∃ x, x ∈ xs ∧ jsonContains x z = true) :
    jsonArrayContainsElem xs z = true := by
  rcases hEx with ⟨x, hMem, hC⟩
  induction xs with
  | nil => cases hMem
  | cons hd tl ih =>
    simp only [jsonArrayContainsElem, Bool.or_eq_true]
    cases hMem with
    | head => exact Or.inl hC
    | tail _ hTail => exact Or.inr (ih hTail)

private theorem mem_of_jsonObjContainsEntry {xs : List (String × JsonVal)} {k : String} {v : JsonVal}
    (h : jsonObjContainsEntry xs k v = true) :
    ∃ xv, (k, xv) ∈ xs ∧ jsonContains xv v = true := by
  induction xs with
  | nil => simp [jsonObjContainsEntry] at h
  | cons kv rest ih =>
    rcases kv with ⟨xk, xv⟩
    simp only [jsonObjContainsEntry, Bool.or_eq_true, Bool.and_eq_true, beq_iff_eq] at h
    cases h with
    | inl hHead =>
      rcases hHead with ⟨rfl, hC⟩
      exact ⟨xv, List.Mem.head rest, hC⟩
    | inr hRest =>
      rcases ih hRest with ⟨w, hwMem, hwC⟩
      exact ⟨w, List.Mem.tail (xk, xv) hwMem, hwC⟩

private theorem jsonObjContainsEntry_of_exists {xs : List (String × JsonVal)} {k : String} {v : JsonVal}
    (hEx : ∃ xv, (k, xv) ∈ xs ∧ jsonContains xv v = true) :
    jsonObjContainsEntry xs k v = true := by
  rcases hEx with ⟨xv, hMem, hC⟩
  induction xs with
  | nil => cases hMem
  | cons hd tl ih =>
    rcases hd with ⟨hk, hv⟩
    simp only [jsonObjContainsEntry, Bool.or_eq_true, Bool.and_eq_true, beq_iff_eq]
    cases hMem with
    | head => exact Or.inl ⟨rfl, hC⟩
    | tail _ hTail => exact Or.inr (ih hTail)

private theorem jsonArrayContainsAll_mem {xs ys : List JsonVal} {y : JsonVal}
    (hAll : jsonArrayContainsAll xs ys = true) (hMem : y ∈ ys) :
    jsonArrayContainsElem xs y = true := by
  induction ys with
  | nil => cases hMem
  | cons hd tl ih =>
    simp only [jsonArrayContainsAll, Bool.and_eq_true] at hAll
    cases hMem with
    | head => exact hAll.1
    | tail _ hTail => exact ih hAll.2 hTail

private theorem jsonObjContainsAll_mem {xs ys : List (String × JsonVal)} {k : String} {v : JsonVal}
    (hAll : jsonObjContainsAll xs ys = true) (hMem : (k, v) ∈ ys) :
    jsonObjContainsEntry xs k v = true := by
  induction ys with
  | nil => cases hMem
  | cons hd tl ih =>
    rcases hd with ⟨hk, hv⟩
    simp only [jsonObjContainsAll, Bool.and_eq_true] at hAll
    cases hMem with
    | head => exact hAll.1
    | tail _ hTail => exact ih hAll.2 hTail

theorem jsonContains_trans (a b c : JsonVal)
    (hab : jsonContains a b = true) (hbc : jsonContains b c = true) :
    jsonContains a c = true := by
  cases a with
  | jNull =>
    cases b <;> cases c <;> simp [jsonContains] at hab hbc ⊢
  | jBool ba =>
    cases b <;> cases c <;> simp [jsonContains] at hab hbc ⊢
    exact hab.trans hbc
  | jInt ia =>
    cases b <;> cases c <;> simp [jsonContains] at hab hbc ⊢
    exact hab.trans hbc
  | jStr sa =>
    cases b <;> cases c <;> simp [jsonContains] at hab hbc ⊢
    exact hab.trans hbc
  | jArray xs =>
    cases b with
    | jArray ys =>
      cases c with
      | jArray zs =>
        simp only [jsonContains] at hab hbc ⊢
        have hSub : ∀ z, z ∈ zs → jsonArrayContainsElem xs z = true := by
          intro z hz
          have hyz := jsonArrayContainsAll_mem hbc hz
          rcases mem_of_jsonArrayContainsElem hyz with ⟨y, hyMem, hyC⟩
          have hxy := jsonArrayContainsAll_mem hab hyMem
          rcases mem_of_jsonArrayContainsElem hxy with ⟨x, hxMem, hxC⟩
          have hSize : sizeOf x < sizeOf (JsonVal.jArray xs) := by
            have hlt := sizeOf_lt_of_mem_list hxMem
            simp +arith only [JsonVal.jArray.sizeOf_spec]
            omega
          have hxz := jsonContains_trans x y z hxC hyC
          exact jsonArrayContainsElem_of_exists ⟨x, hxMem, hxz⟩
        clear hab hbc
        induction zs with
        | nil => simp [jsonArrayContainsAll]
        | cons z rest ih =>
          simp only [jsonArrayContainsAll, Bool.and_eq_true]
          exact ⟨hSub z (List.Mem.head rest), ih (fun w hw => hSub w (List.Mem.tail z hw))⟩
      | _ => simp [jsonContains] at hbc
    | _ => simp [jsonContains] at hab
  | jObj xs =>
    cases b with
    | jObj ys =>
      cases c with
      | jObj zs =>
        simp only [jsonContains] at hab hbc ⊢
        have hSub : ∀ k zv, (k, zv) ∈ zs → jsonObjContainsEntry xs k zv = true := by
          intro k zv hMem
          have hyz := jsonObjContainsAll_mem hbc hMem
          rcases mem_of_jsonObjContainsEntry hyz with ⟨yv, hyMem, hyC⟩
          have hxy := jsonObjContainsAll_mem hab hyMem
          rcases mem_of_jsonObjContainsEntry hxy with ⟨xv, hxMem, hxC⟩
          have hSize : sizeOf xv < sizeOf (JsonVal.jObj xs) := by
            have hlt := sizeOf_val_lt_of_mem_obj hxMem
            simp +arith only [JsonVal.jObj.sizeOf_spec]
            omega
          have hxz := jsonContains_trans xv yv zv hxC hyC
          exact jsonObjContainsEntry_of_exists ⟨xv, hxMem, hxz⟩
        clear hab hbc
        induction zs with
        | nil => simp [jsonObjContainsAll]
        | cons kv rest ih =>
          rcases kv with ⟨k, zv⟩
          simp only [jsonObjContainsAll, Bool.and_eq_true]
          exact ⟨hSub k zv (List.Mem.head rest),
            ih (fun k' v' hw => hSub k' v' (List.Mem.tail (k, zv) hw))⟩
      | _ => simp [jsonContains] at hbc
    | _ => simp [jsonContains] at hab
termination_by sizeOf a

theorem jsonContains_empty_obj (entries : List (String × JsonVal)) :
    jsonContains (.jObj entries) (.jObj []) = true := by
  simp [jsonContains, jsonObjContainsAll]

theorem jsonContains_empty_arr (elems : List JsonVal) :
    jsonContains (.jArray elems) (.jArray []) = true := by
  simp [jsonContains, jsonArrayContainsAll]

theorem evalJsonContains3VL_null_lhs (rhs : JsonVal) :
    evalJsonContains3VL none rhs = .u := by
  rfl

theorem negated_json_contains_null_guard_sound (lhs : Option JsonVal) (rhs : JsonVal) :
    sqlTruthAccepts (triNot (triAnd (evalJsonContains3VL lhs rhs) (evalIsNotNull lhs))) =
      djangoExcludeContains lhs rhs := by
  cases lhs with
  | none => rfl
  | some v =>
    cases h : jsonContains v rhs <;>
      simp [evalJsonContains3VL, evalIsNotNull, triAnd, triNot, sqlTruthAccepts,
        djangoExcludeContains, h]

theorem negated_json_containedBy_null_guard_sound (lhs : Option JsonVal) (rhs : JsonVal) :
    sqlTruthAccepts (triNot (triAnd (evalJsonContainedBy3VL lhs rhs) (evalIsNotNull lhs))) =
      djangoExcludeContainedBy lhs rhs := by
  cases lhs with
  | none => rfl
  | some v =>
    cases h : jsonContainedBy v rhs <;>
      simp [evalJsonContainedBy3VL, evalIsNotNull, triAnd, triNot, sqlTruthAccepts,
        djangoExcludeContainedBy, h]

theorem sqlite_json_contains_not_supported :
    compileJsonLookupOp .sqlite .contains =
      .notSupported "contains lookup is not supported on this database backend." := by
  rfl

theorem sqlite_json_containedBy_not_supported :
    compileJsonLookupOp .sqlite .containedBy =
      .notSupported "contained_by lookup is not supported on this database backend." := by
  rfl

theorem pg_array_len_null_vs_empty_distinction {α : Type} :
    evalPgArrayLen (none : Option (List α)) = none ∧
    evalPgArrayLen (some ([] : List α)) = some 0 ∧
    evalPgArrayLen (none : Option (List α)) ≠ evalPgArrayLen (some ([] : List α)) := by
  simp [evalPgArrayLen]

theorem pg_array_contains_containedBy_duality {α : Type} [BEq α] (a b : List α) :
    pgArrContains a b = true ↔ pgArrContainedBy b a = true := by
  rfl

theorem pg_array_overlap_symm {α : Type} [BEq α] [LawfulBEq α] (a b : List α) :
    pgArrOverlap a b = pgArrOverlap b a := by
  apply Bool.eq_iff_iff.mpr
  simp only [pgArrOverlap, List.any_eq_true, beq_iff_eq]
  constructor
  · rintro ⟨x, hx, y, hy, rfl⟩
    exact ⟨x, hy, x, hx, rfl⟩
  · rintro ⟨y, hy, x, hx, rfl⟩
    exact ⟨y, hx, y, hy, rfl⟩

/-! ### Part 2: Generic Standard `Func` Allowlist Soundness -/

theorem genericFunc_rejects_overridden_asSql (f : FuncMeta)
    (h : f.overridesAsSql = true) :
    isGenericFuncAllowed f = false ∧ compileGenericFunc f = none := by
  simp [isGenericFuncAllowed, compileGenericFunc, h]

theorem genericFunc_rejects_overridden_vendor (f : FuncMeta)
    (h : f.overridesAsSqlite = true ∨ f.overridesAsPg = true) :
    isGenericFuncAllowed f = false ∧ compileGenericFunc f = none := by
  cases h with
  | inl hSq => simp [isGenericFuncAllowed, compileGenericFunc, hSq]
  | inr hPg => simp [isGenericFuncAllowed, compileGenericFunc, hPg]

theorem genericFunc_rejects_nonstandard_template (f : FuncMeta)
    (h : f.template ≠ "%(function)s(%(expressions)s)") :
    isGenericFuncAllowed f = false := by
  simp [isGenericFuncAllowed, h]

theorem genericFunc_rejects_extra_kwargs (f : FuncMeta)
    (h : ∃ k, k ∈ f.extraKeys ∧ k ≠ "function") :
    isGenericFuncAllowed f = false := by
  rcases h with ⟨k, hMem, hNe⟩
  have hAllFalse : f.extraKeys.all (fun x => x == "function") = false := by
    cases hEq : f.extraKeys.all (fun x => x == "function") with
    | false => rfl
    | true =>
      have hK := List.all_eq_true.mp hEq k hMem
      simp only [beq_iff_eq] at hK
      exact False.elim (hNe hK)
  simp [isGenericFuncAllowed, hAllFalse]

theorem genericFunc_rejects_invalid_ident (f : FuncMeta)
    (h : isValidSqlIdent f.funcName = false) :
    isGenericFuncAllowed f = false ∧ compileGenericFunc f = none := by
  simp [isGenericFuncAllowed, compileGenericFunc, h]

private theorem isIdentCont_disallows_punct (c : Char) (h : isIdentCont c = true) :
    c ≠ ';' ∧ c ≠ '\'' ∧ c ≠ '"' ∧ c ≠ ' ' ∧ c ≠ '(' ∧ c ≠ ')' := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩ <;> (intro hEq; subst hEq; revert h; decide)

private theorem isIdentStart_disallows_punct (c : Char) (h : isIdentStart c = true) :
    c ≠ ';' ∧ c ≠ '\'' ∧ c ≠ '"' ∧ c ≠ ' ' ∧ c ≠ '(' ∧ c ≠ ')' := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩ <;> (intro hEq; subst hEq; revert h; decide)

theorem validSqlIdent_no_sql_injection_chars (s : String)
    (h : isValidSqlIdent s = true) :
    ∀ c, c ∈ s.toList → c ≠ ';' ∧ c ≠ '\'' ∧ c ≠ '"' ∧ c ≠ ' ' ∧ c ≠ '(' ∧ c ≠ ')' := by
  unfold isValidSqlIdent at h
  cases hChars : s.toList with
  | nil => rw [hChars] at h; cases h
  | cons hd tl =>
    rw [hChars] at h
    simp only [isValidSqlIdentChars, Bool.and_eq_true] at h
    intro c hc
    cases hc with
    | head => exact isIdentStart_disallows_punct hd h.1
    | tail _ hTail =>
      have hCont := List.all_eq_true.mp h.2 c hTail
      exact isIdentCont_disallows_punct c hCont

theorem genericFunc_arity_and_nullability_sound (f : FuncMeta) (compiled : CompiledFuncCall)
    (h : compileGenericFunc f = some compiled) :
    compiled.compiledArgs.length = f.args.length ∧
    compiled.fnName = f.funcName ∧
    compiled.canBeNull = true := by
  unfold compileGenericFunc at h
  split at h
  · cases h
    exact ⟨rfl, rfl, rfl⟩
  · cases h

/-! ### Part 3: Extended Math & Text Function Dialect Parity -/

theorem sqlite_round_neg_precision_rejected (prec : Int) (hNeg : prec < 0) :
    compileRoundPrecision .sqlite prec =
      .valueError "SQLite does not support negative precision." ∧
    compileRoundPrecision .postgres prec = .ok "ROUND" := by
  have hTrue : decide (prec < 0) = true := decide_eq_true hNeg
  simp [compileRoundPrecision, hTrue]

theorem pg_fix_decimal_input_casts_floats (k : NumKind) :
    (mathOpFixDecimalPg .log k = true ↔ k = .float) ∧
    (mathOpFixDecimalPg .round k = true ↔ k = .float) := by
  cases k <;> simp [mathOpFixDecimalPg]

theorem textFunc_dialect_parity_ord_and_sha256 :
    compileTextOpTemplate .sqlite .ord = "UNICODE" ∧
    compileTextOpTemplate .postgres .ord = "ASCII" ∧
    compileTextOpTemplate .sqlite .sha256 = "SHA256" ∧
    compileTextOpTemplate .postgres .sha256 = "ENCODE(DIGEST(..., 'sha256'), 'hex')" := by
  simp [compileTextOpTemplate]

theorem collate_rejects_unsafe_chars (s : String) (h : isValidCollationName s = true) :
    ∀ c, c ∈ s.toList → c ≠ '"' ∧ c ≠ ';' ∧ c ≠ ' ' := by
  unfold isValidCollationName at h
  simp only [Bool.and_eq_true] at h
  intro c hc
  have hChar : isCollationChar c = true := List.all_eq_true.mp h.2 c hc
  refine ⟨?_, ?_, ?_⟩ <;> (intro hEq; subst hEq; revert hChar; decide)

/-! ### Part 4: MTI & Proxy Schema Resolution, FK Chain Unwrapping, Defer, and Create -/

theorem proxy_over_mti_preserves_table_and_joins (proxyName : String) (concrete : ModelSpec) :
    let resolved := resolveProxyOverMti proxyName concrete
    resolved.isProxy = true ∧
    resolved.table = concrete.table ∧
    resolved.parentJoins = concrete.parentJoins ∧
    resolved.pkCol = concrete.pkCol ∧
    resolved.fields = concrete.fields := by
  simp [resolveProxyOverMti]

theorem fk_chain_unwrap_reaches_scalar (ptrCol : String) (inner : FieldTarget) :
    unwrapFkTarget (.fkLink ptrCol inner) = unwrapFkTarget inner := by
  rfl

theorem mti_deferred_projection_preserves_pk_and_subset
    (pkCol : String) (allFields mask : List String) (hPkMem : pkCol ∈ allFields) :
    pkCol ∈ projectDeferredFields pkCol allFields mask ∧
    ∀ f, f ∈ projectDeferredFields pkCol allFields mask → f = pkCol ∨ mask.contains f = true := by
  constructor
  · simp [projectDeferredFields, hPkMem]
  · intro f hf
    simp only [projectDeferredFields, List.mem_filter, Bool.or_eq_true, beq_iff_eq] at hf
    exact hf.2

theorem mti_create_rejects_explicit_ancestor_pk_and_propagates
    (inp : MtiCreateInput) (pkVal : Nat) :
    (inp.explicitAncestorPkProvided = true → canRunNativeMtiCreate inp = false) ∧
    (∀ entry, entry ∈ propagateMtiPk pkVal inp.levelsRootToLeaf → entry.2 = pkVal) := by
  constructor
  · intro hExp
    simp [canRunNativeMtiCreate, hExp]
  · intro entry hMem
    simp only [propagateMtiPk, List.mem_map] at hMem
    rcases hMem with ⟨_, _, rfl⟩
    rfl

#print axioms jsonContains_containedBy_duality
#print axioms jsonContains_refl
#print axioms jsonContains_trans
#print axioms jsonContains_empty_obj
#print axioms jsonContains_empty_arr
#print axioms evalJsonContains3VL_null_lhs
#print axioms negated_json_contains_null_guard_sound
#print axioms negated_json_containedBy_null_guard_sound
#print axioms sqlite_json_contains_not_supported
#print axioms sqlite_json_containedBy_not_supported
#print axioms pg_array_len_null_vs_empty_distinction
#print axioms pg_array_contains_containedBy_duality
#print axioms pg_array_overlap_symm
#print axioms genericFunc_rejects_overridden_asSql
#print axioms genericFunc_rejects_overridden_vendor
#print axioms genericFunc_rejects_nonstandard_template
#print axioms genericFunc_rejects_extra_kwargs
#print axioms genericFunc_rejects_invalid_ident
#print axioms validSqlIdent_no_sql_injection_chars
#print axioms genericFunc_arity_and_nullability_sound
#print axioms sqlite_round_neg_precision_rejected
#print axioms pg_fix_decimal_input_casts_floats
#print axioms textFunc_dialect_parity_ord_and_sha256
#print axioms collate_rejects_unsafe_chars
#print axioms proxy_over_mti_preserves_table_and_joins
#print axioms fk_chain_unwrap_reaches_scalar
#print axioms mti_deferred_projection_preserves_pk_and_subset
#print axioms mti_create_rejects_explicit_ancestor_pk_and_propagates

end Stochelo.JsonFuncMti
