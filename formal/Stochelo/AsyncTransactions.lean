namespace Stochelo.AsyncTransactions

/-!
# Pinned Async Transactions, Savepoints, and Direct-Wire Debug Logging Specifications

Executable formal specifications inside `namespace Stochelo.AsyncTransactions`:
1. Pinned async transaction and nested savepoint stack (`aatomic`):
   - Pool checkout into a task-local pinned session, arbitrary nesting of
     `aatomic(savepoint=True)` and `aatomic(savepoint=False)` blocks,
     `COMMIT` / `ROLLBACK` / `RELEASE SAVEPOINT` / `ROLLBACK TO SAVEPOINT`,
     and `CancelledError` unwind semantics.
   - Pool slot conservation (`active` restores to pre-entry count with zero
     leaks) and capacity bound preservation (`active + idle.length <= maxSize`)
     across normal exit, exceptions, and task cancellation.
   - Nested savepoint isolation (`savepoint=True`) vs outer rollback marking
     (`savepoint=False`).
   - Multi-task session isolation with unique pool connection identifiers.
   - `select_for_update` routing soundness across `aatomic`, sync `atomic()`
     on `stochelo.backends.postgresql`, foreign backends, and autocommit.
2. Direct-wire debug query logging observability:
   - Execution dispatch over `(queriesLogged, hasExecuteWrappers, hasCursorPatch, result)`.
   - Exact single-entry logging in `queries_log` when `queriesLogged = true`
     (both on success and on raised exceptions) with mutual exclusion against
     `CursorDebugWrapper` and zero double-logging.
   - Zero logging overhead when `queriesLogged = false`.
-/

/-! ### Part 1: Pinned Async Transaction & Nested Savepoint Stack (`aatomic`) -/

abbrev TaskId := Nat
abbrev ConnId := Nat
abbrev SavepointId := Nat
abbrev Mutation := Nat

inductive TxWireCmd where
  | beginTx
  | commitTx
  | rollbackTx
  | savepoint (spId : SavepointId)
  | releaseSavepoint (spId : SavepointId)
  | rollbackToSavepoint (spId : SavepointId)
  | mutate (m : Mutation)
  deriving DecidableEq, Repr

inductive ExitSignal where
  | normal
  | raised
  | cancelled
  deriving DecidableEq, Repr

structure SavepointFrame where
  spId : SavepointId
  snapshotDb : List Mutation
  prevNeedsRollback : Bool
  deriving DecidableEq, Repr

structure PinnedSession where
  connId : ConnId
  ownerTask : TaskId
  inTx : Bool
  needsRollback : Bool
  healthy : Bool
  baseDb : List Mutation
  workingDb : List Mutation
  savepoints : List SavepointFrame
  nextSpId : SavepointId
  wireCmds : List TxWireCmd
  deriving DecidableEq, Repr

structure AsyncPool where
  maxSize : Nat
  active : Nat
  idle : List ConnId
  nextConnId : ConnId
  discarded : Nat
  deriving DecidableEq, Repr

structure AsyncRuntime where
  pool : AsyncPool
  committedDb : List Mutation
  pinned : TaskId → Option PinnedSession

def updatePinned
    (f : TaskId → Option PinnedSession)
    (t : TaskId)
    (v : Option PinnedSession) : TaskId → Option PinnedSession :=
  fun t' => if t' == t then v else f t'

def poolCheckout (pool : AsyncPool) : Option (ConnId × AsyncPool) :=
  if pool.active < pool.maxSize then
    match pool.idle with
    | cid :: rest =>
      some (cid, { pool with active := pool.active + 1, idle := rest })
    | [] =>
      some (pool.nextConnId,
        { pool with
          active := pool.active + 1
          nextConnId := pool.nextConnId + 1 })
  else
    none

def poolReturn (pool : AsyncPool) (cid : ConnId) (reusable : Bool) : AsyncPool :=
  let nextActive := pool.active - 1
  if reusable && nextActive + pool.idle.length < pool.maxSize then
    { pool with active := nextActive, idle := cid :: pool.idle }
  else
    { pool with active := nextActive, discarded := pool.discarded + 1 }

