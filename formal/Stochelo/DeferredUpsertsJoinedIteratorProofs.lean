import Stochelo.DeferredUpsertsJoinedIterator

namespace Stochelo.DeferredUpsertsJoinedIterator

open Stochelo

/-!
# Deferred Upserts & Joined Iterator Proofs (`DeferredUpsertsJoinedIteratorProofs.lean`)

18 machine-checked theorems covering deferred upserts, deferred `Model.save()`, and joined `iterator()` (complete proofs,
standard Lean 4 axioms only):
1.  `resolveDeferredCols_includes_pk`
2.  `resolveDeferredCols_empty_eq_full`
3.  `resolveDeferredCols_subset_concrete`
4.  `hydratedDeferredSet_excludes_pk`
5.  `nativeDeferredGetOrCreate_eq_django`
6.  `deferredGetOrCreate_existing_preserves_deferred`
7.  `deferredGetOrCreate_created_loads_all`
8.  `deferredGetOrCreate_retry_preserves_deferred`
9.  `nativeDeferredUpdateOrCreate_eq_django`
10. `deferredUpdateOrCreate_preserves_untouched_deferred_cols`
11. `nativeDeferredSaveUpdate_eq_django`
12. `deferredSave_leaves_deferred_db_cols_unmodified`
13. `deferredSave_pk_only_loaded_materializes_without_clobber`
14. `splitChunks_flatten`
15. `splitChunks_sizes_bounded`
16. `streamIterator_eq_full_fetch`
17. `rebatchChunks_flatten`
18. `evalIteratorGuards_empty_short_circuits`
-/

-- Theorem 1: Deferred (`only` / `defer`) column projection always includes `pkCol`
-- whenever `pkCol` belongs to `concreteCols`.
theorem resolveDeferredCols_includes_pk
    (pkCol : String) (concreteCols : List String) (mode : DeferredMode)
    (hPk : pkCol ∈ concreteCols) :
    pkCol ∈ resolveDeferredCols pkCol concreteCols mode := by
  cases mode with
  | defer fields =>
    unfold resolveDeferredCols
    by_cases hEmp : fields.isEmpty = true
    · simp [hEmp, hPk]
    · simp [hEmp, hPk]
  | only fields =>
    unfold resolveDeferredCols
    by_cases hEmp : fields.isEmpty = true
    · simp [hEmp, hPk]
    · simp [hEmp, hPk]

-- Theorem 2: Empty field lists in `defer []` or `only []` return all concrete columns
-- (matching Django 6.0.11 `Query.get_select_mask()`).
theorem resolveDeferredCols_empty_eq_full
    (pkCol : String) (concreteCols : List String) :
    resolveDeferredCols pkCol concreteCols (.defer []) = concreteCols ∧
    resolveDeferredCols pkCol concreteCols (.only []) = concreteCols := by
  constructor <;> rfl

-- Theorem 3: Every projected column is a concrete column of the model.
theorem resolveDeferredCols_subset_concrete
    (pkCol : String) (concreteCols : List String) (mode : DeferredMode)
    (c : String) (hMem : c ∈ resolveDeferredCols pkCol concreteCols mode) :
    c ∈ concreteCols := by
  cases mode with
  | defer fields =>
    unfold resolveDeferredCols at hMem
    by_cases hEmp : fields.isEmpty = true
    · simp [hEmp] at hMem; exact hMem
    · simp [hEmp] at hMem; exact hMem.1
  | only fields =>
    unfold resolveDeferredCols at hMem
    by_cases hEmp : fields.isEmpty = true
    · simp [hEmp] at hMem; exact hMem
    · simp [hEmp] at hMem; exact hMem.1

-- Theorem 4: Because `pkCol` is always in the projected column set, `pkCol` is never deferred.
theorem hydratedDeferredSet_excludes_pk
    (pkCol : String) (concreteCols : List String) (mode : DeferredMode)
    (hPk : pkCol ∈ concreteCols) :
    pkCol ∉ hydratedDeferredSet concreteCols (resolveDeferredCols pkCol concreteCols mode) := by
  intro hMem
  unfold hydratedDeferredSet at hMem
  have hIn : pkCol ∈ resolveDeferredCols pkCol concreteCols mode :=
    resolveDeferredCols_includes_pk pkCol concreteCols mode hPk
  have hNotIn : pkCol ∉ resolveDeferredCols pkCol concreteCols mode := by
    simpa using (List.mem_filter.mp hMem).2
  exact hNotIn hIn

