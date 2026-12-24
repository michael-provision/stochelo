namespace Stochelo.AsyncObservability

/-!
# Async Observability, Dialect-Polymorphic `aatomic`, Composite-PK & MTI/Proxy Specifications

Executable formal specifications inside `namespace Stochelo.AsyncObservability`:
1. Async direct-wire query logging soundness:
   - Exact single-entry recording in `queries_log` on both success and exception.
   - Zero double-logging when `execute_wrappers` are active.
   - Exact query-count and slice equivalence with Django's `CaptureQueriesContext`
     and `assertNumQueries`.
2. Async `execute_wrappers` composition soundness:
   - LIFO wrapper ordering (outermost-first, matching `reversed(execute_wrappers)`).
   - Exception propagation through wrapper chains from both DB execution and inner blockers.
   - Short-circuit return payload preservation with zero DB executions.
   - Single-entry outer logging when both `queries_logged` and wrappers are active.
3. Dialect-polymorphic `aatomic` state machine (PostgreSQL and SQLite):
   - Transaction depth tracking and nested savepoint push/release/rollback conservation.
   - `durable=True` rejection when nested (depth > 0) and acceptance at top level (depth = 0).
   - Zero connection or writer-lock leak across normal exit, raised exception, and task
     cancellation on both PostgreSQL and SQLite.
4. Composite-PK tuple expansion and MTI/Proxy projection soundness:
   - Binary and arbitrary-arity lexicographic tuple comparisons (`=`, `<`, `<=`, `>`, `IN`)
     and 3-valued SQL NULL reduction under non-null keys.
   - Proxy model concrete-table identity preservation and write invariant preservation.
   - Multi-Table Inheritance (MTI) join cardinality, field projection, and parent-update
     integrity preservation.
-/

/-! ### Part 1: Async Direct-Wire Query Logging & `CaptureQueriesContext` Soundness -/

inductive AsyncQueryOutcome where
  | ok (rows : List Nat)
  | raised (err : String)
  deriving DecidableEq, Repr

structure AsyncQueryEvent where
  sql : String
  params : List String
  durationUs : Nat
  queriesLogged : Bool
  hasExecuteWrappers : Bool
  useDirectWire : Bool
  outcome : AsyncQueryOutcome
  deriving DecidableEq, Repr

structure AsyncLogEntry where
  sql : String
  params : List String
  durationUs : Nat
  ok : Bool
  deriving DecidableEq, Repr

inductive AsyncExecPath where
  | directWirePlain
  | directWireWithWrappers
  | djangoCursorFallback
  deriving DecidableEq, Repr

structure AsyncLogState where
  queriesLog : List AsyncLogEntry
  deriving DecidableEq, Repr

structure AsyncDispatchTrace where
  path : AsyncExecPath
  wireLogCount : Nat
  wrapperLogCount : Nat
  cursorLogCount : Nat
  nextState : AsyncLogState
  outcome : AsyncQueryOutcome
  deriving DecidableEq, Repr

def mkLogEntry (ev : AsyncQueryEvent) : AsyncLogEntry :=
  { sql := ev.sql
    params := ev.params
    durationUs := ev.durationUs
    ok := match ev.outcome with | .ok _ => true | .raised _ => false }

/-- Observed execution of one async ORM query across direct wire (plain or
wrapped) and Django cursor fallback. Logging happens at most once per query. -/
def execAsyncObserved (st : AsyncLogState) (ev : AsyncQueryEvent) : AsyncDispatchTrace :=
  let entry := mkLogEntry ev
  if ev.useDirectWire then
    let path : AsyncExecPath :=
      if ev.hasExecuteWrappers then .directWireWithWrappers else .directWirePlain
    if ev.queriesLogged then
      { path := path
        wireLogCount := 1
        wrapperLogCount := 0
        cursorLogCount := 0
        nextState := { queriesLog := st.queriesLog ++ [entry] }
        outcome := ev.outcome }
    else
      { path := path
        wireLogCount := 0
        wrapperLogCount := 0
        cursorLogCount := 0
        nextState := st
        outcome := ev.outcome }
  else
    if ev.queriesLogged then
      { path := .djangoCursorFallback
        wireLogCount := 0
        wrapperLogCount := 0
        cursorLogCount := 1
        nextState := { queriesLog := st.queriesLog ++ [entry] }
        outcome := ev.outcome }
    else
      { path := .djangoCursorFallback
        wireLogCount := 0
        wrapperLogCount := 0
        cursorLogCount := 0
        nextState := st
        outcome := ev.outcome }

