import Stochelo.Proofs
import Stochelo.WriteProofs
import Stochelo.Upserts

namespace Stochelo

private theorem applyAssignments_preserves_pk (pkCol : String) (assigns : List (String × Val))
    (r : Row) (hNoPk : ∀ p ∈ assigns, p.1 ≠ pkCol) :
    applyAssignments assigns r pkCol = r pkCol := by
  unfold applyAssignments
  have hFind : assigns.reverse.find? (fun p => p.1 == pkCol) = none := by
    rw [List.find?_eq_none]
    intro p hp
    have hp' : p ∈ assigns := List.mem_reverse.mp hp
    have hne : p.1 ≠ pkCol := hNoPk p hp'
    simp [hne]
  rw [hFind]

private theorem applyBulkUpdateSeq_cons (pkCol : String) (item : BulkUpdateItem)
    (rest : List BulkUpdateItem) (rows : List Row) :
    applyBulkUpdateSeq pkCol (item :: rest) rows =
      applyBulkUpdateSeq pkCol rest (applySingleRowUpdate pkCol item rows) := rfl

private theorem applyBulkUpdateSeq_map_comm (pkCol : String) (items : List BulkUpdateItem)
    (rows : List Row) :
    applyBulkUpdateSeq pkCol items rows =
      rows.map (fun r =>
        items.foldl (fun acc item => if acc pkCol == item.1 then applyAssignments item.2 acc else acc) r) := by
  induction items generalizing rows with
  | nil =>
    simp [applyBulkUpdateSeq]
  | cons item rest ih =>
    rw [applyBulkUpdateSeq_cons, ih]
    unfold applySingleRowUpdate
    rw [List.map_map]
    rfl

private theorem foldl_noop_of_not_mem (pkCol : String) (items : List BulkUpdateItem) (r : Row)
    (hNotMem : r pkCol ∉ items.map Prod.fst) :
    items.foldl (fun acc item => if acc pkCol == item.1 then applyAssignments item.2 acc else acc) r = r := by
  induction items with
  | nil => rfl
  | cons item rest ih =>
    simp only [List.map_cons, List.mem_cons, not_or] at hNotMem
    have hne : (r pkCol == item.1) = false := beq_false_of_ne hNotMem.1
    simp only [List.foldl_cons, hne, Bool.false_eq_true, ↓reduceIte]
    exact ih hNotMem.2

private theorem row_case_eq_foldl (pkCol : String) (items : List BulkUpdateItem) (r : Row)
    (hNodup : (items.map Prod.fst).Nodup)
    (hNoPk : ∀ it ∈ items, ∀ p ∈ it.2, p.1 ≠ pkCol) :
    (match items.find? (fun it => r pkCol == it.1) with
     | some (_, assigns) => applyAssignments assigns r
     | none => r) =
    items.foldl (fun acc item => if acc pkCol == item.1 then applyAssignments item.2 acc else acc) r := by
  induction items with
  | nil => rfl
  | cons item rest ih =>
    simp only [List.map_cons, List.nodup_cons] at hNodup
    obtain ⟨hNotInRest, hRestNodup⟩ := hNodup
    have hItemNoPk : ∀ p ∈ item.2, p.1 ≠ pkCol := hNoPk item (List.mem_cons_self ..)
    have hRestNoPk : ∀ it ∈ rest, ∀ p ∈ it.2, p.1 ≠ pkCol :=
      fun it hit => hNoPk it (List.mem_cons_of_mem _ hit)
    simp only [List.find?_cons, List.foldl_cons]
    cases hEq : (r pkCol == item.1) with
    | true =>
      have hEqVal : r pkCol = item.1 := eq_of_beq hEq
      simp only [↓reduceIte]
      have hPkPreserved : applyAssignments item.2 r pkCol = item.1 := by
        rw [applyAssignments_preserves_pk pkCol item.2 r hItemNoPk, hEqVal]
      have hNotMemAfter : applyAssignments item.2 r pkCol ∉ rest.map Prod.fst := by
        rw [hPkPreserved]
        exact hNotInRest
      exact (foldl_noop_of_not_mem pkCol rest (applyAssignments item.2 r) hNotMemAfter).symm
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      exact ih hRestNodup hRestNoPk

