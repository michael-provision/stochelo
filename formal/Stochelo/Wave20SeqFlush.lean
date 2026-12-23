namespace Stochelo.Wave20SeqFlush

/-!
# Wave 20 Selective PostgreSQL Sequence Reset & SQLite Custom Factory Specifications

Executable formal model for Wave 20:
1. Selective PostgreSQL `reset_sequences=True` flush (`DELETE` non-empty tables +
   `ALTER SEQUENCE ... RESTART` advanced owned sequences):
   exact full-state equivalence with `TRUNCATE ... RESTART IDENTITY`, including
   empty-after-delete, rollback-advanced, custom `START WITH`, and uncalled
   non-start `setval(..., false)` sequence states, while skipping all writes
   when every table is empty and every owned sequence is untouched.
2. Prepared-statement and DDL-metadata cache preservation for pure
   `ALTER SEQUENCE ... RESTART` statements vs schema-mutating `ALTER` DDL.
3. SQLite custom `OPTIONS["factory"]` delegation to stdlib `sqlite3` with
   cursor wrapper and direct-wire bypass preservation.
-/

/-! ### Part 1: Selective PostgreSQL Sequence Reset Flush -/

structure TableFlushState where
  tableId : Nat
  rowCount : Nat
  isDeleteSafe : Bool
  deriving DecidableEq, Repr

structure SeqFlushState where
  seqId : Nat
  startValue : Int
  lastValue : Int
  isCalled : Bool
  deriving DecidableEq, Repr

def isSequenceAdvanced (s : SeqFlushState) : Bool :=
  s.isCalled || decide (s.lastValue ≠ s.startValue)

def resetSeqState (s : SeqFlushState) : SeqFlushState :=
  { s with lastValue := s.startValue, isCalled := false }

inductive PgSeqFlushStrategy where
  | noopAllClean
  | selectiveDeleteAndRestart (tableIds : List Nat) (seqIds : List Nat)
  | fallbackTruncate
  deriving DecidableEq, Repr

def selectPgSeqFlushStrategy
    (restartIdentity : Bool)
    (debugOrWrapped : Bool)
    (inAtomic : Bool)
    (tables : List TableFlushState)
    (seqs : List SeqFlushState) : PgSeqFlushStrategy :=
  if debugOrWrapped || inAtomic || !(tables.all (fun t => t.isDeleteSafe)) then
    .fallbackTruncate
  else
    let nonEmptyIds :=
      (tables.filter (fun t => decide (t.rowCount > 0))).map (fun t => t.tableId)
    let advSeqIds :=
      if restartIdentity then
        (seqs.filter isSequenceAdvanced).map (fun s => s.seqId)
      else
        []
    if nonEmptyIds.isEmpty && advSeqIds.isEmpty then
      .noopAllClean
    else
      .selectiveDeleteAndRestart nonEmptyIds advSeqIds

def applyPgSeqFlushStrategy
    (restartIdentity : Bool)
    (strat : PgSeqFlushStrategy)
    (tables : List TableFlushState)
    (seqs : List SeqFlushState) : List TableFlushState × List SeqFlushState :=
  match strat with
  | .noopAllClean => (tables, seqs)
  | .selectiveDeleteAndRestart tids sids =>
    let tables' :=
      tables.map (fun t => if tids.contains t.tableId then { t with rowCount := 0 } else t)
    let seqs' :=
      seqs.map (fun s => if sids.contains s.seqId then resetSeqState s else s)
    (tables', seqs')
  | .fallbackTruncate =>
    let tables' := tables.map (fun t => { t with rowCount := 0 })
    let seqs' := if restartIdentity then seqs.map resetSeqState else seqs
    (tables', seqs')

def fullTruncateState
    (restartIdentity : Bool)
    (tables : List TableFlushState)
    (seqs : List SeqFlushState) : List TableFlushState × List SeqFlushState :=
  (tables.map (fun t => { t with rowCount := 0 }),
   if restartIdentity then seqs.map resetSeqState else seqs)

/-! ### Part 2: Prepared Statement & DDL Metadata Preservation for `ALTER SEQUENCE ... RESTART` -/

inductive PgFlushSqlStmtKind where
  | alterSequenceRestart
  | alterSequenceSchemaOrStart
  | alterTableOrOtherDdl
  | createDdl
  | dropDdl
  | deallocateOrDiscard
  | prepareStmt
  | deleteOrTruncate
  | lockOrSetConstraints
  | selectSetval
  | selectOrDml
  deriving DecidableEq, Repr

def stmtInvalidatesPreparedV2 : PgFlushSqlStmtKind → Bool
  | .alterSequenceRestart => false
  | .alterSequenceSchemaOrStart => true
  | .alterTableOrOtherDdl => true
  | .createDdl => false
  | .dropDdl => true
  | .deallocateOrDiscard => true
  | .prepareStmt => true
  | .deleteOrTruncate => false
  | .lockOrSetConstraints => false
  | .selectSetval => false
  | .selectOrDml => false

def stmtChangesDdlMeta : PgFlushSqlStmtKind → Bool
  | .alterSequenceRestart => false
  | .alterSequenceSchemaOrStart => true
  | .alterTableOrOtherDdl => true
  | .createDdl => true
  | .dropDdl => true
  | .deallocateOrDiscard => true
  | .prepareStmt => false
  | .deleteOrTruncate => false
  | .lockOrSetConstraints => false
  | .selectSetval => false
  | .selectOrDml => false

def isFlushSafeBatchStmt : PgFlushSqlStmtKind → Bool
  | .alterSequenceRestart => true
  | .deleteOrTruncate => true
  | .lockOrSetConstraints => true
  | .selectSetval => true
  | _ => false

def multiStmtInvalidatesPreparedV2 (stmts : List PgFlushSqlStmtKind) : Bool :=
  stmts.any stmtInvalidatesPreparedV2

def multiStmtChangesDdlMeta (stmts : List PgFlushSqlStmtKind) : Bool :=
  stmts.any stmtChangesDdlMeta

/-! ### Part 3: SQLite Custom `OPTIONS["factory"]` Delegation -/

inductive SqliteConnRoute where
  | rustSession
  | stdlibFactory
  deriving DecidableEq, Repr

inductive SqliteCursorRoute where
  | rustDbapiCursor
  | djangoCursorWrapper
  deriving DecidableEq, Repr

inductive SqliteWireRoute where
  | directRustWire
  | dbapiFallback
  deriving DecidableEq, Repr

def selectSqliteConnRoute (hasCustomFactory : Bool) : SqliteConnRoute :=
  if hasCustomFactory then .stdlibFactory else .rustSession

def selectSqliteCursorRoute (connRoute : SqliteConnRoute) : SqliteCursorRoute :=
  match connRoute with
  | .rustSession => .rustDbapiCursor
  | .stdlibFactory => .djangoCursorWrapper

def selectSqliteWireRoute (hasCustomFactory : Bool) (directDriverEnabled : Bool) : SqliteWireRoute :=
  if hasCustomFactory || !directDriverEnabled then .dbapiFallback else .directRustWire

end Stochelo.Wave20SeqFlush