/-- Structured body of an `aatomic` block supporting arbitrary nesting of
`savepoint=True` and `savepoint=False` blocks, exception handling, and
uncatchable task cancellation (`CancelledError`). -/
inductive TxBody where
  | noop
  | mutate (m : Mutation)
  | fail (sig : ExitSignal)
  | seq (first second : TxBody)
  | nested (savepoint : Bool) (catchRaised : Bool) (inner : TxBody)
  deriving DecidableEq, Repr

def enterSavepoint (sess : PinnedSession) : PinnedSession :=
  let sp : SavepointFrame :=
    { spId := sess.nextSpId
      snapshotDb := sess.workingDb
      prevNeedsRollback := sess.needsRollback }
  { sess with
    savepoints := sp :: sess.savepoints
    nextSpId := sess.nextSpId + 1
    wireCmds := sess.wireCmds ++ [.savepoint sp.spId] }

def exitSavepoint (sess : PinnedSession) (sig : ExitSignal) : PinnedSession :=
  match sess.savepoints with
  | [] =>
    match sig with
    | .normal => sess
    | .raised => { sess with needsRollback := true }
    | .cancelled => { sess with needsRollback := true, healthy := false }
  | sp :: rest =>
    match sig with
    | .normal =>
      if sess.needsRollback then
        { sess with
          workingDb := sp.snapshotDb
          savepoints := rest
          needsRollback := sp.prevNeedsRollback
          wireCmds := sess.wireCmds ++ [.rollbackToSavepoint sp.spId] }
      else
        { sess with
          savepoints := rest
          needsRollback := sp.prevNeedsRollback
          wireCmds := sess.wireCmds ++ [.releaseSavepoint sp.spId] }
    | .raised =>
      { sess with
        workingDb := sp.snapshotDb
        savepoints := rest
        needsRollback := sp.prevNeedsRollback
        wireCmds := sess.wireCmds ++ [.rollbackToSavepoint sp.spId] }
    | .cancelled =>
      { sess with
        workingDb := sp.snapshotDb
        savepoints := rest
        needsRollback := true
        healthy := false }

def exitNoSavepoint (sess : PinnedSession) (sig : ExitSignal) : PinnedSession :=
  match sig with
  | .normal => sess
  | .raised => { sess with needsRollback := true }
  | .cancelled => { sess with needsRollback := true, healthy := false }

def execBodyOnSession (sess : PinnedSession) : TxBody → ExitSignal × PinnedSession
  | .noop => (.normal, sess)
  | .mutate m =>
    (.normal,
      { sess with
        workingDb := sess.workingDb ++ [m]
        wireCmds := sess.wireCmds ++ [.mutate m] })
  | .fail sig => (sig, sess)
  | .seq first second =>
    let (sig1, sess1) := execBodyOnSession sess first
    match sig1 with
    | .normal => execBodyOnSession sess1 second
    | .raised => (.raised, sess1)
    | .cancelled => (.cancelled, sess1)
  | .nested savepoint catchRaised inner =>
    if savepoint then
      let sessEnter := enterSavepoint sess
      let (sigInner, sessAfter) := execBodyOnSession sessEnter inner
      let sessExit := exitSavepoint sessAfter sigInner
      match sigInner with
      | .normal => (.normal, sessExit)
      | .raised => if catchRaised then (.normal, sessExit) else (.raised, sessExit)
      | .cancelled => (.cancelled, sessExit)
    else
      let (sigInner, sessAfter) := execBodyOnSession sess inner
      let sessExit := exitNoSavepoint sessAfter sigInner
      match sigInner with
      | .normal => (.normal, sessExit)
      | .raised => if catchRaised then (.normal, sessExit) else (.raised, sessExit)
      | .cancelled => (.cancelled, sessExit)