/-- Theorem U1: Batched `CASE pk WHEN ... END WHERE pk IN (...)` bulk_update equals
sequential per-row `UPDATE`s whenever the batch PKs are distinct and non-PK columns are updated. -/
theorem bulkUpdate_case_eq_sequential (pkCol : String) (items : List BulkUpdateItem)
    (rows : List Row)
    (hNodup : (items.map Prod.fst).Nodup)
    (hNoPk : ∀ it ∈ items, ∀ p ∈ it.2, p.1 ≠ pkCol) :
    (applyBulkUpdateCase pkCol items rows).1 = applyBulkUpdateSeq pkCol items rows := by
  rw [applyBulkUpdateSeq_map_comm]
  unfold applyBulkUpdateCase
  simp only
  congr 1
  funext r
  exact row_case_eq_foldl pkCol items r hNodup hNoPk

/-- Theorem U2: Empty `bulk_update` is an exact identity emitting 0 SQL tokens and 0 affected rows. -/
theorem bulkUpdate_empty_identity (table pkCol : String) (fields : List (String × List Val))
    (rows : List Row) :
    applyBulkUpdateCase pkCol [] rows = (rows, 0) ∧
    renderBulkUpdateTokens table pkCol [] fields = [] := by
  constructor
  · simp [applyBulkUpdateCase]
  · simp [renderBulkUpdateTokens]

/-- Theorem U3: Chunking `bulk_update` into batches of size `batchSize > 0` equals single-batch
`CASE` bulk_update (and sequential updates) when PKs are distinct and PK-preserving. -/
private theorem applyBulkUpdateSeq_append (pkCol : String) (a b : List BulkUpdateItem)
    (rows : List Row) :
    applyBulkUpdateSeq pkCol (a ++ b) rows =
      applyBulkUpdateSeq pkCol b (applyBulkUpdateSeq pkCol a rows) := by
  simp [applyBulkUpdateSeq, List.foldl_append]

private theorem applyBulkUpdateBatched_eq_seq_chunks (pkCol : String)
    (chunks : List (List BulkUpdateItem)) (rows : List Row)
    (hNodup : ∀ chunk ∈ chunks, (chunk.map Prod.fst).Nodup)
    (hNoPk : ∀ chunk ∈ chunks, ∀ it ∈ chunk, ∀ p ∈ it.2, p.1 ≠ pkCol) :
    chunks.foldl (fun acc batch => (applyBulkUpdateCase pkCol batch acc).1) rows =
      applyBulkUpdateSeq pkCol chunks.flatten rows := by
  induction chunks generalizing rows with
  | nil => simp [applyBulkUpdateSeq]
  | cons hd tl ih =>
    simp only [List.foldl_cons, List.flatten_cons]
    rw [applyBulkUpdateSeq_append]
    rw [bulkUpdate_case_eq_sequential pkCol hd rows
      (hNodup hd (List.mem_cons_self ..))
      (hNoPk hd (List.mem_cons_self ..))]
    exact ih (applyBulkUpdateSeq pkCol hd rows)
      (fun c hc => hNodup c (List.mem_cons_of_mem _ hc))
      (fun c hc => hNoPk c (List.mem_cons_of_mem _ hc))

private theorem nodup_of_flatten_nodup {α : Type} {xs : List α} {chunks : List (List α)}
    (hFlat : chunks.flatten = xs) (hNodup : xs.Nodup) :
    ∀ chunk ∈ chunks, chunk.Nodup := by
  induction chunks generalizing xs with
  | nil =>
    intro chunk hc
    contradiction
  | cons hd tl ih =>
    simp only [List.flatten_cons] at hFlat
    subst hFlat
    rw [List.nodup_append] at hNodup
    intro chunk hc
    cases hc with
    | head => exact hNodup.1
    | tail _ htl => exact ih rfl hNodup.2.1 chunk htl

