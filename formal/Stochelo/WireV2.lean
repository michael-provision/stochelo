import Stochelo.WireExec

namespace Stochelo

/-- Single-session unified database state shared between Django's DB backend and
Stochelo's direct Rust wire executor (`RustSqliteSession` / `RustPgSession`). -/
structure UnifiedSessionState where
  committed : List Row
  active : List Row
  inTransaction : Bool
  savepoints : List (String × List Row)

/-- Well-formedness invariant: outside a transaction, the active view equals
the committed state and no savepoints are active. -/
def unifiedSessionWellFormed (st : UnifiedSessionState) : Prop :=
  st.inTransaction = false → st.active = st.committed ∧ st.savepoints = []

/-- Both Django ORM cursor operations and direct Rust wire reads observe the exact
same active session state because they execute on one underlying connection handle. -/
def observeUnifiedDjango (st : UnifiedSessionState) : List Row :=
  st.active

def observeUnifiedWire (st : UnifiedSessionState) : List Row :=
  st.active

/-- Enter an explicit transaction block (`BEGIN` / `transaction.atomic()`). -/
def beginUnifiedTx (st : UnifiedSessionState) : UnifiedSessionState :=
  { st with inTransaction := true }

/-- Execute a mutation on the unified session. When inside a transaction, the write
updates `active` without altering `committed`; under autocommit it commits directly. -/
def applyUnifiedWrite (st : UnifiedSessionState) (newRows : List Row) : UnifiedSessionState :=
  if st.inTransaction then
    { st with active := newRows }
  else
    { committed := newRows, active := newRows, inTransaction := false, savepoints := [] }

/-- Push a named savepoint capturing the current active session state. -/
def createUnifiedSavepoint (st : UnifiedSessionState) (sid : String) : UnifiedSessionState :=
  { st with savepoints := (sid, st.active) :: st.savepoints }

/-- Locate savepoint `sid` and drop any inner savepoints created after it, preserving
`sid` on the savepoint stack per SQL `ROLLBACK TO SAVEPOINT` semantics. -/
def rollbackSavepointStack (sid : String) :
    List (String × List Row) → Option (List Row × List (String × List Row))
  | [] => none
  | (name, snap) :: rest =>
    if name == sid then
      some (snap, (name, snap) :: rest)
    else
      rollbackSavepointStack sid rest

/-- Roll back active state to named savepoint `sid`. -/
def rollbackToUnifiedSavepoint (st : UnifiedSessionState) (sid : String) : UnifiedSessionState :=
  match rollbackSavepointStack sid st.savepoints with
  | some (snap, remaining) => { st with active := snap, savepoints := remaining }
  | none => st

/-- Drop `sid` and any nested savepoints created after it without reverting `active`. -/
def releaseSavepointStack (sid : String) : List (String × List Row) → List (String × List Row)
  | [] => []
  | (name, _) :: rest =>
    if name == sid then
      rest
    else
      releaseSavepointStack sid rest

/-- Release (commit) a named savepoint while preserving all active writes. -/
def releaseUnifiedSavepoint (st : UnifiedSessionState) (sid : String) : UnifiedSessionState :=
  { st with savepoints := releaseSavepointStack sid st.savepoints }

/-- Roll back the outer transaction, restoring exact initial committed state. -/
def rollbackUnifiedTx (st : UnifiedSessionState) : UnifiedSessionState :=
  { committed := st.committed, active := st.committed, inTransaction := false, savepoints := [] }

/-- Commit the outer transaction, promoting `active` to `committed`. -/
def commitUnifiedTx (st : UnifiedSessionState) : UnifiedSessionState :=
  { committed := st.active, active := st.active, inTransaction := false, savepoints := [] }

/-- Structured transaction operations for trace execution and oracle verification. -/
inductive UnifiedTxOp where
  | beginTx
  | write (rows : List Row)
  | savepoint (sid : String)
  | rollbackToSavepoint (sid : String)
  | releaseSavepoint (sid : String)
  | commit
  | rollback

def stepUnifiedTxOp (st : UnifiedSessionState) : UnifiedTxOp → UnifiedSessionState
  | .beginTx => beginUnifiedTx st
  | .write rows => applyUnifiedWrite st rows
  | .savepoint sid => createUnifiedSavepoint st sid
  | .rollbackToSavepoint sid => rollbackToUnifiedSavepoint st sid
  | .releaseSavepoint sid => releaseUnifiedSavepoint st sid
  | .commit => commitUnifiedTx st
  | .rollback => rollbackUnifiedTx st

def runUnifiedTxOps (st : UnifiedSessionState) (ops : List UnifiedTxOp) : UnifiedSessionState :=
  ops.foldl stepUnifiedTxOp st

/-- Operations allowed strictly inside an active outer transaction (no commit/rollback). -/
inductive InnerTxOp where
  | write (rows : List Row)
  | savepoint (sid : String)
  | rollbackToSavepoint (sid : String)
  | releaseSavepoint (sid : String)

def stepInnerTxOp (st : UnifiedSessionState) : InnerTxOp → UnifiedSessionState
  | .write rows => applyUnifiedWrite st rows
  | .savepoint sid => createUnifiedSavepoint st sid
  | .rollbackToSavepoint sid => rollbackToUnifiedSavepoint st sid
  | .releaseSavepoint sid => releaseUnifiedSavepoint st sid

