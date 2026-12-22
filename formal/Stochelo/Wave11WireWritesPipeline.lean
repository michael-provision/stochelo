import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 11 Direct-Wire Writes, Fast Create & PostgreSQL Savepoint Pipelining (`Wave11WireWritesPipeline.lean`)

Executable specifications for Wave 11 Branch 3:
1. PostgreSQL `pending_savepoint_ops` TCP pipelining state machine:
   - Empty savepoint elision (`SAVEPOINT s; RELEASE SAVEPOINT s` with no intervening query).
   - Pipelined flush ordering before any query, write, control statement, or debug cursor.
   - Empty pending queue invariant on SQL error so `ROLLBACK TO SAVEPOINT` never runs stale
     `RELEASE` operations inside an aborted transaction.
   - Local truncation for un-flushed `ROLLBACK TO SAVEPOINT s` preserving `s` on the stack,
     while refusing local truncation and flushing on out-of-order `RELEASE`.
   - Outer `ROLLBACK` discarding pending savepoint ops safely.
2. Direct-wire write / cascade / bulk routing guards, error/rowcount preservation,
   single-conversion returning rows, and bounded SQLite `convert_query` cache soundness.
3. Fast Rust `Model.objects.create(**kwargs)` equivalence to `Model.__init__` plus insert
   parameter extraction, including listener gating, zero callable-default side effects on
   Phase 1 fallback, callable default freshness, and FK `fields_cache` population.
-/

/-! ### 1. PostgreSQL `pending_savepoint_ops` TCP Pipelining State Machine -/

inductive PgControlOp where
  | savepoint (sid : String)
  | release (sid : String)
  deriving DecidableEq, Repr

structure PgServerState where
  inTx : Bool
  aborted : Bool
  savepoints : List String
  executed : List String
  errorCount : Nat
  deriving DecidableEq, Repr

def dropThroughSavepoint (sid : String) : List String → Option (List String)
  | [] => none
  | s :: rest => if s == sid then some rest else dropThroughSavepoint sid rest

def keepFromSavepoint (sid : String) : List String → Option (List String)
  | [] => none
  | s :: rest => if s == sid then some (s :: rest) else keepFromSavepoint sid rest

def pgServerApplyControl (s : PgServerState) (op : PgControlOp) : PgServerState :=
  if !s.inTx || s.aborted then
    { s with errorCount := s.errorCount + 1 }
  else
    match op with
    | .savepoint sid =>
      { s with savepoints := sid :: s.savepoints }
    | .release sid =>
      match dropThroughSavepoint sid s.savepoints with
      | some remaining => { s with savepoints := remaining }
      | none => { s with aborted := true, errorCount := s.errorCount + 1 }

def pgServerRollbackTo (s : PgServerState) (sid : String) : PgServerState :=
  if !s.inTx then
    { s with errorCount := s.errorCount + 1 }
  else
    match keepFromSavepoint sid s.savepoints with
    | some kept => { s with savepoints := kept, aborted := false }
    | none => { s with aborted := true, errorCount := s.errorCount + 1 }

def pgServerExecQuery (s : PgServerState) (sql : String) (fails : Bool) : PgServerState :=
  if s.inTx && s.aborted then
    { s with errorCount := s.errorCount + 1 }
  else if fails then
    { s with aborted := s.inTx, executed := s.executed ++ [sql] }
  else
    { s with executed := s.executed ++ [sql] }

def pgServerRollback (s : PgServerState) : PgServerState :=
  { s with inTx := false, aborted := false, savepoints := [] }

structure PgPipelineState where
  server : PgServerState
  pending : List PgControlOp
  deriving DecidableEq, Repr

def pgFlushPending (ps : PgPipelineState) : PgPipelineState :=
  { server := ps.pending.foldl pgServerApplyControl ps.server
    pending := [] }

def materialize (ps : PgPipelineState) : PgServerState :=
  (pgFlushPending ps).server

def pgQueueSavepoint (ps : PgPipelineState) (sid : String) : PgPipelineState :=
  if ps.server.inTx && !ps.server.aborted then
    { ps with pending := ps.pending ++ [.savepoint sid] }
  else
    let flushed := pgFlushPending ps
    { server := pgServerApplyControl flushed.server (.savepoint sid)
      pending := [] }

def pgTryElideCommit (ops : List PgControlOp) (sid : String) : Option (List PgControlOp) :=
  match ops.reverse with
  | .savepoint lastSid :: revRest =>
    if lastSid == sid then some revRest.reverse else none
  | _ => none

def pgQueueSavepointCommit (ps : PgPipelineState) (sid : String) : PgPipelineState :=
  if ps.server.inTx && !ps.server.aborted then
    match pgTryElideCommit ps.pending sid with
    | some elided => { ps with pending := elided }
    | none => { ps with pending := ps.pending ++ [.release sid] }
  else
    let flushed := pgFlushPending ps
    { server := pgServerApplyControl flushed.server (.release sid)
      pending := [] }

def pgHasRelease (ops : List PgControlOp) : Bool :=
  ops.any (fun op => match op with | .release _ => true | .savepoint _ => false)