def execAsyncBatch (st : AsyncLogState) : List AsyncQueryEvent → AsyncLogState
  | [] => st
  | ev :: rest => execAsyncBatch (execAsyncObserved st ev).nextState rest

/-- Reference stock Django `CursorDebugWrapper` query log semantics: appends
one entry whenever `queriesLogged` is active, regardless of wrappers or outcome. -/
def djangoDebugCursorExec (st : AsyncLogState) (ev : AsyncQueryEvent) : AsyncLogState :=
  if ev.queriesLogged then
    { queriesLog := st.queriesLog ++ [mkLogEntry ev] }
  else
    st

def djangoDebugCursorBatch (st : AsyncLogState) : List AsyncQueryEvent → AsyncLogState
  | [] => st
  | ev :: rest => djangoDebugCursorBatch (djangoDebugCursorExec st ev) rest

/-- Number of queries captured inside a Django `CaptureQueriesContext` window. -/
def captureQueriesCount (before after : AsyncLogState) : Nat :=
  after.queriesLog.length - before.queriesLog.length

/-- Slice of queries captured inside a Django `CaptureQueriesContext` window. -/
def captureQueriesSlice (before after : AsyncLogState) : List AsyncLogEntry :=
  after.queriesLog.drop before.queriesLog.length

/-- Boolean predicate matching Django's `assertNumQueries(expected)`. -/
def assertNumQueriesHolds (expected : Nat) (before after : AsyncLogState) : Bool :=
  captureQueriesCount before after == expected

/-! ### Part 2: Async `execute_wrappers` Composition Soundness -/

structure AsyncQueryReq where
  sql : String
  params : List String
  many : Bool
  deriving DecidableEq, Repr

inductive AsyncWrapOutcome where
  | rows (vals : List Nat)
  | shortCircuited (vals : List Nat)
  | raised (err : String)
  deriving DecidableEq, Repr

structure AsyncWrapState where
  trace : List String
  dbExecCount : Nat
  executedSql : Option String
  executedParams : Option (List String)
  outcome : AsyncWrapOutcome
  logEntries : List AsyncLogEntry
  deriving DecidableEq, Repr

inductive AsyncWrapper where
  | observe (tag : String)
  | mutateSql (tag : String) (f : String → String)
  | mutateParams (tag : String) (g : List String → List String)
  | blockRaise (tag : String) (err : String)
  | shortCircuit (tag : String) (payload : List Nat)

def isAsyncObserver : AsyncWrapper → Bool
  | .observe _ => true
  | _ => false

def isAsyncPassThrough : AsyncWrapper → Bool
  | .observe _ => true
  | .mutateSql _ _ => true
  | .mutateParams _ _ => true
  | .blockRaise _ _ => false
  | .shortCircuit _ _ => false

def exitMarker (tag : String) (out : AsyncWrapOutcome) : String :=
  match out with
  | .raised _ => "unwind:" ++ tag
  | _ => "exit:" ++ tag

def asyncWireBase (execDb : String → List String → AsyncWrapOutcome) (req : AsyncQueryReq) :
    AsyncWrapState :=
  { trace := ["db:async_wire"]
    dbExecCount := 1
    executedSql := some req.sql
    executedParams := some req.params
    outcome := execDb req.sql req.params
    logEntries := [] }

def applyAsyncWrapper
    (w : AsyncWrapper)
    (next : AsyncQueryReq → AsyncWrapState)
    (req : AsyncQueryReq) : AsyncWrapState :=
  match w with
  | .observe tag =>
    let inner := next req
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ [exitMarker tag inner.outcome] }
  | .mutateSql tag f =>
    let inner := next { req with sql := f req.sql }
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ [exitMarker tag inner.outcome] }
  | .mutateParams tag g =>
    let inner := next { req with params := g req.params }
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ [exitMarker tag inner.outcome] }
  | .blockRaise tag err =>
    { trace := ["enter:" ++ tag, "raise:" ++ err]
      dbExecCount := 0
      executedSql := none
      executedParams := none
      outcome := .raised err
      logEntries := [] }
  | .shortCircuit tag payload =>
    { trace := ["enter:" ++ tag, "short_circuit:" ++ tag]
      dbExecCount := 0
      executedSql := none
      executedParams := none
      outcome := .shortCircuited payload
      logEntries := [] }

