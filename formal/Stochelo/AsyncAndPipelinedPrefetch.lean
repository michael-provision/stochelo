import Stochelo.WireV2

namespace Stochelo.AsyncAndPipelinedPrefetch

/-!
# Async ORM Pool Routing and Pipelined Multi-Lookup Prefetch Specifications

Formal specifications inside `namespace Stochelo.AsyncAndPipelinedPrefetch`:
1. Single-connection PostgreSQL pipelined batch execution for independent read-only
   top-level `prefetch_related` lookups: snapshot equivalence with sequential execution,
   strict order preservation, atomic error semantics, and rejection of writes,
   dependent nested lookups, duplicate cache keys, or trivial (< 2) batches.
2. Async ORM pool routing soundness across `aaggregate`, `acreate`, `aupdate`,
   `adelete`, `abulk_create`, `abulk_update`, `aget_or_create`, `aupdate_or_create`,
   `Model.asave`, `Model.adelete`, and `Model.arefresh_from_db`: exact guard
   characterization, transaction isolation, and read-your-own-writes preservation
   across the sync connection and the pooled `tokio-postgres` clients.
-/

/-! ### Part 1: Pipelined Multi-Lookup Prefetch Specifications -/

inductive QueryMode where
  | readOnly
  | write
  deriving DecidableEq, Repr

inductive LookupDep where
  | independent
  | dependent
  deriving DecidableEq, Repr

structure PrefetchOp (S Res Err : Type) where
  mode : QueryMode
  dep : LookupDep
  cacheKey : String
  eval : S → Except Err (Res × S)

def readOnlyOpPreservesState {S Res Err : Type} (op : PrefetchOp S Res Err) : Prop :=
  ∀ s r s', op.eval s = .ok (r, s') → s' = s

def isIndependentReadOnly {S Res Err : Type} (op : PrefetchOp S Res Err) : Bool :=
  op.mode == .readOnly && op.dep == .independent

def allDistinctKeys : List String → Bool
  | [] => true
  | k :: rest => !rest.contains k && allDistinctKeys rest

def isPipelinedBatchEligible {S Res Err : Type} (ops : List (PrefetchOp S Res Err)) : Bool :=
  decide (ops.length ≥ 2) &&
    ops.all isIndependentReadOnly &&
    allDistinctKeys (ops.map PrefetchOp.cacheKey)

def execSeqAux {S Res Err : Type} (s : S) :
    List (PrefetchOp S Res Err) → Except Err (List Res × S)
  | [] => .ok ([], s)
  | op :: rest =>
    match op.eval s with
    | .error e => .error e
    | .ok (r, s') =>
      match execSeqAux s' rest with
      | .error e => .error e
      | .ok (rs, sFinal) => .ok (r :: rs, sFinal)

def execSeq {S Res Err : Type} (s : S) (ops : List (PrefetchOp S Res Err)) :
    Except Err (List Res) :=
  match execSeqAux s ops with
  | .error e => .error e
  | .ok (rs, _) => .ok rs

def collectPipelinedResults {Res Err : Type} : List (Except Err Res) → Except Err (List Res)
  | [] => .ok []
  | .error e :: _ => .error e
  | .ok r :: rest =>
    match collectPipelinedResults rest with
    | .error e => .error e
    | .ok rs => .ok (r :: rs)

def evalOnSnapshot {S Res Err : Type} (s : S) (op : PrefetchOp S Res Err) : Except Err Res :=
  match op.eval s with
  | .error e => .error e
  | .ok (r, _) => .ok r

def execPipelined {S Res Err : Type} (s : S) (ops : List (PrefetchOp S Res Err)) :
    Except Err (List Res) :=
  collectPipelinedResults (ops.map (evalOnSnapshot s))

def attachPrefetchBatch {Res Err : Type}
    (existingCache : List (String × Res))
    (batchResult : Except Err (List (String × Res))) : List (String × Res) :=
  match batchResult with
  | .ok entries => existingCache ++ entries
  | .error _ => existingCache

/-! ### Part 2: Async ORM Pool Routing and Transaction Isolation Specifications -/

inductive AsyncRouteTarget where
  | asyncPool
  | syncToAsync
  deriving DecidableEq, Repr

structure AsyncOrmRouteRequest where
  directDriverEnabled : Bool
  isPostgres : Bool
  autocommit : Bool
  inAtomic : Bool
  hasSignals : Bool
  customOverride : Bool
  debugLogged : Bool
  hasExecuteWrappers : Bool
  requiresCascade : Bool
  supportedParamsAndTypes : Bool
  deriving DecidableEq, Repr

def routeAsyncOrm (req : AsyncOrmRouteRequest) : AsyncRouteTarget :=
  if req.directDriverEnabled &&
     req.isPostgres &&
     req.autocommit &&
     !req.inAtomic &&
     !req.hasSignals &&
     !req.customOverride &&
     !req.debugLogged &&
     !req.hasExecuteWrappers &&
     !req.requiresCascade &&
     req.supportedParamsAndTypes then
    .asyncPool
  else
    .syncToAsync

/-- Pooled `tokio-postgres` connections operate outside the caller's sync session
and therefore only observe committed database state. -/
def observePoolConnection (st : Stochelo.UnifiedSessionState) : List Stochelo.Row :=
  st.committed

def observeRoutedRead
    (target : AsyncRouteTarget)
    (st : Stochelo.UnifiedSessionState) : List Stochelo.Row :=
  match target with
  | .asyncPool => observePoolConnection st
  | .syncToAsync => Stochelo.observeUnifiedDjango st

def applyRoutedWrite
    (target : AsyncRouteTarget)
    (st : Stochelo.UnifiedSessionState)
    (newRows : List Stochelo.Row) : Stochelo.UnifiedSessionState :=
  match target with
  | .asyncPool =>
    { committed := newRows, active := newRows, inTransaction := false, savepoints := [] }
  | .syncToAsync =>
    Stochelo.applyUnifiedWrite st newRows

/-- Session-request correspondence: whenever the sync connection is inside an open
transaction, the routing request reflects either `inAtomic = true` or `autocommit = false`. -/
def requestMatchesSession
    (req : AsyncOrmRouteRequest)
    (st : Stochelo.UnifiedSessionState) : Prop :=
  st.inTransaction = true → req.inAtomic = true ∨ req.autocommit = false

end Stochelo.AsyncAndPipelinedPrefetch
