import Stochelo.Semantics
import Stochelo.Writes
import Stochelo.Upserts

namespace Stochelo.DeferredUpsertsJoinedIterator

open Stochelo

/-!
# PR 20 Formal Semantics: Deferred Upserts, Deferred-Instance `Model.save()`,
# and Chunked Joined/Annotated/Related `QuerySet.iterator()`

Executable specifications for:
1. Deferred (`only` / `defer`) column projection always preserving `pk`, exact deferred-field
   sets on existing-row lookup and `IntegrityError` retry, and full-field loading on newly
   created rows in `get_or_create` and `update_or_create`.
2. Deferred-instance `Model.save()` matching Django 6.0.11 `_save_table`: computing automatic
   `update_fields` over loaded non-PK fields (leaving deferred DB columns unmodified), and
   materializing deferred columns when explicit `update_fields` or PK-only loaded saves touch
   deferred fields.
3. Chunked `iterator(chunk_size)` streaming over joined, annotated, deferred, and
   `select_related` rows preserving exact order and cardinality for every `chunk_size > 0`,
   re-batching chunks for `prefetch_related`, and empty short-circuit precedence over lazy
   `NotSupportedError` / `TransactionManagementError`.
-/

/-! ### 1. Deferred Column Projection & Deferred Upserts -/

/-- QuerySet deferred loading specification matching Django's `(field_names, defer)` pair. -/
inductive DeferredMode where
  | defer (fields : List String)
  | only (fields : List String)
  deriving DecidableEq, Repr

/-- Compute the SQL SELECT column list in `concreteCols` order for `mode`, always including `pkCol`.
An empty field list in either `defer []` or `only []` loads all concrete columns, matching
Django 6.0.11 `Query.get_select_mask()`. -/
def resolveDeferredCols (pkCol : String) (concreteCols : List String) (mode : DeferredMode) :
    List String :=
  match mode with
  | .defer fields =>
    if fields.isEmpty then
      concreteCols
    else
      concreteCols.filter (fun c => c == pkCol || !fields.contains c)
  | .only fields =>
    if fields.isEmpty then
      concreteCols
    else
      concreteCols.filter (fun c => c == pkCol || fields.contains c)

/-- Deferred field set of a hydrated instance (`Model.get_deferred_fields()`). -/
def hydratedDeferredSet (concreteCols loadedCols : List String) : List String :=
  concreteCols.filter (fun c => !loadedCols.contains c)

/-- A hydrated model instance with its field values and loaded column set. -/
structure HydratedObj where
  row : Row
  loadedCols : List String

/-- Outcome of a deferred `get_or_create` or `update_or_create` operation. -/
inductive DeferredUpsertOutcome where
  | found (rows : List Row) (obj : HydratedObj)
  | created (rows : List Row) (obj : HydratedObj)
  | multipleObjects
  | integrityError

/-- Reference Django 6.0.11 deferred `get_or_create` on a filtered QuerySet with optional
concurrent `IntegrityError` retry. -/
def djangoDeferredGetOrCreate
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) : DeferredUpsertOutcome :=
  let projCols := resolveDeferredCols pkCol concreteCols mode
  let hits := if isEmpty then [] else rows.filter (fun r => basePred r && kwPred r)
  match hits with
  | [single] => .found rows ⟨single, projCols⟩
  | _ :: _ :: _ => .multipleObjects
  | [] =>
    match raceConflict with
    | none => .created (rows ++ [createRow]) ⟨createRow, concreteCols⟩
    | some maybeConcurrent =>
      let rowsAfterRace :=
        match maybeConcurrent with
        | some r => rows ++ [r]
        | none => rows
      let retryHits :=
        if isEmpty then [] else rowsAfterRace.filter (fun r => basePred r && kwPred r)
      match retryHits with
      | [single] => .found rowsAfterRace ⟨single, projCols⟩
      | _ :: _ :: _ => .multipleObjects
      | [] => .integrityError

/-- Native Stochelo `native_get_or_create` with deferred column projection. -/
def nativeDeferredGetOrCreate
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) : DeferredUpsertOutcome :=
  let projCols := resolveDeferredCols pkCol concreteCols mode
  let pred := fun r => !isEmpty && basePred r && kwPred r
  let hits := if isEmpty then [] else rows.filter pred
  match hits with
  | [single] => .found rows ⟨single, projCols⟩
  | _ :: _ :: _ => .multipleObjects
  | [] =>
    match raceConflict with
    | none => .created (rows ++ [createRow]) ⟨createRow, concreteCols⟩
    | some maybeConcurrent =>
      let rowsAfterRace :=
        match maybeConcurrent with
        | some r => rows ++ [r]
        | none => rows
      if isEmpty then
        .integrityError
      else
        match rowsAfterRace.filter pred with
        | [single] => .found rowsAfterRace ⟨single, projCols⟩
        | _ :: _ :: _ => .multipleObjects
        | [] => .integrityError

