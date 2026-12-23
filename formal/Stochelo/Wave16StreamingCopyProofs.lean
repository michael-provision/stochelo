import Stochelo.Wave16StreamingCopy

namespace Stochelo.Wave16StreamingCopy

/-!
# Wave 16 Machine-Checked Proofs (`Wave16StreamingCopyProofs.lean`)

18 machine-checked theorems covering Wave 16 Branch 2 PostgreSQL streaming
cursors, binary COPY ingest guards, and binary UNNEST PK assignment
(complete proofs, standard axioms only):
1.  `drainChunks_flatten_eq`
2.  `drainChunks_chunk_bound`
3.  `drainChunks_early_stop_prefix`
4.  `drainChunks_zero_empty`
5.  `closeCursor_idempotent_state`
6.  `closeCursor_idempotent_action`
7.  `closeCursor_never_sends_in_aborted_tx`
8.  `closeCursor_without_hold_idle_noop`
9.  `closeCursor_with_hold_idle_sends_close`
10. `early_exit_cleanup_always_closes`
11. `tx_end_closes_non_hold_preserves_hold`
12. `disable_server_side_cursors_routes_client`
13. `copyBinary_never_drops_returning_pk`
14. `copyBinary_never_drops_db_default`
15. `copyBinary_never_ignores_or_updates_conflicts`
16. `copyBinary_never_bypasses_custom_presave`
17. `copyBinary_respects_prepare_threshold_none_and_min_batch`
18. `copyBinary_and_fastUnnest_disjoint`
19. `copyBinary_frame_header_trailer`
20. `assignReturnedPks_length`
21. `assignReturnedPks_preserves_order_and_pk`
22. `assignReturnedPks_pks_map_eq`
23. `assignReturnedPks_all_saved`
-/

/-! ### Part 1: Server-Side Cursor Chunk Concatenation Proofs -/

private theorem list_drop_add {α : Type} (l : List α) (a b : Nat) :
    l.drop (a + b) = (l.drop a).drop b := by
  induction a generalizing l with
  | zero => simp
  | succ n ih =>
    cases l with
    | nil => simp
    | cons _ tl =>
      have h : n + 1 + b = (n + b) + 1 := by omega
      rw [h]
      simp

private theorem drop_take_append_drop {α : Type} (rows : List α) (pos count : Nat) :
    (rows.drop pos).take count ++ rows.drop (pos + ((rows.drop pos).take count).length) =
      rows.drop pos := by
  have hlen : ((rows.drop pos).take count).length = min count (rows.drop pos).length :=
    List.length_take
  have hdrop : rows.drop (pos + ((rows.drop pos).take count).length) =
      (rows.drop pos).drop count := by
    rw [list_drop_add, hlen]
    by_cases h : count ≤ (rows.drop pos).length
    · rw [Nat.min_eq_left h]
    · have hgt : (rows.drop pos).length ≤ count := Nat.le_of_not_le h
      rw [Nat.min_eq_right hgt]
      rw [List.drop_eq_nil_of_le (Nat.le_refl _), List.drop_eq_nil_of_le hgt]
  rw [hdrop, List.take_append_drop]

private theorem drainChunksAux_flatten {α : Type} (rows : List α) (chunkSize : Nat)
    (hPos : chunkSize > 0) :
    ∀ (fuel pos : Nat), rows.length - pos ≤ fuel →
      (drainChunksAux rows chunkSize fuel pos).flatten = rows.drop pos := by
  intro fuel
  induction fuel with
  | zero =>
    intro pos hle
    have hge : rows.length ≤ pos := by omega
    simp [drainChunksAux, List.drop_eq_nil_of_le hge]
  | succ f ih =>
    intro pos hle
    simp only [drainChunksAux]
    split
    · rename_i hlt
      simp only [fetchChunk, List.flatten_cons]
      have hDropLen : 0 < (rows.drop pos).length := by
        rw [List.length_drop]
        omega
      have hChunkPos : 0 < ((rows.drop pos).take chunkSize).length := by
        rw [List.length_take]
        omega
      have hNextLe : rows.length - (pos + ((rows.drop pos).take chunkSize).length) ≤ f := by
        omega
      rw [ih (pos + ((rows.drop pos).take chunkSize).length) hNextLe]
      exact drop_take_append_drop rows pos chunkSize
    · rename_i hge
      have hle2 : rows.length ≤ pos := Nat.le_of_not_lt hge
      simp [List.drop_eq_nil_of_le hle2]

