import Stochelo.JsonKeysTransformsExprs

namespace Stochelo

/-!
# JSON Keys, Transforms & Expressions Machine-Checked Proofs (`JsonKeysTransformsExprsProofs.lean`)

14 machine-checked theorems covering JSON key checks, chained transforms, temporal functions, and text/math expressions:
1. `evalJsonHasKeys_iff_all`
2. `evalJsonHasAnyKeys_iff_any`
3. `evalJsonHasKeys_null_and_non_object`
4. `evalJsonHasKeys_empty_list`
5. `evalJsonHasKeys_sqlite_pg_where_equiv`
6. `evalJsonHasKeys_negated_3vl_sound`
7. `applyStrictTransform_null_and_comp`
8. `transform_lookup_negated_3vl_sound`
9. `chained_transform_lookup_negated_3vl_sound`
10. `text_math_null_propagation`
11. `evalNow_statement_deterministic_and_non_null`
12. `truncQuarterMonth_idempotent`
13. `truncDateTimeVal_idempotent`
14. `evalTrunc_null_and_idempotent`
-/

-- Theorem 1: `has_keys(doc, ks)` holds iff every key `k` in `ks` satisfies `has_key(doc, k)`.
theorem evalJsonHasKeys_iff_all (ks : List String) (v : JsonVal) :
    evalJsonHasKeys ks (some v) = .t ↔ ∀ k ∈ ks, evalJsonHasKey k v = true := by
  simp only [evalJsonHasKeys]
  cases hAll : ks.all (fun k => evalJsonHasKey k v) with
  | true =>
    have hMem : ∀ k ∈ ks, evalJsonHasKey k v = true := List.all_eq_true.mp hAll
    constructor
    · intro _; exact hMem
    · intro _; rfl
  | false =>
    constructor
    · intro hEq; cases hEq
    · intro hForall
      have hTrue : ks.all (fun k => evalJsonHasKey k v) = true := List.all_eq_true.mpr hForall
      rw [hTrue] at hAll
      cases hAll

-- Theorem 2: `has_any_keys(doc, ks)` holds iff some key `k` in `ks` satisfies `has_key(doc, k)`.
theorem evalJsonHasAnyKeys_iff_any (ks : List String) (v : JsonVal) :
    evalJsonHasAnyKeys ks (some v) = .t ↔ ∃ k ∈ ks, evalJsonHasKey k v = true := by
  simp only [evalJsonHasAnyKeys]
  cases hAny : ks.any (fun k => evalJsonHasKey k v) with
  | true =>
    have hEx : ∃ k ∈ ks, evalJsonHasKey k v = true := List.any_eq_true.mp hAny
    constructor
    · intro _; exact hEx
    · intro _; rfl
  | false =>
    constructor
    · intro hEq; cases hEq
    · intro hEx
      have hTrue : ks.any (fun k => evalJsonHasKey k v) = true := List.any_eq_true.mpr hEx
      rw [hTrue] at hAny
      cases hAny

-- Theorem 3: `NULL` columns evaluate to `.u` (SQL UNKNOWN), and non-object JSON values
-- evaluate to `.f` for every non-empty key list.
theorem evalJsonHasKeys_null_and_non_object
    (k : String) (ks : List String) (v : JsonVal) (hNonObj : isJsonObject v = false) :
    evalJsonHasKeys (k :: ks) none = .u ∧
    evalJsonHasAnyKeys (k :: ks) none = .u ∧
    evalJsonHasKeys (k :: ks) (some v) = .f ∧
    evalJsonHasAnyKeys (k :: ks) (some v) = .f := by
  have hFalse : ∀ key : String, evalJsonHasKey key v = false := by
    intro key
    cases v with
    | jObj _ => simp [isJsonObject] at hNonObj
    | jNull => rfl
    | jBool _ => rfl
    | jInt _ => rfl
    | jStr _ => rfl
    | jArr _ => rfl
  have hAnyFalse : (k :: ks).any (fun key => evalJsonHasKey key v) = false := by
    rw [List.any_eq_false]
    intro key _
    simp [hFalse key]
  refine ⟨rfl, rfl, ?_, ?_⟩
  · simp [evalJsonHasKeys, List.all_cons, hFalse k, TriBool.ofBool]
  · simp [evalJsonHasAnyKeys, hAnyFalse, TriBool.ofBool]