theorem bulkUpdate_batched_eq_case (pkCol : String) (batchSize : Nat) (hPos : 0 < batchSize)
    (items : List BulkUpdateItem) (rows : List Row)
    (hNodup : (items.map Prod.fst).Nodup)
    (hNoPk : ∀ it ∈ items, ∀ p ∈ it.2, p.1 ≠ pkCol) :
    applyBulkUpdateBatched pkCol batchSize hPos items rows =
      (applyBulkUpdateCase pkCol items rows).1 := by
  unfold applyBulkUpdateBatched
  have hFlat : (chunkList batchSize hPos items).flatten = items :=
    chunkList_flatten batchSize hPos items
  have hMapFlat : ((chunkList batchSize hPos items).map (List.map Prod.fst)).flatten =
      items.map Prod.fst := by
    rw [← List.map_flatten, hFlat]
  have hChunkNodup : ∀ chunk ∈ chunkList batchSize hPos items, (chunk.map Prod.fst).Nodup := by
    intro chunk hMem
    have hMapped : chunk.map Prod.fst ∈ (chunkList batchSize hPos items).map (List.map Prod.fst) :=
      List.mem_map_of_mem hMem
    exact nodup_of_flatten_nodup hMapFlat hNodup (chunk.map Prod.fst) hMapped
  have hChunkNoPk : ∀ chunk ∈ chunkList batchSize hPos items,
      ∀ it ∈ chunk, ∀ p ∈ it.2, p.1 ≠ pkCol := by
    intro chunk hMem it hIt
    have hInFlat : it ∈ (chunkList batchSize hPos items).flatten :=
      List.mem_flatten.mpr ⟨chunk, hMem, hIt⟩
    rw [hFlat] at hInFlat
    exact hNoPk it hInFlat
  rw [applyBulkUpdateBatched_eq_seq_chunks pkCol (chunkList batchSize hPos items) rows
      hChunkNodup hChunkNoPk, hFlat]
  exact (bulkUpdate_case_eq_sequential pkCol items rows hNodup hNoPk).symm

