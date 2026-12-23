import Stochelo.Wave20SeqFlush

namespace Stochelo.Wave20SeqFlush

/-! ### Part 1 Proofs: Selective PostgreSQL `reset_sequences=True` Flush Soundness -/

private theorem empty_table_eq_zeroed (t : TableFlushState) (hz : t.rowCount = 0) :
    t = { t with rowCount := 0 } := by
  cases t
  simp only at hz
  subst hz
  rfl

private theorem unadvanced_seq_eq_reset (s : SeqFlushState) (hadv : isSequenceAdvanced s = false) :
    s = resetSeqState s := by
  unfold isSequenceAdvanced at hadv
  simp only [Bool.or_eq_false_iff, decide_eq_false_iff_not] at hadv
  rcases hadv with ⟨hcalled, hlast_ne⟩
  have hlast : s.lastValue = s.startValue := Decidable.of_not_not hlast_ne
  cases s
  simp only [resetSeqState] at hcalled hlast ⊢
  subst hcalled
  subst hlast
  rfl

private theorem selective_tables_eq_zeroed
    (tables : List TableFlushState) :
    let nonEmptyIds :=
      (tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)
    tables.map (fun t => if nonEmptyIds.contains t.tableId then { t with rowCount := 0 } else t)
      = tables.map (fun t => { t with rowCount := 0 }) := by
  intro nonEmptyIds
  apply List.map_congr_left
  intro t ht
  by_cases hgt : t.rowCount > 0
  · have hmem_filt : t ∈ tables.filter (fun x => decide (x.rowCount > 0)) := by
      simp [List.mem_filter, ht, hgt]
    have hmem_ids : t.tableId ∈ nonEmptyIds := List.mem_map_of_mem hmem_filt
    have hcont : nonEmptyIds.contains t.tableId = true := by
      simp [hmem_ids]
    rw [hcont]
    rfl
  · have hz : t.rowCount = 0 := Nat.eq_zero_of_not_pos hgt
    cases hcont : nonEmptyIds.contains t.tableId with
    | true => rfl
    | false => exact empty_table_eq_zeroed t hz

private theorem selective_seqs_eq_reset
    (seqs : List SeqFlushState) :
    let advSeqIds := (seqs.filter isSequenceAdvanced).map (fun s => s.seqId)
    seqs.map (fun s => if advSeqIds.contains s.seqId then resetSeqState s else s)
      = seqs.map resetSeqState := by
  intro advSeqIds
  apply List.map_congr_left
  intro s hs
  cases hadv : isSequenceAdvanced s with
  | true =>
    have hmem_filt : s ∈ seqs.filter isSequenceAdvanced := by
      simp [List.mem_filter, hs, hadv]
    have hmem_ids : s.seqId ∈ advSeqIds := List.mem_map_of_mem hmem_filt
    have hcont : advSeqIds.contains s.seqId = true := by
      simp [hmem_ids]
    rw [hcont]
    rfl
  | false =>
    cases hcont : advSeqIds.contains s.seqId with
    | true => rfl
    | false => exact unadvanced_seq_eq_reset s hadv

private theorem noop_tables_eq_zeroed
    (tables : List TableFlushState)
    (hemp : ((tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)).isEmpty = true) :
    tables = tables.map (fun t => { t with rowCount := 0 }) := by
  have hid : tables = tables.map id := by simp
  conv => lhs; rw [hid]
  apply List.map_congr_left
  intro t ht
  have hnotgt : ¬(t.rowCount > 0) := by
    intro hgt
    have hmem_filt : t ∈ tables.filter (fun x => decide (x.rowCount > 0)) := by
      simp [List.mem_filter, ht, hgt]
    have hmem_ids : t.tableId ∈ (tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId) :=
      List.mem_map_of_mem hmem_filt
    cases hne : (tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId) with
    | nil =>
      rw [hne] at hmem_ids
      cases hmem_ids
    | cons hd tl =>
      rw [hne] at hemp
      simp at hemp
  exact empty_table_eq_zeroed t (Nat.eq_zero_of_not_pos hnotgt)

