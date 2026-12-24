import Stochelo.MigrationFlush

namespace Stochelo.MigrationFlush

/-! ### Part 1 Proofs: SQLite Shared-Memory URI Interop Bridge -/

theorem sqlite_bridge_restores_populated_shared_memory :
    decideSqliteSharedMemBridge true true true = .restoreFromStdlib := by
  rfl

theorem sqlite_bridge_never_overwrites_populated_rust_db (stdlibNonEmpty : Bool) :
    decideSqliteSharedMemBridge true false stdlibNonEmpty = .noopAlreadyPopulated := by
  rfl

theorem sqlite_bridge_ignores_non_shared_memory (rustEmpty stdlibNonEmpty : Bool) :
    decideSqliteSharedMemBridge false rustEmpty stdlibNonEmpty = .noopNotSharedMemory := by
  rfl

/-! ### Part 2 Proofs: PostgreSQL Prepared Statement Cache Invalidation -/

theorem delete_and_lock_flush_preserves_prepared_stmts :
    multiStmtInvalidatesPrepared [.lockOrSetConstraints, .deleteOrTruncate, .deleteOrTruncate] = false := by
  rfl

theorem ddl_in_multi_stmt_invalidates_prepared_stmts (prefixStmts suffixStmts : List PgSqlStmtKind) :
    multiStmtInvalidatesPrepared (prefixStmts ++ (.ddlAlterOrDrop :: suffixStmts)) = true := by
  unfold multiStmtInvalidatesPrepared
  simp [List.any_append, stmtInvalidatesPrepared]

theorem deallocate_in_multi_stmt_invalidates_prepared_stmts (prefixStmts suffixStmts : List PgSqlStmtKind) :
    multiStmtInvalidatesPrepared (prefixStmts ++ (.deallocateOrDiscard :: suffixStmts)) = true := by
  unfold multiStmtInvalidatesPrepared
  simp [List.any_append, stmtInvalidatesPrepared]

/-! ### Part 3 Proofs: PostgreSQL Smart Non-Empty Flush Soundness -/

theorem smart_flush_respects_reset_sequences (debugOrWrapped inAtomic : Bool) (tables : List TableFlushMeta) :
    selectPgFlushStrategy true debugOrWrapped inAtomic tables = .fallbackTruncate := by
  rfl

theorem smart_flush_respects_debug_or_wrappers (resetSeq inAtomic : Bool) (tables : List TableFlushMeta) :
    selectPgFlushStrategy resetSeq true inAtomic tables = .fallbackTruncate := by
  cases resetSeq <;> rfl

theorem smart_flush_respects_atomic_block (resetSeq debugOrWrapped : Bool) (tables : List TableFlushMeta) :
    selectPgFlushStrategy resetSeq debugOrWrapped true tables = .fallbackTruncate := by
  cases resetSeq <;> cases debugOrWrapped <;> rfl

theorem smart_flush_empties_every_table
    (resetSeq debugOrWrapped inAtomic : Bool)
    (tables : List TableFlushMeta) :
    ∀ t ∈ applyPgFlushStrategy (selectPgFlushStrategy resetSeq debugOrWrapped inAtomic tables) tables,
      t.rowCount = 0 := by
  unfold selectPgFlushStrategy
  by_cases hguard : (resetSeq || debugOrWrapped || inAtomic) = true
  · simp [hguard, applyPgFlushStrategy]
  · simp only [hguard, Bool.false_eq_true, ↓reduceIte]
    by_cases hsafe : tables.all (fun t => t.isDeleteSafe) = true
    · simp only [hsafe, ↓reduceIte]
      by_cases hemp : ((tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)).isEmpty = true
      · simp only [hemp, ↓reduceIte, applyPgFlushStrategy]
        intro t ht
        have hzero : ¬(t.rowCount > 0) := by
          intro hgt
          have hmem_filt : t ∈ tables.filter (fun x => decide (x.rowCount > 0)) := by
            simp [List.mem_filter, ht, hgt]
          have hmem_ne : t.tableId ∈ (tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId) :=
            List.mem_map_of_mem hmem_filt
          cases hne_cases : (tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId) with
          | nil =>
            rw [hne_cases] at hmem_ne
            cases hmem_ne
          | cons hd tl =>
            rw [hne_cases] at hemp
            simp at hemp
        exact Nat.eq_zero_of_not_pos hzero
      · simp only [hemp, Bool.false_eq_true, ↓reduceIte, applyPgFlushStrategy]
        intro t ht
        simp only [List.mem_map] at ht
        rcases ht with ⟨orig, horig_mem, rfl⟩
        by_cases hgt : orig.rowCount > 0
        · have hmem_filt : orig ∈ tables.filter (fun x => decide (x.rowCount > 0)) := by
            simp [List.mem_filter, horig_mem, hgt]
          have hmem_ne : orig.tableId ∈ (tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId) :=
            List.mem_map_of_mem hmem_filt
          have hcontains : ((tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId)).contains orig.tableId = true := by
            simp [hmem_ne]
          rw [hcontains]
          rfl
        · have hz : orig.rowCount = 0 := Nat.eq_zero_of_not_pos hgt
          by_cases hc : ((tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId)).contains orig.tableId = true
          · rw [hc]
            rfl
          · have hcf : ((tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId)).contains orig.tableId = false := by
              cases hval : ((tables.filter (fun x => decide (x.rowCount > 0))).map (fun x => x.tableId)).contains orig.tableId
              · rfl
              · exact False.elim (hc hval)
            rw [hcf]
            exact hz
    · simp [hsafe, applyPgFlushStrategy]