/-- Columns touched by `update_or_create` on an existing row: `updateDefaults` plus any
model fields overriding `pre_save` (`extraPreSaveCols`). -/
def uocLoadedAfterUpdate
    (concreteCols loadedCols : List String)
    (touchedCols : List String) : List String :=
  concreteCols.filter (fun c => loadedCols.contains c || touchedCols.contains c)

/-- Apply `updateDefaults` to the target columns and keep untouched columns intact. -/
def applyColumnUpdates (targetCols : List String) (assigns : List (String × Val)) (r : Row) : Row :=
  fun c =>
    if targetCols.contains c then
      match assigns.find? (fun p => p.1 == c) with
      | some (_, v) => v
      | none => r c
    else
      r c

/-- Reference Django 6.0.11 deferred `update_or_create`: looks up with deferred projection,
creates full object on miss, or updates `defaults` + `extraPreSaveCols` by PK on hit. -/
def djangoDeferredUpdateOrCreate
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (updateDefaults : List (String × Val))
    (extraPreSaveCols : List String)
    (raceConflict : Option (Option Row))
    (rows : List Row) : DeferredUpsertOutcome :=
  match djangoDeferredGetOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow raceConflict rows with
  | .created nextRows obj => .created nextRows obj
  | .multipleObjects => .multipleObjects
  | .integrityError => .integrityError
  | .found nextRows hit =>
    let touchedCols := (updateDefaults.map Prod.fst) ++ extraPreSaveCols
    let nextRow := applyColumnUpdates touchedCols updateDefaults hit.row
    let nextLoaded := uocLoadedAfterUpdate concreteCols hit.loadedCols touchedCols
    let nextRows' := nextRows.map (fun r =>
      if r pkCol == hit.row pkCol then
        applyColumnUpdates touchedCols updateDefaults r
      else
        r)
    .found nextRows' ⟨nextRow, nextLoaded⟩

/-- Native Stochelo `native_update_or_create` with deferred projection and pre_save column loading. -/
def nativeDeferredUpdateOrCreate
    (pkCol : String)
    (concreteCols : List String)
    (mode : DeferredMode)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (updateDefaults : List (String × Val))
    (extraPreSaveCols : List String)
    (raceConflict : Option (Option Row))
    (rows : List Row) : DeferredUpsertOutcome :=
  match nativeDeferredGetOrCreate pkCol concreteCols mode basePred kwPred isEmpty createRow raceConflict rows with
  | .created nextRows obj => .created nextRows obj
  | .multipleObjects => .multipleObjects
  | .integrityError => .integrityError
  | .found nextRows hit =>
    let touchedCols := (updateDefaults.map Prod.fst) ++ extraPreSaveCols
    let nextRow := applyColumnUpdates touchedCols updateDefaults hit.row
    let nextLoaded := uocLoadedAfterUpdate concreteCols hit.loadedCols touchedCols
    let nextRows' := nextRows.map (fun r =>
      if r pkCol == hit.row pkCol then
        applyColumnUpdates touchedCols updateDefaults r
      else
        r)
    .found nextRows' ⟨nextRow, nextLoaded⟩

/-! ### 2. Deferred-Instance `Model.save()` & `_save_table` Semantics -/

/-- Django 6.0.11 `Model.save()` automatic `update_fields` computation for deferred instances. -/
def computeAutoUpdateFields
    (pkCol : String)
    (concreteCols : List String)
    (loadedCols : List String)
    (explicitUpdateFields : Option (List String))
    (forceInsert : Bool)
    (sameDb : Bool)
    (pkSet : Bool) : Option (List String) :=
  match explicitUpdateFields with
  | some ufs => some ufs
  | none =>
    let hasDeferred := concreteCols.any (fun c => !loadedCols.contains c)
    if !forceInsert && sameDb && pkSet && hasDeferred then
      let loadedNonPk :=
        (concreteCols.filter (fun c => c != pkCol)).filter (fun c => loadedCols.contains c)
      if loadedNonPk.isEmpty then none else some loadedNonPk
    else
      none

/-- Materialize any deferred columns needed by `targetCols` from the stored DB row `dbRow`
(modeling `DeferredAttribute.__get__` -> `refresh_from_db(fields=[col])`). -/
def materializeDeferredRow (dbRow instRow : Row) (loadedCols : List String) : Row :=
  fun c => if loadedCols.contains c then instRow c else dbRow c

/-- Apply a single-row UPDATE of `targetCols` using materialized instance values. -/
def applySaveUpdate (dbRow instRow : Row) (loadedCols targetCols : List String) : Row :=
  let matRow := materializeDeferredRow dbRow instRow loadedCols
  fun c => if targetCols.contains c then matRow c else dbRow c