/-- LIFO composition matching Django's `for wrapper in reversed(execute_wrappers)`. -/
def composeAsyncWrappers
    (wrappers : List AsyncWrapper)
    (base : AsyncQueryReq → AsyncWrapState) : AsyncQueryReq → AsyncWrapState :=
  wrappers.reverse.foldl (fun acc w => applyAsyncWrapper w acc) base

/-- Full async direct-wire execution with `execute_wrappers` and a single outer
debug query logging frame matching Django's `CursorDebugWrapper.execute`. -/
def runAsyncWithWrappersAndLogging
    (wrappers : List AsyncWrapper)
    (execDb : String → List String → AsyncWrapOutcome)
    (queriesLogged : Bool)
    (durationUs : Nat)
    (req : AsyncQueryReq) : AsyncWrapState :=
  let st := composeAsyncWrappers wrappers (asyncWireBase execDb) req
  if queriesLogged then
    let entry : AsyncLogEntry :=
      { sql := st.executedSql.getD req.sql
        params := st.executedParams.getD req.params
        durationUs := durationUs
        ok := match st.outcome with | .raised _ => false | _ => true }
    { st with logEntries := [entry] }
  else
    st

/-! ### Part 3: Dialect-Polymorphic `aatomic` (PostgreSQL + SQLite) State Machine -/

inductive Dialect where
  | postgres
  | sqlite
  deriving DecidableEq, Repr

abbrev Mut := Nat

inductive AatomicExit where
  | normal
  | raised
  | cancelled
  deriving DecidableEq, Repr

inductive BodySignal where
  | normal
  | raised
  | durableNestedRejected
  | cancelled
  deriving DecidableEq, Repr

structure SpFrame where
  spId : Nat
  snapshotDb : List Mut
  prevNeedsRollback : Bool
  deriving DecidableEq, Repr

structure DialectResourceState where
  pgMaxSize : Nat
  pgActive : Nat
  pgIdle : List Nat
  pgNextConn : Nat
  pgDiscarded : Nat
  sqliteLockHeld : Bool
  sqliteActiveConns : Nat
  sqliteDiscarded : Nat
  deriving DecidableEq, Repr

/-- Number of active connection or writer-lock resources currently held for a dialect. -/
def resourcesHeld (d : Dialect) (r : DialectResourceState) : Nat :=
  match d with
  | .postgres => r.pgActive
  | .sqlite => r.sqliteActiveConns + (if r.sqliteLockHeld then 1 else 0)

def dialectResourceInv (r : DialectResourceState) : Prop :=
  r.pgActive + r.pgIdle.length ≤ r.pgMaxSize

def acquireResource (d : Dialect) (r : DialectResourceState) :
    Option (Nat × DialectResourceState) :=
  match d with
  | .postgres =>
    if r.pgActive < r.pgMaxSize then
      match r.pgIdle with
      | cid :: rest =>
        some (cid, { r with pgActive := r.pgActive + 1, pgIdle := rest })
      | [] =>
        some (r.pgNextConn,
          { r with pgActive := r.pgActive + 1, pgNextConn := r.pgNextConn + 1 })
    else
      none
  | .sqlite =>
    if !r.sqliteLockHeld && r.sqliteActiveConns == 0 then
      some (0, { r with sqliteLockHeld := true, sqliteActiveConns := 1 })
    else
      none

def releaseResource
    (d : Dialect)
    (r : DialectResourceState)
    (cid : Nat)
    (reusable : Bool) : DialectResourceState :=
  match d with
  | .postgres =>
    let nextActive := r.pgActive - 1
    if reusable && nextActive + r.pgIdle.length < r.pgMaxSize then
      { r with pgActive := nextActive, pgIdle := cid :: r.pgIdle }
    else
      { r with pgActive := nextActive, pgDiscarded := r.pgDiscarded + 1 }
  | .sqlite =>
    let nextActive := r.sqliteActiveConns - 1
    if reusable then
      { r with sqliteLockHeld := false, sqliteActiveConns := nextActive }
    else
      { r with
        sqliteLockHeld := false
        sqliteActiveConns := nextActive
        sqliteDiscarded := r.sqliteDiscarded + 1 }

structure TxSession where
  dialect : Dialect
  connId : Nat
  txDepth : Nat
  durable : Bool
  needsRollback : Bool
  healthy : Bool
  baseDb : List Mut
  workingDb : List Mut
  savepoints : List SpFrame
  nextSpId : Nat
  releasedSpCount : Nat
  rolledBackSpCount : Nat
  deriving DecidableEq, Repr