private theorem noop_seqs_eq_reset
    (seqs : List SeqFlushState)
    (hemp : ((seqs.filter isSequenceAdvanced).map (fun s => s.seqId)).isEmpty = true) :
    seqs = seqs.map resetSeqState := by
  have hid : seqs = seqs.map id := by simp
  conv => lhs; rw [hid]
  apply List.map_congr_left
  intro s hs
  have hnotadv : isSequenceAdvanced s = false := by
    cases hadv : isSequenceAdvanced s with
    | false => rfl
    | true =>
      have hmem_filt : s ∈ seqs.filter isSequenceAdvanced := by
        simp [List.mem_filter, hs, hadv]
      have hmem_ids : s.seqId ∈ (seqs.filter isSequenceAdvanced).map (fun x => x.seqId) :=
        List.mem_map_of_mem hmem_filt
      cases hne : (seqs.filter isSequenceAdvanced).map (fun x => x.seqId) with
      | nil =>
        rw [hne] at hmem_ids
        cases hmem_ids
      | cons hd tl =>
        rw [hne] at hemp
        simp at hemp
  exact unadvanced_seq_eq_reset s hnotadv

theorem selective_seq_flush_exact_state_equiv
    (restartIdentity debugOrWrapped inAtomic : Bool)
    (tables : List TableFlushState)
    (seqs : List SeqFlushState) :
    applyPgSeqFlushStrategy restartIdentity
      (selectPgSeqFlushStrategy restartIdentity debugOrWrapped inAtomic tables seqs)
      tables seqs
    = fullTruncateState restartIdentity tables seqs := by
  unfold selectPgSeqFlushStrategy
  by_cases hguard : (debugOrWrapped || inAtomic || !(tables.all (fun t => t.isDeleteSafe))) = true
  · simp [hguard, applyPgSeqFlushStrategy, fullTruncateState]
  · simp only [hguard, Bool.false_eq_true, ↓reduceIte]
    cases restartIdentity with
    | false =>
      by_cases hclean :
          (((tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)).isEmpty &&
            ([] : List Nat).isEmpty) = true
      · simp only [Bool.false_eq_true, ↓reduceIte] at hclean ⊢
        simp only [hclean, ↓reduceIte, applyPgSeqFlushStrategy, fullTruncateState,
          Bool.false_eq_true]
        simp only [Bool.and_eq_true] at hclean
        have htabs := noop_tables_eq_zeroed tables hclean.1
        exact Prod.ext htabs rfl
      · simp only [Bool.false_eq_true, ↓reduceIte] at hclean ⊢
        simp only [hclean, Bool.false_eq_true, ↓reduceIte, applyPgSeqFlushStrategy,
          fullTruncateState]
        have htabs := selective_tables_eq_zeroed tables
        have hseqs : seqs.map (fun s => if ([] : List Nat).contains s.seqId then resetSeqState s else s) = seqs := by
          simp
        exact Prod.ext htabs hseqs
    | true =>
      by_cases hclean :
          (((tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)).isEmpty &&
            ((seqs.filter isSequenceAdvanced).map (fun s => s.seqId)).isEmpty) = true
      · simp only [↓reduceIte, hclean, applyPgSeqFlushStrategy, fullTruncateState]
        simp only [Bool.and_eq_true] at hclean
        have htabs := noop_tables_eq_zeroed tables hclean.1
        have hseqs := noop_seqs_eq_reset seqs hclean.2
        exact Prod.ext htabs hseqs
      · simp only [↓reduceIte, hclean, Bool.false_eq_true, applyPgSeqFlushStrategy,
          fullTruncateState]
        have htabs := selective_tables_eq_zeroed tables
        have hseqs := selective_seqs_eq_reset seqs
        exact Prod.ext htabs hseqs

