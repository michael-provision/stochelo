import Stochelo.WireV2
import Stochelo.WireExecProofs

namespace Stochelo

/-- Theorem 1: Inside an active `transaction.atomic()` block on a unified Rust backend,
direct wire reads observe the exact uncommitted writes made by Django on the shared
session, avoiding dual-connection transaction visibility divergence. -/
theorem sameSession_visibility_exact_in_atomic
    (st : UnifiedSessionState) (newRows : List Row)
    (hInTx : st.inTransaction = true) :
    let st' := applyUnifiedWrite st newRows
    observeUnifiedWire st' = newRows ∧
    observeUnifiedWire st' = observeUnifiedDjango st' ∧
    st'.committed = st.committed := by
  simp [applyUnifiedWrite, observeUnifiedWire, observeUnifiedDjango, hInTx]

/-- Theorem 2: Rolling back a nested savepoint restores the exact pre-savepoint state
while preserving all outer transaction writes and leaving committed state untouched. -/
theorem savepoint_rollback_restores_state
    (st : UnifiedSessionState) (sid : String)
    (outerRows innerRows : List Row)
    (hInTx : st.inTransaction = true) :
    let st1 := applyUnifiedWrite st outerRows
    let st2 := createUnifiedSavepoint st1 sid
    let st3 := applyUnifiedWrite st2 innerRows
    let st4 := rollbackToUnifiedSavepoint st3 sid
    observeUnifiedWire st4 = outerRows ∧
    observeUnifiedDjango st4 = outerRows ∧
    st4.committed = st.committed ∧
    st4.inTransaction = true := by
  simp [applyUnifiedWrite, createUnifiedSavepoint, rollbackToUnifiedSavepoint,
    rollbackSavepointStack, observeUnifiedWire, observeUnifiedDjango, hInTx]

private theorem stepInnerTxOp_preserves_committed_and_inTx
    (st : UnifiedSessionState) (op : InnerTxOp)
    (hInTx : st.inTransaction = true) :
    (stepInnerTxOp st op).committed = st.committed ∧
    (stepInnerTxOp st op).inTransaction = true := by
  cases op with
  | write rows =>
    simp [stepInnerTxOp, applyUnifiedWrite, hInTx]
  | savepoint sid =>
    simp [stepInnerTxOp, createUnifiedSavepoint, hInTx]
  | rollbackToSavepoint sid =>
    unfold stepInnerTxOp rollbackToUnifiedSavepoint
    cases h : rollbackSavepointStack sid st.savepoints with
    | none => simp [h, hInTx]
    | some p => simp [h, hInTx]
  | releaseSavepoint sid =>
    simp [stepInnerTxOp, releaseUnifiedSavepoint, hInTx]

private theorem runInnerTxOps_preserves_committed_and_inTx
    (ops : List InnerTxOp) (st : UnifiedSessionState)
    (hInTx : st.inTransaction = true) :
    (runInnerTxOps st ops).committed = st.committed ∧
    (runInnerTxOps st ops).inTransaction = true := by
  induction ops generalizing st with
  | nil =>
    exact ⟨rfl, hInTx⟩
  | cons op rest ih =>
    simp only [runInnerTxOps, List.foldl_cons]
    have hStep := stepInnerTxOp_preserves_committed_and_inTx st op hInTx
    have hRest := ih (stepInnerTxOp st op) hStep.2
    exact ⟨hRest.1.trans hStep.1, hRest.2⟩

/-- Theorem 3: Rolling back the outer transaction after any sequence of uncommitted
writes, savepoints, savepoint rollbacks, and savepoint releases restores the exact
initial committed state and leaves the session well-formed. -/
theorem outer_rollback_restores_committed
    (st : UnifiedSessionState) (ops : List InnerTxOp) :
    let stAfter := rollbackUnifiedTx (runInnerTxOps (beginUnifiedTx st) ops)
    stAfter.committed = st.committed ∧
    observeUnifiedWire stAfter = st.committed ∧
    observeUnifiedDjango stAfter = st.committed ∧
    stAfter.inTransaction = false ∧
    stAfter.savepoints = [] ∧
    unifiedSessionWellFormed stAfter := by
  have hBegin : (beginUnifiedTx st).inTransaction = true := rfl
  have hInv := runInnerTxOps_preserves_committed_and_inTx ops (beginUnifiedTx st) hBegin
  have hComm : (runInnerTxOps (beginUnifiedTx st) ops).committed = st.committed := hInv.1
  simp [rollbackUnifiedTx, observeUnifiedWire, observeUnifiedDjango,
    unifiedSessionWellFormed, hComm]

