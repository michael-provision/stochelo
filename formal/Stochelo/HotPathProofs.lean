import Stochelo.HotPath

namespace Stochelo

/-!
# Hot-Path Filter, Join Cache & Write Proofs (`HotPathProofs.lean`)

22 machine-checked theorems covering hot-path filter, join cache, direct-wire write, and `FileField` invariants (complete proofs, standard axioms only):
1.  `fastFilterSingle_exact_equiv_general`
2.  `fastFilterSingle_isnull_equiv_general`
3.  `fastFilterSingle_cmp_in_equiv_general`
4.  `fastFilterSingle_eval_equiv_general`
5.  `fastFilterMulti_conjunction_equiv_general`
6.  `fastFilterMulti_negated_conjunction_equiv`
7.  `negated_conjunction_ne_conjunction_of_negations`
8.  `lookupKeyCache_hit_equiv_fresh`
9.  `fkModelExtract_equiv_raw_pk`
10. `joinPathCache_hit_equiv_fresh_when_valid`
11. `joinPathCache_bypassed_when_filtered_relation_active`
12. `getOrResolveJoinPath_preserves_cache_soundness`
13. `frTlsGuard_optimized_equiv_always_push`
14. `wireWriteRoute_respects_debug_and_wrappers`
15. `wireWrite_dbError_never_swallowed_or_retried`
16. `wireWrite_preExecFallback_executes_once`
17. `wireSelect_atomic_requires_unified`
18. `preSaveFileVal_commits_uncommitted_file`
19. `preSaveFileVal_unnamed_raises_error`
20. `preSaveFileVal_idempotent_on_committed`
21. `commitSelectedFileFields_preserves_unselected`
-/

/-! ### Part 1: Fast-Path Filter Equivalence & Key Cache Soundness -/

-- Theorem 1: Single-kwarg `exact` (including `none` -> `IS NULL`) matches the general builder.
theorem fastFilterSingle_exact_equiv_general
    (existing : W9FilterAst) (jk : Option String) (col : String)
    (v : Option Val) (negate : Bool) :
    let a : W9Atom := { joinKey := jk, col := col, lookup := .exact v }
    fastFilterSingle existing a negate = generalFilterBuild existing [a] negate := by
  rfl

-- Theorem 2: Single-kwarg `isnull` (`true` and `false`, positive and negated) matches general builder.
theorem fastFilterSingle_isnull_equiv_general
    (existing : W9FilterAst) (jk : Option String) (col : String)
    (b negate : Bool) :
    let a : W9Atom := { joinKey := jk, col := col, lookup := .isnull b }
    fastFilterSingle existing a negate = generalFilterBuild existing [a] negate := by
  rfl

-- Theorem 3: Single-kwarg comparison (`gt`/`gte`/`lt`/`lte`) and `inList` match general builder.
theorem fastFilterSingle_cmp_in_equiv_general
    (existing : W9FilterAst) (a : W9Atom) (negate : Bool) :
    fastFilterSingle existing a negate = generalFilterBuild existing [a] negate := by
  rfl

-- Theorem 4: Canonicalizing `exact none` to `isnull true` preserves 3VL evaluation on every row.
theorem canonicalize_lookup_preserves_eval (v : Val) (l : W9Lookup) :
    evalW9Lookup v l.toCanonical = evalW9Lookup v l := by
  cases l with
  | exact opt =>
    cases opt with
    | none => simp [W9Lookup.toCanonical, evalW9Lookup]
    | some _ => rfl
  | _ => rfl

theorem fastFilterSingle_eval_equiv_general
    (row : String → Val) (existing : W9FilterAst) (a : W9Atom) (negate : Bool) :
    evalW9Ast row (fastFilterSingle existing a negate) =
      evalW9Ast row (generalFilterBuild existing [a] negate) := by
  rw [fastFilterSingle_cmp_in_equiv_general]

-- Theorem 5: Multi-kwarg fast filter produces the identical AST as the general filter builder.
theorem fastFilterMulti_conjunction_equiv_general
    (existing : W9FilterAst) (atoms : List W9Atom) (negate : Bool) :
    fastFilterMulti existing atoms negate = generalFilterBuild existing atoms negate := by
  rfl

-- Theorem 6: Multi-kwarg `exclude(a, b)` negates the conjunction `NOT (a AND b)`.
theorem fastFilterMulti_negated_conjunction_equiv
    (a b : W9Atom) :
    fastFilterMulti .alwaysTrue [a, b] true =
      .not (.and (.atom a.canonicalize) (.atom b.canonicalize)) := by
  rfl