inductive AatomicBody where
  | noop
  | mutate (m : Mut)
  | fail (sig : AatomicExit)
  | seq (first second : AatomicBody)
  | nested (savepoint : Bool) (durable : Bool) (catchRaised : Bool) (inner : AatomicBody)
  deriving DecidableEq, Repr

/-- Explicit check for Django's `durable=True` nesting rule. -/
def isDurableAllowed (txDepth : Nat) (durable : Bool) : Bool :=
  !durable || txDepth == 0

def pushSavepoint (sess : TxSession) : TxSession :=
  let frame : SpFrame :=
    { spId := sess.nextSpId
      snapshotDb := sess.workingDb
      prevNeedsRollback := sess.needsRollback }
  { sess with
    txDepth := sess.txDepth + 1
    savepoints := frame :: sess.savepoints
    nextSpId := sess.nextSpId + 1 }

def popSavepoint (sess : TxSession) (sig : BodySignal) : TxSession :=
  let nextDepth := sess.txDepth - 1
  match sess.savepoints with
  | [] =>
    match sig with
    | .normal => { sess with txDepth := nextDepth }
    | .raised | .durableNestedRejected =>
      { sess with txDepth := nextDepth, needsRollback := true }
    | .cancelled =>
      { sess with txDepth := nextDepth, needsRollback := true, healthy := false }
  | sp :: rest =>
    match sig with
    | .normal =>
      if sess.needsRollback then
        { sess with
          txDepth := nextDepth
          workingDb := sp.snapshotDb
          savepoints := rest
          needsRollback := sp.prevNeedsRollback
          rolledBackSpCount := sess.rolledBackSpCount + 1 }
      else
        { sess with
          txDepth := nextDepth
          savepoints := rest
          needsRollback := sp.prevNeedsRollback
          releasedSpCount := sess.releasedSpCount + 1 }
    | .raised | .durableNestedRejected =>
      { sess with
        txDepth := nextDepth
        workingDb := sp.snapshotDb
        savepoints := rest
        needsRollback := sp.prevNeedsRollback
        rolledBackSpCount := sess.rolledBackSpCount + 1 }
    | .cancelled =>
      { sess with
        txDepth := nextDepth
        workingDb := sp.snapshotDb
        savepoints := rest
        needsRollback := true
        healthy := false
        rolledBackSpCount := sess.rolledBackSpCount + 1 }

def exitNoSavepointFrame (sess : TxSession) (sig : BodySignal) : TxSession :=
  let nextDepth := sess.txDepth - 1
  match sig with
  | .normal => { sess with txDepth := nextDepth }
  | .raised | .durableNestedRejected =>
    { sess with txDepth := nextDepth, needsRollback := true }
  | .cancelled =>
    { sess with txDepth := nextDepth, needsRollback := true, healthy := false }

def execDialectBody (sess : TxSession) : AatomicBody → BodySignal × TxSession
  | .noop => (.normal, sess)
  | .mutate m => (.normal, { sess with workingDb := sess.workingDb ++ [m] })
  | .fail .normal => (.normal, sess)
  | .fail .raised => (.raised, sess)
  | .fail .cancelled => (.cancelled, sess)
  | .seq first second =>
    let (sig1, sess1) := execDialectBody sess first
    match sig1 with
    | .normal => execDialectBody sess1 second
    | other => (other, sess1)
  | .nested savepoint durable catchRaised inner =>
    if !isDurableAllowed sess.txDepth durable then
      if catchRaised then (.normal, sess) else (.durableNestedRejected, sess)
    else if savepoint then
      let entered := pushSavepoint sess
      let (sigInner, afterInner) := execDialectBody entered inner
      let exited := popSavepoint afterInner sigInner
      match sigInner with
      | .normal => (.normal, exited)
      | .raised => if catchRaised then (.normal, exited) else (.raised, exited)
      | .durableNestedRejected =>
        if catchRaised then (.normal, exited) else (.durableNestedRejected, exited)
      | .cancelled => (.cancelled, exited)
    else
      let entered := { sess with txDepth := sess.txDepth + 1 }
      let (sigInner, afterInner) := execDialectBody entered inner
      let exited := exitNoSavepointFrame afterInner sigInner
      match sigInner with
      | .normal => (.normal, exited)
      | .raised => if catchRaised then (.normal, exited) else (.raised, exited)
      | .durableNestedRejected =>
        if catchRaised then (.normal, exited) else (.durableNestedRejected, exited)
      | .cancelled => (.cancelled, exited)

inductive AatomicTopOutcome where
  | resourceBusy
  | committed (db : List Mut)
  | rolledBack (sig : BodySignal) (discarded : Bool)
  deriving DecidableEq, Repr