/-- Theorem 4: Committing an active transaction promotes all buffered active writes
to the committed state and leaves the session well-formed outside a transaction. -/
theorem commit_persists_to_committed
    (st : UnifiedSessionState) (newRows : List Row) :
    let stTx := applyUnifiedWrite (beginUnifiedTx st) newRows
    let stCommitted := commitUnifiedTx stTx
    stCommitted.committed = newRows ∧
    observeUnifiedWire stCommitted = newRows ∧
    observeUnifiedDjango stCommitted = newRows ∧
    stCommitted.inTransaction = false ∧
    unifiedSessionWellFormed stCommitted := by
  simp [beginUnifiedTx, applyUnifiedWrite, commitUnifiedTx,
    observeUnifiedWire, observeUnifiedDjango, unifiedSessionWellFormed]

private theorem asyncWireHydrateRow_eq_directWireHydrateRow :
    ∀ (specs : List WireColSpec) (buf : List WireVal),
      asyncWireHydrateRow specs buf = directWireHydrateRow specs buf
  | [], [] => rfl
  | [], _ :: _ => rfl
  | _ :: _, [] => rfl
  | spec :: sRest, cell :: cRest => by
    simp only [asyncWireHydrateRow, directWireHydrateRow]
    congr 1
    exact asyncWireHydrateRow_eq_directWireHydrateRow sRest cRest

/-- Theorem 5: Native async `tokio-postgres` wire hydration produces identical
results to both sync direct wire hydration and DB-API tuple hydration across all
rows and primitive column types. -/
theorem asyncWire_eq_syncWire
    (specs : List WireColSpec) (rows : List (List WireVal)) :
    asyncWireHydrateRows specs rows = directWireHydrateRows specs rows ∧
    asyncWireHydrateRows specs rows = dbapiHydrateRows specs rows := by
  have hSync : asyncWireHydrateRows specs rows = directWireHydrateRows specs rows := by
    unfold asyncWireHydrateRows directWireHydrateRows
    induction rows with
    | nil => rfl
    | cons r rest ih =>
      simp only [List.map_cons, asyncWireHydrateRow_eq_directWireHydrateRow, ih]
  exact ⟨hSync, hSync.trans (directWireHydrate_eq_dbapiHydrate specs rows)⟩

/-- Theorem 6: Concurrent read-only async queries on a committed snapshot commute
and produce identical results regardless of completion interleaving, leaving the
committed snapshot unchanged. -/
theorem concurrent_read_order_independent
    (snap : List Row) (q1 q2 : ReadOnlyQuery) :
    execPairForward snap q1 q2 = execPairReversed snap q1 q2 ∧
    (execPairForward snap q1 q2).2 = snap := by
  simp [execPairForward, execPairReversed, execReadOnlyOnSnapshot]

/-- Theorem 7: For any batch of read-only queries and any completion order containing
a valid task index `idx`, the result recorded for `idx` equals `q snap` independently
of where `idx` completes in the interleaving. -/
theorem concurrent_batch_lookup_order_independent
    (snap : List Row) (tasks : List ReadOnlyQuery) (order : List Nat)
    (idx : Nat) (q : ReadOnlyQuery)
    (hMem : idx ∈ order) (hAt : tasks[idx]? = some q) :
    (idx, q snap) ∈ execBatchInOrder snap tasks order := by
  unfold execBatchInOrder
  rw [List.mem_map]
  refine ⟨idx, hMem, ?_⟩
  simp [hAt, execReadOnlyOnSnapshot]

/-- Theorem 8: Releasing a savepoint pops the savepoint frame while preserving
all uncommitted writes made inside the savepoint. -/
theorem savepoint_release_preserves_writes
    (st : UnifiedSessionState) (sid : String)
    (outerRows innerRows : List Row)
    (hInTx : st.inTransaction = true) :
    let st1 := applyUnifiedWrite st outerRows
    let st2 := createUnifiedSavepoint st1 sid
    let st3 := applyUnifiedWrite st2 innerRows
    let st4 := releaseUnifiedSavepoint st3 sid
    observeUnifiedWire st4 = innerRows ∧
    st4.savepoints = st.savepoints ∧
    st4.committed = st.committed := by
  simp [applyUnifiedWrite, createUnifiedSavepoint, releaseUnifiedSavepoint,
    releaseSavepointStack, observeUnifiedWire, hInTx]