/-- Theorem U4: Bulk-update SQL placeholder-to-parameter bijection. -/
theorem renderBulkUpdateTokens_placeholder_bijection (table pkCol : String) (pks : List Val)
    (fieldColumns : List (String × List Val)) :
    countParamTokens (renderBulkUpdateTokens table pkCol pks fieldColumns) =
      (materializeSql (renderBulkUpdateTokens table pkCol pks fieldColumns)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length _

/-- Theorem U5: `ON CONFLICT DO NOTHING` (`ignore_conflicts=True`) always preserves every existing
row as a prefix, skips conflicting rows without mutating the table, and appends non-conflicting rows. -/
theorem insertIgnore_preserves_existing (conflictCols : List String)
    (incoming existing : List Row) :
    ∃ added : List Row, applyInsertIgnore conflictCols incoming existing = existing ++ added := by
  induction incoming generalizing existing with
  | nil =>
    exact ⟨[], by simp [applyInsertIgnore]⟩
  | cons row rest ih =>
    have hStep : applyInsertIgnore conflictCols (row :: rest) existing =
        applyInsertIgnore conflictCols rest (applyInsertIgnoreRow conflictCols existing row) := rfl
    rw [hStep]
    unfold applyInsertIgnoreRow
    by_cases hConf : existing.any (fun r => keysConflict conflictCols r row) = true
    · simp only [hConf, ↓reduceIte]
      exact ih existing
    · simp only [hConf, Bool.false_eq_true, ↓reduceIte]
      obtain ⟨added, hAdded⟩ := ih (existing ++ [row])
      exact ⟨row :: added, by rw [hAdded]; simp [List.append_assoc]⟩

theorem insertIgnore_row_semantics (conflictCols : List String) (table : List Row) (newRow : Row) :
    (table.any (fun r => keysConflict conflictCols r newRow) = true →
      applyInsertIgnoreRow conflictCols table newRow = table) ∧
    (table.any (fun r => keysConflict conflictCols r newRow) = false →
      applyInsertIgnoreRow conflictCols table newRow = table ++ [newRow]) := by
  constructor <;> intro h <;> simp [applyInsertIgnoreRow, h]

/-- Theorem U6: `ON CONFLICT DO UPDATE` (`update_conflicts=True`) updates exactly `updateCols` on
conflicting rows (preserving table length and all non-`updateCols` columns) and inserts otherwise. -/
theorem upsert_row_conflict_semantics (conflictCols updateCols : List String)
    (table : List Row) (newRow : Row)
    (hConf : table.any (fun r => keysConflict conflictCols r newRow) = true) :
    (applyUpsertRow conflictCols updateCols table newRow).length = table.length ∧
    (∀ r ∈ table, keysConflict conflictCols r newRow = true →
      mergeUpdateCols updateCols newRow r ∈ applyUpsertRow conflictCols updateCols table newRow ∧
      (∀ c ∈ updateCols, mergeUpdateCols updateCols newRow r c = newRow c) ∧
      (∀ c, c ∉ updateCols → mergeUpdateCols updateCols newRow r c = r c)) ∧
    (∀ r ∈ table, keysConflict conflictCols r newRow = false →
      r ∈ applyUpsertRow conflictCols updateCols table newRow) := by
  simp only [applyUpsertRow, hConf, ↓reduceIte]
  refine ⟨List.length_map .., ?_, ?_⟩
  · intro r hr hMatch
    refine ⟨?_, ?_, ?_⟩
    · refine List.mem_map.mpr ⟨r, hr, ?_⟩
      simp [hMatch]
    · intro c hc
      unfold mergeUpdateCols
      have hCont : updateCols.contains c = true := List.elem_eq_true_of_mem hc
      rw [hCont]
      rfl
    · intro c hc
      unfold mergeUpdateCols
      have hCont : updateCols.contains c = false := by
        cases h : updateCols.contains c with
        | false => rfl
        | true =>
          exfalso
          exact hc (List.mem_of_elem_eq_true h)
      rw [hCont]
      rfl
  · intro r hr hNoMatch
    refine List.mem_map.mpr ⟨r, hr, ?_⟩
    simp [hNoMatch]

/-- Theorem U7: `ON CONFLICT DO UPDATE` appends `newRow` when no existing row conflicts. -/
theorem upsert_row_fresh_inserts (conflictCols updateCols : List String)
    (table : List Row) (newRow : Row)
    (hNoConf : table.any (fun r => keysConflict conflictCols r newRow) = false) :
    applyUpsertRow conflictCols updateCols table newRow = table ++ [newRow] := by
  simp [applyUpsertRow, hNoConf]

/-- Theorem U8: `get_or_create` postcondition: returns an existing match without inserting,
or inserts `newRow` once when absent. -/
theorem getOrCreate_postcondition (matchPred : Row → Bool) (newRow : Row) (rows : List Row)
    (hNewMatch : matchPred newRow = true) :
    let res := applyGetOrCreate matchPred newRow rows
    res.2.1 ∈ res.1 ∧
    matchPred res.2.1 = true ∧
    (res.2.2 = false → res.1 = rows) ∧
    (res.2.2 = true → res.1 = rows ++ [newRow] ∧ res.2.1 = newRow) := by
  unfold applyGetOrCreate
  cases hFind : rows.find? matchPred with
  | some hit =>
    refine ⟨List.mem_of_find?_eq_some hFind, List.find?_some hFind, ?_, ?_⟩
    · intro _; rfl
    · intro h; cases h
  | none =>
    refine ⟨by simp, hNewMatch, ?_, ?_⟩
    · intro h; cases h
    · intro _; exact ⟨rfl, rfl⟩

/-- Theorem U9: `get_or_create` idempotence: calling `get_or_create` a second time after a
successful `get_or_create` never inserts (`created = false`), leaves the table unchanged,
and returns the exact same row. -/
private theorem find?_append_of_none {α : Type} (p : α → Bool) (xs : List α) (x : α)
    (hNone : xs.find? p = none) (hx : p x = true) :
    (xs ++ [x]).find? p = some x := by
  induction xs with
  | nil => simp [hx]
  | cons hd tl ih =>
    simp only [List.find?_cons] at hNone
    cases hHd : p hd with
    | true => simp [hHd] at hNone
    | false =>
      simp only [hHd] at hNone
      simp only [List.cons_append, List.find?_cons, hHd]
      exact ih hNone

theorem getOrCreate_idempotent (matchPred : Row → Bool) (row1 row2 : Row) (rows : List Row)
    (hMatch1 : matchPred row1 = true) :
    let first := applyGetOrCreate matchPred row1 rows
    let second := applyGetOrCreate matchPred row2 first.1
    second = (first.1, first.2.1, false) := by
  unfold applyGetOrCreate
  cases hFind : rows.find? matchPred with
  | some hit =>
    simp [hFind]
  | none =>
    simp [find?_append_of_none matchPred rows row1 hFind hMatch1]

/-- Theorem U10: `update_or_create` postcondition: applies `updateDefaults` on existing rows
(preserving table length and non-matching rows) and inserts `createRow` otherwise. -/
theorem updateOrCreate_postcondition (matchPred : Row → Bool)
    (updateDefaults : List (String × Val)) (createRow : Row) (rows : List Row) :
    let res := applyUpdateOrCreate matchPred updateDefaults createRow rows
    (∀ hit, rows.find? matchPred = some hit →
      res.2.2 = false ∧
      res.1.length = rows.length ∧
      res.2.1 = applyAssignments updateDefaults hit ∧
      (∀ r ∈ rows, matchPred r = false → r ∈ res.1)) ∧
    (rows.find? matchPred = none →
      res = (rows ++ [createRow], createRow, true)) := by
  unfold applyUpdateOrCreate
  constructor
  · intro hit hFind
    simp only [hFind, List.length_map, true_and]
    intro r hr hNoMatch
    refine List.mem_map.mpr ⟨r, hr, ?_⟩
    simp [hNoMatch]
  · intro hNone
    simp [hNone]

/-- Theorem U11: `Model.save()` insert-vs-update routing soundness matching Django 6.0.11. -/
theorem modelSave_routing_sound (req : ModelSaveRequest) :
    (req.forceUpdate = true → planModelSave req ≠ .inserted) ∧
    (req.updateFieldsNonEmpty = true → !(req.stateAdding && req.pkHasDefault) = true →
      planModelSave req ≠ .inserted) ∧
    ((req.forceInsert = true ∨ req.pkSet = false) →
      planModelSave req ≠ .updated) ∧
    (req.pkSet = true → req.forceInsert = false →
      !(req.stateAdding && req.pkHasDefault && !req.forceUpdate) = true →
      req.rowExistsInDb = true →
      planModelSave req = .updated) ∧
    (req.pkSet = true → req.forceInsert = false → req.forceUpdate = false →
      req.updateFieldsNonEmpty = false → req.rowExistsInDb = false →
      planModelSave req = .inserted) := by
  cases req with
  | mk fi fu uf pk add defPk ex =>
    cases fi <;> cases fu <;> cases uf <;> cases pk <;> cases add <;> cases defPk <;> cases ex <;>
      simp [planModelSave]

/-- Theorem U12: Bidirectional soundness of the upsert and instance-write router. -/
theorem routeUpsertWrite_sound (req : UpsertWriteRouteRequest) :
    routeUpsertWrite req = .native ↔
      req.supportedVendor = true ∧
      req.concreteNonProxyModel = true ∧
      req.standardSaveAndManager = true ∧
      req.noSaveSignals = true ∧
      req.standardFieldPreSave = true ∧
      req.validOptionsAndValues = true := by
  unfold routeUpsertWrite
  cases req
  simp

end Stochelo