/-! ### Part 4 Proofs: Migration ProjectState Prefix-Checkpoint Soundness -/

theorem migration_prefix_checkpoint_composition
    (applyOne : Nat → Nat → Nat)
    (initState : Nat)
    (pref suff : List MigStep) :
    replaySteps applyOne initState (pref ++ suff) =
      replaySteps applyOne (replaySteps applyOne initState pref) suff := by
  induction pref generalizing initState with
  | nil => rfl
  | cons s rest ih =>
    simp only [List.cons_append, replaySteps]
    exact ih (applyOne initState s.stepId)

theorem custom_op_disables_prefix_caching (pref suff : List MigStep) (cid : Nat) :
    canCachePrefix (pref ++ ({ stepId := cid, purity := .customImpure } :: suff)) = false := by
  unfold canCachePrefix
  simp [List.all_append]

/-! ### Part 5 Proofs: O(1) Swappable Setting Map Equivalence -/

theorem indexed_swappable_lookup_equiv_linear
    (models : List SwappableEntry)
    (targetLower : String) :
    indexedSwappableLookup (buildSwappableIndex models) targetLower =
      linearSwappableLookup models targetLower := by
  induction models with
  | nil => rfl
  | cons m rest ih =>
    cases hsw : m.swappedLower with
    | none =>
      cases hsp : m.swappable with
      | none =>
        simp [buildSwappableIndex, linearSwappableLookup, hsw, hsp, ih]
      | some settingName =>
        simp only [buildSwappableIndex, linearSwappableLookup, indexedSwappableLookup, hsw, hsp]
        by_cases hlbl : (m.labelLower == targetLower) = true
        · simp [hlbl]
        · simp [hlbl, ih]
    | some sw =>
      cases hsp : m.swappable with
      | none =>
        simp [buildSwappableIndex, linearSwappableLookup, hsw, hsp, ih]
      | some settingName =>
        simp only [buildSwappableIndex, linearSwappableLookup, indexedSwappableLookup, hsw, hsp]
        by_cases h1 : (sw == targetLower) = true
        · simp [h1]
        · simp only [h1, Bool.false_eq_true, ↓reduceIte]
          by_cases h2 : (m.labelLower == targetLower) = true
          · simp [h2]
          · simp [h2, ih]

/-! ### Part 6 Proofs: Batched `emit_post_migrate_signal` Invariants -/

theorem batched_post_migrate_preserves_every_custom_receiver
    (receivers : List PostMigrateReceiverKind) (cid : Nat) :
    .custom cid ∈ batchedDispatchedCustomReceivers receivers ↔ .custom cid ∈ receivers := by
  unfold batchedDispatchedCustomReceivers
  simp [List.mem_filter, isCustomReceiver]

theorem batched_post_migrate_never_duplicates_existing_rows
    (required existing : List Nat) (k : Nat)
    (hex : k ∈ existing) :
    k ∉ collectMissingKeys required existing := by
  unfold collectMissingKeys
  simp [List.mem_filter, hex]

theorem batched_post_migrate_covers_every_required_row
    (required existing : List Nat) (k : Nat)
    (hreq : k ∈ required) :
    k ∈ existing ∨ k ∈ collectMissingKeys required existing := by
  by_cases h : k ∈ existing
  · exact Or.inl h
  · right
    unfold collectMissingKeys
    simp [List.mem_filter, hreq, h]

end Stochelo.MigrationFlush
