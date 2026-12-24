import Stochelo.NestedJsonRichWritesCache

namespace Stochelo

/-!
# Nested JSON, Rich Writes & Cache Proofs (`NestedJsonRichWritesCacheProofs.lean`)

16 machine-checked theorems covering nested JSON lookups, validated rich-string writes, and wire metadata caching (complete proofs, standard axioms only):
1. `evalJsonPath_append`
2. `evalNestedJsonHasKeys_iff_all_pathExists`
3. `evalNestedJsonHasAnyKeys_iff_any_pathExists`
4. `evalNestedJsonHasKeys_missing_or_null`
5. `evalNestedJsonHasKeys_non_object_intermediate`
6. `evalNestedJsonHasKeys_sqlite_pg_where_equiv`
7. `evalNestedJsonHasKeys_negated_null_row_retained`
8. `evalNestedJsonHasKey_singleton_equiv`
9. `prepRichStringWrite_preserves_attr_and_db`
10. `prepRichStringWrite_invalid_falls_back`
11. `prepRichStringWrite_datetime_tz_guards`
12. `onceCellGetOrInit_pure_equiv`
13. `onceCellEvalSeq_all_equal_uncached`
14. `computeModelWireMeta_tz_invariant_when_no_tz_fields`
15. `getOrComputeWireMeta_sound_and_preserves_invariant`
16. `fastHasStandardExactLookup_eq_full`
-/

-- Theorem 1: Nested JSON path evaluation distributes over path concatenation (`path ++ suffix`).
theorem evalJsonPath_append (p q : List JsonStep) (v : JsonVal) :
    evalJsonPath (p ++ q) v = (evalJsonPath p v).bind (evalJsonPath q) := by
  induction p generalizing v with
  | nil =>
    rfl
  | cons step rest ih =>
    simp only [List.cons_append, evalJsonPath]
    cases hStep : evalJsonStep step v with
    | none => rfl
    | some nextV =>
      simp only [Option.bind_some]
      exact ih nextV

private theorem jsonPathExists_append_key (path : List JsonStep) (k : String) (doc : Option JsonVal) :
    jsonPathExists (path ++ [.key k]) doc =
      match doc.bind (evalJsonPath path) with
      | none => false
      | some sub => evalJsonHasKey k sub := by
  cases doc with
  | none => rfl
  | some v =>
    simp only [jsonPathExists, Option.bind_some, evalJsonPath_append]
    cases hSub : evalJsonPath path v with
    | none => rfl
    | some sub =>
      simp only [Option.bind_some, evalJsonPath, evalJsonHasKey]
      cases evalJsonStep (.key k) sub <;> rfl

private theorem list_all_fn_congr {α : Type} (xs : List α) (f g : α → Bool)
    (h : ∀ x, f x = g x) : xs.all f = xs.all g := by
  induction xs with
  | nil => rfl
  | cons x rest ih => simp [List.all_cons, h x, ih]

private theorem list_any_fn_congr {α : Type} (xs : List α) (f g : α → Bool)
    (h : ∀ x, f x = g x) : xs.any f = xs.any g := by
  induction xs with
  | nil => rfl
  | cons x rest ih => simp [List.any_cons, h x, ih]

-- Theorem 2: Nested `has_keys(doc, path, ks)` holds iff every `k ∈ ks` has an existing path `path ++ [.key k]`.
theorem evalNestedJsonHasKeys_iff_all_pathExists
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) :
    evalNestedJsonHasKeysSqlite path ks doc = true ↔
      ∀ k ∈ ks, jsonPathExists (path ++ [.key k]) doc = true := by
  simp only [evalNestedJsonHasKeysSqlite, List.all_eq_true]