theorem empty_after_delete_still_restarts_sequence
    (tid sid : Nat) (startVal lastVal : Int) :
    let t : TableFlushState := { tableId := tid, rowCount := 0, isDeleteSafe := true }
    let s : SeqFlushState := { seqId := sid, startValue := startVal, lastValue := lastVal, isCalled := true }
    selectPgSeqFlushStrategy true false false [t] [s] = .selectiveDeleteAndRestart [] [sid]
    ∧ applyPgSeqFlushStrategy true (selectPgSeqFlushStrategy true false false [t] [s]) [t] [s]
        = ([t], [{ seqId := sid, startValue := startVal, lastValue := startVal, isCalled := false }]) := by
  simp [selectPgSeqFlushStrategy, applyPgSeqFlushStrategy, isSequenceAdvanced, resetSeqState]

theorem rollback_advanced_sequence_restarts
    (tid sid : Nat) (startVal : Int) (delta : Int) :
    let t : TableFlushState := { tableId := tid, rowCount := 0, isDeleteSafe := true }
    let s : SeqFlushState := { seqId := sid, startValue := startVal, lastValue := startVal + delta, isCalled := true }
    applyPgSeqFlushStrategy true (selectPgSeqFlushStrategy true false false [t] [s]) [t] [s]
      = ([t], [{ seqId := sid, startValue := startVal, lastValue := startVal, isCalled := false }]) := by
  simp [selectPgSeqFlushStrategy, applyPgSeqFlushStrategy, isSequenceAdvanced, resetSeqState]

theorem uncalled_non_start_setval_restarts
    (tid sid : Nat) (startVal lastVal : Int) (hne : lastVal ≠ startVal) :
    let t : TableFlushState := { tableId := tid, rowCount := 0, isDeleteSafe := true }
    let s : SeqFlushState := { seqId := sid, startValue := startVal, lastValue := lastVal, isCalled := false }
    isSequenceAdvanced s = true
    ∧ applyPgSeqFlushStrategy true (selectPgSeqFlushStrategy true false false [t] [s]) [t] [s]
        = ([t], [{ seqId := sid, startValue := startVal, lastValue := startVal, isCalled := false }]) := by
  simp [selectPgSeqFlushStrategy, applyPgSeqFlushStrategy, isSequenceAdvanced, resetSeqState, hne]

theorem clean_tables_and_untouched_seqs_noop
    (tables : List TableFlushState)
    (seqs : List SeqFlushState)
    (hsafe : ∀ t ∈ tables, t.isDeleteSafe = true)
    (hempty : ∀ t ∈ tables, t.rowCount = 0)
    (huntouched : ∀ s ∈ seqs, s.isCalled = false ∧ s.lastValue = s.startValue) :
    selectPgSeqFlushStrategy true false false tables seqs = .noopAllClean := by
  have hall_safe : tables.all (fun t => t.isDeleteSafe) = true := by
    rw [List.all_eq_true]
    exact hsafe
  have hfilt_t : tables.filter (fun t => decide (t.rowCount > 0)) = [] := by
    rw [List.filter_eq_nil_iff]
    intro t ht
    have hz := hempty t ht
    simp [hz]
  have hfilt_s : seqs.filter isSequenceAdvanced = [] := by
    rw [List.filter_eq_nil_iff]
    intro s hs
    rcases huntouched s hs with ⟨hc, hl⟩
    simp [isSequenceAdvanced, hc, hl]
  simp [selectPgSeqFlushStrategy, hall_safe, hfilt_t, hfilt_s]

theorem guards_force_fallback_debug
    (restartIdentity inAtomic : Bool)
    (tables : List TableFlushState) (seqs : List SeqFlushState) :
    selectPgSeqFlushStrategy restartIdentity true inAtomic tables seqs = .fallbackTruncate := by
  rfl

theorem guards_force_fallback_atomic
    (restartIdentity debugOrWrapped : Bool)
    (tables : List TableFlushState) (seqs : List SeqFlushState) :
    selectPgSeqFlushStrategy restartIdentity debugOrWrapped true tables seqs = .fallbackTruncate := by
  cases debugOrWrapped <;> rfl