def pgSplitLastSavepointRev
    (sid : String) : List PgControlOp → Option (List PgControlOp × List PgControlOp)
  | [] => none
  | op :: revRest =>
    match op with
    | .savepoint s =>
      if s == sid then some ((op :: revRest).reverse, [])
      else
        match pgSplitLastSavepointRev sid revRest with
        | some (pref, suff) => some (pref, suff ++ [op])
        | none => none
    | .release _ =>
      match pgSplitLastSavepointRev sid revRest with
      | some (pref, suff) => some (pref, suff ++ [op])
      | none => none

def pgSplitLastSavepoint
    (ops : List PgControlOp) (sid : String) : Option (List PgControlOp × List PgControlOp) :=
  pgSplitLastSavepointRev sid ops.reverse

def pgExecSavepointRollback (ps : PgPipelineState) (sid : String) : PgPipelineState :=
  if ps.server.inTx && !ps.server.aborted then
    match pgSplitLastSavepoint ps.pending sid with
    | some (prefixIncl, suffix) =>
      if !pgHasRelease suffix then
        { ps with pending := prefixIncl }
      else
        let flushed := pgFlushPending ps
        { server := pgServerRollbackTo flushed.server sid, pending := [] }
    | none =>
      let flushed := pgFlushPending ps
      { server := pgServerRollbackTo flushed.server sid, pending := [] }
  else
    { server := pgServerRollbackTo ps.server sid, pending := [] }

def pgExecQueryPipelined (ps : PgPipelineState) (sql : String) (fails : Bool) : PgPipelineState :=
  let flushed := pgFlushPending ps
  { server := pgServerExecQuery flushed.server sql fails
    pending := [] }

def pgExecRollback (ps : PgPipelineState) : PgPipelineState :=
  { server := pgServerRollback ps.server
    pending := [] }

def pgExecDebugCursor (ps : PgPipelineState) (sql : String) (fails : Bool) : PgPipelineState :=
  let flushed := pgFlushPending ps
  { server := pgServerExecQuery flushed.server sql fails
    pending := [] }

/-! ### 2. Direct-Wire Write / Cascade / Bulk Routing & SQLite Query Cache -/

structure WireWriteGuard where
  directDriverEnabled : Bool
  isUnifiedConn : Bool
  debugOrLogged : Bool
  hasExecuteWrappers : Bool
  needsRollback : Bool
  paramsSupported : Bool
  coercionsSupported : Bool
  deriving DecidableEq, Repr

def canRouteDirectWireWrite (g : WireWriteGuard) : Bool :=
  g.directDriverEnabled
    && g.isUnifiedConn
    && !g.debugOrLogged
    && !g.hasExecuteWrappers
    && !g.needsRollback
    && g.paramsSupported
    && g.coercionsSupported

inductive WriteOutcome where
  | ok (rowcount : Nat) (returningRows : List Nat)
  | dbError (code : String)
  deriving DecidableEq, Repr

def execWireOrCursorWrite
    (g : WireWriteGuard)
    (wireExec : Unit → WriteOutcome)
    (cursorExec : Unit → WriteOutcome) : WriteOutcome :=
  if canRouteDirectWireWrite g then wireExec () else cursorExec ()

def finalizeReturningRows
    (fromWire : Bool)
    (rawOrCoerced : List Nat)
    (convert : Nat → Nat) : List Nat :=
  if fromWire then rawOrCoerced else rawOrCoerced.map convert

structure BoundedSqlCache where
  entries : List (String × String)
  cap : Nat
  deriving DecidableEq, Repr

def BoundedSqlCache.sound (c : BoundedSqlCache) (rewrite : String → String) : Prop :=
  ∀ kv ∈ c.entries, kv.2 = rewrite kv.1

def cacheLookup (entries : List (String × String)) (key : String) : Option String :=
  match entries.find? (fun kv => kv.1 == key) with
  | some kv => some kv.2
  | none => none

def lookupOrRewrite
    (c : BoundedSqlCache)
    (rewrite : String → String)
    (sql : String) : String × BoundedSqlCache :=
  match cacheLookup c.entries sql with
  | some hit => (hit, c)
  | none =>
    let converted := rewrite sql
    let nextEntries :=
      if c.cap == 0 then []
      else if c.entries.length >= c.cap then [(sql, converted)]
      else (sql, converted) :: c.entries
    (converted, { c with entries := nextEntries })

/-! ### 3. Fast Rust `Model.objects.create(**kwargs)` Equivalence -/

structure FastCreateConfig where
  standardInit : Bool
  notMti : Bool
  noCustomDesc : Bool
  noFileFields : Bool
  hasPreInit : Bool
  hasPostInit : Bool
  hasPreSave : Bool
  deriving DecidableEq, Repr

def canUseFastCreate (cfg : FastCreateConfig) : Bool :=
  cfg.standardInit
    && cfg.notMti
    && cfg.noCustomDesc
    && cfg.noFileFields
    && !cfg.hasPreInit
    && !cfg.hasPostInit