-- Theorem 3: Nested `has_any_keys(doc, path, ks)` holds iff some `k ∈ ks` has an existing path `path ++ [.key k]`.
theorem evalNestedJsonHasAnyKeys_iff_any_pathExists
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) :
    evalNestedJsonHasAnyKeysSqlite path ks doc = true ↔
      ∃ k ∈ ks, jsonPathExists (path ++ [.key k]) doc = true := by
  simp only [evalNestedJsonHasAnyKeysSqlite, List.any_eq_true]

-- Theorem 4: Missing intermediate path or `NULL` column yields `false` on SQLite and `.u` on PostgreSQL
-- for every non-empty key list.
theorem evalNestedJsonHasKeys_missing_or_null
    (path : List JsonStep) (k : String) (ks : List String) (doc : Option JsonVal)
    (hMiss : doc.bind (evalJsonPath path) = none) :
    evalNestedJsonHasKeysSqlite path (k :: ks) doc = false ∧
    evalNestedJsonHasAnyKeysSqlite path (k :: ks) doc = false ∧
    evalNestedJsonHasKeysPg path (k :: ks) doc = .u ∧
    evalNestedJsonHasAnyKeysPg path (k :: ks) doc = .u := by
  have hEx : ∀ key : String, jsonPathExists (path ++ [.key key]) doc = false := by
    intro key
    rw [jsonPathExists_append_key, hMiss]
  have hAny : (k :: ks).any (fun key => jsonPathExists (path ++ [.key key]) doc) = false := by
    rw [List.any_eq_false]
    intro key _
    simp [hEx key]
  refine ⟨?_, ?_, ?_, ?_⟩
  · simp [evalNestedJsonHasKeysSqlite, List.all_cons, hEx k]
  · exact hAny
  · simp [evalNestedJsonHasKeysPg, hMiss, evalJsonHasKeys]
  · simp [evalNestedJsonHasAnyKeysPg, hMiss, evalJsonHasAnyKeys]

-- Theorem 5: A non-object intermediate JSON value (null, scalar, array) yields `false` / `.f`
-- under both SQLite full-path and PostgreSQL traversal encodings for any non-empty key list.
theorem evalNestedJsonHasKeys_non_object_intermediate
    (path : List JsonStep) (k : String) (ks : List String) (doc : Option JsonVal) (sub : JsonVal)
    (hSub : doc.bind (evalJsonPath path) = some sub)
    (hNonObj : isJsonObject sub = false) :
    evalNestedJsonHasKeysSqlite path (k :: ks) doc = false ∧
    evalNestedJsonHasAnyKeysSqlite path (k :: ks) doc = false ∧
    evalNestedJsonHasKeysPg path (k :: ks) doc = .f ∧
    evalNestedJsonHasAnyKeysPg path (k :: ks) doc = .f := by
  have hKeyFalse : ∀ key : String, evalJsonHasKey key sub = false := by
    intro key
    cases sub with
    | jObj _ => simp [isJsonObject] at hNonObj
    | jNull => rfl
    | jBool _ => rfl
    | jInt _ => rfl
    | jStr _ => rfl
    | jArr _ => rfl
  have hEx : ∀ key : String, jsonPathExists (path ++ [.key key]) doc = false := by
    intro key
    rw [jsonPathExists_append_key, hSub]
    exact hKeyFalse key
  have hAnySq : (k :: ks).any (fun key => jsonPathExists (path ++ [.key key]) doc) = false := by
    rw [List.any_eq_false]
    intro key _
    simp [hEx key]
  have hAnyPg : (k :: ks).any (fun key => evalJsonHasKey key sub) = false := by
    rw [List.any_eq_false]
    intro key _
    simp [hKeyFalse key]
  refine ⟨?_, ?_, ?_, ?_⟩
  · simp [evalNestedJsonHasKeysSqlite, List.all_cons, hEx k]
  · exact hAnySq
  · simp [evalNestedJsonHasKeysPg, hSub, evalJsonHasKeys, List.all_cons, hKeyFalse k, TriBool.ofBool]
  · simp [evalNestedJsonHasAnyKeysPg, hSub, evalJsonHasAnyKeys, hAnyPg, TriBool.ofBool]