/-- Reference Django 6.0.11 `_save_table` update semantics for a deferred instance. -/
def djangoDeferredSaveUpdate
    (pkCol : String)
    (concreteCols : List String)
    (loadedCols : List String)
    (explicitUpdateFields : Option (List String))
    (forceInsert : Bool)
    (sameDb : Bool)
    (pkSet : Bool)
    (dbRow instRow : Row) : Row :=
  let nonPkCols := concreteCols.filter (fun c => c != pkCol)
  let effUpdateFields :=
    computeAutoUpdateFields pkCol concreteCols loadedCols explicitUpdateFields forceInsert sameDb pkSet
  let targetCols :=
    match effUpdateFields with
    | some ufs => nonPkCols.filter (fun c => ufs.contains c)
    | none => nonPkCols
  applySaveUpdate dbRow instRow loadedCols targetCols

/-- Stochelo `native_model_save` update semantics with automatic loaded-field `update_fields`
and `load_deferred=True` materialization. -/
def nativeDeferredSaveUpdate
    (pkCol : String)
    (concreteCols : List String)
    (loadedCols : List String)
    (explicitUpdateFields : Option (List String))
    (forceInsert : Bool)
    (sameDb : Bool)
    (pkSet : Bool)
    (dbRow instRow : Row) : Row :=
  let nonPkCols := concreteCols.filter (fun c => c != pkCol)
  let effUpdateFields :=
    match explicitUpdateFields with
    | some ufs => some ufs
    | none =>
      if !forceInsert && sameDb && pkSet && concreteCols.any (fun c => !loadedCols.contains c) then
        let loadedNonPk := nonPkCols.filter (fun c => loadedCols.contains c)
        if loadedNonPk.isEmpty then none else some loadedNonPk
      else
        none
  let targetCols :=
    match effUpdateFields with
    | some ufs => nonPkCols.filter (fun c => ufs.contains c)
    | none => nonPkCols
  applySaveUpdate dbRow instRow loadedCols targetCols

/-! ### 3. Chunked `iterator(chunk_size)` Streaming, Re-Batching & Lazy Guards -/

/-- Split a list of rows into consecutive chunks of size `chunkSize` (for `chunkSize > 0`),
modeling `cursor_iter(cursor, sentinel, None, chunk_size)`. -/
def splitChunks {α : Type} (chunkSize : Nat) (rows : List α) : List (List α) :=
  if _h : chunkSize = 0 then
    []
  else
    match rows with
    | [] => []
    | x :: xs =>
      ((x :: xs).take chunkSize) :: splitChunks chunkSize ((x :: xs).drop chunkSize)
termination_by rows.length
decreasing_by
  simp_wf
  have _ := Nat.pos_of_ne_zero _h
  omega

/-- Stream rows through chunked fetching and per-chunk hydration (`_stream_native_iterator`). -/
def streamIterator {α β : Type} (chunkSize : Nat) (hydrateChunk : List α → List β)
    (rows : List α) : List β :=
  (splitChunks chunkSize rows).flatMap hydrateChunk

/-- Re-batch arbitrary cursor chunks into exact `chunkSize`-sized chunks plus any final partial
batch, modeling `_emit_chunks` buffering for `prefetch_related` + `iterator(chunk_size)`. -/
def rebatchAux {α : Type} (chunkSize : Nat) (buf : List α) (rawChunks : List (List α)) :
    List (List α) :=
  match rawChunks with
  | [] => if buf.isEmpty then [] else [buf]
  | chunk :: rest =>
    let combined := buf ++ chunk
    let fullCount := combined.length / chunkSize
    let fullLen := fullCount * chunkSize
    let emitted := splitChunks chunkSize (combined.take fullLen)
    let rem := combined.drop fullLen
    emitted ++ rebatchAux chunkSize rem rest

def rebatchChunks {α : Type} (chunkSize : Nat) (rawChunks : List (List α)) : List (List α) :=
  if chunkSize == 0 then [] else rebatchAux chunkSize [] rawChunks

/-- Outcome of lazy iterator execution guards (`empty_short_circuit`, `NotSupportedError`,
`TransactionManagementError`). -/
inductive IteratorExecStatus where
  | emptyShortCircuit
  | notSupportedError
  | transactionManagementError
  | execute
  deriving DecidableEq, Repr

/-- Reference Django 6.0.11 & native Stochelo lazy iterator guard order inside `_stream_native_iterator`:
empty short-circuit precedes both `DISTINCT ON` backend check and `select_for_update` autocommit check. -/
def evalIteratorGuards
    (isEmpty : Bool)
    (hasDistinctOn : Bool)
    (canDistinctOn : Bool)
    (hasForUpdate : Bool)
    (inAutocommit : Bool) : IteratorExecStatus :=
  if isEmpty then
    .emptyShortCircuit
  else if hasDistinctOn && !canDistinctOn then
    .notSupportedError
  else if hasForUpdate && inAutocommit then
    .transactionManagementError
  else
    .execute

end Stochelo.DeferredUpsertsJoinedIterator
