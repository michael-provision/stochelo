import Stochelo.ProdParityWire

namespace Stochelo.ProdParityWire

/-!
# Production Parity & Wire Reliability Proofs

Formal verification of wire error propagation, prefetch traversal, binding, timestamp, backup, and vendor-guard invariants (zero unproven goals,
standard Lean 4 axioms only).
-/

/-! ### Part 1 Proofs: PostgreSQL Direct-Wire Error Propagation & Savepoint Recovery -/

theorem pg_wire_in_tx_db_error_always_propagates (err : PgWireErrKind)
    (hdb : isDbError err = true) :
    classifyPgWireAction true err = .propagateDbError := by
  unfold classifyPgWireAction
  simp [hdb]

theorem pg_wire_lock_not_available_propagates (inTx : Bool) :
    classifyPgWireAction inTx .dbLockNotAvailable = .propagateDbError := by
  unfold classifyPgWireAction isDbError isPrepareTypeMismatch
  cases inTx <;> rfl

theorem pg_wire_autocommit_prepare_mismatch_falls_back :
    classifyPgWireAction false .dbPrepareTypeMismatch = .fallbackToCursor := by
  rfl

theorem pg_wire_client_unsupported_falls_back (inTx : Bool) :
    classifyPgWireAction inTx .clientUnsupported = .fallbackToCursor := by
  unfold classifyPgWireAction isDbError
  cases inTx <;> rfl

theorem pg_wire_in_tx_error_then_savepoint_rollback_recovers
    (d : Nat) (err : PgWireErrKind) (hdb : isDbError err = true) :
    let st0 : PgTxState := { inTx := true, txAborted := false, savepointDepth := d + 1 }
    let (st1, act) := applyPgWireQueryError st0 err
    let st2 := applySavepointRollback st1
    act = .propagateDbError ∧ st1.txAborted = true ∧ st2.txAborted = false ∧ st2.savepointDepth = d := by
  simp [applyPgWireQueryError, applySavepointRollback, classifyPgWireAction, hdb]

/-! ### Part 2 Proofs: Nested Explicit Prefetch vs Auto-Manager Cycle Guard -/

theorem explicit_prefetch_reused_edge_still_follows
    (qid : Nat) (edge : EdgeKey) (followedAuto : List EdgeKey) (followedExp : List Nat)
    (hfresh : followedExp.contains qid = false) :
    shouldFollowPrefetchExtra (some qid) edge followedAuto followedExp = true := by
  dsimp only [shouldFollowPrefetchExtra]
  rw [hfresh]
  rfl

theorem explicit_prefetch_does_not_pollute_auto_edges
    (qid : Nat) (edge : EdgeKey) (followedAuto : List EdgeKey) (followedExp : List Nat) :
    (nextFollowedSets (some qid) edge followedAuto followedExp).1 = followedAuto := by
  rfl

theorem auto_manager_cycle_terminates_on_revisit
    (edge : EdgeKey) (followedAuto : List EdgeKey) (followedExp : List Nat) :
    let (nextAuto, nextExp) := nextFollowedSets none edge followedAuto followedExp
    shouldFollowPrefetchExtra none edge nextAuto nextExp = false := by
  simp [nextFollowedSets, shouldFollowPrefetchExtra]

theorem explicit_prefetch_self_cycle_still_terminates
    (qid : Nat) (edge : EdgeKey) (followedAuto : List EdgeKey) (followedExp : List Nat) :
    let (nextAuto, nextExp) := nextFollowedSets (some qid) edge followedAuto followedExp
    shouldFollowPrefetchExtra (some qid) edge nextAuto nextExp = false := by
  simp [nextFollowedSets, shouldFollowPrefetchExtra]

/-! ### Part 3 Proofs: PostgreSQL Utility/DDL Client-Side Parameter Binding -/

theorem pg_create_function_with_params_uses_client_binding :
    shouldUsePgClientSideBinding true false "CREATE" true = true := by
  rfl

theorem pg_explain_execute_with_params_uses_client_binding :
    shouldUsePgClientSideBinding true false "EXPLAIN" false = true := by
  rfl

theorem pg_select_plain_uses_server_binding :
    shouldUsePgClientSideBinding true false "SELECT" false = false := by
  rfl

theorem pg_explicit_server_side_binding_respected (kw : String) (dollar : Bool) :
    shouldUsePgClientSideBinding true true kw dollar = false := by
  simp [shouldUsePgClientSideBinding]

theorem pg_no_params_skips_client_compose (ssb : Bool) (kw : String) (dollar : Bool) :
    shouldUsePgClientSideBinding false ssb kw dollar = false := by
  simp [shouldUsePgClientSideBinding]

/-! ### Part 4 Proofs: Bulk `auto_now` Timestamp Allocation -/

theorem bulk_timestamps_preserve_length (mode : ClockMode) (raws : List Nat) :
    (allocBulkTimestamps mode raws).length = raws.length := by
  unfold allocBulkTimestamps
  suffices ∀ p, (allocBulkTimestampsAux mode p raws).length = raws.length from this none
  induction raws with
  | nil => intro p; rfl
  | cons r rs ih =>
    intro p
    cases mode <;> simp [allocBulkTimestampsAux, ih]