def runInnerTxOps (st : UnifiedSessionState) (ops : List InnerTxOp) : UnifiedSessionState :=
  ops.foldl stepInnerTxOp st

/-- Native async `tokio-postgres` row hydration decodes each column directly from
the binary wire row buffer using the exact same coercion function as sync wire hydration. -/
def asyncWireHydrateRow : List WireColSpec → List WireVal → HydratedObj
  | [], _ => []
  | _, [] => []
  | spec :: sRest, cell :: cRest =>
    (spec.attname, coerceWireCell spec.isBool cell) :: asyncWireHydrateRow sRest cRest

def asyncWireHydrateRows (specs : List WireColSpec) (rows : List (List WireVal)) :
    List HydratedObj :=
  rows.map (asyncWireHydrateRow specs)

/-- A pure read-only async query evaluated against an immutable committed snapshot. -/
abbrev ReadOnlyQuery := List Row → List WireVal

/-- Execute a read-only query against a committed snapshot, returning the result and
the unchanged snapshot. -/
def execReadOnlyOnSnapshot (snap : List Row) (q : ReadOnlyQuery) : List WireVal × List Row :=
  (q snap, snap)

/-- Execute two concurrent read-only queries in completion order `q1` then `q2`. -/
def execPairForward (snap : List Row) (q1 q2 : ReadOnlyQuery) :
    (List WireVal × List WireVal) × List Row :=
  let (r1, snap1) := execReadOnlyOnSnapshot snap q1
  let (r2, snap2) := execReadOnlyOnSnapshot snap1 q2
  ((r1, r2), snap2)

/-- Execute two concurrent read-only queries in completion order `q2` then `q1`,
gathering results back in logical task order `(q1, q2)`. -/
def execPairReversed (snap : List Row) (q1 q2 : ReadOnlyQuery) :
    (List WireVal × List WireVal) × List Row :=
  let (r2, snap1) := execReadOnlyOnSnapshot snap q2
  let (r1, snap2) := execReadOnlyOnSnapshot snap1 q1
  ((r1, r2), snap2)

/-- Execute a list of indexed read-only tasks in an arbitrary completion order and
gather results back by logical task index. -/
def execBatchInOrder (snap : List Row) (tasks : List ReadOnlyQuery) (order : List Nat) :
    List (Nat × List WireVal) :=
  order.map (fun idx =>
    match tasks[idx]? with
    | some q => (idx, (execReadOnlyOnSnapshot snap q).1)
    | none => (idx, []))

/-- Slice 13 unified-backend direct wire routing request.
When `isUnifiedRustBackend = true`, `in_atomic_block`, `autocommit = false`, and
`:memory:` SQLite are safely permitted because Django and Stochelo share one session.
Debug cursor, query logging, execute wrappers, primitive column, converter, and
parameter guards remain mandatory. -/
structure Slice13WireV2RouteRequest where
  directDriverEnabled : Bool
  supportedVendor : Bool
  isUnifiedRustBackend : Bool
  notInAtomicBlock : Bool
  autocommitEnabled : Bool
  notMemorySqlite : Bool
  notDebugCursor : Bool
  notQueriesLogged : Bool
  noExecuteWrappers : Bool
  primitiveColumnsOnly : Bool
  noCustomConverters : Bool
  supportedParamsOnly : Bool
  deriving DecidableEq, Repr

def sessionGuardsSatisfied (req : Slice13WireV2RouteRequest) : Bool :=
  req.isUnifiedRustBackend ||
    (req.notInAtomicBlock && req.autocommitEnabled && req.notMemorySqlite)

def routeSlice13WireV2 (req : Slice13WireV2RouteRequest) : Slice11WireDecision :=
  if req.directDriverEnabled &&
     req.supportedVendor &&
     sessionGuardsSatisfied req &&
     req.notDebugCursor &&
     req.notQueriesLogged &&
     req.noExecuteWrappers &&
     req.primitiveColumnsOnly &&
     req.noCustomConverters &&
     req.supportedParamsOnly then
    .directWire
  else
    .dbapiNative

/-- Async PostgreSQL wire pool routing request (always requires autocommit outside
atomic blocks because pooled `tokio-postgres` connections read committed snapshots). -/
structure AsyncPgWireRouteRequest where
  directDriverEnabled : Bool
  isPostgres : Bool
  notInAtomicBlock : Bool
  autocommitEnabled : Bool
  notDebugCursor : Bool
  notQueriesLogged : Bool
  noExecuteWrappers : Bool
  primitiveColumnsOnly : Bool
  noCustomConverters : Bool
  supportedParamsOnly : Bool
  deriving DecidableEq, Repr

def routeAsyncPgWire (req : AsyncPgWireRouteRequest) : Slice11WireDecision :=
  if req.directDriverEnabled &&
     req.isPostgres &&
     req.notInAtomicBlock &&
     req.autocommitEnabled &&
     req.notDebugCursor &&
     req.notQueriesLogged &&
     req.noExecuteWrappers &&
     req.primitiveColumnsOnly &&
     req.noCustomConverters &&
     req.supportedParamsOnly then
    .directWire
  else
    .dbapiNative

end Stochelo
