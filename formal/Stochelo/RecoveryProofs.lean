import Stochelo.Recovery

namespace Stochelo.Recovery

open Stochelo

/-!
# Query Recovery Machine-Checked Proofs (`RecoveryProofs.lean`)

20 machine-checked theorems covering query recovery and fallback invariants (complete proofs, standard Lean 4 axioms only):
1.  `initDjangoQuery_isClean`
2.  `withInitialAlias_preserves_isClean`
3.  `mutated_query_not_clean`
4.  `clean_query_compiles_eq_native_empty`
5.  `cloneWithRecovery_preserves_original_immutability`
6.  `cloneWithRecovery_attaches_plan_iff_recoverable`
7.  `collectUnrestrictedSR_zero_depth_empty`
8.  `collectUnrestrictedSR_skips_nullable_and_parent_link`
9.  `collectUnrestrictedSR_depth_bounds`
10. `collectUnrestrictedSR_parents_precede_children`
11. `collectUnrestrictedSR_eq_djangoGetRelatedSelections`
12. `makeJoinKey_injective_same_prefix`
13. `collectUnrestrictedSR_prefix_invariant`
14. `widenPgIntOid_idempotent_and_commutative`
15. `inferWireParamOid_int_bounds_and_tiers`
16. `inferWireParamOid_array_empty_and_i32_stay_unspecified`
17. `inferWireParamOid_array_with_i64_uses_int8_array`
18. `inferWireParamOid_array_heterogeneous_unspecified`
19. `shouldRetryUntypedPrepare_never_in_tx`
20. `resolvePreparedOid_retries_mismatch_outside_tx`
-/

-- Theorem 1: A fresh `sql.Query(model)` satisfies `isCleanDjangoQuery`.
theorem initDjangoQuery_isClean (table : String) :
    isCleanDjangoQuery (initDjangoQuery table) table = true := by
  simp [initDjangoQuery, isCleanDjangoQuery, isCleanAliasState]

-- Theorem 2: Populating the base-table alias via `get_initial_alias()` preserves cleanliness.
theorem withInitialAlias_preserves_isClean (table : String) :
    isCleanDjangoQuery (withInitialAlias (initDjangoQuery table)) table = true := by
  simp [initDjangoQuery, withInitialAlias, isCleanDjangoQuery, isCleanAliasState]

-- Theorem 3: Any semantic mutation on a fresh `sql.Query` is soundly rejected by `isCleanDjangoQuery`.
theorem mutated_query_not_clean (table : String) :
    let q := initDjangoQuery table
    isCleanDjangoQuery { q with hasWhere := true } table = false ∧
    isCleanDjangoQuery { q with whereNegated := true } table = false ∧
    isCleanDjangoQuery { q with hasAnnotations := true } table = false ∧
    isCleanDjangoQuery { q with hasFilteredRelations := true } table = false ∧
    isCleanDjangoQuery { q with aliasState := .joined } table = false ∧
    isCleanDjangoQuery { q with hasExtra := true } table = false ∧
    isCleanDjangoQuery { q with selectRelatedActive := true } table = false ∧
    isCleanDjangoQuery { q with hasDeferred := true } table = false ∧
    isCleanDjangoQuery { q with lowMark := 1 } table = false ∧
    isCleanDjangoQuery { q with highMark := some 5 } table = false ∧
    isCleanDjangoQuery { q with distinct := true } table = false ∧
    isCleanDjangoQuery { q with hasDistinctFields := true } table = false ∧
    isCleanDjangoQuery { q with hasCombinator := true } table = false ∧
    isCleanDjangoQuery { q with hasOrderBy := true } table = false ∧
    isCleanDjangoQuery { q with defaultOrdering := false } table = false ∧
    isCleanDjangoQuery { q with standardOrdering := false } table = false ∧
    isCleanDjangoQuery { q with defaultCols := false } table = false ∧
    isCleanDjangoQuery { q with hasGroupBy := true } table = false ∧
    isCleanDjangoQuery { q with selectForUpdate := true } table = false ∧
    isCleanDjangoQuery { q with hasValuesSelect := true } table = false ∧
    isCleanDjangoQuery { q with hasExplicitSelect := true } table = false ∧
    isCleanDjangoQuery { q with isEmptySet := true } table = false ∧
    isCleanDjangoQuery { q with hasExplain := true } table = false ∧
    isCleanDjangoQuery { q with filterSticky := true } table = false ∧
    isCleanDjangoQuery { q with hasCustomAttr := true } table = false := by
  simp [initDjangoQuery, isCleanDjangoQuery, isCleanAliasState]