def enterTopLevel (rt : AsyncRuntime) (t : TaskId) : Option (PinnedSession × AsyncRuntime) :=
  match rt.pinned t with
  | some _ => none
  | none =>
    match poolCheckout rt.pool with
    | none => none
    | some (cid, pool') =>
      let sess : PinnedSession :=
        { connId := cid
          ownerTask := t
          inTx := true
          needsRollback := false
          healthy := true
          baseDb := rt.committedDb
          workingDb := rt.committedDb
          savepoints := []
          nextSpId := 1
          wireCmds := [.beginTx] }
      some (sess, { rt with pool := pool', pinned := updatePinned rt.pinned t (some sess) })

def runBodyInRuntime (rt : AsyncRuntime) (t : TaskId) (body : TxBody) :
    Option (ExitSignal × AsyncRuntime) :=
  match rt.pinned t with
  | none => none
  | some sess =>
    let (sig, sess') := execBodyOnSession sess body
    some (sig, { rt with pinned := updatePinned rt.pinned t (some sess') })

inductive TopLevelOutcome where
  | poolExhausted
  | alreadyPinned
  | committed (db : List Mutation)
  | rolledBack (sig : ExitSignal) (discardedConn : Bool)
  deriving DecidableEq, Repr

def exitTopLevel (rt : AsyncRuntime) (t : TaskId) (sig : ExitSignal) (transportOk : Bool) :
    TopLevelOutcome × AsyncRuntime :=
  match rt.pinned t with
  | none => (.rolledBack sig false, rt)
  | some sess =>
    let clearedPinned := updatePinned rt.pinned t none
    match sig with
    | .normal =>
      if !sess.needsRollback && sess.healthy && transportOk then
        let pool' := poolReturn rt.pool sess.connId true
        let rt' : AsyncRuntime :=
          { pool := pool'
            committedDb := sess.workingDb
            pinned := clearedPinned }
        (.committed sess.workingDb, rt')
      else
        let reusable := sess.healthy && transportOk
        let pool' := poolReturn rt.pool sess.connId reusable
        let rt' : AsyncRuntime :=
          { pool := pool'
            committedDb := rt.committedDb
            pinned := clearedPinned }
        (.rolledBack .normal (!reusable), rt')
    | .raised =>
      let reusable := sess.healthy && transportOk
      let pool' := poolReturn rt.pool sess.connId reusable
      let rt' : AsyncRuntime :=
        { pool := pool'
          committedDb := rt.committedDb
          pinned := clearedPinned }
      (.rolledBack .raised (!reusable), rt')
    | .cancelled =>
      let pool' := poolReturn rt.pool sess.connId false
      let rt' : AsyncRuntime :=
        { pool := pool'
          committedDb := rt.committedDb
          pinned := clearedPinned }
      (.rolledBack .cancelled true, rt')

def runAatomic (rt : AsyncRuntime) (t : TaskId) (body : TxBody) (transportOk : Bool) :
    TopLevelOutcome × AsyncRuntime :=
  match rt.pinned t with
  | some _ => (.alreadyPinned, rt)
  | none =>
    match enterTopLevel rt t with
    | none => (.poolExhausted, rt)
    | some (_, rtEntered) =>
      match runBodyInRuntime rtEntered t body with
      | none => (.poolExhausted, rtEntered)
      | some (sig, rtAfterBody) =>
        exitTopLevel rtAfterBody t sig transportOk

/-- Uniqueness invariant for pool connection identifiers across idle and
task-pinned sessions. -/
structure PoolUniqueIds (rt : AsyncRuntime) : Prop where
  idleNodup : rt.pool.idle.Nodup
  idleLtNext : ∀ c ∈ rt.pool.idle, c < rt.pool.nextConnId
  pinnedLtNext : ∀ t s, rt.pinned t = some s → s.connId < rt.pool.nextConnId
  pinnedNotIdle : ∀ t s, rt.pinned t = some s → s.connId ∉ rt.pool.idle
  distinctTasksDistinctConns :
    ∀ t1 t2 s1 s2, t1 ≠ t2 → rt.pinned t1 = some s1 → rt.pinned t2 = some s2 →
      s1.connId ≠ s2.connId

/-! ### Part 2: `select_for_update` Transaction Routing Soundness -/

inductive BackendKind where
  | stocheloPostgresql
  | foreignBackend
  deriving DecidableEq, Repr

structure SelectForUpdateContext where
  supportsForUpdate : Bool
  inAatomic : Bool
  inSyncAtomic : Bool
  backend : BackendKind
  deriving DecidableEq, Repr

inductive SelectForUpdateRoute where
  | pinnedAatomicSession
  | syncTxAsyncPgClient
  | delegateForeignAtomic
  | rejectTransactionManagementError
  | noopUnsupported
  | autocommitPoolSession
  deriving DecidableEq, Repr

def routeSelectForUpdate (ctx : SelectForUpdateContext) : SelectForUpdateRoute :=
  if !ctx.supportsForUpdate then
    .noopUnsupported
  else if ctx.inAatomic then
    .pinnedAatomicSession
  else if ctx.inSyncAtomic then
    match ctx.backend with
    | .stocheloPostgresql => .syncTxAsyncPgClient
    | .foreignBackend => .delegateForeignAtomic
  else
    .rejectTransactionManagementError

def runtimeSelectForUpdateRoute
    (rt : AsyncRuntime)
    (t : TaskId)
    (supportsForUpdate : Bool)
    (inSyncAtomic : Bool)
    (backend : BackendKind) : SelectForUpdateRoute :=
  routeSelectForUpdate
    { supportsForUpdate := supportsForUpdate
      inAatomic := (rt.pinned t).isSome
      inSyncAtomic := inSyncAtomic
      backend := backend }

/-! ### Part 3: Debug Query Logging Direct-Wire Observability -/

inductive QueryResult where
  | succeeded
  | raised (errMsg : String)
  deriving DecidableEq, Repr

structure DirectWireExecInput where
  sql : String
  durationUs : Nat
  queriesLogged : Bool
  hasExecuteWrappers : Bool
  hasCursorPatch : Bool
  result : QueryResult
  deriving DecidableEq, Repr

structure QueryLogEntry where
  sql : String
  durationUs : Nat
  succeeded : Bool
  deriving DecidableEq, Repr

inductive DebugWireRoute where
  | directWireFastPath
  | directWireWithWrappers
  | delegatedCursorWrapper
  deriving DecidableEq, Repr

structure QueryLogState where
  queriesLog : List QueryLogEntry
  deriving DecidableEq, Repr

structure DirectWireExecTrace where
  route : DebugWireRoute
  wireLogWrites : Nat
  cursorLogWrites : Nat
  wrapperLogWrites : Nat
  finalState : QueryLogState
  outcome : QueryResult
  deriving DecidableEq, Repr

def execDirectWireDebug (st : QueryLogState) (inp : DirectWireExecInput) : DirectWireExecTrace :=
  let isOk : Bool :=
    match inp.result with
    | .succeeded => true
    | .raised _ => false
  let entry : QueryLogEntry :=
    { sql := inp.sql
      durationUs := inp.durationUs
      succeeded := isOk }
  if inp.hasCursorPatch then
    if inp.queriesLogged then
      { route := .delegatedCursorWrapper
        wireLogWrites := 0
        cursorLogWrites := 1
        wrapperLogWrites := 0
        finalState := { queriesLog := st.queriesLog ++ [entry] }
        outcome := inp.result }
    else
      { route := .delegatedCursorWrapper
        wireLogWrites := 0
        cursorLogWrites := 0
        wrapperLogWrites := 0
        finalState := st
        outcome := inp.result }
  else
    let route : DebugWireRoute :=
      if inp.hasExecuteWrappers then .directWireWithWrappers else .directWireFastPath
    if inp.queriesLogged then
      { route := route
        wireLogWrites := 1
        cursorLogWrites := 0
        wrapperLogWrites := 0
        finalState := { queriesLog := st.queriesLog ++ [entry] }
        outcome := inp.result }
    else
      { route := route
        wireLogWrites := 0
        cursorLogWrites := 0
        wrapperLogWrites := 0
        finalState := st
        outcome := inp.result }

def execDirectWireBatch (st : QueryLogState) : List DirectWireExecInput → QueryLogState
  | [] => st
  | inp :: rest =>
    execDirectWireBatch (execDirectWireDebug st inp).finalState rest

end Stochelo.AsyncTransactions