-- Theorem 4: Empty key list edge cases for `has_keys([])` and `has_any_keys([])`.
theorem evalJsonHasKeys_empty_list (v : JsonVal) :
    evalJsonHasKeys [] (some v) = .t ∧
    evalJsonHasAnyKeys [] (some v) = .f ∧
    evalJsonHasKeys [] none = .u ∧
    evalJsonHasAnyKeys [] none = .u := by
  exact ⟨rfl, rfl, rfl, rfl⟩

-- Theorem 5: SQLite boolean `JSON_TYPE(...) IS NOT NULL` compilation agrees identically
-- with PostgreSQL 3VL `WHERE` truthiness (`= .t`) for all documents and key lists.
theorem evalJsonHasKeys_sqlite_pg_where_equiv (ks : List String) (doc : Option JsonVal) :
    (evalJsonHasKeysSqlite ks doc = true ↔ evalJsonHasKeys ks doc = .t) ∧
    (evalJsonHasAnyKeysSqlite ks doc = true ↔ evalJsonHasAnyKeys ks doc = .t) := by
  cases doc with
  | none =>
    simp [evalJsonHasKeysSqlite, evalJsonHasAnyKeysSqlite, evalJsonHasKeys, evalJsonHasAnyKeys]
  | some v =>
    constructor
    · simp only [evalJsonHasKeysSqlite, evalJsonHasKeys]
      cases ks.all (fun k => evalJsonHasKey k v) <;> simp [TriBool.ofBool]
    · simp only [evalJsonHasAnyKeysSqlite, evalJsonHasAnyKeys]
      cases ks.any (fun k => evalJsonHasKey k v) <;> simp [TriBool.ofBool]

-- Theorem 6: Guarded 3VL negation (`NOT (pred AND col IS NOT NULL)`) for `has_keys` and
-- `has_any_keys` never returns `.u` and matches Django 2VL exclusion (including `NULL` rows).
theorem evalJsonHasKeys_negated_3vl_sound (ks : List String) (doc : Option JsonVal) :
    evalJsonHasKeysNegated ks doc = TriBool.ofBool (!(evalJsonHasKeysSqlite ks doc)) ∧
    evalJsonHasAnyKeysNegated ks doc = TriBool.ofBool (!(evalJsonHasAnyKeysSqlite ks doc)) := by
  cases doc with
  | none =>
    simp [evalJsonHasKeysNegated, evalJsonHasAnyKeysNegated,
      evalJsonHasKeys, evalJsonHasAnyKeys,
      evalJsonHasKeysSqlite, evalJsonHasAnyKeysSqlite,
      TriBool.ofBool, TriBool.and, TriBool.not]
  | some v =>
    constructor
    · simp only [evalJsonHasKeysNegated, evalJsonHasKeys, evalJsonHasKeysSqlite, Option.isSome_some]
      cases ks.all (fun k => evalJsonHasKey k v) <;> rfl
    · simp only [evalJsonHasAnyKeysNegated, evalJsonHasAnyKeys, evalJsonHasAnyKeysSqlite, Option.isSome_some]
      cases ks.any (fun k => evalJsonHasKey k v) <;> rfl

-- Theorem 7: Strict transform lift preserves `none` and distributes over function composition.
theorem applyStrictTransform_null_and_comp
    {α β γ : Type} (f : α → β) (g : β → γ) (x : Option α) :
    applyStrictTransform f none = none ∧
    applyStrictTransform g (applyStrictTransform f x) = applyStrictTransform (fun a => g (f a)) x := by
  constructor
  · rfl
  · cases x <;> rfl

-- Theorem 8: Guarded 3VL negation of any transform-lookup composition (`~Q(col__t__op=v)`)
-- never returns `.u` and matches exact Django 2VL semantics on both `none` and `some a`.
theorem transform_lookup_negated_3vl_sound
    {α β : Type} (f : α → β) (p : β → Bool) (x : Option α) :
    evalGuardedNegTransform f p x = TriBool.ofBool (evalDjangoNegTransform f p x) := by
  cases x with
  | none =>
    rfl
  | some a =>
    simp only [evalGuardedNegTransform, applyStrictTransform, evalStrictPred,
      evalDjangoNegTransform, Option.isSome_some]
    cases p (f a) <;> rfl