def canUseDirectExtract (cfg : FastCreateConfig) : Bool :=
  canUseFastCreate cfg && !cfg.hasPreSave

inductive FcVal where
  | null
  | intVal (n : Int)
  | strVal (s : String)
  deriving DecidableEq, Repr

inductive FcDefault where
  | staticVal (v : FcVal)
  | callableSeq
  deriving DecidableEq, Repr

structure FcFieldSpec where
  attname : String
  fkName : Option String
  isPk : Bool
  pkIsAuto : Bool
  defaultSpec : FcDefault
  deriving DecidableEq, Repr

inductive FcKwargVal where
  | scalar (v : FcVal)
  | fkObj (relId : Nat) (targetVal : FcVal) (saved : Bool)
  | invalid
  deriving DecidableEq, Repr

structure FcResult where
  instDict : List (String × FcVal)
  fieldsCache : List (String × Nat)
  dbParams : List FcVal
  includePk : Bool
  nextSeed : Nat
  deriving DecidableEq, Repr

def lookupKwarg (kwargs : List (String × FcKwargVal)) (key : String) : Option FcKwargVal :=
  match kwargs.find? (fun kv => kv.1 == key) with
  | some kv => some kv.2
  | none => none

def isValidFieldKwarg (f : FcFieldSpec) (kwargs : List (String × FcKwargVal)) : Bool :=
  let attProvided := lookupKwarg kwargs f.attname
  let fkProvided :=
    match f.fkName with
    | some fn => lookupKwarg kwargs fn
    | none => none
  match attProvided, fkProvided with
  | some _, some _ => false
  | some (.scalar _), none => true
  | some _, none => false
  | none, some (.fkObj _ _ saved) => saved
  | none, some _ => false
  | none, none => true

def allKwargKeysKnown (fields : List FcFieldSpec) (kwargs : List (String × FcKwargVal)) : Bool :=
  kwargs.all (fun kv =>
    fields.any (fun f => f.attname == kv.1 || f.fkName == some kv.1))

def phase1Validate (fields : List FcFieldSpec) (kwargs : List (String × FcKwargVal)) : Bool :=
  allKwargKeysKnown fields kwargs && fields.all (fun f => isValidFieldKwarg f kwargs)

def resolveSingleField
    (f : FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat) : FcVal × Option (String × Nat) × Nat :=
  match lookupKwarg kwargs f.attname with
  | some (.scalar v) => (v, none, seed)
  | _ =>
    match f.fkName with
    | some fn =>
      match lookupKwarg kwargs fn with
      | some (.fkObj relId targetVal true) => (targetVal, some (fn, relId), seed)
      | _ =>
        match f.defaultSpec with
        | .staticVal v => (v, none, seed)
        | .callableSeq => (.intVal (Int.ofNat seed), none, seed + 1)
    | none =>
      match f.defaultSpec with
      | .staticVal v => (v, none, seed)
      | .callableSeq => (.intVal (Int.ofNat seed), none, seed + 1)

def resolveFieldsLoop
    (fields : List FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat) : List (FcFieldSpec × FcVal) × List (String × Nat) × Nat :=
  match fields with
  | [] => ([], [], seed)
  | f :: rest =>
    let (v, fcOpt, seed1) := resolveSingleField f kwargs seed
    let (restVals, restFc, seed2) := resolveFieldsLoop rest kwargs seed1
    let nextFc := match fcOpt with | some e => e :: restFc | none => restFc
    ((f, v) :: restVals, nextFc, seed2)

def computeIncludePk (resolved : List (FcFieldSpec × FcVal)) : Bool :=
  match resolved.find? (fun p => p.1.isPk) with
  | some (f, v) => !f.pkIsAuto || (v != .null)
  | none => true

def extractInsertParams (resolved : List (FcFieldSpec × FcVal)) (includePk : Bool) : List FcVal :=
  resolved.filterMap (fun p =>
    if includePk || !p.1.isPk then some p.2 else none)

def rustFastCreateAndExtract
    (cfg : FastCreateConfig)
    (fields : List FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat) : Option FcResult × Nat :=
  if !canUseDirectExtract cfg || !phase1Validate fields kwargs then
    (none, seed)
  else
    let (resolved, fc, nextSeed) := resolveFieldsLoop fields kwargs seed
    let incPk := computeIncludePk resolved
    let dict := resolved.map (fun p => (p.1.attname, p.2))
    let params := extractInsertParams resolved incPk
    (some { instDict := dict, fieldsCache := fc, dbParams := params, includePk := incPk, nextSeed := nextSeed }, nextSeed)

def djangoModelInitAndExtract
    (fields : List FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat) : FcResult :=
  let (resolved, fc, nextSeed) := resolveFieldsLoop fields kwargs seed
  let incPk := computeIncludePk resolved
  let dict := resolved.map (fun p => (p.1.attname, p.2))
  let params := extractInsertParams resolved incPk
  { instDict := dict, fieldsCache := fc, dbParams := params, includePk := incPk, nextSeed := nextSeed }

end Stochelo
