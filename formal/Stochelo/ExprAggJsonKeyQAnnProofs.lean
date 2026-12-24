import Stochelo.ExprAggJsonKeyQAnn

namespace Stochelo.ExprAggJsonKeyQAnn

open Stochelo

/-!
# Expression Aggregates & KeyTransform Proofs (`ExprAggJsonKeyQAnnProofs.lean`)

13 machine-checked theorems covering expression-argument aggregates, `KeyTransform`, and boolean `Q` annotations:
1. `acceptAggArg_rejects_nested`
2. `evalExprAggBag_filter_restricts`
3. `evalExprAggBag_default_coalesce`
4. `evalExprAggBag_sum_count_distinct_sound`
5. `evalExprAggBag_max_upper_bound`
6. `evalGroupByExprAgg_partition_sound`
7. `keyTransform_sqlite_pg_equiv`
8. `keyTextTransform_sqlite_pg_strings_bools_containers_missing_equiv`
9. `keyTransform_chaining_assoc`
10. `keyTransform_filter_null_vs_missing_and_exclude`
11. `qAnnotation_sqlite_pg_3vl_equiv`
12. `qAnnotation_filter_and_exclude_3vl_sound`
13. `values_annotate_alias_shadowing_sound`
-/

-- Theorem 1: Nested aggregates inside an aggregate argument (direct or wrapped) are
-- statically rejected, while aggregate-free scalar expressions are accepted.
theorem acceptAggArg_rejects_nested {RowT : Type} (e : AggArgExpr RowT) :
    (e.containsNestedAgg = true → acceptAggArg e = none) ∧
    (e.containsNestedAgg = false → acceptAggArg e = some e) := by
  constructor
  · intro h
    simp [acceptAggArg, h]
  · intro h
    simp [acceptAggArg, h]

-- Theorem 2: Filtered expression-argument aggregates equal unfiltered evaluation over
-- the predicate-filtered bag of rows.
theorem evalExprAggBag_filter_restricts {RowT : Type}
    (kind : ExprAggKind) (arg : RowT → Option Int)
    (pred : RowT → Bool) (defaultVal : Option Int) (rows : List RowT) :
    evalExprAggBag { kind := kind, arg := arg, rowFilter := some pred, defaultVal := defaultVal } rows =
    evalExprAggBag { kind := kind, arg := arg, rowFilter := none, defaultVal := defaultVal } (rows.filter pred) := by
  rfl

-- Theorem 3: `COALESCE(agg(f(row)), default)` returns `default` iff the raw aggregate is
-- `none`, preserves non-null results, and `Count` always yields `some _`.
theorem evalExprAggBag_default_coalesce {RowT : Type}
    (spec : ExprAggSpec RowT) (rows : List RowT) :
    (∀ d, spec.kind = .count d →
      ∃ n : Nat, evalExprAggBag spec rows = some (Int.ofNat n)) ∧
    (spec.kind ≠ .count false → spec.kind ≠ .count true →
      evalExprAggBag spec rows =
        match evalExprAggRaw spec.kind spec.arg (filterBag spec.rowFilter rows) with
        | some v => some v
        | none => spec.defaultVal) := by
  constructor
  · intro d hk
    cases d
    · exact ⟨(collectNonNull spec.arg (filterBag spec.rowFilter rows)).length, by simp [evalExprAggBag, hk, evalExprAggRaw]⟩
    · exact ⟨(dedupInts (collectNonNull spec.arg (filterBag spec.rowFilter rows))).length, by simp [evalExprAggBag, hk, evalExprAggRaw]⟩
  · intro hcf hct
    cases hk : spec.kind with
    | count d =>
      cases d
      · exact absurd hk hcf
      · exact absurd hk hct
    | sum _ => simp [evalExprAggBag, hk, applyAggDefault]; rfl
    | max => simp [evalExprAggBag, hk, applyAggDefault]; rfl
    | min => simp [evalExprAggBag, hk, applyAggDefault]; rfl

private theorem collectNonNull_none {RowT : Type} (arg : RowT → Option Int)
    (r : RowT) (rs : List RowT) (h : arg r = none) :
    collectNonNull arg (r :: rs) = collectNonNull arg rs := by
  simp [collectNonNull, h]