-- Theorem 5: Native deferred `get_or_create` is extensionally equal to Django 6.0.11's
-- deferred `get_or_create` across all predicates, modes, race retries, and tables.
theorem nativeDeferredGetOrCreate_eq_django
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) :
    nativeDeferredGetOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow raceConflict rows =
      djangoDeferredGetOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow raceConflict rows := by
  unfold nativeDeferredGetOrCreate djangoDeferredGetOrCreate
  cases isEmpty with
  | true => simp only [↓reduceIte]
  | false => simp only [Bool.false_eq_true, ↓reduceIte, Bool.not_false, Bool.true_and]

-- Theorem 6: On an existing-row match, deferred `get_or_create` returns the exact deferred
-- projection `resolveDeferredCols pkCol concreteCols mode` as its loaded column list.
theorem deferredGetOrCreate_existing_preserves_deferred
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (createRow hit : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row)
    (hHit : rows.filter (fun r => basePred r && kwPred r) = [hit]) :
    nativeDeferredGetOrCreate pkCol concreteCols mode basePred kwPred false createRow raceConflict rows =
      .found rows ⟨hit, resolveDeferredCols pkCol concreteCols mode⟩ := by
  rw [nativeDeferredGetOrCreate_eq_django]
  unfold djangoDeferredGetOrCreate
  simp [hHit]

-- Theorem 7: When no row matches and no race occurs, deferred `get_or_create` creates the row
-- with all `concreteCols` loaded and an empty deferred-field set.
theorem deferredGetOrCreate_created_loads_all
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (rows : List Row)
    (hMiss : (if isEmpty then [] else rows.filter (fun r => basePred r && kwPred r)) = []) :
    nativeDeferredGetOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow none rows =
      .created (rows ++ [createRow]) ⟨createRow, concreteCols⟩ ∧
    hydratedDeferredSet concreteCols concreteCols = [] := by
  constructor
  · rw [nativeDeferredGetOrCreate_eq_django]
    unfold djangoDeferredGetOrCreate
    simp [hMiss]
  · unfold hydratedDeferredSet
    rw [List.filter_eq_nil_iff]
    intro c hc
    simpa using hc

-- Theorem 8: On an `IntegrityError` race retry that finds a single concurrent row, deferred
-- `get_or_create` hydrates the retried row with the exact same deferred projection.
theorem deferredGetOrCreate_retry_preserves_deferred
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (createRow concurrentRow : Row)
    (rows : List Row)
    (hMiss : rows.filter (fun r => basePred r && kwPred r) = [])
    (hRetry : (rows ++ [concurrentRow]).filter (fun r => basePred r && kwPred r) = [concurrentRow]) :
    nativeDeferredGetOrCreate pkCol concreteCols mode basePred kwPred false createRow
        (some (some concurrentRow)) rows =
      .found (rows ++ [concurrentRow])
        ⟨concurrentRow, resolveDeferredCols pkCol concreteCols mode⟩ := by
  rw [nativeDeferredGetOrCreate_eq_django]
  unfold djangoDeferredGetOrCreate
  simp [hMiss, hRetry]

-- Theorem 9: Native deferred `update_or_create` is extensionally equal to Django 6.0.11's
-- deferred `update_or_create` across all predicates, modes, defaults, and race retries.
theorem nativeDeferredUpdateOrCreate_eq_django
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (updateDefaults : List (String × Val))
    (extraPreSaveCols : List String)
    (raceConflict : Option (Option Row))
    (rows : List Row) :
    nativeDeferredUpdateOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow
        updateDefaults extraPreSaveCols raceConflict rows =
      djangoDeferredUpdateOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow
        updateDefaults extraPreSaveCols raceConflict rows := by
  unfold nativeDeferredUpdateOrCreate djangoDeferredUpdateOrCreate
  rw [nativeDeferredGetOrCreate_eq_django]