-- Theorem 9: Chained transform composition (`col__t1__t2__op=v`) preserves 3VL negation soundness.
theorem chained_transform_lookup_negated_3vl_sound
    {α β γ : Type} (f : α → β) (g : β → γ) (p : γ → Bool) (x : Option α) :
    evalGuardedNegTransform (fun a => g (f a)) p x =
      TriBool.ofBool (evalDjangoNegTransform f (fun b => p (g b)) x) := by
  rw [transform_lookup_negated_3vl_sound]
  cases x <;> rfl

-- Theorem 10: `LTrim`, `RTrim`, `Reverse`, `Repeat`, `StrIndex`, `Mod`, and `Power`
-- all propagate SQL `NULL` (`none`) strictly (and `Mod` by zero yields `none`).
theorem text_math_null_propagation
    (strIndexFn : String → String → Nat)
    (s : String) (n : Nat) (a b : Int) :
    evalLTrimOpt none = none ∧
    evalRTrimOpt none = none ∧
    evalReverse none = none ∧
    evalRepeat none (some n) = none ∧
    evalRepeat (some s) none = none ∧
    evalStrIndex strIndexFn none (some s) = none ∧
    evalStrIndex strIndexFn (some s) none = none ∧
    evalMod none (some b) = none ∧
    evalMod (some a) none = none ∧
    evalMod (some a) (some 0) = none ∧
    evalPower none (some n) = none ∧
    evalPower (some a) none = none := by
  exact ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩

-- Theorem 11: `Now()` is deterministic across all rows within a statement and never `none`.
theorem evalNow_statement_deterministic_and_non_null
    (env : StatementEnv) (r1 r2 : Row) :
    evalNow env r1 = evalNow env r2 ∧ evalNow env r1 ≠ none := by
  exact ⟨rfl, by simp [evalNow]⟩

-- Theorem 12: Quarter start month projection preserves `[1, 12]` bounds and is idempotent.
theorem truncQuarterMonth_idempotent (m : Nat) (h1 : 1 ≤ m) (h2 : m ≤ 12) :
    1 ≤ truncQuarterMonth m ∧
    truncQuarterMonth m ≤ 12 ∧
    truncQuarterMonth (truncQuarterMonth m) = truncQuarterMonth m := by
  unfold truncQuarterMonth
  omega

-- Theorem 13: Every `Trunc*` kind preserves `ValidDateTime` and is idempotent on valid datetimes.
theorem truncDateTimeVal_idempotent (k : TruncKind) (dt : DateTimeVal) (hValid : ValidDateTime dt) :
    truncDateTimeVal k (truncDateTimeVal k dt) = truncDateTimeVal k dt ∧
    ValidDateTime (truncDateTimeVal k dt) := by
  rcases hValid with ⟨hm1, hm2, hd1, hd2, hh, hmi, hs⟩
  cases k with
  | year =>
    refine ⟨rfl, ?_⟩
    simp [truncDateTimeVal, ValidDateTime]
  | quarter =>
    have hq := truncQuarterMonth_idempotent dt.month hm1 hm2
    rcases hq with ⟨hq1, hq2, hqIdem⟩
    refine ⟨?_, ?_⟩
    · simp [truncDateTimeVal, hqIdem]
    · simp [truncDateTimeVal, ValidDateTime, hq1, hq2]
  | month =>
    refine ⟨rfl, ?_⟩
    simp [truncDateTimeVal, ValidDateTime, hm1, hm2]
  | day =>
    refine ⟨rfl, ?_⟩
    simp [truncDateTimeVal, ValidDateTime, hm1, hm2, hd1, hd2]
  | hour =>
    refine ⟨rfl, ?_⟩
    simp [truncDateTimeVal, ValidDateTime, hm1, hm2, hd1, hd2, hh]
  | minute =>
    refine ⟨rfl, ?_⟩
    simp [truncDateTimeVal, ValidDateTime, hm1, hm2, hd1, hd2, hh, hmi]
  | second =>
    refine ⟨rfl, ?_⟩
    exact ⟨hm1, hm2, hd1, hd2, hh, hmi, hs⟩

-- Theorem 14: Nullable `evalTrunc` propagates `none` and is idempotent on valid inputs.
theorem evalTrunc_null_and_idempotent (k : TruncKind) (dt : DateTimeVal) (hValid : ValidDateTime dt) :
    evalTrunc k none = none ∧
    evalTrunc k (evalTrunc k (some dt)) = evalTrunc k (some dt) := by
  refine ⟨rfl, ?_⟩
  simp only [evalTrunc]
  exact congrArg some (truncDateTimeVal_idempotent k dt hValid).1

end Stochelo
