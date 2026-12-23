namespace Stochelo.Wave19MigFlush

/-!
# Wave 19 Migration Engine, Flush/Teardown, Introspection & SQLite Bridge Specifications

Executable formal model for Wave 19:
1. SQLite shared-memory URI interop bridge (`file:...?mode=memory&cache=shared`):
   restores from stdlib `sqlite3` bytes iff the URI is shared-memory, the Rust
   session schema is empty, and the stdlib shared-memory database is non-empty.
2. PostgreSQL prepared-statement cache invalidation under multi-statement SQL:
   DDL/deallocate commands invalidate cached statements; pure `DELETE`, `LOCK`,
   `SET CONSTRAINTS`, and `TRUNCATE` teardown flushes preserve them.
3. PostgreSQL smart flush rewrite (`TRUNCATE` -> safe `DELETE` on non-empty tables):
   allowed iff `reset_sequences = false`, `debug_or_wrapped = false`,
   `in_atomic = false`, and every table in the flush closure is `DELETE`-safe
   (ordinary relation, no RLS, no triggers, no rules, no inheritance, no
   non-deferrable FKs); when allowed, deleting every non-empty table yields the
   exact empty-database state as truncating all tables.
4. Deterministic migration `ProjectState` prefix-checkpoint cache:
   pure built-in operations produce identical resulting states for equal plan
   prefixes and unmigrated-app fingerprints, while custom operations disable
   checkpoint reuse beyond the custom step.
5. `StateApps` O(1) swappable-setting map equivalence to linear model scanning.
6. Batched `emit_post_migrate_signal` (`create_contenttypes` + `create_permissions`)
   set-equivalence to per-app execution while preserving all custom receivers.
-/

/-! ### Part 1: SQLite Shared-Memory URI Interop Bridge -/

inductive SqliteBridgeAction where
  | restoreFromStdlib
  | keepEmpty
  | noopAlreadyPopulated
  | noopNotSharedMemory
  deriving DecidableEq, Repr

def decideSqliteSharedMemBridge
    (isSharedMemUri : Bool)
    (rustSchemaEmpty : Bool)
    (stdlibSchemaNonEmpty : Bool) : SqliteBridgeAction :=
  if !isSharedMemUri then
    .noopNotSharedMemory
  else if !rustSchemaEmpty then
    .noopAlreadyPopulated
  else if stdlibSchemaNonEmpty then
    .restoreFromStdlib
  else
    .keepEmpty

/-! ### Part 2: PostgreSQL Prepared Statement Cache Invalidation -/

inductive PgSqlStmtKind where
  | ddlAlterOrDrop
  | deallocateOrDiscard
  | prepareStmt
  | deleteOrTruncate
  | lockOrSetConstraints
  | selectOrDml
  deriving DecidableEq, Repr

def stmtInvalidatesPrepared : PgSqlStmtKind → Bool
  | .ddlAlterOrDrop => true
  | .deallocateOrDiscard => true
  | .prepareStmt => true
  | .deleteOrTruncate => false
  | .lockOrSetConstraints => false
  | .selectOrDml => false

def multiStmtInvalidatesPrepared (stmts : List PgSqlStmtKind) : Bool :=
  stmts.any stmtInvalidatesPrepared

/-! ### Part 3: PostgreSQL Smart Non-Empty Flush Rewrite Soundness -/

structure TableFlushMeta where
  tableId : Nat
  rowCount : Nat
  isDeleteSafe : Bool
  deriving DecidableEq, Repr

inductive PgFlushStrategy where
  | noopAllEmpty
  | deleteNonEmpty (targetIds : List Nat)
  | fallbackTruncate
  deriving DecidableEq, Repr

def selectPgFlushStrategy
    (resetSequences : Bool)
    (debugOrWrapped : Bool)
    (inAtomic : Bool)
    (tables : List TableFlushMeta) : PgFlushStrategy :=
  if resetSequences || debugOrWrapped || inAtomic then
    .fallbackTruncate
  else if tables.all (fun t => t.isDeleteSafe) then
    let nonEmpty := (tables.filter (fun t => t.rowCount > 0)).map (fun t => t.tableId)
    if nonEmpty.isEmpty then .noopAllEmpty else .deleteNonEmpty nonEmpty
  else
    .fallbackTruncate

def applyPgFlushStrategy (strat : PgFlushStrategy) (tables : List TableFlushMeta) : List TableFlushMeta :=
  match strat with
  | .noopAllEmpty => tables
  | .deleteNonEmpty ids =>
    tables.map (fun t => if ids.contains t.tableId then { t with rowCount := 0 } else t)
  | .fallbackTruncate =>
    tables.map (fun t => { t with rowCount := 0 })

/-! ### Part 4: Migration ProjectState Prefix-Checkpoint Determinism -/

inductive MigOpPurity where
  | builtinPure
  | customImpure
  deriving DecidableEq, Repr

structure MigStep where
  stepId : Nat
  purity : MigOpPurity
  deriving DecidableEq, Repr

def canCachePrefix (steps : List MigStep) : Bool :=
  steps.all (fun s => s.purity == .builtinPure)

def replaySteps (applyOne : Nat → Nat → Nat) (initState : Nat) : List MigStep → Nat
  | [] => initState
  | s :: rest => replaySteps applyOne (applyOne initState s.stepId) rest

/-! ### Part 5: O(1) Swappable Setting Map Equivalence -/

structure SwappableEntry where
  labelLower : String
  swappable : Option String
  swappedLower : Option String
  deriving DecidableEq, Repr

def linearSwappableLookup (models : List SwappableEntry) (targetLower : String) : Option String :=
  match models with
  | [] => none
  | m :: rest =>
    match m.swappedLower, m.swappable with
    | some sw, some settingName =>
      if sw == targetLower then some settingName
      else if m.labelLower == targetLower then some settingName
      else linearSwappableLookup rest targetLower
    | none, some settingName =>
      if m.labelLower == targetLower then some settingName
      else linearSwappableLookup rest targetLower
    | _, none => linearSwappableLookup rest targetLower

def buildSwappableIndex : List SwappableEntry → List (String × String)
  | [] => []
  | m :: rest =>
    let tail := buildSwappableIndex rest
    match m.swappedLower, m.swappable with
    | some sw, some settingName => (sw, settingName) :: (m.labelLower, settingName) :: tail
    | none, some settingName => (m.labelLower, settingName) :: tail
    | _, none => tail

def indexedSwappableLookup (idx : List (String × String)) (targetLower : String) : Option String :=
  match idx with
  | [] => none
  | (k, v) :: rest =>
    if k == targetLower then some v else indexedSwappableLookup rest targetLower

/-! ### Part 6: Batched `emit_post_migrate_signal` Coverage & Receiver Preservation -/

inductive PostMigrateReceiverKind where
  | stdContentTypes
  | stdPermissions
  | custom (receiverId : Nat)
  deriving DecidableEq, Repr

def isCustomReceiver : PostMigrateReceiverKind → Bool
  | .custom _ => true
  | _ => false

def batchedDispatchedCustomReceivers (receivers : List PostMigrateReceiverKind) : List PostMigrateReceiverKind :=
  receivers.filter isCustomReceiver

def collectMissingKeys (required : List Nat) (existing : List Nat) : List Nat :=
  required.filter (fun k => !(existing.contains k))

end Stochelo.Wave19MigFlush