-- Theorem 10: In deferred `update_or_create`, any column `c` that was deferred on lookup and
-- not touched by `updateDefaults` or `extraPreSaveCols` remains unmodified in the updated row
-- and remains deferred in `hydratedDeferredSet`.
theorem deferredUpdateOrCreate_preserves_untouched_deferred_cols
    (concreteCols loadedCols touchedCols : List String)
    (updateDefaults : List (String × Val))
    (r : Row) (c : String)
    (hConcrete : c ∈ concreteCols)
    (hNotLoaded : c ∉ loadedCols)
    (hNotTouched : c ∉ touchedCols) :
    applyColumnUpdates touchedCols updateDefaults r c = r c ∧
    c ∈ hydratedDeferredSet concreteCols (uocLoadedAfterUpdate concreteCols loadedCols touchedCols) := by
  constructor
  · unfold applyColumnUpdates
    simp [hNotTouched]
  · unfold hydratedDeferredSet uocLoadedAfterUpdate
    simp [hConcrete, hNotLoaded, hNotTouched]

-- Theorem 11: Native deferred-instance `Model.save()` update matches Django 6.0.11 `_save_table`
-- for every combination of loaded columns, explicit `update_fields`, `forceInsert`, `sameDb`,
-- and `pkSet`.
theorem nativeDeferredSaveUpdate_eq_django
    (pkCol : String)
    (concreteCols loadedCols : List String)
    (explicitUpdateFields : Option (List String))
    (forceInsert sameDb pkSet : Bool)
    (dbRow instRow : Row) :
    nativeDeferredSaveUpdate pkCol concreteCols loadedCols explicitUpdateFields
        forceInsert sameDb pkSet dbRow instRow =
      djangoDeferredSaveUpdate pkCol concreteCols loadedCols explicitUpdateFields
        forceInsert sameDb pkSet dbRow instRow := by
  unfold nativeDeferredSaveUpdate djangoDeferredSaveUpdate computeAutoUpdateFields
  cases explicitUpdateFields <;> rfl

-- Theorem 12: When saving a deferred instance without `update_fields` to the same DB with a
-- primary key set (`!forceInsert`), every deferred column `c` retains its exact pre-existing
-- DB value `dbRow c` (never clobbered), whether automatic loaded-field `update_fields` is used
-- or deferred fields are materialized.
theorem deferredSave_leaves_deferred_db_cols_unmodified
    (pkCol : String)
    (concreteCols loadedCols : List String)
    (dbRow instRow : Row)
    (c : String)
    (hDeferred : c ∉ loadedCols) :
    nativeDeferredSaveUpdate pkCol concreteCols loadedCols none false true true dbRow instRow c =
      dbRow c := by
  unfold nativeDeferredSaveUpdate applySaveUpdate materializeDeferredRow
  simp [hDeferred]

-- Theorem 13: When ONLY `pkCol` is loaded (`loadedCols = [pkCol]`) and `save()` runs without
-- `update_fields`, materializing deferred fields from `dbRow` leaves every DB column equal to
-- `dbRow` (including `pkCol` itself).
theorem deferredSave_pk_only_loaded_materializes_without_clobber
    (pkCol : String)
    (concreteCols : List String)
    (dbRow instRow : Row)
    (c : String) :
    nativeDeferredSaveUpdate pkCol concreteCols [pkCol] none false true true dbRow instRow c =
      dbRow c := by
  unfold nativeDeferredSaveUpdate applySaveUpdate materializeDeferredRow
  by_cases hEq : c = pkCol
  · subst hEq
    simp
  · simp [hEq]

-- Theorem 14: For every strictly positive `chunkSize`, flattening `splitChunks chunkSize rows`
-- reproduces `rows` identically in order and length.
theorem splitChunks_flatten {α : Type} (chunkSize : Nat) (hPos : 0 < chunkSize) (rows : List α) :
    (splitChunks chunkSize rows).flatten = rows := by
  have hNe : chunkSize ≠ 0 := Nat.ne_of_gt hPos
  match rows with
  | [] =>
    unfold splitChunks
    simp [hNe]
  | x :: xs =>
    unfold splitChunks
    simp only [hNe, ↓reduceDIte, List.flatten_cons]
    have hDropLt : ((x :: xs).drop chunkSize).length < (x :: xs).length := by
      simp only [List.length_drop, List.length_cons]
      omega
    rw [splitChunks_flatten chunkSize hPos ((x :: xs).drop chunkSize)]
    exact List.take_append_drop chunkSize (x :: xs)
