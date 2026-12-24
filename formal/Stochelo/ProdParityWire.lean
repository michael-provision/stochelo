namespace Stochelo.ProdParityWire

/-!
# Production Parity & Wire Reliability Specifications

Executable formal model for wire error propagation, nested prefetch traversal, client-side utility binding, bulk timestamp monotonicity, SQLite backup/progress routing, and session-vendor guards:
1. PostgreSQL direct-wire error propagation: a database error inside an active
   transaction (such as `55P03` lock unavailable from `select_for_update(nowait=True)`)
   aborts the active sub-transaction and must propagate directly as a DB error
   rather than returning fallback `None` (which would re-execute on an aborted
   transaction and mask `55P03` with `25P02`).
2. Nested explicit `Prefetch(queryset=...)` traversal vs auto-manager cycle
   termination: explicit user-provided querysets are tracked by queryset identity
   so finite depth-3+ trees reusing `(Model, attr)` traverse completely, while
   default-manager auto-prefetches remain guarded by `(Model, attr)`.
3. PostgreSQL DBAPI utility/DDL client-side parameter binding routing: utility
   statements (`CREATE`, `EXPLAIN`, `DO`, `EXECUTE`, `PREPARE`, etc.), dollar-quoted
   bodies, and multi-statement SQL bind parameters client-side unless explicit
   `server_side_binding = true` is configured.
4. `bulk_create` `auto_now_add` / `auto_now` timestamp monotonicity when wall
   clock advances, while preserving exact constant values under a frozen clock.
5. SQLite online `backup` target routing and `progress_handler` interrupt
   propagation on the direct Rust wire path.
6. Unified session-vendor consistency guard when `connection.vendor` is mocked.
-/

/-! ### Part 1: PostgreSQL Direct-Wire Error Classification & Savepoint Recovery -/

inductive PgWireErrKind where
  | dbLockNotAvailable
  | dbPrepareTypeMismatch
  | dbOtherRuntime
  | ioFailure
  | clientUnsupported
  deriving DecidableEq, Repr

inductive PgWireAction where
  | propagateDbError
  | fallbackToCursor
  deriving DecidableEq, Repr

def isDbError : PgWireErrKind → Bool
  | .dbLockNotAvailable => true
  | .dbPrepareTypeMismatch => true
  | .dbOtherRuntime => true
  | .ioFailure => false
  | .clientUnsupported => false

def isPrepareTypeMismatch : PgWireErrKind → Bool
  | .dbPrepareTypeMismatch => true
  | _ => false

def classifyPgWireAction (inTx : Bool) (err : PgWireErrKind) : PgWireAction :=
  if isDbError err && (inTx || !isPrepareTypeMismatch err) then
    .propagateDbError
  else
    .fallbackToCursor

structure PgTxState where
  inTx : Bool
  txAborted : Bool
  savepointDepth : Nat
  deriving DecidableEq, Repr

def applyPgWireQueryError (st : PgTxState) (err : PgWireErrKind) : PgTxState × PgWireAction :=
  let nextAborted := if st.inTx && isDbError err then true else st.txAborted
  let action := classifyPgWireAction st.inTx err
  ({ st with txAborted := nextAborted }, action)

def applySavepointRollback (st : PgTxState) : PgTxState :=
  if st.savepointDepth > 0 then
    { st with txAborted := false, savepointDepth := st.savepointDepth - 1 }
  else
    st

/-! ### Part 2: Nested Explicit Prefetch vs Auto-Manager Cycle Guard -/

abbrev EdgeKey := Nat × String

def shouldFollowPrefetchExtra
    (explicitQsId : Option Nat)
    (edgeKey : EdgeKey)
    (followedAuto : List EdgeKey)
    (followedExplicit : List Nat) : Bool :=
  match explicitQsId with
  | some qid => !(followedExplicit.contains qid)
  | none => !(followedAuto.contains edgeKey)

def nextFollowedSets
    (explicitQsId : Option Nat)
    (edgeKey : EdgeKey)
    (followedAuto : List EdgeKey)
    (followedExplicit : List Nat) : List EdgeKey × List Nat :=
  match explicitQsId with
  | some qid => (followedAuto, qid :: followedExplicit)
  | none => (edgeKey :: followedAuto, followedExplicit)

/-! ### Part 3: PostgreSQL Utility/DDL Client-Side Parameter Binding Routing -/