private theorem dedupInts_dup_head (x : Int) (xs : List Int) (h : x ∈ xs) :
    dedupInts (x :: xs) = dedupInts xs := by
  simp [dedupInts, h]

-- Theorem 4: `Sum(f(row), distinct=true)` and `Count(f(row), distinct=true)` ignore
-- `NULL` (`none`) rows and are invariant to duplicate values already present in the bag.
theorem evalExprAggBag_sum_count_distinct_sound {RowT : Type}
    (arg : RowT → Option Int) (r : RowT) (rs : List RowT) :
    (arg r = none →
      evalExprAggRaw (.sum true) arg (r :: rs) = evalExprAggRaw (.sum true) arg rs ∧
      evalExprAggRaw (.count true) arg (r :: rs) = evalExprAggRaw (.count true) arg rs) ∧
    (∀ v, arg r = some v → v ∈ collectNonNull arg rs →
      evalExprAggRaw (.sum true) arg (r :: rs) = evalExprAggRaw (.sum true) arg rs ∧
      evalExprAggRaw (.count true) arg (r :: rs) = evalExprAggRaw (.count true) arg rs) := by
  constructor
  · intro hNone
    simp [evalExprAggRaw, collectNonNull_none arg r rs hNone]
  · intro v hSome hMem
    simp [evalExprAggRaw, collectNonNull, hSome, dedupInts_dup_head v _ hMem]

private theorem maxInts_mem_and_ge :
    ∀ (xs : List Int) (m : Int), maxInts xs = some m →
      m ∈ xs ∧ ∀ x ∈ xs, x ≤ m
  | [], _, h => by simp [maxInts] at h
  | [a], m, h => by
    simp [maxInts] at h
    subst h
    exact ⟨by simp, fun x hx => by simp at hx; subst hx; exact Int.le_refl _⟩
  | a :: b :: rest, m, h => by
    simp only [maxInts] at h
    cases hTail : maxInts (b :: rest) with
    | none =>
      rw [hTail] at h
      simp at h
      have hne : maxInts (b :: rest) ≠ none := maxInts_nonempty (b :: rest) (by simp)
      exact absurd hTail hne
    | some mt =>
      rw [hTail] at h
      simp at h
      have ⟨hMemTail, hGeTail⟩ := maxInts_mem_and_ge (b :: rest) mt hTail
      by_cases hCmp : a ≥ mt
      · simp [hCmp] at h
        subst h
        refine ⟨by simp, ?_⟩
        intro x hx
        rcases List.mem_cons.mp hx with rfl | hxTail
        · exact Int.le_refl _
        · exact Int.le_trans (hGeTail x hxTail) hCmp
      · simp [hCmp] at h
        subst h
        refine ⟨List.mem_cons_of_mem a hMemTail, ?_⟩
        intro x hx
        rcases List.mem_cons.mp hx with rfl | hxTail
        · omega
        · exact hGeTail x hxTail
where
  maxInts_nonempty : ∀ (l : List Int), l ≠ [] → maxInts l ≠ none
    | [], h => absurd rfl h
    | [_], _ => by simp [maxInts]
    | a :: b :: cs, _ => by
      simp only [maxInts]
      cases hTail : maxInts (b :: cs) with
      | none => exact absurd hTail (maxInts_nonempty (b :: cs) (by simp))
      | some _ => simp

-- Theorem 5: Whenever `Max(f(row))` returns `some m`, `m` is attained by some non-null
-- `f(row)` in the filtered bag and upper-bounds every non-null `f(row)` in that bag.
theorem evalExprAggBag_max_upper_bound {RowT : Type}
    (arg : RowT → Option Int) (rowFilter : Option (RowT → Bool))
    (rows : List RowT) (m : Int)
    (hMax : evalExprAggBag { kind := .max, arg := arg, rowFilter := rowFilter, defaultVal := none } rows = some m) :
    m ∈ collectNonNull arg (filterBag rowFilter rows) ∧
    ∀ v ∈ collectNonNull arg (filterBag rowFilter rows), v ≤ m := by
  simp only [evalExprAggBag, evalExprAggRaw, applyAggDefault] at hMax
  cases hRaw : maxInts (collectNonNull arg (filterBag rowFilter rows)) with
  | none =>
    rw [hRaw] at hMax
    cases hMax
  | some m' =>
    rw [hRaw] at hMax
    simp at hMax
    subst hMax
    exact maxInts_mem_and_ge (collectNonNull arg (filterBag rowFilter rows)) m' hRaw