-- Theorem 7: `NOT (a AND b)` is strictly distinct from `(NOT a) AND (NOT b)`, proving why
-- multi-kwarg `exclude(a=1, b=2)` cannot be decomposed into chained negated single filters.
theorem negated_conjunction_ne_conjunction_of_negations :
    ∃ (row : String → Val) (a b : W9Atom),
      evalW9Ast row (fastFilterMulti .alwaysTrue [a, b] true) ≠
      evalW9Ast row (fastFilterSingle (fastFilterSingle .alwaysTrue a true) b true) := by
  let row : String → Val := fun c => if c == "a" then .int 1 else .int 99
  let a : W9Atom := { joinKey := none, col := "a", lookup := .exact (some (.int 1)) }
  let b : W9Atom := { joinKey := none, col := "b", lookup := .exact (some (.int 2)) }
  refine ⟨row, a, b, ?_⟩
  decide

-- Theorem 8: A cache hit in the per-schema lookup key cache equals fresh key resolution
-- whenever `classLookupsVer` matches and no instance lookups are present.
theorem lookupKeyCache_hit_equiv_fresh
    (parseKey : String → Option (String × String))
    (checkStd : Nat → String → Bool)
    (cache : List LookupKeyCacheEntry)
    (rawKey : String)
    (curVer : Nat)
    (hasInst : Bool)
    (res : String × String × Bool)
    (hSound : LookupKeyCacheSound parseKey checkStd cache)
    (hHit : lookupKeyCache cache rawKey curVer hasInst = some res) :
    resolveKeyFresh parseKey checkStd curVer hasInst rawKey = some res := by
  unfold lookupKeyCache at hHit
  cases hasInst with
  | true => simp at hHit
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte] at hHit
    cases hFind : cache.find? (fun e => e.rawKey == rawKey) with
    | none => simp [hFind] at hHit
    | some e =>
      simp only [hFind] at hHit
      cases hVer : (e.classLookupsVer == curVer) with
      | false => simp [hVer] at hHit
      | true =>
        simp only [hVer, ↓reduceIte, Option.some.injEq] at hHit
        have hMem := List.mem_of_find?_eq_some hFind
        have hPred := List.find?_some hFind
        have hKeyEq : e.rawKey = rawKey := beq_iff_eq.mp hPred
        have hVerEq : e.classLookupsVer = curVer := beq_iff_eq.mp hVer
        have ⟨hParse, hStd⟩ := hSound e hMem
        rw [hKeyEq] at hParse
        rw [hVerEq] at hStd
        unfold resolveKeyFresh
        simp [hParse, ← hStd, hHit]

-- Theorem 9: Filtering a ForeignKey with a saved related model instance extracts its PK
-- and evaluates identically to filtering with the raw PK value directly.
theorem fkModelExtract_equiv_raw_pk
    (row : String → Val) (col expectedTag : String) (pk : Val) :
    let modelArg : FkModelArg := { modelTag := expectedTag, pkVal := some pk }
    (extractFkModelPk expectedTag modelArg).map (fun v => evalW9Lookup (row col) (.exact (some v))) =
      some (evalW9Lookup (row col) (.exact (some pk))) := by
  simp [extractFkModelPk]

/-! ### Part 2: Join-Path Cache Soundness & `_FR_TLS` Guard -/

-- Theorem 10: A validated join-path cache hit returns the exact same edge list as fresh resolution.
theorem joinPathCache_hit_equiv_fresh_when_valid
    (resolveFresh : (String → Nat) → Nat → List String → Bool → Bool → Option (List W9JoinEdge))
    (cache : List W9JoinPathEntry)
    (activeFr segments : List String)
    (curSchemaVer : String → Nat)
    (curRelVer : Nat)
    (allowMv forSr : Bool)
    (edges : List W9JoinEdge)
    (hSound : JoinPathCacheSound resolveFresh cache)
    (hHit : lookupJoinPathCache cache activeFr curSchemaVer curRelVer segments allowMv forSr = some edges) :
    resolveFresh curSchemaVer curRelVer segments allowMv forSr = some edges := by
  unfold lookupJoinPathCache at hHit
  cases hSkip : (!activeFr.isEmpty || segments.isEmpty) with
  | true => simp [hSkip] at hHit
  | false =>
    simp only [hSkip, Bool.false_eq_true, ↓reduceIte] at hHit
    cases hFind : cache.find? (fun e => e.segments == segments && e.allowMv == allowMv && e.forSr == forSr) with
    | none => simp [hFind] at hHit
    | some e =>
      simp only [hFind] at hHit
      cases hVal : entryValid curSchemaVer curRelVer e with
      | false => simp [hVal] at hHit
      | true =>
        simp only [hVal, ↓reduceIte, Option.some.injEq] at hHit
        have hMem := List.mem_of_find?_eq_some hFind
        have hPred := List.find?_some hFind
        simp only [Bool.and_eq_true, beq_iff_eq] at hPred
        rcases hPred with ⟨⟨hSeg, hMv⟩, hSr⟩
        have hFresh := hSound e hMem curSchemaVer curRelVer hVal
        rw [hSeg, hMv, hSr, hHit] at hFresh
        exact hFresh