def isPgClientBindKeyword (kw : String) : Bool :=
  kw == "CREATE" || kw == "ALTER" || kw == "DROP" || kw == "DO" ||
  kw == "EXECUTE" || kw == "EXPLAIN" || kw == "PREPARE" || kw == "DEALLOCATE" ||
  kw == "SET" || kw == "RESET" || kw == "GRANT" || kw == "REVOKE" ||
  kw == "COMMENT" || kw == "LOCK" || kw == "LISTEN" || kw == "UNLISTEN" ||
  kw == "NOTIFY" || kw == "TRUNCATE" || kw == "VACUUM" || kw == "ANALYZE" ||
  kw == "REINDEX" || kw == "CLUSTER" || kw == "DISCARD" || kw == "COPY"

def shouldUsePgClientSideBinding
    (hasParams : Bool)
    (serverSideBinding : Bool)
    (leadingKw : String)
    (hasDollarQuoteOrMulti : Bool) : Bool :=
  hasParams && !serverSideBinding &&
    (isPgClientBindKeyword leadingKw || hasDollarQuoteOrMulti)

/-! ### Part 4: Bulk `auto_now` Timestamp Allocation -/

inductive ClockMode where
  | ticking
  | frozen (fixedTs : Nat)
  deriving DecidableEq, Repr

def allocBulkTimestampsAux (mode : ClockMode) (prev : Option Nat) : List Nat → List Nat
  | [] => []
  | raw :: rest =>
    match mode with
    | .frozen ts => ts :: allocBulkTimestampsAux mode (some ts) rest
    | .ticking =>
      let chosen := match prev with
        | none => raw
        | some p => if raw > p then raw else p + 1
      chosen :: allocBulkTimestampsAux mode (some chosen) rest

def allocBulkTimestamps (mode : ClockMode) (raws : List Nat) : List Nat :=
  allocBulkTimestampsAux mode none raws

def strictlyIncreasing : List Nat → Prop
  | [] => True
  | [_] => True
  | a :: b :: rest => a < b ∧ strictlyIncreasing (b :: rest)

/-! ### Part 5: SQLite Progress Interrupt & Online Backup Routing -/

inductive SqliteWireErrKind where
  | interrupted
  | otherQueryError
  | coercionFailed
  deriving DecidableEq, Repr

inductive SqliteWireAction where
  | propagateOperationalInterrupt
  | fallbackToCursor
  deriving DecidableEq, Repr

def classifySqliteWireAction : SqliteWireErrKind → SqliteWireAction
  | .interrupted => .propagateOperationalInterrupt
  | .otherQueryError => .fallbackToCursor
  | .coercionFailed => .fallbackToCursor

inductive SqliteBackupTarget where
  | rustSession
  | stdlibFile (inTransaction : Bool)
  | stdlibMemory
  | unknown
  deriving DecidableEq, Repr

inductive SqliteBackupStrategy where
  | directSessionBackup
  | directPathBackup
  | stagedTempFileBackup
  | rejectTypeError
  deriving DecidableEq, Repr

def selectSqliteBackupStrategy : SqliteBackupTarget → SqliteBackupStrategy
  | .rustSession => .directSessionBackup
  | .stdlibFile false => .directPathBackup
  | .stdlibFile true => .stagedTempFileBackup
  | .stdlibMemory => .stagedTempFileBackup
  | .unknown => .rejectTypeError

/-! ### Part 6: Unified Session-Vendor Compatibility Guard -/

inductive SessionKind where
  | sqlite
  | postgres
  | none
  deriving DecidableEq, Repr

inductive VendorKind where
  | sqlite
  | postgres
  | other
  deriving DecidableEq, Repr

def sessionMatchesVendor (s : SessionKind) (v : VendorKind) : Bool :=
  match s, v with
  | .sqlite, .sqlite => true
  | .postgres, .postgres => true
  | _, _ => false

def canReadPgSessionTimezone (s : SessionKind) (v : VendorKind) : Bool :=
  v == .postgres && s == .postgres

def nativeVendorSupported
    (instVendor : VendorKind)
    (clsVendor : Option VendorKind)
    (opsVendor : Option VendorKind) : Bool :=
  match instVendor with
  | .other => false
  | .sqlite =>
    match clsVendor, opsVendor with
    | some .postgres, _ | some .other, _ => false
    | _, some .postgres => false
    | _, _ => true
  | .postgres =>
    match clsVendor, opsVendor with
    | some .sqlite, _ | some .other, _ => false
    | _, some .sqlite => false
    | _, _ => true

end Stochelo.ProdParityWire