structure AatomicRunResult where
  outcome : AatomicTopOutcome
  resources : DialectResourceState
  committedDb : List Mut
  finalTxDepth : Nat
  pinned : Bool
  deriving DecidableEq, Repr

def runDialectAatomic
    (d : Dialect)
    (durable : Bool)
    (res : DialectResourceState)
    (db : List Mut)
    (body : AatomicBody)
    (transportOk : Bool) : AatomicRunResult :=
  match acquireResource d res with
  | none =>
    { outcome := .resourceBusy
      resources := res
      committedDb := db
      finalTxDepth := 0
      pinned := false }
  | some (cid, resAcquired) =>
    let initSess : TxSession :=
      { dialect := d
        connId := cid
        txDepth := 1
        durable := durable
        needsRollback := false
        healthy := true
        baseDb := db
        workingDb := db
        savepoints := []
        nextSpId := 1
        releasedSpCount := 0
        rolledBackSpCount := 0 }
    let (sig, afterSess) := execDialectBody initSess body
    match sig with
    | .normal =>
      if !afterSess.needsRollback && afterSess.healthy && transportOk then
        let resDone := releaseResource d resAcquired cid true
        { outcome := .committed afterSess.workingDb
          resources := resDone
          committedDb := afterSess.workingDb
          finalTxDepth := afterSess.txDepth - 1
          pinned := false }
      else
        let reusable := afterSess.healthy && transportOk
        let resDone := releaseResource d resAcquired cid reusable
        { outcome := .rolledBack .normal (!reusable)
          resources := resDone
          committedDb := db
          finalTxDepth := afterSess.txDepth - 1
          pinned := false }
    | .raised =>
      let reusable := afterSess.healthy && transportOk
      let resDone := releaseResource d resAcquired cid reusable
      { outcome := .rolledBack .raised (!reusable)
        resources := resDone
        committedDb := db
        finalTxDepth := afterSess.txDepth - 1
        pinned := false }
    | .durableNestedRejected =>
      let reusable := afterSess.healthy && transportOk
      let resDone := releaseResource d resAcquired cid reusable
      { outcome := .rolledBack .durableNestedRejected (!reusable)
        resources := resDone
        committedDb := db
        finalTxDepth := afterSess.txDepth - 1
        pinned := false }
    | .cancelled =>
      let resDone := releaseResource d resAcquired cid false
      { outcome := .rolledBack .cancelled true
        resources := resDone
        committedDb := db
        finalTxDepth := afterSess.txDepth - 1
        pinned := false }

/-! ### Part 4: Composite-PK Tuple Expansion & MTI / Proxy Projection Soundness -/

/-- Lexicographic comparison for 2-column non-null composite primary keys. -/
def sqlTupleCmp2 (a b x y : Int) : Ordering :=
  match compare a x with
  | .lt => .lt
  | .gt => .gt
  | .eq => compare b y

def tupleLt2 (p q : Int × Int) : Prop :=
  p.1 < q.1 ∨ (p.1 = q.1 ∧ p.2 < q.2)

def tupleLe2 (p q : Int × Int) : Prop :=
  p.1 < q.1 ∨ (p.1 = q.1 ∧ p.2 ≤ q.2)

/-- Arbitrary-arity lexicographic `<` over composite PK tuples of matching length. -/
def tupleLtList : List Int → List Int → Prop
  | [], [] => False
  | a :: as, x :: xs => a < x ∨ (a = x ∧ tupleLtList as xs)
  | _, _ => False

/-- SQL 3-valued logic truth values for nullable tuple comparison modeling. -/
inductive SqlTriBool where
  | t
  | f
  | u
  deriving DecidableEq, Repr

def sqlAnd3 : SqlTriBool → SqlTriBool → SqlTriBool
  | .f, _ => .f
  | _, .f => .f
  | .t, .t => .t
  | _, _ => .u

def sqlOr3 : SqlTriBool → SqlTriBool → SqlTriBool
  | .t, _ => .t
  | _, .t => .t
  | .f, .f => .f
  | _, _ => .u

def sqlEqOpt : Option Int → Option Int → SqlTriBool
  | some a, some x => if a == x then .t else .f
  | _, _ => .u

def sqlLtOpt : Option Int → Option Int → SqlTriBool
  | some a, some x => if decide (a < x) then .t else .f
  | _, _ => .u