theorem drainChunks_flatten_eq {α : Type} (rows : List α) (chunkSize : Nat)
    (hPos : chunkSize > 0) :
    (drainChunks rows chunkSize).flatten = rows := by
  have hNe : (chunkSize == 0) = false := by
    cases chunkSize with
    | zero => omega
    | succ _ => rfl
  simp only [drainChunks, hNe, Bool.false_eq_true, ↓reduceIte]
  have hEq := drainChunksAux_flatten rows chunkSize hPos rows.length 0 (by omega)
  simpa using hEq

private theorem drainChunksAux_chunk_bound {α : Type} (rows : List α) (chunkSize : Nat)
    (hPos : chunkSize > 0) :
    ∀ (fuel pos : Nat) (c : List α),
      c ∈ drainChunksAux rows chunkSize fuel pos →
      1 ≤ c.length ∧ c.length ≤ chunkSize := by
  intro fuel
  induction fuel with
  | zero =>
    intro pos c hc
    simp [drainChunksAux] at hc
  | succ f ih =>
    intro pos c hc
    simp only [drainChunksAux] at hc
    split at hc
    · rename_i hlt
      simp only [fetchChunk, List.mem_cons] at hc
      rcases hc with rfl | hmem
      · constructor
        · rw [List.length_take, List.length_drop]
          omega
        · rw [List.length_take]
          exact Nat.min_le_left _ _
      · exact ih _ c hmem
    · simp at hc

theorem drainChunks_chunk_bound {α : Type} (rows : List α) (chunkSize : Nat)
    (hPos : chunkSize > 0) (c : List α) (hc : c ∈ drainChunks rows chunkSize) :
    1 ≤ c.length ∧ c.length ≤ chunkSize := by
  have hNe : (chunkSize == 0) = false := by
    cases chunkSize with
    | zero => omega
    | succ _ => rfl
  simp only [drainChunks, hNe, Bool.false_eq_true, ↓reduceIte] at hc
  exact drainChunksAux_chunk_bound rows chunkSize hPos rows.length 0 c hc