-- Theorem 4: Any query accepted by `isCleanDjangoQuery` compiles identically to an empty native plan.
theorem clean_query_compiles_eq_native_empty
    (q : DjangoQueryState) (table : String)
    (hClean : isCleanDjangoQuery q table = true) :
    compileDjangoQuery q = compileNativeEmpty table := by
  have hTable : q.modelTable = table := by
    unfold isCleanDjangoQuery at hClean
    simp only [Bool.and_eq_true] at hClean
    exact beq_iff_eq.mp hClean.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1.1
  subst hTable
  simp [compileDjangoQuery, compileNativeEmpty, hClean]

-- Theorem 5: `cloneWithRecovery` never mutates the original `QuerySetState`.
theorem cloneWithRecovery_preserves_original_immutability (qs : QuerySetState) :
    (cloneWithRecovery qs).1 = qs := by
  unfold cloneWithRecovery
  split <;> rfl

-- Theorem 6: `cloneWithRecovery` attaches a native plan and clears `_query` on the clone
-- iff `canRecoverQuerySet qs = true`.
theorem cloneWithRecovery_attaches_plan_iff_recoverable (qs : QuerySetState) :
    (canRecoverQuerySet qs = true →
      (cloneWithRecovery qs).2.nativePlan = some qs.modelTable ∧
      (cloneWithRecovery qs).2.djangoQuery = none) ∧
    (canRecoverQuerySet qs = false →
      (cloneWithRecovery qs).2 = qs) := by
  constructor
  · intro h
    simp [cloneWithRecovery, h]
  · intro h
    simp [cloneWithRecovery, h]

-- Theorem 7: With `maxDepth = 0`, unrestricted `select_related()` emits no joins.
theorem collectUnrestrictedSR_zero_depth_empty (graph : ModelGraph) (root : String) :
    collectUnrestrictedSR graph root 0 = [] := by
  rfl

-- Theorem 8: Nullable FKs and MTI parent links are never eligible for unrestricted `select_related()`.
theorem collectUnrestrictedSR_skips_nullable_and_parent_link (fk : FkEdgeSpec) :
    (fk.nullable = true → eligibleUnrestrictedFk fk = false) ∧
    (fk.isParentLink = true → eligibleUnrestrictedFk fk = false) ∧
    (fk.nullable = false → fk.isParentLink = false → eligibleUnrestrictedFk fk = true) := by
  refine ⟨?_, ?_, ?_⟩
  · intro h; simp [eligibleUnrestrictedFk, h]
  · intro h; simp [eligibleUnrestrictedFk, h]
  · intro h1 h2; simp [eligibleUnrestrictedFk, h1, h2]

private theorem collectUnrestrictedSRAux_depth_bounds
    (graph : ModelGraph) (remaining : Nat) :
    ∀ (curModel : String) (prefixKey : Option String) (curDepth : Nat) (e : EmittedJoin),
      e ∈ collectUnrestrictedSRAux graph curModel prefixKey curDepth remaining →
      curDepth ≤ e.depth ∧ e.depth < curDepth + remaining := by
  induction remaining with
  | zero =>
    intro curModel prefixKey curDepth e hMem
    simp [collectUnrestrictedSRAux] at hMem
  | succ rem ih =>
    intro curModel prefixKey curDepth e hMem
    simp only [collectUnrestrictedSRAux, List.mem_flatMap] at hMem
    rcases hMem with ⟨fk, _, hIn⟩
    by_cases hElig : eligibleUnrestrictedFk fk = true
    · simp only [hElig, ↓reduceIte, List.mem_cons] at hIn
      rcases hIn with rfl | hSub
      · simp only
        omega
      · have hBounds := ih fk.targetModel (some (makeJoinKey prefixKey fk.fkName)) (curDepth + 1) e hSub
        omega
    · simp [hElig] at hIn