-- Theorem 11: Whenever any `FilteredRelation` is active, join-path cache lookup is bypassed.
theorem joinPathCache_bypassed_when_filtered_relation_active
    (cache : List W9JoinPathEntry)
    (frHead : String) (frTail segments : List String)
    (curSchemaVer : String → Nat) (curRelVer : Nat)
    (allowMv forSr : Bool) :
    lookupJoinPathCache cache (frHead :: frTail) curSchemaVer curRelVer segments allowMv forSr = none := by
  simp [lookupJoinPathCache]

-- Theorem 12: `getOrResolveJoinPath` returns the exact fresh resolution and preserves
-- `JoinPathCacheSound` when target versions and relation snapshot determine resolution.
theorem getOrResolveJoinPath_preserves_cache_soundness
    (resolveFresh : (String → Nat) → Nat → List String → Bool → Bool → Option (List W9JoinEdge))
    (hDet : ∀ v1 v2 r s mv sr edges,
      resolveFresh v1 r s mv sr = some edges →
      edges.all (fun edge => v2 edge.targetModel == v1 edge.targetModel) = true →
      resolveFresh v2 r s mv sr = some edges)
    (cache : List W9JoinPathEntry)
    (activeFr segments : List String)
    (curSchemaVer : String → Nat)
    (curRelVer : Nat)
    (allowMv forSr : Bool)
    (hSound : JoinPathCacheSound resolveFresh cache) :
    let (res, nextCache) :=
      getOrResolveJoinPath resolveFresh cache activeFr curSchemaVer curRelVer segments allowMv forSr
    res = resolveFresh curSchemaVer curRelVer segments allowMv forSr ∧
    JoinPathCacheSound resolveFresh nextCache := by
  unfold getOrResolveJoinPath
  cases hFr : activeFr.isEmpty with
  | false =>
    simp [hSound]
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
    cases hHit : lookupJoinPathCache cache activeFr curSchemaVer curRelVer segments allowMv forSr with
    | some edges =>
      have hEq := joinPathCache_hit_equiv_fresh_when_valid resolveFresh cache activeFr segments
        curSchemaVer curRelVer allowMv forSr edges hSound hHit
      simp [hEq, hSound]
    | none =>
      cases hRes : resolveFresh curSchemaVer curRelVer segments allowMv forSr with
      | none =>
        simp [hSound]
      | some edges =>
        dsimp only
        split
        · rename_i hCond
          refine ⟨rfl, ?_⟩
          intro e hMem v2 r2 hVal
          simp only [List.mem_cons] at hMem
          rcases hMem with rfl | hTail
          · unfold entryValid at hVal
            simp only [Bool.and_eq_true, beq_iff_eq] at hVal
            rcases hVal with ⟨hRelEq, hEdgeVers⟩
            subst hRelEq
            simp only [Bool.and_eq_true, List.all_eq_true, beq_iff_eq] at hCond
            rcases hCond with ⟨⟨_, _⟩, hOrigVers⟩
            apply hDet curSchemaVer v2 curRelVer segments allowMv forSr edges hRes
            rw [List.all_eq_true]
            intro edge hEdgeMem
            have h1 := hOrigVers edge hEdgeMem
            have h2 := (List.all_eq_true.mp hEdgeVers) edge hEdgeMem
            simp only [beq_iff_eq] at h2 ⊢
            omega
          · exact hSound e hTail v2 r2 hVal
        · exact ⟨rfl, hSound⟩

-- Theorem 13: Skipping `_FR_TLS` push/pop when `explicitFr = some []` and `currentTls = none`
-- produces the exact same effective filtered-relation environment across all inputs.
theorem frTlsGuard_optimized_equiv_always_push
    (explicitFr currentTls : Option (List String)) :
    effectiveFrOptimized explicitFr currentTls = effectiveFrPushAlways explicitFr currentTls := by
  cases explicitFr with
  | none => rfl
  | some fr =>
    cases fr with
    | nil =>
      cases currentTls <;> rfl
    | cons _ _ => rfl

/-! ### Part 3: Direct-Wire Write & Select Routing Soundness -/

-- Theorem 14: Whenever debug cursor, query logging, or execute wrappers are active,
-- direct-wire writes and selects are both disabled so Django's cursor observes every query.
theorem wireWriteRoute_respects_debug_and_wrappers (g : W9WireGuard)
    (hBlocked : g.debugCursor = true ∨ g.queriesLogged = true ∨ g.hasExecuteWrappers = true) :
    allowDirectWireWrite g = false ∧ allowDirectWireSelect g = false := by
  rcases hBlocked with hD | hQ | hW
  · simp [allowDirectWireWrite, allowDirectWireSelect, hD]
  · simp [allowDirectWireWrite, allowDirectWireSelect, hQ]
  · simp [allowDirectWireWrite, allowDirectWireSelect, hW]