termination_by rows.length

-- Theorem 15: Every emitted chunk from `splitChunks chunkSize rows` is non-empty and has length
-- at most `chunkSize`.
theorem splitChunks_sizes_bounded {α : Type} (chunkSize : Nat) (hPos : 0 < chunkSize)
    (rows : List α) :
    ∀ chunk ∈ splitChunks chunkSize rows, 0 < chunk.length ∧ chunk.length ≤ chunkSize := by
  have hNe : chunkSize ≠ 0 := Nat.ne_of_gt hPos
  match rows with
  | [] =>
    unfold splitChunks
    simp [hNe]
  | x :: xs =>
    unfold splitChunks
    simp only [hNe, ↓reduceDIte, List.mem_cons]
    intro chunk hMem
    cases hMem with
    | inl hHead =>
      subst hHead
      simp only [List.length_take, List.length_cons]
      omega
    | inr hTail =>
      have hDropLt : ((x :: xs).drop chunkSize).length < (x :: xs).length := by
        simp only [List.length_drop, List.length_cons]
        omega
      exact splitChunks_sizes_bounded chunkSize hPos ((x :: xs).drop chunkSize) chunk hTail
termination_by rows.length

-- Theorem 16: Chunked streaming `iterator(chunk_size)` over joined, annotated, deferred,
-- `select_related`, `values`, or `values_list` rows produces the exact same ordered list and
-- cardinality as full-fetch hydration for every `chunk_size > 0`.
theorem streamIterator_eq_full_fetch {α β : Type} (chunkSize : Nat) (hPos : 0 < chunkSize)
    (f : α → β) (rows : List α) :
    streamIterator chunkSize (List.map f) rows = rows.map f := by
  unfold streamIterator
  rw [List.flatMap_def, ← List.map_flatten, splitChunks_flatten chunkSize hPos rows]

private theorem rebatchAux_flatten {α : Type} (chunkSize : Nat) (hPos : 0 < chunkSize)
    (buf : List α) (rawChunks : List (List α)) :
    (rebatchAux chunkSize buf rawChunks).flatten = buf ++ rawChunks.flatten := by
  induction rawChunks generalizing buf with
  | nil =>
    unfold rebatchAux
    cases buf with
    | nil => simp
    | cons x xs => simp
  | cons chunk rest ih =>
    unfold rebatchAux
    simp only [List.flatten_append, List.flatten_cons]
    rw [splitChunks_flatten chunkSize hPos, ih]
    rw [← List.append_assoc, List.take_append_drop, List.append_assoc]

-- Theorem 17: Re-batching arbitrary cursor chunks for `prefetch_related` + `iterator(chunk_size)`
-- preserves exact row order and concatenation for every `chunk_size > 0`.
theorem rebatchChunks_flatten {α : Type} (chunkSize : Nat) (hPos : 0 < chunkSize)
    (rawChunks : List (List α)) :
    (rebatchChunks chunkSize rawChunks).flatten = rawChunks.flatten := by
  unfold rebatchChunks
  have hBeq : (chunkSize == 0) = false := beq_false_of_ne (Nat.ne_of_gt hPos)
  simp only [hBeq, Bool.false_eq_true, ↓reduceIte]
  simpa using rebatchAux_flatten chunkSize hPos [] rawChunks

-- Theorem 18: Empty short-circuit in `_stream_native_iterator` takes precedence over lazy
-- `DISTINCT ON` `NotSupportedError` and `select_for_update` `TransactionManagementError`,
-- matching Django 6.0.11.
theorem evalIteratorGuards_empty_short_circuits
    (hasDistinctOn canDistinctOn hasForUpdate inAutocommit : Bool) :
    evalIteratorGuards true hasDistinctOn canDistinctOn hasForUpdate inAutocommit =
      .emptyShortCircuit := by
  rfl

end Stochelo.DeferredUpsertsJoinedIterator