theorem bulk_timestamps_frozen_all_equal (ts : Nat) (raws : List Nat) :
    ∀ x ∈ allocBulkTimestamps (.frozen ts) raws, x = ts := by
  unfold allocBulkTimestamps
  suffices ∀ p x, x ∈ allocBulkTimestampsAux (.frozen ts) p raws → x = ts from this none
  induction raws with
  | nil => intro _ _ h; cases h
  | cons r rs ih =>
    intro p x hx
    simp [allocBulkTimestampsAux] at hx
    rcases hx with rfl | htail
    · rfl
    · exact ih (some ts) x htail

private theorem bulk_timestamps_ticking_gt_prev (raws : List Nat) :
    ∀ p, (∀ x ∈ allocBulkTimestampsAux .ticking (some p) raws, p < x) ∧
         strictlyIncreasing (allocBulkTimestampsAux .ticking (some p) raws) := by
  induction raws with
  | nil =>
    intro p
    refine ⟨?_, trivial⟩
    intro x hx
    cases hx
  | cons r rs ih =>
    intro p
    let c := if r > p then r else p + 1
    have hpc : p < c := by
      dsimp [c]
      split
      · assumption
      · exact Nat.lt_succ_self p
    have hrec := ih c
    have hmem : ∀ x ∈ c :: allocBulkTimestampsAux .ticking (some c) rs, p < x := by
      intro x hx
      cases hx with
      | head => exact hpc
      | tail _ htail => exact Nat.lt_trans hpc (hrec.1 x htail)
    have hinc : strictlyIncreasing (c :: allocBulkTimestampsAux .ticking (some c) rs) := by
      cases hrs : allocBulkTimestampsAux .ticking (some c) rs with
      | nil => trivial
      | cons y ys =>
        have hcy : c < y := hrec.1 y (by rw [hrs]; exact List.Mem.head _)
        have hys : strictlyIncreasing (y :: ys) := by rw [← hrs]; exact hrec.2
        exact ⟨hcy, hys⟩
    simpa [allocBulkTimestampsAux, c] using And.intro hmem hinc

theorem bulk_timestamps_ticking_strictly_increasing (raws : List Nat) :
    strictlyIncreasing (allocBulkTimestamps .ticking raws) := by
  unfold allocBulkTimestamps
  cases raws with
  | nil => trivial
  | cons r rs =>
    simp only [allocBulkTimestampsAux]
    have hrec := bulk_timestamps_ticking_gt_prev rs r
    cases hrs : allocBulkTimestampsAux .ticking (some r) rs with
    | nil => trivial
    | cons y ys =>
      have hry : r < y := hrec.1 y (by rw [hrs]; exact List.Mem.head _)
      have hys : strictlyIncreasing (y :: ys) := by rw [← hrs]; exact hrec.2
      exact ⟨hry, hys⟩

/-! ### Part 5 Proofs: SQLite Progress Interrupt & Online Backup Routing -/

theorem sqlite_interrupt_never_falls_back :
    classifySqliteWireAction .interrupted = .propagateOperationalInterrupt := by
  rfl

theorem sqlite_non_interrupt_falls_back :
    classifySqliteWireAction .otherQueryError = .fallbackToCursor ∧
    classifySqliteWireAction .coercionFailed = .fallbackToCursor := by
  exact ⟨rfl, rfl⟩

theorem sqlite_backup_handles_all_valid_targets :
    selectSqliteBackupStrategy .rustSession = .directSessionBackup ∧
    selectSqliteBackupStrategy (.stdlibFile false) = .directPathBackup ∧
    selectSqliteBackupStrategy (.stdlibFile true) = .stagedTempFileBackup ∧
    selectSqliteBackupStrategy .stdlibMemory = .stagedTempFileBackup ∧
    selectSqliteBackupStrategy .unknown = .rejectTypeError := by
  exact ⟨rfl, rfl, rfl, rfl, rfl⟩

/-! ### Part 6 Proofs: Unified Session-Vendor Compatibility Guard -/

theorem mocked_pg_vendor_on_sqlite_session_rejected :
    sessionMatchesVendor .sqlite .postgres = false ∧
    canReadPgSessionTimezone .sqlite .postgres = false := by
  exact ⟨rfl, rfl⟩

theorem mocked_sqlite_vendor_on_pg_session_rejected :
    sessionMatchesVendor .postgres .sqlite = false := by
  rfl

theorem matching_vendor_sessions_accepted :
    sessionMatchesVendor .sqlite .sqlite = true ∧
    sessionMatchesVendor .postgres .postgres = true ∧
    canReadPgSessionTimezone .postgres .postgres = true := by
  exact ⟨rfl, rfl, rfl⟩

theorem mocked_vendor_dialect_mismatch_rejected :
    nativeVendorSupported .postgres (some .sqlite) (some .sqlite) = false ∧
    nativeVendorSupported .postgres (some .postgres) (some .sqlite) = false ∧
    nativeVendorSupported .sqlite (some .postgres) (some .postgres) = false ∧
    nativeVendorSupported .sqlite (some .sqlite) (some .postgres) = false ∧
    nativeVendorSupported .other none none = false := by
  exact ⟨rfl, rfl, rfl, rfl, rfl⟩

theorem consistent_vendor_dialect_accepted :
    nativeVendorSupported .sqlite (some .sqlite) (some .sqlite) = true ∧
    nativeVendorSupported .postgres (some .postgres) (some .postgres) = true ∧
    nativeVendorSupported .sqlite none none = true ∧
    nativeVendorSupported .postgres none none = true := by
  exact ⟨rfl, rfl, rfl, rfl⟩

end Stochelo.ProdParityWire