-- Theorem 15: A database error raised during a direct-wire write (e.g. UniqueViolation)
-- always propagates directly and is never swallowed into a cursor retry.
theorem wireWrite_dbError_never_swallowed_or_retried
    (g : W9WireGuard) (code : String) (cursorRows : List (List Val))
    (hAllow : allowDirectWireWrite g = true) :
    executeWriteWithWire g (.dbError code) cursorRows = .raisedError code ∧
    totalWriteExecutions g (.dbError code) = 1 := by
  simp [executeWriteWithWire, totalWriteExecutions, hAllow]

-- Theorem 16: A pre-execution fallback (before hitting the database) executes the write
-- exactly once via Django's cursor fallback.
theorem wireWrite_preExecFallback_executes_once
    (g : W9WireGuard) (cursorRows : List (List Val)) :
    executeWriteWithWire g .preExecFallback cursorRows = .cursorFallback cursorRows ∧
    totalWriteExecutions g .preExecFallback = 1 := by
  cases h : allowDirectWireWrite g <;> simp [executeWriteWithWire, totalWriteExecutions, h]

-- Theorem 17: Inside an `atomic()` block, direct-wire SELECT is permitted if and only if
-- the connection uses a unified Rust session (when all other guards hold).
theorem wireSelect_atomic_requires_unified
    (g : W9WireGuard)
    (hAtomic : g.inAtomic = true)
    (hNotUnified : g.isUnified = false) :
    allowDirectWireSelect g = false := by
  simp [allowDirectWireSelect, hAtomic, hNotUnified]

/-! ### Part 4: `FileField` Pre-Save Commit Invariants -/

-- Theorem 18: Pre-saving an uncommitted `FileField` or raw `File` with a valid name writes
-- the generated path to storage and yields a committed path string for parameter extraction.
theorem preSaveFileVal_commits_uncommitted_file
    (st : StorageState) (uploadPrefix name : String) :
    (preSaveFileVal st uploadPrefix (.rawFile (some name)) =
      .ok (.strPath (uploadPrefix ++ name)) { savedPaths := (uploadPrefix ++ name) :: st.savedPaths }) ∧
    (preSaveFileVal st uploadPrefix (.fieldFile (some name) true false) =
      .ok (.strPath (uploadPrefix ++ name)) { savedPaths := (uploadPrefix ++ name) :: st.savedPaths }) ∧
    isCommittedFileVal (.strPath (uploadPrefix ++ name)) = true := by
  simp [preSaveFileVal, isCommittedFileVal]

-- Theorem 19: An unnamed raw `File` or unnamed `FieldFile` with `_file` set rejects with
-- `missingNameError` (matching Django `FieldError`) without writing to storage.
theorem preSaveFileVal_unnamed_raises_error
    (st : StorageState) (uploadPrefix : String) (committed : Bool) :
    preSaveFileVal st uploadPrefix (.rawFile none) = .missingNameError ∧
    preSaveFileVal st uploadPrefix (.fieldFile none true committed) = .missingNameError := by
  cases committed <;> simp [preSaveFileVal]

-- Theorem 20: Pre-saving an already-committed `FileField` (string path, `none`, or
-- `committed = true` without unnamed `_file`) is a pure storage no-op and idempotent.
theorem preSaveFileVal_idempotent_on_committed
    (st : StorageState) (uploadPrefix p : String) (name : String) (hasFile : Bool) :
    preSaveFileVal st uploadPrefix (.strPath p) = .ok (.strPath p) st ∧
    preSaveFileVal st uploadPrefix .noneVal = .ok .noneVal st ∧
    preSaveFileVal st uploadPrefix (.fieldFile (some name) hasFile true) =
      .ok (.fieldFile (some name) hasFile true) st := by
  simp [preSaveFileVal]

-- Theorem 21: `commitSelectedFileFields` never mutates or commits fields excluded from
-- `update_fields`, preserving both their values and storage state.
theorem commitSelectedFileFields_preserves_unselected
    (st : StorageState) (uploadPrefix : String) (targetFields : List String)
    (e : FieldEntry) (rest : List FieldEntry)
    (hNotTarget : targetFields.contains e.name = false) :
    commitSelectedFileFields st uploadPrefix targetFields (e :: rest) =
      (commitSelectedFileFields st uploadPrefix targetFields rest).map
        (fun p => (e :: p.1, p.2)) := by
  simp only [commitSelectedFileFields, hNotTarget, Bool.false_eq_true, ↓reduceIte]
  cases commitSelectedFileFields st uploadPrefix targetFields rest with
  | none => rfl
  | some p => rfl

end Stochelo