-- Theorem 9: Every join emitted by `collectUnrestrictedSR` has depth within `[1, maxDepth]`.
theorem collectUnrestrictedSR_depth_bounds
    (graph : ModelGraph) (root : String) (maxDepth : Nat) (e : EmittedJoin)
    (hMem : e ∈ collectUnrestrictedSR graph root maxDepth) :
    1 ≤ e.depth ∧ e.depth ≤ maxDepth := by
  have h := collectUnrestrictedSRAux_depth_bounds graph maxDepth root none 1 e hMem
  omega

private theorem parentsPreceding_mono
    (seen1 seen2 : List String) (es : List EmittedJoin)
    (hSub : ∀ x, x ∈ seen1 → x ∈ seen2)
    (hPre : parentsPreceding seen1 es) :
    parentsPreceding seen2 es := by
  induction es generalizing seen1 seen2 with
  | nil => trivial
  | cons e rest ih =>
    rcases hPre with ⟨hHead, hTail⟩
    constructor
    · cases hP : e.parentJoinKey with
      | none => trivial
      | some p =>
        rw [hP] at hHead
        exact hSub p hHead
    · apply ih (e.joinKey :: seen1) (e.joinKey :: seen2)
      · intro x hx
        simp only [List.mem_cons] at hx ⊢
        rcases hx with rfl | hx'
        · exact Or.inl rfl
        · exact Or.inr (hSub x hx')
      · exact hTail

private theorem parentsPreceding_append
    (seen : List String) (es1 es2 : List EmittedJoin)
    (h1 : parentsPreceding seen es1)
    (h2 : parentsPreceding seen es2) :
    parentsPreceding seen (es1 ++ es2) := by
  induction es1 generalizing seen with
  | nil => simpa using h2
  | cons e rest ih =>
    rcases h1 with ⟨hHead, hTail⟩
    refine ⟨hHead, ?_⟩
    apply ih (e.joinKey :: seen) hTail
    exact parentsPreceding_mono seen (e.joinKey :: seen) es2 (fun _ hx => List.mem_cons_of_mem _ hx) h2

private theorem parentsPreceding_flatMap
    {α : Type} (f : α → List EmittedJoin) (seen : List String) (xs : List α)
    (hAll : ∀ x ∈ xs, parentsPreceding seen (f x)) :
    parentsPreceding seen (xs.flatMap f) := by
  induction xs with
  | nil => trivial
  | cons x rest ih =>
    simp only [List.flatMap_cons]
    exact parentsPreceding_append seen (f x) (rest.flatMap f)
      (hAll x (List.mem_cons_self ..))
      (ih fun y hy => hAll y (List.mem_cons_of_mem _ hy))

private theorem collectUnrestrictedSRAux_parents_precede
    (graph : ModelGraph) (remaining : Nat) :
    ∀ (curModel : String) (prefixKey : Option String) (curDepth : Nat) (seen : List String),
      (match prefixKey with | none => True | some p => p ∈ seen) →
      parentsPreceding seen (collectUnrestrictedSRAux graph curModel prefixKey curDepth remaining) := by
  induction remaining with
  | zero =>
    intro _ _ _ _ _
    trivial
  | succ rem ih =>
    intro curModel prefixKey curDepth seen hPrefix
    unfold collectUnrestrictedSRAux
    apply parentsPreceding_flatMap
    intro fk _
    by_cases hElig : eligibleUnrestrictedFk fk = true
    · simp only [hElig, ↓reduceIte]
      refine ⟨hPrefix, ?_⟩
      apply ih fk.targetModel (some (makeJoinKey prefixKey fk.fkName)) (curDepth + 1)
        (makeJoinKey prefixKey fk.fkName :: seen)
      exact List.mem_cons_self ..
    · simp [hElig]
      trivial

-- Theorem 10: Every emitted child join edge is strictly preceded by its parent join edge
-- in DFS pre-order, guaranteeing hydration parent indices are always populated.
theorem collectUnrestrictedSR_parents_precede_children
    (graph : ModelGraph) (root : String) (maxDepth : Nat) :
    parentsPreceding [] (collectUnrestrictedSR graph root maxDepth) := by
  exact collectUnrestrictedSRAux_parents_precede graph maxDepth root none 1 [] trivial

private theorem collectUnrestrictedSRAux_eq_flatten_tree
    (graph : ModelGraph) (remaining : Nat) :
    ∀ (curModel : String) (prefixKey : Option String) (curDepth : Nat),
      collectUnrestrictedSRAux graph curModel prefixKey curDepth remaining =
        flattenRelForest (buildDjangoRelTreeAux graph curModel prefixKey curDepth remaining) := by
  induction remaining with
  | zero =>
    intro _ _ _
    rfl
  | succ rem ih =>
    intro curModel prefixKey curDepth
    unfold collectUnrestrictedSRAux buildDjangoRelTreeAux flattenRelForest
    rw [List.flatMap_assoc]
    congr 1
    funext fk
    by_cases hElig : eligibleUnrestrictedFk fk = true
    · simp only [hElig, ↓reduceIte, List.flatMap_cons, List.flatMap_nil, List.append_nil, flattenRelTree]
      congr 1
      exact ih fk.targetModel (some (makeJoinKey prefixKey fk.fkName)) (curDepth + 1)
    · simp [hElig]

-- Theorem 11: `collectUnrestrictedSR` produces the exact same join list as flattening
-- Django 6.0.11's recursive `SQLCompiler.get_related_selections` tree.
theorem collectUnrestrictedSR_eq_djangoGetRelatedSelections
    (graph : ModelGraph) (root : String) (maxDepth : Nat) :
    collectUnrestrictedSR graph root maxDepth =
      djangoGetRelatedSelections graph root maxDepth := by
  exact collectUnrestrictedSRAux_eq_flatten_tree graph maxDepth root none 1

-- Theorem 12: Distinct FK names under the same parent prefix always produce distinct join keys.
theorem makeJoinKey_injective_same_prefix (p : Option String) (a b : String)
    (hEq : makeJoinKey p a = makeJoinKey p b) :
    a = b := by
  cases p with
  | none => simpa [makeJoinKey] using hEq
  | some pref =>
    simp only [makeJoinKey] at hEq
    have hData := congrArg String.toList hEq
    simp only [String.toList_append] at hData
    have hTail := List.append_cancel_left hData
    exact String.ext_iff.mpr hTail

private theorem collectUnrestrictedSRAux_prefix_parent_nonnone
    (graph : ModelGraph) (remaining : Nat) :
    ∀ (curModel : String) (p : String) (curDepth : Nat) (e : EmittedJoin),
      e ∈ collectUnrestrictedSRAux graph curModel (some p) curDepth remaining →
      e.parentJoinKey.isSome = true := by
  induction remaining with
  | zero =>
    intro _ _ _ _ h
    simp [collectUnrestrictedSRAux] at h
  | succ rem ih =>
    intro curModel p curDepth e h
    simp only [collectUnrestrictedSRAux, List.mem_flatMap] at h
    rcases h with ⟨fk, _, hIn⟩
    by_cases hElig : eligibleUnrestrictedFk fk = true
    · simp only [hElig, ↓reduceIte, List.mem_cons] at hIn
      rcases hIn with rfl | hSub
      · rfl
      · exact ih fk.targetModel (makeJoinKey (some p) fk.fkName) (curDepth + 1) e hSub
    · simp [hElig] at hIn

-- Theorem 13: Every join emitted below depth 1 carries a `some` parent join key.
theorem collectUnrestrictedSR_prefix_invariant
    (graph : ModelGraph) (curModel p : String) (curDepth remaining : Nat) (e : EmittedJoin)
    (hMem : e ∈ collectUnrestrictedSRAux graph curModel (some p) curDepth remaining) :
    e.parentJoinKey.isSome = true :=
  collectUnrestrictedSRAux_prefix_parent_nonnone graph remaining curModel p curDepth e hMem

-- Theorem 14: Integer OID widening is idempotent on integer OIDs and commutative everywhere.
theorem widenPgIntOid_idempotent_and_commutative (a b : Nat) :
    widenPgIntOid a b = widenPgIntOid b a ∧
    (isNumericPgOid a = true → widenPgIntOid a a = some a) := by
  constructor
  · unfold widenPgIntOid
    cases ha : pgIntOidRank a with
    | none =>
      cases hb : pgIntOidRank b <;> rfl
    | some ra =>
      cases hb : pgIntOidRank b with
      | none => rfl
      | some rb =>
        simp [Nat.max_comm]
  · intro hNum
    unfold isNumericPgOid oidInt2 oidInt4 oidInt8 oidNumeric at hNum
    simp only [Bool.or_eq_true, beq_iff_eq] at hNum
    rcases hNum with ((rfl | rfl) | rfl) | rfl <;> decide

-- Theorem 15: Wire scalar integer OID inference assigns `INT2`, `INT4`, `INT8` tiers accurately
-- and maps `str`/`null` to unspecified `0`.
theorem inferWireParamOid_int_bounds_and_tiers :
    inferWireParamOid .null = oidUnspecified ∧
    inferWireParamOid .str = oidUnspecified ∧
    inferWireParamOid (.int 1) = oidInt2 ∧
    inferWireParamOid (.int 100000) = oidInt4 ∧
    inferWireParamOid (.int 5000000000) = oidInt8 ∧
    inferWireParamOid .uuid = oidUuid ∧
    inferWireParamOid .jsonb = oidJsonb := by
  decide

private theorem arrayNeedsInt8Oid_false_when_all_i32
    (elems : List WireParamSpec)
    (hAll : ∀ e ∈ elems, e = .null ∨ ∃ n, e = .int n ∧ fitsInt32 n = true) :
    ∀ hasInt, arrayNeedsInt8Oid elems hasInt false = false := by
  induction elems with
  | nil =>
    intro hasInt
    simp [arrayNeedsInt8Oid]
  | cons x rest ih =>
    intro hasInt
    have hx := hAll x (List.mem_cons_self ..)
    have hRest : ∀ e ∈ rest, e = .null ∨ ∃ n, e = .int n ∧ fitsInt32 n = true :=
      fun e he => hAll e (List.mem_cons_of_mem _ he)
    rcases hx with rfl | ⟨n, rfl, hFit⟩
    · exact ih hRest hasInt
    · simp [arrayNeedsInt8Oid, hFit]
      exact ih hRest true

-- Theorem 16: Empty arrays and integer arrays whose elements all fit in `int4` stay unspecified (`0`),
-- preserving PostgreSQL contextual resolution for `smallint[]`, `integer[]`, and `bigint[]` operators.
theorem inferWireParamOid_array_empty_and_i32_stay_unspecified
    (elems : List WireParamSpec)
    (hAll : ∀ e ∈ elems, e = .null ∨ ∃ n, e = .int n ∧ fitsInt32 n = true) :
    inferWireParamOid (.array elems) = oidUnspecified := by
  have hFalse := arrayNeedsInt8Oid_false_when_all_i32 elems hAll false
  simp [inferWireParamOid, hFalse]

private theorem arrayNeedsInt8Oid_true_when_needs_int8
    (elems : List WireParamSpec)
    (hAllIntOrNull : ∀ e ∈ elems, e = .null ∨ ∃ n, e = .int n) :
    arrayNeedsInt8Oid elems true true = true := by
  induction elems with
  | nil => rfl
  | cons x rest ih =>
    have hx := hAllIntOrNull x (List.mem_cons_self ..)
    have hRest : ∀ e ∈ rest, e = .null ∨ ∃ n, e = .int n :=
      fun e he => hAllIntOrNull e (List.mem_cons_of_mem _ he)
    rcases hx with rfl | ⟨n, rfl⟩
    · exact ih hRest
    · simp [arrayNeedsInt8Oid]
      exact ih hRest

private theorem arrayNeedsInt8Oid_true_when_has_wide_int
    (elems : List WireParamSpec)
    (hAllIntOrNull : ∀ e ∈ elems, e = .null ∨ ∃ n, e = .int n)
    (hWide : ∃ n, WireParamSpec.int n ∈ elems ∧ fitsInt32 n = false) :
    ∀ hasInt needsInt8, arrayNeedsInt8Oid elems hasInt needsInt8 = true := by
  induction elems with
  | nil =>
    rcases hWide with ⟨_, hMem, _⟩
    cases hMem
  | cons x rest ih =>
    intro hasInt needsInt8
    have hx := hAllIntOrNull x (List.mem_cons_self ..)
    have hRestAll : ∀ e ∈ rest, e = .null ∨ ∃ n, e = .int n :=
      fun e he => hAllIntOrNull e (List.mem_cons_of_mem _ he)
    rcases hWide with ⟨w, hWMem, hWFalse⟩
    simp only [List.mem_cons] at hWMem
    rcases hWMem with hEq | hInRest
    · subst hEq
      simp only [arrayNeedsInt8Oid, hWFalse, Bool.not_false, Bool.or_true]
      exact arrayNeedsInt8Oid_true_when_needs_int8 rest hRestAll
    · rcases hx with rfl | ⟨n, rfl⟩
      · exact ih hRestAll ⟨w, hInRest, hWFalse⟩ hasInt needsInt8
      · simp only [arrayNeedsInt8Oid]
        exact ih hRestAll ⟨w, hInRest, hWFalse⟩ true (needsInt8 || !fitsInt32 n)

-- Theorem 17: Any homogeneous integer/null array containing an integer outside `int4` bounds
-- infers `INT8_ARRAY` (`1016`), preventing `i32` overflow on `int4 = ANY($1)`.
theorem inferWireParamOid_array_with_i64_uses_int8_array
    (elems : List WireParamSpec)
    (hAllIntOrNull : ∀ e ∈ elems, e = .null ∨ ∃ n, e = .int n)
    (hWide : ∃ n, WireParamSpec.int n ∈ elems ∧ fitsInt32 n = false) :
    inferWireParamOid (.array elems) = oidInt8Array := by
  have hTrue := arrayNeedsInt8Oid_true_when_has_wide_int elems hAllIntOrNull hWide false false
  simp [inferWireParamOid, hTrue]

-- Theorem 18: Heterogeneous arrays (mixing integers with strings or UUIDs) fall back to unspecified (`0`).
theorem inferWireParamOid_array_heterogeneous_unspecified (n : Int) :
    inferWireParamOid (.array [.int n, .str]) = oidUnspecified ∧
    inferWireParamOid (.array [.int n, .uuid]) = oidUnspecified := by
  simp [inferWireParamOid, arrayNeedsInt8Oid]

-- Theorem 19: Inside an open PostgreSQL transaction (`inTx = true`), untyped prepare retry
-- is strictly disabled so a speculative failed `Parse` can never abort the transaction (`25P02`).
theorem shouldRetryUntypedPrepare_never_in_tx
    (allowUntypedRetry hasExplicitHints : Bool) (sqlstate : String) :
    shouldRetryUntypedPrepare allowUntypedRetry true hasExplicitHints sqlstate = false := by
  simp [shouldRetryUntypedPrepare]

-- Theorem 20: Outside a transaction with `allowUntypedRetry = true` and explicit parameter hints,
-- a `42883` (`undefined_function`) or `42804` (`datatype_mismatch`) prepare failure retries
-- untyped and resolves to the schema column OID; unrelated SQLSTATEs preserve the error.
theorem resolvePreparedOid_retries_mismatch_outside_tx
    (hintOid schemaOid : Nat)
    (hHint : hintOid ≠ oidUnspecified) :
    resolvePreparedOid hintOid schemaOid false "42883" true false = .untypedOk schemaOid ∧
    resolvePreparedOid hintOid schemaOid false "42804" true false = .untypedOk schemaOid ∧
    resolvePreparedOid hintOid schemaOid false "42P01" true false = .err "42P01" ∧
    resolvePreparedOid hintOid schemaOid false "42883" true true = .err "42883" := by
  have hNe : (hintOid != oidUnspecified) = true := bne_iff_ne.mpr hHint
  simp [resolvePreparedOid, shouldRetryUntypedPrepare, isPrepareTypeMismatchCode, hNe]

end Stochelo.Recovery