-- Theorem 6: Grouped evaluation maps `evalExprAggBag` per group bucket with exact key
-- preservation and length preservation (no cross-group leakage).
theorem evalGroupByExprAgg_partition_sound {KeyT RowT : Type}
    (spec : ExprAggSpec RowT) (groups : List (KeyT × List RowT)) :
    (evalGroupByExprAgg spec groups).length = groups.length ∧
    ∀ k bucket, (k, bucket) ∈ groups →
      (k, evalExprAggBag spec bucket) ∈ evalGroupByExprAgg spec groups := by
  constructor
  · simp [evalGroupByExprAgg]
  · intro k bucket hMem
    exact List.mem_map.mpr ⟨(k, bucket), hMem, rfl⟩

-- Theorem 7: `KeyTransform` SQLite (`CASE WHEN JSON_TYPE ... ELSE JSON_EXTRACT END`
-- + `JSONField.from_db_value`) and PostgreSQL (`->`/`#>` + `from_db_value`) agree
-- identically for ALL JSON values (strings, ints, bools, arrays, objects, JSON `null`),
-- missing keys, and SQL `NULL` columns.
theorem keyTransform_sqlite_pg_equiv (path : List JsonStep) (col : Option JsonVal) :
    evalKeyTransformSqlite path col = evalKeyTransformPg path col := by
  unfold evalKeyTransformSqlite evalSqliteRawExtract evalKeyTransformPg
  cases hRes : col.bind (evalJsonPath path) with
  | none => rfl
  | some v =>
    cases v with
    | jNull => rfl
    | jBool b => cases b <;> rfl
    | jInt _ => rfl
    | jStr _ => rfl
    | jArr _ => rfl
    | jObj _ => rfl

-- Theorem 8: `KeyTextTransform` SQLite and PostgreSQL agree identically on strings,
-- booleans, nested arrays, nested objects, missing keys, and SQL `NULL` columns;
-- and for JSON `null` / JSON integer values, their exact documented outputs match
-- Django 6.0.11 (`pyNone` vs `pyText "null"` and `pyText (toString n)` vs `pyInt n`).
theorem keyTextTransform_sqlite_pg_strings_bools_containers_missing_equiv
    (serialize : JsonVal → String) (path : List JsonStep) (col : Option JsonVal) :
    (col.bind (evalJsonPath path) = none →
      evalKeyTextSqlite serialize path col = evalKeyTextPg serialize path col) ∧
    (∀ s, col.bind (evalJsonPath path) = some (.jStr s) →
      evalKeyTextSqlite serialize path col = evalKeyTextPg serialize path col) ∧
    (∀ b, col.bind (evalJsonPath path) = some (.jBool b) →
      evalKeyTextSqlite serialize path col = evalKeyTextPg serialize path col) ∧
    (∀ xs, col.bind (evalJsonPath path) = some (.jArr xs) →
      evalKeyTextSqlite serialize path col = evalKeyTextPg serialize path col) ∧
    (∀ es, col.bind (evalJsonPath path) = some (.jObj es) →
      evalKeyTextSqlite serialize path col = evalKeyTextPg serialize path col) ∧
    (col.bind (evalJsonPath path) = some .jNull →
      evalKeyTextPg serialize path col = .pyNone ∧
      evalKeyTextSqlite serialize path col = .pyText "null") ∧
    (∀ n, col.bind (evalJsonPath path) = some (.jInt n) →
      evalKeyTextPg serialize path col = .pyText (toString n) ∧
      evalKeyTextSqlite serialize path col = .pyInt n) := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · intro h; simp [evalKeyTextSqlite, evalSqliteRawExtract, evalKeyTextPg, h]
  · intro s h; simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]
  · intro b h; cases b <;> simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]
  · intro xs h; simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]
  · intro es h; simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]
  · intro h; simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]
  · intro n h; simp [evalKeyTextSqlite, evalSqliteRawExtract, sqliteCaseExtractVal, evalKeyTextPg, jsonContainerText, h]