-- Theorem 6: For all non-empty key lists, SQLite full-path `JSON_TYPE` compilation agrees
-- identically with PostgreSQL nested traversal + `?&` / `?|` WHERE truthiness (`= .t`).
theorem evalNestedJsonHasKeys_sqlite_pg_where_equiv
    (path : List JsonStep) (k : String) (ks : List String) (doc : Option JsonVal) :
    (evalNestedJsonHasKeysSqlite path (k :: ks) doc = true ↔
      evalNestedJsonHasKeysPg path (k :: ks) doc = .t) ∧
    (evalNestedJsonHasAnyKeysSqlite path (k :: ks) doc = true ↔
      evalNestedJsonHasAnyKeysPg path (k :: ks) doc = .t) := by
  cases hSub : doc.bind (evalJsonPath path) with
  | none =>
    have hMiss := evalNestedJsonHasKeys_missing_or_null path k ks doc hSub
    rcases hMiss with ⟨h1, h2, h3, h4⟩
    simp [h1, h2, h3, h4]
  | some sub =>
    have hEq : ∀ key : String, jsonPathExists (path ++ [.key key]) doc = evalJsonHasKey key sub := by
      intro key
      rw [jsonPathExists_append_key, hSub]
    have hAllEq :
        (k :: ks).all (fun key => jsonPathExists (path ++ [.key key]) doc) =
          (k :: ks).all (fun key => evalJsonHasKey key sub) :=
      list_all_fn_congr (k :: ks) _ _ hEq
    have hAnyEq :
        (k :: ks).any (fun key => jsonPathExists (path ++ [.key key]) doc) =
          (k :: ks).any (fun key => evalJsonHasKey key sub) :=
      list_any_fn_congr (k :: ks) _ _ hEq
    constructor
    · simp only [evalNestedJsonHasKeysSqlite, evalNestedJsonHasKeysPg, hSub, evalJsonHasKeys, hAllEq]
      cases (k :: ks).all (fun key => evalJsonHasKey key sub) <;> simp [TriBool.ofBool]
    · simp only [evalNestedJsonHasAnyKeysSqlite, evalNestedJsonHasAnyKeysPg, hSub, evalJsonHasAnyKeys, hAnyEq]
      cases (k :: ks).any (fun key => evalJsonHasKey key sub) <;> simp [TriBool.ofBool]

-- Theorem 7: Guarded 3VL negation (`~Q(fk__col__p__has_any_keys=ks)` / `exclude(...)`) on a
-- `NULL` column or unmatched LEFT OUTER JOIN row evaluates to `.t` on both PostgreSQL and SQLite,
-- and on any present intermediate value matches the exact boolean negation identically across dialects.
theorem evalNestedJsonHasKeys_negated_null_row_retained
    (path : List JsonStep) (ks : List String) :
    evalNestedJsonHasKeysNegPg path ks none = .t ∧
    evalNestedJsonHasAnyKeysNegPg path ks none = .t ∧
    evalNestedJsonHasKeysNegSqlite path ks none = .t ∧
    evalNestedJsonHasAnyKeysNegSqlite path ks none = .t ∧
    ∀ (v sub : JsonVal),
      evalJsonPath path v = some sub →
      evalNestedJsonHasKeysNegPg path ks (some v) =
        evalNestedJsonHasKeysNegSqlite path ks (some v) ∧
      evalNestedJsonHasAnyKeysNegPg path ks (some v) =
        evalNestedJsonHasAnyKeysNegSqlite path ks (some v) := by
  refine ⟨rfl, rfl, ?_, ?_, ?_⟩
  · simp only [evalNestedJsonHasKeysNegSqlite, Option.isSome_none, TriBool.ofBool]
    cases evalNestedJsonHasKeysSqlite path ks none <;> rfl
  · simp only [evalNestedJsonHasAnyKeysNegSqlite, Option.isSome_none, TriBool.ofBool]
    cases evalNestedJsonHasAnyKeysSqlite path ks none <;> rfl
  · intro v sub hPath
    have hSub : (some v).bind (evalJsonPath path) = some sub := by simp [hPath]
    have hEq : ∀ key : String, jsonPathExists (path ++ [.key key]) (some v) = evalJsonHasKey key sub := by
      intro key
      rw [jsonPathExists_append_key, hSub]
    have hAllEq :
        ks.all (fun key => jsonPathExists (path ++ [.key key]) (some v)) =
          ks.all (fun key => evalJsonHasKey key sub) :=
      list_all_fn_congr ks _ _ hEq
    have hAnyEq :
        ks.any (fun key => jsonPathExists (path ++ [.key key]) (some v)) =
          ks.any (fun key => evalJsonHasKey key sub) :=
      list_any_fn_congr ks _ _ hEq
    constructor
    · simp [evalNestedJsonHasKeysNegPg, evalNestedJsonHasKeysNegSqlite,
        evalNestedJsonHasKeysPg, evalNestedJsonHasKeysSqlite, hSub, evalJsonHasKeys, hAllEq]
    · simp [evalNestedJsonHasAnyKeysNegPg, evalNestedJsonHasAnyKeysNegSqlite,
        evalNestedJsonHasAnyKeysPg, evalNestedJsonHasAnyKeysSqlite, hSub, evalJsonHasAnyKeys, hAnyEq]