private theorem drainChunksAux_take_flatten {α : Type} (rows : List α) (chunkSize : Nat)
    (hPos : chunkSize > 0) :
    ∀ (fuel pos k : Nat), rows.length - pos ≤ fuel →
      ((drainChunksAux rows chunkSize fuel pos).take k).flatten =
        (rows.drop pos).take (k * chunkSize) := by
  intro fuel
  induction fuel with
  | zero =>
    intro pos k hle
    have hge : rows.length ≤ pos := by omega
    simp [drainChunksAux, List.drop_eq_nil_of_le hge]
  | succ f ih =>
    intro pos k hle
    cases k with
    | zero => simp
    | succ k' =>
      simp only [drainChunksAux]
      split
      · rename_i hlt
        simp only [fetchChunk, List.take_succ_cons, List.flatten_cons]
        have hChunkPos : 0 < ((rows.drop pos).take chunkSize).length := by
          rw [List.length_take, List.length_drop]
          omega
        have hNextLe : rows.length - (pos + ((rows.drop pos).take chunkSize).length) ≤ f := by
          omega
        rw [ih (pos + ((rows.drop pos).take chunkSize).length) k' hNextLe]
        have hMul : (k' + 1) * chunkSize = chunkSize + k' * chunkSize := by
          rw [Nat.add_mul, Nat.one_mul, Nat.add_comm]
        rw [hMul]
        by_cases hrem : chunkSize ≤ (rows.drop pos).length
        · have hLenEq : ((rows.drop pos).take chunkSize).length = chunkSize := by
            rw [List.length_take]
            exact Nat.min_eq_left hrem
          rw [hLenEq, list_drop_add]
          simp [List.take_add]
        · have hgt : (rows.drop pos).length ≤ chunkSize := Nat.le_of_not_le hrem
          have hLenEq : ((rows.drop pos).take chunkSize).length = (rows.drop pos).length := by
            rw [List.length_take]
            exact Nat.min_eq_right hgt
          rw [hLenEq, list_drop_add, List.drop_eq_nil_of_le (Nat.le_refl _)]
          simp only [List.take_nil, List.append_nil]
          rw [List.take_of_length_le hgt, List.take_of_length_le (by omega)]
      · rename_i hge
        have hle2 : rows.length ≤ pos := Nat.le_of_not_lt hge
        simp [List.drop_eq_nil_of_le hle2]

theorem drainChunks_early_stop_prefix {α : Type} (rows : List α) (chunkSize k : Nat)
    (hPos : chunkSize > 0) :
    ((drainChunks rows chunkSize).take k).flatten = rows.take (k * chunkSize) := by
  have hNe : (chunkSize == 0) = false := by
    cases chunkSize with
    | zero => omega
    | succ _ => rfl
  simp only [drainChunks, hNe, Bool.false_eq_true, ↓reduceIte]
  have hEq := drainChunksAux_take_flatten rows chunkSize hPos rows.length 0 k (by omega)
  simpa using hEq

theorem drainChunks_zero_empty {α : Type} (rows : List α) :
    drainChunks rows 0 = [] := by
  simp [drainChunks]

/-! ### Part 2: Cursor Close Idempotence & Early-Exit Cleanup Safety Proofs -/

theorem closeCursor_idempotent_state (st : CursorState) :
    (closeCursor (closeCursor st).1).1 = (closeCursor st).1 := by
  cases st with
  | mk isOpen withHold txState =>
    cases isOpen <;> cases withHold <;> cases txState <;> rfl

theorem closeCursor_idempotent_action (st : CursorState) :
    (closeCursor (closeCursor st).1).2 = .noop := by
  cases st with
  | mk isOpen withHold txState =>
    cases isOpen <;> cases withHold <;> cases txState <;> rfl

theorem closeCursor_never_sends_in_aborted_tx (isOpen withHold : Bool) :
    let res := closeCursor { isOpen := isOpen, withHold := withHold, txState := .aborted }
    res.1.isOpen = false ∧ res.2 = .noop := by
  cases isOpen <;> cases withHold <;> decide

theorem closeCursor_without_hold_idle_noop (isOpen : Bool) :
    let res := closeCursor { isOpen := isOpen, withHold := false, txState := .idle }
    res.1.isOpen = false ∧ res.2 = .noop := by
  cases isOpen <;> decide

theorem closeCursor_with_hold_idle_sends_close :
    let res := closeCursor { isOpen := true, withHold := true, txState := .idle }
    res.1.isOpen = false ∧ res.2 = .sendClose := by
  decide

theorem early_exit_cleanup_always_closes (withHold : Bool) (txState : TxState) :
    (closeCursor (declareCursor withHold txState)).1.isOpen = false := by
  cases withHold <;> cases txState <;> rfl

theorem tx_end_closes_non_hold_preserves_hold (txState : TxState) :
    (onTxEnd (declareCursor false txState)).isOpen = false ∧
    (onTxEnd (declareCursor true txState)).isOpen = true := by
  cases txState <;> decide

theorem disable_server_side_cursors_routes_client (hasName : Bool) :
    selectCursorMode true hasName = .clientBuffered := by
  cases hasName <;> rfl

/-! ### Part 3: PostgreSQL COPY BINARY Eligibility & Frame Proofs -/

theorem copyBinary_never_drops_returning_pk (cfg : BulkCreateConfig)
    (h : canUseCopyBinary cfg = true) :
    cfg.needsReturningPk = false := by
  unfold canUseCopyBinary at h
  cases hRet : cfg.needsReturningPk
  · rfl
  · simp [hRet] at h

theorem copyBinary_never_drops_db_default (cfg : BulkCreateConfig)
    (h : canUseCopyBinary cfg = true) :
    cfg.hasDbDefaultReadback = false := by
  unfold canUseCopyBinary at h
  cases hDef : cfg.hasDbDefaultReadback
  · rfl
  · simp [hDef] at h

theorem copyBinary_never_ignores_or_updates_conflicts (cfg : BulkCreateConfig)
    (h : canUseCopyBinary cfg = true) :
    cfg.ignoreConflicts = false ∧ cfg.updateConflicts = false := by
  unfold canUseCopyBinary at h
  constructor
  · cases hIgn : cfg.ignoreConflicts
    · rfl
    · simp [hIgn] at h
  · cases hUpd : cfg.updateConflicts
    · rfl
    · simp [hUpd] at h

theorem copyBinary_never_bypasses_custom_presave (cfg : BulkCreateConfig)
    (h : canUseCopyBinary cfg = true) :
    cfg.hasCustomPreSaveOrFile = false := by
  unfold canUseCopyBinary at h
  cases hCust : cfg.hasCustomPreSaveOrFile
  · rfl
  · simp [hCust] at h

theorem copyBinary_respects_prepare_threshold_none_and_min_batch (cfg : BulkCreateConfig)
    (h : canUseCopyBinary cfg = true) :
    cfg.prepareThresholdDisabled = false ∧ cfg.batchSize ≥ cfg.minCopyBatch := by
  unfold canUseCopyBinary at h
  constructor
  · cases hPt : cfg.prepareThresholdDisabled
    · rfl
    · simp [hPt] at h
  · simp only [Bool.and_eq_true, decide_eq_true_eq] at h
    exact h.2

theorem copyBinary_and_fastUnnest_disjoint (cfg : BulkCreateConfig) :
    ¬ (canUseCopyBinary cfg = true ∧ canUseFastUnnest cfg = true) := by
  intro ⟨hCopy, hUnnest⟩
  have hNoPk := copyBinary_never_drops_returning_pk cfg hCopy
  unfold canUseFastUnnest at hUnnest
  simp [hNoPk] at hUnnest

theorem copyBinary_frame_header_trailer {α : Type} (rows : List α) :
    let frame := buildCopyFrame rows
    frame.headerLen = 19 ∧ frame.trailerLen = 2 ∧ frame.rows.length = rows.length := by
  simp [buildCopyFrame]

/-! ### Part 4: UNNEST RETURNING Row-Order PK Assignment Proofs -/

theorem assignReturnedPks_length {α : Type}
    (objs : List (BulkObj α)) (pks : List Nat) (dbAlias : String) :
    (assignReturnedPks objs pks dbAlias).length = min objs.length pks.length := by
  induction objs generalizing pks with
  | nil => simp [assignReturnedPks]
  | cons o os ih =>
    cases pks with
    | nil => simp [assignReturnedPks]
    | cons p ps =>
      simp only [assignReturnedPks, List.length_cons, ih ps]
      omega

theorem assignReturnedPks_preserves_order_and_pk {α : Type}
    (objs : List (BulkObj α)) (pks : List Nat) (dbAlias : String)
    (hLen : objs.length = pks.length) :
    ∀ (i : Nat) (hi : i < objs.length),
      let res := assignReturnedPks objs pks dbAlias
      have hRes : i < res.length := by
        rw [assignReturnedPks_length, ← hLen, Nat.min_self]
        exact hi
      have hPk : i < pks.length := by omega
      res[i]'hRes = {
        payload := (objs[i]'hi).payload,
        pk := some (pks[i]'hPk),
        adding := false,
        db := dbAlias
      } := by
  induction objs generalizing pks with
  | nil =>
    intro i hi
    simp at hi
  | cons o os ih =>
    cases pks with
    | nil =>
      simp at hLen
    | cons p ps =>
      intro i hi
      cases i with
      | zero =>
        simp [assignReturnedPks]
      | succ i' =>
        have hSub : os.length = ps.length := by
          simp at hLen
          exact hLen
        have hi' : i' < os.length := by
          simp at hi
          omega
        simpa [assignReturnedPks] using ih ps hSub i' hi'

theorem assignReturnedPks_pks_map_eq {α : Type}
    (objs : List (BulkObj α)) (pks : List Nat) (dbAlias : String)
    (hLen : objs.length = pks.length) :
    (assignReturnedPks objs pks dbAlias).map (·.pk) = pks.map some := by
  induction objs generalizing pks with
  | nil =>
    cases pks with
    | nil => rfl
    | cons _ _ => simp at hLen
  | cons o os ih =>
    cases pks with
    | nil => simp at hLen
    | cons p ps =>
      simp only [assignReturnedPks, List.map_cons]
      congr 1
      apply ih ps
      simp at hLen
      exact hLen

theorem assignReturnedPks_all_saved {α : Type}
    (objs : List (BulkObj α)) (pks : List Nat) (dbAlias : String)
    (x : BulkObj α) (hx : x ∈ assignReturnedPks objs pks dbAlias) :
    x.adding = false ∧ x.db = dbAlias ∧ x.pk.isSome = true := by
  induction objs generalizing pks with
  | nil => simp [assignReturnedPks] at hx
  | cons o os ih =>
    cases pks with
    | nil => simp [assignReturnedPks] at hx
    | cons p ps =>
      simp only [assignReturnedPks, List.mem_cons] at hx
      rcases hx with rfl | hmem
      · simp
      · exact ih ps hmem

#print axioms drainChunks_flatten_eq
#print axioms drainChunks_chunk_bound
#print axioms drainChunks_early_stop_prefix
#print axioms closeCursor_idempotent_state
#print axioms closeCursor_idempotent_action
#print axioms closeCursor_never_sends_in_aborted_tx
#print axioms early_exit_cleanup_always_closes
#print axioms copyBinary_never_drops_returning_pk
#print axioms copyBinary_never_drops_db_default
#print axioms copyBinary_never_ignores_or_updates_conflicts
#print axioms assignReturnedPks_preserves_order_and_pk
#print axioms assignReturnedPks_pks_map_eq

end Stochelo.Wave16StreamingCopy