private theorem evalJsonPath_append (p1 p2 : List JsonStep) (v : JsonVal) :
    evalJsonPath (p1 ++ p2) v = (evalJsonPath p1 v).bind (evalJsonPath p2) := by
  induction p1 generalizing v with
  | nil => rfl
  | cons s rest ih =>
    simp only [List.cons_append, evalJsonPath]
    cases hStep : evalJsonStep s v with
    | none => rfl
    | some v' => exact ih v'

-- Theorem 9: Chained JSON path extraction (`KeyTransform(p2, KeyTransform(p1, col))`)
-- equals single-pass extraction along the concatenated path `p1 ++ p2`.
theorem keyTransform_chaining_assoc (p1 p2 : List JsonStep) (col : Option JsonVal) :
    col.bind (evalJsonPath (p1 ++ p2)) = (col.bind (evalJsonPath p1)).bind (evalJsonPath p2) := by
  cases col with
  | none => rfl
  | some v => exact evalJsonPath_append p1 p2 v

-- Theorem 10: On a `KeyTransform` alias (`guard_col_null = false`), `filter(alias=None)`
-- matches strictly JSON `null`, `filter(alias__isnull=True)` matches strictly missing keys
-- or SQL `NULL`, and `exclude(alias=target)` evaluates to `.u` (excluded) when missing/NULL.
theorem keyTransform_filter_null_vs_missing_and_exclude
    (path : List JsonStep) (target : JsonVal) (col : Option JsonVal) :
    (evalJsonPathExactNull path col = true ↔ col.bind (evalJsonPath path) = some .jNull) ∧
    (evalJsonPathIsNull path col = true ↔ col.bind (evalJsonPath path) = none) ∧
    (col.bind (evalJsonPath path) = none → evalKeyTransformExclude path target col = .u) ∧
    (∀ v, col.bind (evalJsonPath path) = some v →
      evalKeyTransformExclude path target col = TriBool.ofBool (!(jsonValEq v target))) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · unfold evalJsonPathExactNull
    cases col.bind (evalJsonPath path) with
    | none => simp
    | some v => cases v <;> simp
  · unfold evalJsonPathIsNull
    cases col.bind (evalJsonPath path) <;> simp
  · intro hNone
    simp [evalKeyTransformExclude, evalKeyTransformExact3vl, hNone, TriBool.not]
  · intro v hSome
    simp only [evalKeyTransformExclude, evalKeyTransformExact3vl, hSome]
    cases jsonValEq v target <;> rfl

-- Theorem 11: Boolean `Q(...)` annotation evaluation on SQLite (`BooleanField` coercion)
-- matches PostgreSQL native boolean 3VL evaluation identically across `.t`, `.f`, and `.u`,
-- including `OR` short-circuiting when one branch is `.t` and the other is `.u` (`NULL`).
theorem qAnnotation_sqlite_pg_3vl_equiv {EnvT : Type} (q q1 q2 : QPred EnvT) (env : EnvT) :
    evalQAnnSqlite q env = evalQAnnPg q env ∧
    (evalQPred3vl q1 env = .t → evalQPred3vl q2 env = .u →
      evalQAnnSqlite (.or q1 q2) env = some true ∧
      evalQAnnPg (.or q1 q2) env = some true) := by
  constructor
  · unfold evalQAnnSqlite evalQPredSqliteRaw evalQAnnPg sqliteBoolCoerce
    cases evalQPred3vl q env <;> rfl
  · intro h1 h2
    simp [evalQAnnSqlite, evalQPredSqliteRaw, evalQAnnPg, sqliteBoolCoerce,
      evalQPred3vl, h1, h2, TriBool.or]