-- Theorem 8: Singleton nested `has_keys([k])` and `has_any_keys([k])` agree identically with
-- `jsonPathExists (path ++ [.key k]) doc` on SQLite and with `evalJsonHasKey k` on PostgreSQL.
theorem evalNestedJsonHasKey_singleton_equiv
    (path : List JsonStep) (k : String) (doc : Option JsonVal) :
    evalNestedJsonHasKeysSqlite path [k] doc = jsonPathExists (path ++ [.key k]) doc ∧
    evalNestedJsonHasAnyKeysSqlite path [k] doc = jsonPathExists (path ++ [.key k]) doc ∧
    evalNestedJsonHasKeysPg path [k] doc = evalNestedJsonHasAnyKeysPg path [k] doc := by
  refine ⟨?_, ?_, ?_⟩
  · simp [evalNestedJsonHasKeysSqlite]
  · simp [evalNestedJsonHasAnyKeysSqlite]
  · simp only [evalNestedJsonHasKeysPg, evalNestedJsonHasAnyKeysPg]
    cases doc.bind (evalJsonPath path) with
    | none => rfl
    | some sub => simp [evalJsonHasKeys, evalJsonHasAnyKeys]

-- Theorem 9: Validated rich-string write coercion preserves the raw Python input attribute
-- on the model instance while passing the exact parsed DB parameter for SQL execution.
theorem prepRichStringWrite_preserves_attr_and_db
    (parseFn : RichWriteField → RichWriteInput → Option ParsedRichVal)
    (field : RichWriteField) (input : RichWriteInput) (parsed : ParsedRichVal)
    (hOut : prepRichStringWrite parseFn field input = .native parsed input) :
    parseFn field input = some parsed := by
  unfold prepRichStringWrite at hOut
  cases hField : field with
  | decimal =>
    rw [hField] at hOut
    cases hIn : input with
    | strVal raw =>
      rw [hIn] at hOut
      cases hP : parseFn .decimal (.strVal raw) with
      | none => simp [hP] at hOut
      | some p =>
        simp [hP] at hOut
        cases p with
        | decimalVal c fin =>
          cases fin <;> simp at hOut
          cases hOut
          rfl
        | dateVal _ => simp at hOut
        | timeVal _ _ => simp at hOut
        | datetimeVal _ _ => simp at hOut
    | floatVal isFin raw =>
      rw [hIn] at hOut
      cases isFin with
      | false => simp at hOut
      | true =>
        cases hP : parseFn .decimal (.floatVal true raw) with
        | none => simp [hP] at hOut
        | some p =>
          simp [hP] at hOut
          cases p with
          | decimalVal c fin =>
            cases fin <;> simp at hOut
            cases hOut
            rfl
          | dateVal _ => simp at hOut
          | timeVal _ _ => simp at hOut
          | datetimeVal _ _ => simp at hOut
  | date =>
    rw [hField] at hOut
    cases hP : parseFn .date input with
    | none => simp [hP] at hOut
    | some p =>
      simp [hP] at hOut
      cases p <;> simp at hOut
      cases hOut
      rfl
  | time =>
    rw [hField] at hOut
    cases hP : parseFn .time input with
    | none => simp [hP] at hOut
    | some p =>
      simp [hP] at hOut
      cases p with
      | timeVal iso hasTz =>
        cases hasTz <;> simp at hOut
        cases hOut
        rfl
      | decimalVal _ _ => simp at hOut
      | dateVal _ => simp at hOut
      | datetimeVal _ _ => simp at hOut
  | datetime useTz =>
    rw [hField] at hOut
    cases hP : parseFn (.datetime useTz) input with
    | none => simp [hP] at hOut
    | some p =>
      simp [hP] at hOut
      cases p with
      | datetimeVal iso isAware =>
        cases useTz <;> cases isAware <;> simp at hOut
        · cases hOut; rfl
        · cases hOut; rfl
      | decimalVal _ _ => simp at hOut
      | dateVal _ => simp at hOut
      | timeVal _ _ => simp at hOut

