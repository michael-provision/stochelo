namespace Stochelo.Wave16StreamingCopy

/-!
# Wave 16 PostgreSQL Server-Side Streaming Cursors & Binary COPY / UNNEST Specifications

Executable formal models for Wave 16 Branch 2:
1. Server-side cursor chunked streaming (`DECLARE` / `FETCH FORWARD N` / `CLOSE`)
   with bounded chunk size and full result preservation.
2. Cursor lifecycle and close idempotence under active, idle, and aborted
   transactions, plus early-exit cleanup safety and `DISABLE_SERVER_SIDE_CURSORS`.
3. PostgreSQL `COPY ... FROM STDIN (FORMAT BINARY)` eligibility guards ensuring
   required `RETURNING` PKs, `db_default` readbacks, conflict clauses, custom hooks,
   and `prepare_threshold = None` are never violated.
4. Rust-encoded binary `UNNEST ... RETURNING` row-order PK assignment and
   model state finalization.
-/

/-! ### Part 1: Server-Side Cursor Chunked Streaming -/

def fetchChunk {α : Type} (rows : List α) (pos count : Nat) : List α × Nat :=
  let chunk := (rows.drop pos).take count
  (chunk, pos + chunk.length)

def drainChunksAux {α : Type} (rows : List α) (chunkSize : Nat) :
    Nat → Nat → List (List α)
  | 0, _ => []
  | fuel + 1, pos =>
    if pos < rows.length then
      let (chunk, nextPos) := fetchChunk rows pos chunkSize
      chunk :: drainChunksAux rows chunkSize fuel nextPos
    else
      []

def drainChunks {α : Type} (rows : List α) (chunkSize : Nat) : List (List α) :=
  if chunkSize == 0 then
    []
  else
    drainChunksAux rows chunkSize rows.length 0

/-! ### Part 2: Cursor Close Idempotence & Early-Exit Cleanup Safety -/

inductive TxState where
  | idle
  | active
  | aborted
  deriving DecidableEq, Repr

inductive CloseAction where
  | sendClose
  | noop
  deriving DecidableEq, Repr

inductive CursorMode where
  | serverSide
  | clientBuffered
  deriving DecidableEq, Repr

structure CursorState where
  isOpen : Bool
  withHold : Bool
  txState : TxState
  deriving DecidableEq, Repr

def selectCursorMode (disableServerSide : Bool) (hasName : Bool) : CursorMode :=
  if !disableServerSide && hasName then .serverSide else .clientBuffered

def declareCursor (withHold : Bool) (txState : TxState) : CursorState :=
  { isOpen := true, withHold := withHold, txState := txState }

def closeCursor (st : CursorState) : CursorState × CloseAction :=
  if !st.isOpen then
    (st, .noop)
  else
    let closedSt : CursorState := { st with isOpen := false }
    match st.txState with
    | .aborted => (closedSt, .noop)
    | .idle =>
      if st.withHold then (closedSt, .sendClose) else (closedSt, .noop)
    | .active => (closedSt, .sendClose)

def onTxEnd (st : CursorState) : CursorState :=
  if st.withHold then
    { st with txState := .idle }
  else
    { st with isOpen := false, txState := .idle }

/-! ### Part 3: PostgreSQL COPY BINARY Eligibility & Frame Structure -/

structure BulkCreateConfig where
  isUnifiedPg : Bool
  directDriverEnabled : Bool
  ignoreConflicts : Bool
  updateConflicts : Bool
  needsReturningPk : Bool
  hasDbDefaultReadback : Bool
  hasCustomPreSaveOrFile : Bool
  hasUnsupportedColType : Bool
  prepareThresholdDisabled : Bool
  batchSize : Nat
  minCopyBatch : Nat
  deriving DecidableEq, Repr

def canUseCopyBinary (cfg : BulkCreateConfig) : Bool :=
  cfg.isUnifiedPg
    && cfg.directDriverEnabled
    && !cfg.ignoreConflicts
    && !cfg.updateConflicts
    && !cfg.needsReturningPk
    && !cfg.hasDbDefaultReadback
    && !cfg.hasCustomPreSaveOrFile
    && !cfg.hasUnsupportedColType
    && !cfg.prepareThresholdDisabled
    && decide (cfg.batchSize ≥ cfg.minCopyBatch)

def canUseFastUnnest (cfg : BulkCreateConfig) : Bool :=
  cfg.isUnifiedPg
    && cfg.directDriverEnabled
    && !cfg.ignoreConflicts
    && !cfg.updateConflicts
    && cfg.needsReturningPk
    && !cfg.hasDbDefaultReadback
    && !cfg.hasCustomPreSaveOrFile
    && !cfg.hasUnsupportedColType
    && decide (cfg.batchSize ≥ 2)

structure CopyFrame (α : Type) where
  headerLen : Nat
  rows : List α
  trailerLen : Nat
  deriving DecidableEq, Repr

def buildCopyFrame {α : Type} (rows : List α) : CopyFrame α :=
  { headerLen := 19, rows := rows, trailerLen := 2 }

/-! ### Part 4: UNNEST RETURNING Row-Order PK Assignment -/

structure BulkObj (α : Type) where
  payload : α
  pk : Option Nat
  adding : Bool
  db : String
  deriving DecidableEq, Repr

def assignReturnedPks {α : Type} : List (BulkObj α) → List Nat → String → List (BulkObj α)
  | [], _, _ => []
  | _, [], _ => []
  | obj :: objs, pk :: pks, dbAlias =>
    { payload := obj.payload, pk := some pk, adding := false, db := dbAlias }
      :: assignReturnedPks objs pks dbAlias

end Stochelo.Wave16StreamingCopy