-- Theorem 12: Filtering and excluding a `Q(...)` boolean annotation (`guard_lhs_null = false`)
-- matches exact SQL 3VL semantics: `filter(flag=True)` selects iff `.t`, `filter(flag=False)`
-- selects iff `.f`, `flag__isnull=True` selects iff `.u`, and `exclude(flag=True)` selects
-- iff `.f` (excluding `.u` / `NULL`).
theorem qAnnotation_filter_and_exclude_3vl_sound {EnvT : Type} (q : QPred EnvT) (env : EnvT) :
    (filterBoolAnnEq (evalQAnnPg q env) true = .t ↔ evalQPred3vl q env = .t) ∧
    (filterBoolAnnEq (evalQAnnPg q env) false = .t ↔ evalQPred3vl q env = .f) ∧
    (filterBoolAnnIsNull (evalQAnnPg q env) true = true ↔ evalQPred3vl q env = .u) ∧
    (excludeBoolAnnEq (evalQAnnPg q env) true = .t ↔ evalQPred3vl q env = .f) := by
  cases h : evalQPred3vl q env <;>
    simp [evalQAnnPg, filterBoolAnnEq, excludeBoolAnnEq, filterBoolAnnIsNull, h, TriBool.ofBool, TriBool.not]

-- Theorem 13: Alias-shadowed `.values(fields).annotate(col=Substr(col, start, len))`
-- has no conflict when `col ∉ fields`, resolves `Substr` on the concrete base column
-- `baseEnv col` before binding output key `col`, and leaves all projected base fields intact.
theorem values_annotate_alias_shadowing_sound
    (fields : List String) (col : String) (start len : Nat) (baseEnv : ColEnv)
    (hNotIn : col ∉ fields) :
    valuesHasConflict fields col = false ∧
    lookupProjected col
      (evalValuesAnnotate fields [{ alias := col, evalFromBase := fun e => evalSubstrOpt start len (e col) }] baseEnv)
      = some (evalSubstrOpt start len (baseEnv col)) ∧
    ∀ f ∈ fields,
      lookupProjected f
        (evalValuesAnnotate fields [{ alias := col, evalFromBase := fun e => evalSubstrOpt start len (e col) }] baseEnv)
        = some (baseEnv f) := by
  have hNoConflict : valuesHasConflict fields col = false := by
    simp [valuesHasConflict, hNotIn]
  have hLookupSkip : ∀ (fs : List String) (tail : List (String × Option String)),
      col ∉ fs →
      lookupProjected col (fs.map (fun f => (f, baseEnv f)) ++ tail) = lookupProjected col tail := by
    intro fs tail hNot
    induction fs with
    | nil => rfl
    | cons h t ih =>
      simp only [List.map_cons, List.cons_append, lookupProjected]
      have hNe : (h == col) = false := by
        cases hEq : (h == col) with
        | false => rfl
        | true =>
          have : h = col := beq_iff_eq.mp hEq
          exact absurd (by simp [this]) hNot
      simp [hNe]
      exact ih (fun hm => hNot (List.mem_cons_of_mem h hm))
  have hLookupIn : ∀ (fs : List String) (tail : List (String × Option String)) (f : String),
      f ∈ fs →
      lookupProjected f (fs.map (fun x => (x, baseEnv x)) ++ tail) = some (baseEnv f) := by
    intro fs tail f hf
    induction fs with
    | nil => cases hf
    | cons h t ih =>
      simp only [List.map_cons, List.cons_append, lookupProjected]
      cases hEq : (h == f) with
      | true =>
        have : h = f := beq_iff_eq.mp hEq
        subst this
        simp
      | false =>
        simp only [Bool.false_eq_true, ↓reduceIte]
        rcases List.mem_cons.mp hf with rfl | ht
        · simp at hEq
        · exact ih ht
  refine ⟨hNoConflict, ?_, ?_⟩
  · unfold evalValuesAnnotate
    rw [hLookupSkip fields _ hNotIn]
    simp [lookupProjected]
  · intro f hf
    unfold evalValuesAnnotate
    exact hLookupIn fields _ f hf

end Stochelo.ExprAggJsonKeyQAnn