/-- Theorem 9: Nested savepoints obey LIFO rollback semantics: rolling back an
inner savepoint `sid2` discards `rows2` while preserving `rows1`, and subsequently
rolling back outer savepoint `sid1` discards `rows1` while preserving `rows0`. -/
theorem nested_savepoints_lifo_restore
    (st : UnifiedSessionState) (sid1 sid2 : String)
    (rows0 rows1 rows2 : List Row)
    (hInTx : st.inTransaction = true) (hNeq : sid2 ≠ sid1) :
    let s0 := applyUnifiedWrite st rows0
    let sp1 := createUnifiedSavepoint s0 sid1
    let s1 := applyUnifiedWrite sp1 rows1
    let sp2 := createUnifiedSavepoint s1 sid2
    let s2 := applyUnifiedWrite sp2 rows2
    let rb2 := rollbackToUnifiedSavepoint s2 sid2
    let rb1 := rollbackToUnifiedSavepoint rb2 sid1
    observeUnifiedWire rb2 = rows1 ∧
    observeUnifiedWire rb1 = rows0 ∧
    rb1.committed = st.committed := by
  have hNeqBool : (sid2 == sid1) = false := beq_false_of_ne hNeq
  simp [applyUnifiedWrite, createUnifiedSavepoint, rollbackToUnifiedSavepoint,
    rollbackSavepointStack, observeUnifiedWire, hInTx, hNeqBool]

/-- Theorem 10: Bidirectional soundness proof for unified-backend direct wire
routing. Permits `in_atomic_block = true`, `autocommit = false`, and `:memory:` SQLite
whenever `isUnifiedRustBackend = true`, while keeping debug cursor, query logging,
execute wrapper, primitive column, converter, and parameter guards mandatory. -/
theorem routeUnifiedWire_sound (req : UnifiedWireRouteRequest) :
    routeUnifiedWire req = .directWire ↔
      req.directDriverEnabled = true ∧
      req.supportedVendor = true ∧
      (req.isUnifiedRustBackend = true ∨
        (req.notInAtomicBlock = true ∧
         req.autocommitEnabled = true ∧
         req.notMemorySqlite = true)) ∧
      req.notDebugCursor = true ∧
      req.notQueriesLogged = true ∧
      req.noExecuteWrappers = true ∧
      req.primitiveColumnsOnly = true ∧
      req.noCustomConverters = true ∧
      req.supportedParamsOnly = true := by
  unfold routeUnifiedWire sessionGuardsSatisfied
  cases req
  simp [Bool.or_eq_true, Bool.and_eq_true, and_assoc]

/-- Theorem 11: Unified-backend wire routing strictly extends standalone direct wire routing:
every standalone direct-wire-eligible request (with no active execute wrappers) remains
direct-wire-eligible regardless of whether a unified Rust backend is used. -/
theorem routeUnifiedWire_extends_directWire
    (req : DirectWireRouteRequest) (isUnified : Bool)
    (hDirect : routeDirectWire req = .directWire) :
    routeUnifiedWire {
      directDriverEnabled := req.directDriverEnabled
      supportedVendor := req.supportedVendor
      isUnifiedRustBackend := isUnified
      notInAtomicBlock := req.notInAtomicBlock
      autocommitEnabled := req.autocommitEnabled
      notMemorySqlite := req.notMemorySqlite
      notDebugCursor := req.notDebugCursor
      notQueriesLogged := req.notQueriesLogged
      noExecuteWrappers := true
      primitiveColumnsOnly := req.primitiveColumnsOnly
      noCustomConverters := req.noCustomConverters
      supportedParamsOnly := req.supportedParamsOnly
    } = .directWire := by
  rw [routeDirectWire_sound] at hDirect
  rw [routeUnifiedWire_sound]
  rcases hDirect with ⟨h1, h2, h3, h4, h5, h6, h7, h8, h9, h10⟩
  exact ⟨h1, h2, Or.inr ⟨h3, h4, h7⟩, h5, h6, rfl, h8, h9, h10⟩

/-- Theorem 12: Bidirectional soundness proof for async PostgreSQL wire pool routing. -/
theorem routeAsyncPgWire_sound (req : AsyncPgWireRouteRequest) :
    routeAsyncPgWire req = .directWire ↔
      req.directDriverEnabled = true ∧
      req.isPostgres = true ∧
      req.notInAtomicBlock = true ∧
      req.autocommitEnabled = true ∧
      req.notDebugCursor = true ∧
      req.notQueriesLogged = true ∧
      req.noExecuteWrappers = true ∧
      req.primitiveColumnsOnly = true ∧
      req.noCustomConverters = true ∧
      req.supportedParamsOnly = true := by
  unfold routeAsyncPgWire
  cases req
  simp

end Stochelo