/-- SQL standard 3VL expansion for `(a, b) = (x, y)`. -/
def sqlTupleEq2_3vl (a b x y : Option Int) : SqlTriBool :=
  sqlAnd3 (sqlEqOpt a x) (sqlEqOpt b y)

/-- SQL standard 3VL expansion for `(a, b) < (x, y)` as `(a < x) OR (a = x AND b < y)`. -/
def sqlTupleLt2_3vl (a b x y : Option Int) : SqlTriBool :=
  sqlOr3 (sqlLtOpt a x) (sqlAnd3 (sqlEqOpt a x) (sqlLtOpt b y))

/-- Concrete relational table row and store for Proxy and MTI model proofs. -/
structure ConcreteRow where
  pk : Nat
  payload : Int
  deriving DecidableEq, Repr

structure ConcreteTable where
  tableName : String
  rows : List ConcreteRow
  deriving DecidableEq, Repr

def TableInv (rowPred : ConcreteRow → Prop) (tbl : ConcreteTable) : Prop :=
  (tbl.rows.map (·.pk)).Nodup ∧ ∀ r ∈ tbl.rows, rowPred r

structure ModelSpec where
  modelName : String
  concreteTable : String
  isProxy : Bool
  deriving DecidableEq, Repr

def proxyOf (base : ModelSpec) (proxyName : String) : ModelSpec :=
  { modelName := proxyName
    concreteTable := base.concreteTable
    isProxy := true }

def scanModel (store : String → ConcreteTable) (m : ModelSpec) : List ConcreteRow :=
  (store m.concreteTable).rows

def updateTableStore
    (store : String → ConcreteTable)
    (tableName : String)
    (tbl : ConcreteTable) : String → ConcreteTable :=
  fun name => if name == tableName then tbl else store name

def insertConcreteRow (tbl : ConcreteTable) (r : ConcreteRow) : Option ConcreteTable :=
  if tbl.rows.any (fun existing => existing.pk == r.pk) then
    none
  else
    some { tbl with rows := r :: tbl.rows }

def updateConcreteRow (tbl : ConcreteTable) (pk : Nat) (f : Int → Int) : ConcreteTable :=
  { tbl with
    rows := tbl.rows.map fun r => if r.pk == pk then { r with payload := f r.payload } else r }

def deleteConcreteRow (tbl : ConcreteTable) (pk : Nat) : ConcreteTable :=
  { tbl with rows := tbl.rows.filter (fun r => r.pk != pk) }

def insertViaModel
    (store : String → ConcreteTable)
    (m : ModelSpec)
    (r : ConcreteRow) : Option (String → ConcreteTable) :=
  match insertConcreteRow (store m.concreteTable) r with
  | none => none
  | some tbl' => some (updateTableStore store m.concreteTable tbl')

def updateViaModel
    (store : String → ConcreteTable)
    (m : ModelSpec)
    (pk : Nat)
    (f : Int → Int) : String → ConcreteTable :=
  updateTableStore store m.concreteTable (updateConcreteRow (store m.concreteTable) pk f)

def deleteViaModel
    (store : String → ConcreteTable)
    (m : ModelSpec)
    (pk : Nat) : String → ConcreteTable :=
  updateTableStore store m.concreteTable (deleteConcreteRow (store m.concreteTable) pk)

/-! #### Multi-Table Inheritance (MTI) Concrete Tables & Projection -/

structure MtiParentRow where
  pk : Nat
  parentVal : Int
  deriving DecidableEq, Repr

structure MtiChildRow where
  parentPtr : Nat
  childVal : Int
  deriving DecidableEq, Repr

structure MtiProjectedRow where
  pk : Nat
  parentVal : Int
  childVal : Int
  deriving DecidableEq, Repr

def MtiTableInv (parents : List MtiParentRow) (children : List MtiChildRow) : Prop :=
  (parents.map (·.pk)).Nodup
  ∧ (children.map (·.parentPtr)).Nodup
  ∧ ∀ c ∈ children, ∃ p ∈ parents, p.pk = c.parentPtr

def projectMti (parents : List MtiParentRow) (children : List MtiChildRow) :
    List MtiProjectedRow :=
  children.filterMap fun c =>
    (parents.find? (fun p => p.pk == c.parentPtr)).map fun p =>
      { pk := c.parentPtr, parentVal := p.parentVal, childVal := c.childVal }

def updateMtiParentVal (parents : List MtiParentRow) (pk : Nat) (newVal : Int) :
    List MtiParentRow :=
  parents.map fun p => if p.pk == pk then { p with parentVal := newVal } else p

end Stochelo.AsyncObservability