-- Theorem 10: Invalid strings and non-finite decimals/floats ALWAYS fall back cleanly to Django
-- (never silently coercing or corrupting invalid inputs).
theorem prepRichStringWrite_invalid_falls_back
    (parseFn : RichWriteField → RichWriteInput → Option ParsedRichVal)
    (field : RichWriteField) (input : RichWriteInput) (raw : String) :
    (parseFn field input = none →
      prepRichStringWrite parseFn field input = .fallbackToDjango) ∧
    (prepRichStringWrite parseFn .decimal (.floatVal false raw) = .fallbackToDjango) ∧
    (parseFn .decimal (.strVal raw) = some (.decimalVal raw false) →
      prepRichStringWrite parseFn .decimal (.strVal raw) = .fallbackToDjango) := by
  refine ⟨?_, rfl, ?_⟩
  · intro hNone
    unfold prepRichStringWrite
    cases field with
    | decimal =>
      cases input with
      | strVal _ => simp [hNone]
      | floatVal isFin _ =>
        cases isFin with
        | false => rfl
        | true => simp [hNone]
    | date => simp [hNone]
    | time => simp [hNone]
    | datetime _ => simp [hNone]
  · intro hNonFin
    simp [prepRichStringWrite, hNonFin]

-- Theorem 11: DateTime string writes strictly enforce `USE_TZ` guards: naive datetimes under
-- `USE_TZ = true` fall back (preserving Django's `RuntimeWarning`), aware datetimes under
-- `USE_TZ = false` fall back (preserving Django's `ValueError`), and aware `TimeField` falls back.
theorem prepRichStringWrite_datetime_tz_guards
    (parseFn : RichWriteField → RichWriteInput → Option ParsedRichVal)
    (raw iso : String) :
    (parseFn (.datetime true) (.strVal raw) = some (.datetimeVal iso false) →
      prepRichStringWrite parseFn (.datetime true) (.strVal raw) = .fallbackToDjango) ∧
    (parseFn (.datetime false) (.strVal raw) = some (.datetimeVal iso true) →
      prepRichStringWrite parseFn (.datetime false) (.strVal raw) = .fallbackToDjango) ∧
    (parseFn .time (.strVal raw) = some (.timeVal iso true) →
      prepRichStringWrite parseFn .time (.strVal raw) = .fallbackToDjango) := by
  refine ⟨?_, ?_, ?_⟩ <;> intro h <;> simp [prepRichStringWrite, h]

-- Theorem 12: `PyOnceLock` constructor caching is observationally identical to calling the
-- pure constructor factory on every lookup, both on cold miss and warm hit.
theorem onceCellGetOrInit_pure_equiv
    {α : Type} (init : Unit → α) (cell : OnceCell α)
    (hInv : ∀ v, cell.slot = some v → v = init ()) :
    (onceCellGetOrInit cell init).1 = init () ∧
    ∀ v, (onceCellGetOrInit cell init).2.slot = some v → v = init () := by
  cases cell with
  | mk slot =>
    cases slot with
    | none =>
      refine ⟨rfl, ?_⟩
      intro v hv
      simp [onceCellGetOrInit] at hv
      exact hv.symm
    | some v0 =>
      have hv0 : v0 = init () := hInv v0 rfl
      refine ⟨hv0, ?_⟩
      intro v hv
      simp [onceCellGetOrInit] at hv
      rw [← hv, hv0]

-- Theorem 13: Any sequence of `n` queries reading from a `PyOnceLock` cache starting empty
-- produces the exact same list of constructor handles as `n` uncached imports.
theorem onceCellEvalSeq_all_equal_uncached {α : Type} (init : Unit → α) (n : Nat) :
    onceCellEvalSeq init n { slot := none } = List.replicate n (init ()) := by
  have hGen : ∀ (k : Nat) (c : OnceCell α),
      (∀ v, c.slot = some v → v = init ()) →
      onceCellEvalSeq init k c = List.replicate k (init ()) := by
    intro k
    induction k with
    | zero =>
      intro c _
      rfl
    | succ m ih =>
      intro c hInv
      have hStep := onceCellGetOrInit_pure_equiv init c hInv
      simp only [onceCellEvalSeq, List.replicate_succ]
      rw [hStep.1, ih (onceCellGetOrInit c init).2 hStep.2]
  exact hGen n { slot := none } (by intro v hv; cases hv)

-- Theorem 14: For any model without timezone-sensitive fields (`modelHasTzSensitiveField fields = false`),
-- `computeModelWireMeta` is completely invariant across arbitrary `USE_TZ` / `TIME_ZONE` changes.
theorem computeModelWireMeta_tz_invariant_when_no_tz_fields
    (d : WireDialect) (tz1 tz2 : WireTzState) (fields : List WireFieldKind)
    (hNoTz : modelHasTzSensitiveField fields = false) :
    computeModelWireMeta d tz1 fields = computeModelWireMeta d tz2 fields := by
  induction fields with
  | nil => rfl
  | cons f fs ih =>
    simp only [modelHasTzSensitiveField, List.any_cons, Bool.or_eq_false_iff] at hNoTz
    rcases hNoTz with ⟨hf, hfs⟩
    have hFieldEq : selectFieldWireCoercion d tz1 f = selectFieldWireCoercion d tz2 f := by
      cases f with
      | primitive _ => rfl
      | uuid => rfl
      | date => rfl
      | datetime => simp [fieldKindIsTzSensitive] at hf
      | time => rfl
      | decimal _ _ => rfl
      | json _ => rfl
      | binary => rfl
      | customConverter => simp [fieldKindIsTzSensitive] at hf
    simp only [computeModelWireMeta, List.mapM_cons, hFieldEq]
    cases selectFieldWireCoercion d tz2 f with
    | none => rfl
    | some tag =>
      have hRest := ih hfs
      simp only [computeModelWireMeta] at hRest
      simp [hRest]

-- Theorem 15: Per-schema hybrid wire-metadata cache lookup always returns the exact uncached
-- `computeModelWireMeta` result and preserves the cache soundness invariant on every miss/hit.
theorem getOrComputeWireMeta_sound_and_preserves_invariant
    (cache : List WireCacheEntry)
    (alias : String) (d : WireDialect) (opsTag : Nat) (tz : WireTzState)
    (fields : List WireFieldKind)
    (hSound : WireCacheSound fields cache) :
    (getOrComputeWireMeta cache alias d opsTag tz fields).1 =
      computeModelWireMeta d tz fields ∧
    WireCacheSound fields (getOrComputeWireMeta cache alias d opsTag tz fields).2 := by
  unfold getOrComputeWireMeta
  cases hFind : cache.find? (fun e => e.key == makeHybridWireCacheKey alias d opsTag tz (modelHasTzSensitiveField fields)) with
  | none =>
    simp only [lookupWireCache, hFind, Option.map_none]
    refine ⟨trivial, ?_⟩
    intro e he alias' d' opsTag' tz' hKeyEq
    simp only [List.mem_cons] at he
    cases he with
    | inl hHead =>
      subst hHead
      simp only [makeHybridWireCacheKey] at hKeyEq
      cases hHasTz : modelHasTzSensitiveField fields with
      | false =>
        simp only [hHasTz, Bool.false_eq_true, ↓reduceIte, HybridWireCacheKey.mk.injEq] at hKeyEq
        rcases hKeyEq with ⟨_, hD, _, _⟩
        subst hD
        exact computeModelWireMeta_tz_invariant_when_no_tz_fields d tz tz' fields hHasTz
      | true =>
        simp only [hHasTz, ↓reduceIte, HybridWireCacheKey.mk.injEq, Option.some.injEq] at hKeyEq
        rcases hKeyEq with ⟨_, hD, _, hTzKey⟩
        subst hD
        have hEach : ∀ f ∈ fields, selectFieldWireCoercion d tz f = selectFieldWireCoercion d tz' f := by
          intro f _
          cases f with
          | datetime =>
            simp only [selectFieldWireCoercion, wireDateTimeCoercion]
            simp only [wireCacheKeyOf] at hTzKey
            cases hU1 : tz.useTz <;> cases hU2 : tz'.useTz <;> simp [hU1, hU2] at hTzKey
            · cases d <;> simp at hTzKey ⊢
              rw [hTzKey]
            · rcases hTzKey with ⟨hC, hA⟩
              rw [hC, hA]
          | primitive _ => rfl
          | uuid => rfl
          | date => rfl
          | time => rfl
          | decimal _ _ => rfl
          | json _ => rfl
          | binary => rfl
          | customConverter => rfl
        clear hSound hTzKey hFind hHasTz
        induction fields with
        | nil => rfl
        | cons f fs ih =>
          have hf := hEach f (by simp)
          have hfs := ih (fun x hx => hEach x (by simp [hx]))
          simp only [computeModelWireMeta, List.mapM_cons, hf]
          cases selectFieldWireCoercion d tz' f with
          | none => rfl
          | some _ =>
            simp only [computeModelWireMeta] at hfs
            simp [hfs]
    | inr hTail =>
      exact hSound e hTail alias' d' opsTag' tz' hKeyEq
  | some entry =>
    simp only [lookupWireCache, hFind, Option.map_some]
    have hMem : entry ∈ cache := List.mem_of_find?_eq_some hFind
    have hBeq := List.find?_some hFind
    simp only [beq_iff_eq] at hBeq
    exact ⟨hSound entry hMem alias d opsTag tz hBeq, hSound⟩

-- Theorem 16: Live `FieldSpec.has_standard_exact_lookup` agrees identically with full
-- `Field.get_lookup("exact") in STANDARD_EXACT_LOOKUPS` across all class-level and
-- instance-level lookup registrations (including transforms registered as `"exact"`).
theorem fastHasStandardExactLookup_eq_full
    (classExact instanceExact : Option LookupClassId) :
    fastHasStandardExactLookup classExact instanceExact =
      fullHasStandardExactLookup classExact instanceExact := by
  cases instanceExact with
  | some c =>
    cases c <;> rfl
  | none =>
    cases classExact with
    | none => rfl
    | some c => cases c <;> rfl

end Stochelo