theorem unsafe_table_forces_fallback
    (restartIdentity debugOrWrapped inAtomic : Bool)
    (pref suff : List TableFlushState)
    (t : TableFlushState) (hunsafe : t.isDeleteSafe = false)
    (seqs : List SeqFlushState) :
    selectPgSeqFlushStrategy restartIdentity debugOrWrapped inAtomic (pref ++ t :: suff) seqs
      = .fallbackTruncate := by
  unfold selectPgSeqFlushStrategy
  simp [List.all_append, hunsafe]

/-! ### Part 2 Proofs: Prepared Statement & DDL Cache Preservation for `ALTER SEQUENCE ... RESTART` -/

theorem flush_safe_batch_preserves_prepared_and_ddl
    (stmts : List PgFlushSqlStmtKind)
    (honly : ∀ s ∈ stmts, isFlushSafeBatchStmt s = true) :
    multiStmtInvalidatesPreparedV2 stmts = false
    ∧ multiStmtChangesDdlMeta stmts = false := by
  constructor
  · unfold multiStmtInvalidatesPreparedV2
    rw [List.any_eq_false]
    intro s hs
    have hsafe := honly s hs
    cases s <;> simp [isFlushSafeBatchStmt, stmtInvalidatesPreparedV2] at hsafe ⊢
  · unfold multiStmtChangesDdlMeta
    rw [List.any_eq_false]
    intro s hs
    have hsafe := honly s hs
    cases s <;> simp [isFlushSafeBatchStmt, stmtChangesDdlMeta] at hsafe ⊢

theorem delete_and_alter_seq_restart_batch_preserves_caches :
    multiStmtInvalidatesPreparedV2
      [.lockOrSetConstraints, .deleteOrTruncate, .alterSequenceRestart, .selectSetval] = false
    ∧ multiStmtChangesDdlMeta
      [.lockOrSetConstraints, .deleteOrTruncate, .alterSequenceRestart, .selectSetval] = false := by
  exact ⟨rfl, rfl⟩

theorem alter_seq_schema_or_start_invalidates_both
    (pref suff : List PgFlushSqlStmtKind) :
    multiStmtInvalidatesPreparedV2 (pref ++ (.alterSequenceSchemaOrStart :: suff)) = true
    ∧ multiStmtChangesDdlMeta (pref ++ (.alterSequenceSchemaOrStart :: suff)) = true := by
  constructor
  · unfold multiStmtInvalidatesPreparedV2
    simp [List.any_append, stmtInvalidatesPreparedV2]
  · unfold multiStmtChangesDdlMeta
    simp [List.any_append, stmtChangesDdlMeta]

theorem alter_table_invalidates_both
    (pref suff : List PgFlushSqlStmtKind) :
    multiStmtInvalidatesPreparedV2 (pref ++ (.alterTableOrOtherDdl :: suff)) = true
    ∧ multiStmtChangesDdlMeta (pref ++ (.alterTableOrOtherDdl :: suff)) = true := by
  constructor
  · unfold multiStmtInvalidatesPreparedV2
    simp [List.any_append, stmtInvalidatesPreparedV2]
  · unfold multiStmtChangesDdlMeta
    simp [List.any_append, stmtChangesDdlMeta]

/-! ### Part 3 Proofs: SQLite Custom `OPTIONS["factory"]` Delegation -/

theorem sqlite_custom_factory_routes_to_stdlib_and_fallback (directDriverEnabled : Bool) :
    selectSqliteConnRoute true = .stdlibFactory
    ∧ selectSqliteCursorRoute (selectSqliteConnRoute true) = .djangoCursorWrapper
    ∧ selectSqliteWireRoute true directDriverEnabled = .dbapiFallback := by
  exact ⟨rfl, rfl, rfl⟩

theorem sqlite_default_routes_to_rust_session :
    selectSqliteConnRoute false = .rustSession
    ∧ selectSqliteCursorRoute (selectSqliteConnRoute false) = .rustDbapiCursor
    ∧ selectSqliteWireRoute false true = .directRustWire := by
  exact ⟨rfl, rfl, rfl⟩

end Stochelo.Wave20SeqFlush
